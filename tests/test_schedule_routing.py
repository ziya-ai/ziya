"""A scheduled card that names no provider runs on the cheapest provider a
live server is using (app/utils/schedule_routing.py).

Motivating night 2026-12-25: the scheduler lock sat on a server set to
Google, so a card naming only model sizes ran on Gemini; a Bedrock server
was running at the same time.
"""
import asyncio
import json
import time
from unittest.mock import patch

import pytest

from app.agents import task_scheduler as ts
from app.models.task_card import Block, TaskScope
from app.utils import credential_preflight as cp
from app.utils import schedule_routing as r
from tests.test_scheduler_run_parity import _card, _sched_block, _target, home, project  # noqa: F401


def _task(tid, **scope):
    return Block(block_type="task", id=tid, name=tid, instructions="x",
                 scope=TaskScope(**scope) if scope else None)


def _tree(*tasks, **scope):
    return Block(block_type="group", id="g", name="g", body=list(tasks),
                 scope=TaskScope(**scope) if scope else None)


PRICES = {("bedrock", "sonnet5.6"): 1.0, ("bedrock", "opus5.6"): 2.0,
          ("google", "gemini-3.1-pro"): 1.6}


def _pricer(ep, model):
    return PRICES.get((ep, model), 1.5 if ep == "bedrock" else None)


def _choose(root, own="google", candidates=("bedrock",), creds=lambda e: True, pricer=_pricer, **k):
    return r.choose_endpoint(root, own=own, candidates=candidates, pricer=pricer,
                             has_credentials=creds, **k)


# -- the policy ----------------------------------------------------------------------

def test_the_cheapest_live_provider_is_chosen_over_the_firing_servers():
    c = _choose(_tree(_task("a", model_tier="large"), _task("b", model_tier="medium")))
    assert c["endpoint"] == "bedrock" and c["reason"] == "cheapest"
    assert c["costs"] == {"bedrock": 3.0, "google": 3.2}


def test_the_firing_servers_provider_wins_when_it_is_cheaper():
    c = _choose(_tree(_task("a", model_tier="large"), _task("b", model_tier="large")),
                own="google", candidates=["bedrock"])
    assert c["costs"] == {"bedrock": 4.0, "google": 3.2} and c["endpoint"] == "google"


@pytest.mark.parametrize("where", ["task", "group", "outside"])
@pytest.mark.parametrize("field", ["model_endpoint", "model_name", "model_id_override"])
def test_a_card_that_names_a_provider_or_model_runs_as_written(where, field):
    if where == "task":
        root, extra = _tree(_task("a", **{field: "x"})), []
    elif where == "group":
        root, extra = _tree(_task("a"), **{field: "x"}), []
    else:
        root, extra = _tree(_task("a")), [TaskScope(**{field: "x"})]
    c = _choose(root, extra_scopes=extra)
    assert c == {"endpoint": "google", "reason": "pinned", "costs": {}}
    # A tier alone is not a pin (positive control).
    assert _choose(_tree(_task("a", model_tier="large")))["reason"] == "cheapest"


def test_a_provider_this_server_has_no_credentials_for_is_skipped():
    c = _choose(_tree(_task("a", model_tier="medium")), creds=lambda e: e != "bedrock")
    assert c["endpoint"] == "google" and "bedrock" in c["skipped"]


def test_an_unpriced_provider_is_never_chosen_and_none_priced_keeps_the_servers():
    zai_calls = []

    def first_task_only(ep, m):
        if ep != "zai":
            return 9.0
        zai_calls.append(m)
        return 0.01 if len(zai_calls) == 1 else None
    # zai prices one task far cheaper but cannot price the other: never chosen.
    c = _choose(_tree(_task("a"), _task("b")), candidates=["zai"], pricer=first_task_only)
    assert c["endpoint"] == "google" and c["costs"]["zai"] is None
    c = _choose(_tree(_task("a")), candidates=["zai"], pricer=lambda ep, m: None)
    assert c["endpoint"] == "google" and c["reason"] == "unpriced"
    assert c["costs"] == {"google": None, "zai": None}


def test_a_tier_set_on_an_enclosing_block_is_inherited():
    root = _tree(_task("a"), _task("b", model_tier="medium"), model_tier="large")
    assert r.task_tiers(root) == ["large", "medium"]


def test_real_list_prices_put_bedrock_below_google_for_medium_and_large():
    """The premise of the feature on the shipped catalog."""
    tiers = ["large"] * 6 + ["medium"] * 5
    assert r.price_tree("bedrock", tiers) < r.price_tree("google", tiers)


# -- presence ------------------------------------------------------------------------

def test_presence_lists_live_servers_and_ignores_stale_ones(home, monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "bedrock")
    with patch("app.agents.models.ModelManager.get_state", return_value={}):
        r.write_presence()
    stale = r._presence_dir() / "other-1.json"
    stale.write_text(json.dumps({"endpoint": "google", "heartbeat_ms": int(time.time() * 1000) - 200_000}))
    assert [s["endpoint"] for s in r.live_servers()] == ["bedrock"]
    r.remove_presence()
    assert r.live_servers() == []


# -- the seams -----------------------------------------------------------------------

def test_credential_checks_follow_the_route(monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "google")
    with patch("app.agents.models.ModelManager.get_state", return_value={}):
        assert cp.current_endpoint() == "google"
        with r.routing("bedrock"):
            assert cp.current_endpoint() == "bedrock"
        assert cp.current_endpoint() == "google"


def _capturing_executor(made):
    class _Fake:
        def __init__(self, *a, **k):
            made.append(k)

        async def stream_with_tools(self, messages, tools=None, **kwargs):
            yield {"type": "text", "content": 'Done.\n<self_assessment objective_met="true" rationale="r" />'}
            yield {"type": "stream_end"}
    return _Fake


@pytest.mark.asyncio
@pytest.mark.parametrize("route, scope, endpoint, model", [
    ("bedrock", None, "bedrock", r.default_model("bedrock")),
    ("bedrock", {"model_tier": "large"}, "bedrock", "large"),
    ("bedrock", {"model_endpoint": "google", "model_name": "gemini-3.1-pro"}, "google", "gemini-3.1-pro"),
    (None, None, None, None),
])
async def test_a_task_runs_on_the_routed_provider_unless_it_names_its_own(route, scope, endpoint, model):
    from tests.test_task_time_budget import _run as _run_task
    made = []
    block = Block(block_type="task", id="t", name="T", instructions="do it",
                  scope=TaskScope(**scope) if scope else None)
    with r.routing(route):
        artifact, _e, _t = await _run_task(block, _capturing_executor(made))
    assert made[0]["endpoint_override"] == endpoint
    assert made[0]["model_override"] == model
    assert any(d.startswith("schedule routing") for d in artifact.decisions) is (
        route is not None and not (scope or {}).get("model_endpoint"))


def test_a_fire_routes_its_run_and_records_why(home, project):
    card = _card(project, _sched_block())
    seen = []

    def fake_start(launch):
        seen.append(r.routed_endpoint())

    async def go():
        with patch("app.agents.run_driver.start_run", side_effect=fake_start), \
                patch.object(r, "own_endpoint", return_value="google"), \
                patch.object(r, "live_servers", return_value=[{"endpoint": "bedrock"}]), \
                patch.object(r, "_has_credentials", return_value=True), \
                patch.object(r, "price_model", side_effect=lambda ep, m: 1.0 if ep == "bedrock" else 2.0):
            return await ts._fire_one(_target(project, card))
    run_id = asyncio.run(go())
    assert seen == ["bedrock"]
    assert r.routed_endpoint() is None                       # nothing leaks past the fire
    rec = ts._read_state(project.id)[card.id]["last_provider_choice"]
    assert rec["run_id"] == run_id and rec["endpoint"] == "bedrock"
    assert rec["costs"] == {"bedrock": 1.0, "google": 2.0}


def test_a_fire_on_the_cheapest_server_routes_nothing(home, project):
    card = _card(project, _sched_block())
    seen = []

    async def go():
        with patch("app.agents.run_driver.start_run", side_effect=lambda l: seen.append(r.routed_endpoint())), \
                patch.object(r, "own_endpoint", return_value="bedrock"), \
                patch.object(r, "live_servers", return_value=[{"endpoint": "google"}]), \
                patch.object(r, "_has_credentials", return_value=True), \
                patch.object(r, "price_model", side_effect=lambda ep, m: 1.0 if ep == "bedrock" else 2.0):
            await ts._fire_one(_target(project, card))
    asyncio.run(go())
    assert seen == [None]
