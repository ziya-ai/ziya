"""Read-only citation rendering is project-specific and does not bypass writes."""
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.utils.evidence.store import ledger_for
from app.utils.evidence.verify import verify_claim


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    from app.api.ledger import router
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        yield client


def claim(root, value):
    root.mkdir()
    source = root / "source.txt"
    source.write_text(str(value))
    led = ledger_for(str(root))
    obs = led.record_observation("file", result_path=source)
    led.record_claim("audit.value", value, derivation={"obs_ids": [obs["id"]]})
    return led, source


def render(api, root, text="{{claim:audit.value}}"):
    return api.post("/api/ledger/render", json={"text": text},
                    headers={"X-Project-Root": str(root)})


def test_each_request_uses_its_own_project(api, tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    claim(a, 12)
    claim(b, 34)
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(a))
    for root, value in ((a, 12), (b, 34), (a, 12)):
        response = render(api, root)
        assert response.status_code == 200
        out = response.json()
        assert f">{value}<sup" in out["text"]
        assert out["evidence"]["citations"] == 1


def test_warning_and_code_semantics_without_ledger_mutation(api, tmp_path):
    root = tmp_path / "project"
    led, source = claim(root, 12)
    source.unlink()
    assert verify_claim(led, "audit.value", "rehash")["outcome"] == "missing"
    before = led.stats()
    response = render(api, root,
                      "{{claim:audit.value}} / {{claim:unknown.value}} / "
                      "`{{claim:audit.value}}`")
    assert response.status_code == 200
    out = response.json()
    assert "⚠ 12" in out["text"]
    assert "{{claim:unknown.value}}" in out["text"]
    assert "`{{claim:audit.value}}`" in out["text"]
    assert out["evidence"]["flagged"] == ["audit.value"]
    assert led.stats() == before


@pytest.mark.parametrize("root", [None, "relative", "/nonexistent-ledger-render-project"])
def test_citations_require_explicit_valid_root(api, root):
    headers = {} if root is None else {"X-Project-Root": root}
    response = api.post("/api/ledger/render",
                        json={"text": "{{claim:audit.value}}"}, headers=headers)
    assert response.status_code == 400


def test_plain_text_needs_no_project(api):
    response = api.post("/api/ledger/render", json={"text": "plain text"})
    assert response.status_code == 200
    assert response.json() == {"text": "plain text", "evidence": None}


@pytest.mark.parametrize("endpoint", ["record", "query", "verify"])
def test_scope_protected_endpoints_still_require_token(api, endpoint):
    assert api.post(f"/api/ledger/{endpoint}", json={}).status_code == 401


def test_renderer_does_not_run_on_event_loop(api, tmp_path, monkeypatch):
    from app.utils.evidence import citations
    root = tmp_path / "project"
    claim(root, 12)
    original = citations.render_citations
    seen = []

    def checked(*args, **kwargs):
        import asyncio
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        seen.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(citations, "render_citations", checked)
    assert render(api, root).status_code == 200
    assert len(seen) == 1
