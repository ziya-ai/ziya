"""Run-record writes are serialised per run, across storage instances.

Every TaskRunStorage mutator reads the whole record, changes a field and
rewrites the file.  The executor does this on the event loop while the
pause / resume / step / ask endpoints do it on worker threads, each with
its own TaskRunStorage instance.  Without a shared lock the second writer
overwrites the first: a pause that landed during an iteration-summary
write was silently lost.
"""
from __future__ import annotations

import inspect
import threading
import time

from app.models.task_run import IterationSummary, TaskRunCreate, TaskRunBlockState
from app.storage.task_runs import TaskRunStorage


def _run_with_block(tmp_path):
    st = TaskRunStorage(tmp_path)
    run = st.create(TaskRunCreate(card_id="card"))
    st.update_status(run.id, "running")
    st.set_block_state(run.id, TaskRunBlockState(
        block_id="loop", block_type="repeat", status="running"))
    return run.id


def test_pause_during_iteration_write_is_not_lost(tmp_path):
    run_id = _run_with_block(tmp_path)
    executor = TaskRunStorage(tmp_path)     # separate instances, as in the app
    endpoint = TaskRunStorage(tmp_path)
    read_done = threading.Event()
    real_get = executor.get

    def slow_get(rid):
        # Read, then dwell, so the pause request arrives mid read-modify-write.
        run = real_get(rid)
        read_done.set()
        time.sleep(0.3)
        return run

    executor.get = slow_get
    writer = threading.Thread(target=executor.append_iteration_summary, args=(
        run_id, "loop", IterationSummary(index=0, status="passed")))
    writer.start()
    assert read_done.wait(5)
    pauser = threading.Thread(target=endpoint.request_pause, args=(run_id,))
    pauser.start()
    writer.join(5)
    pauser.join(5)
    assert not writer.is_alive() and not pauser.is_alive()

    final = TaskRunStorage(tmp_path).get(run_id)
    # Both writes landed: the summary (the slow writer ran) and the pause.
    assert [s.index for s in final.block_states["loop"].iteration_summaries] == [0]
    assert final.pause_requested is True


def test_lock_is_shared_across_instances_and_reentrant(tmp_path):
    run_id = _run_with_block(tmp_path)
    a, b = TaskRunStorage(tmp_path), TaskRunStorage(tmp_path)
    assert a.run_lock(run_id) is b.run_lock(run_id)
    assert a.run_lock(run_id) is not a.run_lock("other-run")

    # mark_aborted calls mark_held while holding the lock; it must not
    # deadlock, and the hold must be written.
    done = threading.Thread(target=a.mark_aborted, args=(run_id,))
    done.start()
    done.join(5)
    assert not done.is_alive(), "mark_aborted deadlocked on the run lock"
    final = b.get(run_id)
    assert final.status == "held" and final.held_reason == "user_abort"


def test_an_outside_holder_blocks_mutators(tmp_path):
    run_id = _run_with_block(tmp_path)
    st = TaskRunStorage(tmp_path)
    finished = threading.Event()
    with st.run_lock(run_id):
        t = threading.Thread(target=lambda: (st.request_pause(run_id), finished.set()))
        t.start()
        assert not finished.wait(0.2), "mutator ran while the lock was held"
    assert finished.wait(5)
    assert st.get(run_id).pause_requested is True


def test_every_run_mutator_holds_the_run_lock():
    """A new method that rewrites an existing run file without the lock
    reopens the lost-update race.  ``create`` writes a new id and
    ``reconcile_stale_runs`` runs at startup before any executor."""
    exempt = {"create", "reconcile_stale_runs"}
    rewriting, unlocked = [], []
    for name, fn in vars(TaskRunStorage).items():
        if name in exempt or not callable(fn):
            continue
        src = inspect.getsource(inspect.unwrap(fn))
        if "_write_json(self._run_file(run_id)" in src:
            rewriting.append(name)
            if not hasattr(fn, "__wrapped__"):
                unlocked.append(name)
    assert "append_iteration_summary" in rewriting and "request_pause" in rewriting
    assert unlocked == []
