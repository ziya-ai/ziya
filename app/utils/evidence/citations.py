"""``{{claim:…}}`` citations in exported documents (design/evidence-ledger.md,
Citations).

``resolve_claim_citations`` runs on a document body before
``preprocess_document_body``.  It substitutes each citation's current value,
appends an **Evidence** appendix, records a Citation per substituted claim in
``.ziya/ledger/citations.jsonl``, and applies the document's policy:

    status           strict                       warn (default)
    unknown id       CitationError (lists ids)    ⟦missing: id⟧
    drifted/refuted  CitationError                value with ⚠, listed
    recorded         allowed, "unverified"        same
    superseded pin   allowed (it is pinned)       latest value, noted

A document without an ``evidence:`` front-matter block is untouched.  With
``policy: off`` values are substituted but nothing is appended or reported.

Syntax: ``{{claim:KEY|fmt=.2%|unit}}``.  ``KEY`` is a claim id or claim.field,
relative to the document's namespace, optionally pinned ``@vN``.  ``fmt`` is a
Python format spec (default: the claim's own ``format``); ``unit`` appends the
claim's unit, ``unit=X`` appends ``X``.  Fenced code is never touched.

The colon in ``claim:`` keeps these out of task templating's
``_PLACEHOLDER_RE``, whose names admit only identifier characters and dots.

Markup.  Each substituted value is wrapped in a marker,

    <span class="ziya-claim" data-tip="…">41.3k<sup class="ziya-claim-ref">
    <a href="#ev3fa2c1-1">1</a></sup></span>

numbered in order of first appearance; the superscript links to the claim's
row in the Evidence table and ``data-tip`` carries the row's provenance for a
hover tooltip.  The marker is the same in markdown (``markup="markdown"``,
the default: the chat renderer and the PDF pipeline both pass inline HTML
through) and in an HTML body (``markup="html"``, HTML reports).  Inside an
inline code span or an HTML attribute the bare value is substituted.
``markup=None`` gives bare values and the unnumbered table.

Entry points: ``resolve_claim_citations`` (export: records citations, applies
the policy), ``resolve_for_display`` (a shown document), ``render_citations``
(any other text, e.g. a chat reply; unknown ids are left as written).
"""
from __future__ import annotations

import hashlib
import html as _html
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .refs import format_value, resolve
from .store import Ledger, LedgerError, ledger_for

POLICIES = ("strict", "warn", "off")
DEFAULT_POLICY = "warn"
MAX_LINT_SAMPLES = 20

CITATION_RE = re.compile(r"\{\{\s*claim:\s*([^|}\s]+)\s*((?:\|[^|}]*)*)\s*\}\}")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})", re.MULTILINE)
# A number in prose: not part of a word or identifier, not a list marker.
_NUMBER_RE = re.compile(r"(?<![\w.\-/#@])-?\d[\d,]*(?:\.\d+)?%?(?![\w\-/@])")
# List markers and (numbered) headings: "1. ", "## 2. Results", "### 3.1 ".
_LIST_MARKER_RE = re.compile(r"^\s*(?:#+\s+)?(?:\d+(?:\.\d+)*[.)]?\s)?")
_FLAGGED = ("drifted", "refuted", "missing")
MARKUPS = ("markdown", "html")
# Inline code spans (markdown) and the parts of an HTML body where a marker
# cannot go: tags (attribute values), and the content of code-like elements.
_CODE_SPAN_RE = re.compile(r"(`+)(?:(?!\1)[^\n])+?\1")
_HTML_SKIP_RE = re.compile(
    r"<(pre|script|style)\b.*?</\1\s*>|<code\b.*?</code\s*>|<[^>]+>",
    re.DOTALL | re.IGNORECASE)
_TIP_SAFE_RE = re.compile(r"[^A-Za-z0-9 .,:;()@/+%-]")


def _text(value: Any) -> str:
    """Element text that is also safe inside a markdown table cell."""
    return _html.escape(str(value), quote=False).replace("|", "&#124;")


def _tip(lines: List[str]) -> str:
    """A ``data-tip`` attribute value.  Everything outside a small safe set
    is a numeric entity, so no markdown pass (tables, math, emphasis,
    bracket guards) and no attribute-stripping regex can see it."""
    return _TIP_SAFE_RE.sub(lambda m: f"&#{ord(m.group(0))};", "\n".join(lines))


def _status_label(entry: Dict[str, Any]) -> str:
    status = "unverified" if entry["status"] == "recorded" else entry["status"]
    return f"{status} ({entry['note']})" if entry.get("note") else status


def _tip_lines(entry: Dict[str, Any]) -> List[str]:
    return [f"{entry['ref']} · {_status_label(entry)}",
            f"Population: {entry['population']}",
            f"Source: {entry['source']}",
            f"As of: {entry['as_of']}"]


def _mark(rendered: str, entry: Dict[str, Any], anchor: str, flagged: bool) -> str:
    cls = "ziya-claim ziya-claim-flag" if flagged else "ziya-claim"
    return (f'<span class="{cls}" data-tip="{_tip(_tip_lines(entry))}">{_text(rendered)}'
            f'<sup class="ziya-claim-ref"><a href="#{anchor}-{entry["n"]}">{entry["n"]}</a></sup></span>')


def _mark_missing(ref: str) -> str:
    tip = _tip([f"No claim named {ref} in the evidence ledger."])
    return (f'<span class="ziya-claim ziya-claim-missing" data-tip="{tip}">'
            f'{_text(f"⟦missing: {ref}⟧")}</span>')


def default_anchor(document: str, body: str) -> str:
    """Prefix of the Evidence row ids; distinct per document so two shown
    documents on one page do not share ids."""
    digest = hashlib.sha1(f"{document}\0{body}".encode("utf-8", "replace")).hexdigest()
    return "ev" + digest[:6]


class CitationError(ValueError):
    """A ``strict`` document cites claims that may not be published.

    The message names every offending id, so one export round-trip reports
    them all.  A ValueError so the export route answers 400.
    """

    def __init__(self, problems: List[Tuple[str, str]]):
        self.problems = problems
        ids = ", ".join(f"{cid} ({why})" for cid, why in problems)
        super().__init__(f"Evidence policy is strict; cannot export: {ids}")


@dataclass
class CitationReport:
    policy: str
    namespace: Optional[str]
    cited: List[Dict[str, Any]] = field(default_factory=list)   # one per distinct claim version
    missing: List[str] = field(default_factory=list)
    flagged: List[str] = field(default_factory=list)              # drifted / refuted ids
    unverified: List[str] = field(default_factory=list)
    superseded_pins: List[str] = field(default_factory=list)
    uncited_numbers: int = 0
    uncited_samples: List[Dict[str, Any]] = field(default_factory=list)

    def summary(self) -> Dict[str, Any]:
        return {
            "policy": self.policy, "namespace": self.namespace,
            "citations": len(self.cited), "missing": self.missing,
            "flagged": self.flagged, "unverified": self.unverified,
            "superseded_pins": self.superseded_pins,
            "uncited_numbers": self.uncited_numbers,
            "uncited_samples": self.uncited_samples,
        }


def evidence_settings(meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """``{namespace, policy}`` from normalized front-matter, or None."""
    ev = meta.get("evidence") if isinstance(meta, dict) else None
    if not isinstance(ev, dict):
        return None
    policy = str(ev.get("policy") or DEFAULT_POLICY).strip().lower()
    # YAML reads a bare `off` / `on` as a boolean before we see it.
    policy = {"false": "off", "no": "off", "true": DEFAULT_POLICY, "yes": DEFAULT_POLICY}.get(policy, policy)
    if policy not in POLICIES:
        policy = DEFAULT_POLICY
    ns = ev.get("namespace")
    return {"namespace": str(ns).strip() if ns else None, "policy": policy}


def _segments(body: str) -> List[Tuple[bool, str]]:
    """Split ``body`` into (is_code, text) runs; fenced blocks are code."""
    out: List[Tuple[bool, str]] = []
    lines = body.split("\n")
    buf: List[str] = []
    fence: Optional[str] = None
    for line in lines:
        m = _FENCE_RE.match(line)
        if fence is None and m:
            if buf:
                out.append((False, "\n".join(buf)))
            buf, fence = [line], m.group(1)[0] * 3
        elif fence is not None and m and m.group(1).startswith(fence):
            buf.append(line)
            out.append((True, "\n".join(buf)))
            buf, fence = [], None
        else:
            buf.append(line)
    if buf:
        out.append((fence is not None, "\n".join(buf)))
    return out


def _parse_options(raw: str) -> Dict[str, Optional[str]]:
    opts: Dict[str, Optional[str]] = {}
    for part in raw.split("|"):
        part = part.strip()
        if not part:
            continue
        k, sep, v = part.partition("=")
        opts[k.strip()] = v.strip() if sep else None
    return opts


def _source_summary(led: Ledger, claim: Dict[str, Any]) -> str:
    der = claim.get("derivation") or {}
    parts: List[str] = []
    for oid in der.get("obs_ids") or []:
        obs = led.observation(oid)
        if obs is None:
            parts.append(f"{oid} (missing)")
            continue
        res = obs.get("result") or {}
        ref = res.get("ref") or {}
        where = ref.get("path") or ref.get("id") or obs.get("connector") or obs.get("tool") or ""
        where = where.rsplit("/", 1)[-1] if where else ""
        sha = (res.get("sha256") or "")[:12]
        att = "" if obs.get("attested") else ", unattested"
        parts.append(f"{obs.get('source', '?')} {where} {sha}{att}".strip())
    for pin in der.get("inputs") or []:
        parts.append(f"from {pin}")
    return "; ".join(parts) or "—"


def _as_of(led: Ledger, claim: Dict[str, Any]) -> str:
    import datetime as dt
    stamps = []
    for oid in (claim.get("derivation") or {}).get("obs_ids") or []:
        obs = led.observation(oid)
        if obs:
            stamps.append(obs.get("as_of") or dt.datetime.fromtimestamp(
                obs["at"], dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ"))
    if not stamps:
        stamps.append(dt.datetime.fromtimestamp(claim["at"], dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ"))
    return min(stamps)


def _population(claim: Dict[str, Any]) -> str:
    pop = claim.get("population") or {}
    desc = str(pop.get("description") or "").strip()
    n = pop.get("n")
    if n is not None:
        desc = f"{desc} (n={n:,})" if isinstance(n, (int, float)) and not isinstance(n, bool) else f"{desc} (n={n})"
    return desc.strip() or "—"


def _appendix(report: CitationReport, markup: Optional[str] = None, anchor: str = "ev") -> str:
    if markup == "html":
        return _appendix_html(report, anchor)
    num = bool(markup)
    rows = ["", "", "## Evidence", "",
            ("| # " if num else "") + "| Claim | Value | Status | Population | Source | As of |",
            ("|---" if num else "") + "|---|---|---|---|---|---|"]
    for c in report.cited:
        status = _status_label(c)
        if c["id"] in report.flagged:
            status = f"⚠ {status}"
        lead = f'| <span id="{anchor}-{c["n"]}">{c["n"]}</span> ' if num else ""
        cell = lambda v: str(v).replace("|", "\\|")                    # noqa: E731
        rows.append(f"{lead}| `{c['ref']}` | {cell(c['rendered'])} | {cell(status)} "
                    f"| {cell(c['population'])} | {cell(c['source'])} | {c['as_of']} |")
    for cid in report.missing:
        rows.append(("| – " if num else "") + f"| `{cid}` | ⟦missing⟧ | no such claim | — | — | — |")
    if report.unverified:
        rows += ["", f"Unverified: {len(report.unverified)} claim(s) recorded but never re-checked."]
    return "\n".join(rows) + "\n"


def _appendix_html(report: CitationReport, anchor: str) -> str:
    e = lambda v: _html.escape(str(v), quote=False)                    # noqa: E731
    out = ['<h2>Evidence</h2>', '<table class="evidence"><thead><tr><th>#</th><th>Claim</th>'
           '<th>Value</th><th>Status</th><th>Population</th><th>Source</th><th>As of</th>'
           '</tr></thead><tbody>']
    for c in report.cited:
        status = _status_label(c)
        if c["id"] in report.flagged:
            status = f"⚠ {status}"
        out.append(f'<tr id="{anchor}-{c["n"]}"><td>{c["n"]}</td><td><code>{e(c["ref"])}</code></td>'
                   f'<td>{e(c["rendered"])}</td><td>{e(status)}</td><td>{e(c["population"])}</td>'
                   f'<td>{e(c["source"])}</td><td>{e(c["as_of"])}</td></tr>')
    for cid in report.missing:
        out.append(f'<tr><td>–</td><td><code>{e(cid)}</code></td><td>⟦missing⟧</td>'
                   '<td>no such claim</td><td>—</td><td>—</td><td>—</td></tr>')
    out.append('</tbody></table>')
    if report.unverified:
        out.append(f'<p class="sub">Unverified: {len(report.unverified)} claim(s) recorded '
                   'but never re-checked.</p>')
    return "\n".join(out) + "\n"


def _lint(prose_segments: List[str]) -> Tuple[int, List[Dict[str, Any]]]:
    count, samples = 0, []
    for seg in prose_segments:
        for line in seg.split("\n"):
            line = _LIST_MARKER_RE.sub("", line, count=1)
            for m in _NUMBER_RE.finditer(line):
                count += 1
                if len(samples) < MAX_LINT_SAMPLES:
                    samples.append({"text": m.group(0), "line": line.strip()[:120]})
    return count, samples


def resolve_claim_citations(
    body: str,
    meta: Dict[str, Any],
    *,
    project_root: str,
    document: str = "inline",
    ledger: Optional[Ledger] = None,
    record: bool = True,
    keep_unknown: bool = False,
    lint: bool = True,
    markup: Optional[str] = "markdown",
    anchor: Optional[str] = None,
    verbatim_code: bool = False,
) -> Tuple[str, Optional[CitationReport]]:
    """Substitute citations in ``body`` under the document's evidence policy.

    Returns ``(new_body, report)``; ``report`` is None when the document has
    no ``evidence:`` block (body returned unchanged).  Raises CitationError
    under ``strict`` for unknown, drifted or refuted claims.

    The keyword flags are for ``resolve_for_display``: ``record=False`` writes
    no Citation, ``keep_unknown`` leaves a citation that names no claim as it
    was written, ``lint=False`` skips the hand-typed-number count.

    ``markup``: ``"markdown"`` or ``"html"`` wraps each value in the marker
    described in the module docstring and numbers the Evidence table;
    ``None`` substitutes bare values.  ``anchor`` is the id prefix of the
    table's rows (default: derived from ``document`` and ``body``).
    ``verbatim_code`` leaves a citation inside an inline code span as written
    (a reply that quotes the syntax); it needs ``markup``.
    """
    settings = evidence_settings(meta)
    if settings is None:
        return body, None
    policy, ns = settings["policy"], settings["namespace"]
    led = ledger or ledger_for(project_root)
    report = CitationReport(policy=policy, namespace=ns)
    problems: List[Tuple[str, str]] = []
    seen: Dict[str, Dict[str, Any]] = {}
    if markup not in MARKUPS:
        markup = None
    anchor = anchor or default_anchor(document, body)
    ctx = {"plain": False}        # True inside a code span / HTML attribute

    def sub(m: re.Match) -> str:
        ref, opts = m.group(1), _parse_options(m.group(2) or "")
        try:
            r = resolve(led, ref, ns)
        except LedgerError:
            if keep_unknown:
                return m.group(0)
            if ref not in report.missing:
                report.missing.append(ref)
            problems.append((ref, "unknown claim"))
            if markup and not ctx["plain"]:
                return _mark_missing(ref)
            return f"⟦missing: {ref}⟧"
        claim = r["claim"]
        value, note = r["value"], None
        status = claim["status"]
        if status == "superseded":
            # Only a pinned ref can resolve to a superseded version.  Its own
            # latest substantive verdict still counts, even if a subsequent
            # attempt could not judge it.
            latest = led.claim(claim["id"])
            own = next((v["outcome"] for v in reversed(
                led.verdicts(f"{claim['id']}@v{claim['version']}"))
                if v["outcome"] != "not_testable"), None)
            if policy == "strict":
                note = f"pinned v{claim['version']}, latest v{latest['version']}"
                if own in _FLAGGED:
                    status = own
            else:
                pinned_v = claim["version"]
                r = resolve(led, f"{claim['id']}.{r['field']}" if r["field"] != "value" else claim["id"], None)
                claim, value = r["claim"], r["value"]
                note = f"pin v{pinned_v} superseded; shows v{claim['version']}"
                status = claim["status"]
            if claim["id"] not in report.superseded_pins:
                report.superseded_pins.append(claim["id"])
        fmt = opts.get("fmt") or claim.get("format")
        unit = None
        if "unit" in opts:
            unit = opts["unit"] or claim.get("unit")
        rendered = format_value(value, fmt, unit)
        if status in _FLAGGED:
            if claim["id"] not in report.flagged:
                report.flagged.append(claim["id"])
            problems.append((claim["id"], status))
            rendered = f"⚠ {rendered}"
        elif status == "recorded" and claim["id"] not in report.unverified:
            report.unverified.append(claim["id"])
        pin = f"{claim['id']}@v{claim['version']}"
        key = f"{pin}.{r['field']}"
        if key not in seen:
            entry = {
                "ref": pin if r["field"] == "value" else f"{pin}.{r['field']}",
                "id": claim["id"], "pin": pin, "field": r["field"],
                "rendered": rendered.lstrip("⚠ "), "status": status, "note": note,
                "population": _population(claim), "source": _source_summary(led, claim),
                "as_of": _as_of(led, claim), "n": len(report.cited) + 1,
            }
            seen[key] = entry
            report.cited.append(entry)
        if markup and not ctx["plain"]:
            return _mark(rendered, seen[key], anchor, status in _FLAGGED)
        return rendered

    def sub_prose(text: str, skip: "re.Pattern[str]", verbatim) -> str:
        """Substitute in ``text``: marked outside ``skip`` matches, bare
        inside them, and not at all where ``verbatim(match)`` is true."""
        out, pos = [], 0
        for m in skip.finditer(text):
            out.append(CITATION_RE.sub(sub, text[pos:m.start()]))
            if verbatim(m):
                out.append(m.group(0))
            else:
                ctx["plain"] = True
                out.append(CITATION_RE.sub(sub, m.group(0)))
                ctx["plain"] = False
            pos = m.end()
        out.append(CITATION_RE.sub(sub, text[pos:]))
        return "".join(out)

    out_parts: List[str] = []
    prose_for_lint: List[str] = []
    if markup == "html":
        # pre / script / style are left as written; code and tags get values.
        new_body = sub_prose(body, _HTML_SKIP_RE, lambda m: bool(m.group(1)))
        prose_for_lint.append(re.sub(r"<[^>]+>", " ", CITATION_RE.sub(" ", _HTML_SKIP_RE.sub(
            lambda m: " " if m.group(1) else m.group(0), body))))
    else:
        for is_code, text in _segments(body):
            if is_code:
                out_parts.append(text)
                continue
            out_parts.append(sub_prose(text, _CODE_SPAN_RE, lambda m: verbatim_code)
                             if markup else CITATION_RE.sub(sub, text))
            prose_for_lint.append(CITATION_RE.sub(" ", text))
        new_body = "\n".join(out_parts)

    if policy == "strict" and problems:
        # Deduplicate while keeping order.
        uniq: List[Tuple[str, str]] = []
        for p in problems:
            if p not in uniq:
                uniq.append(p)
        raise CitationError(uniq)

    if policy == "off":
        return new_body, report

    if lint:
        report.uncited_numbers, report.uncited_samples = _lint(prose_for_lint)
    for entry in report.cited if record else ():
        try:
            led.record_citation(document, entry["pin"], entry["field"], entry["rendered"])
        except Exception:  # noqa: BLE001 -- recording the citation must not block export
            pass
    if report.cited or report.missing:
        new_body = new_body.rstrip("\n") + "\n" + _appendix(report, markup, anchor)
    return new_body, report


def resolve_for_display(
    text: str,
    meta: Dict[str, Any],
    *,
    project_root: str,
    ledger: Optional[Ledger] = None,
    markup: Optional[str] = "markdown",
    anchor: Optional[str] = None,
    keep_unknown: Optional[bool] = None,
    verbatim_code: bool = False,
) -> Tuple[str, Optional[CitationReport]]:
    """Substitute citations in markdown that is shown, not exported
    (``show_document``).  ``text`` may be one section of the document;
    ``meta`` is the whole document's front-matter.

    Differs from export: nothing is recorded in ``citations.jsonl`` (showing
    a file is not publishing it), ``strict`` never refuses (a flagged value
    is shown with ⚠ and listed), and no numbers are linted.  A document with
    no ``evidence:`` block has the citations that name a recorded claim
    substituted and the rest left as written, so a file that only quotes the
    syntax is shown unchanged.  Returns ``(text, None)`` when ``text`` holds
    no citation.
    """
    if not CITATION_RE.search(text or ""):
        return text, None
    settings = evidence_settings(meta)
    display_meta = {"evidence": {
        "namespace": settings["namespace"] if settings else None,
        "policy": "off" if settings and settings["policy"] == "off" else "warn",
    }}
    return resolve_claim_citations(
        text, display_meta, project_root=project_root, ledger=ledger,
        record=False, lint=False, markup=markup, anchor=anchor, verbatim_code=verbatim_code,
        keep_unknown=(settings is None) if keep_unknown is None else keep_unknown)


def render_citations(
    text: str,
    *,
    project_root: str,
    namespace: Optional[str] = None,
    markup: Optional[str] = "markdown",
    anchor: Optional[str] = None,
    ledger: Optional[Ledger] = None,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Citations in any text that is not a document: a chat reply, a task
    result.  A citation that names a recorded claim becomes its marked value
    and gets a row in an Evidence table appended to the text; one that does
    not, or that sits in a code span, is left as written.  Nothing is recorded.  Returns ``(text, None)``
    when nothing was substituted, else the text and
    ``{citations, flagged, unverified}``."""
    meta = {"evidence": {"namespace": namespace}} if namespace else {}
    out, report = resolve_for_display(
        text, meta, project_root=project_root, ledger=ledger, markup=markup,
        anchor=anchor, keep_unknown=True, verbatim_code=True)
    if report is None or not report.cited:
        return text, None
    return out, {"citations": len(report.cited), "flagged": report.flagged,
                 "unverified": report.unverified}
