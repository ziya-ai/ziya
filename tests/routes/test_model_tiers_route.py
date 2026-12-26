"""
Tests for the /api/model-tiers route (app/routes/model_routes.py).

Unlike most model routes, /api/model-tiers reads the real
app.config.models_config (tier tags + resolve_tier_model) directly rather
than going through ModelManager, so these tests exercise the actual tier
resolution wired into the HTTP contract — no ModelManager mock needed.
"""
import os
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


from app.config.models_config import DEFAULT_MODELS, MODEL_CONFIGS


def _tagged(endpoint):
    """{rung: the first model of the endpoint tagged with it}."""
    out = {}
    for name, cfg in MODEL_CONFIGS[endpoint].items():
        if cfg.get("tier"):
            out.setdefault(cfg["tier"], name)
    return out


@pytest.fixture
def client():
    from app.routes.model_routes import router
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_get_model_tiers_bedrock(client):
    """All five portable rungs are returned with resolutions and exact flags."""
    with patch.dict(os.environ, {"ZIYA_ENDPOINT": "bedrock"}):
        response = client.get("/api/model-tiers?endpoint=bedrock")

    assert response.status_code == 200
    data = response.json()
    assert data["endpoint"] == "bedrock"
    tiers = {t["tier"]: t for t in data["tiers"]}
    assert set(tiers) == {"xsmall", "small", "medium", "large", "frontier"}

    # Expectations come from the tier tags in MODEL_CONFIGS, so a model
    # release that moves a tag does not make this test stale again.
    tagged = _tagged("bedrock")
    # Exactly-tagged rungs resolve to their tagged model and are flagged exact.
    assert {"small", "medium", "large", "frontier"} <= set(tagged)
    for rung, model in tagged.items():
        assert tiers[rung]["resolved_model"] == model, rung
        assert tiers[rung]["exact"] is True, rung
    # A rung with no tagged model still resolves, rounding up to the nearest
    # tagged rung, and is flagged as not exact.  Bedrock has no xsmall: its
    # Nova models are untagged on purpose (they cannot take the full tool
    # surface), so xsmall is served by the small rung's model.
    assert "xsmall" not in tagged
    assert tiers["xsmall"]["exact"] is False
    assert tiers["xsmall"]["resolved_model"] == tagged["small"]
    assert not any(t["resolved_model"].startswith("nova") for t in tiers.values())


def test_get_model_tiers_defaults_to_env_endpoint(client):
    """Omitting ?endpoint falls back to ZIYA_ENDPOINT."""
    with patch.dict(os.environ, {"ZIYA_ENDPOINT": "openai"}):
        response = client.get("/api/model-tiers")
    assert response.status_code == 200
    data = response.json()
    assert data["endpoint"] == "openai"
    tiers = {t["tier"]: t for t in data["tiers"]}
    assert tiers["medium"]["resolved_model"] == DEFAULT_MODELS["openai"]
    assert tiers["medium"]["resolved_model"] == _tagged("openai")["medium"]
    assert tiers["medium"]["exact"] is True


def test_get_model_tiers_every_endpoint_has_center(client):
    """Every endpoint's center rung 'medium' (the default model) resolves
    exactly — the invariant the picker relies on for a sane default."""
    for ep in ("bedrock", "google", "openai", "anthropic", "zai"):
        with patch.dict(os.environ, {"ZIYA_ENDPOINT": ep}):
            response = client.get(f"/api/model-tiers?endpoint={ep}")
        assert response.status_code == 200
        tiers = {t["tier"]: t for t in response.json()["tiers"]}
        assert tiers["medium"]["exact"] is True, f"{ep} medium not exactly tagged"
