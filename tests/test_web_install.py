"""Installation is a one-use capability, including when a database changes mid-review."""

import json
import secrets
import stat
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest
from argon2 import PasswordHasher
from config_model import Check
from install_plan import CombinedPlan, Issue
from storage import Store
from web_install import Handler, Session


@pytest.fixture
def wizard(tmp_path):
    plan = CombinedPlan(Store(tmp_path / "config.yaml"), "native")
    plan.db_state = "empty"

    async def probe():
        return [Check("PostgreSQL", "ok", "ready", plan.db_state)]

    plan.form.probe = probe
    return Session(plan, "http://127.0.0.1:3080")


@pytest.fixture
def values():
    secret = secrets.token_urlsafe(18)
    return dict(
        username="author",
        password=secret,
        repeat=secret,
        zone="Asia/Shanghai",
        title="我的博客",
        language="zh-CN",
        api="https://api.example.org",
        site="https://blog.example.org",
        pgHost="::1",
        pgPort="5432",
        pgName="test",
        pgUser="test",
        pgPassword="a/@b",
        redisHost="redis",
        redisPort="6379",
        redisPassword="p@ss",
        consolePassword=secrets.token_urlsafe(18),
        proxies="127.0.0.1",
    )


def unlock(session):
    return session.handle("unlock", "", {"code": session.code})["token"]


def test_install_authority_expires_and_is_bounded(wizard):
    for _ in range(8):
        with pytest.raises(Issue, match="安装码无效"):
            wizard.handle("unlock", "", {"code": "wrong"})
    with pytest.raises(Issue, match="次数过多"):
        unlock(wizard)
    wizard.expires = 0
    with pytest.raises(Issue, match="过期"):
        unlock(wizard)


def test_private_code_file_consumed_only_once(tmp_path, wizard, capsys):
    path = tmp_path / "install-code"
    wizard.announce(path)
    code = path.read_text().strip()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert code and code not in capsys.readouterr().out
    token = wizard.handle("unlock", "", {"code": code})["token"]
    assert not path.exists()
    with pytest.raises(Issue):
        wizard.handle("unlock", "", {"code": code})
    wizard.expires = 0
    with pytest.raises(Issue):
        wizard.handle("status", token, {})


def test_no_host_or_origin_substitution(wizard):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.session = wizard
        host = f"127.0.0.1:{server.server_port}"
        wizard.origin = "http://" + host
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            for authority, origin in [
                ("other.invalid", wizard.origin),
                (host, "https://other.invalid"),
            ]:
                conn = HTTPConnection(host, timeout=2)
                conn.request(
                    "POST",
                    "/setup/unlock",
                    json.dumps({"code": wizard.code}),
                    {"Host": authority, "Origin": origin, "Content-Type": "application/json"},
                )
                assert conn.getresponse().status == 403
                conn.close()
            assert wizard.code and not wizard.token
        finally:
            server.shutdown()
            thread.join()


def test_install_rechecks_empty_database_and_unchanged_config(wizard, values):
    token = unlock(wizard)
    result = wizard.handle("check", token, values)
    assert not wizard.plan.path.exists()
    wizard.plan.db_state = "current"
    with pytest.raises(Issue, match="空库"):
        wizard.handle("commit", token, {"review": result["review"]})
    assert not wizard.plan.path.exists()
    wizard.plan.db_state = "empty"
    wizard.plan.path.write_text("external change")
    with pytest.raises(Issue, match="已变化"):
        wizard.handle("commit", token, {"review": result["review"]})
    assert wizard.plan.path.read_text() == "external change"


def test_first_install_then_restore_keeps_credentials(wizard, values):
    token = unlock(wizard)
    result = wizard.handle("check", token, values)
    with pytest.raises(Issue):
        wizard.handle("commit", token, {"review": "stale"})
    wizard.handle("commit", token, {"review": result["review"]})
    with pytest.raises(Issue):
        wizard.handle("commit", token, {"review": result["review"]})
    raw = wizard.plan.path.read_text()
    status = json.dumps(wizard.handle("status", token, {}))
    for value in (values["password"], values["consolePassword"]):
        assert value not in raw and value not in status
    plan = CombinedPlan(Store(wizard.plan.path), "native")
    assert plan.kind == "restore"
    assert "a%2F%40b" in raw and "p%40ss" in raw
    for code in ("empty", "migration", "unmanaged", "current"):
        wizard.plan.db_state = code
        plan.form.probe = wizard.plan.form.probe
        if code == "current":
            plan.check({})
            plan.save()
        else:
            with pytest.raises(Issue):
                plan.check(values)
    backend = Store(wizard.plan.path).doc["backend"]
    assert backend["application"]["nodes_monitor"]["trusted_tls_proxy_ips"] == ["127.0.0.1"]
    assert PasswordHasher().verify(
        backend["application"]["nodes_monitor"]["password_hash"], values["consolePassword"]
    )
    assert PasswordHasher().verify(
        backend["environment"]["EVERUNFOLD_INSTALL_ADMIN_HASH"], values["password"]
    )


def test_missing_config_with_persisted_data_refuses_setup(tmp_path):
    directory = tmp_path / "data/backend"
    directory.mkdir(parents=True)
    (directory / "media").touch()
    with pytest.raises(Issue, match="原实例"):
        CombinedPlan(Store(tmp_path / "config.yaml"), "native")


def test_one_backend_multiple_invitations_do_not_create_credentials(wizard, values):
    token = unlock(wizard)
    for ids in ("Web-Main", "remote,REMOTE", "bad id", ",empty"):
        with pytest.raises(Issue):
            wizard.handle("check", token, dict(values, planned=ids))
    values.update(localNode="west", planned="north,south")
    review = wizard.handle("check", token, values)
    reply = wizard.handle("commit", token, {"review": review["review"]})
    assert reply["console"] == values["api"] + "/_nodes"
    config = Store(wizard.plan.path).doc
    assert config["backend"]["assistant"]["node"] == "west"
    assert config["backend"]["application"]["nodes_monitor"]["planned_frontends"] == [
        "north",
        "south",
    ]
    assert "north" not in str(config["frontend"])
    assert "south" not in str(config["backend"]["environment"])
