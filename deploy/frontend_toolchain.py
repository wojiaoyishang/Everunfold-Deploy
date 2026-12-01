"""Check native build tools against the selected frontend checkout before staging a release."""

import json
import shutil
import tempfile
from pathlib import Path

from process_tools import build_environment, execute


def check_native_frontend(source):
    for tool in ("node", "npm", "rsync"):
        if not shutil.which(tool):
            raise ValueError(f"直接部署需要 {tool}，请先安装。")

    manifest = json.loads((source / "package.json").read_text())
    engines = manifest.get("engines", {})
    if not isinstance(engines, dict):
        raise ValueError("前端 package.json 中的 engines 格式无效。")
    # Preserve the supported baseline when rebuilding an older checkout without engines.
    required = {"node": ">=22.15.1 <23", "npm": ">=10.9.2 <11", **engines}
    # npm itself evaluates semver. An empty dependency tree can be checked offline.
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / "package.json").write_text(
            json.dumps({"name": "everunfold-engine-check", "version": "0.0.0", "engines": required})
        )
        status = execute(
            [
                "npm",
                "install",
                "--dry-run",
                "--offline",
                "--engine-strict",
                "--no-force",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "--no-save",
                "--package-lock=false",
                "--loglevel=error",
                "--global=false",
                "--cache",
                root / "cache",
            ],
            cwd=root,
            env=build_environment(),
            check=False,
        )
    if status:
        raise ValueError(
            f"原生构建工具预检失败，需要 Node.js {required['node']} 和 npm {required['npm']}。"
        )
