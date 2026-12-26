"""Prepare a prebuilt candidate using the deployment mode in the saved config.

Caller holds the deployment operation lock. Migration, start and health checks
are deliberately separate, exactly as for operations.build().
"""

import hashlib
import json
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import venv
from pathlib import Path

import operations
from backend_snapshots import (
    backend_directory,
    backend_plugin_dirs,
    copy_local_backend_plugins,
    plugin_tree_digest,
)
from config_probes import expected_revision
from process_tools import execute
from storage import read

ORIGIN = "https://github.com/wojiaoyishang/Everunfold-Deploy/releases"
FORMAT = "everunfold-release/v1"
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9][A-Za-z0-9.-]*)?")
DIGEST = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
MANIFEST_LIMIT = 1024 * 1024


def install_release(store, version="latest", *, source=None, manifest_sha256=None):
    """Download a version (or read a local directory), verify and set built.yaml only."""
    mode = store.doc["deployment"]["mode"]
    arch = architecture()
    version = validate_version(version or "latest")
    store.var.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix=".release-", dir=store.var) as temp:
        target = Path(temp)
        manifest = fetch_manifest(version, arch, source, manifest_sha256, target)
        package = manifest["packages"][mode]
        name = package_name(mode, arch)
        print(f"[release] {manifest['version']} · {mode} · linux/{arch} · {name}", flush=True)
        archive = fetch_asset(source, manifest["version"], name, target, package["size"])
        if archive.stat().st_size != package["size"] or sha256(archive) != package["sha256"]:
            raise ValueError("发行包大小或 SHA-256 校验失败，请重新下载。")
        return prepare_candidate(store, manifest, archive)


def architecture():
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine())
    if not arch or sys.platform != "linux":
        raise ValueError("预构建包仅支持 Linux x86_64 和 aarch64，请使用源码构建。")
    return arch


def validate_version(value):
    if not isinstance(value, str) or (
        value != "latest" and (len(value) > 80 or not TAG.fullmatch(value))
    ):
        raise ValueError("版本号应为 latest 或 v1.2.3 这样的发布标签。")
    return value


def package_name(mode, arch):
    return f"everunfold-{mode}-linux-{arch}.tar.gz"


def manifest_name(arch):
    return f"everunfold-linux-{arch}.json"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch_asset(source, version, name, target, limit):
    destination = target / name
    if source:
        path = Path(source) / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            raise ValueError(f"本地发行文件缺失或大小不符：{name}")
        return path
    endpoint = "latest/download" if version == "latest" else f"download/{version}"
    print(f"[release] 正在下载 {name}", flush=True)
    try:
        with urllib.request.urlopen(f"{ORIGIN}/{endpoint}/{name}", timeout=90) as response:
            if not response.geturl().startswith("https://"):
                raise ValueError("发行包下载地址必须使用 HTTPS。")
            with destination.open("xb") as stream:
                while block := response.read(1024 * 1024):
                    if stream.tell() + len(block) > limit:
                        raise ValueError(f"发行文件超出预期大小：{name}")
                    stream.write(block)
    except (OSError, urllib.error.URLError) as exc:
        code = getattr(exc, "code", None)
        if code == 404:
            raise ValueError(f"未找到 {version} 的 {name}，请核对发布版本或改用源码构建。") from exc
        raise ValueError(f"下载 {name} 失败，请检查 GitHub Releases 连接并重试。") from exc
    return destination


def fetch_manifest(version, arch, source, manifest_sha256, target):
    path = fetch_asset(source, version, manifest_name(arch), target, MANIFEST_LIMIT)
    if manifest_sha256 and sha256(path) != manifest_sha256:
        raise ValueError("发行清单 SHA-256 与指定值不符。")
    try:
        doc = json.loads(path.read_text())
        if (
            doc["format"] != FORMAT
            or doc["platform"] != f"linux/{arch}"
            or not TAG.fullmatch(validate_version(doc["version"]))
            or version not in ("latest", doc["version"])
            or not DIGEST.fullmatch(doc["contracts_sha256"])
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", doc["schema_revision"])
            or set(doc["revisions"]) != {"deploy", "backend", "frontend"}
            or not all(COMMIT.fullmatch(commit) for commit in doc["revisions"].values())
        ):
            raise ValueError
        for mode in ("native", "docker"):
            item = doc["packages"][mode]
            if (
                item["file"] != package_name(mode, arch)
                or not DIGEST.fullmatch(item["sha256"])
                or type(item["size"]) is not int
                or not 0 < item["size"] < 2**31
            ):
                raise ValueError
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", doc["packages"]["docker"]["image_id"]):
            raise ValueError
        if not re.fullmatch(r"[0-9]+\.[0-9]+", doc["packages"]["native"]["glibc"]):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("发行清单格式、版本或系统架构不符。") from exc
    return doc


def unpack_native(archive, directory, glibc):
    if sys.version_info[:2] != (3, 12) or sys.implementation.name != "cpython":
        raise ValueError("原生发行包需要 CPython 3.12。")
    libc, version = platform.libc_ver()
    if libc != "glibc" or tuple(map(int, version.split("."))) < tuple(map(int, glibc.split("."))):
        raise ValueError(f"此原生发行包需要 glibc {glibc} 或更高版本。")
    node = execute(["node", "--version"], capture=True)
    if not re.fullmatch(r"v22\.\d+\.\d+", node) or tuple(map(int, node[1:].split("."))) < (
        22,
        15,
        1,
    ):
        raise ValueError("原生发行包需要 Node.js 22.15.1 或更新的 22.x。")

    def allowed(member, dest):
        if member.name.split("/", 1)[0] not in ("backend", "frontend", "plugins", "python"):
            raise ValueError(f"发行包包含无效路径：{member.name}")
        return tarfile.data_filter(member, dest)

    try:
        with tarfile.open(archive, "r:gz") as stream:
            stream.extractall(directory, filter=allowed)
    except (tarfile.TarError, EOFError) as exc:
        raise ValueError("原生发行包损坏或包含不可用的链接。") from exc
    # CI paths in pyvenv.cfg and console-script shebangs are not portable. The
    # supervisor calls python -m, so only the site packages need to be shipped.
    env = directory / "backend/.venv"
    env.mkdir()
    venv.EnvBuilder(symlinks=True).create(env)
    packages = env / "lib/python3.12/site-packages"
    packages.rmdir()
    (directory / "python").rename(packages)
    execute([env / "bin/python", "-B", "-I", "-c", "import asyncpg,celery,fastapi,uvicorn"])


def unpack_docker(archive, directory, image, system):
    operations.ensure_docker()
    execute(["docker", "image", "load", "--input", archive])
    target = execute(
        ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", image],
        capture=True,
    )
    if target != system:
        raise ValueError("Docker 镜像架构不符。")
    # Never execute a container to extract its files. The normal supervisor
    # mounts these copies, which can also contain private server-side plugins.
    container = execute(["docker", "create", "--network", "none", image], capture=True)
    try:
        execute(["docker", "cp", f"{container}:/workspace/.", directory])
    finally:
        execute(["docker", "rm", "-v", container])


def validate_payload(directory, doc):
    frontend = directory / "frontend"
    lock = frontend / "contracts.lock.json"
    required = [
        lock,
        frontend / ".next/BUILD_ID",
        frontend / "tools/plugins/run.mts",
        frontend / "node_modules/next/package.json",
        directory / "backend/deploy/runtime_check.py",
    ]
    if (
        not (directory / "plugins").is_dir()
        or not all(path.is_file() and path.stat().st_size > 0 for path in required)
        or sha256(lock) != doc["contracts_sha256"]
        or expected_revision(directory / "backend") != doc["schema_revision"]
    ):
        raise ValueError("发行包缺少所需文件，或接口契约、迁移版本与清单不一致。")


def add_private_plugins(store, directory):
    settings = store.doc["deployment"]
    source, target = Path(settings["backend_source"]), directory / "backend"
    current = read(store.var / "active.yaml") or read(store.var / "ready.yaml") or {}
    old = backend_directory(store, current) if current else target
    # An application with no source checkout can keep plugins in persistent
    # data. Never let a private package replace a bundled package or vice versa.
    private_root = Path(settings["backend_data"]) / "private-plugins"
    bundled = backend_plugin_dirs(target)
    local = set()
    if private_root.exists():
        for plugin in sorted(private_root.glob("*/plugin.py")):
            name = plugin.parent.name
            if (
                name in bundled
                or not re.fullmatch("[a-z][a-z0-9_]*", name)
                or private_root.is_symlink()
                or plugin.parent.is_symlink()
            ):
                raise ValueError(f"本地后端插件名称冲突或目录无效：{name}")
            plugin_tree_digest(plugin.parent, source_copy=True)
            shutil.copytree(
                plugin.parent,
                target / "app/plugins" / name,
                ignore=shutil.ignore_patterns(".*", "__pycache__", "*.pyc"),
            )
            local.add(name)
    previous = set(current.get("local_backend_plugins", []))
    if source.is_dir() and (source / ".git").exists():
        for name in backend_plugin_dirs(source) & (bundled | local):
            ignored = execute(
                ["git", "-C", source, "check-ignore", "-q", "--", f"app/plugins/{name}"],
                check=False,
            )
            if ignored != 1:
                raise ValueError(f"忽略的后端插件与其它插件同名，或无法确认插件来源：{name}")
        local.update(copy_local_backend_plugins(source, target, old, current))
    elif current and "local_backend_plugins" not in current:
        previous.update(backend_plugin_dirs(old) - bundled)
    missing = previous - local
    if missing:
        raise ValueError(
            "缺少上个版本的本地后端插件或与内置插件同名：" + "、".join(sorted(missing))
        )
    return sorted(local)


def prepare_candidate(store, manifest, archive):
    mode = store.doc["deployment"]["mode"]
    directory = operations.release_directory(store)
    candidate = {
        "mode": mode,
        "release": directory.name,
        "version": manifest["version"],
        "revisions": manifest["revisions"],
        "contracts_sha256": manifest["contracts_sha256"],
        "schema_revision": manifest["schema_revision"],
        "platform": manifest["platform"],
        "package_sha256": manifest["packages"][mode]["sha256"],
        "dirty": {"backend": False, "frontend": False},
    }
    try:
        if mode == "native":
            unpack_native(archive, directory, manifest["packages"]["native"]["glibc"])
        else:
            image = manifest["packages"]["docker"]["image_id"]
            unpack_docker(archive, directory, image, manifest["platform"])
            candidate.update(image=image, celery_autoscale=True, network_inputs=True)
        validate_payload(directory, manifest)
        private = add_private_plugins(store, directory)
        candidate.update(
            local_backend_plugins=private,
            local_backend_digests={
                key: plugin_tree_digest(directory / "backend/app/plugins" / key) for key in private
            },
        )
        return operations.save_build(store, directory, candidate)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
