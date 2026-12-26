"""CLI for installing prebuilt releases or staging a candidate for an existing deployment."""

import argparse
import asyncio
import json
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import operations
from config_model import Check
from configure import defaults
from install_plan import CombinedPlan
from release_packages import install_release
from storage import Store, lock, write


def bind_probe(plan, candidate):
    """Check from the same network and revision as the selected application."""
    previous = plan.form.probe
    store = plan.store
    settings = store.doc["deployment"]
    backend = store.var / "releases" / candidate["release"] / "backend"

    async def probe():
        if plan.mode == "native":
            source = settings["backend_source"]
            settings["backend_source"] = str(backend)
            try:
                return await previous()
            finally:
                settings["backend_source"] = source

        # Probe from the actual runtime network without building a probe image.
        fields = plan.form.get

        redis = urlsplit(fields("redis"))
        env = {
            "DATABASE_URL": fields("database"),
            "REDIS_URL": fields("redis"),
            "CELERY_BROKER_URL": fields("broker") or redis._replace(path="/1").geturl(),
            "CELERY_RESULT_BACKEND_URL": fields("result") or redis._replace(path="/2").geturl(),
        }
        with tempfile.TemporaryDirectory(dir=store.var) as temp:
            path = Path(temp) / "input.yaml"
            write(path, {"backend": {"environment": env}})
            await asyncio.to_thread(operations.ensure_networks, settings)
            result = await asyncio.to_thread(
                operations.temporary,
                settings,
                [
                    "--entrypoint",
                    "python",
                    "--user",
                    settings["uid"] + ":" + settings["gid"],
                    *operations.mount(path, "/probe.yaml", True),
                    candidate["image"],
                    "/opt/everunfold/deploy/probe.py",
                    "/probe.yaml",
                    "/workspace/backend",
                ],
                capture=True,
            )
        return [Check(**item) for item in json.loads(result)]

    plan.form.probe = probe


def main(argv=None):
    parser = argparse.ArgumentParser(description="从 GitHub Releases 或本机目录安装 Everunfold")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--native", action="store_true")
    mode.add_argument("--docker", action="store_true")
    parser.add_argument("action", choices=["install", "update"])
    parser.add_argument("--version", default="latest")
    parser.add_argument("--source", type=Path, help="含发行清单和对应归档的本机目录")
    parser.add_argument("--manifest-sha256", help="指定发行清单 SHA-256")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3080)
    parser.add_argument("--origin")
    parser.add_argument("--foreground", action="store_true")
    args = parser.parse_args(argv)
    store = Store()
    selected = "native" if args.native else "docker" if args.docker else None
    if store.original and selected and store.doc["deployment"]["mode"] != selected:
        raise ValueError("所选发行包类型与已保存的部署方式不符。")
    if args.action == "update" and not store.original:
        raise ValueError("没有已保存的部署配置。请先执行 install。")
    selected = selected or store.doc["deployment"].get("mode", "docker")
    if args.action == "update":
        defaults(store, selected)
    if args.foreground and (selected != "native" or args.action != "install"):
        raise ValueError("--foreground 只用于原生首次安装。")
    with lock(store.var / "operation.lock"):
        if args.action == "install":
            from web_install import serve

            plan = CombinedPlan(store, selected, packaged=True)
            if selected == "native" and not args.foreground:
                operations.ensure_native_service()
        candidate = install_release(
            store,
            args.version,
            source=args.source,
            manifest_sha256=args.manifest_sha256,
        )
        if args.action == "update":
            print("新版本已就绪。请备份并检查迁移版本，再用 ./setup.sh start 切换。")
            return
        bind_probe(plan, candidate)

        def launch(session):
            session.stage = 2
            session.detail = "正在检查数据库、配对并启动已下载的版本。"
            operations.start(
                store,
                candidate,
                initialize=plan.kind == "create",
                foreground=args.foreground,
                on_serving=(lambda: session.watch(lambda: operations.is_ready(store, None)))
                if args.foreground
                else None,
            )
            session.detail = "服务已就绪。请登录后台检查首个节点。"

        serve(plan, host=args.host, port=args.port, origin=args.origin, launch=launch)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(f"发行包安装失败。{exc}") from None
