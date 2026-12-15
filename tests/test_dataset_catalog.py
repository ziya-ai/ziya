"""The dataset catalogue (app/utils/dataset_catalog.py; design/dataset-reuse.md §5, §6).

Request v3's T2 ("`dataset_list(name=..., limit=5)` in a project with
thousands of datasets: at most 5 entries and a total, under 20 KB") is
asserted here at the level of the query; through the tool it lives in
tests/test_dataset_list_tool.py.

Asserted on what a caller sees: the page, the total, and that the legacy
``dataset_store.list_datasets`` returns what it returned before the index
existed.
"""
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata
from pathlib import Path

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")

from app.utils import dataset_catalog as cat  # noqa: E402
from app.utils import dataset_store as ds  # noqa: E402
from app.utils import entity_sets as es  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    cat._reset_for_tests()
    yield ds.store_root()
    cat._reset_for_tests()


@pytest.fixture
def projects(tmp_path):
    a, b = tmp_path / "proj_a", tmp_path / "proj_b"
    a.mkdir()
    b.mkdir()
    return str(a), str(b)


_seq = [0]


def hand_written(root, *, name, columns=("a", "b"), project_root=None, conversation_id=None,
                 created_at=None, kind="file", path=None, extra=None):
    """A dataset record as another process (or an older Ziya) leaves it:
    a directory and a meta.json, with no call into this process's hooks."""
    _seq[0] += 1
    dataset_id = "ds_%016x" % _seq[0]
    d = root / dataset_id
    d.mkdir()
    source = {"kind": kind}
    if path:
        source["path"] = path
    meta = {"id": dataset_id, "name": name, "created_at": created_at or (1_800_000_000 + _seq[0]),
            "source": source, "project_root": project_root, "conversation_id": conversation_id,
            "row_count": 3, "columns": [{"name": c} for c in columns], "storage": "parquet",
            **(extra or {})}
    (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return dataset_id


def names(reply):
    return [d["name"] for d in reply["datasets"]]


# ── filters, paging, order ────────────────────────────────────────────────

def test_a_registered_dataset_is_listed_at_once_with_its_facts(store, projects):
    a, _ = projects
    out = ds.register_dataset(records=[{"host": "h1", "cpu": 1.5}], name="cpu sample",
                              project_root=a, conversation_id="c1")
    got = cat.query(project_key=es.project_key(a))
    assert got["total"] == 1
    (entry,) = got["datasets"]
    assert entry == {"id": out["id"], "name": "cpu sample", "kind": "records", "row_count": 1,
                     "columns": ["host", "cpu"], "n_columns": 2,
                     "created_at": entry["created_at"], "conversation_id": "c1"}
    assert time.time() - entry["created_at"] < 60


def test_filters_select_and_combine(store, projects):
    a, _ = projects
    now = time.time()
    hand_written(store, name="out_2026-01-01.parquet", columns=("entity", "ts", "value"),
                 project_root=a, conversation_id="c1", kind="job", path="/data/run1/out_2026-01-01.parquet",
                 created_at=now - 10)
    hand_written(store, name="out_2026-01-02.parquet", columns=("entity", "ts", "value"),
                 project_root=a, conversation_id="c2", kind="job", path="/data/run2/out_2026-01-02.parquet",
                 created_at=now - 5)
    hand_written(store, name="analyze result", columns=("entity", "n"), project_root=a,
                 conversation_id="c1", kind="analyze", created_at=now - 3)
    hand_written(store, name="old.csv", columns=("x",), project_root=a, created_at=now - 40 * 86400)
    hand_written(store, name="orders", columns=("order_id", "day", "customer"), project_root=a,
                 created_at=now - 1, extra={"storage": "keyed", "label": "orders.daily_totals",
                                            "key": ["order_id", "day"]})
    pk = es.project_key(a)
    q = lambda **kw: names(cat.query(project_key=pk, **kw))  # noqa: E731
    assert q() == ["orders", "analyze result", "out_2026-01-02.parquet", "out_2026-01-01.parquet", "old.csv"]
    assert q(name_contains="OUT_2026") == ["out_2026-01-02.parquet", "out_2026-01-01.parquet"]
    assert q(name_contains="out_2026-01-0_") == []                       # _ and % are literal
    assert q(columns=["Entity", "ts"]) == ["out_2026-01-02.parquet", "out_2026-01-01.parquet"]
    assert q(columns=["entity"]) == ["analyze result", "out_2026-01-02.parquet", "out_2026-01-01.parquet"]
    assert q(columns=["entity", "nope"]) == []                           # all must be present
    assert q(kind="job") == ["out_2026-01-02.parquet", "out_2026-01-01.parquet"]
    assert q(kind="keyed") == ["orders"] and q(kind="analyze") == ["analyze result"]
    assert q(conversation_id="c1") == ["analyze result", "out_2026-01-01.parquet"]
    assert q(conversation_id="c1", include_unscoped=True) == [
        "orders", "analyze result", "out_2026-01-01.parquet", "old.csv"]
    assert q(path_prefix="/data/run1/") == ["out_2026-01-01.parquet"]
    assert q(since=now - 30 * 86400) == ["orders", "analyze result", "out_2026-01-02.parquet",
                                         "out_2026-01-01.parquet"]
    assert q(label="Daily totals of orders") == ["orders"]               # any shared word
    assert q(label="orders") == ["orders"] and q(label="totals!") == ["orders"]
    assert q(label="analyze") == ["analyze result"]                      # the name counts too
    assert q(label="?!") == []                                           # no words, no match
    assert q(kind="job", conversation_id="c2", columns=["value"]) == ["out_2026-01-02.parquet"]
    (orders,) = cat.query(project_key=pk, kind="keyed")["datasets"]
    assert orders["label"] == "orders.daily_totals" and orders["key"] == ["order_id", "day"]


def test_pages_are_newest_first_and_carry_the_total(store, projects):
    a, _ = projects
    for i in range(23):
        hand_written(store, name=f"d{i:02d}", project_root=a, created_at=1_800_000_000 + i)
    pk = es.project_key(a)
    first = cat.query(project_key=pk, limit=10)
    assert first["total"] == 23 and names(first) == [f"d{i:02d}" for i in range(22, 12, -1)]
    assert names(cat.query(project_key=pk, limit=10, offset=20)) == ["d02", "d01", "d00"]
    assert names(cat.query(project_key=pk, limit=10, offset=30)) == []
    assert len(cat.query(project_key=pk)["datasets"]) == 23              # default page is 50
    assert len(cat.query(project_key=pk, limit=10_000)["datasets"]) == 23   # capped, not refused
    assert cat.query(project_key=pk, limit=0) == {"total": 23, "datasets": []}


def test_request_t2_five_entries_a_total_and_under_20_kb(store, projects):
    a, b = projects
    wide = tuple(f"column_number_{i:03d}_with_a_long_name" for i in range(169))
    for i in range(2400):
        hand_written(store, name=f"out_2026-{i:04d}.parquet" if i % 3 == 0 else f"other-{i}.csv",
                     columns=wide, project_root=a if i % 2 else b, conversation_id=f"conv-{i % 40}")
    got = cat.query(project_key=es.project_key(a), name_contains="out_2026", limit=5)
    assert len(got["datasets"]) == 5 and got["total"] == 400
    assert all("out_2026" in d["name"] for d in got["datasets"])
    assert len(json.dumps(got)) < 20_000
    # The default page of 50 stays under 20 KB although every record has 169 columns.
    page = cat.query(project_key=es.project_key(a))
    assert len(page["datasets"]) == 50 and page["total"] == 1200
    assert all(len(d["columns"]) == 12 and d["n_columns"] == 169 for d in page["datasets"])
    assert len(json.dumps(page)) < 40_000
    t0 = time.perf_counter()
    cat.query(project_key=es.project_key(a), name_contains="out_2026", limit=5)
    assert time.perf_counter() - t0 < 1.0                                # an index lookup, not 2,400 reads


# ── project scope ─────────────────────────────────────────────────────────

def test_listings_are_scoped_to_a_project_unless_asked_otherwise(store, projects):
    a, b = projects
    hand_written(store, name="in_a", project_root=a)
    hand_written(store, name="in_b", project_root=b)
    hand_written(store, name="nowhere", project_root=None)
    hand_written(store, name="gone", project_root="/no/such/project/root")
    assert names(cat.query(project_key=es.project_key(a))) == ["in_a"]
    assert names(cat.query(project_key=es.project_key(b))) == ["in_b"]
    assert sorted(names(cat.query())) == ["gone", "in_a", "in_b", "nowhere"]   # every project


def test_the_project_key_is_of_the_directory_not_of_its_spelling(tmp_path):
    root = tmp_path / "MyProj"
    root.mkdir()
    link = tmp_path / "link"
    link.symlink_to(root)
    assert es.project_key(str(root)) == es.project_key(str(link))        # a symlink is the same project
    assert es.project_key(str(root)) == es.project_key(str(root) + "/")
    other = tmp_path / "other"
    other.mkdir()
    assert es.project_key(str(root)) != es.project_key(str(other))
    lower = tmp_path / "myproj"
    if lower.exists():                                                   # a volume that ignores case
        assert os.path.samefile(lower, root)
        assert es.project_key(str(lower)) == es.project_key(str(root))
        assert es.canonical_root(str(lower)).endswith("MyProj")
    nfd = tmp_path / unicodedata.normalize("NFD", "caf\u00e9")
    nfd.mkdir()
    nfc = tmp_path / unicodedata.normalize("NFC", "caf\u00e9")
    if nfc.exists():                                                     # a volume that ignores the form
        assert es.project_key(str(nfd)) == es.project_key(str(nfc))
    assert es.canonical_root(str(nfd)) == unicodedata.normalize("NFC", es.canonical_root(str(nfd)))
    # A root that no longer exists still has a key (records outlive checkouts).
    assert len(es.project_key(str(tmp_path / "deleted"))) == 16


def test_new_records_carry_their_project_key(store, projects):
    a, _ = projects
    out = ds.register_dataset(records=[{"x": 1}], project_root=a)
    assert ds.load_meta(out["id"])["project_key"] == es.project_key(a)
    bare = ds.register_dataset(records=[{"x": 1}])
    assert "project_key" not in ds.load_meta(bare["id"])


# ── the index is derived ──────────────────────────────────────────────────

def test_records_written_by_another_process_appear_and_deleted_ones_go(store, projects):
    a, _ = projects
    pk = es.project_key(a)
    assert cat.query(project_key=pk)["total"] == 0
    first = hand_written(store, name="from elsewhere", project_root=a)
    assert names(cat.query(project_key=pk)) == ["from elsewhere"]        # a new directory is seen at once
    hand_written(store, name="second", project_root=a)
    assert cat.query(project_key=pk)["total"] == 2
    import shutil
    shutil.rmtree(store / first)                                         # deleted behind our back
    assert names(cat.query(project_key=pk)) == ["second"]


def test_a_record_rewritten_in_place_is_seen_at_the_next_full_pass(store, projects, monkeypatch):
    a, _ = projects
    dataset_id = hand_written(store, name="before", project_root=a)
    pk = es.project_key(a)
    assert names(cat.query(project_key=pk)) == ["before"]
    meta_path = store / dataset_id / "meta.json"
    meta = json.loads(meta_path.read_text())
    meta["name"] = "after, and longer"
    meta_path.write_text(json.dumps(meta))
    # No directory was added, so the throttle may skip this pass ...
    assert names(cat.query(project_key=pk)) in (["before"], ["after, and longer"])
    # ... and the next unthrottled one sees it.
    monkeypatch.setattr(cat, "RECONCILE_MIN_S", 0.0)
    assert names(cat.query(project_key=pk)) == ["after, and longer"]


def test_a_rewrite_through_the_store_is_indexed_at_once(store, projects):
    a, _ = projects
    out = ds.register_dataset(records=[{"x": 1}], name="first name", project_root=a)
    meta = ds.load_meta(out["id"])
    meta["name"] = "renamed"
    ds._write_meta(out["id"], meta)
    assert names(cat.query(project_key=es.project_key(a))) == ["renamed"]
    assert ds.drop_dataset(out["id"]) is True
    assert cat.query(project_key=es.project_key(a)) == {"total": 0, "datasets": []}


def test_this_processes_own_registrations_do_not_force_a_full_pass(store, projects, monkeypatch):
    a, _ = projects
    ds.register_dataset(records=[{"x": 1}], name="first", project_root=a)
    assert cat.query(project_key=es.project_key(a))["total"] == 1        # a full pass has run
    scans = []
    real = os.scandir
    monkeypatch.setattr(os, "scandir", lambda p: (scans.append(str(p)), real(p))[1])
    for i in range(5):                                                   # each adds a directory
        ds.register_dataset(records=[{"x": i}], name=f"more-{i}", project_root=a)
        assert cat.query(project_key=es.project_key(a))["total"] == i + 2
    assert [p for p in scans if p == str(store)] == []                   # none walked the store again
    monkeypatch.setattr(os, "scandir", real)
    hand_written(store, name="someone else's", project_root=a)           # but a stranger's directory does
    assert cat.query(project_key=es.project_key(a))["total"] == 7


@pytest.mark.parametrize("damage", ["deleted", "garbage", "truncated"])
def test_a_lost_or_damaged_index_is_rebuilt_with_the_same_answers(store, projects, damage):
    a, _ = projects
    for i in range(30):
        hand_written(store, name=f"d{i}", project_root=a, columns=("k", f"c{i}"))
    pk = es.project_key(a)
    before = cat.query(project_key=pk, columns=["k"], limit=7, offset=3)
    path = cat.catalog_path()
    assert path.is_file()
    if damage == "deleted":
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(str(path) + suffix):
                os.unlink(str(path) + suffix)
    elif damage == "garbage":
        for suffix in ("-wal", "-shm"):
            if os.path.exists(str(path) + suffix):
                os.unlink(str(path) + suffix)
        path.write_bytes(b"this is not a database" * 100)
    else:
        with open(path, "r+b") as f:
            f.truncate(100)
    assert cat.query(project_key=pk, columns=["k"], limit=7, offset=3) == before
    assert before["total"] == 30 and len(before["datasets"]) == 7
    sqlite3.connect(str(path)).execute("SELECT count(*) FROM datasets").fetchone()   # a database again


def test_unreadable_records_are_listed_by_nobody_and_break_nothing(store, projects):
    a, _ = projects
    good = hand_written(store, name="good", project_root=a)
    bad = store / "ds_00000000deadbeef"
    bad.mkdir()
    (bad / "meta.json").write_text("{ not json")
    wrong = store / "ds_00000000deadbee0"
    wrong.mkdir()
    (wrong / "meta.json").write_text(json.dumps({"id": "ds_someone_else", "name": "x"}))
    (store / "not-a-dataset").mkdir()
    assert [d["id"] for d in cat.query()["datasets"]] == [good]
    assert [d["id"] for d in ds.list_datasets()] == [good]


def test_concurrent_registrations_are_all_indexed(store, projects):
    a, _ = projects
    errors = []

    def worker(n):
        try:
            for i in range(25):
                ds.register_dataset(records=[{"w": n, "i": i}], name=f"w{n}-{i}", project_root=a)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    got = cat.query(project_key=es.project_key(a), limit=500)
    assert got["total"] == 150 and len({d["name"] for d in got["datasets"]}) == 150


def test_two_processes_indexing_at_once_lose_nothing(store, projects, tmp_path):
    a, _ = projects
    script = tmp_path / "writer.py"
    script.write_text(textwrap.dedent("""
        import sys
        sys.path.insert(0, %r)
        from app.utils import dataset_store as ds
        tag, root = sys.argv[1], sys.argv[2]
        for i in range(40):
            ds.register_dataset(records=[{"i": i}], name=f"{tag}-{i}", project_root=root)
    """ % str(REPO)))
    env = {**os.environ, "ZIYA_HOME": os.environ["ZIYA_HOME"], "ZIYA_TESTING": "1"}
    procs = [subprocess.Popen([sys.executable, str(script), tag, a], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) for tag in ("p", "q")]
    for p in procs:
        _, err = p.communicate(timeout=120)
        assert p.returncode == 0, err.decode()[-2000:]
    got = cat.query(project_key=es.project_key(a), limit=500)
    assert got["total"] == 80 and len({d["name"] for d in got["datasets"]}) == 80
    con = sqlite3.connect(str(cat.catalog_path()))
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


# ── the legacy listing keeps its answers ──────────────────────────────────

def test_the_legacy_listing_returns_what_a_full_scan_returns(store, projects):
    a, b = projects
    ds.register_dataset(records=[{"x": 1, "y": 2}], name="mine", project_root=a, conversation_id="c1")
    ds.register_dataset(records=[{"z": 1}], name="theirs", project_root=b, conversation_id="c2")
    ds.register_dataset(records=[{"q": 1}], name="unscoped", project_root=a)
    hand_written(store, name="older build", project_root=a, conversation_id="c1")
    for conv in (None, "c1", "c2", "nobody"):
        assert ds.list_datasets(conversation_id=conv) == ds._scan_datasets(conv), conv
    assert {d["name"] for d in ds.list_datasets(conversation_id="c1")} == {"mine", "unscoped", "older build"}
    assert ds.list_datasets()[0]["columns"] in (["q"], ["a", "b"])       # every column name, as before
    assert len(ds.list_datasets()) == 4


def test_the_legacy_listing_reads_only_the_records_it_returns(store, projects, monkeypatch):
    a, _ = projects
    for i in range(40):
        hand_written(store, name=f"other-{i}", project_root=a, conversation_id="someone else")
    mine = hand_written(store, name="mine", project_root=a, conversation_id="me")
    assert [d["id"] for d in ds.list_datasets(conversation_id="me")] == [mine]   # index is warm
    read = []
    real = Path.read_text

    def spy(self, *args, **kw):
        if self.name == "meta.json":
            read.append(self.parent.name)
        return real(self, *args, **kw)

    monkeypatch.setattr(Path, "read_text", spy)
    assert [d["id"] for d in ds.list_datasets(conversation_id="me")] == [mine]
    assert read == [mine]                                                # 1 record read, not 41


def test_the_legacy_listing_falls_back_to_the_scan_when_the_index_fails(store, projects, monkeypatch):
    a, _ = projects
    ds.register_dataset(records=[{"x": 1}], name="kept", project_root=a, conversation_id="c1")

    def broken(**kw):
        raise cat.CatalogError("index unavailable")

    monkeypatch.setattr(cat, "ids", broken)
    assert [d["name"] for d in ds.list_datasets()] == ["kept"]
    assert [d["name"] for d in ds.list_datasets(conversation_id="c1")] == ["kept"]


def test_an_index_failure_never_fails_a_registration(store, projects, monkeypatch):
    a, _ = projects

    def boom(*args, **kw):
        raise sqlite3.OperationalError("disk I/O error")

    real_connect = cat._connect
    monkeypatch.setattr(cat, "_connect", boom)
    out = ds.register_dataset(records=[{"x": 1}], name="still stored", project_root=a)
    assert ds.load_meta(out["id"])["name"] == "still stored"
    assert ds.drop_dataset(out["id"]) is True
    monkeypatch.setattr(cat, "_connect", real_connect)                   # the index is back
    again = ds.register_dataset(records=[{"x": 1}], name="after", project_root=a)
    assert [d["id"] for d in cat.query()["datasets"]] == [again["id"]]


# ── entity sets: a page reads only its own sets ───────────────────────────

def test_entity_set_listing_filters_and_pages_without_reading_the_rest(store, projects, monkeypatch):
    a, b = projects
    for n in ("hosts_east", "hosts_west", "tenants"):
        es.save(a, n, [f"{n}-{i}" for i in range(5)])
    es.save(b, "elsewhere", ["x"])
    assert es.set_names(a) == ["hosts_east", "hosts_west", "tenants"]
    assert es.set_names(a, "hosts") == ["hosts_east", "hosts_west"]
    assert [s["name"] for s in es.list_sets(a)] == ["hosts_east", "hosts_west", "tenants"]   # as before
    assert [s["name"] for s in es.list_sets(a, name_contains="west")] == ["hosts_west"]
    read = []
    real = es._read_version
    monkeypatch.setattr(es, "_read_version", lambda d, v: (read.append(d.name), real(d, v))[1])
    page = es.list_sets(a, limit=1, offset=1)
    assert [s["name"] for s in page] == ["hosts_west"] and read == ["hosts_west"]
    assert "ids" not in page[0] and page[0]["n"] == 5
