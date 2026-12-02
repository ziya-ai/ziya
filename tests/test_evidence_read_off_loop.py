"""Ledger reads must neither hit the filesystem per record nor run on the
event loop.

Stall dump 2026-11-30 (halt1): the event loop was in export_document_pdf ->
resolve_claim_citations -> Ledger.read, waiting on ``Ledger._lock``.  The
holder, a worker recording a claim, was under that lock in ``_sig_ok`` ->
``signing_key`` -> ``get_ziya_home`` -> ``mkdir``/``chmod``: the key cache was
keyed by the key PATH, and computing the path ran a mkdir and a chmod, so
verifying N records cost N stat+chmod syscalls under the lock while four
other threads walked the project tree.  And the export coroutine did the
whole read synchronously, so a lock wait of any length stalled every request.
"""
import asyncio
import threading

import pytest

from app.utils.evidence import store as st
from tests.test_evidence_citations import _patch_session, doc, env, led  # noqa: F401


def test_signing_key_hot_path_does_not_touch_the_filesystem(env):
    st.signing_key()                                   # warm: creates the key once
    from app.utils import paths

    def no_disk():
        raise AssertionError("get_ziya_home() called on the hot path")
    # Fails against the path-keyed cache: _key_path() ran get_ziya_home every call.
    original = paths.get_ziya_home
    paths.get_ziya_home = no_disk
    try:
        key = st.signing_key()
    finally:
        paths.get_ziya_home = original
    assert len(key) >= 32
    # The cache still follows the home setting (tests and ZIYA_HOME changes).
    assert st._key_cache and all(isinstance(v, bytes) for v in st._key_cache.values())


def test_reading_records_calls_get_ziya_home_at_most_once(env, led, monkeypatch):
    """Positive control for the count: the read does verify every record."""
    from app.utils import paths
    oid = led.read("observation")[0]["id"]
    for i in range(20):
        led.record_claim(f"k{i}", i, namespace="audit", derivation={"obs_ids": [oid]})
    st._key_cache.clear()
    led._cache.clear()
    calls = []
    real = paths.get_ziya_home

    def counting():
        calls.append(1)
        return real()
    monkeypatch.setattr(paths, "get_ziya_home", counting)
    records = led.read("claim")
    assert len(records) >= 22
    assert len(calls) <= 1, f"get_ziya_home ran {len(calls)} times for one read"


def test_export_resolves_citations_off_the_event_loop(env, led, monkeypatch):
    """Seam: export_document_pdf hands resolve_claim_citations to a worker
    thread, so a ledger lock wait never stalls the loop."""
    import app.services.pdf_exporter as pe
    import app.utils.evidence.citations as cit
    _patch_session(monkeypatch)
    seen = {}
    real = cit.resolve_claim_citations

    def spy(*a, **kw):
        seen["thread"] = threading.current_thread()
        return real(*a, **kw)
    monkeypatch.setattr(cit, "resolve_claim_citations", spy)

    async def main():
        loop_thread = threading.current_thread()
        pdf, _meta = await pe.export_document_pdf(
            markdown=doc("warn", "Rate {{claim:s1.error_rate|fmt=.2%}}\n"), model="m", provider="p")
        assert pdf == b"%PDF-fake"
        return loop_thread
    loop_thread = asyncio.run(main())
    assert "thread" in seen, "resolve_claim_citations was not called"
    assert seen["thread"] is not loop_thread, "citations resolved on the event loop"
