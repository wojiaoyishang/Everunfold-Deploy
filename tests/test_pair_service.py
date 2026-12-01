import asyncio
import builtins
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pair import enable_node, selected_connection


def test_enabled_node_does_not_load_management(monkeypatch):
    imports = []
    previous_import = builtins.__import__

    def observe(name, *args, **kwargs):
        if name.startswith("app."):
            imports.append(name)
        return previous_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", observe)
    asyncio.run(
        enable_node(
            None, None, SimpleNamespace(entries={"web": SimpleNamespace(enabled=True)}), "web"
        )
    )
    assert not imports


@pytest.mark.parametrize(
    "module_error", [None, "app.modules.settings.node_management", "internal_dependency"]
)
def test_node_mutations_choose_the_available_service(monkeypatch, module_error):
    current, previous = AsyncMock(), AsyncMock()
    imported = builtins.__import__
    legacy_module = "app.plugins.nodes_monitor.management"
    modules = {
        "app.modules.settings.node_registry": SimpleNamespace(NodeRegistration=SimpleNamespace),
        "app.modules.settings.nodes_schemas": SimpleNamespace(NodeChange=SimpleNamespace),
        "app.modules.settings.node_management": SimpleNamespace(manage_node=current),
        legacy_module: SimpleNamespace(manage_node=previous),
    }
    loaded = []

    def load(name, *args, **kwargs):
        if name in modules:
            loaded.append(name)
            if name == "app.modules.settings.node_management" and module_error:
                raise ModuleNotFoundError(name=module_error)
            return modules[name]
        return imported(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", load)
    call = enable_node(None, None, SimpleNamespace(entries={}, revision=3), "web")
    if module_error == "internal_dependency":
        with pytest.raises(ModuleNotFoundError):
            asyncio.run(call)
        assert legacy_module not in loaded
        return
    asyncio.run(call)
    manager = previous if module_error else current
    assert manager.await_args.args[2].action == "add"
    assert manager.await_args.args[2].expected_revision == 3
    assert (legacy_module in loaded) == bool(module_error)


@pytest.mark.parametrize("profiles", [None, {}, {"active": "deleted", "profiles": {}}])
def test_invalid_selected_connection_has_actionable_validation_error(profiles):
    with pytest.raises(ValueError, match="前端当前连接配置无效"):
        selected_connection({"connection_profiles": profiles})
