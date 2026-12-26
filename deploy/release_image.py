"""Container entrypoint. Managed deployments use the regular runtime; direct Docker
installations persist the deployment document under /config and data under /data.
"""

import os
import subprocess
import sys
from pathlib import Path

import runtime
from configure import defaults
from install_plan import CombinedPlan
from operations import is_ready, publish_plugins
from storage import Store, lock, read, write


def check_volumes(config, data, mounts):
    if str(config) not in mounts or str(data) not in mounts or config.samefile(data):
        raise ValueError("请分别挂载 /config 和 /data 两个持久卷。")
    if (config / "config.yaml").exists():
        if not all((data / role).is_dir() for role in ("backend", "frontend")):
            raise ValueError("已有配置但缺少站点数据。请挂载原 /data 卷。")
        return
    # An interrupted first setup can leave the empty operation lock and a stale code.
    if any(data.iterdir()) or any(
        path.name not in {"var", "install-code"} for path in config.iterdir()
    ):
        raise ValueError("已有实例资料但缺少配置。请恢复原 /config 卷和密钥。")
    var = config / "var"
    if var.exists() and (
        var.is_symlink() or any(path.name != "operation.lock" for path in var.iterdir())
    ):
        raise ValueError("已有运行资料但缺少配置。请恢复原 /config 卷。")


def standalone(action, config=Path("/config"), data=Path("/data"), *, mounts=None):
    if action not in {"install", "serve", "migrate"}:
        raise ValueError("可用命令为 install、serve、migrate。")
    if mounts is None:
        mounts = {line.split()[4] for line in Path("/proc/self/mountinfo").read_text().splitlines()}
    check_volumes(config, data, mounts)
    store = Store(config / "config.yaml")
    with lock(store.var / "operation.lock"):
        if store.path.exists() and not store.original:
            raise ValueError("已挂载的配置为空。请恢复原配置和密钥。")
        if not store.original and action == "migrate":
            raise ValueError("缺少已有配置，无法执行迁移。")
        settings = store.doc["deployment"]
        settings.update(
            backend_source="/workspace/backend",
            frontend_source="/workspace/frontend",
            backend_data=str(data / "backend"),
            frontend_data=str(data / "frontend"),
        )
        if action == "install" or not store.original:
            from web_install import serve

            plan = CombinedPlan(store, "docker", packaged=True)
            status = 0

            def launch(session):
                nonlocal status
                session.stage = 2
                session.detail = "正在检查数据库和配对首个节点。"
                status = run_instance(store, action, plan.kind, session)

            serve(
                plan,
                host="0.0.0.0",
                origin=os.environ.get("EVERUNFOLD_INSTALL_ORIGIN"),
                code_file=None if sys.stdin.isatty() else config / "install-code",
                launch=launch,
            )
            return status
        defaults(store, "docker")
        return run_instance(store, action, "restore")


def run_instance(store, action, kind, session=None):
    settings = store.doc["deployment"]
    for name in ("backend", "frontend"):
        Path(settings[name + "_data"]).mkdir(parents=True, exist_ok=True)
    store.render()
    layout = {
        "backend_root": "/workspace/backend",
        "frontend_root": "/workspace/frontend",
        "backend_config": str(store.path_for("backend")),
        "frontend_config": str(store.path_for("frontend")),
        "backend_data": settings["backend_data"],
        "frontend_data": settings["frontend_data"],
        "python": "/opt/backend/venv/bin/python",
        "node": "node",
    }
    write(store.runtime / "runtime.yaml", layout)
    with runtime.runtime_lock(layout):
        if action == "migrate":
            runtime.run_backend(
                layout, ["-m", "alembic", "-c", "migrations/alembic.ini", "upgrade", "head"]
            )
        if action == "serve" and kind != "create":
            runtime.run_backend(layout, ["deploy/runtime_check.py"])
        runtime.prepare(layout, initialize=kind == "create")
        runtime.register_backend_plugins(layout)
        store.import_runtime()
        store.save()
        publish_plugins("/workspace/plugins", Path(settings["frontend_data"]) / "plugins")
        if action == "serve":
            if session:
                session.watch(lambda: is_ready(store, None))
            return runtime.supervise(layout)
        print("准备完成。以相同卷和网络运行 serve 启动服务。", flush=True)
    return 0


def main():
    # The deployment assistant supplies the runtime layout and manages mounts.
    if Path("/config/runtime.yaml").is_file():
        return runtime.main()
    action = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if action == "health":
        layout = read(Path("/config/var/runtime/runtime.yaml"))
        if not layout:
            return 1
        return runtime.health(layout)
    return standalone(action)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except (OSError, ValueError) as exc:
        sys.exit(f"启动失败。{exc}")
