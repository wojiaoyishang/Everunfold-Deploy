"""Build inputs for the disposable Docker connection checker."""

import hashlib
import json

FILES = (
    "pyproject.toml",
    "uv.lock",
    "docker/setup.Dockerfile",
    "docker/uv-sync.sh",
    "deploy/config_model.py",
    "deploy/config_probes.py",
    "deploy/config_validation.py",
    "deploy/probe.py",
    "deploy/storage.py",
)


def prepare_context(source, context, build_args):
    """Hash the exact files offered to Docker, including their relative paths."""
    inputs = {}
    for name in FILES:
        data = (source / name).read_bytes()
        dest = context / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(data)
        inputs[name] = hashlib.sha256(data).hexdigest()
    key = json.dumps([inputs, build_args], sort_keys=True).encode()
    return "everunfold-setup:" + hashlib.sha256(key).hexdigest()[:20]
