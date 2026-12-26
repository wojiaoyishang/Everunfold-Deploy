"""Prepare a previous release against today's database, configuration and installed plugins."""

import shutil
import sys
import tempfile
from pathlib import Path

import operations
from backend_snapshots import backend_directory, backend_plugin_dirs, valid_release_id
from process_tools import execute
from storage import ROOT, read, write
from versions import _manifest

# Use the destination host's actual parser and SHA-256 checks. Packages absent from the
# candidate remain installed when start() overlays the staged plugin packages.
CHECK_FRONTEND = """
const { readInstalledPlugins } = require('./src/server/plugins/packages.ts');
const { validatePackageSet } = require('./src/core/plugins/runtime/manifest.ts');
const { mkdtemp, rm } = require('node:fs/promises');
const path = require('node:path');
(async () => {
  const work = await mkdtemp(path.join(require('node:os').tmpdir(), 'rollback-'));
  try {
    const installed = await readInstalledPlugins(process.argv[1], path.join(work, 'installed'));
    const staged = await readInstalledPlugins(process.argv[2], path.join(work, 'staged'));
    const errors = [...installed.errors, ...staged.errors];
    if (errors.length) throw new Error('插件包不兼容或损坏 ' + errors.map(e => e.directory).join(', '));
    const replacements = new Map(installed.packages.map(p => [p.manifest.directory, p.manifest]));
    for (const {manifest} of staged.packages) {
      const previous = replacements.get(manifest.directory);
      if (previous && previous.id !== manifest.id) throw new Error('插件目录冲突 ' + manifest.directory);
      replacements.set(manifest.directory, manifest);
    }
    validatePackageSet([...replacements.values()]);
  } finally { await rm(work, {recursive:true,force:true}); }
})().catch(error => { console.error(error.message); process.exitCode=1; });
"""


def _check_plugins(store, candidate, host, backend):
    settings = store.doc["deployment"]
    data = Path(settings["frontend_data"])
    current = read(store.var / "active.yaml") or read(store.var / "ready.yaml")
    local = set(current.get("local_backend_plugins", ()))
    if current and "local_backend_plugins" not in current:
        # Legacy full builds included ignored plugin directories without naming them.
        source = Path(settings["backend_source"])
        if (source / ".git").exists():
            for name in backend_plugin_dirs(backend_directory(store, current)):
                if (
                    execute(
                        ["git", "-C", source, "check-ignore", "-q", "--", f"app/plugins/{name}"],
                        check=False,
                    )
                    == 0
                ):
                    local.add(name)
    if missing := local - backend_plugin_dirs(backend):
        raise ValueError("目标版本缺少本地后端插件 " + "、".join(sorted(missing)))
    live = data / "plugins"
    marker = read(data / ".plugin-host.yaml")
    staged = host / "plugins"
    if marker.get("release") == candidate["release"] and live.is_dir():
        staged = live
    elif marker:
        raise ValueError("当前有独立热更新的插件，请先将这些插件纳入目标构建，避免回退覆盖。")
    for folder in (staged, live):
        if not folder.is_dir() or folder.resolve() != folder:
            raise ValueError(f"插件目录不可用 {folder}")
    check = ["-m", "tools.register_backend_plugins"]
    node = ["--import", "tsx", "-e", CHECK_FRONTEND]
    if candidate["mode"] == "docker":
        args = ["--user", f"{settings['uid']}:{settings['gid']}"]
        # temporary() selects the deployment network. These probes never mount live data writable.
        operations.temporary(
            settings,
            [
                *args,
                "--workdir",
                "/workspace/backend",
                "--entrypoint",
                "/opt/backend/venv/bin/python",
                *operations.mount(backend, "/workspace/backend", True),
                candidate["image"],
                *check,
            ],
        )
        operations.temporary(
            settings,
            [
                *args,
                "--workdir",
                "/workspace/frontend",
                "--entrypoint",
                "node",
                *operations.mount(host / "frontend", "/workspace/frontend", True),
                *operations.mount(live, "/installed", True),
                *operations.mount(staged, "/staged", True),
                candidate["image"],
                *node,
                "/installed",
                "/staged",
            ],
        )
    else:
        execute([backend / ".venv/bin/python", "-B", *check], cwd=backend)
        execute([shutil.which("node") or "node", *node, live, staged], cwd=host / "frontend")


def _preflight(store, candidate):
    if any(read(store.path_for(role)) != store.doc[role] for role in ("backend", "frontend")):
        raise ValueError("保存配置与运行配置不一致。请先核对两者，避免使用错误的数据库。")
    if not (store.runtime / "runtime.yaml").is_file():
        raise ValueError("运行布局缺失，请先检查配置。")
    host = store.var / "releases" / candidate["release"]
    backend = backend_directory(store, candidate)
    for directory in (host / "frontend", backend):
        if directory.resolve() != directory or not directory.is_dir():
            raise ValueError(f"版本目录缺失或无效 {directory}")
    if not (host / "frontend/.next/BUILD_ID").stat().st_size:
        raise ValueError("目标前端缺少有效构建标识")
    print("[rollback] 停服前检查数据库版本、Redis、后端插件及前端插件兼容性。", flush=True)
    if candidate["mode"] == "docker":
        operations.runtime_action(store, candidate, "check")
    else:
        with tempfile.TemporaryDirectory() as work:
            layout = Path(work) / "runtime.yaml"
            operations.layout_for(store, candidate, output=layout)
            execute([sys.executable, ROOT / "deploy/runtime.py", "check", "--layout", layout])
    _check_plugins(store, candidate, host, backend)


def restore(store, pointers, release):
    active, ready = pointers.get("active"), pointers.get("ready")
    if not release:
        candidate = ready if ready and active != ready else pointers.get("rollback")
        if not candidate:
            raise ValueError("没有可回退的健康版本")
        release = candidate.get("backend_release", candidate["release"])
        # A frontend rebuild may reference a shared backend worktree.
        for name in (candidate["release"], release):
            path = store.var / "releases" / name / "release.yaml"
            if path.is_file() and _manifest(path) == candidate:
                release = name
                break
        else:
            raise ValueError("健康版本与磁盘发布记录不符")
    if not valid_release_id(release):
        raise ValueError("版本号无效")
    folder = store.var / "releases" / release
    if folder.resolve() != folder:
        raise ValueError("目标目录不能是符号链接")
    candidate = _manifest(folder / "release.yaml")
    if release not in {candidate.get("backend_release"), candidate["release"]}:
        raise ValueError("目标版本与目录不符")
    if candidate["mode"] != store.doc["deployment"]["mode"]:
        raise ValueError("不能跨部署方式回退")
    if candidate == active and active == ready:
        raise ValueError("目标版本已经运行")
    if candidate["mode"] == "docker":
        image = candidate.get("image")
        if not isinstance(image, str) or not image or image.startswith("-"):
            raise ValueError("目标镜像记录无效")
        existing = operations.deployment_container(store)
        if active and existing and existing["State"]["Running"]:
            operations.require_running_release(store, active)
        elif not active and existing:
            raise ValueError("运行容器缺少发布记录，请先核对实际挂载。")
    print(f"[rollback] 目标版本 {release}。仅切换代码，保留当前配置和数据。", flush=True)
    operations.start(store, candidate, preflight=_preflight)
    if pointers.get("built") in (None, active):
        write(store.var / "built.yaml", candidate)
    elif pointers.get("built") != candidate:
        print("[rollback] 已保留另一个待启动版本，执行 start 前请核对版本列表。")
    print(f"[rollback] {release} 已通过两端就绪检查。")
