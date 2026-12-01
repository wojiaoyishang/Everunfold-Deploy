import sys

import main
import pytest
from storage import lock


def test_update_backend_cli_uses_saved_config_and_operation_lock(configured, monkeypatch):
    store = configured("docker")
    saved = store.path.read_bytes()
    calls = []

    def update(target):
        calls.append(target.path)
        with pytest.raises(ValueError, match="另一个 setup 正在执行"):
            with lock(target.var / "operation.lock"):
                pytest.fail("backend-only update must hold the operation lock")

    def unexpected(*args, **kwargs):
        pytest.fail("backend-only update must dispatch directly without configuring or building")

    monkeypatch.setenv("CONFIG_FILE", str(store.path))
    monkeypatch.setattr(sys, "argv", ["setup.sh", "--docker", "update-backend"])
    monkeypatch.setattr(main, "update_backend", update)
    monkeypatch.setattr(main, "configure", unexpected)
    monkeypatch.setattr(main, "build", unexpected)

    main.main()

    assert calls == [store.path]
    assert store.path.read_bytes() == saved


@pytest.mark.parametrize(
    ("saved_mode", "command_mode"), [("native", "docker"), ("docker", "native")]
)
def test_update_backend_cli_rejects_native_mode(configured, monkeypatch, saved_mode, command_mode):
    store = configured(saved_mode)
    monkeypatch.setenv("CONFIG_FILE", str(store.path))
    monkeypatch.setattr(sys, "argv", ["setup.sh", "--" + command_mode, "update-backend"])
    monkeypatch.setattr(main, "update_backend", lambda _: pytest.fail("not a Docker operation"))

    with pytest.raises(ValueError, match="已保存的 Docker 部署"):
        main.main()
