"""Stage backend code and retire legacy snapshots after a successful release switch."""

import os
import re
import shutil
import stat
from pathlib import Path

from process_tools import execute
from storage import read


def snapshot_backend(source, target):
    target.mkdir(parents=True)
    for name in (
        "app",
        "tools",
        "deploy",
        "migrations",
        "init.database.py",
        "pyproject.toml",
        "uv.lock",
        "README.md",
    ):
        path = Path(source) / name
        if path.is_dir():
            shutil.copytree(
                path,
                target / name,
                symlinks=True,
                ignore=shutil.ignore_patterns(".venv", "__pycache__", "*.pyc"),
            )
        elif path.exists():
            shutil.copy2(path, target / name)


def valid_release_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value))


def backend_directory(store, release):
    version = release.get("backend_release", release.get("release"))
    if not valid_release_id(version):
        raise ValueError("后端发布版本记录无效，请先执行完整构建。")
    return store.var / "releases" / version / "backend"


def backend_plugin_dirs(root):
    return {path.parent.name for path in (root / "app/plugins").glob("*/plugin.py")}


def copy_local_backend_plugins(source, target, active_backend, active):
    target_plugins = backend_plugin_dirs(target)
    local = set()
    for name in backend_plugin_dirs(source) - target_plugins:
        relative = f"app/plugins/{name}"
        result = execute(["git", "-C", source, "check-ignore", "-q", "--", relative], check=False)
        if result == 0:
            local.add(name)
        elif result != 1:
            raise ValueError(f"无法检查本地后端插件是否被 Git 忽略：{source / relative}")
    absent = backend_plugin_dirs(active_backend) - local - target_plugins
    previous_local = active.get("local_backend_plugins")
    if absent and previous_local is None:
        # Legacy snapshots included local plugins but did not record them separately.
        revision = active.get("revisions", {}).get("backend", "")
        previous_local = absent
        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
            tree = ["git", "-C", source, "ls-tree", "-r", "--name-only", revision]
            committed = execute(
                [*tree, "--", "app/plugins"],
                capture=True,
            ).splitlines()
            previous_local = {
                name for name in absent if f"app/plugins/{name}/plugin.py" not in committed
            }
    missing = absent.intersection(previous_local or ())
    if missing:
        raise ValueError(
            "后端源码缺少已发布的本地插件："
            + "、".join(sorted(missing))
            + "。请恢复这些插件；如需移除，请使用完整构建。"
        )

    def ignore(path, names):
        skipped = {
            name
            for name in names
            if name.startswith(".") or name == "__pycache__" or name.endswith(".pyc")
        }
        for name in set(names) - skipped:
            child = Path(path) / name
            if child.is_symlink() or not (child.is_dir() or child.is_file()):
                raise ValueError(f"本地后端插件只能包含普通文件和目录：{child}")
        return skipped

    for name in sorted(local):
        relative = Path("app/plugins") / name
        path = source / relative
        destination = target / relative
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]*", name)
            or any(item.is_symlink() for item in (path, path.parent, path.parent.parent))
            or any(
                item.is_symlink()
                for item in (destination, destination.parent, destination.parent.parent)
            )
            or destination.exists()
        ):
            raise ValueError(f"无法安全纳入本地后端插件：{path}")
        shutil.copytree(path, destination, symlinks=True, ignore=ignore)
    return sorted(local)


def validate_snapshot_mounts(root, target):
    # Unlike is_mount(), mountinfo also shows bind mounts on the same filesystem.
    lines = Path("/proc/self/mountinfo").read_text().splitlines()
    if not lines:
        raise ValueError("无法确认当前挂载。")
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            raise ValueError("无法确认当前挂载。")
        mountpoint = Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4]))
        if mountpoint.is_relative_to(root) and (
            mountpoint.is_relative_to(target) or target.is_relative_to(mountpoint)
        ):
            raise ValueError("旧快照或其目录存在独立挂载。")


def validate_snapshot_tree(target, protected):
    def identity(info):
        return info.st_dev, info.st_ino

    def fail_walk(error):
        raise error

    identities = {identity(path.stat()) for path in protected if path.exists()}
    if any(identity(path.stat()) in identities for path in (target, *target.parents)):
        raise ValueError("旧快照与受保护目录共享路径。")
    for directory, dirs, files in os.walk(target, onerror=fail_walk):
        for name in (*dirs, *files):
            info = (Path(directory) / name).lstat()
            if (
                name == ".git"
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                or identity(info) in identities
            ):
                raise ValueError("旧快照包含 Git、受保护路径或非普通文件。")


def cleanup_legacy_backend_snapshot(store, previous, current):
    if "backend_release" in previous:
        return
    target = backend_directory(store, previous)
    try:
        if (
            store.var != store.root / "var"
            or target.resolve(strict=True) != target
            or not target.is_dir()
            or not shutil.rmtree.avoids_symlink_attacks
        ):
            raise ValueError("旧快照不是此实例下的普通发布目录。")
        marker = target.parent / "release.yaml"
        if marker.is_symlink() or not marker.is_file() or read(marker) != previous:
            raise ValueError("无法确认旧快照属于这次替换的发布版本。")

        active_path, built_path = (store.var / name for name in ("active.yaml", "built.yaml"))
        if any(path.is_symlink() or not path.is_file() for path in (active_path, built_path)):
            raise ValueError("无法确认已保存的发布记录。")
        active, built = read(active_path), read(built_path)
        if active != current:
            raise ValueError("运行版本记录已变更。")
        protected = {store.path, store.runtime}
        for release in (active, built):
            backend = backend_directory(store, release).resolve()
            if backend == target:
                return
            version = release.get("release")
            if not valid_release_id(version):
                raise ValueError("无法确认已保存的发布记录。")
            release_path = store.var / "releases" / version
            protected.update({backend, release_path / "frontend", release_path / "plugins"})
        settings = store.doc["deployment"]
        for role in ("backend", "frontend"):
            for kind in ("source", "data"):
                path = settings.get(f"{role}_{kind}")
                if not isinstance(path, str) or not Path(path).is_absolute():
                    raise ValueError("无法确认配置中的源码或数据路径。")
                protected.add(Path(path))
        protected = {path.resolve() for path in protected}
        if any(target.is_relative_to(path) or path.is_relative_to(target) for path in protected):
            raise ValueError("旧快照与运行产物、源码或数据目录重叠。")

        validate_snapshot_mounts(store.root, target)
        parent_stat, target_stat = target.parent.stat(), target.stat()
        validate_snapshot_tree(target, protected)
        parent_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if (
                target.resolve(strict=True) != target
                or not os.path.samestat(os.fstat(parent_fd), parent_stat)
                or not os.path.samestat(
                    os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False), target_stat
                )
            ):
                raise ValueError("检查后旧快照目录已变更。")
            shutil.rmtree(target.name, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"[backend] 旧后端快照未能清理：{target}；{error}", flush=True)
    else:
        print(f"[backend] 已清理替换下来的旧后端快照：{target}", flush=True)
