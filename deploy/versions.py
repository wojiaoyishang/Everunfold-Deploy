"""Version inventory, opt-in cleanup and rollback. Call under the instance operation lock."""

import hashlib
import json
import os
import re
import shutil
import stat
import time
from collections import defaultdict
from pathlib import Path

from backend_snapshots import valid_release_id, validate_snapshot_mounts
from process_tools import execute
from storage import read, write

POINTERS = {"active": "已启动", "ready": "已就绪", "rollback": "可回退", "built": "已构建"}
OWN_ID = re.compile(r"\d{8}T\d{6}-[a-f0-9]{6}")


def disk_space(store, *, building=False):
    path = store.var / "releases"
    if path.resolve() != path:
        raise ValueError("版本根目录异常")
    while not path.exists():
        path = path.parent
    settings = store.doc["deployment"]
    minimum = os.environ.get("EVERUNFOLD_MIN_FREE_MIB", str(settings.get("min_free_mib", "2048")))
    if not re.fullmatch(r"[1-9][0-9]{0,8}", minimum):
        raise ValueError("请使用正整数设置构建前最少可用空间（MiB）。")
    usage = shutil.disk_usage(path)
    print(f"[versions] {path} 可用 {_size(usage.free)}，构建前至少需要 {minimum} MiB。")
    if building and usage.free < int(minimum) * 1024**2:
        raise ValueError("发布目录空间不足，已停止构建。运行 ./setup.sh cleanup 预览安全清理范围。")
    if usage.free < max(usage.total * 0.15, int(minimum) * 2 * 1024**2):
        print("[versions] 发布目录可用空间偏低，请检查版本、缓存及磁盘占用。")


def release_directory(store):
    disk_space(store, building=True)
    release = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + os.urandom(3).hex()
    directory = store.var / "releases" / release
    directory.mkdir(parents=True)
    print(f"[build] Everunfold {release}；输出目录 {directory}", flush=True)
    return directory


def save_build(store, directory, manifest):
    write(directory / "release.yaml", manifest)
    record_inventory(store, directory)
    write(store.var / "built.yaml", manifest)
    print("[build] 构建成功；尚未替换运行中的服务。", flush=True)
    return manifest


def _ready_history(store):
    path = store.var / "ready-history.yaml"
    if path.is_symlink():
        raise ValueError("就绪历史记录不能是符号链接")
    names = read(path).get("releases", [])
    if not isinstance(names, list) or not all(valid_release_id(name) for name in names):
        raise ValueError("就绪历史记录无效，请检查 ready-history.yaml")
    return names


def record_ready(store, release):
    """Remember distinct healthy hosts, even across failed builds and backend-only updates."""
    path = store.var / "ready.yaml"
    previous = read(path)
    if previous != release:
        if previous:
            write(store.var / "rollback.yaml", previous)
        write(path, release)
    try:
        names = [release["release"]]
        if previous:
            names.append(previous["release"])
        history = list(dict.fromkeys([*names, *_ready_history(store)]))[:999]
        write(store.var / "ready-history.yaml", {"releases": history})
    except (OSError, ValueError) as error:
        print(f"[versions] 服务已就绪，未能保存版本历史。{error}")


def _tree(root, *, allow_git=False):
    """Count allocated blocks and track additions, replacements and edits without following links."""
    digest = hashlib.sha256()
    shared = set()

    def visit(path):
        size = 0
        with os.scandir(path) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                info = entry.stat(follow_symlinks=False)
                key = info.st_dev, info.st_ino
                if (entry.name == ".git" and not allow_git) or not (
                    stat.S_ISDIR(info.st_mode)
                    or stat.S_ISREG(info.st_mode)
                    or stat.S_ISLNK(info.st_mode)
                ):
                    raise ValueError("含工作树或非普通文件")
                if stat.S_ISDIR(info.st_mode):
                    size += visit(entry.path)
                if key not in shared:
                    size += info.st_blocks * 512
                    if info.st_nlink > 1:
                        shared.add(key)
                digest.update(os.fsencode(entry.path) + b"\0")
                digest.update(f"{key}:{info.st_mode}:{info.st_size}:{info.st_ctime_ns}\n".encode())
        return size

    return visit(root), digest.hexdigest()


def _receipt(store, directory):
    return store.var / "inventory" / (directory.name + ".yaml")


def record_inventory(store, directory):
    """Only newly built, known trees can ever be eligible for deletion."""
    try:
        receipt = _receipt(store, directory)
        if receipt.parent.resolve() != receipt.parent:
            raise ValueError("版本记录目录异常")
        _, signature = _tree(directory)
        write(receipt, {"instance": str(store.path), "signature": signature})
    except (OSError, ValueError) as error:
        print(f"[versions] {directory.name} 将保留，无法记录文件清单。{error}")


def _manifest(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"无法确认版本记录 {path}")
    release = read(path)
    if (
        not isinstance(release.get("revisions", {}), dict)
        or release.get("mode") not in ("docker", "native")
        or any(
            not valid_release_id(release.get(key))
            for key in ("release", "backend_release")
            if key == "release" or key in release
        )
    ):
        raise ValueError(f"版本记录无效 {path}")
    return release


def _pointers(store):
    return {
        key: _manifest(path)
        for key in POINTERS
        if (path := store.var / f"{key}.yaml").exists() or path.is_symlink()
    }


def _docker_mounts():
    # Stopped containers can be restarted with their original mounts.
    ids = execute(["docker", "container", "ls", "-aq", "--no-trunc"], capture=True).split()
    for start in range(0, len(ids), 64):
        batch = ids[start : start + 64]
        lines = execute(
            ["docker", "container", "inspect", "--format", "{{json .Mounts}}", *batch],
            capture=True,
        ).splitlines()
        if len(lines) != len(batch):
            raise ValueError("无法确认 Docker 挂载")
        for line in lines:
            mounts = json.loads(line)
            if not isinstance(mounts, list):
                raise ValueError("Docker 挂载记录无效")
            for mount in mounts:
                if mount.get("Source"):
                    yield Path(mount["Source"]).resolve()


def _protected(store, manifests, keep):
    settings = store.doc["deployment"]
    labels = defaultdict(list)
    for key, item in _pointers(store).items():
        for version in {item["release"], item.get("backend_release", item["release"])}:
            labels[version].append(POINTERS[key])
    paths = {store.path, store.runtime, store.backup_path}
    for role in ("backend", "frontend"):
        for kind in ("data", "source"):
            path = Path(settings[f"{role}_{kind}"])
            if not path.is_absolute():
                raise ValueError("无法确认源码、数据目录")
            paths.add(path.resolve())
    if settings["mode"] == "docker" or any(m["mode"] == "docker" for m in manifests.values()):
        paths.update(_docker_mounts())
    layout = read(store.runtime / "runtime.yaml")
    for key in ("frontend_root", "backend_root"):
        if layout.get(key):
            paths.add(Path(layout[key]).resolve())
    for name, item in manifests.items():
        if item.get("backend_release") == name:
            labels[name].append("独立后端工作树")
        for ref in {item["release"], item.get("backend_release", name)} - {name}:
            labels[ref].append(f"被 {name} 引用")
    for name in _ready_history(store)[:keep]:
        labels[name].append("近期就绪版本")
    for name in sorted((k for k in manifests if OWN_ID.fullmatch(k)), reverse=True)[:keep]:
        labels[name].append("近期版本")
    for directory in (store.var / "releases").iterdir():
        if any(directory.is_relative_to(p) or p.is_relative_to(directory) for p in paths):
            labels[directory.name].append("数据、配置或运行挂载")
    return labels


def _eligible(store, directory, signature):
    if not OWN_ID.fullmatch(directory.name):
        return "无法确认目录归属"
    receipt = _receipt(store, directory)
    if receipt.resolve() != receipt or not receipt.is_file():
        return "未记录文件清单"
    if read(receipt) != {"instance": str(store.path), "signature": signature}:
        return "文件或归属已变化"
    return ""


def _size(value):
    return f"{value / (1024**2):,.1f} MiB"


def _scan(store, keep):
    root = store.var / "releases"
    if root.resolve() != root or store.var != store.root / "var":
        raise ValueError("版本根目录异常")
    if not root.exists():
        return []
    manifests, errors = {}, {}
    for directory in root.iterdir():
        try:
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("非普通目录")
            item = _manifest(directory / "release.yaml")
            if directory.name not in {item.get("backend_release"), item["release"]}:
                raise ValueError("目录与发布记录不符")
            manifests[directory.name] = item
        except (OSError, ValueError) as error:
            errors[directory.name] = str(error)
    try:
        labels = _protected(store, manifests, keep)
    except (ValueError, OSError, RuntimeError) as error:
        print(f"[versions] 无法确认受保护版本，暂停清理。{error}")
        labels = defaultdict(lambda: ["引用未确认"])
    rows = []
    for directory in sorted(root.iterdir(), reverse=True):
        name = directory.name
        reasons = labels[name]
        size = 0
        try:
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("非普通目录")
            validate_snapshot_mounts(store.root, directory)
            size, signature = _tree(directory, allow_git=True)
            if name in errors:
                reasons.append(errors[name])
            elif not reasons and (issue := _eligible(store, directory, signature)):
                reasons.append(issue)
        except (OSError, ValueError, RuntimeError) as error:
            reasons.append(str(error))
        rows.append((directory, manifests.get(name, {}), size, reasons))
    return rows


def _retention(store, keep):
    value = str(store.doc["deployment"].get("keep_releases", "3") if keep is None else keep)
    if not re.fullmatch(r"[1-9][0-9]{0,2}", value):
        raise ValueError("保留版本数必须为 1–999。")
    return int(value)


def list_versions(store):
    disk_space(store)
    rows = _scan(store, _retention(store, None))
    for path, release, size, reasons in rows:
        rev = release.get("revisions", {})
        print(
            f"{path.name}  {_size(size)}  {release.get('mode', '未知')}  {release.get('version', '源码')}  "
            f"前端 {str(rev.get('frontend', '-'))[:12]}  后端 {str(rev.get('backend', '-'))[:12]}  "
            + ("、".join(reasons) or "可清理")
        )
    print(f"共 {len(rows)} 个目录，可统计的版本占用 {_size(sum(row[2] for row in rows))}。")
    settings = store.doc["deployment"]
    for label, path in (
        ("构建目录", store.var / "build"),
        ("npm 与契约缓存", Path(settings["frontend_data"]) / "npm-cache"),
    ):
        if path.is_dir() and not path.is_symlink():
            try:
                print(f"{label}  {_size(_tree(path)[0])}  {path}")
            except (OSError, ValueError):
                print(f"{label}  无法确认占用  {path}")
    return rows


def cleanup(store, *, apply=False, keep=None):
    """Preview by default. Revalidate each directory through its original parent before removal."""
    rows = _scan(store, _retention(store, keep))
    reclaimed = 0
    for directory, _, size, reasons in rows:
        if reasons:
            print(f"保留 {directory.name}  {'、'.join(reasons)}")
            continue
        if apply:
            if not shutil.rmtree.avoids_symlink_attacks:
                raise ValueError("当前平台不支持安全清理")
            fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                identity = directory.lstat()
                validate_snapshot_mounts(store.root, directory)
                if not stat.S_ISDIR(identity.st_mode) or _eligible(
                    store, directory, _tree(directory)[1]
                ):
                    raise ValueError("版本目录在检查后发生变化，已停止清理")
                if not os.path.samestat(
                    identity, os.stat(directory.name, dir_fd=fd, follow_symlinks=False)
                ):
                    raise ValueError("版本目录在检查后发生变化，已停止清理")
                shutil.rmtree(directory.name, dir_fd=fd)
                _receipt(store, directory).unlink()
            finally:
                os.close(fd)
        print(f"{'已清理' if apply else '可清理'} {directory.name}  {_size(size)}")
        reclaimed += size
    print(f"{'已处理' if apply else '预计可释放'} {_size(reclaimed)}。")
    return reclaimed


def auto_cleanup(store):
    if str(store.doc["deployment"].get("auto_cleanup", "0")) != "1":
        return
    try:
        cleanup(store, apply=True)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"[versions] 部署已就绪，清理未完成。{error}")


def rollback(store, release=None):
    from version_rollback import restore

    restore(store, _pointers(store), release)
