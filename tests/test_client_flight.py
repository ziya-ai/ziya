"""Browser death reports: the server sink and its routes.

The page cannot record its own renderer death, so the report arrives on the
next load (frontend/src/utils/flightRecorder.ts).  These tests cover what the
server does with it, and that the routes exist on the mounted debug router.
"""
import json

import pytest

from app.utils import client_flight


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    return tmp_path


def _report(**over):
    base = {
        "tabId": "t1", "started": 1000, "lastBeat": 2000, "detectedAt": 3000,
        "sameTab": True, "discarded": False, "navType": "reload",
        "kind": "RENDERER_DEATH", "verdict": "heap exhaustion",
        "heapMB": 3300, "limitMB": 4096, "heapPct": 81,
        "fine": [{"t": 1, "h": 3300, "l": 0, "n": 0, "v": 1}],
        "slow": [{"t": 1, "h": 3300, "dom": 9, "g": {"chat": {"convs": 2}}}],
    }
    base.update(over)
    return base


def test_report_is_appended_and_read_back(home):
    client_flight.record_client_death(_report(tabId="a"))
    client_flight.record_client_death(_report(tabId="b"))
    path = home / "state" / "client_crashes.jsonl"
    lines = path.read_text().splitlines()
    assert [json.loads(l)["tabId"] for l in lines] == ["a", "b"]
    got = client_flight.read_client_deaths(limit=1)
    assert [r["tabId"] for r in got] == ["b"]
    assert got[0]["slow"][0]["g"]["chat"]["convs"] == 2
    assert got[0]["serverTs"] > 0


def test_unknown_fields_are_dropped_and_non_object_rejected(home):
    rec = client_flight.record_client_death(_report(evil="x" * 10, verdict="v"))
    assert "evil" not in rec and rec["verdict"] == "v"
    with pytest.raises(ValueError):
        client_flight.record_client_death(["not", "a", "dict"])  # type: ignore[arg-type]


def test_build_and_user_agent_are_stored(home):
    """The page names the bundle and browser of the session that died."""
    rec = client_flight.record_client_death(
        _report(build="main.5680bc76.js", userAgent="TestBrowser/1.0"))
    assert (rec["build"], rec["userAgent"]) == ("main.5680bc76.js", "TestBrowser/1.0")
    got = client_flight.read_client_deaths(limit=1)[0]
    assert (got["build"], got["userAgent"]) == ("main.5680bc76.js", "TestBrowser/1.0")
    # A page that predates the fields is stored with them empty, not refused.
    assert client_flight.record_client_death(_report())["build"] is None


def test_a_slow_apply_report_keeps_its_timing_and_is_named_in_the_log(home, monkeypatch):
    """kind APPLY_SLOW (frontend/src/utils/applyTiming.ts): where an Apply
    request that took seconds spent its time."""
    lines = []
    monkeypatch.setattr(client_flight.logger, "warning",
                        lambda msg, *args, **kw: lines.append(msg % args if args else str(msg)))
    timing = {"file": "app/x.py", "totalMs": 360050, "queuedMs": 360000, "serverMs": 40,
              "handlerMs": 30, "applyMs": 20, "recordMs": None}
    client_flight.record_client_death(_report(
        kind="APPLY_SLOW", verdict="Apply to app/x.py took 360.1 s: 360.0 s waiting in the browser",
        **timing))
    got = client_flight.read_client_deaths(limit=1)[0]
    assert got["kind"] == "APPLY_SLOW"
    assert {k: got[k] for k in timing} == timing
    assert len(lines) == 1
    assert lines[0].startswith("⏱️  SLOW_APPLY: Apply to app/x.py took 360.1 s")
    assert "CLIENT_DEATH" not in lines[0]
    # A page that died is still logged as one.
    client_flight.record_client_death(_report())
    assert "CLIENT_DEATH" in lines[1] and "SLOW_APPLY" not in lines[1]


def test_oversized_report_keeps_the_newest_samples(home):
    fine = [{"t": i, "h": i, "pad": "x" * 200} for i in range(2000)]
    rec = client_flight.record_client_death(_report(fine=fine))
    assert len(json.dumps(rec)) <= client_flight.MAX_REPORT_BYTES + 200
    assert 0 < len(rec["fine"]) < 2000
    assert rec["fine"][-1]["t"] == 1999          # newest survives
    assert rec["verdict"] == "heap exhaustion"   # scalars untouched


def test_file_is_trimmed_not_grown_without_bound(home, monkeypatch):
    monkeypatch.setattr(client_flight, "MAX_FILE_BYTES", 4000)
    monkeypatch.setattr(client_flight, "KEEP_LINES_ON_TRIM", 3)
    for i in range(30):
        client_flight.record_client_death(_report(tabId=f"t{i}"))
    got = client_flight.read_client_deaths(limit=100)
    # Trimming happens when the cap is crossed, so the file holds the kept
    # tail plus whatever was appended since: bounded, and never all 30.
    assert 3 <= len(got) < 30
    assert (home / "state" / "client_crashes.jsonl").stat().st_size <= 4000 + 1000
    assert got[-1]["tabId"] == "t29"


def test_gate_defaults_on_and_follows_the_env_key(monkeypatch):
    monkeypatch.delenv("ZIYA_FLIGHT_RECORDER", raising=False)
    assert client_flight.enabled() is True
    monkeypatch.setenv("ZIYA_FLIGHT_RECORDER", "false")
    assert client_flight.enabled() is False
    monkeypatch.setenv("ZIYA_FLIGHT_RECORDER", "1")
    assert client_flight.enabled() is True


def test_api_config_serves_the_gate_to_the_page(monkeypatch):
    """Seam: flightRecorder.ts reads `flightRecorder` from /api/config."""
    from app.routes.model_routes import get_config

    try:
        for raw, want in (("false", False), ("true", True)):
            monkeypatch.setenv("ZIYA_FLIGHT_RECORDER", raw)
            get_config._cache = None
            assert get_config()["flightRecorder"] is want
        monkeypatch.delenv("ZIYA_FLIGHT_RECORDER")
        get_config._cache = None
        assert get_config()["flightRecorder"] is True
    finally:
        get_config._cache = None


def test_report_route_stores_nothing_when_the_gate_is_off(home, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.debug_routes import router

    app = FastAPI()
    app.include_router(router)
    c = TestClient(app)
    monkeypatch.setenv("ZIYA_FLIGHT_RECORDER", "false")
    r = c.post("/api/debug/client-death", json=_report(tabId="gated"))
    assert r.status_code == 200 and r.json() == {"ok": False, "disabled": True}
    assert client_flight.read_client_deaths() == []
    # Same request with the gate on is stored.
    monkeypatch.setenv("ZIYA_FLIGHT_RECORDER", "true")
    assert c.post("/api/debug/client-death", json=_report(tabId="gated")).json()["ok"] is True
    assert [r["tabId"] for r in client_flight.read_client_deaths()] == ["gated"]


def test_routes_are_mounted_on_the_debug_router(home):
    """Seam: the frontend posts to this exact path."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.debug_routes import router

    app = FastAPI()
    app.include_router(router)
    c = TestClient(app)
    r = c.post("/api/debug/client-death", json=_report(tabId="via-http"))
    assert r.status_code == 200 and r.json()["ok"] is True
    r = c.get("/api/debug/client-deaths?limit=5")
    assert r.status_code == 200
    assert r.json()["reports"][-1]["tabId"] == "via-http"
    assert r.json()["file"].endswith("client_crashes.jsonl")
