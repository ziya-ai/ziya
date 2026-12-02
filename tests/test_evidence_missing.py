"""Missing evidence stays visible from verification through citations and CLI."""
from types import SimpleNamespace

import pytest

from app.utils.evidence import service, store
from app.utils.evidence.citations import CitationError, resolve_claim_citations
from app.utils.evidence.verify import verify_claim


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    root.mkdir()
    led = store.ledger_for(str(root))
    source = root / "source.csv"
    source.write_text("n\n3\n")
    obs = led.record_observation("file", result_path=source)
    led.record_claim("ns.n", 3, derivation={"obs_ids": [obs["id"]]})
    return root, led, source


def cite(root, policy="strict", ref="ns.n"):
    return resolve_claim_citations(
        "{{claim:" + ref + "}}", {"evidence": {"policy": policy}},
        project_root=str(root), document="report.md", markup=None,
    )


def test_deleted_source_warns_and_restored_source_can_verify(case):
    root, led, source = case
    assert verify_claim(led, "ns.n", "rehash")["outcome"] == "agrees"
    assert cite(root)[1].flagged == []
    source.unlink()
    assert verify_claim(led, "ns.n", "rehash")["outcome"] == "missing"
    assert service.query(project_root=str(root), ref="ns.n")["claim"]["status"] == "missing"
    body, report = cite(root, "warn")
    assert "⚠ 3" in body and report.flagged == ["ns.n"]
    assert report.unverified == []
    with pytest.raises(CitationError, match="missing"):
        cite(root)
    source.write_text("n\n3\n")
    assert verify_claim(led, "ns.n", "rehash")["outcome"] == "agrees"
    assert cite(root)[1].cited[0]["status"] == "verified"


@pytest.mark.parametrize("outcome,status", [
    ("agrees", "verified"), ("drifted", "drifted"),
    ("refuted", "refuted"), ("missing", "missing"),
])
def test_inconclusive_check_keeps_last_judgement(case, outcome, status):
    root, led, _ = case
    led.record_verdict("ns.n", method="rehash", outcome=outcome)
    led.record_verdict("ns.n", method="rehash", outcome="not_testable", detail="inconclusive")
    view = led.view(led.claim("ns.n"))
    assert view["status"] == status
    assert view["latest_verdict"]["outcome"] == "not_testable"
    if status != "verified":
        with pytest.raises(CitationError, match=status):
            cite(root)
        # A newer claim must not conceal the old pinned version's judgement.
        obs = led.record_observation("tool", inline=4)
        led.record_claim("ns.n", 4, derivation={"obs_ids": [obs["id"]]})
        with pytest.raises(CitationError, match=status):
            cite(root, ref="ns.n@v1")
        assert cite(root)[1].flagged == []


def test_volatile_change_is_still_inconclusive(case):
    root, led, source = case
    obs = led.record_observation("file", result_path=source, volatile=True)
    led.record_claim("ns.live", 3, derivation={"obs_ids": [obs["id"]]})
    source.write_text("n\n4\n")
    assert verify_claim(led, "ns.live", "rehash")["outcome"] == "not_testable"
    assert led.view(led.claim("ns.live"))["status"] == "recorded"
    assert cite(root, ref="ns.live")[1].flagged == []


@pytest.mark.parametrize("remove", ["metadata", "data"])
def test_missing_dataset_evidence_is_not_verified_from_metadata(case, remove):
    from app.utils import dataset_store as ds
    _, led, _ = case
    data = ds.register_dataset(csv_text="n\n3\n")
    obs = led.record_observation("sql", dataset_id=data["id"])
    led.record_claim("ns.dataset", 3, derivation={"obs_ids": [obs["id"]]})
    assert verify_claim(led, "ns.dataset", "rehash")["outcome"] == "agrees"
    path = ds.data_file(data["id"])
    if remove == "metadata":
        path.with_name("meta.json").unlink()
    else:
        for name in ("data.parquet", "data.jsonl"):
            path.with_name(name).unlink(missing_ok=True)
    assert verify_claim(led, "ns.dataset", "rehash")["outcome"] == "missing"


@pytest.mark.parametrize("storage_format", ["jsonl", "parquet"])
@pytest.mark.parametrize("volatile", [False, True])
def test_dataset_rehash_reads_bytes_not_saved_checksum(case, monkeypatch, storage_format, volatile):
    from app.utils import analytics, dataset_store as ds
    root, led, _ = case
    if storage_format == "jsonl":
        monkeypatch.setattr(analytics, "available", lambda: False)
    else:
        pytest.importorskip("duckdb")
        pytest.importorskip("sqlglot")
    data = ds.register_dataset(records=[{"n": 3}])
    path = ds.data_file(data["id"])
    assert path.suffix == "." + storage_format
    original = path.read_bytes()
    obs = led.record_observation("sql", dataset_id=data["id"], volatile=volatile)
    led.record_claim("ns.bytes", 3, derivation={"obs_ids": [obs["id"]]})

    def check():
        return service.verify(project_root=str(root), method="rehash", refs=["ns.bytes"])

    assert check()["counts"] == {"agrees": 1}
    # Corrupt the retained evidence without updating its cached checksum.
    path.write_bytes(original + b"changed evidence")
    assert ds.load_meta(data["id"])["sha256"] == obs["result"]["sha256"]
    expected = "not_testable" if volatile else "drifted"
    assert check()["counts"] == {expected: 1}
    if not volatile:
        assert cite(root, "warn", "ns.bytes")[1].flagged == ["ns.bytes"]
        with pytest.raises(CitationError, match="drifted"):
            cite(root, ref="ns.bytes")
    path.write_bytes(original)
    assert check()["counts"] == {"agrees": 1}
    assert cite(root, ref="ns.bytes")[1].flagged == []


def test_missing_observation_is_flagged(case, monkeypatch):
    _, led, _ = case
    assert verify_claim(led, "ns.n", "rehash")["outcome"] == "agrees"
    monkeypatch.setattr(led, "observation", lambda oid: None)
    assert verify_claim(led, "ns.n", "rehash")["outcome"] == "missing"


def test_missing_input_evidence_propagates_on_rehash(case):
    _, led, source = case
    led.record_claim("ns.twice", 6, derivation={"inputs": {"n": "ns.n"}, "expression": "n * 2"})
    assert verify_claim(led, "ns.twice", "rehash")["outcome"] == "agrees"
    source.unlink()
    verify_claim(led, "ns.n", "rehash")
    assert verify_claim(led, "ns.twice", "rehash")["outcome"] == "missing"
    assert led.view(led.claim("ns.twice"))["status"] == "missing"


def test_missing_input_claim_propagates_on_rehash(case, monkeypatch):
    _, led, _ = case
    led.record_claim("ns.twice", 6, derivation={"inputs": ["ns.n"]})
    original = led.claim
    monkeypatch.setattr(led, "claim", lambda ref: None if ref == "ns.n" else original(ref))
    assert verify_claim(led, "ns.twice", "rehash")["outcome"] == "missing"


def test_cli_returns_failure_for_missing_evidence(case, monkeypatch, capsys):
    from app.cli import cmd_ledger
    from app.utils import ziya_ledger_client as client
    root, _, source = case
    monkeypatch.setattr(client, "verify", lambda refs, **kw:
                        service.verify(project_root=str(root), refs=refs, **kw))
    args = SimpleNamespace(ledger_cmd="verify", refs=["ns.n"], prefix=None, method="rehash")
    cmd_ledger(args)  # Present evidence succeeds.
    assert '"agrees"' in capsys.readouterr().out
    source.unlink()
    with pytest.raises(SystemExit) as error:
        cmd_ledger(args)
    assert error.value.code == 1
    assert '"missing"' in capsys.readouterr().out
