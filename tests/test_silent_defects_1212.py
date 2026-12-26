"""
Calls that could never succeed, each hidden by a broad ``except``
(audit 2026-12-12, avenue D: D2, P1, P2, P3).  Each test drives the real call
site and asserts what the user gets, not that an exception is absent:

D2  /api/extract-document called an unimported get_project_root(), so a PDF
    large enough for the RAG path was never kept for indexing.
P1  permissions_snapshot called WritePolicyManager.get_policy(), which never
    existed, so every task run recorded an empty base_policy.
P2  get_document_estimate_heuristic called a missing _extract_model_family(),
    so every document estimate used the 'claude' ratios.
P3 (the check after `git apply` read pipeline.hunks, which DiffPipeline never
had) is fixed but has no test here: run_git_apply_stage marks every pending
hunk succeeded or failed before that check runs, so its loop never finds a
pending hunk and the line cannot be reached.
"""
import io
import os
import subprocess
import sys
import types

import pytest


# -- D2 ---------------------------------------------------------------------

MINIMAL_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R"
    b"/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
    b"4 0 obj<</Length 44>>stream\nBT /F1 12 Tf 20 100 Td (Hello RAG) Tj ET\nendstream endobj\n"
    b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)


@pytest.mark.parametrize("use_rag", [True, False])
def test_a_large_pdf_is_kept_for_indexing(tmp_path, monkeypatch, use_rag):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.misc_routes import router
    from app.utils import pdf_rag

    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    monkeypatch.setattr(pdf_rag, "should_use_pdf_rag", lambda *a, **k: use_rag)
    app = FastAPI()
    app.include_router(router)
    r = TestClient(app).post("/api/extract-document",
                             files={"file": ("big.pdf", io.BytesIO(MINIMAL_PDF), "application/pdf")})
    assert r.status_code == 200, r.text
    kept = tmp_path / ".ziya" / "pdf_uploads" / "big.pdf"
    assert r.json()["rag"] is use_rag          # control: the small-PDF path is unchanged
    assert kept.is_file() is use_rag


# -- P1 ---------------------------------------------------------------------

def test_the_permissions_snapshot_records_the_real_base_policy(monkeypatch):
    """The real WritePolicyManager, not a fake: the fake that defined
    get_policy() is what kept P1 green."""
    from app.config import write_policy as wp
    from app.utils.permissions_snapshot import _base_policy_snapshot

    mgr = wp.WritePolicyManager()
    monkeypatch.setattr(wp, "get_write_policy_manager", lambda: mgr)
    snap = _base_policy_snapshot()
    assert snap["safe_write_paths"] == list(mgr.policy["safe_write_paths"])
    assert snap["safe_write_paths"], "the default policy has safe paths"
    assert snap["allowed_write_patterns"] == list(mgr.policy.get("allowed_write_patterns", []))


# -- P2 ---------------------------------------------------------------------

@pytest.mark.parametrize("model_id, family", [
    ("us.amazon.nova-pro-v1:0", "nova"),
    ("us.anthropic.claude-opus-5-5", "claude"),
])
def test_a_document_estimate_uses_the_current_models_family(monkeypatch, tmp_path, model_id, family):
    from app.utils.token_calibrator import TokenCalibrator

    fake = types.ModuleType("app.agents.models")
    fake.ModelManager = type("MM", (), {"get_state": staticmethod(lambda: {"model_id": model_id})})
    monkeypatch.setitem(sys.modules, "app.agents.models", fake)
    cal = TokenCalibrator(cache_file=str(tmp_path / "cal.json"))
    seen = []
    monkeypatch.setattr(cal, "_get_chars_per_token", lambda fam, ft: seen.append(fam) or 4.0)
    cal.get_document_estimate_heuristic("notes.py", 40_000)
    assert seen == [family]
