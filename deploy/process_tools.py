"""Process execution and environment handling for host-side deployment commands."""

import os
import subprocess
from pathlib import Path


def execute(args, *, cwd=None, env=None, capture=False, check=True, stdin=None):
    result = subprocess.run(
        [str(a) for a in args],
        cwd=cwd,
        env=env,
        stdin=stdin,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        check=False,
    )
    if check and result.returncode:
        raise ValueError(
            f"{Path(args[0]).name} 执行失败（退出码 {result.returncode}）。请根据上方日志自行处理后重试。"
        )
    return result.stdout.strip() if capture else result.returncode


def build_environment():
    return {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "CONFIG_FILE",
            "UV_PROJECT_ENVIRONMENT",
            "VIRTUAL_ENV",
            "EVERUNFOLD_PROJECT_ROOT",
            "NODE_ENV",
            "PLUGINS_DIRECTORY",
        }
    }
