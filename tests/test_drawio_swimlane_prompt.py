"""The standing prompt must say how to write a DrawIO swimlane that renders.

Regression for a three-lane DrawIO flow whose lanes were written as
``swimlane;horizontal=0;whiteSpace=wrap;html=1;`` with no fillColor.  Ziya's
renderer applies its swimlane handling (title across the top, translucent
fill) only to a lane that has a fill, so each lane came out as an opaque
default-blue box with its title in the middle, under the task boxes.

Asserted on ``original_template`` (the assembled base template the chat
agent receives), not on a string this test builds.
"""
from app.agents import prompts


def _drawio_paragraph() -> str:
    tpl = prompts.original_template
    start = tpl.index("**DrawIO Diagrams**")
    end = tpl.index("Mathematical expressions in KaTeX", start)
    return tpl[start:end]


def test_swimlane_guidance_is_in_the_drawio_paragraph():
    assert "swimlanes" in _drawio_paragraph()


def test_guidance_names_the_two_rules():
    p = _drawio_paragraph()
    # A fill on every lane, and the title band kept clear.
    assert "fillColor" in p
    assert "top 30px" in p


def test_guidance_does_not_promise_side_titles():
    # horizontal=0 is not honoured by the renderer; the prompt must not
    # suggest it places the title on the left.
    assert "whatever the horizontal flag says" in _drawio_paragraph()
