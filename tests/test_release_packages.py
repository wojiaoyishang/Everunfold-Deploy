"""Installation should never mutate a working release until the candidate passes checks."""

import json
import os
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import build_release
import pytest
import release_cli
import release_image
import release_packages as packages
import web_install
from install_plan import edit
from storage import read, write


def file(path, text="fixture"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(packages, "architecture", lambda: "amd64")
    monkeypatch.setattr(packages.platform, "libc_ver", lambda: ("glibc", "2.35"))
    monkeypatch.setattr(packages, "execute", lambda *a, **kw: "v22.15.1")
    root = tmp_path / "compiled"
    file(root / "backend/app/core/database.py", "SCHEMA_REVISION = '0042'")
    file(root / "backend/.venv/lib/python3.12/site-packages/driver.py")
    file(root / "backend/.venv/pyvenv.cfg", "path-from-another-computer")
    file(root / "backend/deploy/runtime_check.py")
    file(root / "backend/app/plugins/bundled/plugin.py")
    file(root / "frontend/.next/BUILD_ID")
    file(root / "frontend/tools/plugins/run.mts")
    file(root / "frontend/node_modules/next/package.json")
    lock = file(root / "frontend/contracts.lock.json")
    (root / "plugins").mkdir()
    archive = tmp_path / packages.package_name("native", "amd64")
    build_release.archive_native(root, archive)
    doc = {
        "format": packages.FORMAT,
        "platform": "linux/amd64",
        "version": "v1.2.3",
        "revisions": {key: "a" * 40 for key in ["frontend", "backend", "deploy"]},
        "schema_revision": "0042",
        "contracts_sha256": packages.sha256(lock),
        "packages": {
            "native": {
                "file": archive.name,
                "size": archive.stat().st_size,
                "sha256": packages.sha256(archive),
                "glibc": "2.35",
            },
            "docker": {
                "file": packages.package_name("docker", "amd64"),
                "size": 1,
                "sha256": "c" * 64,
                "image_id": "sha256:" + "b" * 64,
            },
        },
    }
    path = file(tmp_path / packages.manifest_name("amd64"), json.dumps(doc))
    return SimpleNamespace(root=tmp_path, manifest=path, doc=doc, archive=archive)


def test_private_plugin_and_pending_switch(configured, bundle):
    store = configured()
    plugin = file(Path(store.doc["deployment"]["backend_data"]) / "private-plugins/local/plugin.py")
    first = packages.install_release(store, "v1.2.3", source=bundle.root)
    assert first["local_backend_plugins"] == ["local"]
    backend = store.var / "releases" / first["release"] / "backend"
    assert (backend / "app/plugins/local/plugin.py").read_text() == plugin.read_text()
    assert "path-from-another-computer" not in (backend / ".venv/pyvenv.cfg").read_text()
    assert (backend / ".venv/lib/python3.12/site-packages/driver.py").exists()
    write(store.var / "active.yaml", first)
    plugin.unlink()
    with pytest.raises(ValueError, match="本地后端插件"):
        packages.install_release(store, source=bundle.root)
    assert read(store.var / "built.yaml") == first
    assert read(store.var / "active.yaml") == first
    assert list((store.var / "releases").iterdir()) == [backend.parent]


@pytest.mark.parametrize("fault", ["hash", "arch", "schema", "version", "contract", "pin"])
def test_reject_bad_package_before_switch(configured, bundle, fault):
    store = configured()
    write(store.var / "built.yaml", {"release": "keep"})
    options = {}
    if fault == "hash":
        bundle.doc["packages"]["native"]["sha256"] = "d" * 64
    elif fault == "arch":
        bundle.doc["platform"] = "linux/arm64"
    elif fault == "schema":
        bundle.doc["schema_revision"] = "new"
    elif fault == "version":
        options["version"] = "../test"
    elif fault == "contract":
        bundle.doc["contracts_sha256"] = "e" * 64
    elif fault == "pin":
        options["manifest_sha256"] = "f" * 64
    bundle.manifest.write_text(json.dumps(bundle.doc))
    with pytest.raises(ValueError):
        packages.install_release(store, source=bundle.root, **options)
    assert read(store.var / "built.yaml") == {"release": "keep"}
    assert not list((store.var / "releases").glob("*"))


def test_reject_escape_link(bundle):
    with tarfile.open(bundle.archive, "w:gz") as tar:
        link = tarfile.TarInfo("backend/escape")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../other"
        tar.addfile(link)
    with pytest.raises(ValueError, match="链接"):
        packages.unpack_native(bundle.archive, bundle.root / "extracted", "2.35")


def test_contract_drift_rejected(tmp_path):
    path = file(tmp_path / "contracts/definition.json")
    lock = {
        "version": 1,
        "contracts": {
            "definition.json": {
                "source_path": "contracts/definition.json",
                "sha256": packages.sha256(path),
            }
        },
    }
    file(tmp_path / "contracts.lock.json", json.dumps(lock))
    build_release.contracts(tmp_path, tmp_path)
    path.write_text("new contract")
    with pytest.raises(ValueError, match="契约不一致"):
        build_release.contracts(tmp_path, tmp_path)


def test_export_only_committed_files(tmp_path):
    source = tmp_path / "src"
    file(source / "app/plugins/sample/plugin.py")
    file(source / ".gitignore", "config.yaml\napp/plugins/local/\n")

    def git(*args):
        subprocess.run(["git", "-C", source, *args], check=True)

    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
    file(source / "config.yaml")
    file(source / "app/plugins/local/plugin.py")
    file(source / "another-private-file")
    output = tmp_path / "public"
    build_release.export_source(source, output)
    assert {p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()} == {
        "app/plugins/sample/plugin.py",
        ".gitignore",
    }


@pytest.mark.parametrize("existing", [True, False])
def test_wizard_creates_only_on_new_instance(configured, tmp_path, monkeypatch, bundle, existing):
    config = configured().path if existing else tmp_path / "new/config.yaml"
    monkeypatch.setenv("CONFIG_FILE", str(config))
    launches = []

    def serve(plan, *, launch, **kwargs):
        assert plan.existing == existing
        launch(SimpleNamespace())

    def start(store, candidate, **kwargs):
        assert candidate == read(store.var / "built.yaml")
        assert callable(kwargs.pop("on_serving"))
        launches.append(kwargs)

    monkeypatch.setattr(web_install, "serve", serve)
    monkeypatch.setattr(release_cli.operations, "start", start)
    release_cli.main(["--native", "install", "--foreground", "--source", str(bundle.root)])
    assert launches == [{"initialize": not existing, "foreground": True}]


def test_image_first_serve_installs_then_resumes_without_reinitializing(tmp_path, monkeypatch):
    config, data = tmp_path / "config", tmp_path / "data"
    config.mkdir()
    data.mkdir()
    mounts = {str(config), str(data)}
    calls = []

    def wizard(plan, *, code_file, launch, **kwargs):
        assert code_file == config / "install-code"
        assert plan.kind == "create"
        edit(plan.form, {"database": "postgresql+asyncpg://test@postgres:5432/blog"})
        plan.form.save()
        calls.append("wizard")
        launch(SimpleNamespace(watch=lambda probe: calls.append("watch")))
        return "create"

    runtime = release_image.runtime
    monkeypatch.setattr(web_install, "serve", wizard)
    monkeypatch.setattr(release_image.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(
        runtime, "prepare", lambda layout, initialize: calls.append(("init", initialize))
    )
    monkeypatch.setattr(runtime, "run_backend", lambda layout, args: calls.append("check"))
    monkeypatch.setattr(runtime, "register_backend_plugins", lambda layout: None)
    monkeypatch.setattr(runtime, "supervise", lambda layout: calls.append("serve"))
    monkeypatch.setattr(release_image, "publish_plugins", lambda source, target: None)

    for _ in range(2):
        release_image.standalone("serve", config, data, mounts=mounts)
    assert calls == ["wizard", ("init", True), "watch", "serve", "check", ("init", False), "serve"]


@pytest.mark.parametrize(
    "fault", ["no-config", "no-data", "wrong-data", "backup", "media", "runtime"]
)
def test_image_rejects_missing_volumes_and_previous_files(tmp_path, fault):
    config, data = tmp_path / "config", tmp_path / "data"
    config.mkdir()
    data.mkdir()
    mounts = {str(config), str(data)}
    if fault == "no-config":
        mounts.remove(str(config))
    elif fault == "no-data":
        mounts.remove(str(data))
    elif fault == "wrong-data":
        file(config / "config.yaml")
    elif fault == "backup":
        file(config / "config.yaml.bak")
    elif fault == "runtime":
        file(config / "var/runtime/runtime.yaml")
    else:
        file(data / "media/image.jpg")
    with pytest.raises(ValueError, match="卷"):
        release_image.standalone("serve", config, data, mounts=mounts)
    assert not (config / "install-code").exists()


@pytest.mark.parametrize("mode", ["native", "docker"])
def test_actual_release(configured, mode):
    path = os.environ.get("EVERUNFOLD_RELEASE_FIXTURE")
    if not path:
        pytest.skip("Run on the release runner after building assets")
    store = configured(mode)
    candidate = packages.install_release(store, source=Path(path))
    assert candidate["mode"] == mode
    assert read(store.var / "built.yaml") == candidate
    if mode == "docker":
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--entrypoint",
                "python",
                candidate["image"],
                "-c",
                "import sys; sys.path.insert(0,'/opt/everunfold/deploy'); "
                "import release_image, web_install, fastapi, asyncpg, celery, yaml, argon2",
            ],
            check=True,
        )
        # Verify the real default command, volume ownership and wizard assets
        # without exposing ports, secrets, or a shared database.
        container = subprocess.check_output(
            [
                "docker",
                "run",
                "-d",
                "--network",
                "none",
                "-v",
                "/config",
                "-v",
                "/data",
                candidate["image"],
            ],
            text=True,
        ).strip()
        try:
            subprocess.run(
                [
                    "docker",
                    "exec",
                    container,
                    "python",
                    "-c",
                    """
import time, urllib.request
from pathlib import Path
code = Path('/config/install-code')
for attempt in range(100):
    if code.exists():
        break
    time.sleep(.1)
assert code.stat().st_mode & 0o077 == 0 and code.stat().st_size > 10
with urllib.request.urlopen('http://127.0.0.1:3080/setup', timeout=5) as response:
    assert response.status == 200 and b'/setup/app.js' in response.read()
assert not Path('/config/config.yaml').exists()
""",
                ],
                check=True,
                timeout=30,
            )
        finally:
            subprocess.run(["docker", "rm", "-fv", container], check=True)
