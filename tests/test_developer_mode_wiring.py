"""Seams between app/utils/developer_mode.py and the code that must use it
(design/developer-mode.md).  tests/test_developer_mode.py covers the module;
a correct module nobody registers changes nothing.

Each hop: switch -> builtin category -> advertised tools -> tool call ->
developer_mode, plus the plugin policy field, the env registry and
/api/config.
"""
import asyncio
import inspect
import os
from pathlib import Path

import pytest

from app.utils import developer_mode as dm

TOOLS = {"state_list", "state_read", "state_query"}


@pytest.fixture
def mode(monkeypatch):
    def set_mode(on: bool):
        monkeypatch.setattr(dm, "_ACTIVATION", (on, "test"))
        from app.mcp import builtin_tools
        builtin_tools.invalidate_category_cache()
    yield set_mode
    from app.mcp import builtin_tools
    builtin_tools.invalidate_category_cache()


def _advertised():
    from app.mcp.builtin_tools import get_enabled_builtin_tools
    return {t.name for t in get_enabled_builtin_tools()}


def test_the_tools_are_advertised_only_when_the_mode_is_on(mode):
    mode(True)
    assert TOOLS <= _advertised()
    mode(False)
    advertised = _advertised()
    assert not (TOOLS & advertised)
    assert "chat_read" in advertised            # control: the list itself was built


def test_the_category_toggle_and_its_env_variable_cannot_turn_it_on(mode, monkeypatch):
    from app.mcp import builtin_tools as bt
    mode(False)
    monkeypatch.setenv("ZIYA_ENABLE_DEVELOPER", "true")
    bt.invalidate_category_cache()
    assert bt.is_builtin_category_enabled("developer") is False
    bt.set_builtin_category_enabled("developer", True)
    assert bt.is_builtin_category_enabled("developer") is False
    assert not (TOOLS & _advertised())
    # Control: the same toggle does govern an ordinary category.
    monkeypatch.setenv("ZIYA_ENABLE_JOBS", "false")
    bt.invalidate_category_cache()
    assert bt.is_builtin_category_enabled("jobs") is False


def test_the_category_cannot_be_turned_off_into_a_cached_on(mode, monkeypatch):
    """The answer is not cached: it follows developer_mode on every call."""
    from app.mcp import builtin_tools as bt
    mode(True)
    assert bt.is_builtin_category_enabled("developer") is True
    monkeypatch.setattr(dm, "_ACTIVATION", (False, "test"))     # no cache invalidation
    assert bt.is_builtin_category_enabled("developer") is False


def test_the_category_is_hidden_from_the_toggle_surfaces():
    from app.mcp.builtin_tools import BUILTIN_TOOL_CATEGORIES, describe_builtin_categories
    assert BUILTIN_TOOL_CATEGORIES["developer"]["hidden"] is True
    assert BUILTIN_TOOL_CATEGORIES["developer"]["enabled_by_default"] is False
    assert "developer" not in {c["category"] for c in describe_builtin_categories()}


def test_a_call_reaches_developer_mode_and_a_refusal_comes_back_as_an_error(mode, monkeypatch):
    from app.mcp.tools.developer_state_tools import StateListTool, StateQueryTool, StateReadTool
    seen = {}
    monkeypatch.setattr(dm, "read_state", lambda path, **kw: seen.update(read=(path, kw)) or {"success": True})
    monkeypatch.setattr(dm, "list_state", lambda **kw: seen.update(list=kw) or {"success": True})
    monkeypatch.setattr(dm, "query_state", lambda sql, **kw: seen.update(query=(sql, kw)) or {"success": True})
    mode(True)
    run = asyncio.run
    assert run(StateReadTool().execute(path="memory/x.json", pointer="/a", conversation_id="c"))["success"]
    assert seen["read"] == ("memory/x.json", {"pointer": "/a", "grep": None, "offset": 0,
                                              "max_chars": dm.DEFAULT_READ_CHARS})
    assert run(StateListTool().execute(path="projects", recursive=True))["success"]
    assert seen["list"] == {"path": "projects", "pattern": None, "recursive": True, "limit": 200}
    assert run(StateQueryTool().execute(sql="select 1", projects=["*"], since_days=7))["success"]
    sql, kw = seen["query"]
    assert sql == "select 1" and kw["projects"] == ["*"] and kw["since_days"] == 7
    assert "current_project_id" in kw

    def refuse(*a, **k):
        raise dm.StateAccessError("never readable (keys)")
    monkeypatch.setattr(dm, "read_state", refuse)
    out = run(StateReadTool().execute(path="keys/ale_key"))
    assert out == {"error": True, "message": "never readable (keys)"}


def test_a_direct_call_is_refused_when_the_mode_is_off(mode):
    """Not advertised is not enough: the call itself must fail."""
    from app.mcp.tools.developer_state_tools import StateListTool, StateQueryTool, StateReadTool
    mode(False)
    for tool, args in ((StateListTool(), {}), (StateReadTool(), {"path": "memory/memories.json"}),
                       (StateQueryTool(), {"sql": "select 1"})):
        out = asyncio.run(tool.execute(**args))
        assert out.get("error") is True and "off" in out["message"], tool.name


def test_the_tools_have_no_write_operation():
    from app.mcp.tools import developer_state_tools as mod
    src = inspect.getsource(mod) + inspect.getsource(dm)
    for needle in ("write_bytes(", "write_text(", ".unlink(", "os.remove(", "shutil.",
                   "open(path, \"w", "register_dataset", "mkdtemp"):
        assert needle not in src, needle


def test_a_task_block_does_not_get_the_tools_by_default():
    from app.utils.task_tool_floor import ALWAYS_AVAILABLE_TOOLS
    assert not (TOOLS & set(ALWAYS_AVAILABLE_TOOLS))


def test_results_are_wrapped_as_data_not_as_local_output():
    from app.mcp.tool_result_demarcation import classify_trust
    for tool in TOOLS:
        assert classify_trust(tool) == "medium", tool
    assert classify_trust("file_read") == "high"                # control


def test_the_plugin_policy_declares_the_veto_and_the_merge_keeps_it(monkeypatch):
    from types import SimpleNamespace
    import app.plugins as plugins
    from app.plugins.interfaces import EncryptionPolicy
    assert EncryptionPolicy().allow_developer_read is True

    def provider(pid, **policy):
        return SimpleNamespace(provider_id=pid, priority=0, should_apply=lambda: True,
                               get_encryption_policy=lambda: EncryptionPolicy(enabled=True, **policy))
    monkeypatch.setattr(plugins, "_encryption_providers", [provider("a"), provider("b")])
    assert plugins.get_effective_encryption_policy().allow_developer_read is True
    monkeypatch.setattr(plugins, "_encryption_providers",
                        [provider("a"), provider("b", allow_developer_read=False)])
    assert plugins.get_effective_encryption_policy().allow_developer_read is False
    monkeypatch.setattr(dm, "_ACTIVATION", (True, "test"))
    assert dm.enabled() is False


def test_the_variable_is_declared_and_the_ui_is_told():
    from app.config.env_registry import REGISTRY
    spec = REGISTRY[dm.ENV_VAR]
    assert spec.type is bool and spec.default is False and spec.cli_flag is None
    root = Path(__file__).resolve().parent.parent
    routes = (root / "app" / "routes" / "model_routes.py").read_text()
    assert "'developerMode': _developer_mode_enabled()," in routes
    assert dm.ENV_VAR in (root / "Docs" / "EnvironmentVariables.md").read_text()
    assert "--developer" not in (root / "app" / "cli.py").read_text()     # no flag, by decision
