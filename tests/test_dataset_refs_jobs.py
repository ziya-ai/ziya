"""By-reference datasets and job outputs (design/dataset-reuse.md §4, §9, §15; v3 T1, T12).

The job-exit side is driven through ``dataset_jobs.register_outputs`` with a
real ``job.json``-shaped record, which is what the reaper thread will pass it
once the ``app/jobs/manager.py`` change is applied.
"""
import json
import os
import time
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

from app.utils import dataset_catalog, dataset_jobs as J, dataset_refs as R  # noqa: E402
from app.utils import dataset_keyed as K, dataset_store as ds  # noqa: E402
from app.utils.dataset_io import DatasetIOError  # noqa: E402


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    dataset_catalog._reset_for_tests()
    r = (tmp_path / "proj").resolve()
    r.mkdir()
    yield r
    dataset_catalog._reset_for_tests()


def frame(n=3, day="2026-01-01"):
    return pd.DataFrame({"entity": [f"e{i % 2}" for i in range(n)],
                         "ts": pd.date_range(day, periods=n, freq="min"),
                         "value": [float(i) for i in range(n)]})


def job_meta(root, outputs, started_at=None, job_id="job_abc123"):
    return {"job_id": job_id, "command": "python3 gen.py", "cwd": str(root), "project_root": str(root),
            "outputs": [os.path.realpath(o) for o in outputs], "owner": {"conversation_id": "c1"},
            "conversation_id": "c1", "started_at": started_at if started_at is not None else time.time() - 60}


def _analyze(root, sql, inputs=None):
    from app.utils.analytics.analyze import run_analyze
    return run_analyze(sql=sql, inputs=inputs or {}, resolve_path=lambda p: Path(root) / p,
                       project_root=str(root))


# ── by-reference registration ─────────────────────────────────────────────

def test_register_by_reference_reads_in_place(root):
    frame(5).to_parquet(root / "out.parquet")
    m = R.register(str(root), str(root / "out.parquet"), label="t.minute", time_col="ts",
                   entity_col="entity")
    assert m["storage"] == "ref" and m["row_count"] == 5 and m["version"] == 1
    assert not (ds.store_root() / m["id"] / "data.parquet").exists()
    assert [c["name"] for c in m["columns"]] == ["entity", "ts", "value"]
    assert m["row_time_range"][0].startswith("2026-01-01T00:00:00")
    out = _analyze(root, f"SELECT count(*) AS n FROM {m['id']}")
    assert out.get("rows") == [{"n": 5}], out


def test_the_same_path_twice_is_one_dataset_and_replaces_its_covers(root):
    frame().to_parquet(root / "out.parquet")
    c1 = [{"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e0"]}]
    a = R.register(str(root), str(root / "out.parquet"), time_col="ts", entity_col="entity", covers=c1)
    b = R.register(str(root), str(root / "out.parquet"), time_col="ts", entity_col="entity")
    assert a["id"] == b["id"] and b["version"] == 2 and b["covers"] == []
    assert len([d for d in ds.list_datasets() if d["id"] == a["id"]]) == 1


def test_a_file_that_changes_drops_its_covers_and_one_that_goes_is_missing(root):
    frame().to_parquet(root / "out.parquet")
    m = R.register(str(root), str(root / "out.parquet"), time_col="ts", entity_col="entity",
                   covers=[{"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e0"]}])
    frame(7).to_parquet(root / "out.parquet")
    m2 = R.refresh(ds.load_meta(m["id"]))
    assert m2["state"] == "changed" and m2["covers"] == [] and m2["row_count"] == 7
    (root / "out.parquet").unlink()
    assert R.refresh(ds.load_meta(m["id"]))["state"] == "missing"
    assert ds.drop_dataset(m["id"]) is True and not os.path.exists(root / "out.parquet")


def test_a_symlink_out_of_the_project_and_a_relative_path_are_refused(root, tmp_path):
    secret = tmp_path / "creds.csv"
    secret.write_text("k,v\naws,secret\n")
    (root / "c.csv").symlink_to(secret)
    with pytest.raises(DatasetIOError) as e:
        R.register(str(root), str(root / "c.csv"))
    assert e.value.code == "path_refused" and "Do not copy" in str(e.value)
    with pytest.raises(DatasetIOError) as e:
        R.register(str(root), "c.csv")
    assert e.value.code == "path_not_absolute"
    assert ds.list_datasets() == []


def test_types_are_fixed_at_registration(root):
    lines = ["id,x"] + [f"{i},{i}" for i in range(3000)] + ["3000,n.a."]
    (root / "late.csv").write_text("\n".join(lines) + "\n")
    m = R.register(str(root), str(root / "late.csv"))
    assert {c["name"]: c["type"] for c in m["columns"]}["x"] == "VARCHAR"     # visible, not a failure
    out = _analyze(root, f"SELECT count(*) AS n FROM {m['id']} WHERE x = 'n.a.'")
    assert out.get("rows") == [{"n": 1}], out


def test_csv_null_strings_are_nulls_and_keep_the_column_numeric(root):
    # The pandas reader's null list (dataset_store.CSV_NA_VALUES), not DuckDB's
    # default: written for missing values, these made the column text in place.
    lines = ["id,x"] + [f"{i},{i}" for i in range(3000)] + ["3000,N/A", "3001,None", "3002,NULL"]
    (root / "nulls.csv").write_text("\n".join(lines) + "\n")
    m = R.register(str(root), str(root / "nulls.csv"))
    col = {c["name"]: c for c in m["columns"]}["x"]
    assert col["type"] == "BIGINT" and col["nulls"] == 3 and col["max"] == 2999
    out = _analyze(root, f"SELECT count(*) AS n, sum(x) AS s FROM {m['id']} WHERE x IS NULL")
    assert out.get("rows") == [{"n": 3, "s": None}], out


def test_mixed_line_endings_are_read_leniently_and_said(root):
    (root / "m.csv").write_bytes(b"# generated\nid,v\r\n1,2\r\n3,4\r\n")
    m = R.register(str(root), str(root / "m.csv"))
    assert m["row_count"] == 2 and "strict_mode=false" in m.get("read_note", "")


def test_analyze_by_path_uses_the_registered_dataset_and_reads_a_csv_in_place(root):
    frame(4).to_parquet(root / "out.parquet")
    m = R.register(str(root), str(root / "out.parquet"))
    n_before = len(ds.list_datasets())
    out = _analyze(root, "SELECT count(*) AS n FROM t", {"t": "out.parquet"})
    assert out.get("rows") == [{"n": 4}], out
    assert out["lineage"]["inputs"][0]["id"] == m["id"]
    assert len(ds.list_datasets()) == n_before + 1                 # only the result
    (root / "s.csv").write_text("a,b\n1,x\n")
    first = _analyze(root, "SELECT a FROM s", {"s": "s.csv"})
    again = _analyze(root, "SELECT b FROM s", {"s": "s.csv"})
    sid = first["lineage"]["inputs"][0]["id"]
    assert ds.load_meta(sid)["storage"] == "ref"
    assert again["lineage"]["inputs"][0]["id"] == sid               # one dataset per file
    assert not (ds.store_root() / sid / "data.parquet").exists()    # nothing copied


def test_ledger_verify_rehashes_a_by_reference_file(root):
    from app.utils.evidence.store import ledger_for
    from app.utils.evidence.verify import _rehash_observation
    frame().to_parquet(root / "out.parquet")
    m = R.register(str(root), str(root / "out.parquet"))
    led = ledger_for(str(root))
    obs = led.record_observation("tool", dataset_id=m["id"])
    assert _rehash_observation(led, obs["id"])[0] == "agrees"
    frame(9).to_parquet(root / "out.parquet")
    assert _rehash_observation(led, obs["id"])[0] == "drifted"


def test_a_keyed_observation_is_volatile(root):
    from app.utils.evidence.store import ledger_for
    from app.utils.evidence.verify import _rehash_observation
    r = K.append(str(root), "t", records=[{"k": 1}], key=["k"])
    led = ledger_for(str(root))
    obs = led.record_observation("tool", dataset_id=r["id"])
    assert obs.get("volatile") is True
    assert _rehash_observation(led, obs["id"])[0] == "agrees"
    K.append(str(root), "t", records=[{"k": 2}])
    assert _rehash_observation(led, obs["id"])[0] == "not_testable"


# ── job outputs (T1) ──────────────────────────────────────────────────────

def test_a_declared_parquet_output_becomes_a_dataset_owned_by_the_job(root):
    frame(6).to_parquet(root / "out_2026-01-01.parquet")
    res = J.register_outputs(job_meta(root, [root / "out_2026-01-01.parquet"]), exit_code=0)
    assert res["registration"] == "done" and res["outputs_skipped"] == []
    (d,) = res["datasets"]
    meta = ds.load_meta(d["id"])
    assert meta["source"]["kind"] == "job" and meta["source"]["job_id"] == "job_abc123"
    assert meta["source"]["exit_code"] == 0 and meta["conversation_id"] == "c1"
    assert d["row_count"] == 6
    out = _analyze(root, f"SELECT count(*) AS n FROM {d['id']}")
    assert out.get("rows") == [{"n": 6}], out


def test_a_directory_output_a_skipped_type_a_lost_job_and_a_sidecar(root):
    out = root / "out"
    out.mkdir()
    frame().to_parquet(out / "a.parquet")
    frame().to_csv(out / "b.csv", index=False)
    (out / "notes.txt").write_text("hi")
    (out / "a.parquet.meta.json").write_text(json.dumps({"label": "t.minute", "time_col": "ts",
                                                         "entity_col": "entity", "key": ["x"]}))
    res = J.register_outputs(job_meta(root, [out]), lost=True)
    by = {Path(d["path"]).name: d for d in res["datasets"]}
    assert set(by) == {"a.parquet", "b.csv"}
    a = ds.load_meta(by["a.parquet"]["id"])
    assert a["label"] == "t.minute" and a["time_col"] == "ts" and a["source"]["exit_code"] == "lost"
    assert any("key" in n for n in res["sidecar_notes"])           # metadata only
    assert any("notes.txt" in (s.get("names") or []) for s in res["outputs_skipped"])


def test_an_old_sidecar_is_ignored_and_an_old_output_is_flagged(root):
    frame().to_parquet(root / "o.parquet")
    (root / "o.parquet.meta.json").write_text(json.dumps({"label": "stale"}))
    past = time.time() - 3600
    os.utime(root / "o.parquet", (past, past))
    os.utime(root / "o.parquet.meta.json", (past, past))
    res = J.register_outputs(job_meta(root, [root / "o.parquet"], started_at=time.time() - 60))
    (d,) = res["datasets"]
    assert d["written_before_job"] is True and ds.load_meta(d["id"]).get("label") is None
    assert any("before the job started" in n for n in res["sidecar_notes"])


def test_a_file_the_job_appended_over_http_is_not_registered_again(root):
    frame().to_parquet(root / "o.parquet")
    J.record_append("job_abc123", str(root / "o.parquet"), "t_minute")
    res = J.register_outputs(job_meta(root, [root / "o.parquet"]))
    assert res["datasets"] == []
    assert res["outputs_skipped"][0]["dataset"] == "t_minute"


def test_an_unreadable_output_is_skipped_with_the_call_to_use(root):
    (root / "o.json").write_text('{"not": "an array"}')
    res = J.register_outputs(job_meta(root, [root / "o.json"]))
    assert res["datasets"] == [] and "dataset_register(path, format=" in res["outputs_skipped"][0]["reason"]


# ── the output hint (T12) ─────────────────────────────────────────────────

def test_the_hint_names_undeclared_files_and_nothing_else(root):
    meta = job_meta(root, [root / "declared.csv"])
    (root / "declared.csv").write_text("a\n1\n")
    (root / "undeclared.csv").write_text("a\n1\n")
    (root / ".ziya" / "jobs" / "job_other").mkdir(parents=True)
    (root / ".ziya" / "jobs" / "job_other" / "stdout.jsonl").write_text("{}\n")
    (root / ".ziya" / "jobs" / "job_other" / "job.json").write_text(
        json.dumps({"outputs": [str(root / "other.parquet")]}))
    frame().to_parquet(root / "other.parquet")
    (root / ".ziya" / "work").mkdir()
    (root / ".ziya" / "work" / "model.csv").write_text("a\n1\n")
    (root / ".git").mkdir()
    (root / ".git" / "x.csv").write_text("a\n")
    hint = J.output_hint(meta)
    assert sorted(hint["paths"]) == [".ziya/work/model.csv", "undeclared.csv"]
    assert "declare them in outputs next time" in hint["message"] and "analyze" in hint["message"]
    assert "register" not in hint["message"]


def test_the_hint_lists_each_files_columns_so_nothing_is_registered_to_see_them(root):
    # Round-3 usability probe: without the columns, 4 of 5 models that saw the
    # hint registered the file only to learn its schema.
    meta = job_meta(root, [])
    (root / "orders.csv").write_text("region,day,revenue_eur\nnorth,2026-12-10,2.5\n")
    (root / "empty.csv").write_text("")
    hint = J.output_hint(meta)
    assert sorted(hint["paths"]) == ["empty.csv", "orders.csv"]
    assert hint["columns"]["orders.csv"] == ["region VARCHAR", "day DATE", "revenue_eur DOUBLE"]
    assert "empty.csv" not in hint["columns"]          # unreadable: left out, hint stands
    assert "inputs={'t': '<path>'}" in hint["message"] and "register" not in hint["message"]


def test_no_hint_when_everything_is_declared(root):
    (root / "a.csv").write_text("a\n1\n")
    assert J.output_hint(job_meta(root, [root / "a.csv"])) is None


# ── concurrent registration of one path ───────────────────────────────────
def _together(n, fn):
    """Run fn(i) on n threads released at once; return results in order."""
    import threading
    out, gate = [None] * n, threading.Barrier(n)

    def work(i):
        gate.wait()
        try:
            out[i] = fn(i)
        except Exception as e:  # noqa: BLE001 -- the assertion reports it
            out[i] = e
    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def test_jobs_exiting_together_with_one_declared_output_all_register_it(root):
    """Each job's reaper thread registers its outputs, so jobs that declare
    the same file and exit together write one meta.json at once.  The
    writers shared ``meta.json.tmp``: the losers' rename found it gone (the
    output was reported skipped) and interleaved writes left a record that
    could not be parsed."""
    for r in range(25):
        f = root / f"shared_{r}.csv"
        f.write_text("a,b\n" + "".join(f"{i},{i * 2}\n" for i in range(50)))
        res = _together(8, lambda j: J.register_outputs(
            job_meta(root, [f], job_id=f"job_s{r}_{j}"), exit_code=0))
        assert [x["registration"] for x in res] == ["done"] * 8, res
        assert [x["outputs_skipped"] for x in res] == [[]] * 8, f"round {r}: {res}"
        ids = {d["id"] for x in res for d in x["datasets"]}
        assert len(ids) == 1 and all(len(x["datasets"]) == 1 for x in res), f"round {r}: {ids}"
        meta = ds.load_meta(ids.pop())
        assert meta["row_count"] == 50 and meta["source"]["job_id"].startswith(f"job_s{r}_")
        assert [p.name for p in (ds.store_root() / meta["id"]).iterdir()] == ["meta.json"]


def test_an_identity_file_seen_before_its_id_is_written_is_waited_for(root):
    """The identity file used to be created empty and filled afterwards; a
    second registration reading it in between got the id '' and was refused."""
    import threading
    from app.utils.entity_sets import project_key
    f = root / "late.csv"
    f.write_text("a\n1\n")
    ident = R._identity_path(project_key(str(root)), os.path.realpath(f))
    ident.parent.mkdir(parents=True)
    ident.write_text("")
    did = ds.new_dataset_id()
    t = threading.Timer(0.15, lambda: ident.write_text(did))
    t.start()
    try:
        rec = R.register(str(root), str(f))
    finally:
        t.join()
    assert rec["id"] == did and ds.load_meta(did)["row_count"] == 1


def test_a_new_identity_file_never_exists_without_its_id(root, monkeypatch):
    """Positive side of the test above: the creator publishes the identity
    file already holding the id, and leaves no temporary file beside it."""
    seen = []
    real_link = os.link

    def link(src, dst, *a, **kw):
        seen.append(Path(src).read_text())
        return real_link(src, dst, *a, **kw)
    monkeypatch.setattr(os, "link", link)
    f = root / "fresh.csv"
    f.write_text("a\n1\n")
    rec = R.register(str(root), str(f))
    assert seen == [rec["id"]]
    from app.utils.entity_sets import project_key
    ident = R._identity_path(project_key(str(root)), os.path.realpath(f))
    assert ident.read_text() == rec["id"]
    assert [p.name for p in ident.parent.iterdir()] == [ident.name]
