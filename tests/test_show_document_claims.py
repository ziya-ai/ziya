"""``{{claim:…}}`` citations in a document shown with show_document.

Reported 2026-12-01: a report cited ledger claims
(``{{claim:orch.task_avg_prompt_k}}``, ``{{claim:main.mcp_always_tok|fmt=,.0f}}``)
and the chat showed the citation codes.  Only the PDF export ran
``resolve_claim_citations``; ``show_document`` displayed the file as written.

Outermost surface: the display text ``show`` returns (what the chat renders)
and the summary the model receives.
"""
import json
import re

import pytest

from app.utils import show_document as sd
from app.utils.evidence import store as st

NS = "orch"
FM = f"---\ntitle: T\nevidence:\n  namespace: {NS}\n  policy: %s\n---\n"
BODY = ("# Report\n\n## 1. Cost\n\n"
        "Average prompt was {{claim:task_avg_prompt_k|fmt=.1f}}k; always-on MCP tools "
        "cost {{claim:main.mcp_always_tok|fmt=,.0f|unit}}.\n\n"
        "## 2. Syntax\n\nWrite it as:\n\n```\n{{claim:task_avg_prompt_k}}\n```\n\n"
        "Unknown: {{claim:nope.never}}.\n")


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(root))
    st._key_cache.clear()
    st._ledgers.clear()
    led = st.ledger_for(str(root))
    f = root / "runs.csv"
    f.write_text("prompt_k\n41.26\n")
    oid = led.record_observation("file", result_path=f)["id"]
    led.record_claim("task_avg_prompt_k", 41.26, namespace=NS,
                     population={"description": "task runs", "n": 12},
                     derivation={"obs_ids": [oid], "column": "prompt_k"})
    led.record_claim("main.mcp_always_tok", 18250.0, unit="tokens",
                     derivation={"obs_ids": [oid]})
    return root


SPAN = re.compile(r'<span class="ziya-claim[^"]*" data-tip="[^"]*">(.*?)(?:<sup class="ziya-claim-ref">'
                  r'<a href="#[\w-]+">\d+</a></sup>)?</span>')


def shown(proj, text, raw=False, **kw):
    """The display text with the citation markers reduced to their values
    (``raw=True`` keeps them), and the model's summary."""
    (proj / "r.md").write_text(text)
    r = sd.show("r.md", str(proj), **kw)
    assert not r.get("error"), r
    display = r[sd.DISPLAY_KEY]
    return (display if raw else SPAN.sub(lambda m: m.group(1), display)), json.loads(r["content"])


def test_each_value_carries_a_superscript_linked_to_its_evidence_row(proj):
    display, _ = shown(proj, FM % "warn" + BODY, raw=True)
    refs = re.findall(r'<a href="#(ev[0-9a-f]{6})-(\d)">\d</a>', display)
    assert [n for _a, n in refs] == ["1", "2"]
    for anchor, n in refs:
        assert f'| <span id="{anchor}-{n}">{n}</span> |' in display
    assert "Population: task runs (n&#61;12)" in display          # the tooltip
    # Two documents shown in one chat do not share row ids.
    other, _ = shown(proj, FM % "warn" + BODY.replace("Average", "Mean"), raw=True)
    assert re.search(r'href="#(ev[0-9a-f]{6})-1"', other).group(1) != refs[0][0]


def test_shown_document_has_values_not_citation_codes(proj):
    display, summary = shown(proj, FM % "warn" + BODY)
    assert "Average prompt was 41.3k" in display
    assert "cost 18,250 tokens." in display
    # The fenced example is left as written; everything else is resolved.
    assert display.count("{{claim:") == 1
    assert "```\n{{claim:task_avg_prompt_k}}\n```" in display
    assert "⟦missing: nope.never⟧" in display
    # Provenance follows the text, as in the exported PDF.
    appendix = display[display.index("## Evidence"):]
    assert f"`{NS}.task_avg_prompt_k@v1`" in appendix and "task runs (n=12)" in appendix
    assert "| – | `nope.never` | ⟦missing⟧" in appendix
    assert "`main.mcp_always_tok@v1`" in appendix and "runs.csv" in appendix
    # The model gets counts and ids, never the values.
    assert summary["evidence"]["citations"] == 2
    assert summary["evidence"]["missing"] == ["nope.never"]
    assert "41.3" not in json.dumps(summary) and "18,250" not in json.dumps(summary)


def test_a_section_uses_the_whole_files_namespace(proj):
    # The front-matter is outside the selection; the relative key still resolves.
    display, summary = shown(proj, FM % "warn" + BODY, heading="1. Cost")
    assert "Average prompt was 41.3k" in display and "{{claim:" not in display
    assert "## 2. Syntax" not in display
    assert summary["evidence"] == {"citations": 2, "missing": [], "flagged": [],
                                   "unverified": [f"{NS}.task_avg_prompt_k", "main.mcp_always_tok"]}


def test_showing_records_no_citation_and_strict_does_not_refuse(proj):
    led = st.ledger_for(str(proj))
    led.record_verdict(f"{NS}.task_avg_prompt_k", method="rehash", outcome="refuted")
    display, summary = shown(proj, FM % "strict" + BODY, heading="1. Cost")
    assert "Average prompt was ⚠ 41.3k" in display          # shown, and marked
    assert summary["evidence"]["flagged"] == [f"{NS}.task_avg_prompt_k"]
    assert not (proj / ".ziya" / "ledger" / "citations.jsonl").exists()
    # Control: the export path does refuse this document.
    from app.utils.document_ir import parse_document
    from app.utils.evidence.citations import CitationError, resolve_claim_citations
    meta, body = parse_document(FM % "strict" + BODY)
    with pytest.raises(CitationError):
        resolve_claim_citations(body, meta, project_root=str(proj))


def test_without_an_evidence_block_only_recorded_claims_are_substituted(proj):
    text = ("# Notes\n\nCite as {{claim:s1.error_rate|fmt=.2%}} in a report. "
            "Ours: {{claim:main.mcp_always_tok|fmt=,.0f}}.\n")
    display, summary = shown(proj, text)
    assert "Cite as {{claim:s1.error_rate|fmt=.2%}} in a report." in display   # quoted syntax
    assert "Ours: 18,250." in display
    assert "missing" not in display and summary["evidence"]["missing"] == []
    # A file that only quotes the syntax is shown byte for byte.
    quoted = "# Notes\n\nCite as {{claim:s1.error_rate}}.\n"
    display, summary = shown(proj, quoted)
    assert display.endswith(quoted.rstrip("\n")) and "evidence" not in summary


def test_policy_off_substitutes_without_an_appendix_and_code_render_is_untouched(proj):
    display, _ = shown(proj, FM % "off" + BODY, heading="1. Cost")
    assert "41.3k" in display and "## Evidence" not in display
    display, summary = shown(proj, FM % "warn" + BODY, render="code")
    assert "{{claim:task_avg_prompt_k|fmt=.1f}}" in display and "evidence" not in summary


def test_a_ledger_failure_shows_the_file_as_written(proj, monkeypatch):
    from app.utils.evidence import citations

    def boom(*a, **k):
        raise RuntimeError("ledger unreadable")
    monkeypatch.setattr(citations, "resolve_for_display", boom)
    display, summary = shown(proj, FM % "warn" + BODY, heading="1. Cost")
    assert "{{claim:task_avg_prompt_k|fmt=.1f}}" in display and "evidence" not in summary
