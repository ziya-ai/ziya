"""validate_model_configs() knows every key the shipped catalog uses.

It runs at startup and reports unknown keys as probable typos.  It reported
``supports_tool_search`` on Claude Fable 5.2 as unknown although
app/providers/bedrock.py and app/utils/mcp_ondemand.py read it, so the one
warning every start printed was about a key that was right.
"""
import app.config.models_config as mc


def _unknown_key_issues():
    return [i for i in mc.validate_model_configs() if "unknown" in i]


def test_the_shipped_catalog_has_no_unknown_keys():
    assert _unknown_key_issues() == []


def test_supports_tool_search_is_a_known_key_and_is_in_use():
    assert "supports_tool_search" in mc._VALID_MODEL_CONFIG_KEYS
    users = [f"{ep}/{name}" for ep, models in mc.MODEL_CONFIGS.items()
             for name, cfg in models.items() if "supports_tool_search" in cfg]
    assert users, "no model sets supports_tool_search: this test checks nothing"


def test_a_key_missing_from_the_list_is_reported(monkeypatch):
    # The check itself works: without the key in the list, the models that
    # set it are reported (what happened before it was added).
    monkeypatch.setattr(mc, "_VALID_MODEL_CONFIG_KEYS",
                        mc._VALID_MODEL_CONFIG_KEYS - {"supports_tool_search"})
    issues = _unknown_key_issues()
    assert issues and all("supports_tool_search" in i for i in issues)


def test_a_misspelt_key_is_reported(monkeypatch):
    monkeypatch.setitem(mc.MODEL_CONFIGS, "_keytest", {"m": {"suports_vision": True}})
    assert any("_keytest/m" in i and "suports_vision" in i for i in _unknown_key_issues())
