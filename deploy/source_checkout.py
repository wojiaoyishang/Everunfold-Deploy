"""Locate and update frontend/backend source checkouts without overriding local changes."""

import os
import shlex
import subprocess
from pathlib import Path

from process_tools import execute


def repository(url):
    return url.rstrip("/").removesuffix(".git").replace("git@github.com:", "https://github.com/")


def pull_source(path):
    git = ["git", "-C", path]
    branch = execute([*git, "symbolic-ref", "--quiet", "HEAD"], capture=True, check=False)
    if not branch:
        raise ValueError(f"源码目录未检出分支，无法自动拉取：{path}。请切换到要更新的分支。")
    key = f"branch.{branch.removeprefix('refs/heads/')}.mergeOptions"
    configured = execute([*git, "config", "--default", "", "--get", key], capture=True)
    try:
        options = shlex.split(configured)
    except ValueError as error:
        raise ValueError(f"Git 配置 {key} 无法解析，请自行处理。") from error
    if "--" in options or "--end-of-options" in options:
        raise ValueError(f"Git 配置 {key} 含有选项终止符，无法安全自动拉取。")
    # Pull does not accept --no-overwrite-ignore, but its merge subprocess does.
    env = {
        **os.environ,
        "EVERUNFOLD_GIT_MERGE_OPTIONS": shlex.join(
            [*options, "--ff-only", "--no-overwrite-ignore"]
        ),
    }
    execute(
        [
            *git,
            f"--config-env={key}=EVERUNFOLD_GIT_MERGE_OPTIONS",
            "pull",
            "--ff-only",
            "--no-rebase",
            "--no-autostash",
            "--no-squash",
        ],
        env=env,
    )


def require_source_files(role, path):
    required = {
        "backend": ("pyproject.toml", "uv.lock", "deploy/runtime_check.py"),
        "frontend": ("package-lock.json", "contracts.lock.json", "tools/plugins/run.mts"),
    }
    for name in required[role]:
        if not (path / name).is_file():
            raise ValueError(f"{role} 源码缺少 {name}，请检查目录和版本。")


def update_sources(store, roles=("backend", "frontend"), *, validate=True):
    d = store.doc["deployment"]
    for role in roles:
        path = Path(d[role + "_source"])
        remote = d[role + "_repo"]
        if d["auto_pull"] == "1":
            if not path.exists() or not any(path.iterdir()):
                path.parent.mkdir(parents=True, exist_ok=True)
                print(f"[Git] clone {role} → {path}", flush=True)
                execute(["git", "clone", "--", remote, path])
            else:
                top = execute(["git", "-C", path, "rev-parse", "--show-toplevel"], capture=True)
                if Path(top).resolve() != path.resolve():
                    raise ValueError(f"{role} 保存位置不是独立 Git 仓库：{path}。请自行处理。")
                origin = execute(["git", "-C", path, "remote", "get-url", "origin"], capture=True)
                if repository(origin) != repository(remote):
                    raise ValueError(f"{role} origin 与配置的仓库不一致，请自行核对：{path}")
                print(f"[Git] {role}: git pull --ff-only", flush=True)
                pull_source(path)
        if not path.is_dir():
            raise ValueError(f"{role} 源码目录不存在。请开启自动拉取或准备源码：{path}")
        if validate:
            require_source_files(role, path)


def source_revision(source):
    result = subprocess.run(
        ["git", "-C", source, "rev-parse", "HEAD"], capture_output=True, text=True
    )
    revision = result.stdout.strip() if result.returncode == 0 else "local"
    dirty = bool(
        subprocess.run(
            ["git", "-C", source, "status", "--porcelain"], capture_output=True, text=True
        ).stdout.strip()
    )
    return revision, dirty
