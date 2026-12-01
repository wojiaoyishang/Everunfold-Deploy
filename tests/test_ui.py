import asyncio

from config_copy import CopyText
from config_ui import ACTIONS, Editor, PairingForm, SetupApp
from configure import configure
from storage import read
from textual.widgets import DataTable, Input, OptionList


def test_save_stays_open_and_editable(configured):
    store = configured()

    async def run():
        app = SetupApp(configure(store))
        async with app.run_test(size=(130, 46)) as pilot:
            await pilot.click("#save")
            await pilot.pause()
            assert app.saved
            assert not app._exit
            assert "保存成功" in "\n".join(app.query_one("#checks").transcript)
            await pilot.click("#edit")
            await pilot.pause()
            assert isinstance(app.screen, Editor)
            await pilot.press("escape")

    asyncio.run(run())
    assert read(store.path)["component"] == "everunfold-deploy"


def test_celery_pool_and_strategy_are_lists(configured):
    store = configured("docker")
    config = configure(store)

    async def run():
        app = SetupApp(config)
        async with app.run_test(size=(86, 28)) as pilot:
            table = app.query_one(DataTable)
            for key in ("pool", "worker_strategy"):
                table.move_cursor(
                    row=next(i for i, item in enumerate(config.fields) if item.key == key)
                )
                app.action_edit()
                await pilot.pause()
                assert app.screen.query_one(OptionList).highlighted == 0
                assert not app.screen.query(Input)
                await pilot.press("down", "enter")
                await pilot.pause()
            assert config.get("worker_strategy") == "auto"
            assert not config.errors()
            config.save()

    asyncio.run(run())
    backend = read(store.path)["backend"]["environment"]
    assert backend["WORKER_POOL"] == "prefork"
    assert backend["WORKER_AUTOSCALE"] == "4,1"


def test_sync_does_not_apply_unsaved_settings(configured):
    store = configured()
    saved = store.path.read_bytes()
    config = configure(store)
    field = next(item for item in config.fields if item.key == "database")
    changed_database = "postgresql+asyncpg://test:test@127.0.0.1:5433/test"
    config.edit(field, changed_database)

    async def run():
        app = SetupApp(config)
        async with app.run_test(size=(130, 46)) as pilot:
            await pilot.click("#sync")
            await pilot.pause()
            assert app.return_value == ACTIONS["sync"]

    asyncio.run(run())
    assert store.path.read_bytes() == saved
    assert config.get("database") == changed_database


def test_docker_quick_actions_fit_and_restart_leaves_draft_unsaved(configured):
    store = configured("docker")
    saved = store.path.read_bytes()
    config = configure(store)
    field = next(item for item in config.fields if item.key == "database")
    database = "postgresql+asyncpg://test:test@127.0.0.1:5433/test"
    config.edit(field, database)

    async def run():
        app = SetupApp(config)
        async with app.run_test(size=(86, 28)) as pilot:
            for action in (
                "rebuild-frontend",
                "start",
                "update-backend",
                "restart",
                "build-plugins",
                "hot-update-frontend",
            ):
                region = app.query_one("#" + action).region
                assert region.bottom < 28
                assert 0 <= region.x < region.right <= 86
            await pilot.click("#restart")
            await pilot.pause()
            assert app.return_value == ACTIONS["restart"]

    asyncio.run(run())
    assert store.path.read_bytes() == saved
    assert config.get("database") == database


def test_backend_update_confirms_with_saved_config(configured):
    store = configured("docker")
    saved = store.path.read_bytes()
    config = configure(store)
    field = next(item for item in config.fields if item.key == "database")
    database = "postgresql+asyncpg://test:test@127.0.0.1:5433/test"
    config.edit(field, database)

    async def run():
        app = SetupApp(config)
        async with app.run_test(size=(86, 28)) as pilot:
            assert await pilot.click("#update-backend")
            assert await pilot.click("#no")
            await pilot.pause()
            assert app.return_value is None
            assert await pilot.click("#update-backend")
            assert await pilot.click("#yes")
            await pilot.pause()
            assert app.return_value == ACTIONS["update-backend"]

    asyncio.run(run())
    assert store.path.read_bytes() == saved
    assert config.get("database") == database


def test_native_wizard_has_no_backend_update_button(configured):
    async def run():
        app = SetupApp(configure(configured("native")))
        async with app.run_test(size=(86, 28)):
            assert not app.query("#update-backend")

    asyncio.run(run())


def test_migration_confirmation_saves_without_creating_a_backup(configured):
    store = configured("native")
    config = configure(store)
    config.edit(next(field for field in config.fields if field.key == "backend_listen"), "8101")

    async def run():
        app = SetupApp(config)
        async with app.run_test(size=(86, 28)) as pilot:
            app.finish("migrate")
            await pilot.pause()
            assert "不备份部署配置" in app.screen.message
            assert await pilot.click("#yes")
            await pilot.pause()
            assert app.return_value == ACTIONS["migrate"]

    asyncio.run(run())
    assert read(store.path)["backend"]["environment"]["API_PORT"] == "8101"
    assert not store.backup_path.exists()


def test_pairing_view_and_export_stay_out_of_results_log(configured):
    config = configure(configured("docker"))
    exported = []

    async def export(node, receiver, allow_private_http):
        exported.append((node, receiver, allow_private_http))
        return "encoded-pairing-result"

    config.export_node = export

    async def run():
        app = SetupApp(config)
        async with app.run_test(size=(86, 28)) as pilot:
            assert await pilot.click("#pairing_keys")
            assert isinstance(app.screen, CopyText)
            assert all(
                config.get(key) in app.screen.text for key in ("node", "inbound", "outbound")
            )
            await pilot.press("escape")
            assert await pilot.click("#export_pairing")
            await pilot.pause()
            assert isinstance(app.screen, PairingForm)
            app.screen.query_one("#pairing-node", Input).value = "web-remote"
            app.screen.query_one("#pairing-receiver", Input).value = "https://web.example.test"
            assert await pilot.click("#export")
            await pilot.pause()
            assert exported == [("web-remote", "https://web.example.test", False)]
            assert isinstance(app.screen, CopyText)
            assert app.screen.encoded == "encoded-pairing-result"
            assert app.screen.command == "./setup.sh --docker --connection-base64"
            assert app.screen.native_command == "./setup.sh --native --connection-base64"
            assert app.screen.native_command in app.screen.text
            await pilot.press("escape")
            log = "\n".join(app.query_one("#checks").transcript)
            assert all(config.get(key) not in log for key in ("inbound", "outbound"))
            assert "encoded-pairing-result" not in log

    asyncio.run(run())
