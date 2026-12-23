"""
A parked approval request is released when a standing grant made elsewhere
comes to cover it (design/scope-consent.md D6).

The defect: with several calls waiting (other tool calls of the turn, child
conversations), approving one "for the whole project" stored a grant that
covered the others, but each of them stayed parked until a human found its
panel and answered it.  A grant was only consulted when a call ARRIVED at
the gate, never while one waited.
"""

import asyncio

import pytest

from app.utils import consent_gate as cg


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "proj"
    (r / "src/pkg").mkdir(parents=True)
    (r / "docs").mkdir()
    (r / "src/pkg/old.py").write_text("x")
    return str(r)


@pytest.fixture
def gate(tmp_path):
    cg.reset_for_tests(tmp_path / "consents")
    cg.ledger().poll_seconds = 0.02
    yield
    cg.reset_for_tests()


class _Writer:
    name = "writer"
    scope_preflight = True

    def __init__(self, entries):
        self._entries = entries

    def preflight(self, **args):
        return {"op": "write", "outside_policy": [
            {"path": p, "reason": "x", **({"action": a} if a else {})} for p, a in self._entries]}


class _Asker:
    name = "asker"
    consent_default = "ask"
    consent_op_key = "op"
    consent_human_only_ops = ("rewrite",)


class _Parked:
    """One gate, driven to its ``consent_opened`` and then left waiting."""

    def __init__(self, gen, opened):
        self.opened = opened
        self.events = []
        self._task = asyncio.ensure_future(self._drain(gen))

    async def _drain(self, gen):
        async for e in gen:
            self.events.append(e)

    async def finished(self, timeout=3.0):
        await asyncio.wait_for(asyncio.shield(self._task), timeout)
        return (next(e for e in self.events if e["type"] == "consent_answered"),
                next(e for e in self.events if e["type"] == cg.DECISION_EVENT))

    async def still_waiting(self, for_seconds=0.3):
        done, _ = await asyncio.wait({self._task}, timeout=for_seconds)
        return not done

    async def stop(self):
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


async def _park(tool, tool_name, tid, root, conv, args=None):
    gen = cg.consent_gate(tool_name=tool_name, tool_id=tid, args=args or {},
                          conversation_id=conv, tool=tool, project_root=root)
    opened = await gen.__anext__()
    assert opened["type"] == "consent_opened", opened
    return _Parked(gen, opened)


def _write(entries, tid, root, conv):
    return _park(_Writer(entries), "writer", tid, root, conv)


def _approve(parked, **answer):
    cg.ledger().record_answer(parked.opened["request_id"], "approve", **answer)


@pytest.mark.asyncio
async def test_a_project_grant_releases_requests_parked_in_other_conversations(gate, root):
    a = await _write([("src/pkg/a.py", "create")], "t1", root, "conv-a")
    b = await _write([("src/pkg/old.py", "modify")], "t2", root, "conv-b")
    c = await _write([("docs/c.md", "create")], "t3", root, "conv-c")
    assert await b.still_waiting(0.1) and await c.still_waiting(0.1), "nothing covers them yet"

    _approve(a, scope="project", path_scope="", verb="write")
    await a.finished()

    for parked, path in ((b, "src/pkg/old.py"), (c, "docs/c.md")):
        answered, decision = await parked.finished()
        assert decision["approved"] is True
        assert decision["write_grant"] == {"root": root, "paths": [path]}, \
            "released for exactly what it asked, this call only"
        assert answered["answered_by"] == cg.ANSWERED_BY_GRANT
        assert answered["decision"] == "approve" and answered["scope"] == "once"
        assert answered["rule"] == "", "a release stores no further grant"
        rec = cg.ledger().get(parked.opened["request_id"])
        assert rec.settled and rec.answer["decision"] == "approve", \
            "the record is settled, so every window drops its panel"
    assert len(cg.grants().list(None, root)) == 1


@pytest.mark.asyncio
async def test_a_grant_that_does_not_cover_a_parked_request_leaves_it_waiting(gate, root):
    a = await _write([("src/pkg/a.py", "create")], "t1", root, "conv-a")
    outside_rung = await _write([("docs/c.md", "create")], "t2", root, "conv-a")
    other_conv = await _write([("src/pkg/b.py", "create")], "t3", root, "conv-b")
    _approve(a, scope="conversation", path_scope="src")
    await a.finished()
    assert await outside_rung.still_waiting(), "docs/ is not under src/"
    assert await other_conv.still_waiting(), "a conversation grant: another chat stays cold"
    # ...and the human can still answer them.
    cg.ledger().record_answer(outside_rung.opened["request_id"], "reject", answer="no")
    answered, decision = await outside_rung.finished()
    assert decision["approved"] is False and answered["answered_by"] != cg.ANSWERED_BY_GRANT
    await other_conv.stop()


@pytest.mark.asyncio
async def test_a_create_only_grant_releases_parked_creates_and_not_parked_edits(gate, root):
    a = await _write([("src/pkg/a.py", "create")], "t1", root, "conv-a")
    new = await _write([("src/pkg/b.py", "create")], "t2", root, "conv-a")
    edit = await _write([("src/pkg/old.py", "modify")], "t3", root, "conv-a")
    _approve(a, scope="conversation", path_scope="src")      # no verb: creating new files
    answered, _ = await a.finished()
    assert answered["verb"] == "create"
    _, decision = await new.finished()
    assert decision["approved"] and decision["write_grant"]["paths"] == ["src/pkg/b.py"]
    assert await edit.still_waiting(), "changing an existing file was not approved"
    await edit.stop()


@pytest.mark.asyncio
async def test_an_op_grant_releases_the_same_op_and_never_a_human_only_one(gate, root):
    a = await _park(_Asker(), "asker", "t1", root, "conv-a", {"op": "commit"})
    same = await _park(_Asker(), "asker", "t2", root, "conv-b", {"op": "commit"})
    other_op = await _park(_Asker(), "asker", "t3", root, "conv-b", {"op": "push"})
    human = await _park(_Asker(), "asker", "t4", root, "conv-b", {"op": "rewrite"})
    _approve(a, scope="project")
    await a.finished()
    answered, decision = await same.finished()
    assert decision["approved"] and answered["answered_by"] == cg.ANSWERED_BY_GRANT
    assert await other_op.still_waiting(), "approving commit never approves push"
    assert await human.still_waiting(), "a human-only op is answered by a human every time"
    await other_op.stop()
    await human.stop()


@pytest.mark.asyncio
async def test_waiting_records_no_use_and_a_release_records_one(gate, root):
    # Parked on an ask-mode op whose paths are ALREADY covered: every poll
    # sees the path grant, and none of them may count as a use of it.
    class _AskWriter(_Writer):
        name = "askwriter"
        consent_default = "ask"

    (path_grant,) = cg.grants().remember_paths("project", "askwriter", None, root, ["src/pkg/a.py"], rung="")
    parked = await _park(_AskWriter([("src/pkg/a.py", "create")]), "askwriter", "t1", root, "conv-a")
    assert await parked.still_waiting(0.3)
    assert path_grant.used == 0, "polling while parked is not a use"

    op_grant = cg.grants().remember("project", "askwriter", "*", None, root)
    _, decision = await parked.finished()
    assert decision["approved"]
    assert (path_grant.used, op_grant.used) == (1, 1)


@pytest.mark.asyncio
async def test_a_human_answer_that_lands_first_is_kept(gate, root):
    parked = await _write([("src/pkg/a.py", "create")], "t1", root, "conv-a")
    cg.ledger().record_answer(parked.opened["request_id"], "reject", answer="not this one")
    cg.grants().remember_paths("project", "writer", None, root, ["src/pkg/a.py"], rung="")
    answered, decision = await parked.finished()
    assert decision["approved"] is False
    assert answered["answer"] == "not this one"
