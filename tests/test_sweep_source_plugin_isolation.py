"""Reading the operator's sweep deck must not leave plugins registered.

The deck readers call ``app.plugins.initialize()`` because the deck may be
encrypted.  Registration lasts for the process, so with
``ZIYA_LOAD_INTERNAL_PLUGINS`` set an encryption provider stayed registered
and every later test wrote its fixture records encrypted: about 300 tests
failed, or did not, depending on where the shuffle put the first deck read
(found 2026-12-03 by replaying a recorded test order).

The fake enterprise module below registers the same kinds of provider the
real one does.  No real plugin is loaded and no deck is read.
"""
import os
import re
import sys
import types
from pathlib import Path

import pytest

import app.plugins as plugins
from tests import sweep_task_source as sts


@pytest.fixture
def enterprise(monkeypatch):
    """An enterprise plugin module that initialize() will load."""
    probe = types.SimpleNamespace(provider_id="leak-probe", priority=1,
                                  should_apply=lambda: True)

    def register():
        plugins._encryption_providers.append(probe)
        plugins._data_retention_providers.append(probe)
        plugins._remote_auth_providers["leak-probe"] = probe
        os.environ["ZZ_LEAK_PROBE_API_KEY"] = "set-by-plugin"

    monkeypatch.delenv("ZZ_LEAK_PROBE_API_KEY", raising=False)
    module = types.ModuleType("zz_fake_enterprise_plugins")
    module.register = register
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(plugins, "_ENTERPRISE_PLUGIN_MODULES", (module.__name__,))
    monkeypatch.setenv("ZIYA_LOAD_INTERNAL_PLUGINS", "1")
    monkeypatch.setattr(plugins, "_initialized", False)
    return probe


def _registered(probe):
    return (probe in plugins._encryption_providers
            or probe in plugins._data_retention_providers
            or "leak-probe" in plugins._remote_auth_providers
            or "ZZ_LEAK_PROBE_API_KEY" in os.environ)


def test_deck_read_loads_plugins_and_puts_everything_back(enterprise, monkeypatch):
    import app.utils.encryption as encryption
    import app.plugins.data_retention as data_retention
    before = {name: (value.copy()) for name, value in vars(plugins).items()
              if name.startswith("_") and isinstance(value, (list, dict))}
    seen = {}

    def resolve_card(root, name):
        # What a real read does: it runs with the plugins loaded, and builds
        # singletons from them.
        seen["during"] = _registered(enterprise)
        seen["initialized"] = plugins._initialized
        encryption._encryptor = object()
        data_retention._enforcer = object()
        return None, None

    monkeypatch.setattr("app.cli_card_runner.resolve_card", resolve_card)
    assert sts._card_sweep() is None
    assert seen == {"during": True, "initialized": True}     # the read had its plugins
    assert not _registered(enterprise)
    after = {name: value for name, value in vars(plugins).items() if name in before}
    assert after == before                                    # every registry, not only those three
    assert plugins._initialized is False
    assert encryption._encryptor is None and data_retention._enforcer is None


def test_a_failed_read_still_puts_everything_back(enterprise, monkeypatch):
    def resolve_card(root, name):
        assert _registered(enterprise)
        raise RuntimeError("unreadable store")

    monkeypatch.setattr("app.cli_card_runner.resolve_card", resolve_card)
    assert sts._card_sweep() is None
    assert "unreadable store" in (sts.last_error or "")
    assert not _registered(enterprise) and plugins._initialized is False


def test_no_test_initializes_plugins_outside_the_scoped_reader():
    # The leak came from two call sites; a third would bring it back.
    here = Path(__file__).resolve().parent
    direct = re.compile(r"\binitialize\(\)")
    names = re.compile(r"from app\.plugins import[^\n]*\binitialize\b|plugins\.initialize\(")
    offenders = sorted(
        p.name for p in here.rglob("test_*.py")
        if p.name != Path(__file__).name
        and names.search(text := p.read_text(errors="replace")) and direct.search(text))
    assert offenders == []
    assert "with deck_plugins():" in (here / "sweep_task_source.py").read_text()
    assert "with deck_plugins():" in (here / "test_sweep_card_handoffs.py").read_text()
