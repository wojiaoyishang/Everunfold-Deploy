import subprocess
from pathlib import Path

import pytest
from operations import update_sources


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def origin(path, role):
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.invalid")
    files = (
        ("pyproject.toml", "uv.lock", "deploy/runtime_check.py")
        if role == "backend"
        else ("package-lock.json", "contracts.lock.json", "tools/plugins/run.mts")
    )
    for name in files:
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("test\n")
    git(path, "add", ".")
    git(path, "commit", "-m", "initial")


def repositories(store, tmp_path):
    d = store.doc["deployment"]
    d["auto_pull"] = "1"
    for role in ("backend", "frontend"):
        remote = tmp_path / (role + "-origin")
        origin(remote, role)
        d[role + "_repo"] = str(remote)
    return d


def commit_file(path, name, content):
    (path / name).write_bytes(content)
    git(path, "add", "--", name)
    git(path, "commit", "-m", f"change {name}")
    return git(path, "rev-parse", "HEAD")


def worktree_changes(path):
    return (
        git(path, "status", "--porcelain", "--ignored"),
        git(path, "diff", "--cached", "--binary"),
        git(path, "diff", "--binary"),
        git(path, "stash", "list"),
    )


def test_clone_then_fast_forward(configured, tmp_path):
    store = configured()
    d = repositories(store, tmp_path)
    update_sources(store)
    remote = Path(d["backend_repo"])
    commit_file(remote, "change", b"updated")
    update_sources(store)
    assert (Path(d["backend_source"]) / "change").read_text() == "updated"


def test_fast_forward_preserves_nonconflicting_changes(configured, tmp_path):
    store = configured()
    d = repositories(store, tmp_path)
    update_sources(store)
    local, remote = Path(d["backend_source"]), Path(d["backend_repo"])
    tracked = local / "pyproject.toml"
    tracked.write_bytes(b"staged content\n")
    git(local, "add", "--", tracked.name)
    tracked.write_bytes(b"worktree content\n")
    untracked = local / "local draft.txt"
    untracked.write_bytes(b"local draft\n")
    ignored = local / "server-only.txt"
    (local / ".git/info/exclude").write_text(f"{ignored.name}\n")
    ignored.write_bytes(b"server-only content\n")
    git(local, "config", "merge.autostash", "true")
    git(local, "config", "pull.autostash", "true")
    changes = worktree_changes(local)
    incoming = commit_file(remote, "upstream.txt", b"upstream change\n")

    update_sources(store)

    assert git(local, "rev-parse", "HEAD") == incoming
    assert (local / "upstream.txt").read_bytes() == b"upstream change\n"
    assert tracked.read_bytes() == b"worktree content\n"
    assert untracked.read_bytes() == b"local draft\n"
    assert ignored.read_bytes() == b"server-only content\n"
    assert worktree_changes(local) == changes


@pytest.mark.parametrize("stage", [False, True], ids=["unstaged", "staged"])
def test_fast_forward_rejects_tracked_conflicts_without_autostashing(configured, tmp_path, stage):
    store = configured()
    d = repositories(store, tmp_path)
    update_sources(store)
    local, remote = Path(d["backend_source"]), Path(d["backend_repo"])
    tracked = local / "pyproject.toml"
    tracked.write_bytes(b"local edit\n")
    if stage:
        git(local, "add", "--", tracked.name)
    git(local, "config", "merge.autostash", "true")
    git(local, "config", "pull.autostash", "true")
    head, changes = git(local, "rev-parse", "HEAD"), worktree_changes(local)
    commit_file(remote, tracked.name, b"conflicting upstream edit\n")

    with pytest.raises(ValueError):
        update_sources(store)

    assert git(local, "rev-parse", "HEAD") == head
    assert tracked.read_bytes() == b"local edit\n"
    assert worktree_changes(local) == changes


@pytest.mark.parametrize("ignored", [False, True], ids=["untracked", "ignored"])
def test_fast_forward_rejects_untracked_path_collision(configured, tmp_path, ignored):
    store = configured()
    d = repositories(store, tmp_path)
    update_sources(store)
    local, remote = Path(d["backend_source"]), Path(d["backend_repo"])
    file = local / "local draft.txt"
    if ignored:
        git(local, "branch", "-m", "deploy/local=keep")
        git(local, "config", "branch.deploy/local=keep.mergeOptions", "--overwrite-ignore")
        (local / ".git/info/exclude").write_text(f"{file.name}\n")
    file.write_bytes(b"local content\n")
    head, changes = git(local, "rev-parse", "HEAD"), worktree_changes(local)
    assert ("!! " if ignored else "?? ") in changes[0]
    commit_file(remote, file.name, b"upstream takes this path\n")

    with pytest.raises(ValueError):
        update_sources(store)

    assert git(local, "rev-parse", "HEAD") == head
    assert file.read_bytes() == b"local content\n"
    assert worktree_changes(local) == changes
    if ignored:
        assert (
            git(local, "config", "--get", "branch.deploy/local=keep.mergeOptions")
            == "--overwrite-ignore"
        )


@pytest.mark.parametrize("inside_git", [False, True], ids=["non-git", "nested-in-git"])
def test_non_git_source_directory_is_untouched(configured, tmp_path, inside_git):
    store = configured()
    d = repositories(store, tmp_path)
    parent = Path(d["backend_repo"]) if inside_git else tmp_path
    other = parent / "not-git"
    other.mkdir()
    (other / "file").write_text("keep")
    d["backend_source"] = str(other)
    with pytest.raises(ValueError):
        update_sources(store)
    assert (other / "file").read_text() == "keep"


def test_diverged_history_requires_manual_resolution(configured, tmp_path):
    store = configured()
    d = repositories(store, tmp_path)
    update_sources(store)
    local, remote = Path(d["backend_source"]), Path(d["backend_repo"])
    git(local, "config", "user.name", "Test")
    git(local, "config", "user.email", "test@example.invalid")
    git(local, "config", "pull.rebase", "true")
    head = commit_file(local, "local", b"local")
    commit_file(remote, "remote", b"remote")

    with pytest.raises(ValueError):
        update_sources(store)

    assert git(local, "rev-parse", "HEAD") == head
    assert (local / "local").read_bytes() == b"local"
    assert not (local / "remote").exists()
    assert worktree_changes(local) == ("", "", "", "")


def test_detached_checkout_requires_branch_selection(configured, tmp_path):
    store = configured()
    d = repositories(store, tmp_path)
    update_sources(store)
    local, remote = Path(d["backend_source"]), Path(d["backend_repo"])
    git(local, "switch", "--detach")
    head = git(local, "rev-parse", "HEAD")
    commit_file(remote, "incoming.txt", b"incoming")

    with pytest.raises(ValueError, match="请切换到要更新的分支"):
        update_sources(store)

    assert git(local, "rev-parse", "HEAD") == head
    assert not (local / "incoming.txt").exists()


def test_updates_disabled_do_not_call_git(configured, tmp_path):
    store = configured()
    d = repositories(store, tmp_path)
    update_sources(store)
    d["auto_pull"] = "0"
    d["backend_repo"] = "https://invalid.example/no-network"
    (Path(d["backend_source"]) / "uncommitted").write_text("local")
    update_sources(store)


def test_frontend_only_update_does_not_check_or_pull_backend(configured, tmp_path):
    store = configured("docker")
    d = repositories(store, tmp_path)
    update_sources(store)
    backend = Path(d["backend_source"])
    backend_head = git(backend, "rev-parse", "HEAD")
    commit_file(Path(d["backend_repo"]), "change", b"updated backend")
    d["backend_repo"] = str(tmp_path / "unconfigured")
    (backend / "keep").write_text("uncommitted backend change")
    frontend = Path(d["frontend_repo"])
    commit_file(frontend, "change", b"updated frontend")
    update_sources(store, ("frontend",))
    assert (Path(d["frontend_source"]) / "change").read_text() == "updated frontend"
    assert git(backend, "rev-parse", "HEAD") == backend_head
    assert (backend / "keep").read_text() == "uncommitted backend change"
