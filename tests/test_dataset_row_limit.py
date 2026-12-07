"""The dataset row limit (design/dataset-store.md): 1,000,000 rows unless
``ZIYA_DATASET_MAX_ROWS`` says otherwise.

One limit, two gates.  ``dataset_store`` refuses an ingest over it, and the
``analyze`` engine refuses a result over it, because a result is stored as a
dataset.  Raising only one leaves the other at the old value, so each test
that matters goes through both.

DIRECTION: before this change the limit was 500,000 in both places and no
environment variable was read; the 500,001-row tests fail there.
"""
import pytest

pd = pytest.importorskip("pandas")

from app.utils import dataset_store as ds

ENV = "ZIYA_DATASET_MAX_ROWS"
OLD_LIMIT = 500_000


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(ENV, raising=False)


def _analyze(sql):
    pytest.importorskip("duckdb")
    pytest.importorskip("sqlglot")
    from pathlib import Path
    from app.utils.analytics.analyze import run_analyze
    return run_analyze(sql=sql, resolve_path=lambda s: Path(s))


# ── the default ───────────────────────────────────────────────────────────

def test_default_is_one_million_and_the_registry_declares_it():
    from app.config.env_registry import REGISTRY
    assert ds.ingest_row_limit() == ds.MAX_INGEST_ROWS == 1_000_000
    spec = REGISTRY[ENV]
    assert spec.type is int and spec.default == ds.MAX_INGEST_ROWS and spec.user_facing


def test_ingest_accepts_more_than_the_old_limit_by_default():
    frame = pd.DataFrame({"a": range(OLD_LIMIT + 1)})
    described = ds.register_dataframe(frame, name="big", source={"kind": "test"})
    assert described["row_count"] == OLD_LIMIT + 1
    assert ds.load_meta(described["id"])["row_count"] == OLD_LIMIT + 1


def test_analyze_stores_a_result_over_the_old_limit_by_default():
    out = _analyze(f"SELECT * FROM range({OLD_LIMIT + 1})")
    assert not out.get("error"), out
    assert out["row_count"] == OLD_LIMIT + 1
    assert ds.load_meta(out["id"])["row_count"] == OLD_LIMIT + 1


# ── the environment variable ──────────────────────────────────────────────

def test_the_variable_lowers_and_raises_the_ingest_limit(monkeypatch):
    rows = [{"a": i} for i in range(4)]
    monkeypatch.setenv(ENV, "3")
    assert ds.ingest_row_limit() == 3
    with pytest.raises(ds.DatasetError) as e:
        ds.register_dataset(records=rows)
    assert "the ingest limit is 3" in str(e.value) and ENV in str(e.value)
    assert ds.register_dataset(records=rows[:3])["row_count"] == 3     # at the limit
    # Read per call: no restart or reimport between the two values.
    monkeypatch.setenv(ENV, "4")
    assert ds.register_dataset(records=rows)["row_count"] == 4


def test_the_variable_governs_the_analyze_result_as_well(monkeypatch):
    monkeypatch.setenv(ENV, "10")
    refused = _analyze("SELECT * FROM range(11)")
    assert refused.get("error") and refused["kind"] == "too_large", refused
    assert "more than 10 rows" in refused["message"]
    assert ds.list_datasets() == []
    stored = _analyze("SELECT * FROM range(10)")
    assert not stored.get("error") and stored["row_count"] == 10, stored


def test_the_variable_can_go_above_the_default(monkeypatch):
    monkeypatch.setenv(ENV, str(ds.MAX_INGEST_ROWS + 1))
    assert ds.ingest_row_limit() == ds.MAX_INGEST_ROWS + 1
    from app.utils.analytics import engine
    assert engine.result_row_limit() == ds.MAX_INGEST_ROWS + 1


@pytest.mark.parametrize("bad", ["0", "-5", "lots", "", "  "])
def test_a_value_that_is_not_a_positive_integer_is_ignored(monkeypatch, bad):
    monkeypatch.setenv(ENV, bad)
    assert ds.ingest_row_limit() == ds.MAX_INGEST_ROWS
    # ... and the built-in limit is still enforced (control: something ran).
    monkeypatch.setattr(ds, "MAX_INGEST_ROWS", 2)
    with pytest.raises(ds.DatasetError):
        ds.register_dataset(records=[{"a": i} for i in range(3)])


def test_an_explicit_engine_cap_still_wins(monkeypatch):
    pytest.importorskip("duckdb")
    pytest.importorskip("sqlglot")
    from app.utils.analytics.engine import AnalyticsError, run_query
    monkeypatch.setenv(ENV, "100")
    with pytest.raises(AnalyticsError) as e:
        run_query("SELECT * FROM range(6)", {}, max_rows=5)
    assert e.value.kind == "too_large"
    assert run_query("SELECT * FROM range(6)", {}).row_count == 6
