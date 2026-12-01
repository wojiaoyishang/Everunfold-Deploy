import json
import shutil
import subprocess
import sys

import pytest
from frontend_toolchain import check_native_frontend
from probe_image import FILES, prepare_context
from storage import ROOT


def test_probe_tag_tracks_every_staged_input_and_the_build_args(tmp_path):
    source = tmp_path / "source"
    original = prepare_context(ROOT, source, [])
    (source / "README.md").touch()
    context = tmp_path / "context"
    assert prepare_context(source, context, []) == original
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import probe",
            str(context / "deploy"),
        ],
        check=True,
    )
    assert sorted(
        p.relative_to(context).as_posix() for p in context.rglob("*") if p.is_file()
    ) == sorted(FILES)
    assert (
        prepare_context(source, context, ["--build-arg", "EVERUNFOLD_PYPI_INDEX=custom"])
        != original
    )
    for name in FILES:
        file = source / name
        old = file.read_bytes()
        file.write_bytes(old + b"\n")
        assert prepare_context(source, context, []) != original, name
        assert (context / name).read_bytes() == old + b"\n"
        file.write_bytes(old)


@pytest.mark.skipif(
    not all(shutil.which(cmd) for cmd in ("node", "npm", "rsync")),
    reason="native frontend toolchain",
)
@pytest.mark.parametrize("incompatible", [None, "node", "npm"])
def test_native_preflight_uses_the_checkout_engine_ranges(tmp_path, incompatible):
    engines = {
        tool: subprocess.check_output([tool, "--version"], text=True).strip().removeprefix("v")
        for tool in ("node", "npm")
    }
    if incompatible:
        engines[incompatible] = "<1"
    manifest = json.dumps({"engines": engines})
    (tmp_path / "package.json").write_text(manifest)
    if incompatible:
        with pytest.raises(ValueError, match="原生构建工具预检失败"):
            check_native_frontend(tmp_path)
    else:
        check_native_frontend(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["package.json"]
    assert (tmp_path / "package.json").read_text() == manifest


@pytest.mark.skipif(not shutil.which("rsync"), reason="uses the frontend builder's rsync")
def test_shell_builder_isolates_host_and_reuses_installation(tmp_path):
    import os

    source, work, out, plugins = (tmp_path / name for name in ("src", "work", "out", "plugins"))
    for directory in ("src/plugins/sample", "public/themes/example", "tools"):
        (source / directory).mkdir(parents=True)
    for name in (
        "package.json",
        "package-lock.json",
        "contracts.lock.json",
        ".npmrc",
        ".prettierrc.json",
        "next.config.ts",
        "tsconfig.json",
        "tsconfig.plugins.json",
        "src/plugins/sample/index.ts",
    ):
        (source / name).touch()
    (source / "src/shared.ts").touch()
    (source / "src/plugins/sample/shared.ts").symlink_to("../../shared.ts")
    for path in (out, plugins):
        path.mkdir()
    (work / "other-user").mkdir(parents=True)
    fake = tmp_path / "bin/npm"
    fake.parent.mkdir()
    fake.write_text("""#!/usr/bin/env bash
set -eu
case "$1 $2" in
  'config get') echo fixture ;;
  'ci --ignore-scripts') mkdir node_modules; echo install >> "$TRACE" ;;
  'run build:host')
    test ! -e src/plugins && test ! -e public/themes && test -d node_modules || exit 1
    mkdir -p .next var/cache/{build,contracts}
    echo host > .next/BUILD_ID ;;
  'run plugins:build')
    test -f src/plugins/sample/index.ts && test -f src/plugins/sample/shared.ts && test -d node_modules || exit 1
    printf '%s\\n' "$@" > "$PLUGIN_OUTPUT/args"
    test "${FAIL_PLUGINS:-0}" = 0 ;;
  *) exit 2 ;;
esac
""")
    fake.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(fake.parent) + os.pathsep + os.environ["PATH"],
        "SOURCE_ROOT": str(source),
        "BUILD_ROOT": str(work),
        "OUTPUT_ROOT": str(out),
        "PLUGIN_OUTPUT": str(plugins),
        "TRACE": str(tmp_path / "trace"),
        "EVERUNFOLD_NPM_REGISTRY": "",
    }
    script = ROOT / "docker/frontend-build.sh"
    subprocess.run(["bash", script, "build-all", "v1"], env=env, check=True)
    assert (out / "v1/.next/BUILD_ID").read_text() == "host\n"
    assert not (out / "v1/src/plugins").exists()
    assert (tmp_path / "trace").read_text().splitlines() == ["install"]
    subprocess.run(["bash", script, "build-plugins", "sample"], env=env, check=True)
    assert (plugins / "args").read_text().splitlines()[-2:] == ["--plugin", "sample"]
    assert (tmp_path / "trace").read_text().splitlines() == ["install", "install"]
    failed = subprocess.run(["bash", script, "build-plugins"], env={**env, "FAIL_PLUGINS": "1"})
    assert failed.returncode != 0
    assert list(work.iterdir()) == [work / "other-user"]
