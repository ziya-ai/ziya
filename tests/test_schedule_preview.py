"""
The schedule dialog's "Next: ..." line (schedule_registry.preview_cadence,
POST /api/v1/scheduler/preview).

The dialog used to show a cron expression and nothing about when it would
run.  The times come from the scheduler's own compute_next_fire so the
dialog cannot disagree with what fires; these tests pin that seam and the
verdict for cadences that can never fire.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agents import schedule_registry as reg
from app.agents import task_scheduler as ts
from app.models.task_card import Block

# Friday 11 Dec 2026, 20:00 local.  Local-time construction, so the
# expected wall-clock times hold in any zone.
NOW = int(datetime(2026, 12, 11, 20, 0).timestamp() * 1000)


def _local(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%a %d %b %H:%M")


def test_cron_preview_lists_the_next_fires_in_order():
    out = reg.preview_cadence(
        {"schedule_mode": "cron", "schedule_cron": "30 7,12,17 * * 1-5"}, count=4, now_ms=NOW)
    assert out["problem"] is None
    assert [_local(t) for t in out["next"]] == [
        "Mon 14 Dec 07:30", "Mon 14 Dec 12:30", "Mon 14 Dec 17:30", "Tue 15 Dec 07:30"]


def test_preview_agrees_with_the_scheduler_step_by_step():
    """Each previewed time is what compute_next_fire returns after the one
    before it -- the function the fire loop itself calls."""
    fields = {"schedule_mode": "cron", "schedule_cron": "0 6 1-7 * 1"}
    out = reg.preview_cadence(fields, count=4, now_ms=NOW)
    block = Block(block_type="schedule", id="b", name="b", body=[], **fields)
    after, expected = NOW, []
    for _ in range(4):
        after = ts.compute_next_fire(block, after)
        expected.append(after)
    assert out["next"] == expected
    # Day-of-month and weekday both set fire on EITHER: three Mondays, then
    # the 1st (a Friday).  The dialog's sentence says "and on" for this.
    assert [_local(t) for t in out["next"]] == [
        "Mon 14 Dec 06:00", "Mon 21 Dec 06:00", "Mon 28 Dec 06:00", "Fri 01 Jan 06:00"]


def test_daily_and_one_shot_modes():
    daily = reg.preview_cadence({"schedule_mode": "daily_at", "schedule_daily_at": "02:00"}, now_ms=NOW)
    assert [_local(t) for t in daily["next"]] == [
        "Sat 12 Dec 02:00", "Sun 13 Dec 02:00", "Mon 14 Dec 02:00"]
    once = reg.preview_cadence({"schedule_mode": "at", "schedule_at_iso": "2026-12-25T09:00"}, now_ms=NOW)
    assert once["problem"] is None
    assert [_local(t) for t in once["next"]] == ["Fri 25 Dec 09:00"]


def test_time_zone_is_the_schedulers():
    out = reg.preview_cadence(
        {"schedule_mode": "cron", "schedule_cron": "0 12 * * *", "schedule_timezone": "UTC"},
        count=1, now_ms=NOW)
    from datetime import timezone
    assert datetime.fromtimestamp(out["next"][0] / 1000, timezone.utc).strftime("%H:%M") == "12:00"


@pytest.mark.parametrize("fields, needle", [
    ({"schedule_mode": "cron", "schedule_cron": "30 7, 12,17 * * 1-5"}, "needs 5 fields"),
    ({"schedule_mode": "cron", "schedule_cron": "61 * * * *"}, "invalid"),
    ({"schedule_mode": "daily_at", "schedule_daily_at": "25:00"}, "HH:MM"),
    ({"schedule_mode": "at", "schedule_at_iso": "2020-01-01T00:00"}, "already passed"),
])
def test_unreadable_cadence_reports_the_problem_and_no_times(fields, needle):
    out = reg.preview_cadence(fields, now_ms=NOW)
    assert needle in out["problem"]
    assert out["next"] == []


def test_cron_that_parses_but_never_matches_is_a_problem():
    """31 February parses, so cadence_problem alone passes it; only
    computing the fire time shows it never comes."""
    fields = {"schedule_mode": "cron", "schedule_cron": "0 6 31 2 *"}
    block = Block(block_type="schedule", id="b", name="b", body=[], **fields)
    assert ts.cadence_problem(block, NOW) is None
    out = reg.preview_cadence(fields, now_ms=NOW)
    assert out["next"] == []
    assert "never" in out["problem"]


def test_unknown_fields_are_ignored_not_fatal():
    out = reg.preview_cadence(
        {"schedule_mode": "daily_at", "schedule_daily_at": "02:00", "card_id": "x"}, count=1, now_ms=NOW)
    assert out["problem"] is None and len(out["next"]) == 1


# -- API -----------------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    from app.api import schedules as api
    app = FastAPI()
    app.include_router(api.router)
    app.include_router(api.status_router)
    return TestClient(app)


def test_preview_endpoint_returns_the_registry_answer(client):
    r = client.post("/api/v1/scheduler/preview", json={
        "cadence": {"schedule_mode": "cron", "schedule_cron": "30 7,12,17 * * 1-5"}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["problem"] is None
    assert len(body["next"]) == 3
    assert body["next"] == sorted(body["next"])
    assert all(datetime.fromtimestamp(t / 1000).strftime("%M") == "30" for t in body["next"])


def test_preview_endpoint_reports_a_bad_cadence_as_data_not_an_error(client):
    """The dialog shows the reason under the form while the user types, so
    a bad cadence is a 200 with a problem, not a 422."""
    r = client.post("/api/v1/scheduler/preview", json={
        "cadence": {"schedule_mode": "cron", "schedule_cron": "0 3 * *"}, "count": 50})
    assert r.status_code == 200, r.text
    assert "5 fields" in r.json()["problem"]
    assert r.json()["next"] == []


def test_preview_endpoint_caps_the_count(client):
    r = client.post("/api/v1/scheduler/preview", json={
        "cadence": {"schedule_mode": "cron", "schedule_cron": "* * * * *"}, "count": 500})
    assert len(r.json()["next"]) == 10


def test_preview_route_is_not_swallowed_by_the_card_routes(client):
    """It lives on the scheduler router: under /schedules/{card_id} a POST
    to "preview" would be read as registering a card named preview."""
    from tests.route_paths import route_paths
    paths = route_paths(client.app)
    assert "/api/v1/scheduler/preview" in paths
