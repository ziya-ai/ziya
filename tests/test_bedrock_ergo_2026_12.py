"""
Amazon Ergo 1.0 on Bedrock (launched 2026-12-01).

Facts pinned here come from two first-party sources read on 2026-12-01:

  * the Bedrock model card (model-card-amazon-ergo-1-0): text in / text out,
    US Geo and Global cross-Region inference only, max output 131,072, prices;
  * live probes of bedrock-runtime Converse / ConverseStream with the
    us. and global. profiles:
      - `temperature` and `topP` are rejected with a ValidationException;
      - an image content block is rejected;
      - maxTokens 131072 is accepted, 131073 is rejected naming 131072;
      - a 1,045,073-token prompt is accepted and a 1,050,073-token prompt is
        rejected, so the window is 1,048,576 (the card rounds it to "1M");
      - the bare id `amazon.ergo-1.0` is refused (inference profile required);
      - prompt caching is implicit: every request reports its prompt under
        `cacheWriteInputTokens` / `cacheReadInputTokens`, and `inputTokens`
        holds only the uncached remainder (4 tokens for a 13,536-token
        prompt).

The last point is the seam.  NovaBedrockProvider used to forward only
`inputTokens` and `outputTokens`, so an Ergo request was metered and priced
as a 4-token prompt.  TestUsageReachesTheBill runs the wire usage through
the provider, the meter and the pricer.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.config.models_config import (
    MODEL_ALIASES, MODEL_CONFIGS, MODEL_FAMILIES, validate_model_configs,
)

NAME = "ergo-1.0"
GLOBAL_ID = "global.amazon.ergo-1.0"
US_ID = "us.amazon.ergo-1.0"

LAUNCH_TS = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc).timestamp()
BEFORE_LAUNCH_TS = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "ziya_home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("ZIYA_HOME", str(home))
    from app.config import pricing
    pricing.reset_catalog_cache()
    yield home
    pricing.reset_catalog_cache()


@pytest.fixture
def cfg():
    assert NAME in MODEL_CONFIGS["bedrock"], f"bedrock/{NAME} missing"
    return MODEL_CONFIGS["bedrock"][NAME]


class TestEntry:
    def test_alias_resolves_and_is_not_shadowed(self, cfg):
        assert MODEL_ALIASES["bedrock"].get("ergo") == NAME
        # An entry keyed "ergo" would win over the alias (resolution order).
        assert "ergo" not in MODEL_CONFIGS["bedrock"]

    def test_profiles_are_us_and_global_only(self, cfg):
        assert cfg["model_id"] == {"us": US_ID, "global": GLOBAL_ID}
        # The bare id is not invocable, so it must never be configured.
        assert "amazon.ergo-1.0" not in cfg["model_id"].values()

    def test_us_profile_source_regions(self, cfg):
        assert set(cfg["available_regions"]) == {
            "us-east-1", "us-east-2", "us-west-1", "us-west-2"}
        assert cfg["preferred_region"] in cfg["available_regions"]

    def test_window_is_the_probed_value(self, cfg):
        assert cfg["token_limit"] == 1_048_576
        assert cfg["max_input_tokens"] == cfg["token_limit"]
        assert cfg["context_window"] == cfg["token_limit"]
        assert cfg["token_limit"] > 1_045_073      # accepted by the probe
        assert cfg["token_limit"] < 1_050_073      # rejected by the probe

    def test_output_ceiling(self, cfg):
        assert cfg["max_output_tokens"] == 131_072
        assert cfg["default_max_output_tokens"] <= cfg["max_output_tokens"]

    def test_sampling_parameters_declared_unsupported(self, cfg):
        assert {"temperature", "top_p", "top_k"} <= set(cfg["unsupported_parameters"])

    def test_text_only(self, cfg):
        family = MODEL_FAMILIES[cfg["family"]]
        for key in ("supports_vision", "supports_multimodal"):
            assert not cfg.get(key, family.get(key, False)), f"{key} must be off"

    def test_tier_untagged_or_unique(self, cfg):
        tier = cfg.get("tier")
        if tier is None:
            return
        others = [n for n, c in MODEL_CONFIGS["bedrock"].items()
                  if n != NAME and c.get("tier") == tier]
        assert not others

    def test_config_validates_clean(self):
        assert [i for i in validate_model_configs() if "ergo" in i.lower()] == []


class TestRouting:
    """create_provider sends a bedrock model to Converse only when it has no
    mantle override, no OpenAIBedrock wrapper and a non-claude family."""

    def test_model_manager_picks_the_global_profile(self, cfg, monkeypatch):
        from app.agents.models import ModelManager
        monkeypatch.delenv("ZIYA_PREFER_REGIONAL_INFERENCE", raising=False)
        mid, region = ModelManager._get_region_specific_model_id_with_region_update(
            cfg["model_id"], "us-west-2", cfg, NAME)
        assert (mid, region) == (GLOBAL_ID, "us-west-2")

    def test_regional_preference_picks_the_us_profile(self, cfg, monkeypatch):
        from app.agents.models import ModelManager
        monkeypatch.setenv("ZIYA_PREFER_REGIONAL_INFERENCE", "1")
        mid, _ = ModelManager._get_region_specific_model_id_with_region_update(
            cfg["model_id"], "us-east-2", cfg, NAME)
        assert mid == US_ID

    def test_factory_builds_the_converse_provider(self, cfg, monkeypatch):
        from app.providers import bedrock_client_cache, factory
        from app.providers.nova_bedrock import NovaBedrockProvider
        monkeypatch.setattr(bedrock_client_cache, "get_persistent_bedrock_client",
                            lambda **kw: object())
        provider = factory.create_provider("bedrock", GLOBAL_ID, cfg, region="us-west-2")
        assert type(provider) is NovaBedrockProvider
        assert provider.model_id == GLOBAL_ID


def _provider():
    from app.providers.nova_bedrock import NovaBedrockProvider
    p = NovaBedrockProvider.__new__(NovaBedrockProvider)
    p.model_config = dict(MODEL_CONFIGS["bedrock"].get(NAME, {}))
    p.model_id = GLOBAL_ID
    return p


async def _events(stream):
    from app.providers.base import ProviderConfig
    out = []
    async for ev in _provider()._parse_converse_stream({"stream": stream}, ProviderConfig()):
        out.append(ev)
    return out


def _price(model_id, dims, ts=LAUNCH_TS, tier="standard"):
    from app.config.pricing import build_catalog
    from app.cost.pricer import price_record
    from app.cost.rate_plans import PublicPlan
    from app.storage.usage_ledger import UsageRecord
    rec = UsageRecord(id="r", ts=ts, provider="bedrock", model_id=model_id,
                      region=None, tier=tier, status="actual", dims=dims)
    return price_record(rec, build_catalog(user_file=Path("/nonexistent")), PublicPlan())


# ConverseStream frames as Ergo sent them on 2026-12-01 (text shortened).  The
# reasoning block is redacted; the usage figures are the ones observed.
def _frames(usage):
    return [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockDelta": {"contentBlockIndex": 0,
                               "delta": {"reasoningContent": {"redactedContent": b"x"}}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": "pong"}}},
        {"contentBlockStop": {"contentBlockIndex": 1}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": usage, "metrics": {"latencyMs": 6451}}},
    ]


FIRST_CALL = {"inputTokens": 4, "outputTokens": 30, "totalTokens": 13566,
              "cacheReadInputTokens": 0, "cacheWriteInputTokens": 13532}
SECOND_CALL = {"inputTokens": 4, "outputTokens": 46, "totalTokens": 13582,
               "cacheReadInputTokens": 13532, "cacheWriteInputTokens": 0}


@pytest.mark.usefixtures("isolated_home")
class TestUsageReachesTheBill:
    async def test_stream_still_yields_text_and_end(self):
        from app.providers.base import StreamEnd, TextDelta
        evs = await _events(_frames(FIRST_CALL))
        assert [e.content for e in evs if isinstance(e, TextDelta)] == ["pong"]
        assert [e.stop_reason for e in evs if isinstance(e, StreamEnd)] == ["end_turn"]

    @pytest.mark.parametrize("usage, read, write", [
        (FIRST_CALL, 0, 13532),
        (SECOND_CALL, 13532, 0),
    ])
    async def test_cache_tokens_are_forwarded(self, usage, read, write):
        from app.providers.base import UsageEvent
        (u,) = [e for e in await _events(_frames(usage)) if isinstance(e, UsageEvent)]
        assert (u.input_tokens, u.output_tokens) == (usage["inputTokens"], usage["outputTokens"])
        assert (u.cache_read_tokens, u.cache_write_tokens) == (read, write)

    async def test_usage_without_cache_fields_is_unchanged(self):
        from app.providers.base import UsageEvent
        (u,) = [e for e in await _events(_frames({"inputTokens": 135, "outputTokens": 107}))
                if isinstance(e, UsageEvent)]
        assert (u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens) == (135, 107, 0, 0)

    @pytest.mark.parametrize("usage, expected", [
        # 4 in @ $1.00, 30 out @ $3.00, 13,532 written @ $1.25
        (FIRST_CALL, (4 * 1.00 + 30 * 3.00 + 13532 * 1.25) / 1e6),
        # 4 in @ $1.00, 46 out @ $3.00, 13,532 read @ $0.03
        (SECOND_CALL, (4 * 1.00 + 46 * 3.00 + 13532 * 0.03) / 1e6),
    ])
    async def test_wire_usage_prices_in_full(self, usage, expected):
        from app.cost.meter import dims_from_usage
        from app.providers.base import UsageEvent
        (u,) = [e for e in await _events(_frames(usage)) if isinstance(e, UsageEvent)]
        dims = dims_from_usage(u)
        # The whole prompt is accounted for, not just the uncached 4 tokens.
        assert sum(dims.get(d, 0) for d in ("input", "cache_read", "cache_write_5m")) == 13536
        line = _price(GLOBAL_ID, dims)
        assert not line.is_partial and line.unpriced_dims == []
        assert line.list_cost == pytest.approx(expected)


@pytest.mark.usefixtures("isolated_home")
class TestPricing:
    DIMS = {"input": 1_000_000, "output": 1_000_000,
            "cache_read": 1_000_000, "cache_write_5m": 1_000_000}

    @pytest.mark.parametrize("model_id, inp, out, read, write", [
        (GLOBAL_ID, 1.00, 3.00, 0.03, 1.25),
        (US_ID, 1.10, 3.30, 0.033, 1.375),
    ])
    def test_model_card_rates(self, model_id, inp, out, read, write):
        line = _price(model_id, self.DIMS)
        assert not line.is_partial
        assert line.rates_applied == pytest.approx(
            {"input": inp, "output": out, "cache_read": read, "cache_write_5m": write})
        assert line.list_cost == pytest.approx(inp + out + read + write)

    @pytest.mark.parametrize("tier", ["flex", "batch"])
    def test_flex_and_batch_bill_at_the_standard_rate(self, tier):
        assert _price(GLOBAL_ID, self.DIMS, tier=tier).list_cost == pytest.approx(
            _price(GLOBAL_ID, self.DIMS).list_cost)

    def test_priority_tier_is_not_guessed(self):
        assert _price(GLOBAL_ID, self.DIMS, tier="priority").list_cost is None

    def test_unknown_before_launch(self):
        assert _price(GLOBAL_ID, self.DIMS, ts=BEFORE_LAUNCH_TS).list_cost is None

    def test_other_ids_stay_unpriced(self):
        from app.config.pricing import build_catalog
        cat = build_catalog(user_file=Path("/nonexistent"))
        for mid in ("amazon.ergo-1.0", "eu.amazon.ergo-1.0", "global.amazon.ergo-2.0"):
            assert cat.lookup("bedrock", mid, None, time.time()) is None, mid

    def test_catalog_revision_bumped(self):
        from app.config.pricing import CATALOG_REVISION
        assert CATALOG_REVISION >= "2026-12-01"
