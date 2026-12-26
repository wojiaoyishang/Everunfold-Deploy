"""Build release assets from clean Git commits, never from an operator's live instance."""

import argparse
import gzip
import json
import platform
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import operations
from config_probes import expected_revision
from configure import defaults
from process_tools import execute
from release_packages import (
    FORMAT,
    architecture,
    manifest_name,
    package_name,
    sha256,
    validate_payload,
    validate_version,
)
from storage import ROOT, Store


def archive_native(directory, output):
    # Preserve npm's relative symlinks. No pyvenv.cfg or CI absolute shebangs.
    def allowed(info):
        if info.name == "backend/.venv" or "__pycache__" in info.name.split("/"):
            return None
        if info.isdev() or info.name.endswith((".pyc", ".pyo")):
            return None
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        return info

    with tarfile.open(output, "x:gz", compresslevel=3) as bundle:
        for name in ("backend", "frontend", "plugins"):
            bundle.add(directory / name, arcname=name, filter=allowed)
        bundle.add(
            directory / "backend/.venv/lib/python3.12/site-packages",
            arcname="python",
            filter=allowed,
        )


def archive_docker(directory, output, base, version, arch, revisions):
    tag = f"everunfold-release:{version.lower()}-{arch}"
    execute(
        [
            "docker",
            "build",
            "--progress=plain",
            "--build-arg",
            f"RUNTIME={base}",
            "--build-arg",
            "BACKEND_REVISION=" + revisions["backend"],
            "--build-arg",
            "FRONTEND_REVISION=" + revisions["frontend"],
            "--build-arg",
            "DEPLOY_REVISION=" + revisions["deploy"],
            "--build-arg",
            f"VERSION={version}",
            "-t",
            tag,
            "-f",
            ROOT / "docker/release.Dockerfile",
            directory,
        ]
    )
    image = operations.require_image(tag)
    with subprocess.Popen(["docker", "image", "save", image], stdout=subprocess.PIPE) as proc:
        with gzip.open(output, "xb", compresslevel=3) as bundle:
            shutil.copyfileobj(proc.stdout, bundle, length=1024 * 1024)
        if proc.wait():
            raise ValueError("Docker 镜像导出失败。")
    return image


def contracts(frontend, backend):
    lock = frontend / "contracts.lock.json"
    data = json.loads(lock.read_text())
    if data.get("version") != 1 or not data.get("contracts"):
        raise ValueError("前端契约锁文件无效。")
    for name, entry in data["contracts"].items():
        if (
            Path(name).name != name
            or entry["source_path"] != f"contracts/{name}"
            or sha256(backend / "contracts" / name) != entry["sha256"]
        ):
            raise ValueError(f"前后端契约不一致，请先同步 {name}。")
    return sha256(lock)


def export_source(source, directory):
    commit = execute(["git", "-C", source, "rev-parse", "HEAD"], capture=True)
    # git archive excludes ignored and untracked local plugins, config and build caches.
    with tempfile.TemporaryFile() as stream:
        subprocess.run(["git", "-C", source, "archive", commit], stdout=stream, check=True)
        stream.seek(0)
        with tarfile.open(fileobj=stream) as tar:
            tar.extractall(directory, filter="data")
    return commit


def build(version, frontend, backend, output):
    if validate_version(version) == "latest":
        raise ValueError("打包时必须指定版本号。")
    arch = architecture()
    output.mkdir(exist_ok=True, parents=True)
    if any(output.iterdir()):
        raise ValueError("请指定空的发行目录。")
    # Reject even ignored files in the deployment scripts copied to the image.
    if execute(
        ["git", "-C", ROOT, "status", "--porcelain", "--ignored", "--", "deploy", "docker"],
        capture=True,
    ):
        raise ValueError("请在全新检出的部署仓库打包，避免混入本地文件。")
    with tempfile.TemporaryDirectory(prefix="everunfold-pack-") as temp:
        work = Path(temp)
        revisions = {
            "frontend": export_source(frontend, work / "frontend"),
            "backend": export_source(backend, work / "backend"),
            "deploy": execute(["git", "-C", ROOT, "rev-parse", "HEAD"], capture=True),
        }
        manifest = {
            "format": FORMAT,
            "platform": "linux/" + arch,
            "version": version,
            "revisions": revisions,
            "contracts_sha256": contracts(work / "frontend", work / "backend"),
            "schema_revision": expected_revision(work / "backend"),
            "packages": {},
        }
        if (
            "EVERUNFOLD_INSTALL_ADMIN_HASH"
            not in (work / "backend/app/modules/auth/bootstrap.py").read_text()
        ):
            raise ValueError("后端版本尚未支持安装向导，请选择匹配的提交。")
        for mode in ("docker", "native"):
            store = Store(work / mode / "config.yaml")
            defaults(store, mode)
            d = store.doc["deployment"]
            d.update(
                auto_pull="0",
                frontend_source=str(work / "frontend"),
                backend_source=str(work / "backend"),
                build_memory="4096",
                network="bridge",
            )
            release = operations.build(store)
            directory = store.var / "releases" / release["release"]
            validate_payload(directory, manifest)
            archive = output / package_name(mode, arch)
            if mode == "native":
                archive_native(directory, archive)
                extra = {"glibc": platform.libc_ver()[1], "node": ">=22.15.1 <23", "python": "3.12"}
            else:
                image_id = archive_docker(
                    directory, archive, release["image"], version, arch, revisions
                )
                extra = {"image_id": image_id}
            if archive.stat().st_size >= 2**31:
                raise ValueError("归档超出单个发布文件大小上限。")
            manifest["packages"][mode] = {
                "file": archive.name,
                "size": archive.stat().st_size,
                "sha256": sha256(archive),
                **extra,
            }
            shutil.rmtree(work / mode)
        (output / manifest_name(arch)).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="为一个 Linux 架构打包原生应用和 Docker 镜像")
    parser.add_argument("--version", required=True)
    parser.add_argument("--frontend", type=Path, required=True)
    parser.add_argument("--backend", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.version, args.frontend, args.backend, args.output)
