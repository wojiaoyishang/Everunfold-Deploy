import subprocess
from pathlib import Path
from types import SimpleNamespace

import operations
import pytest
from storage import read, write


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def commit(repo, message):
    git(repo, "add", ".")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def bind(path, destination, *, readonly=False):
    suffix = ",readonly" if readonly else ""
    return f"type=bind,source={path},target={destination}{suffix}"


@pytest.fixture
def existing_deployment(configured, tmp_path, monkeypatch):
    store = configured("docker")
    settings = store.doc["deployment"]
    remote = tmp_path / "BackendRemote"
    remote.mkdir()
    git(remote, "init", "-b", "main")
    git(remote, "config", "user.name", "Test")
    git(remote, "config", "user.email", "test@example.invalid")
    put(
        remote / ".gitignore",
        "/app/plugins/*\n!/app/plugins/committed/\n!/app/plugins/transient/\n/config.yaml\n",
    )
    for name in ("pyproject.toml", "uv.lock", "deploy/runtime_check.py"):
        put(remote / name, "test\n")
    put(remote / "app/plugins/committed/plugin.py", "# old\n")
    old = commit(remote, "deployed backend")
    source = Path(settings["backend_source"])
    git(tmp_path, "clone", str(remote), str(source))
    settings.update(backend_repo=str(remote), auto_pull="1")
    store.render()

    active = {
        "release": "live",
        "mode": "docker",
        "image": "everunfold:live",
        "revisions": {"backend": old, "frontend": "frontend-revision"},
        "dirty": {"backend": False, "frontend": False},
    }
    release_root = store.var / "releases/live"
    backend = release_root / "backend"
    frontend = release_root / "frontend"
    operations.snapshot_backend(source, backend)
    put(frontend / ".next/BUILD_ID", "current frontend")
    put(release_root / "plugins/plugin/manifest.json", "compile-time package")
    front_data = Path(settings["frontend_data"])
    back_data = Path(settings["backend_data"])
    hot_plugin = put(front_data / "plugins/plugin/manifest.json", "hot-updated package")
    media = put(back_data / "uploads/example.webp", "existing media")
    ports = ({"backend": "127.0.0.1", "frontend": "127.0.0.1"}, {"backend": {}, "frontend": {}})
    operations.layout_for(store, active, ports)
    write(release_root / "release.yaml", active)
    write(store.var / "active.yaml", active)
    write(store.var / "built.yaml", active)

    put(remote / "app/plugins/committed/plugin.py", "# updated\n")
    revision = commit(remote, "update plugin")
    image_id = "sha256:" + "a" * 64
    running_id = "b" * 64
    container = {
        "Id": running_id,
        "Image": image_id,
        "State": {"Running": True},
        "Mounts": [
            {"Destination": destination, "Source": str(path)}
            for destination, path in {
                "/workspace/backend": backend,
                "/workspace/frontend": frontend,
                "/config": store.runtime,
                "/data/backend": back_data,
                "/data/frontend": front_data,
            }.items()
        ],
    }
    events = []
    real_execute = operations.execute

    def execute(args, **kwargs):
        if args[0] == "git":
            return real_execute(args, **kwargs)
        events.append(("docker", args))
        if args[:3] == ["docker", "image", "inspect"]:
            assert args[-1] == active["image"]
            return image_id
        if args[:2] == ["docker", "create"]:
            return "c" * 64
        if args[0] == "docker" and args[1] in {"info", "stop", "rm", "start"}:
            return 0
        pytest.fail(f"Unexpected deployment command: {args}")

    monkeypatch.delenv("FRONTEND_WORKERS", raising=False)
    monkeypatch.setattr(operations, "execute", execute)
    monkeypatch.setattr(operations, "deployment_container", lambda _: container)
    monkeypatch.setattr(operations, "is_ready", lambda *_: True)
    monkeypatch.setattr(operations, "ensure_networks", lambda _: None)
    monkeypatch.setattr(operations, "resolve_deployment_networks", lambda *_: ports)
    monkeypatch.setattr(operations, "temporary", lambda _, args: events.append(("temporary", args)))
    monkeypatch.setattr(
        operations, "wait_until_ready", lambda *args: events.append(("ready", args))
    )
    return SimpleNamespace(
        store=store,
        active=active,
        backend=backend,
        frontend=frontend,
        source=source,
        remote=remote,
        revision=revision,
        hot_plugin=hot_plugin,
        media=media,
        container=container,
        events=events,
    )


@pytest.mark.parametrize("has_pending_build", [False, True])
def test_update_backend_pins_code_and_preserves_the_running_frontend(
    existing_deployment, has_pending_build
):
    deploy = existing_deployment
    store, settings = deploy.store, deploy.store.doc["deployment"]
    marker = Path(settings["frontend_data"]) / ".plugin-host.yaml"
    if has_pending_build:
        pending = {**deploy.active, "release": "pending-frontend", "image": "everunfold:pending"}
        write(store.var / "built.yaml", pending)
        write(marker, {"release": deploy.active["release"]})
    put(deploy.source / "config.yaml", "private source configuration")
    tracked_path = "app/plugins/committed/plugin.py"
    plugin_path = "app/plugins/local_audit/plugin.py"
    put(deploy.source / plugin_path, "# source-local plugin\n")
    put(deploy.source / "app/plugins/local_audit/.env", "private plugin config")
    unrelated = put(store.var / "releases/older/backend/README.md", "other release")

    operations.update_backend(store)

    candidate = read(store.var / "active.yaml")
    mount = operations.backend_directory(store, candidate)
    assert candidate["release"] == deploy.active["release"]
    assert candidate["image"] == deploy.active["image"]
    assert candidate["revisions"] == {"backend": deploy.revision, "frontend": "frontend-revision"}
    assert candidate.get("local_backend_plugins") == ["local_audit"]
    assert read(store.var / "built.yaml") == (pending if has_pending_build else candidate)
    assert git(mount, "rev-parse", "HEAD") == deploy.revision
    assert git(mount, "branch", "--show-current") == ""
    assert (mount / plugin_path).read_text() == "# source-local plugin\n"
    assert not (mount / "app/plugins/local_audit/.env").exists()
    assert not (mount / "config.yaml").exists()
    assert not Path(settings["frontend_source"]).exists()
    assert deploy.hot_plugin.read_text() == "hot-updated package"
    assert deploy.media.read_text() == "existing media"
    assert read(marker) == ({"release": deploy.active["release"]} if has_pending_build else {})
    assert (deploy.frontend / ".next/BUILD_ID").read_text() == "current frontend"
    assert deploy.backend.is_dir()  # confirmed healthy predecessor is kept for rollback
    assert read(store.var / "rollback.yaml") == deploy.active
    assert read(deploy.backend.parent / "release.yaml") == deploy.active
    assert unrelated.read_text() == "other release"

    preflight, plugins, prepare = [args for kind, args in deploy.events if kind == "temporary"]
    assert preflight[-2:] == [deploy.active["image"], "check"]
    assert prepare[-2:] == [deploy.active["image"], "prepare"]
    assert plugins[-4:] == [
        deploy.active["image"],
        "-m",
        "tools.register_backend_plugins",
        "--deployment",
    ]
    assert "--apply" not in plugins
    stop = ["docker", "stop", "--time", "40", deploy.container["Id"]]
    assert deploy.events.index(("temporary", plugins)) < deploy.events.index(("docker", stop))
    assert deploy.events.index(("docker", stop)) < deploy.events.index(("temporary", prepare))
    create = next(args for kind, args in deploy.events if kind == "docker" and args[1] == "create")
    assert create[-2:] == [deploy.active["image"], "serve"]
    for path, destination, readonly in (
        (mount, "/workspace/backend", True),
        (deploy.frontend, "/workspace/frontend", False),
        (store.runtime, "/config", False),
        (settings["backend_data"], "/data/backend", False),
        (settings["frontend_data"], "/data/frontend", False),
    ):
        assert bind(path, destination, readonly=readonly) in create
    assert bind(mount, "/workspace/backend", readonly=True) in preflight

    put(deploy.remote / tracked_path, "# subsequent update\n")
    commit(deploy.remote, "subsequent update")
    git(deploy.source, "pull", "--ff-only")
    assert (deploy.source / tracked_path).read_text() == "# subsequent update\n"
    assert (mount / tracked_path).read_text() == "# updated\n"


@pytest.mark.parametrize("auto_pull", ["0", "1"], ids=["current-head", "fast-forward"])
def test_backend_update_does_not_publish_uncommitted_source(existing_deployment, auto_pull):
    deploy = existing_deployment
    store = deploy.store
    store.doc["deployment"]["auto_pull"] = auto_pull
    manifest = "pyproject.toml"
    required = "deploy/runtime_check.py"
    plugin = "app/plugins/committed/plugin.py"
    ignored = "app/plugins/local_audit/plugin.py"
    transient = "app/plugins/transient/plugin.py"
    note = "app/local.txt"

    put(deploy.source / manifest, "# staged edit\n")
    git(deploy.source, "add", "--", manifest)
    put(deploy.source / manifest, "# unstaged edit\n")
    (deploy.source / required).unlink()
    put(deploy.source / ignored, "# private plugin\n")
    put(deploy.source / transient, "# transient plugin\n")
    put(deploy.source / note, "local note")
    local_status = git(deploy.source, "status", "--porcelain=v1", "--untracked-files=all")

    operations.update_backend(store)

    expected = deploy.revision if auto_pull == "1" else deploy.active["revisions"]["backend"]
    published = read(store.var / "active.yaml")
    mount = operations.backend_directory(store, published)
    assert published["revisions"]["backend"] == git(mount, "rev-parse", "HEAD") == expected
    assert git(deploy.source, "rev-parse", "HEAD") == expected
    assert git(deploy.source, "status", "--porcelain=v1", "--untracked-files=all") == local_status
    assert git(deploy.source, "show", ":" + manifest) == "# staged edit"
    assert (deploy.source / manifest).read_text() == "# unstaged edit\n"
    assert not (deploy.source / required).exists()
    assert (deploy.source / transient).read_text() == "# transient plugin\n"
    assert (deploy.source / note).read_text() == "local note"

    assert (mount / manifest).read_text() == "test\n"
    assert (mount / required).read_text() == "test\n"
    assert (mount / plugin).read_text() == ("# updated\n" if auto_pull == "1" else "# old\n")
    assert (mount / ignored).read_text() == "# private plugin\n"
    assert not (mount / transient).exists()
    assert not (mount / note).exists()
    assert published["local_backend_plugins"] == ["local_audit"]


def test_missing_required_file_at_head_cannot_use_untracked_replacement(existing_deployment):
    deploy = existing_deployment
    path = "deploy/runtime_check.py"
    git(deploy.remote, "rm", "--", path)
    revision = commit(deploy.remote, "remove required entrypoint")
    git(deploy.source, "pull", "--ff-only")
    deploy.store.doc["deployment"]["auto_pull"] = "0"
    local_file = put(deploy.source / path, "untracked entrypoint")

    with pytest.raises(ValueError, match=r"deploy/runtime_check\.py"):
        operations.update_backend(deploy.store)

    assert git(deploy.source, "rev-parse", "HEAD") == revision
    assert local_file.read_text() == "untracked entrypoint"
    assert read(deploy.store.var / "active.yaml") == deploy.active
    assert read(deploy.store.var / "built.yaml") == deploy.active
    assert deploy.backend.is_dir()
    assert all(
        kind != "temporary" and args[1] not in {"stop", "rm", "create"}
        for kind, args in deploy.events
    )


def test_backend_update_leaves_live_release_when_incoming_change_overlaps_index(
    existing_deployment,
):
    deploy = existing_deployment
    path = "app/plugins/committed/plugin.py"
    put(deploy.source / path, "# staged override\n")
    git(deploy.source, "add", "--", path)
    local_file = put(deploy.source / path, "# working override\n")

    with pytest.raises(ValueError):
        operations.update_backend(deploy.store)

    assert git(deploy.source, "rev-parse", "HEAD") == deploy.active["revisions"]["backend"]
    assert git(deploy.source, "show", ":" + path) == "# staged override"
    assert local_file.read_text() == "# working override\n"
    assert read(deploy.store.var / "active.yaml") == deploy.active
    assert read(deploy.store.var / "built.yaml") == deploy.active
    assert deploy.backend.is_dir()
    assert all(
        kind != "temporary" and args[1] not in {"stop", "rm", "create"}
        for kind, args in deploy.events
    )


def test_pending_build_sharing_legacy_snapshot_keeps_it(existing_deployment):
    deploy = existing_deployment
    pending = {**deploy.active, "release": "pending", "backend_release": deploy.active["release"]}
    write(deploy.store.var / "built.yaml", pending)

    operations.update_backend(deploy.store)

    assert read(deploy.store.var / "built.yaml") == pending
    assert (deploy.backend / "app/plugins/committed/plugin.py").read_text() == "# old\n"


@pytest.mark.parametrize("guard", ["data", "release_symlink", "nested_git", "nested_bind_mount"])
def test_legacy_snapshot_cleanup_ignores_protected_paths(
    existing_deployment, tmp_path, monkeypatch, guard
):
    deploy = existing_deployment
    if guard == "data":
        data = deploy.backend / "persistent"
        protected = put(data / "uploads/saved.webp", "keep this")
        deploy.store.doc["deployment"]["backend_data"] = str(data)
        for item in deploy.container["Mounts"]:
            if item["Destination"] == "/data/backend":
                item["Source"] = str(data)
    elif guard == "release_symlink":
        moved = deploy.backend.parent.rename(tmp_path / "RelocatedRelease")
        deploy.backend.parent.symlink_to(moved, target_is_directory=True)
        protected = put(moved / "backend/extra.txt", "keep this")
    elif guard == "nested_git":
        protected = put(deploy.backend / "app/worktree/.git", "keep this")
    else:
        bound = deploy.backend / "bound files"
        protected = put(bound / "extra.txt", "keep this")
        target = str(bound).replace(" ", r"\040")
        read_text = Path.read_text

        def mountinfo(path, *args, **kwargs):
            if path == Path("/proc/self/mountinfo"):
                return f"22 11 1:0 /data {target} rw - ext4 /dev/test rw\n"
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", mountinfo)

    operations.update_backend(deploy.store)

    assert protected.read_text() == "keep this"
    assert deploy.backend.is_dir()
    assert read(deploy.store.var / "active.yaml")["revisions"]["backend"] == deploy.revision


@pytest.mark.parametrize("changed", ["pyproject.toml", "uv.lock"])
def test_dependency_change_refuses_backend_update_before_touching_running_version(
    existing_deployment, changed
):
    deploy = existing_deployment
    put(deploy.remote / changed, "different dependencies\n")
    commit(deploy.remote, "dependency change")

    with pytest.raises(ValueError, match="后端依赖输入"):
        operations.update_backend(deploy.store)

    assert read(deploy.store.var / "active.yaml") == deploy.active
    assert read(deploy.store.var / "built.yaml") == deploy.active
    assert [args[:3] for _, args in deploy.events] == [
        ["docker", "info"],
        ["docker", "image", "inspect"],
    ]


@pytest.mark.parametrize(
    ("command", "message"),
    [("check", "需要迁移"), ("tools.register_backend_plugins", "插件预检容器启动失败")],
)
def test_preflight_failure_does_not_stop_or_replace_live_container(
    existing_deployment, monkeypatch, command, message
):
    deploy = existing_deployment
    checked = []

    def temporary(_, args):
        operation = args[-2] if args[-1] == "--deployment" else args[-1]
        checked.append(operation)
        if operation == command:
            raise ValueError(message)

    monkeypatch.setattr(operations, "temporary", temporary)
    with pytest.raises(ValueError, match=message):
        operations.update_backend(deploy.store)

    assert checked[-1] == command
    assert "prepare" not in checked
    assert [p.name for p in (deploy.store.var / "releases").iterdir()] == ["live"]
    assert len(git(deploy.source, "worktree", "list", "--porcelain").split("worktree ")) == 2
    assert all(kind != "docker" or args[1] != "stop" for kind, args in deploy.events)
    assert read(deploy.store.var / "active.yaml") == deploy.active
    assert read(deploy.store.var / "built.yaml") == deploy.active


def test_missing_previous_local_plugin_does_not_replace_catalog(existing_deployment):
    deploy = existing_deployment
    put(deploy.backend / "app/plugins/local_audit/plugin.py", "# installed locally\n")

    with pytest.raises(ValueError, match="缺少已发布的本地插件：local_audit"):
        operations.update_backend(deploy.store)

    assert read(deploy.store.var / "active.yaml") == deploy.active
    assert read(deploy.store.var / "built.yaml") == deploy.active
    assert all(kind != "temporary" for kind, _ in deploy.events)


def test_backend_update_does_not_apply_changed_data_mount(existing_deployment, tmp_path):
    deploy = existing_deployment
    deploy.store.doc["deployment"]["backend_data"] = str(tmp_path / "OtherBackendData")

    with pytest.raises(ValueError, match="挂载配置不一致"):
        operations.update_backend(deploy.store)

    assert git(deploy.source, "rev-parse", "HEAD") == deploy.active["revisions"]["backend"]
    assert read(deploy.store.var / "active.yaml") == deploy.active
    assert read(deploy.store.var / "built.yaml") == deploy.active


def test_unready_backend_is_not_promoted_to_default_start(existing_deployment, monkeypatch):
    deploy = existing_deployment

    def not_ready(*args):
        raise ValueError("测试候选未就绪")

    write(deploy.store.var / "ready.yaml", deploy.active)
    monkeypatch.setattr(operations, "wait_until_ready", not_ready)
    with pytest.raises(ValueError, match="测试候选未就绪"):
        operations.update_backend(deploy.store)

    assert read(deploy.store.var / "ready.yaml") == deploy.active
    # Active describes the container that was started, not whether it passed health checks.
    active = read(deploy.store.var / "active.yaml")
    assert active["revisions"]["backend"] == deploy.revision
    assert read(deploy.store.var / "built.yaml") == deploy.active
    assert deploy.backend.is_dir()


def test_legacy_snapshot_is_not_removed_when_new_build_record_cannot_be_written(
    existing_deployment, monkeypatch
):
    deploy = existing_deployment
    write_record = operations.write

    def storage_failure(path, value):
        if path == deploy.store.var / "built.yaml":
            raise OSError("could not persist built.yaml")
        write_record(path, value)

    monkeypatch.setattr(operations, "write", storage_failure)
    with pytest.raises(OSError, match="could not persist built.yaml"):
        operations.update_backend(deploy.store)

    assert any(kind == "ready" for kind, _ in deploy.events)
    assert read(deploy.store.var / "built.yaml") == deploy.active
    assert deploy.backend.is_dir()


def test_frontend_rebuild_reuses_the_pinned_backend_worktree(existing_deployment, monkeypatch):
    deploy = existing_deployment
    operations.update_backend(deploy.store)
    active = read(deploy.store.var / "active.yaml")
    seen = []
    monkeypatch.setattr(operations, "update_sources", lambda _, roles: seen.append(roles))
    monkeypatch.setattr(operations, "source_revision", lambda _: ("new-frontend", False))

    def compile_frontend(_, directory, image):
        assert image == active["image"]
        put(directory / "frontend/.next/BUILD_ID", "new frontend")

    monkeypatch.setattr(operations, "compile_frontend", compile_frontend)
    operations.rebuild_frontend(deploy.store)

    built = read(deploy.store.var / "built.yaml")
    backend = operations.backend_directory(deploy.store, active)
    assert built["release"] != active["release"]
    assert built["revisions"] == {"backend": deploy.revision, "frontend": "new-frontend"}
    assert operations.backend_directory(deploy.store, built) == backend
    assert read(deploy.store.var / "active.yaml") == active
    assert seen == [("frontend",)]


def test_full_snapshot_keeps_plugin_asset_symlinks_non_public(tmp_path):
    source = tmp_path / "source"
    plugin = source / "app/plugins/example"
    private = put(plugin / ".local/muse.db", "private")
    assets = plugin / "assets"
    assets.mkdir()
    (assets / "leak.pdf").symlink_to(private)
    output = tmp_path / "release"
    operations.snapshot_backend(source, output)
    assert (output / "app/plugins/example/assets/leak.pdf").is_symlink()


def test_full_plugin_publish_replaces_mutable_files_and_keeps_compiled_entries(tmp_path):
    release = tmp_path / "release"
    installed = tmp_path / "installed"
    put(release / "example/manifest.json", "{}")
    put(release / "example/assets/files/guide.pdf", "current")
    put(installed / "example/assets/files/deleted.pdf", "old")
    old_entry = put(installed / "example/browser.old.mjs", "old module")
    operations.publish_plugins(release, installed)
    assert (installed / "example/assets/files/guide.pdf").read_text() == "current"
    assert not (installed / "example/assets/files/deleted.pdf").exists()
    assert old_entry.is_file()
    (release / "example/assets/files/guide.pdf").unlink()
    operations.publish_plugins(release, installed)
    assert not (installed / "example/assets/files/guide.pdf").exists()
    assert old_entry.is_file()


def test_cleanup_retains_ready_rollback_and_unapplied_backend_build(existing_deployment):
    deploy = existing_deployment
    store = deploy.store
    put(deploy.source / "app/plugins/private/plugin.py", "# untracked local plugin")
    write(store.var / "ready.yaml", deploy.active)
    releases = []

    def update():
        operations.update_backend(store)
        release = read(store.var / "active.yaml")
        assert read(store.var / "ready.yaml") == release
        backend = operations.backend_directory(store, release)
        for mount in deploy.container["Mounts"]:
            if mount["Destination"] == "/workspace/backend":
                mount["Source"] = str(backend)
        releases.append(release)
        return backend

    pending = update()
    assert read(store.var / "rollback.yaml") == deploy.active
    assert deploy.backend.is_dir()
    write(store.var / "built.yaml", {**releases[0], "release": "pending-frontend"})
    old = update()
    again = update()
    newest = update()
    assert read(store.var / "rollback.yaml") == releases[-2]
    assert pending.is_dir() and again.is_dir() and newest.is_dir()
    assert not old.parent.exists()
    assert not deploy.backend.exists()  # legacy copy becomes unreferenced after a later success
    assert str(old) not in git(deploy.source, "worktree", "list", "--porcelain")
    assert (pending / "app/plugins/private/plugin.py").is_file()


def test_cleanup_preserves_modified_or_locked_or_unknown_worktree(existing_deployment):
    deploy = existing_deployment
    store = deploy.store
    dirs = []
    for n in range(6):
        directory = store.var / "releases" / f"20261212T12000{n}-abcdef"
        target = directory / "backend"
        directory.mkdir()
        git(deploy.source, "worktree", "add", "--detach", target, "HEAD")
        dirs.append(directory)
    put(dirs[0] / "backend/app/plugins/committed/plugin.py", "# keep local edits")
    put(dirs[1] / "backend/config.yaml", "ignored local file")
    git(deploy.source, "worktree", "lock", dirs[2] / "backend")
    put(dirs[3] / "unidentified", "other files")
    put(dirs[4] / "release.yaml", "mode: docker")  # unknown manifest
    operations.prune_backend_worktrees(store, deploy.active)
    assert all((p / "backend/.git").is_file() for p in dirs[:5])
    assert not dirs[5].exists()  # old clean, detached candidate before manifest creation


def test_legacy_private_worktrees_only_pruned_if_source_contents_match(existing_deployment):
    deploy = existing_deployment
    plugin = Path("app/plugins/private")
    put(deploy.source / plugin / "plugin.py", "# known\n")
    put(deploy.source / plugin / ".local/credentials", "ignored by copy")
    candidates = []
    for n, contents in enumerate(["# known\n", "# older or locally edited\n"]):
        directory = deploy.store.var / "releases" / f"20261212T10000{n}-abcdef"
        directory.mkdir()
        backend = directory / "backend"
        git(deploy.source, "worktree", "add", "--detach", backend, "HEAD")
        put(backend / plugin / "plugin.py", contents)
        write(
            directory / "release.yaml",
            {
                **deploy.active,
                "backend_release": directory.name,
                "local_backend_plugins": ["private"],
            },
        )
        candidates.append(directory)
    operations.prune_backend_worktrees(deploy.store, deploy.active)
    assert not candidates[0].exists()
    assert candidates[1].is_dir()
