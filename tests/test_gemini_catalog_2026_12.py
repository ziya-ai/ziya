"""Gemini direct catalog of 2026-12-21: Gemini 4 Carbon / Neon / Hydrogen /
Helium, and the models Google has since deprecated and routes server-side.

Sources read that day: ai.google.dev/gemini-api/docs/{models, pricing,
deprecations} and the four per-model pages, plus GET /v1beta/models.  No
generateContent call could be verified (every probe was refused: prepaid
credits depleted), so these tests pin what the pages and the listing say.

What must hold:
  * the four ids exist, on the Gemini 3 API surface, untiered;
  * each retired name resolves, end to end, to the model Google routes it
    to (so nothing a saved setting gets changes), and no rung or service
    override names a retired model;
  * Gemini 4 is priced at the published cells, flat with no step-up, and
    Argon / 2.5 Pro reprice from the day Google rerouted them while their
    earlier history keeps its old rate;
  * thinking_level reaches the request for gemini-helium, whose id has no
    generation in it (the gate keyed only on "gemini-3" / "gemini-4").
"""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.config.models_config import (
    DEFAULT_SERVICE_MODELS, MODEL_ALIASES, MODEL_CONFIGS, SERVICE_MODEL_OVERRIDES,
    resolve_tier_model,
)

GOOGLE = MODEL_CONFIGS["google"]

# GET /v1beta/models, 2026-12-21: the text models relevant here.
LISTED = {
    "gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen", "gemini-helium",
    "gemini-4-helium", "gemini-4-argon", "gemini-3.8-flash", "gemini-3.7-flash",
    "gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
    "gemini-3.1-pro-preview", "gemini-3.1-pro-preview-customtools", "gemini-3-flash-preview",
    "gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite",
    "gemini-pro-latest", "gemini-flash-latest", "gemini-flash-lite-latest",
}

NEW = {
    "gemini-4-carbon": 32768,     # /models outputTokenLimit; the page says 65,536
    "gemini-4-neon": 65536,
    "gemini-4-hydrogen": 65536,
    "gemini-helium": 65536,
}

# Retired entry -> the model Google routes it to (deprecations page).
ROUTED = {
    "gemini-4-argon": "gemini-4-carbon",
    "gemini-2.5-pro": "gemini-3.8-flash",
    "gemini-flash": "gemini-3.5-flash-lite",
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
    "gemini-3.7-flash": "gemini-3.8-flash",
    "gemini-3.5-flash": "gemini-3.6-flash",
}


# ── entries ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key, out", sorted(NEW.items()))
def test_gemini_4_entries(key, out):
    cfg = GOOGLE[key]
    assert cfg["model_id"] == key
    assert cfg["family"] == "gemini-3"          # publishes supports_thinking_level
    assert cfg["token_limit"] == 1048576
    assert cfg["max_output_tokens"] == out
    assert cfg["default_max_output_tokens"] <= out
    assert cfg["thinking_level"] == "medium"
    assert cfg["supports_vision"] and cfg["native_function_calling"]
    assert "tier" not in cfg


def test_every_shipped_google_id_is_in_the_listing():
    missing = {k: c["model_id"] for k, c in GOOGLE.items() if c["model_id"] not in LISTED}
    assert not missing, missing


@pytest.mark.parametrize("short, key", [("carbon", "gemini-4-carbon"), ("neon", "gemini-4-neon"),
                                        ("hydrogen", "gemini-4-hydrogen"), ("helium", "gemini-helium"),
                                        ("argon", "gemini-4-carbon")])
def test_short_aliases(short, key):
    assert MODEL_ALIASES["google"][short] == key


# ── retired names follow Google's routing ─────────────────────────────────

@pytest.mark.parametrize("old, target", sorted(ROUTED.items()))
def test_retired_name_resolves_to_googles_route(old, target):
    from app.agents.models import ModelManager
    assert old not in GOOGLE, f"{old} is routed by Google but still an entry"
    assert MODEL_ALIASES["google"][old] == target
    assert ModelManager.get_model_config("google", old)["model_id"] == GOOGLE[target]["model_id"]


def test_flash_alias_keeps_what_it_gave():
    # `flash` pointed at gemini-2.5-flash, which Google now serves as 3.5 Flash-Lite.
    assert MODEL_ALIASES["google"]["flash"] == "gemini-3.5-flash-lite"


def test_rungs_and_service_models_name_live_entries():
    assert resolve_tier_model("google", "small") == "gemini-3.5-flash-lite"
    assert resolve_tier_model("google", "xsmall") == "gemini-3.1-flash-lite"
    assert resolve_tier_model("google", "medium") == "gemini-3.1-pro"
    assert DEFAULT_SERVICE_MODELS["google"] in GOOGLE
    for category, by_ep in SERVICE_MODEL_OVERRIDES.items():
        if "google" in by_ep:
            assert by_ep["google"] in GOOGLE, (category, by_ep["google"])
    assert SERVICE_MODEL_OVERRIDES["memory_eval"]["google"] == "gemini-4-carbon"


# ── pricing ───────────────────────────────────────────────────────────────

def _price(model_id, day, tier="standard", dims=None):
    from app.config.pricing import build_catalog
    from app.cost.pricer import price_record
    from app.cost.rate_plans import PublicPlan
    from app.storage.usage_ledger import UsageRecord
    ts = datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()
    rec = UsageRecord(id="r", ts=ts, provider="google", model_id=model_id, region=None,
                      tier=tier, status="actual",
                      dims=dims or {"input": 100_000, "output": 100_000, "cache_read": 100_000})
    return price_record(rec, build_catalog(user_file=Path("/nonexistent")), PublicPlan())


@pytest.mark.parametrize("model_id, inp, out, cache, pri_in", [
    ("gemini-4-carbon", 4.00, 20.00, 0.20, 7.20),
    ("gemini-4-neon", 3.00, 15.00, 0.15, 5.40),
    ("gemini-4-hydrogen", 1.50, 7.50, 0.075, 2.70),
    ("gemini-helium", 1.50, 7.50, 0.075, 2.70),
    ("gemini-4-helium", 1.50, 7.50, 0.075, 2.70),
])
def test_gemini_4_published_cells(model_id, inp, out, cache, pri_in):
    std = _price(model_id, "2026-12-21")
    assert std.provenance == "list" and not std.is_partial, std.unpriced_dims
    assert std.rates_applied == pytest.approx({"input": inp, "output": out, "cache_read": cache})
    assert _price(model_id, "2026-12-21", "priority").rates_applied["input"] == pytest.approx(pri_in)
    for tier in ("batch", "flex"):
        assert _price(model_id, "2026-12-21", tier).rates_applied["input"] == pytest.approx(inp / 2)
    # Flat: a 900k-token prompt is billed at the same rate.
    big = _price(model_id, "2026-12-21", dims={"input": 900_000, "output": 1_000})
    assert not big.long_context_applied and big.rates_applied["input"] == pytest.approx(inp)


def test_argon_reprices_at_carbon_rates_from_the_reroute():
    assert _price("gemini-4-argon", "2026-12-14").rates_applied["input"] == pytest.approx(2.0)
    after = _price("gemini-4-argon", "2026-12-15")
    assert after.rates_applied == pytest.approx({"input": 4.0, "output": 20.0, "cache_read": 0.20})
    assert _price("gemini-4-argon", "2026-12-15", "priority").rates_applied["input"] == pytest.approx(7.20)


def test_2_5_pro_reprices_at_3_8_flash_rates_from_the_reroute():
    before = _price("gemini-2.5-pro", "2026-11-30", dims={"input": 250_000, "output": 1_000})
    assert before.long_context_applied and before.rates_applied["input"] == pytest.approx(2.50)
    dec = _price("gemini-2.5-pro", "2026-12-01", dims={"input": 250_000, "output": 1_000})
    assert not dec.long_context_applied
    assert dec.rates_applied["input"] == pytest.approx(_price("gemini-3.8-flash", "2026-12-01").rates_applied["input"])
    assert _price("gemini-2.5-pro", "2027-01-01").rates_applied["input"] == pytest.approx(1.50)
    # 2.5 Flash is routed to a card equal to its own.
    assert _price("gemini-2.5-flash", "2026-12-21").rates_applied == \
        _price("gemini-3.5-flash-lite", "2026-12-21").rates_applied


# ── thinking_level reaches the request for an id without a generation ─────

def _provider(model_id, cfg):
    from unittest.mock import MagicMock, patch
    from google import genai
    with patch.object(genai, "Client", return_value=MagicMock()):
        from app.providers.google_direct import GoogleDirectProvider
        return GoogleDirectProvider(model_id=model_id, model_config=cfg, api_key="k",
                                    thinking_level="high")


def _thinking_level(provider):
    from app.providers.base import ProviderConfig
    _, gen = provider._build_request([{"role": "user", "content": "hi"}], None, [],
                                     ProviderConfig(max_output_tokens=1024))
    tc = getattr(gen, "thinking_config", None)
    return getattr(tc, "thinking_level", None) if tc else None


def test_helium_sends_its_thinking_level():
    level = _thinking_level(_provider("gemini-helium", GOOGLE["gemini-helium"]))
    assert level is not None and str(getattr(level, "value", level)).upper() == "HIGH"


def test_a_non_gemini_3_family_still_sends_no_level():
    # The positive control for the gate: an id and family outside it.
    assert _thinking_level(_provider("gemini-helium", {"family": "gemini-flash"})) is None


def test_legacy_wrapper_gate_names_helium():
    src = Path("app/agents/wrappers/google_direct.py").read_text()
    gate = src[src.index("supports_thinking = ("):]
    gate = gate[:gate.index("\n            )")]   # the tuple's closing line
    assert '"gemini-helium"' in gate, gate
