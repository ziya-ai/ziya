"""A handoff continuation keeps the shadow control lease its predecessor held.

Before the fix the tool layer keyed leases by the exact conversation id, so
the continuation got ``no_lease`` from shadow_send / shadow_release, and its
shadow_control got ``lease_held`` from the host (the predecessor's keepalive
kept the old lease alive).  shadow_kill likewise refused a headless session
the predecessor spawned.

The lease cases run a real headless ``sh`` in a PTY, like
test_shadow_control_tools.py.  The lineage lookup is checked separately
against auto_handoff._predecessors with synthetic chat records.
"""
import asyncio
import sys
import time
from types import SimpleNamespace

import pytest

PARENT = "conv-parent-segment"
CHILD = "conv-child-segment"
STRANGER = "conv-unrelated"

posix_only = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX pty only")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def lineage(monkeypatch):
    from app.mcp.tools import shadow_tools
    chain = {CHILD: [PARENT]}
    monkeypatch.setattr(shadow_tools, "_handoff_predecessor_ids", lambda c: list(chain.get(c, [])))
    return chain


@pytest.fixture
def spawned(home):
    import threading
    from app.shadow.pty_host import ShadowCore
    core = ShadowCore(["sh", "-i"], label="handoff", headless=True,
                      control_ceiling="unrestricted")
    core.spawn()
    t = threading.Thread(target=core.run, kwargs={"stdin_fd": None}, daemon=True)
    t.start()
    time.sleep(0.6)
    yield core
    core.terminate_child()
    t.join(timeout=5)
    from app.mcp.tools import shadow_tools
    for k in list(shadow_tools._LEASES):
        shadow_tools._forget_lease(k)


def _tools():
    from app.mcp.tools.shadow_tools import ShadowControlTool, ShadowSendTool, ShadowReleaseTool
    return ShadowControlTool(), ShadowSendTool(), ShadowReleaseTool()


def _host_lease(core):
    from app.shadow import client
    return client.request(core.entry, "control_status", timeout=2.0).get("lease")


@posix_only
def test_continuation_drives_and_releases_the_inherited_lease(spawned, lineage):
    ctl, send, rel = _tools()
    sid = spawned.entry.session_id
    acq = _run(ctl.execute(session=sid, restriction="unrestricted", conversation_id=PARENT))
    assert acq["ok"], acq

    out = _run(send.execute(session=sid, line="echo from-continuation", conversation_id=CHILD))
    assert out["ok"], out
    assert "from-continuation" in out["transcript"]

    # The lease moved: one controller, and it is now the continuation, by
    # name on the host too (journal, terminal banner, title).
    gone = _run(send.execute(session=sid, line="echo old-segment", conversation_id=PARENT))
    assert gone["ok"] is False and gone["error"] == "no_lease"
    assert _host_lease(spawned)["conversation_id"] == CHILD
    from app.shadow import client
    transfers = [r for r in client.search(sid, "control_transfer", max_hits=5)
                 if r.get("kind") == "control_transfer" or "control_transfer" in str(r)]
    assert transfers, "the host journaled no control_transfer"

    assert _host_lease(spawned) is not None
    r = _run(rel.execute(session=sid, conversation_id=CHILD))
    assert r["ok"] and r["released"] is True, r
    assert _host_lease(spawned) is None   # the host lease ended, not only the local record


@posix_only
def test_transferred_lease_outlives_the_dead_man_window(spawned, lineage):
    """The host checks the holder's id on every heartbeat, so after the
    transfer the keepalive must run under the continuation's id."""
    from app.shadow import lease
    ctl, send, _rel = _tools()
    sid = spawned.entry.session_id
    assert _run(ctl.execute(session=sid, restriction="unrestricted", conversation_id=PARENT))["ok"]
    assert _run(send.execute(session=sid, line="echo adopt", conversation_id=CHILD))["ok"]
    time.sleep(lease.HEARTBEAT_TIMEOUT_S + 2.0)
    assert _host_lease(spawned)["conversation_id"] == CHILD
    out = _run(send.execute(session=sid, line="echo still-held", conversation_id=CHILD))
    assert out["ok"] and "still-held" in out["transcript"]


@posix_only
def test_unrelated_conversation_does_not_inherit(spawned, lineage):
    ctl, send, _rel = _tools()
    sid = spawned.entry.session_id
    assert _run(ctl.execute(session=sid, restriction="unrestricted", conversation_id=PARENT))["ok"]
    out = _run(send.execute(session=sid, line="echo nope", conversation_id=STRANGER))
    assert out["ok"] is False and out["error"] == "no_lease"
    still = _run(send.execute(session=sid, line="echo parent-still-holds", conversation_id=PARENT))
    assert still["ok"] and "parent-still-holds" in still["transcript"]


@posix_only
def test_continuation_can_reacquire_instead_of_lease_held(spawned, lineage):
    ctl, send, _rel = _tools()
    sid = spawned.entry.session_id
    assert _run(ctl.execute(session=sid, restriction="unrestricted", conversation_id=PARENT))["ok"]
    acq = _run(ctl.execute(session=sid, restriction="unrestricted", conversation_id=CHILD))
    assert acq["ok"], acq
    assert _host_lease(spawned)["conversation_id"] == CHILD
    out = _run(send.execute(session=sid, line="echo reacquired", conversation_id=CHILD))
    assert out["ok"] and "reacquired" in out["transcript"]


def test_kill_of_session_spawned_by_predecessor(monkeypatch, lineage):
    from app.mcp.tools import shadow_tools
    from app.shadow import client
    entry = SimpleNamespace(session_id="s-k", headless=True, spawned_by={"conversation_id": PARENT})
    seen = []
    monkeypatch.setattr(client, "resolve_one", lambda ref: entry)
    monkeypatch.setattr(client, "kill_session",
                        lambda ref, conversation_id=None: seen.append(conversation_id) or {"killed": True})
    out = _run(shadow_tools.ShadowKillTool().execute(session="s-k", conversation_id=CHILD))
    assert out["ok"] and out["killed"] is True
    assert seen == [PARENT]
    # Not in the lineage: the owner check still sees the caller's own id.
    _run(shadow_tools.ShadowKillTool().execute(session="s-k", conversation_id=STRANGER))
    assert seen[-1] == STRANGER


# --------------------------------------------------------------------------- #
# LeaseSlot.transfer (pure)
# --------------------------------------------------------------------------- #

def test_slot_transfer_needs_holder_and_id_and_keeps_the_grant():
    from app.shadow.lease import LeaseSlot
    slot = LeaseSlot()
    ls, err = slot.acquire("A", "line", "gated", "builtin", "gated", implicit_grant=True, now=0.0)
    assert err is None
    ls.auto_approve = True
    assert slot.transfer(ls.lease_id, "B", "C", now=1.0) is False       # not the holder
    assert slot.transfer("wrong", "A", "C", now=1.0) is False           # not the lease
    assert slot.transfer(ls.lease_id, "A", "", now=1.0) is False        # nobody to name
    assert slot.transfer(ls.lease_id, "A", "C", now=9.0) is True
    cur = slot.current(15.0)            # heartbeat refreshed at 9.0: still live at 15
    assert cur is ls and cur.conversation_id == "C"
    assert cur.granted and cur.auto_approve and cur.restriction == "gated"
    assert slot.heartbeat(ls.lease_id, "A", now=15.0) is False          # old id no longer counts
    assert slot.heartbeat(ls.lease_id, "C", now=15.0) is True


# --------------------------------------------------------------------------- #
# Observation binding (app/shadow/context.py)
# --------------------------------------------------------------------------- #

@pytest.fixture
def live(home):
    import threading
    from app.shadow.pty_host import ShadowCore
    core = ShadowCore(["sh", "-c", "echo up; read x; exit 0"], label="ctx", headless=True)
    core.spawn()
    t = threading.Thread(target=core.run, kwargs={"stdin_fd": None}, daemon=True)
    t.start()
    time.sleep(0.6)
    yield core
    core.handle_input(b"go\r")
    t.join(timeout=5)


@pytest.fixture
def ctx_lineage(monkeypatch):
    from app.utils import handoff_lineage
    handoff_lineage.clear_cache()
    monkeypatch.setattr(handoff_lineage, "predecessor_ids",
                        lambda c, use_cache=True: [PARENT] if c == CHILD else [])
    yield
    handoff_lineage.clear_cache()


@posix_only
def test_continuation_sees_and_rebinds_a_predecessor_attachment(live, ctx_lineage):
    from app.shadow import client
    from app.shadow.context import attached_sessions, attached_sessions_tag
    sid = live.entry.session_id
    client.attach(sid, PARENT)

    rows = attached_sessions(CHILD)                 # the chip: shown, not re-bound
    assert [r["session_id"] for r in rows] == [sid]
    assert client.resolve_one(sid).attached["conversation_id"] == PARENT

    assert sid in attached_sessions_tag(CHILD)      # the turn: shown and re-bound
    assert client.resolve_one(sid).attached["conversation_id"] == CHILD
    assert attached_sessions_tag(STRANGER) == ""


@posix_only
def test_continuation_can_detach_a_predecessor_attachment(live, monkeypatch, lineage):
    from app.shadow import client
    from app.mcp.tools.shadow_tools import ShadowDetachTool
    sid = live.entry.session_id
    client.attach(sid, PARENT)
    out = _run(ShadowDetachTool().execute(session=sid, conversation_id=CHILD))
    assert out["ok"], out
    assert not client.resolve_one(sid).attached
    client.attach(sid, PARENT)
    refused = _run(ShadowDetachTool().execute(session=sid, conversation_id=STRANGER))
    assert refused["ok"] is False
    assert client.resolve_one(sid).attached["conversation_id"] == PARENT


# --------------------------------------------------------------------------- #
# Which conversations count as continuations (the real lineage walk)
# --------------------------------------------------------------------------- #

def _records(monkeypatch, recs):
    from app.utils import auto_handoff
    monkeypatch.setattr(auto_handoff, "_load",
                        lambda cid: ("proj", recs[cid]) if cid in recs else None)


def test_lineage_cache_keeps_a_found_chain_and_retries_an_empty_one(monkeypatch):
    from app.utils import handoff_lineage as hl
    hl.clear_cache()
    calls = []
    answers = {"C": []}
    monkeypatch.setattr(hl, "_walk", lambda c: calls.append(c) or list(answers[c]))
    clock = [100.0]
    monkeypatch.setattr(hl.time, "monotonic", lambda: clock[0])
    assert hl.predecessor_ids("C") == []
    answers["C"] = ["P"]                            # handedOffTo written just after
    clock[0] += hl.EMPTY_TTL_S + 1
    assert hl.predecessor_ids("C") == ["P"]
    clock[0] += hl.EMPTY_TTL_S + 1
    assert hl.predecessor_ids("C") == ["P"] and calls == ["C", "C"]
    assert hl.predecessor_ids("C", use_cache=False) == ["P"] and len(calls) == 3
    hl.clear_cache()


def test_committed_handoff_is_a_continuation(monkeypatch):
    from app.mcp.tools.shadow_tools import _handoff_predecessor_ids
    _records(monkeypatch, {
        "P": {"id": "P", "handedOffTo": "C"},
        "C": {"id": "C", "lineageKind": "handoff", "branchedFrom": "P"},
    })
    assert _handoff_predecessor_ids("C") == ["P"]


def test_fork_and_handoff_style_spawn_child_are_not(monkeypatch):
    from app.mcp.tools.shadow_tools import _handoff_predecessor_ids
    _records(monkeypatch, {
        "P": {"id": "P", "handedOffTo": "OTHER"},
        "F": {"id": "F", "lineageKind": "fork", "branchedFrom": "P"},
        "S": {"id": "S", "lineageKind": "handoff", "branchedFrom": "P"},
    })
    assert _handoff_predecessor_ids("F") == []
    assert _handoff_predecessor_ids("S") == []
    assert _handoff_predecessor_ids("missing") == []
