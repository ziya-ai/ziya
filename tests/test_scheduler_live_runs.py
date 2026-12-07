"""The scheduler's concurrency gate (fourth stall report of 2026-12-06).

The event loop was in _concurrency_gate -> TaskRunStorage.list(card_id=...),
which decrypts and validates every run of the project (527 MB in one) to
learn whether one card has a live run, and repeats that on every tick a
deferred slot stays due.
"""
import asyncio
import threading
from types import SimpleNamespace

from app.agents import task_scheduler as ts
from app.models.task_run import TaskRunCreate
from app.storage import task_runs as tr
from app.storage.task_runs import TaskRunStorage


def test_live_runs_builds_only_live_runs_of_the_card_and_rereads_only_changes(tmp_path, monkeypatch):
    s = TaskRunStorage(tmp_path)
    live = s.create(TaskRunCreate(card_id="c1"))
    s.update_status(live.id, "running")
    other = s.create(TaskRunCreate(card_id="c2"))
    s.update_status(other.id, "running")
    for _ in range(3):
        done = s.create(TaskRunCreate(card_id="c1"))
        s.update_status(done.id, "running")
        s.update_status(done.id, "done")

    reads, built = [], []
    real_read, real_run = TaskRunStorage._read_json, tr.TaskRun
    monkeypatch.setattr(TaskRunStorage, "_read_json",
                        lambda self, p: (reads.append(p.name), real_read(self, p))[1])
    monkeypatch.setattr(tr, "TaskRun", lambda **kw: (built.append(kw["id"]), real_run(**kw))[1])

    assert [r.id for r in s.live_runs(card_id="c1")] == [live.id]
    assert built == [live.id]                          # finished and other-card runs not built
    assert len(reads) == 5                              # control: the first pass reads every file
    reads.clear()
    assert [r.id for r in s.live_runs(card_id="c1")] == [live.id]
    assert reads == [f"{live.id}.json"]                 # only the run it builds is read again

    monkeypatch.setattr(TaskRunStorage, "_read_json", real_read)
    s.update_status(live.id, "done")                    # a change is seen
    assert s.live_runs(card_id="c1") == []
    assert [r.id for r in s.live_runs()] == [other.id]


def test_the_gate_runs_off_the_event_loop(monkeypatch):
    where = {}

    def gate(target, rec, now_ms):
        where["thread"] = threading.current_thread()
        rec["gated"] = True
        return False

    written = []
    monkeypatch.setattr(ts, "_concurrency_gate", gate)
    monkeypatch.setattr(ts, "_read_state", lambda pid: {"c": {"next_fire_at": 1, "fires_so_far": 1}})
    monkeypatch.setattr(ts, "_write_state", lambda pid, state: written.append(state))

    async def no_held(*_a, **_k):
        return None

    monkeypatch.setattr(ts, "_held_fire_to_continue", no_held)
    target = SimpleNamespace(project_id="p", card_id="c", card_name="n",
                             block=SimpleNamespace(id="b", schedule_max_runs=None,
                                                   schedule_catch_up=True))

    async def main():
        await ts._tick_card(target, 10_000)
        return threading.current_thread()

    loop_thread = asyncio.run(main())
    assert where["thread"] is not loop_thread
    assert written and written[0]["c"]["gated"] is True  # the gate's decision was saved
