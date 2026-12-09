"""Wait gates and failure reporting of the chat-message screenshot harness.

Three defects, all reported as one symptom ("the render never confirmed (no
typeset math appeared before the timeout)", ``katex=0``, five console 404s):

1. ``expects_math`` searched the whole document, so a ``$x$`` node label
   inside a ``tikz`` fence (or ``$$`` in a shell snippet) made the wait demand
   a ``.katex`` node.  MarkdownRenderer never typesets a non-math fence body,
   so the wait ran the full timeout and the render was reported as dropped
   math although the picture was correct.
2. Only ``mermaid`` fences were gated on a drawn diagram.  Every other plugin
   mounts asynchronously too and shows its source panel first.
3. The five 404s had no URL.  They are the app's own bootstrap reads for a
   conversation id it mints before restoring the seeded one; they were
   indistinguishable from a missing KaTeX font or stylesheet.

The pure functions are tested here; the gate was also run against the live
app for every routed fence language (see CHANGELOG).
"""
from __future__ import annotations

import os
import re

import pytest

from app.utils import chat_screenshot as cs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TIKZ = (
    "**TikZ drawing**\n\n```tikz\n"
    "\\draw[thick,->] (0,0) -- (4,0) node[right] {$x$};\n"
    "\\fill[red] (2,1.5) circle (2pt) node[below right] {$c$};\n"
    "```\n"
)
CHORD = (
    '**Chord**\n\n```chord\n{"type":"chord","names":["a","b"],'
    '"matrix":[[0,2],[3,0]]}\n```\n'
)


# -- expects_math: only text the chat renderer can typeset ----------------

@pytest.mark.parametrize("body", [
    TIKZ,                                   # the reported case
    CHORD + "\n" + TIKZ,
    "```bash\necho $$ and $HOME$\n```\n",
    "~~~python\nprint('$x^2$')\n~~~\n",     # tilde fence
    "````text\n```\n$$a$$\n```\n````\n",    # nested shorter fence stays inside
    "Use `$x^2$` literally, and `$$y$$` too.",   # inline code spans
    "```tikz\n\\node {$x$};\n",             # unterminated fence runs to the end
    r"```tex" "\n" r"\begin{axis}" "\n```\n",
])
def test_expects_math_false_when_math_is_only_inside_code(body):
    assert cs.expects_math(body) is False


@pytest.mark.parametrize("body", [
    "$$E=mc^2$$",
    "Inline $x^2$ here.",
    "Display math next to a fence:\n\n$$E=mc^2$$\n\n```python\nprint(1)\n```\n",
    TIKZ + "\nand then $$a+b$$ after the fence.",
    "```math\nE = mc^2\n```\n",             # math fences ARE typeset
    "```latex\n\\frac{a}{b}\n```\n",
    "```python\nx = 1\n```\n\nthen $y^2$ outside.",
])
def test_expects_math_true_when_math_is_outside_code(body):
    assert cs.expects_math(body) is True


def test_scan_fences_reports_languages_and_keeps_math_fence_body():
    text, langs = cs.scan_fences(
        "a\n```Chord\n{}\n```\nb\n```math\nx^2\n```\n~~~tikz\n$q$\n~~~\n")
    assert langs == ["chord", "math", "tikz"]
    assert "x^2" in text
    assert "{}" not in text and "$q$" not in text
    assert "a" in text and "b" in text


# -- expects_diagram: every routed fence, not only mermaid ----------------

@pytest.mark.parametrize("lang", sorted(cs.DIAGRAM_FENCE_LANGS))
def test_expects_diagram_true_for_each_plugin_fence(lang):
    assert cs.expects_diagram(f"intro\n```{lang}\nbody\n```\n") is True


@pytest.mark.parametrize("lang", ["tikz", "pgfplots", "chemfig", "circuitikz"])
def test_expects_diagram_true_for_latex_family(lang):
    assert cs.expects_diagram(f"```{lang}\nbody\n```\n") is True


@pytest.mark.parametrize("body", [
    "plain prose mentioning chord and mermaid",
    "```python\nx = 1\n```\n",
    "```\nmermaid\n```\n",
    "```math\nx\n```\n",
    "```d2\na -> b\n```\n",      # chat shows a d2 fence as code: no container
    "",
])
def test_expects_diagram_false_without_a_routed_fence(body):
    assert cs.expects_diagram(body) is False


def test_every_gated_language_is_one_the_chat_renderer_routes():
    """The seam.  A language listed here that MarkdownRenderer does not turn
    into a diagram container makes every render containing it wait out the
    full timeout for a container that cannot appear."""
    src = open(os.path.join(
        ROOT, "frontend", "src", "components", "MarkdownRenderer.tsx"),
        encoding="utf-8").read()
    d3 = open(os.path.join(
        ROOT, "frontend", "src", "utils", "d3FenceLang.ts"),
        encoding="utf-8").read()
    routed = set(re.findall(r"lang === '([a-z0-9-]+)'", src))
    table = d3.split("FENCE_LANG_TO_D3_TYPE", 2)[1].split("};", 1)[0]
    routed |= set(re.findall(r"^\s*'?([a-z0-9-]+)'?\s*:", table, re.M))
    assert "mermaid" in routed and "chord" in routed   # the parse found both
    assert cs.DIAGRAM_FENCE_LANGS <= routed, (
        sorted(cs.DIAGRAM_FENCE_LANGS - routed))


# -- the predicate ---------------------------------------------------------

def test_diagram_gate_is_not_tied_to_one_plugin():
    js = cs.build_rendered_predicate(["Word"], "assistant", False, True)
    assert "'[data-visualization-type]'" in js
    assert 'data-visualization-type="mermaid"' not in js
    # canvas: orbit draws with WebGL and never produces an svg.
    for drawn in ("svg", "canvas", "img"):
        assert drawn in cs.DIAGRAM_DRAWN_SELECTOR
    assert cs.DIAGRAM_DRAWN_SELECTOR in js
    assert "[data-diagram-error]" in js
    # The containers mount after the text; zero containers is not "settled".
    assert "if (!vizList.length) return false;" in js


def test_no_diagram_gate_when_none_expected():
    js = cs.build_rendered_predicate(["Word"], "assistant", True, False)
    assert "data-visualization-type" not in js
    assert ".katex" in js


# -- why a wait timed out --------------------------------------------------

def test_unmet_gates_names_the_diagram_not_math():
    state = {"placeholder": False, "katex": 0, "containers": 2,
             "pending": ["tikz"]}
    out = cs.describe_unmet_gates(state, False, True)
    assert out == ["diagram(s) still showing their source: tikz"]


def test_unmet_gates_names_math_only_when_math_was_required():
    state = {"placeholder": False, "katex": 0, "containers": 0, "pending": []}
    assert cs.describe_unmet_gates(state, True, False) == [
        "no typeset math appeared"]
    assert "math" not in " ".join(cs.describe_unmet_gates(state, False, True))
    assert cs.describe_unmet_gates(state, False, True) == [
        "no diagram container mounted"]


def test_unmet_gates_reports_both_and_never_returns_empty():
    state = {"placeholder": True, "katex": 0, "containers": 1,
             "pending": ["chord"]}
    out = cs.describe_unmet_gates(state, True, True)
    assert len(out) == 3
    assert cs.describe_unmet_gates(None, False, False)
    assert cs.describe_unmet_gates({"missing": True}, True, True) == [
        "the message element was no longer on the page"]


def test_wait_diagnosis_js_reads_what_the_predicate_gates_on():
    js = cs.build_wait_diagnosis(["Word"], "assistant")
    assert "[data-visualization-type]" in js
    assert cs.DIAGRAM_DRAWN_SELECTOR in js
    assert ".katex" in js and ".message-placeholder" in js


# -- the five 404s ---------------------------------------------------------

OURS = "aaaa1111-0000-0000-0000-000000000000"
MINTED = "bbbb2222-0000-0000-0000-000000000000"
B = "http://localhost:6969/api/v1/projects"


def test_bootstrap_404s_for_another_conversation_are_noise():
    # The set observed on a live load.
    entries = [
        (404, "GET", f"{B}/default/chats/{MINTED}/handoff"),
        (404, "GET", f"{B}/p1/chats/{MINTED}/references"),
        (404, "GET", f"{B}/p1/chats/{MINTED}/selection"),
        (404, "GET", f"{B}/p1/chats/cccc3333/selection"),
        (404, "GET", f"{B}/p1/chats/cccc3333/references"),
        (404, "GET", f"{B}/p1/chats/cccc3333/handoff"),
    ]
    report, noise = cs.classify_http_errors(entries, OURS)
    assert report == []
    assert noise == 6


@pytest.mark.parametrize("entry", [
    (404, "GET", "http://localhost:6969/static/media/KaTeX_Main-Regular.woff2"),
    (404, "GET", "http://localhost:6969/static/css/main.css"),
    (500, "GET", f"{B}/p1/chats/{MINTED}/handoff"),          # not a 404
    (404, "PUT", f"{B}/p1/chats/{MINTED}/selection"),        # not a read
    (404, "GET", f"{B}/p1/chats/{OURS}/selection"),          # OUR conversation
    (404, "GET", f"{B}/p1/chats/{MINTED}"),                  # the record itself
    (404, "POST", "http://localhost:6969/api/latex/render"),
])
def test_everything_else_is_reported_with_its_url(entry):
    report, noise = cs.classify_http_errors([entry], OURS)
    assert noise == 0
    assert len(report) == 1
    assert report[0].startswith(f"{entry[0]} {entry[1]} /")
    assert "localhost" not in report[0]
    assert entry[2].split("6969", 1)[1] in report[0]
