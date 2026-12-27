from pathlib import Path

import operations
import pytest
import version_rollback
import versions
from storage import read, write


def build(store, sequence, **extra):
    name = f"20261209T0101{sequence:02d}-12abcd"
    directory = store.var / "releases" / name
    for child in ("frontend/.next", "plugins", "backend"):
        (directory / child).mkdir(parents=True)
    (directory / "frontend/.next/BUILD_ID").write_text("test-web")
    (directory / "frontend/alias").symlink_to(".next/BUILD_ID")
    (directory / "backend/main.py").write_text("backend")
    release = {"mode": store.doc["deployment"]["mode"], "release": name, **extra}
    operations.save_build(store, directory, release)
    return directory, release


def test_preview_and_prune_protect_pointers_changes_and_mounts(configured, monkeypatch):
    store = configured("docker")
    folders = []
    for number in range(10):
        path, release = build(store, number, image="everunfold:test")
        if number < 3:
            write(store.var / ("active.yaml", "rollback.yaml", "ready.yaml")[number], release)
        folders.append(path)
    (folders[3] / "backend/extra").touch()
    (folders[4] / "backend/main.py").write_text("changed")
    (store.var / "inventory" / (folders[5].name + ".yaml")).unlink()
    monkeypatch.setattr(versions, "_docker_mounts", lambda: [folders[6] / "frontend"])
    write(store.var / "built.yaml", read(folders[7] / "release.yaml"))
    versions.auto_cleanup(store)
    assert all(path.exists() for path in folders)
    preview = versions.cleanup(store, keep=1)
    assert preview > 0 and all(path.exists() for path in folders)
    store.doc["deployment"].update(auto_cleanup="1", keep_releases="1")
    versions.auto_cleanup(store)
    assert [path for path in folders if not path.exists()] == [folders[8]]
    assert versions.cleanup(store, apply=True, keep=1) == 0


def test_cleanup_refuses_unknown_records_and_symlinked_roots(configured):
    store = configured()
    old, _ = build(store, 1)
    build(store, 2)
    write(store.var / "active.yaml", {"mode": "native", "release": "../../bad"})
    assert versions.cleanup(store, apply=True, keep=1) == 0
    assert old.exists()
    original = store.var / "releases"
    original.rename(store.root / "outside")
    original.symlink_to(store.root / "outside")
    with pytest.raises(ValueError, match="版本根目录"):
        versions.cleanup(store, apply=True, keep=1)
    assert old.exists()


def test_cleanup_preserves_shared_and_unconfirmed_docker_versions(configured, monkeypatch):
    store = configured("docker")
    first, _ = build(store, 1)
    second, _ = build(store, 2)
    build(store, 3, backend_release=first.name)
    monkeypatch.setattr(versions, "_docker_mounts", lambda: (_ for _ in ()).throw(OSError()))
    assert versions.cleanup(store, apply=True, keep=1) == 0
    monkeypatch.setattr(versions, "_docker_mounts", lambda: [])
    versions.cleanup(store, apply=True, keep=1)
    assert first.exists() and not second.exists()


@pytest.mark.parametrize("broken", ["database", "plugins", "private", "hot", "ok"])
def test_rollback_checks_before_stop_and_preserves_pending(configured, monkeypatch, broken):
    store = configured()
    settings = store.doc["deployment"]
    data = Path(settings["frontend_data"])
    (data / "plugins").mkdir(parents=True)
    store.render()
    _, target = build(store, 1)
    _, current = build(store, 2, local_backend_plugins=["private"] if broken == "private" else [])
    _, pending = build(store, 3)
    write(store.var / "active.yaml", current)
    write(store.var / "ready.yaml", current)
    write(store.var / "rollback.yaml", target)
    operations.layout_for(store, current)
    original_layout = read(store.runtime / "runtime.yaml")
    if broken == "hot":
        write(data / ".plugin-host.yaml", {"release": current["release"]})
    events = []

    def execute(args, **kwargs):
        if "check" in args:
            events.append("database")
            layout = read(Path(args[-1]))
            assert target["release"] in layout["backend_root"]
            if broken == "database":
                raise ValueError("migration needed")
        elif "--import" in args:
            events.append("frontend")
            if broken == "plugins":
                raise ValueError("plugins incompatible")
        else:
            assert "tools.register_backend_plugins" in args and "--apply" not in args
            events.append("backend")

    monkeypatch.setattr(version_rollback, "execute", execute)
    monkeypatch.setattr(operations, "ensure_native_service", lambda: None)
    monkeypatch.setattr(operations, "stop", lambda *_: events.append("stop"))
    monkeypatch.setattr(operations, "runtime_action", lambda *_: events.append("prepare"))
    monkeypatch.setattr(operations, "install_unit", lambda *_: events.append("install"))
    monkeypatch.setattr(operations, "wait_until_ready", lambda *_: events.append("ready"))
    if broken != "ok":
        with pytest.raises(
            ValueError, match="migration needed|plugins incompatible|热更新|本地后端插件"
        ):
            versions.rollback(store)
        assert "stop" not in events
        assert read(store.runtime / "runtime.yaml") == original_layout
        assert read(store.var / "active.yaml") == current
    else:
        versions.rollback(store)
        assert events == ["database", "backend", "frontend", "stop", "prepare", "install", "ready"]
        assert read(store.var / "ready.yaml") == target
        assert read(store.var / "rollback.yaml") == current
    assert read(store.var / "built.yaml") == pending


def test_failed_switch_uses_ready_and_missing_release_refuses_rollback(configured, monkeypatch):
    store = configured()
    _, ready = build(store, 1)
    _, failed = build(store, 2)
    write(store.var / "active.yaml", failed)
    write(store.var / "ready.yaml", ready)
    calls = []
    monkeypatch.setattr(operations, "start", lambda s, item, preflight: calls.append(item))
    versions.rollback(store)
    assert calls == [ready]
    assert read(store.var / "built.yaml") == ready
    with pytest.raises(ValueError, match="版本号无效"):
        versions.rollback(store, "../out")
    with pytest.raises(ValueError, match="无法确认版本记录"):
        versions.rollback(store, "unknown")
    assert calls == [ready]


def test_build_stops_before_staging_when_free_space_is_low(configured, monkeypatch, capsys):
    store = configured()
    old, release = build(store, 1)
    usage = versions.shutil.disk_usage(store.var)
    monkeypatch.setattr(versions.shutil, "disk_usage", lambda path: usage._replace(free=1024**2))
    monkeypatch.setenv("EVERUNFOLD_MIN_FREE_MIB", "256")
    with pytest.raises(ValueError, match="空间不足"):
        operations.release_directory(store)
    assert "256 MiB" in capsys.readouterr().out
    assert list(old.parent.iterdir()) == [old]
    assert read(store.var / "built.yaml") == release


def test_unstarted_builds_do_not_displace_recent_healthy_releases(configured):
    store = configured()
    folders = []
    for n in range(8):
        folder, release = build(store, n)
        folders.append(folder)
        if n < 4:
            operations.record_ready(store, release)
    versions.cleanup(store, apply=True, keep=3)
    assert [p.name for p in folders if not p.exists()] == [folders[0].name, folders[4].name]
    write(store.var / "ready-history.yaml", {"releases": ["/bad"]})
    assert versions.cleanup(store, apply=True, keep=1) == 0
