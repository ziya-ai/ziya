"""Per-block operator controls on a live task run (pause / skip / bypass).

Covers the store (app/utils/block_controls.py) and, end to end through
``execute_block``, what each control does to the block it names, to the
blocks beneath it, and -- the point of the feature -- what it does NOT do
to the rest of the run.

``execute_task_block`` is stubbed; everything else is the real executor
against a real ``TaskRunStorage`` in a temp directory.
"""

import asyncio

import pytest

from app.agents import block_executor as bx
from app.agents.block_executor import (
    BlockExecutionCancelled, ExecutionContext, execute_block,
)
from app.models.task_card import Artifact, Block
from app.models.task_run import TaskRunBlockState, TaskRunCreate
from app.storage.task_runs import TaskRunStorage
from app.utils import block_controls as bc


def _task(id: str) -> Block:
    return Block(block_type="task", id=id, name=id, instructions="do it")


def _group(id: str, body, **kw) -> Block:
    return Block(block_type="group", id=id, name=id, body=body, **kw)


def _parallel(id: str, body) -> Block:
    return Block(block_type="parallel", id=id, name=id, body=body)


def _ids(block: Block):
    yield block
    for child in (block.body or []):
        yield from _ids(child)


@pytest.fixture
def storage(tmp_path):
    return TaskRunStorage(tmp_path)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(bx, "BLOCK_CONTROL_POLL_SECS", 0.02)
    monkeypatch.setattr(bx, "HARD_CANCEL_GRACE_SECS", 0.5)

    async def _no_preflight(_block_id):
        return None
    monkeypatch.setattr(bx, "_lane_preflight", _no_preflight)


class Harness:
    """A run, its context, and a stub Task executor that records what ran
    and can hold named tasks open until released."""

    def __init__(self, storage: TaskRunStorage, root: Block, monkeypatch):
        self.storage = storage
        self.root = root
        self.run = storage.create(TaskRunCreate(card_id="card"))
        for b in _ids(root):
            storage.set_block_state(self.run.id, TaskRunBlockState(
                block_id=b.id, block_type=b.block_type))
        self.ctx = ExecutionContext(run_id=self.run.id, storage=storage)
        self.started = []          # task ids, in start order
        self.finished = []         # task ids that returned normally
        self.interrupted = []      # task ids cancelled mid-flight
        self.gates = {}            # task id -> Event it waits on
        self.entered = {}          # task id -> Event set when it starts
        monkeypatch.setattr(bx, "execute_task_block", self._stub)

    def hold(self, task_id: str) -> None:
        self.gates[task_id] = asyncio.Event()
        self.entered[task_id] = asyncio.Event()

    async def _stub(self, block, **_kw):
        self.started.append(block.id)
        if block.id in self.entered:
            self.entered[block.id].set()
        gate = self.gates.get(block.id)
        if gate is not None:
            try:
                await gate.wait()
            except asyncio.CancelledError:
                self.interrupted.append(block.id)
                raise
        self.finished.append(block.id)
        return Artifact(summary=f"{block.id} ok", tokens=1, duration_ms=1)

    def set(self, block_id: str, action: str):
        return bc.set_control(self.storage.runs_dir, self.run.id, block_id, action)

    def clear(self, block_id: str):
        return bc.clear_control(self.storage.runs_dir, self.run.id, block_id)

    def controls(self):
        return bc.read_controls(self.storage.runs_dir, self.run.id)

    def status(self, block_id: str) -> str:
        return self.storage.get(self.run.id).block_states[block_id].status

    async def run_root(self) -> Artifact:
        return await execute_block(self.root, self.ctx)


async def _until(predicate, timeout: float = 3.0) -> None:
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while not predicate():
        assert loop.time() < end, "condition not reached"
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------- store

class TestStore:
    def test_set_read_clear(self, tmp_path):
        out = bc.set_control(tmp_path, "r1", "b", "pause")
        assert out["b"]["action"] == "pause" and out["b"]["holding"] is False
        assert bc.read_controls(tmp_path, "r1")["b"]["action"] == "pause"
        assert bc.read_controls(tmp_path, "other") == {}
        assert bc.clear_control(tmp_path, "r1", "b") == {}
        assert bc.read_controls(tmp_path, "r1") == {}

    def test_unknown_action_refused(self, tmp_path):
        with pytest.raises(ValueError):
            bc.set_control(tmp_path, "r1", "b", "explode")
        assert bc.read_controls(tmp_path, "r1") == {}

    def test_conditional_clear_keeps_a_newer_request(self, tmp_path):
        first = bc.set_control(tmp_path, "r1", "b", "skip")["b"]["requested_at"]
        bc.clear_control(tmp_path, "r1", "b", only_requested_at=first - 1)
        assert "b" in bc.read_controls(tmp_path, "r1")
        bc.clear_control(tmp_path, "r1", "b", only_requested_at=first)
        assert bc.read_controls(tmp_path, "r1") == {}

    def test_mark_holding_only_touches_a_pause(self, tmp_path):
        bc.set_control(tmp_path, "r1", "p", "pause")
        bc.set_control(tmp_path, "r1", "s", "bypass")
        bc.mark_holding(tmp_path, "r1", "p", True)
        bc.mark_holding(tmp_path, "r1", "s", True)
        bc.mark_holding(tmp_path, "r1", "absent", True)
        got = bc.read_controls(tmp_path, "r1")
        assert got["p"]["holding"] is True
        assert got["s"]["holding"] is False
        assert "absent" not in got

    def test_reader_sees_later_writes(self, tmp_path):
        reader = bc.ControlReader(tmp_path, "r1")
        assert reader.get() == {}
        bc.set_control(tmp_path, "r1", "b", "bypass")
        reader.invalidate()
        assert reader.get()["b"]["action"] == "bypass"
        bc.clear_control(tmp_path, "r1", "b")
        reader.invalidate()
        assert reader.get() == {}


# ------------------------------------------------------------- executor

class TestNoControls:
    async def test_everything_runs(self, storage, monkeypatch):
        """Baseline for every 'did not run' assertion below."""
        h = Harness(storage, _group("g", [_task("a"), _task("b"), _task("c")]),
                    monkeypatch)
        out = await h.run_root()
        assert h.finished == ["a", "b", "c"]
        assert not out.failed
        assert [h.status(i) for i in "abc"] == ["done"] * 3


class TestSkipQueued:
    @pytest.mark.parametrize("action", ["skip", "bypass"])
    async def test_queued_block_is_passed_over(self, storage, monkeypatch, action):
        h = Harness(
            storage,
            _group("g", [_task("a"), _task("b"), _task("c")], on_failure="stop"),
            monkeypatch)
        h.set("b", action)
        out = await h.run_root()
        # b never ran; the blocks either side of it did, and on_failure=stop
        # did not halt the sequence at the skipped block.
        assert h.started == ["a", "c"]
        assert h.status("b") == "skipped"
        assert h.status("a") == "done" and h.status("c") == "done"
        assert not out.failed
        assert any("skipped by operator" in d for d in out.decisions)
        skipped = storage.get(h.run.id).block_states["b"].artifact
        assert skipped.summary == bc.OPERATOR_SKIP_SUMMARY and not skipped.failed
        # One-shot is consumed; standing bypass stays until cleared.
        assert ("b" in h.controls()) == (action == "bypass")

    async def test_container_takes_its_children_with_it(self, storage, monkeypatch):
        root = _group("g", [
            _task("a"),
            _group("inner", [_task("x"), _parallel("p", [_task("y"), _task("z")])]),
            _task("c"),
        ])
        h = Harness(storage, root, monkeypatch)
        h.set("inner", "skip")
        await h.run_root()
        assert h.started == ["a", "c"]
        for bid in ("inner", "x", "p", "y", "z"):
            assert h.status(bid) == "skipped", bid


class TestSkipInFlight:
    async def test_running_task_is_interrupted_and_run_continues(
            self, storage, monkeypatch):
        h = Harness(storage, _group("g", [_task("a"), _task("b"), _task("c")]),
                    monkeypatch)
        h.hold("b")
        runner = asyncio.ensure_future(h.run_root())
        await h.entered["b"].wait()
        assert h.status("b") == "running"
        h.set("b", "skip")
        out = await asyncio.wait_for(runner, 5)
        assert h.interrupted == ["b"]
        assert h.finished == ["a", "c"]
        assert h.status("b") == "skipped" and h.status("c") == "done"
        assert not out.failed
        assert h.controls() == {}

    async def test_running_container_stops_every_lane_beneath_it(
            self, storage, monkeypatch):
        root = _group("g", [
            _group("inner", [_parallel("p", [_task("y"), _task("z")]), _task("after")]),
            _task("c"),
        ])
        h = Harness(storage, root, monkeypatch)
        h.hold("y")
        h.hold("z")
        runner = asyncio.ensure_future(h.run_root())
        await h.entered["y"].wait()
        await h.entered["z"].wait()
        h.set("inner", "skip")
        out = await asyncio.wait_for(runner, 5)
        assert sorted(h.interrupted) == ["y", "z"]
        # Nothing else inside the skipped subtree started; the sibling did.
        assert "after" not in h.started
        assert h.finished == ["c"]
        assert h.status("inner") == "skipped" and h.status("c") == "done"
        assert not out.failed

    async def test_one_parallel_lane_skipped_the_other_finishes(
            self, storage, monkeypatch):
        h = Harness(storage, _parallel("p", [_task("y"), _task("z")]), monkeypatch)
        h.hold("y")
        h.hold("z")
        runner = asyncio.ensure_future(h.run_root())
        await h.entered["y"].wait()
        await h.entered["z"].wait()
        h.set("y", "skip")
        await _until(lambda: h.interrupted == ["y"])
        assert not runner.done()            # z is still working
        h.gates["z"].set()
        out = await asyncio.wait_for(runner, 5)
        assert h.finished == ["z"]
        assert h.status("y") == "skipped" and h.status("z") == "done"
        assert not out.failed


class TestPause:
    async def test_paused_lane_holds_while_the_other_runs(
            self, storage, monkeypatch):
        root = _group("g", [_parallel("p", [_task("y"), _task("z")]), _task("c")])
        h = Harness(storage, root, monkeypatch)
        h.set("z", "pause")
        runner = asyncio.ensure_future(h.run_root())
        await _until(lambda: h.controls().get("z", {}).get("holding") is True)
        await _until(lambda: h.finished == ["y"])
        # The held lane did not start, the parallel is still open, and the
        # run as a whole is not paused.
        assert h.started == ["y"]
        assert not runner.done()
        assert h.status("z") == "queued" and h.status("p") == "running"
        assert storage.get(h.run.id).status != "paused"
        h.clear("z")
        out = await asyncio.wait_for(runner, 5)
        assert h.finished == ["y", "z", "c"]
        assert not out.failed and h.status("z") == "done"

    async def test_pause_on_a_container_holds_at_its_next_boundary(
            self, storage, monkeypatch):
        root = _group("g", [_group("inner", [_task("x1"), _task("x2")]), _task("c")])
        h = Harness(storage, root, monkeypatch)
        h.hold("x1")
        runner = asyncio.ensure_future(h.run_root())
        await h.entered["x1"].wait()
        h.set("inner", "pause")
        h.gates["x1"].set()                 # the in-flight task completes
        await _until(lambda: h.controls().get("inner", {}).get("holding") is True)
        assert h.finished == ["x1"] and "x2" not in h.started
        h.clear("inner")
        await asyncio.wait_for(runner, 5)
        assert h.finished == ["x1", "x2", "c"]

    async def test_held_block_can_then_be_skipped(self, storage, monkeypatch):
        h = Harness(storage, _group("g", [_task("a"), _task("b"), _task("c")]),
                    monkeypatch)
        h.set("b", "pause")
        runner = asyncio.ensure_future(h.run_root())
        await _until(lambda: h.controls().get("b", {}).get("holding") is True)
        h.set("b", "skip")                  # replaces the pause
        await asyncio.wait_for(runner, 5)
        assert h.started == ["a", "c"] and h.status("b") == "skipped"

    async def test_cancel_wins_over_a_block_pause(self, storage, monkeypatch):
        h = Harness(storage, _group("g", [_task("a"), _task("b")]), monkeypatch)
        h.set("b", "pause")
        runner = asyncio.ensure_future(h.run_root())
        await _until(lambda: h.controls().get("b", {}).get("holding") is True)
        storage.request_cancel(h.run.id)
        with pytest.raises(BlockExecutionCancelled) as exc:
            await asyncio.wait_for(runner, 5)
        assert not isinstance(exc.value, bx.BlockSkipped)
        assert h.started == ["a"]


class TestLoopBody:
    def _loop(self):
        return Block(block_type="repeat", id="loop", name="loop",
                     repeat_mode="count", repeat_count=3, body=[_task("t")])

    async def test_baseline_runs_every_iteration(self, storage, monkeypatch):
        h = Harness(storage, self._loop(), monkeypatch)
        await h.run_root()
        assert h.started == ["t", "t", "t"]

    async def test_skip_is_one_shot(self, storage, monkeypatch):
        h = Harness(storage, self._loop(), monkeypatch)
        h.set("t", "skip")
        out = await h.run_root()
        assert h.started == ["t", "t"]      # first execution skipped only
        assert not out.failed and h.controls() == {}

    async def test_bypass_is_standing(self, storage, monkeypatch):
        h = Harness(storage, self._loop(), monkeypatch)
        h.set("t", "bypass")
        out = await h.run_root()
        assert h.started == []
        assert not out.failed and "t" in h.controls()

    async def test_skip_of_the_loop_ends_it_mid_flight(self, storage, monkeypatch):
        root = _group("g", [self._loop(), _task("c")])
        h = Harness(storage, root, monkeypatch)
        h.hold("t")
        runner = asyncio.ensure_future(h.run_root())
        await h.entered["t"].wait()
        h.set("loop", "skip")
        out = await asyncio.wait_for(runner, 5)
        assert h.started == ["t", "c"]      # no second iteration
        assert h.status("loop") == "skipped" and not out.failed


class TestInertWithoutARunDirectory:
    async def test_context_without_storage_runs_normally(self, monkeypatch):
        async def _stub(block, **_kw):
            return Artifact(summary="ok")
        monkeypatch.setattr(bx, "execute_task_block", _stub)
        out = await execute_block(
            _group("g", [_task("a"), _task("b")]), ExecutionContext(run_id="r"))
        assert out.summary == "ok"


# ----------------------------------------------------------- shared stat

class TestSharedStat:
    """Every lane with a Task in flight polls a reader on the event loop
    (stall reports of 2026-12-23: the loop was in ControlReader.get in six
    of 49)."""

    def _count_stats(self, monkeypatch, tmp_path):
        target, calls, real = str(bc.controls_path(tmp_path, "r1")), [], bc.os.stat

        def stat(path, *a, **k):
            if str(path) == target:
                calls.append(path)
            return real(path, *a, **k)

        monkeypatch.setattr(bc.os, "stat", stat)
        return calls

    def test_readers_of_one_run_share_a_stat(self, tmp_path, monkeypatch):
        bc.set_control(tmp_path, "r1", "b", "pause")
        calls = self._count_stats(monkeypatch, tmp_path)
        readers = [bc.ControlReader(tmp_path, "r1") for _ in range(5)]
        for _ in range(3):
            for reader in readers:
                assert reader.get()["b"]["action"] == "pause"
        assert len(calls) == 1

    def test_a_control_set_in_this_process_is_seen_at_the_next_poll(
            self, tmp_path, monkeypatch):
        reader = bc.ControlReader(tmp_path, "r1")
        assert reader.get() == {}
        calls = self._count_stats(monkeypatch, tmp_path)
        assert reader.get() == {} and calls == []        # the window is open
        bc.set_control(tmp_path, "r1", "b", "skip")
        assert reader.get()["b"]["action"] == "skip"
        bc.clear_control(tmp_path, "r1", "b")
        assert reader.get() == {}

    def test_a_control_written_by_another_process_is_seen_after_the_window(
            self, tmp_path, monkeypatch):
        import json
        reader = bc.ControlReader(tmp_path, "r1")
        bc.set_control(tmp_path, "r1", "a", "pause")
        assert set(reader.get()) == {"a"}
        # Written without going through this process's set_control.
        bc.controls_path(tmp_path, "r1").write_text(json.dumps({
            "a": {"action": "pause"}, "b": {"action": "bypass"}}))
        assert set(reader.get()) == {"a"}
        monkeypatch.setattr(bc, "STAT_SHARE_SECS", 0.0)
        assert set(reader.get()) == {"a", "b"}
