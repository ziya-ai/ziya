"""Verified ledger indexes refresh with their append-only read cache."""
import json

import pytest

from app.utils.evidence.store import Ledger


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    return Ledger.for_project(str(tmp_path / "project"))


def seed(ledger):
    obs = ledger.record_observation("tool", inline=1)
    claim = ledger.record_claim("ns.value", 1, derivation={"obs_ids": [obs["id"]]})
    verdict = ledger.record_verdict("ns.value", method="rehash", outcome="agrees")
    return obs, claim, verdict


def test_warm_lookups_do_not_scan_full_record_lists(ledger, monkeypatch):
    obs, claim, verdict = seed(ledger)
    assert ledger.observation(obs["id"]) == obs
    assert ledger.claim("ns.value") == claim
    assert ledger.verdicts("ns.value") == [verdict]
    original_read = ledger.read

    class NoScan(list):
        def __iter__(self):
            raise AssertionError("lookup scanned the full record list")

        def __reversed__(self):
            raise AssertionError("lookup reverse-scanned the full record list")

    monkeypatch.setattr(ledger, "read", lambda kind: NoScan(original_read(kind)))
    assert ledger.observation(obs["id"]) == obs
    assert ledger.claim("ns.value@v1") == claim
    assert ledger.verdicts("ns.value") == [verdict]
    assert ledger.observation("absent") is None
    assert ledger.claim_versions("ns.absent") == []


def test_external_append_refreshes_versions_and_status(ledger):
    obs, first, _ = seed(ledger)
    assert ledger.view(first)["status"] == "verified"
    other = Ledger(ledger.root)
    second = other.record_claim("ns.value", 2, derivation={"obs_ids": [obs["id"]]})
    other.record_verdict("ns.value", method="rehash", outcome="missing")
    assert ledger.claim("ns.value") == second
    assert ledger.claim("ns.value@v1") == first
    assert ledger.view(first)["status"] == "superseded"
    assert ledger.view(second)["status"] == "missing"
    versions = ledger.claim_versions("ns.value")
    versions.clear()
    assert len(ledger.claim_versions("ns.value")) == 2
    verdicts = ledger.verdicts("ns.value")
    verdicts.clear()
    assert len(ledger.verdicts("ns.value")) == 1


@pytest.mark.parametrize("kind", ["observation", "claim", "verdict"])
@pytest.mark.parametrize("change", ["replace", "truncate", "delete"])
def test_index_is_invalidated_with_its_source(ledger, kind, change):
    obs, _, _ = seed(ledger)

    def lookup():
        if kind == "observation":
            return ledger.observation(obs["id"])
        if kind == "claim":
            return ledger.claim("ns.value")
        return ledger.verdicts("ns.value")

    assert lookup()
    path = ledger._path(kind)
    original = path.read_bytes()
    if change == "replace":
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(b"")
        replacement.replace(path)
    elif change == "truncate":
        path.write_bytes(b"")
    else:
        path.unlink()
    assert not lookup()
    path.write_bytes(original)
    assert lookup()


def test_partial_and_unsigned_records_never_enter_index(ledger):
    obs, _, _ = seed(ledger)
    assert ledger.claim("ns.value")["value"] == 1
    path = ledger._path("claim")
    raw = path.read_bytes()
    # Recreate a signed record with its final newline still missing.
    path.write_bytes(b"")
    assert ledger.claim("ns.value") is None
    path.write_bytes(raw[:-1])
    assert ledger.claim("ns.value") is None
    with path.open("ab") as stream:
        stream.write(b"\n")
    assert ledger.claim("ns.value")["value"] == 1
    forged = dict(ledger.claim("ns.value"), value=999)
    with path.open("a") as stream:
        stream.write(json.dumps(forged) + "\n")
    assert ledger.claim("ns.value")["value"] == 1
    assert ledger.stats()["claim"]["rejected"] == 1
