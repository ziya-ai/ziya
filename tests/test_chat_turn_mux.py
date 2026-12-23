"""
The chat turn mux (app/agents/chat_turn_mux.py): several turns' streams
over one response, so a browser's six connections per origin are not used
up by the turns it is watching.

Driven the way tests/test_chat_turn_endpoints.py drives the relay: the real
route functions are called and the response's body iterator is drained by a
task, and a client disconnect is that task being cancelled (what Starlette
does).  The relay underneath is the real one.

The properties that matter:
  * what a turn's reader gets through the mux is exactly what a dedicated
    ``subscribe`` gives it -- same frames, same order, once each;
  * an attach is a real relay subscriber (grace timer, has_viewer), and
    detach / mux close remove it without stopping the turn;
  * the mux cannot buffer a whole replay or leak pumps.
"""

import asyncio
import json
from typing import Dict, List

import pytest

import app.agents.chat_turn_mux as mux_mod
import app.agents.chat_turn_relay as relay


def sse(payload) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def content(text: str) -> str:
    return sse({"content": text})


END = sse({"type": "stream_end"})


async def gen_from(frames: List[str], gate: asyncio.Event = None, gate_after: int = None):
    for i, f in enumerate(frames):
        if gate is not None and gate_after is not None and i == gate_after:
            await gate.wait()
        yield f
        await asyncio.sleep(0)


async def direct(conversation_id: str) -> List[str]:
    return [f async for f in relay.subscribe(conversation_id)]


class Client:
    """Drains a mux response in a task and demultiplexes it."""

    def __init__(self):
        self.frames: Dict[str, List[str]] = {}
        self.ended: Dict[str, dict] = {}
        self.chunks: List[str] = []
        self.keepalives = 0
        self.mux_id = None
        self._task = None
        self._buf = ""

    async def open(self):
        resp = await mux_mod.open_mux()
        assert resp.status_code == 200
        self.mux_id = resp.headers[mux_mod.MUX_ID_HEADER]
        self._task = asyncio.create_task(self._drain(resp.body_iterator))
        await asyncio.sleep(0)
        return self

    async def _drain(self, it):
        async for chunk in it:
            self.chunks.append(chunk)
            self._buf += chunk
            while "\n\n" in self._buf:
                frame, self._buf = self._buf.split("\n\n", 1)
                if frame.startswith(":"):
                    self.keepalives += frame.startswith(": keepalive")
                    continue
                assert frame.startswith("data: "), frame
                env = json.loads(frame[6:])
                if env.get("end"):
                    self.ended[env["a"]] = env
                else:
                    self.frames.setdefault(env["a"], []).append(env["f"])

    async def attach(self, attach_id: str, conversation_id: str):
        return await mux_mod.attach(self.mux_id, mux_mod.AttachBody(
            attach_id=attach_id, conversation_id=conversation_id))

    async def attach_handoff(self, attach_id: str, conversation_id: str, token: str):
        return await mux_mod.attach(self.mux_id, mux_mod.AttachBody(
            attach_id=attach_id, conversation_id=conversation_id, handoff=token))

    async def detach(self, attach_id: str):
        return await mux_mod.detach(self.mux_id, mux_mod.DetachBody(attach_id=attach_id))

    async def until(self, cond, timeout=3.0):
        deadline = asyncio.get_event_loop().time() + timeout
        while not cond():
            if asyncio.get_event_loop().time() > deadline:
                raise AssertionError("condition not reached")
            await asyncio.sleep(0.005)

    async def disconnect(self):
        """What Starlette does when the client goes away."""
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


@pytest.fixture(autouse=True)
def _clean():
    relay._reset_for_tests()
    mux_mod._reset_for_tests()
    yield
    relay._reset_for_tests()
    mux_mod._reset_for_tests()


def _body(resp) -> dict:
    return json.loads(resp.body)


# ── parity with a dedicated stream ────────────────────────────────────────

class TestParity:
    @pytest.mark.asyncio
    async def test_two_turns_demultiplex_to_what_dedicated_streams_give(self):
        # A dedicated subscriber and a mux attach join each turn at the same
        # point (before its first frame) and must see the same sequence.
        # Joining at different points legitimately differs: the relay folds
        # adjacent content frames in its replay buffer.
        gate = asyncio.Event()
        a = [content(f"a{i} ") for i in range(40)] + [sse({"type": "tool_start", "n": 1}), END]
        b = [content(f"b{i} ") for i in range(25)] + [END]
        await relay.start_turn("conv-a", gen_from(a, gate, 0))
        await relay.start_turn("conv-b", gen_from(b, gate, 0))
        da = asyncio.create_task(direct("conv-a"))
        db = asyncio.create_task(direct("conv-b"))
        c = await Client().open()
        assert (await c.attach("1", "conv-a")).status_code == 200
        assert (await c.attach("2", "conv-b")).status_code == 200
        turns = [relay._turns["conv-a"], relay._turns["conv-b"]]
        await c.until(lambda: all(len(t.subscribers) == 2 for t in turns))
        gate.set()
        await c.until(lambda: {"1", "2"} <= set(c.ended))
        assert c.frames["1"] == await da == a
        assert c.frames["2"] == await db == b
        assert "error" not in c.ended["1"]
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_attach_mid_turn_gets_replay_then_live_once_each(self):
        gate = asyncio.Event()
        frames = [sse({"type": "t", "i": i}) for i in range(10)] + [END]
        await relay.start_turn("conv-a", gen_from(frames, gate, 5))
        await asyncio.sleep(0.02)                    # five frames buffered
        c = await Client().open()
        await c.attach("x", "conv-a")
        await c.until(lambda: len(c.frames.get("x", [])) == 5)
        assert "x" not in c.ended
        gate.set()
        await c.until(lambda: "x" in c.ended)
        assert c.frames["x"] == frames
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_frame_text_survives_byte_for_byte(self):
        awkward = [
            'data: {"content": "line\\nbreak \\"quoted\\" \\\\ back"}\n\n',
            'data: {"type": "note", "t": "unicode ⏱️ ℤ — 日本語"}\n\n',   # raw, unescaped
            "data: first\ndata: second\n\n",          # multi-line SSE frame
            ": a comment frame\n\n",
            sse({"content": "data: {\"a\": \"1\", \"f\": \"nested envelope\"}\n\n"}),
            END,
        ]
        await relay.start_turn("conv-a", gen_from(awkward))
        c = await Client().open()
        await c.attach("1", "conv-a")
        await c.until(lambda: "1" in c.ended)
        assert c.frames["1"] == await direct("conv-a")
        assert "data: first\ndata: second\n\n" in c.frames["1"]
        assert ": a comment frame\n\n" in c.frames["1"]
        assert "日本語" in "".join(c.frames["1"])
        # No envelope leaks a blank line: every chunk splits into whole frames.
        assert c._buf == ""
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_attach_response_carries_the_turn_headers(self):
        hdrs = {"X-Ziya-Model": "m-1", "X-Ziya-Server-Message-Id": "msg-9"}
        await relay.start_turn("conv-a", gen_from([END]), headers=hdrs)
        c = await Client().open()
        resp = await c.attach("1", "conv-a")
        assert resp.headers["X-Ziya-Model"] == "m-1"
        assert resp.headers["X-Ziya-Server-Message-Id"] == "msg-9"
        assert _body(resp) == {"attach_id": "1", "conversation_id": "conv-a"}
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_waiting_frames_go_out_as_one_chunk_of_whole_frames(self):
        frames = [sse({"type": "t", "i": i}) for i in range(150)] + [END]
        await relay.start_turn("conv-a", gen_from(frames))
        await asyncio.sleep(0.05)                    # finished: all buffered
        c = await Client().open()
        await c.attach("1", "conv-a")
        await c.until(lambda: "1" in c.ended)
        assert c.frames["1"] == frames
        data_chunks = [ch for ch in c.chunks if ch.startswith("data: ")]
        assert len(data_chunks) < len(frames)        # coalesced
        assert max(ch.count("\n\n") for ch in data_chunks) <= mux_mod.COALESCE_FRAMES
        assert all(ch.endswith("\n\n") for ch in data_chunks)
        await c.disconnect()


# ── an attach is a relay subscriber ───────────────────────────────────────

class TestSubscription:
    @pytest.mark.asyncio
    async def test_attach_subscribes_and_detach_unsubscribes_without_stopping(self):
        gate = asyncio.Event()
        await relay.start_turn("conv-a", gen_from([content("x"), END], gate, 1))
        turn = relay._turns["conv-a"]
        c = await Client().open()
        await c.attach("1", "conv-a")
        await c.until(lambda: len(turn.subscribers) == 1)
        assert turn.grace_task is None
        assert _body(await c.detach("1")) == {"detached": True}
        assert len(turn.subscribers) == 0
        assert turn.grace_task is not None           # same as a dropped stream
        assert not turn.done and not turn.task.done()
        assert mux_mod.attached_conversations() == 0
        assert _body(await c.detach("1")) == {"detached": False}
        gate.set()
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_a_detached_attach_gets_no_more_frames_and_can_reattach(self):
        gate = asyncio.Event()
        frames = [content("a"), content("b"), END]
        await relay.start_turn("conv-a", gen_from(frames, gate, 1))
        c = await Client().open()
        await c.attach("1", "conv-a")
        await c.until(lambda: len(c.frames.get("1", [])) == 1)
        await c.detach("1")
        gate.set()
        await c.attach("2", "conv-a")
        await c.until(lambda: "2" in c.ended)
        assert "1" not in c.ended and len(c.frames["1"]) == 1
        assert c.frames["2"] == await direct("conv-a")
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_server_started_turn_has_a_viewer_while_attached(self):
        gate = asyncio.Event()
        await relay.start_turn("conv-a", gen_from([content("x"), END], gate, 1),
                               server_authored=True)
        assert relay.has_viewer("conv-a") is False
        c = await Client().open()
        await c.attach("1", "conv-a")
        await c.until(lambda: relay.has_viewer("conv-a") is True)
        await c.disconnect()
        assert relay.has_viewer("conv-a") is False
        gate.set()

    @pytest.mark.asyncio
    async def test_client_disconnect_drops_every_attach_and_stops_no_turn(self):
        gate = asyncio.Event()
        for cid in ("conv-a", "conv-b", "conv-c"):
            await relay.start_turn(cid, gen_from([content("x"), END], gate, 1))
        c = await Client().open()
        for i, cid in enumerate(("conv-a", "conv-b", "conv-c")):
            await c.attach(str(i), cid)
        turns = [relay._turns[cid] for cid in ("conv-a", "conv-b", "conv-c")]
        await c.until(lambda: all(len(t.subscribers) == 1 for t in turns))
        assert mux_mod.open_count() == 1
        await c.disconnect()
        assert mux_mod.open_count() == 0
        assert all(len(t.subscribers) == 0 for t in turns)
        assert all(not t.task.done() for t in turns)
        # The closed mux refuses further use.
        assert (await c.attach("9", "conv-a")).status_code == 410
        gate.set()

    @pytest.mark.asyncio
    async def test_a_finished_turn_frees_its_slot(self):
        await relay.start_turn("conv-a", gen_from([content("x"), END]))
        c = await Client().open()
        await c.attach("1", "conv-a")
        await c.until(lambda: "1" in c.ended)
        await c.until(lambda: mux_mod.attached_conversations() == 0)
        # The id can be used again for the next turn.
        await relay.start_turn("conv-a", gen_from([content("y"), END]))
        assert (await c.attach("1", "conv-a")).status_code == 200
        await c.disconnect()


# ── refusals and bounds ───────────────────────────────────────────────────

class TestBounds:
    @pytest.mark.asyncio
    async def test_unknown_conversation_is_404_and_starts_nothing(self):
        c = await Client().open()
        resp = await c.attach("1", "nope")
        assert resp.status_code == 404
        assert _body(resp) == {"error": "no turn for conversation"}
        assert mux_mod.attached_conversations() == 0
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_unknown_mux_is_410(self):
        await relay.start_turn("conv-a", gen_from([END]))
        resp = await mux_mod.attach("deadbeef", mux_mod.AttachBody(
            attach_id="1", conversation_id="conv-a"))
        assert resp.status_code == 410
        resp = await mux_mod.detach("deadbeef", mux_mod.DetachBody(attach_id="1"))
        assert _body(resp) == {"detached": False}

    @pytest.mark.asyncio
    async def test_duplicate_attach_id_is_409(self):
        gate = asyncio.Event()
        await relay.start_turn("conv-a", gen_from([content("x"), END], gate, 1))
        c = await Client().open()
        assert (await c.attach("1", "conv-a")).status_code == 200
        assert (await c.attach("1", "conv-a")).status_code == 409
        assert mux_mod.attached_conversations() == 1
        gate.set()
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_attach_and_mux_limits(self, monkeypatch):
        monkeypatch.setattr(mux_mod, "MAX_ATTACHES", 2)
        monkeypatch.setattr(mux_mod, "MAX_MUXES", 1)
        gate = asyncio.Event()
        for cid in ("a", "b", "c"):
            await relay.start_turn(cid, gen_from([content("x"), END], gate, 1))
        c = await Client().open()
        assert (await c.attach("1", "a")).status_code == 200
        assert (await c.attach("2", "b")).status_code == 200
        assert (await c.attach("3", "c")).status_code == 429
        assert (await mux_mod.open_mux()).status_code == 429
        gate.set()
        await c.disconnect()
        assert (await mux_mod.open_mux()).status_code == 200

    @pytest.mark.asyncio
    async def test_a_long_replay_is_not_copied_whole_into_the_mux(self):
        frames = [sse({"type": "t", "i": i}) for i in range(5000)] + [END]
        await relay.start_turn("conv-a", gen_from(frames))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if relay._turns["conv-a"].done:
                break
        assert relay._turns["conv-a"].done
        # A mux whose client is not reading.
        resp = await mux_mod.open_mux()
        mux = mux_mod._muxes[resp.headers[mux_mod.MUX_ID_HEADER]]
        await mux_mod.attach(mux.mux_id, mux_mod.AttachBody(attach_id="1", conversation_id="conv-a"))
        await asyncio.sleep(0.1)
        assert mux.lanes["1"][1].qsize() == mux_mod.LANE_FRAMES   # full, and no more
        # Reading drains it all, in order.
        got = []
        async for chunk in resp.body_iterator:
            for part in chunk.split("\n\n"):
                if part.startswith("data: "):
                    env = json.loads(part[6:])
                    if env.get("end"):
                        break
                    got.append(env["f"])
            else:
                continue
            break
        assert got == frames
        await resp.body_iterator.aclose()
        assert mux_mod.open_count() == 0

    @pytest.mark.asyncio
    async def test_idle_mux_sends_keepalives(self, monkeypatch):
        monkeypatch.setattr(mux_mod, "KEEPALIVE_SECONDS", 0.05)
        c = await Client().open()
        await c.until(lambda: c.keepalives >= 2)
        assert c.frames == {}
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_a_mux_never_read_is_pruned(self, monkeypatch):
        monkeypatch.setattr(mux_mod, "UNSTARTED_TTL_SECONDS", 0.0)
        await mux_mod.open_mux()                     # body never iterated
        assert mux_mod.open_count() == 1
        await asyncio.sleep(0.01)
        c = await Client().open()                    # the next open prunes it
        assert mux_mod.open_count() == 1
        assert c.mux_id in mux_mod._muxes
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_a_started_mux_is_not_pruned(self, monkeypatch):
        monkeypatch.setattr(mux_mod, "UNSTARTED_TTL_SECONDS", 0.0)
        c1 = await Client().open()
        await asyncio.sleep(0.01)
        c2 = await Client().open()
        assert mux_mod.open_count() == 2
        await c1.disconnect()
        await c2.disconnect()

    @pytest.mark.asyncio
    async def test_a_failing_turn_ends_its_attach_and_leaves_the_others(self, monkeypatch):
        gate = asyncio.Event()
        await relay.start_turn("ok", gen_from([content("x"), END], gate, 1))
        await relay.start_turn("bad", gen_from([END]))
        real = relay.subscribe

        def flaky(cid):
            if cid != "bad":
                return real(cid)

            async def boom():
                yield content("one")
                raise RuntimeError("kaput-4471")
            return boom()

        monkeypatch.setattr(relay, "subscribe", flaky)
        c = await Client().open()
        await c.attach("b", "bad")
        await c.attach("o", "ok")
        await c.until(lambda: "b" in c.ended)
        assert c.ended["b"]["error"] == "kaput-4471"
        assert c.frames["b"] == [content("one")]
        gate.set()
        await c.until(lambda: "o" in c.ended)
        assert "error" not in c.ended["o"]
        await c.disconnect()


# ── handoff: a stream that already exists moves onto the mux ───────────────
#
# Stage 2 (2026-11-22).  A turn sent from the tab, or attached while its
# conversation was on screen, keeps a connection of its own after the user
# switches away; six of those starve the browser exactly as before the mux.
# A handoff attach takes over from such a stream: no replay, and a marker
# is put into the streams already subscribed at the instant the mux
# subscribes.  Old stream up to the marker + mux from there = every frame
# exactly once.

def _split_at_marker(frames, token):
    marker = relay.handoff_marker(token)
    assert frames.count(marker) == 1, frames
    at = frames.index(marker)
    return frames[:at], frames[at + 1:]


class TestHandoff:
    @pytest.mark.asyncio
    async def test_old_stream_to_the_marker_plus_mux_is_every_frame_once(self):
        gate = asyncio.Event()
        frames = [sse({"type": "t", "i": i}) for i in range(12)] + [END]
        await relay.start_turn("conv-a", gen_from(frames, gate, 5))
        old = asyncio.create_task(direct("conv-a"))        # the dedicated stream
        await asyncio.sleep(0.02)
        c = await Client().open()
        resp = await c.attach_handoff("m", "conv-a", "tok1")
        assert resp.status_code == 200
        gate.set()
        await c.until(lambda: "m" in c.ended)
        before, after = _split_at_marker(await old, "tok1")
        assert before == frames[:5]                        # what had been sent
        assert c.frames.get("m", []) == frames[5:]         # no replay, no gap
        assert after == frames[5:]                         # the old stream is still whole
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_marker_is_not_recorded_for_later_subscribers(self):
        gate = asyncio.Event()
        frames = [content("a"), content("b"), END]
        await relay.start_turn("conv-a", gen_from(frames, gate, 1))
        await asyncio.sleep(0.02)
        c = await Client().open()
        await c.attach_handoff("m", "conv-a", "tok2")
        gate.set()
        await c.until(lambda: "m" in c.ended)
        assert relay.handoff_marker("tok2") not in await direct("conv-a")
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_handoff_keeps_the_turn_watched_when_the_old_stream_leaves(self):
        gate = asyncio.Event()
        await relay.start_turn("conv-a", gen_from([content("x"), END], gate, 1))
        turn = relay._turns["conv-a"]
        old = asyncio.create_task(direct("conv-a"))
        await asyncio.sleep(0.02)
        c = await Client().open()
        await c.attach_handoff("m", "conv-a", "tok3")
        await c.until(lambda: len(turn.subscribers) == 2)
        old.cancel()
        await asyncio.gather(old, return_exceptions=True)
        assert len(turn.subscribers) == 1 and turn.grace_task is None
        assert not turn.task.done()
        gate.set()
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_handoff_to_a_finished_turn_sends_nothing(self):
        await relay.start_turn("conv-a", gen_from([content("x"), END]))
        await asyncio.sleep(0.05)
        assert relay._turns["conv-a"].done
        c = await Client().open()
        assert (await c.attach_handoff("m", "conv-a", "tok4")).status_code == 200
        await c.until(lambda: "m" in c.ended)
        assert c.frames.get("m", []) == []                 # the old stream has it all
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_plain_attach_still_replays(self):
        """Positive control for 'no replay': the default is unchanged."""
        await relay.start_turn("conv-a", gen_from([content("x"), END]))
        await asyncio.sleep(0.05)
        c = await Client().open()
        await c.attach("p", "conv-a")
        await c.until(lambda: "p" in c.ended)
        assert c.frames["p"] == [content("x"), END]
        await c.disconnect()

    @pytest.mark.asyncio
    async def test_the_open_response_says_handoff_is_supported(self):
        resp = await mux_mod.open_mux()
        assert resp.headers[mux_mod.MUX_HANDOFF_HEADER] == "1"
        await resp.body_iterator.aclose()

    def test_token_is_restricted_to_what_cannot_break_a_frame(self):
        import pydantic
        for bad in ("a b", "a\n\nb", "A", "x" * 33, ""):
            with pytest.raises(pydantic.ValidationError):
                mux_mod.AttachBody(attach_id="1", conversation_id="c", handoff=bad)
        assert mux_mod.AttachBody(attach_id="1", conversation_id="c", handoff="ab12").handoff == "ab12"
        assert relay.handoff_marker("ab12") == ": ziya-handoff ab12\n\n"
