"""Deployment operations. Git failure is terminal; builds never modify source trees."""

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from backend_snapshots import (
    backend_directory,
    cleanup_legacy_backend_snapshot,
    copy_local_backend_plugins,
    plugin_tree_digest,
    prune_backend_worktrees,
    snapshot_backend,
    valid_release_id,
)
from config_mirrors import BOOTSTRAP_KEYS, NPM, resolve_sources
from config_model import Check
from frontend_toolchain import check_native_frontend
from network_inputs import migrate_unified, unified_addresses
from probe_image import prepare_context
from process_tools import build_environment, execute
from source_checkout import require_source_files, source_revision, update_sources
from storage import ROOT, lock, read, write
from worker_capacity import PROCESS_KEYS, capacity_arguments


def ensure_docker():
    execute(["docker", "info"], capture=True)


def networks(d):
    return list(
        dict.fromkeys(
            [
                d["network"],
                *[s.strip() for s in d["extra_networks"].split(",") if s.strip()],
            ]
        )
    )


def ensure_networks(d):
    for index, name in enumerate(networks(d)):
        result = subprocess.run(["docker", "network", "inspect", name], capture_output=True)
        if result.returncode:
            if index == 0 and name not in {"bridge", "host", "none"}:
                execute(["docker", "network", "create", name])
            else:
                raise ValueError(f"Docker 网络不存在：{name}。请先创建或修改配置。")


def docker_create(d, args):
    base = ["docker", "create", "--network", d["network"]]
    if d["host_gateway"] == "1":
        base += ["--add-host", "host.docker.internal:host-gateway"]
    container = execute([*base, *args], capture=True)
    try:
        # Built-in bridge + user-defined networks must be attached separately.
        for name in networks(d)[1:]:
            execute(["docker", "network", "connect", name, container])
    except Exception:
        execute(["docker", "rm", "-f", container], check=False)
        raise
    return container


def temporary(d, args, capture=False):
    container = docker_create(d, args)
    try:
        output = execute(["docker", "start", "--attach", container], capture=capture)
        status = execute(
            ["docker", "container", "inspect", "--format", "{{.State.ExitCode}}", container],
            capture=True,
        )
        if status != "0":
            raise ValueError(f"临时容器执行失败（退出码 {status}）；请检查上方日志。")
        return output
    finally:
        execute(["docker", "rm", "-f", container], capture=True, check=False)


def mount(source, target, readonly=False):
    source = str(source)
    if any(c in source for c in ",\n\r"):
        raise ValueError("挂载路径不能包含逗号或换行。")
    return [
        "--mount",
        f"type=bind,source={source},target={target}" + (",readonly" if readonly else ""),
    ]


def release_directory(store):
    release = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + os.urandom(3).hex()
    directory = store.var / "releases" / release
    directory.mkdir(parents=True)
    print(f"[build] Everunfold {release}；输出目录 {directory}", flush=True)
    return directory


def save_build(store, directory, manifest):
    from versions import record_inventory

    write(directory / "release.yaml", manifest)
    record_inventory(store, directory)
    write(store.var / "built.yaml", manifest)
    print("[build] 构建成功；尚未替换运行中的服务。", flush=True)
    return manifest


def mirror_build_args(settings, *, bootstrap=False):
    sources = resolve_sources(settings, "deploy")
    return [
        arg
        for key, value in sources.items()
        if value and (key in BOOTSTRAP_KEYS if bootstrap else key != NPM)
        for arg in ("--build-arg", f"{key}={value}")
    ]


def build_image(store, directory, revisions):
    with tempfile.TemporaryDirectory(dir=store.var, prefix="image-") as context:
        return build_image_from_context(store, directory, revisions, Path(context))


def build_image_from_context(store, directory, revisions, context):
    (context / "backend").mkdir(parents=True)
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copy2(directory / "backend" / name, context / "backend" / name)
    shutil.copytree(
        ROOT / "deploy", context / "deploy", ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copy2(ROOT / "docker/frontend-build.sh", context / "frontend-entrypoint.sh")
    (context / "docker").mkdir()
    for name in ("uv-sync.sh", "apt-mirrors.sh", "npm-ci.sh"):
        shutil.copy2(ROOT / "docker" / name, context / "docker" / name)
    image = "everunfold:" + directory.name.lower()
    execute(
        [
            "docker",
            "build",
            "--progress=plain",
            *mirror_build_args(store.doc["deployment"]),
            "--build-arg",
            "BACKEND_REVISION=" + revisions["backend"],
            "--build-arg",
            "FRONTEND_REVISION=" + revisions["frontend"],
            "-t",
            image,
            "-f",
            ROOT / "docker/Dockerfile",
            context,
        ]
    )
    return image


def image_supports(image, feature):
    label = f"org.everunfold.build.{feature}"
    return (
        execute(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                f'{{{{index .Config.Labels "{label}"}}}}',
                image,
            ],
            capture=True,
        )
        == "1"
    )


def compile_frontend(store, directory, image=None, *, plugins_only=False):
    d = store.doc["deployment"]
    cache = Path(d["frontend_data"]) / "npm-cache"
    plugins = directory / "plugins"
    for path in (cache, plugins):
        path.mkdir(parents=True, exist_ok=True)
    memory = "--max-old-space-size=" + d["build_memory"]
    command = ("build-plugins",) if plugins_only else ("build-all", "frontend")
    if image:
        registry = resolve_sources(d, "deploy")[NPM]
        builder = [
            "--user",
            d["uid"] + ":" + d["gid"],
            "--entrypoint",
            "/usr/local/bin/frontend-build",
            "-e",
            "FRONTEND_BUILD_WORKERS=" + d["build_workers"],
            "-e",
            "NODE_OPTIONS=" + memory,
            "-e",
            "EVERUNFOLD_BACKEND_PATH=/contracts/backend",
            "-e",
            "EVERUNFOLD_CONTRACT_CACHE=/build/npm-cache/everunfold-contracts",
            "-e",
            "EVERUNFOLD_CONTRACT_BASE_URL",
            *mount(d["frontend_source"], "/workspace", True),
            *mount(d["backend_source"], "/contracts/backend", True),
            *mount(directory, "/output"),
            *mount(cache, "/build/npm-cache"),
            *mount(plugins, "/plugins"),
        ]
        if registry:
            if not image_supports(image, "npm-mirror"):
                raise ValueError("当前镜像未支持 npm 镜像源，请先完整构建一次。")
            builder += ["-e", f"{NPM}={registry}"]
        if not plugins_only and not image_supports(image, "frontend-combined"):
            # Saved images predate the combined entry point.
            temporary(d, [*builder, image, "build", "frontend"])
            command = ("build-plugins",)
        temporary(d, [*builder, image, *command])
    else:
        env = {
            **build_environment(),
            NPM: "",
            "SOURCE_ROOT": d["frontend_source"],
            "BUILD_ROOT": str(
                directory / "work"
                if plugins_only
                else store.var / "build" / directory.name / "work"
            ),
            "OUTPUT_ROOT": str(directory),
            "PLUGIN_OUTPUT": str(plugins),
            "npm_config_cache": str(cache),
            "EVERUNFOLD_BACKEND_PATH": d["backend_source"],
            "EVERUNFOLD_CONTRACT_CACHE": str(cache / "everunfold-contracts"),
            "FRONTEND_BUILD_WORKERS": d["build_workers"],
            "NODE_OPTIONS": memory,
        }
        execute(["bash", ROOT / "docker/frontend-build.sh", *command], env=env)
    if not plugins_only and not (directory / "frontend/.next/BUILD_ID").is_file():
        raise ValueError("缺少前端编译产物，无法发布构建版本。")


def build(store):
    d = store.doc["deployment"]
    if d["mode"] == "docker":
        ensure_docker()
        ensure_networks(d)
    else:
        if not shutil.which("uv"):
            raise ValueError("直接部署需要 uv，请先安装。")
    update_sources(store)
    if d["mode"] == "native":
        check_native_frontend(Path(d["frontend_source"]))
    directory = release_directory(store)
    snapshot_backend(d["backend_source"], directory / "backend")
    revisions, dirty = {}, {}
    for role in ("backend", "frontend"):
        revisions[role], dirty[role] = source_revision(d[role + "_source"])
    manifest = {
        "release": directory.name,
        "mode": d["mode"],
        "revisions": revisions,
        "dirty": dirty,
    }
    if d["mode"] == "docker":
        manifest["image"] = build_image(store, directory, revisions)
        manifest["celery_autoscale"] = True
        manifest["network_inputs"] = True
    else:
        execute(
            [
                "uv",
                "sync",
                "--project",
                directory / "backend",
                "--locked",
                "--no-dev",
                "--python",
                "3.12",
            ],
            env=build_environment(),
        )
    compile_frontend(store, directory, manifest.get("image"))
    return save_build(store, directory, manifest)


def require_image(image):
    try:
        return execute(["docker", "image", "inspect", "--format", "{{.Id}}", image], capture=True)
    except ValueError as error:
        raise ValueError(
            f"无法使用已有运行镜像 {image}。请恢复该镜像，或运行 ./setup.sh --docker build。"
        ) from error


def frontend_deploy_tool(store, relative):
    path = Path(store.doc["deployment"]["frontend_source"]) / relative
    if not path.is_file():
        raise ValueError(f"前端源码目录缺少 {relative}，请先更新前端源码仓库。")
    return path


def build_frontend_plugins(store):
    d = store.doc["deployment"]
    image = None
    if d["mode"] == "docker":
        ensure_docker()
        release = read(store.var / "built.yaml")
        if release.get("mode") != "docker" or not release.get("image"):
            raise ValueError("请先进行一次 Docker 构建，准备可复用的前端构建镜像。")
        image = release["image"]
        require_image(image)
        ensure_networks(d)
    data = Path(d["frontend_data"]).resolve()
    with lock(data / ".plugin-release.lock"):
        update_sources(store, ("frontend",))
        if not image:
            check_native_frontend(Path(d["frontend_source"]))
        stage_tool = frontend_deploy_tool(store, "deploy/plugin_stage.py")
        with tempfile.TemporaryDirectory(prefix=".plugin-build.", dir=data) as stage:
            compile_frontend(store, Path(stage), image, plugins_only=True)
            execute([sys.executable, stage_tool, Path(stage) / "plugins", data])


def require_running_release(store, release):
    d = store.doc["deployment"]
    if not valid_release_id(release.get("release")) or not release.get("image"):
        raise ValueError("运行版本记录无效，请先重新启动已构建版本。")
    container = deployment_container(store)
    if not container or not (container.get("State") or {}).get("Running"):
        raise ValueError("请先启动此部署的容器。")
    if container.get("Image") != require_image(release["image"]):
        raise ValueError("运行容器与记录的发布镜像不一致，请先重新启动已构建版本。")
    mounts = {
        item["Destination"]: Path(item["Source"]).resolve()
        for item in container.get("Mounts", [])
        if item.get("Source") and item.get("Destination")
    }
    expected = {
        "/workspace/backend": backend_directory(store, release),
        "/workspace/frontend": store.var / "releases" / release["release"] / "frontend",
        "/config": store.runtime,
        **{f"/data/{role}": Path(d[f"{role}_data"]) for role in ("backend", "frontend")},
    }
    if any(mounts.get(name) != path.resolve() for name, path in expected.items()):
        raise ValueError("运行容器与保存的发布或挂载配置不一致，请先重新启动已构建版本。")
    return container


def record_ready(store, release):
    path = store.var / "ready.yaml"
    previous = read(path)
    if previous != release:
        if previous:
            write(store.var / "rollback.yaml", previous)
        write(path, release)


def native_frontend_running(frontend, data):
    # Support both systemd and foreground supervisors, including existing installations.
    expected_data = os.fsencode("EVERUNFOLD_DATA_DIR=" + str(data))
    for process in Path("/proc").glob("[0-9]*"):
        try:
            if (process / "cwd").readlink() != frontend:
                continue
            arguments = (process / "cmdline").read_bytes().split(b"\0")
            if b"tools/plugins/run.mts" not in arguments or b"start" not in arguments:
                continue
            if expected_data in (process / "environ").read_bytes().split(b"\0"):
                return True
        except (OSError, ValueError):
            continue
    return False


def hot_update_frontend(store):
    d = store.doc["deployment"]
    data = Path(d["frontend_data"]).resolve()
    with lock(data / ".plugin-release.lock"):
        inbox = data / "plugin-inbox"
        inbox.mkdir(exist_ok=True)
        print(f"待发布目录：{inbox}", flush=True)
        script = frontend_deploy_tool(store, "tools/plugins/publish.mjs")
        if d["mode"] == "docker":
            active = read(store.var / "active.yaml")
            if active.get("mode") != "docker" or not active.get("release"):
                raise ValueError("请先按当前部署方式启动服务。")
            release_id = active["release"]
            container = require_running_release(store, active)
            if not is_ready(store, container["Id"]):
                raise ValueError("当前运行版本尚未就绪，请稍后重试热更新。")
            with script.open("rb") as program:
                execute(
                    [
                        "docker",
                        "exec",
                        "-i",
                        "--workdir",
                        "/workspace/frontend",
                        container["Id"],
                        "node",
                        "--import",
                        "tsx",
                        "--input-type=module",
                        "-",
                        "/data/frontend",
                    ],
                    stdin=program,
                )
        else:
            layout = read(store.runtime / "runtime.yaml")
            frontend = Path(layout.get("frontend_root", ""))
            if not (frontend / ".next/BUILD_ID").is_file() or not layout.get("node"):
                raise ValueError("请先通过向导启动前端，生成运行布局。")
            if Path(layout.get("frontend_data", "")).resolve() != data:
                raise ValueError("运行布局使用其他前端数据目录，请核对保存的配置。")
            if not native_frontend_running(frontend, data) or not is_ready(store, None):
                raise ValueError("运行布局与就绪的前端进程不一致，请核对并启动当前实例。")
            release_id = frontend.parent.name
            execute(
                [layout["node"], "--import", "tsx", script, str(data)],
                cwd=frontend,
            )
        write(data / ".plugin-host.yaml", {"release": release_id})


def rebuild_frontend(store):
    d = store.doc["deployment"]
    if d["mode"] != "docker":
        raise ValueError("重新编译前端复用 Docker 镜像，请使用 Docker 部署模式。")
    previous = read(store.var / "built.yaml")
    image = previous.get("image")
    if previous.get("mode") != "docker" or not isinstance(image, str) or not image:
        raise ValueError("没有可复用的 Docker 构建，请先运行 ./setup.sh --docker build。")
    previous_id = previous.get("release")
    if not valid_release_id(previous_id):
        raise ValueError("已有 Docker 构建的版本记录无效，请先执行完整构建。")
    backend = backend_directory(store, previous)
    if not backend.is_dir():
        raise ValueError(f"后端快照已缺失：{backend}。请先执行完整构建。")
    ensure_docker()
    require_image(image)
    ensure_networks(d)
    update_sources(store, ("frontend",))

    directory = release_directory(store)
    if not previous.get("backend_release"):
        shutil.copytree(backend, directory / "backend")
    revision, dirty = source_revision(d["frontend_source"])
    manifest = {
        **previous,
        "release": directory.name,
        "revisions": {**previous.get("revisions", {}), "frontend": revision},
        "dirty": {**previous.get("dirty", {}), "frontend": dirty},
    }
    print(f"[build] 使用已有镜像 {image} 编译前端宿主与插件。", flush=True)
    compile_frontend(store, directory, image)
    save_build(store, directory, manifest)
    print("可选择“启动已构建版本”，或运行 ./setup.sh --docker start 应用本次编译。", flush=True)


def update_backend(store):
    d = store.doc["deployment"]
    if d["mode"] != "docker":
        raise ValueError("仅更新后端当前只适用于 Docker 部署。")
    active_path = store.var / "active.yaml"
    built_path = store.var / "built.yaml"
    active = read(active_path)
    previous_build = read(built_path)
    image = active.get("image")
    version = active.get("release")
    if (
        active.get("mode") != "docker"
        or not isinstance(image, str)
        or not image
        or not valid_release_id(version)
    ):
        raise ValueError("没有可复用的运行版本，请先完成 Docker 构建并启动。")
    active_backend = backend_directory(store, active)
    frontend = store.var / "releases" / version / "frontend"
    if not active_backend.is_dir() or not (frontend / ".next/BUILD_ID").is_file():
        raise ValueError("正在使用的后端或前端产物已缺失，请先执行完整构建。")

    ensure_docker()
    running = require_running_release(store, active)
    # Seed healthy history on the first update from an older setup only after a real probe.
    if not (store.var / "ready.yaml").exists() and is_ready(store, running["Id"]):
        record_ready(store, active)
    if (
        any(read(store.path_for(role)) != store.doc[role] for role in ("backend", "frontend"))
        or not (store.runtime / "runtime.yaml").is_file()
    ):
        raise ValueError("保存的应用配置尚未生效，请先启动已构建版本应用配置。")

    update_sources(store, ("backend",), validate=False)
    source = Path(d["backend_source"])
    root = execute(["git", "-C", source, "rev-parse", "--show-toplevel"], capture=True)
    if Path(root).resolve() != source.resolve():
        raise ValueError("仅更新后端要求配置中的后端源码目录是独立 Git 工作树。")
    revision = execute(["git", "-C", source, "rev-parse", "HEAD"], capture=True)
    directory = release_directory(store)
    backend = directory / "backend"
    try:
        execute(["git", "-C", source, "worktree", "add", "--detach", backend, revision])
        require_source_files("backend", backend)
        for name in ("pyproject.toml", "uv.lock"):
            if (
                not (active_backend / name).is_file()
                or not (backend / name).is_file()
                or (backend / name).read_bytes() != (active_backend / name).read_bytes()
            ):
                raise ValueError(
                    f"后端依赖输入 {name} 与当前版本不同，请执行 ./setup.sh --docker build。"
                )
        local = copy_local_backend_plugins(source, backend, active_backend, active)
        candidate = {
            **active,
            "backend_release": directory.name,
            "revisions": {**active.get("revisions", {}), "backend": revision},
            "dirty": {**active.get("dirty", {}), "backend": bool(local)},
            "local_backend_plugins": local,
            "local_backend_digests": {
                name: plugin_tree_digest(backend / "app/plugins" / name) for name in local
            },
        }

        write(directory / "release.yaml", candidate)
        print("[backend] 检查候选版本的数据库、Redis 和插件；当前容器继续运行。", flush=True)
        try:
            runtime_action(store, candidate, "check")
        except ValueError:
            print(
                "[backend] 预检未通过，未切换容器。若需要迁移，请先完整构建候选版本，"
                "再备份并显式执行 migrate、start。",
                flush=True,
            )
            raise
        temporary(
            d,
            [
                "--user",
                d["uid"] + ":" + d["gid"],
                "--workdir",
                "/workspace/backend",
                "--entrypoint",
                "/opt/backend/venv/bin/python",
                *mount(backend, "/workspace/backend", True),
                image,
                "-m",
                "tools.register_backend_plugins",
                "--deployment",
            ],
        )
    except (OSError, ValueError, KeyboardInterrupt):
        prune_backend_worktrees(store, active, only=directory)
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
        raise
    print(f"[backend] 启动后端提交 {revision}，复用运行镜像及前端产物 {version}。", flush=True)
    prior_rollback = read(store.var / "rollback.yaml")
    start(store, candidate, preserve_frontend_plugins=True)
    if not previous_build or previous_build == active:
        write(built_path, candidate)
    else:
        print("[backend] 已保留此前构建、尚未启动的版本；start 仍会启动该版本。", flush=True)
    cleanup_legacy_backend_snapshot(store, active, candidate)
    if prior_rollback and prior_rollback != active:
        cleanup_legacy_backend_snapshot(store, prior_rollback, candidate)
    prune_backend_worktrees(store, candidate)
    from versions import auto_cleanup

    auto_cleanup(store)


def resolve_deployment_networks(store, release):
    settings = store.doc["deployment"]
    migrate_unified(settings)
    configured = any(
        key.startswith("EVERUNFOLD_NETWORK_INPUT_") and value for key, value in settings.items()
    )
    snapshot = (
        {
            item["Name"]: item
            for item in json.loads(
                execute(["docker", "network", "inspect", *networks(settings)], capture=True)
            )
        }
        if configured
        else {}
    )
    binds, overrides = unified_addresses(store.doc, snapshot)
    if any(overrides.values()) and not release.get("network_inputs"):
        backend, frontend = overrides["backend"], overrides["frontend"]
        if backend != frontend or set(backend) != {"EVERUNFOLD_NODES_TLS_PROXY_IPS"}:
            raise ValueError("当前镜像未支持按网络名解析来源，请先完整构建一次。")
    if all(binds.values()) and settings["backend_port"] == settings["frontend_port"]:
        first, second = (ipaddress.ip_address(binds[role]) for role in ("backend", "frontend"))
        if first == second or (
            first.version == second.version and (first.is_unspecified or second.is_unspecified)
        ):
            raise ValueError("解析后的两端宿主映射 IP 和端口冲突。")
    return binds, overrides


def layout_for(store, release, addresses=None, *, output=None):
    d = store.doc["deployment"]
    directory = store.var / "releases" / release["release"]
    docker = d["mode"] == "docker"
    if release["mode"] != d["mode"]:
        raise ValueError("部署方式已改变，请重新构建。")
    layout = {}
    for role in ("backend", "frontend"):
        root = backend_directory(store, release) if role == "backend" else directory / role
        layout[role + "_root"] = "/workspace/" + role if docker else str(root)
        layout[role + "_config"] = (
            f"/config/{role}/config.yaml" if docker else str(store.path_for(role))
        )
        layout[role + "_data"] = "/data/" + role if docker else d[role + "_data"]
    layout["python"] = (
        "/opt/backend/venv/bin/python"
        if docker
        else str(Path(layout["backend_root"]) / ".venv/bin/python")
    )
    layout["node"] = "node" if docker else (shutil.which("node") or "node")
    if docker:
        _, overrides = addresses or resolve_deployment_networks(store, release)
        if any(overrides.values()):
            if release.get("network_inputs"):
                layout["network_environment"] = overrides
            else:
                layout["tls_proxy_ips"] = overrides["backend"]["EVERUNFOLD_NODES_TLS_PROXY_IPS"]
    write(output or store.runtime / "runtime.yaml", layout)
    return layout


def runtime_mounts(store, release):
    d = store.doc["deployment"]
    directory = store.var / "releases" / release["release"]
    args = [
        "--init",
        "--user",
        d["uid"] + ":" + d["gid"],
        *mount(backend_directory(store, release), "/workspace/backend", True),
        *mount(directory / "frontend", "/workspace/frontend"),
        *mount(store.runtime, "/config"),
    ]
    for role in ("backend", "frontend"):
        args += mount(d[role + "_data"], "/data/" + role)
    for name in (
        "API_WORKERS",
        *PROCESS_KEYS,
        "API_LOG_LEVEL",
        "WORKER_LOG_LEVEL",
        "SCHEDULER_LOG_LEVEL",
        "FRONTEND_WORKERS",
    ):
        if name in os.environ:
            args += ["-e", name]
    return args


def runtime_action(store, release, action):
    if store.doc["deployment"]["mode"] == "docker":
        temporary(
            store.doc["deployment"],
            [*runtime_mounts(store, release), release["image"], action],
        )
    else:
        execute(
            [
                sys.executable,
                ROOT / "deploy/runtime.py",
                action,
                "--layout",
                store.runtime / "runtime.yaml",
            ]
        )


def unit_name(store):
    return "everunfold-" + hashlib.sha256(str(store.path).encode()).hexdigest()[:10] + ".service"


def ensure_native_service():
    try:
        execute(["systemctl", "--user", "show-environment"], capture=True)
    except (OSError, ValueError):
        raise ValueError(
            "直接部署后台启动需要 systemd 用户会话。可先 build，再用 ./setup.sh --native run 在前台运行；后台常驻方法见 deploy/README.md。"
        ) from None


def systemd_quote(value):
    return (
        '"'
        + str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
        + '"'
    )


def install_unit(store):
    unit = Path.home() / ".config/systemd/user" / unit_name(store)
    unit.parent.mkdir(parents=True, exist_ok=True)
    command = " ".join(
        systemd_quote(value)
        for value in [
            sys.executable,
            ROOT / "deploy/runtime.py",
            "serve",
            "--layout",
            store.runtime / "runtime.yaml",
        ]
    )
    unit.write_text(
        "[Unit]\nDescription=Everunfold frontend and backend\nAfter=network-online.target\n\n"
        "[Service]\nType=simple\nExecStart=" + command + "\nRestart=on-failure\nRestartSec=5\n"
        "KillMode=mixed\nTimeoutStopSec=45\nUMask=0077\n\n[Install]\nWantedBy=default.target\n"
    )
    execute(["systemctl", "--user", "daemon-reload"])
    execute(["systemctl", "--user", "enable", "--now", unit.name])


def inspect_container(name):
    """Look up only containers; other Docker objects may share the same name."""
    result = subprocess.run(
        ["docker", "container", "inspect", name], capture_output=True, text=True
    )
    if result.returncode:
        detail = (result.stderr or "").strip()
        missing = {
            f"{prefix}No such {kind}: {name}"
            for prefix in ("Error: ", "Error response from daemon: ")
            for kind in ("container", "object")
        }
        if detail in missing:
            return None
        raise ValueError(
            f"无法查询 Docker 容器 {name}（退出码 {result.returncode}），未停止或删除任何容器。"
            f"请检查 Docker 服务、连接和权限。\n{detail or 'Docker 未返回错误详情。'}"
        )
    try:
        objects = json.loads(result.stdout)
    except (ValueError, TypeError):
        objects = None
    valid = isinstance(objects, list) and len(objects) == 1 and isinstance(objects[0], dict)
    existing = objects[0] if valid else {}
    config = existing.get("Config")
    container_id = existing.get("Id")
    if (
        not isinstance(config, dict)
        or not isinstance(container_id, str)
        or re.fullmatch(r"[a-f0-9]{64}", container_id) is None
        or (config.get("Labels") is not None and not isinstance(config["Labels"], dict))
    ):
        raise ValueError(
            f"Docker 返回的 {name} 容器详情格式无效，未停止或删除任何容器。"
            "请检查 Docker 客户端与服务端兼容性。"
        )
    return existing


def deployment_container(store):
    existing = inspect_container(store.doc["deployment"]["container"])
    if existing is not None and (existing["Config"].get("Labels") or {}).get(
        "org.everunfold.deployment"
    ) != str(store.path):
        raise ValueError("同名容器不属于此部署，请修改容器名称。")
    return existing


def stop(store):
    if store.doc["deployment"]["mode"] == "native":
        unit = unit_name(store)
        state = execute(
            ["systemctl", "--user", "show", "--property=LoadState", "--value", unit], capture=True
        )
        if state != "not-found":
            execute(["systemctl", "--user", "stop", unit])
    elif (existing := deployment_container(store)) is not None:
        # Operate on the verified ID so a replacement using the same name cannot
        # bypass the ownership check between inspect and stop/remove.
        execute(["docker", "stop", "--time", "40", existing["Id"]])
        execute(["docker", "rm", existing["Id"]])
    # Preserve the last verified release if preparing the replacement fails.
    (store.var / "active.yaml").unlink(missing_ok=True)


def follow_logs(store):
    if store.doc["deployment"]["mode"] == "native":
        execute(["journalctl", "--user", "-u", unit_name(store), "-n", "100", "-f"])
    else:
        existing = deployment_container(store)
        if existing is None:
            raise ValueError("此部署没有可查看日志的容器，请先启动。")
        execute(["docker", "logs", "--tail", "100", "--follow", existing["Id"]])


def trigger_sync(store):
    if store.doc["deployment"]["mode"] == "docker":
        container = deployment_container(store)
        state = container.get("State") if container else None
        if container is None or not isinstance(state, dict) or state.get("Running") is not True:
            raise ValueError("请先启动此部署的容器，再触发同步。")
        execute(
            [
                "docker",
                "exec",
                container["Id"],
                "python",
                "/opt/everunfold/deploy/runtime.py",
                "sync",
            ]
        )
        return
    layout = store.runtime / "runtime.yaml"
    if not layout.is_file():
        raise ValueError("请先构建并启动此部署，生成运行配置。")
    execute([sys.executable, ROOT / "deploy/runtime.py", "sync", "--layout", layout])


def publish_plugins(source, target):
    target.mkdir(parents=True, exist_ok=True)
    source = Path(source)
    packages = sorted(p.parent for p in source.glob("*/manifest.json") if p.is_file())
    # Author-owned files use stable names. Replace each tree so deleted files disappear.
    with tempfile.TemporaryDirectory(prefix=".public-plugin-assets-", dir=target) as work:
        staging = Path(work)
        for package in packages:
            assets = package / "assets"
            if assets.is_dir() and not assets.is_symlink():
                shutil.copytree(assets, staging / package.name, symlinks=True)
        for package in packages:
            destination = target / package.name
            destination.mkdir(parents=True, exist_ok=True)
            assets = destination / "assets"
            previous = staging / (package.name + ".old")
            if assets.exists() or assets.is_symlink():
                assets.rename(previous)
            try:
                replacement = staging / package.name
                if replacement.exists():
                    replacement.rename(assets)
            except OSError:
                if previous.exists() or previous.is_symlink():
                    previous.rename(assets)
                raise
    # Older content-addressed entries can still be used by open browser sessions.
    for package in packages:
        files = sorted(package.iterdir(), key=lambda p: (p.name == "manifest.json", p.name))
        for path in files:
            if path.is_symlink() or not path.is_file():
                continue
            destination = target / package.name / path.name
            temp = destination.with_name("." + destination.name + ".new")
            shutil.copy2(path, temp)
            os.replace(temp, destination)


def restart_container(store):
    if store.doc["deployment"]["mode"] != "docker":
        raise ValueError("重启容器仅适用于 Docker 部署。")
    existing = deployment_container(store)
    if existing is None:
        raise ValueError("此部署没有可重启的容器，请先运行 ./setup.sh --docker start。")
    container = existing["Id"]
    execute(["docker", "restart", "--time", "45", container])
    wait_until_ready(store, container)
    release = read(store.var / "active.yaml")
    if release and require_running_release(store, release)["Id"] == container:
        record_ready(store, release)


def start(
    store,
    release,
    *,
    initialize=False,
    foreground=False,
    preserve_frontend_plugins=False,
    preflight=None,
    on_serving=None,
):
    d = store.doc["deployment"]
    directory = store.var / "releases" / release["release"]
    if release.get("mode") != d["mode"]:
        raise ValueError("部署方式已改变，请重新构建。")
    if not (directory / "frontend/.next/BUILD_ID").is_file():
        raise ValueError("缺少前端编译产物，请先构建。")
    workers = os.environ.get(
        "FRONTEND_WORKERS", store.doc["frontend"]["environment"].get("FRONTEND_WORKERS", "1")
    )
    if not re.fullmatch(r"[1-9]|[12][0-9]|3[0-2]", workers):
        raise ValueError("FRONTEND_WORKERS 必须是 1–32 之间的整数。")
    if workers != "1" and not (directory / "frontend/tools/frontend-cluster.ts").is_file():
        raise ValueError("当前前端产物不支持多个运行 worker；请用新版前端源码重新编译。")
    console = store.doc["frontend"]["application"].get("nodes_monitor", {})
    if console.get("allowed_peer_ips") or d.get("EVERUNFOLD_NETWORK_INPUT_CONSOLE_PEERS"):
        schema = directory / "frontend/src/core/config/schema.ts"
        if (
            not schema.is_file()
            or "EVERUNFOLD_FRONTEND_NODES_ALLOWED_PEERS" not in schema.read_text()
        ):
            raise ValueError("当前前端产物不支持节点控制台来源限制，请先完整构建一次。")
    if store.doc["backend"]["environment"].get("EVERUNFOLD_METRICS_TOKEN") and (
        not (backend_directory(store, release) / "app/entrypoints/serve_api.py").is_file()
        or not (directory / "frontend/tools/frontend-metrics.ts").is_file()
    ):
        raise ValueError("当前产物缺少监控模块；请更新前后端源码并完整构建后启动。")
    capacity = capacity_arguments(
        store.doc["backend"]["environment"]
        | {key: os.environ[key] for key in PROCESS_KEYS if key in os.environ}
    )
    if "--autoscale" in capacity and d["mode"] == "docker" and not release.get("celery_autoscale"):
        raise ValueError("当前部署镜像不支持 Celery 自动伸缩；请更新部署仓库后完整构建一次。")
    container = None
    addresses = None
    if d["mode"] == "docker":
        ensure_docker()
        require_image(release["image"])
        ensure_networks(d)
        addresses = resolve_deployment_networks(store, release)
    elif not foreground:
        ensure_native_service()
    for role in ("backend", "frontend"):
        Path(d[role + "_data"]).mkdir(parents=True, exist_ok=True)
    frontend_data = Path(d["frontend_data"])
    with lock(frontend_data / ".plugin-release.lock"):
        if preflight is not None:
            preflight(store, release)
        # Stop before re-pairing. A failed prepare leaves the previous release on disk.
        if not foreground:
            stop(store)
        store.render()
        layout_for(store, release, addresses)
        runtime_action(store, release, "prepare-init" if initialize else "prepare")
        store.import_runtime()
        store.save()
        marker = frontend_data / ".plugin-host.yaml"
        plugins = frontend_data / "plugins"
        if not preserve_frontend_plugins and (
            read(marker).get("release") != release["release"] or not plugins.is_dir()
        ):
            publish_plugins(directory / "plugins", plugins)
            marker.unlink(missing_ok=True)
        if not foreground:
            if d["mode"] == "docker":
                args = [
                    "--name",
                    d["container"],
                    "--restart",
                    "unless-stopped",
                    "--stop-timeout",
                    "45",
                    "--label",
                    "org.everunfold.deployment=" + str(store.path),
                    *runtime_mounts(store, release),
                ]
                for role, key in (("backend", "API_PORT"), ("frontend", "FRONTEND_PORT")):
                    host = addresses[0][role]
                    if host:
                        host = f"[{host}]" if ":" in host else host
                        mapping = (
                            f"{host}:{d[role + '_port']}:{store.doc[role]['environment'][key]}"
                        )
                        args += ["-p", mapping]
                        print(f"[start] {role} 宿主映射 {mapping}", flush=True)
                container = docker_create(d, [*args, release["image"], "serve"])
                execute(["docker", "start", container])
            else:
                install_unit(store)
            write(store.var / "active.yaml", release)
    if foreground:
        if on_serving:
            on_serving()
        runtime_action(store, release, "serve")
        return
    wait_until_ready(store, container)
    record_ready(store, release)
    if not preserve_frontend_plugins and preflight is None:
        from versions import auto_cleanup

        auto_cleanup(store)


def is_ready(store, container):
    if container is not None:
        result = subprocess.run(
            [
                "docker",
                "exec",
                container,
                "python",
                "/opt/everunfold/deploy/runtime.py",
                "health",
            ],
            capture_output=True,
        )
    else:
        result = subprocess.run(
            [
                sys.executable,
                ROOT / "deploy/runtime.py",
                "health",
                "--layout",
                store.runtime / "runtime.yaml",
            ],
            capture_output=True,
        )
    return result.returncode == 0


def wait_until_ready(store, container=None):
    print("[start] 服务已启动，等待两端就绪…", flush=True)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if is_ready(store, container):
            print("[ready] 前端与后端 /health/ready 均通过。", flush=True)
            return
        time.sleep(2)
    raise ValueError(
        "服务已启动，但 120 秒内尚未全部就绪。请运行 ./setup.sh logs 查看同步或启动原因。"
    )


async def probe_document(store):
    from probe import probe

    d = store.doc["deployment"]
    if d["mode"] == "native":
        return [Check(**item) for item in await probe(store.doc, d["backend_source"])]
    with tempfile.TemporaryDirectory(prefix="everunfold-probe-") as temp:
        path = Path(temp)
        write(path / "input.yaml", store.doc)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(ROOT / "deploy/main.py"),
            "_probe",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await process.communicate()
        if process.returncode:
            return [Check("Docker 检测", "error", output.decode(errors="replace")[-5000:])]
        return [Check(**item) for item in json.loads((path / "result.json").read_text())]


def docker_probe(path):
    doc = read(path / "input.yaml")
    d = doc["deployment"]
    ensure_docker()
    ensure_networks(d)
    mirror_args = mirror_build_args(d, bootstrap=True)
    with tempfile.TemporaryDirectory() as temp:
        context = Path(temp)
        image = prepare_context(ROOT, context, mirror_args)
        exists = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
        if exists.returncode:
            execute(
                [
                    "docker",
                    "build",
                    "--progress=plain",
                    *mirror_args,
                    "-t",
                    image,
                    "-f",
                    context / "docker/setup.Dockerfile",
                    context,
                ]
            )
    args = [*mount(path, "/probe", True)]
    if Path(d["backend_source"]).is_dir():
        args += mount(d["backend_source"], "/source/backend", True)
    result = temporary(d, [*args, image, "/probe/input.yaml", "/source/backend"], capture=True)
    (path / "result.json").write_text(json.dumps(json.loads(result)))
