"""A run's ordinal ("run #3") is found without listing the project's runs.

Stall report of 2026-12-07: GET /api/usage/conversation was three children
deep in _run_facts -> TaskRunStorage.list(), which decrypts and validates
every run of the project, once per run of every conversation in the tree.
"""
import pytest

from app.models.task_run import TaskRunCreate
from app.storage.task_runs import TaskRunStorage
from app.utils import conversation_cost as cc


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(cc, "_run_heads", {})
    monkeypatch.setattr(cc, "_card_roots", {})
    return TaskRunStorage(tmp_path)


def _expected(storage, card_id):
    """The ordinals the replaced code gave: launches in (created_at, id) order."""
    roots = []
    for r in sorted(storage.list(card_id=card_id), key=lambda r: (r.created_at, r.id)):
        root = r.root_run_id or r.id
        if root not in roots:
            roots.append(root)
    return {root: n + 1 for n, root in enumerate(roots)}


def test_ordinals_match_the_listing_and_do_not_use_it(storage, tmp_path, monkeypatch):
    c1 = [storage.create(TaskRunCreate(card_id="c1")) for _ in range(3)]
    c2 = [storage.create(TaskRunCreate(card_id="c2")) for _ in range(2)]
    want = {**_expected(storage, "c1"), **_expected(storage, "c2")}
    assert sorted(want[r.id] for r in c1) == [1, 2, 3]            # control
    monkeypatch.setattr(TaskRunStorage, "list",
                        lambda *a, **k: pytest.fail("listed every run of the project"))
    for run in c1 + c2:
        assert cc._run_facts(tmp_path, run.id)["ordinal"] == want[run.id]


def test_run_records_are_read_once_and_a_new_run_is_seen(storage, tmp_path, monkeypatch):
    runs = [storage.create(TaskRunCreate(card_id="c1")) for _ in range(4)]
    cc._run_facts(tmp_path, runs[0].id)                           # fills the cache
    reads, real = [], TaskRunStorage._read_json
    monkeypatch.setattr(TaskRunStorage, "_read_json",
                        lambda self, p: (reads.append(p.name), real(self, p))[1])
    for run in runs:
        assert cc._run_facts(tmp_path, run.id)["ordinal"] is not None
    # Only each run's own record (storage.get), never the other three again.
    assert sorted(set(reads)) == sorted(f"{r.id}.json" for r in runs)
    assert len(reads) == len(runs)

    monkeypatch.setattr(TaskRunStorage, "_read_json", real)
    new = storage.create(TaskRunCreate(card_id="c1"))
    want = _expected(storage, "c1")
    assert len(want) == 5
    assert cc._run_facts(tmp_path, new.id)["ordinal"] == want[new.id]


def test_a_missing_run_has_no_ordinal(storage, tmp_path):
    storage.create(TaskRunCreate(card_id="c1"))
    facts = cc._run_facts(tmp_path, "no-such-run")
    assert facts.get("missing") is True and "ordinal" not in facts
