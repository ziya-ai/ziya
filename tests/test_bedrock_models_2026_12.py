"""Bedrock catalog additions of 2026-12-21: Claude Opus 5.6 / Sonnet 5.6 and
the other models Bedrock listed that the catalog lacked.

Verified live that day (account kuiper-ziya, us-west-2 / us-east-1):

  * anthropic.claude-opus-5-6 / claude-sonnet-5-6: us. and global. profiles
    only, no eu.; 1,000,000-token window ("> 1000000 maximum"); 128,000
    output (128,001 refused); adaptive thinking only (disabled / enabled
    refused); effort low..max, "none" refused, accepted without the effort
    beta header; temperature / top_p / top_k, prefill and a forced
    tool_choice refused.
  * gpt-6.1-terra, gpt-6.2-astra, gpt-6.2-sol: Converse answers on us. and
    global., tool calls come back as toolUse, temperature / topP refused,
    output ceiling 128,000.
  * gpt-6.3-astra (output limit 130,000) and kimi-k3.1: validated but
    throttled on every call from that account, so only validation-time
    facts are known.

What must hold: each entry exists with the probed ids; the `opus` alias and
the `large` / `medium` rungs move to the 5.6 models and resolve end to end
through ModelManager; the request body Ziya builds for 5.6 is the one the
probes accepted; and 5.6 is priced (the 5.5 globs are version-exact, so
without its own pattern a 5.6 call prices as unknown).
"""
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from app.config.models_config import (
    MODEL_ALIASES, MODEL_CONFIGS, resolve_tier_model, validate_model_configs,
)

BEDROCK = MODEL_CONFIGS["bedrock"]
CLAUDE_56 = {
    "opus5.6": "claude-opus-5-6",
    "sonnet5.6": "claude-sonnet-5-6",
}
OTHERS = {
    "kimi-k3.1": "moonshotai.kimi-k3.1",
    "gpt-6.1-terra": "openai.gpt-6.1-terra",
    "gpt-6.2-astra": "openai.gpt-6.2-astra",
    "gpt-6.2-sol": "openai.gpt-6.2-sol",
    "gpt-6.3-astra": "openai.gpt-6.3-astra",
}


# ── entries ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key, stem", sorted(CLAUDE_56.items()))
def test_claude_56_entry_ids_have_no_eu_profile(key, stem):
    cfg = BEDROCK[key]
    assert cfg["model_id"] == {"us": f"us.anthropic.{stem}",
                               "global": f"global.anthropic.{stem}"}


@pytest.mark.parametrize("key", sorted(CLAUDE_56))
def test_claude_56_envelope_matches_the_probes(key):
    cfg = BEDROCK[key]
    assert cfg["family"] == "claude"
    assert cfg["token_limit"] == 1_000_000
    assert cfg["max_output_tokens"] == 128_000
    assert cfg["supports_vision"] and cfg["supports_context_caching"]
    assert cfg["supports_adaptive_thinking"] and cfg["supports_thinking"]
    assert cfg["supported_efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert cfg["thinking_effort_default"] in cfg["supported_efforts"]
    assert set(cfg["unsupported_parameters"]) == {"temperature", "top_k", "top_p"}
    assert cfg["supports_assistant_prefill"] is False
    assert cfg["effort_beta_required"] is False
    assert set(cfg["available_regions"]) == {"us-east-1", "us-east-2", "us-west-2"}


@pytest.mark.parametrize("key, stem", sorted(OTHERS.items()))
def test_other_new_entries(key, stem):
    cfg = BEDROCK[key]
    assert cfg["model_id"] == {"us": f"us.{stem}", "global": f"global.{stem}"}
    assert "wrapper_class" not in cfg and "endpoint_override" not in cfg   # native Converse
    assert set(cfg["unsupported_parameters"]) >= {"temperature", "top_p"}
    assert cfg["supports_vision"]
    assert "tier" not in cfg


def test_output_ceilings_are_the_probed_ones():
    assert BEDROCK["gpt-6.3-astra"]["max_output_tokens"] == 130_000
    for key in ("gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol"):
        assert BEDROCK[key]["max_output_tokens"] == 128_000


def test_config_validates_clean_for_new_entries():
    names = tuple(CLAUDE_56) + tuple(OTHERS)
    issues = [i for i in validate_model_configs() if any(n in i for n in names)]
    assert not issues, issues


# ── alias and rungs follow the newest model ───────────────────────────────

def test_opus_alias_and_rungs_moved_to_56():
    assert MODEL_ALIASES["bedrock"]["opus"] == "opus5.6"
    assert resolve_tier_model("bedrock", "large") == "opus5.6"
    assert resolve_tier_model("bedrock", "medium") == "sonnet5.6"
    # The 5.5 entries stay selectable, untagged.
    assert "tier" not in BEDROCK["opus5.5"] and "tier" not in BEDROCK["sonnet5.5"]


def test_alias_resolves_end_to_end():
    from app.agents.models import ModelManager
    cfg = ModelManager.get_model_config("bedrock", "opus")
    assert cfg["model_id"]["us"] == "us.anthropic.claude-opus-5-6"


# ── the request body Ziya sends is the one the probes accepted ────────────

@pytest.mark.parametrize("key", sorted(CLAUDE_56))
@pytest.mark.parametrize("effort", ["low", "max"])
def test_adaptive_body_sends_effort_without_beta(key, effort):
    from app.providers.base import ThinkingConfig
    from app.providers.bedrock import BedrockProvider
    body: dict = {}
    fake = SimpleNamespace(model_config=BEDROCK[key])
    BedrockProvider._apply_thinking(fake, body, ThinkingConfig(enabled=True, mode="adaptive",
                                                               effort=effort))
    assert body["thinking"]["type"] == "adaptive"
    assert body["output_config"] == {"effort": effort}
    assert "anthropic_beta" not in body


def test_unsupported_effort_falls_back_to_the_default():
    from app.providers.base import ThinkingConfig
    from app.providers.bedrock import BedrockProvider
    body: dict = {}
    BedrockProvider._apply_thinking(SimpleNamespace(model_config=BEDROCK["opus5.6"]), body,
                                    ThinkingConfig(enabled=True, mode="adaptive", effort="none"))
    assert body["output_config"] == {"effort": "medium"}


# ── pricing ───────────────────────────────────────────────────────────────

def _price(model_id):
    from app.config.pricing import build_catalog
    from app.cost.pricer import price_record
    from app.cost.rate_plans import PublicPlan
    from app.storage.usage_ledger import UsageRecord
    rec = UsageRecord(id="r", ts=time.time(), provider="bedrock", model_id=model_id,
                      region=None, tier="standard", status="actual",
                      dims={"input": 100_000, "output": 100_000, "cache_read": 100_000})
    return price_record(rec, build_catalog(user_file=Path("/nonexistent")), PublicPlan())


@pytest.mark.parametrize("model_id, inp, out, cache", [
    ("global.anthropic.claude-opus-5-6", 4.0, 20.0, 0.20),
    ("us.anthropic.claude-opus-5-6", 4.0, 20.0, 0.20),
    ("global.anthropic.claude-sonnet-5-6", 2.0, 10.0, 0.10),
    ("us.anthropic.claude-sonnet-5-6", 2.0, 10.0, 0.10),
    # The 5.5 cards are unchanged by sharing their patterns.
    ("us.anthropic.claude-opus-5-5", 4.0, 20.0, 0.20),
    ("us.anthropic.claude-sonnet-5-5", 2.0, 10.0, 0.10),
])
def test_56_priced_at_the_published_rates(model_id, inp, out, cache):
    line = _price(model_id)
    assert line.provenance == "list" and not line.is_partial, (model_id, line.unpriced_dims)
    assert line.rates_applied["input"] == pytest.approx(inp)
    assert line.rates_applied["output"] == pytest.approx(out)
    assert line.rates_applied["cache_read"] == pytest.approx(cache)
