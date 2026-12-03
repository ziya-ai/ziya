"""GPT-6 guidance reaches the assembled system prompt on both providers."""
from pathlib import Path

import pytest

from app import extensions
from app.agents import prompts_manager as pm
from app.config.models_config import MODEL_CONFIGS
from app.utils.prompt_extensions import PromptExtensionManager as Manager


HEADING = "GPT-6: TROUBLESHOOT REPORTED PROBLEMS"
MODELS = ["gpt-6-sol", "gpt-6-astra", "gpt-6-luna", "gpt-6.1-sol"]


@pytest.fixture(autouse=True)
def prompt_registry(monkeypatch):
    monkeypatch.setattr(Manager, "_extensions", {k: {} for k in Manager._extensions})
    monkeypatch.setattr(Manager, "_config", {k: {} for k in Manager._config})
    monkeypatch.setattr(pm, "_prompt_cache", {})
    monkeypatch.setattr(pm, "original_template", "BASE\n\n## MCP Tool Usage - CRITICAL INSTRUCTIONS\nLEGACY_XML")
    Manager.load_extensions_from_directory(str(Path(extensions.__file__).parent / "prompt_extensions"))
    # Exercise real discovered family hooks without unrelated global services.
    Manager._extensions["global"] = {}
    monkeypatch.setenv("ZIYA_MODEL", "gpt-6-sol")


def system(endpoint, model, *, model_id=None):
    family = MODEL_CONFIGS[endpoint][model]["family"]
    prompt = pm.get_extended_prompt(
        model_name=model, model_family=family, endpoint=endpoint,
        context={"model_id": model_id} if model_id else {},
    )
    return prompt.format_messages(question="Something is broken")[0].content


@pytest.mark.parametrize("endpoint", ["openai", "bedrock"])
@pytest.mark.parametrize("model", MODELS)
def test_gpt6_guidance_reaches_system_prompt(endpoint, model):
    text = system(endpoint, model)
    assert text.startswith("BASE")
    assert text.count(HEADING) == 1
    assert "start troubleshooting in the same turn" in text
    assert "Do not stop at cataloging symptoms" in text
    assert "read the relevant code or logs" in text
    assert "approval requirements" in text
    assert ("LEGACY_XML" in text) is (endpoint == "bedrock")


@pytest.mark.parametrize("endpoint,model", [
    ("openai", "gpt-5.6-sol"), ("bedrock", "gpt-5.6-sol"),
    ("openai", "gpt-4.1"),
])
def test_other_models_do_not_receive_gpt6_guidance(endpoint, model):
    text = system(endpoint, model)
    assert text.startswith("BASE")
    assert HEADING not in text


@pytest.mark.parametrize("endpoint", ["openai", "bedrock"])
def test_family_guidance_can_be_disabled(endpoint):
    family = MODEL_CONFIGS[endpoint]["gpt-6-sol"]["family"]
    Manager.update_extension_config("family", family, {"enabled": False})
    assert system(endpoint, "gpt-6-sol") == pm.original_template


@pytest.mark.parametrize("model", ["gpt-60-sol", "gpt-5.6-sol", "gpt-6ish"])
def test_non_gpt6_request_wins_over_environment_and_model_id(model):
    prompt = pm.get_extended_prompt(
        model_name=model, model_family="openai-gpt", endpoint="openai",
        context={"model_id": "gpt-6-sol"},
    )
    text = prompt.format_messages(question="Problem")[0].content
    assert text == "BASE"


@pytest.mark.parametrize("model_id", ["gpt-6.1-sol", "us.openai.gpt-6-sol", "global.openai.gpt-6-astra"])
def test_model_id_fallback_when_name_is_absent(model_id):
    prompt = pm.get_extended_prompt(
        model_family="oss_openai_gpt", endpoint="bedrock",
        context={"model_id": model_id},
    )
    text = prompt.format_messages(question="Problem")[0].content
    assert text.startswith("BASE")
    assert HEADING in text
