"""Anthropic-direct parity with the Bedrock Claude entries (2026-12-23).

Three gaps found together:

* claude-opus-5-6 / claude-sonnet-5-6 (released 2026-12-21) existed on
  Bedrock but not on the anthropic endpoint, so the `large` / `medium`
  tiers, the `opus` alias and the endpoint default lagged a release.
* AnthropicDirectProvider._build_request never sent ``output_config.effort``,
  so the effort picked in the model-config modal was dropped.
* No anthropic entry set supports_assistant_prefill / supported_efforts /
  thinking_effort_default, so the executor prefilled continuations to
  models that refuse prefill, and effort defaulted to "high".

The stem-parity test is the tripwire for the next model added on one
endpoint only.
"""
import re
from types import SimpleNamespace

import pytest

from app.config.models_config import (
    DEFAULT_MODELS,
    MODEL_ALIASES,
    MODEL_CONFIGS,
    resolve_tier_model,
)
from app.providers.base import ProviderConfig, ThinkingConfig

ANTH = MODEL_CONFIGS["anthropic"]
BEDROCK = MODEL_CONFIGS["bedrock"]

# Bedrock Claude models deliberately absent on the anthropic endpoint.
# claude-sonnet-4-5 was retired by Anthropic (alias kept in MODEL_ALIASES).
_BEDROCK_ONLY = {"claude-sonnet-4-5"}

_PARITY_FIELDS = (
    "supports_assistant_prefill",
    "supported_efforts",
    "thinking_effort_default",
    "unsupported_parameters",
)


def _stem(model_id) -> str:
    if isinstance(model_id, dict):
        model_id = next(iter(model_id.values()))
    s = model_id.split("anthropic.")[-1]
    return re.sub(r"(-\d{8})?(-v\d+(:\d+)?)?$", "", s)


def _bedrock_claude_by_stem():
    return {_stem(v["model_id"]): (k, v) for k, v in BEDROCK.items()
            if v.get("family") == "claude"}


def _anthropic_by_stem():
    return {_stem(v["model_id"]): (k, v) for k, v in ANTH.items()
            if v.get("family") == "claude"}


# --------------------------------------------------------------- catalog


def test_every_bedrock_claude_model_exists_on_anthropic():
    missing = set(_bedrock_claude_by_stem()) - set(_anthropic_by_stem()) - _BEDROCK_ONLY
    assert not missing, f"Bedrock Claude models with no anthropic entry: {sorted(missing)}"


@pytest.mark.parametrize("stem", sorted(set(_bedrock_claude_by_stem()) & set(_anthropic_by_stem())))
def test_capability_fields_match_bedrock(stem):
    bk, bcfg = _bedrock_claude_by_stem()[stem]
    ak, acfg = _anthropic_by_stem()[stem]
    for f in _PARITY_FIELDS:
        assert acfg.get(f) == bcfg.get(f), (
            f"{f}: anthropic {ak}={acfg.get(f)!r} vs bedrock {bk}={bcfg.get(f)!r}")


def test_5_6_entries_and_routing():
    assert ANTH["claude-opus-5-6"]["model_id"] == "claude-opus-5-6"
    assert ANTH["claude-sonnet-5-6"]["model_id"] == "claude-sonnet-5-6"
    assert resolve_tier_model("anthropic", "large") == "claude-opus-5-6"
    assert resolve_tier_model("anthropic", "medium") == "claude-sonnet-5-6"
    assert MODEL_ALIASES["anthropic"]["opus"] == "claude-opus-5-6"
    assert DEFAULT_MODELS["anthropic"] == "claude-sonnet-5-6"
    assert "tier" not in ANTH["claude-opus-5-5"]
    assert "tier" not in ANTH["claude-sonnet-5-5"]


# --------------------------------------------------------------- provider


def _provider(cls_path: str, model_key: str):
    import importlib
    mod, name = cls_path.rsplit(".", 1)
    cls = getattr(importlib.import_module(mod), name)
    p = cls.__new__(cls)  # skip client construction (no key / network)
    p.model_id = ANTH[model_key]["model_id"]
    p.model_config = ANTH[model_key]
    p.client = SimpleNamespace(base_url="")
    return p


def _build(p, effort):
    cfg = ProviderConfig(
        thinking=ThinkingConfig(enabled=True, mode="adaptive", effort=effort, display="summary"))
    return p._build_request([{"role": "user", "content": "hi"}], None, [], cfg)


DIRECT = "app.providers.anthropic_direct.AnthropicDirectProvider"


def test_effort_is_sent_on_direct():
    kw = _build(_provider(DIRECT, "claude-opus-5-6"), "xhigh")
    assert kw["thinking"]["type"] == "adaptive"
    assert kw["extra_body"] == {"output_config": {"effort": "xhigh"}}


def test_unsupported_effort_falls_back_to_model_default():
    # opus-4-6 takes low/medium/high/max, default high.
    kw = _build(_provider(DIRECT, "claude-opus-4-6"), "xhigh")
    assert kw["extra_body"]["output_config"]["effort"] == "high"


def test_model_without_efforts_sends_none():
    kw = _build(_provider(DIRECT, "claude-opus-4-5"), "high")
    assert "thinking" in kw  # the thinking path ran
    assert "extra_body" not in kw


def test_mantle_sends_effort_for_its_own_models():
    """BedrockMantleProvider inherits _build_request; the Bedrock entries it
    serves (fable5, mythos5) must get output_config.effort too.  Mantle
    validates the field as a typed enum (probed 2026-12-23)."""
    from app.providers.bedrock_mantle import BedrockMantleProvider
    for key in ("fable5", "mythos5"):
        cfg = BEDROCK[key]
        assert cfg.get("endpoint_override") == "bedrock-mantle", key
        p = BedrockMantleProvider.__new__(BedrockMantleProvider)
        p.model_id, p.model_config = cfg["model_id"], cfg
        p.client = SimpleNamespace(base_url="")
        assert p.provider_name == "bedrock-mantle"
        kw = _build(p, "xhigh")
        assert kw["thinking"]["type"] == "adaptive", key
        assert kw["extra_body"] == {"output_config": {"effort": "xhigh"}}, key
        # An effort the model does not take falls back, as on direct.
        assert _build(p, "none")["extra_body"]["output_config"]["effort"] == cfg["thinking_effort_default"]


def test_prefill_feature_follows_model_config():
    assert _provider(DIRECT, "claude-opus-5-6").supports_feature("assistant_prefill") is False
    assert _provider(DIRECT, "claude-haiku-4-5").supports_feature("assistant_prefill") is True
