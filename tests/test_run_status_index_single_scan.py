"""Concurrent polls of the run status index make one scan.

Stall reports of 2026-12-20 (19:08, 02:34, 03:09): four to seven AnyIO
worker threads were each inside ``get_run_status_index -> cache.get ->
read_run_file`` at once, every one re-reading and decoding the run records
that had changed since the last scan.  Each open window polls the index, and
during a live run a record changes every few seconds, so the polls that
arrive together all find the same files stale.  In the 19:08 report those
four threads used 0.7 s of CPU each in four seconds while the event loop
waited for the GIL.
"""
import json
import threading
import time

import pytest

from app.utils.run_status_index import RunStatusIndexCache, cache_for, clear_all_caches

POLLS = 6
FILES = 4


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_all_caches()
    yield
    clear_all_caches()


@pytest.fixture
def runs_dir(tmp_path):
    d = tmp_path / "task_runs"
    d.mkdir()
    return d


def _write(d, run_id, status, conv="c1"):
    """Temp file then rename, as ``BaseStorage._write_json`` writes."""
    tmp = d / f"{run_id}.tmp"
    tmp.write_text(json.dumps({"id": run_id, "status": status,
                               "source_conversation_id": conv,
                               "root_run_id": run_id, "attempt": 1}))
    tmp.replace(d / f"{run_id}.json")


class _SlowReader:
    """A read_one that takes as long as decrypting a large record does."""

    def __init__(self, hold=0.05):
        self.hold = hold
        self.paths = []
        self.concurrent = 0
        self.max_concurrent = 0
        self._lock = threading.Lock()

    def __call__(self, path):
        with self._lock:
            self.paths.append(path)
            self.concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self.concurrent)
        time.sleep(self.hold)
        with self._lock:
            self.concurrent -= 1
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)


def _poll_together(cache, reader, n=POLLS):
    results = [None] * n
    gate = threading.Barrier(n)

    def poll(i):
        gate.wait(5)
        results[i] = cache.get(reader)

    threads = [threading.Thread(target=poll, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    return results


def test_polls_that_arrive_together_read_each_file_once(runs_dir):
    for i in range(FILES):
        _write(runs_dir, f"r{i}", "running")
    cache = RunStatusIndexCache(str(runs_dir))
    reader = _SlowReader()
    results = _poll_together(cache, reader)
    assert results == [{"c1": {"running": FILES}}] * POLLS      # every poll got the index
    assert len(reader.paths) == FILES                           # from one read of each file
    assert reader.max_concurrent == 1
    assert cache.scans == 1


def test_a_record_that_changes_is_read_once_by_the_polls_that_follow(runs_dir):
    for i in range(FILES):
        _write(runs_dir, f"r{i}", "running")
    cache = cache_for(str(runs_dir))
    cache.get(_SlowReader(0))
    _write(runs_dir, "r1", "done")                              # a run finished
    reader = _SlowReader()
    results = _poll_together(cache, reader)
    assert results == [{"c1": {"running": FILES - 1, "done": 1}}] * POLLS
    assert [p.rsplit("/", 1)[-1] for p in reader.paths] == ["r1.json"]


def test_a_poll_after_the_scan_still_sees_later_changes(runs_dir):
    """The lock shares a scan in progress; it does not freeze the index."""
    _write(runs_dir, "r0", "running")
    cache = RunStatusIndexCache(str(runs_dir))
    reader = _SlowReader(0)
    assert cache.get(reader) == {"c1": {"running": 1}}
    _write(runs_dir, "r1", "held")
    assert cache.get(reader) == {"c1": {"running": 1, "held": 1}}
    assert cache.get(reader) == {"c1": {"running": 1, "held": 1}}
    assert len(reader.paths) == 2                               # the third poll read nothing


def test_a_reader_that_raises_releases_the_lock(runs_dir):
    _write(runs_dir, "r0", "running")
    cache = RunStatusIndexCache(str(runs_dir))

    def boom(path):
        raise OSError("unreadable")

    assert cache.get(boom) == {}                                # one bad file is skipped
    done = []
    t = threading.Thread(target=lambda: done.append(cache.get(_SlowReader(0))))
    t.start()
    t.join(5)
    assert done, "a second poll never got the lock"
