"""The standing prompt must tell the model how to orient a mermaid flowchart.

Regression for a 20-node decision flowchart (longest path 14 nodes) that a
model emitted as ``flowchart TD``; it rendered 660 x 3400 px, a 0.19 aspect
strip, and was unusable once dragged into Slack.  Nothing in the prompt said
how to pick a direction, so the model defaulted to TD.

Asserted on ``original_template`` (the assembled base template the chat
agent receives), not on a string this test builds.
"""
from app.agents import prompts


def _section() -> str:
    tpl = prompts.original_template
    start = tpl.index("MERMAID FLOWCHART ORIENTATION:")
    return tpl[start:start + 2000]


def test_orientation_guidance_is_in_the_template():
    assert "MERMAID FLOWCHART ORIENTATION:" in prompts.original_template


def test_guidance_sits_with_the_visual_first_renderer_list():
    tpl = prompts.original_template
    vf = tpl.index("VISUAL-FIRST FOR STRUCTURAL ANSWERS:")
    orient = tpl.index("MERMAID FLOWCHART ORIENTATION:")
    drawio = tpl.index("**DrawIO Diagrams**")
    assert vf < orient < drawio


def test_guidance_names_the_rule_not_just_the_topic():
    s = _section()
    # A deep chain goes LR, TD is for shallow graphs, and big graphs split.
    assert "flowchart LR" in s
    assert "longest path" in s
    assert "TD only when the graph is shallow" in s
    assert "split it" in s


def test_guidance_says_what_keeps_the_renderer_from_wrapping():
    # The renderer turns a long flat flowchart into rows
    # (frontend mermaidWrapLayout.ts) but leaves one with subgraphs alone, so
    # the model must be told to keep a long flow flat.
    s = _section()
    assert "redrawn by Ziya in rows" in s
    assert "no subgraphs" in s


def test_guidance_does_not_introduce_template_braces():
    # The template is later passed through brace-formatting; a single brace
    # in this block would break prompt assembly.
    s = _section()
    end = s.index("Example (deciding to render unprompted)")
    block = s[:end]
    assert "{" not in block and "}" not in block
