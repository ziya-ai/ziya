"""
Synthetic bare fence inserted between sibling viz blocks (2026-12-08).

A 100-item gallery reply was stored with an empty bare fence between a
heading and its diagram fence at four places (three consecutive plotly
blocks, one drawio block).  The model did not write those lines:
``_resolve_nested_viz_fence`` did.  It closes an "outer" block in front of
a viz opener when the fence tracker says a block is open, but the tracker
is fed only when the viz buffer or the content optimizer releases text, and
never sees the lines of the delta being processed.  A block whose closer
was still buffered, or sat earlier in the same delta, therefore looked
open, and the next sibling block got a synthetic close.

Invariants, at any delta size:
  * sibling viz blocks pass through with no fence line added;
  * a viz fence genuinely nested in an open block is still flattened
    (before the fix this never fired in a stream at all, for the same lag).
"""
import logging
import random
import re

import pytest

from app.streaming_tool_executor import StreamingToolExecutor
from app.text_delta_processor import TextDeltaState, process_text_delta

BT = "`" * 3
SPEC = ('{"data":[{"type":"table","header":{"values":["Host","CPU %"]},'
        '"cells":{"values":[["a1","a2"],[42,87]]}}],'
        '"layout":{"title":{"text":"Fleet"}}}')
LANGS = ["plotly", "plotly", "vega-lite", "mermaid", "plotly", "music", "drawio"]
SIBLINGS = "## Gallery\n\n" + "".join(
    f"**{i}. Item**\n{BT}{lang}\n{SPEC}\n{BT}\n\n" for i, lang in enumerate(LANGS)
) + "Done.\n"
NESTED = (f"Intro.\n\n{BT}text\nsome output\n{BT}mermaid\n"
          f"flowchart LR\n  a --> b\n{BT}\n\nAfter.\n")

# A bare fence line, a blank line, then a typed opener.
_EMPTY_THEN_TYPED = re.compile(r'(?:^|\n)`{3,}[ \t]*\n\s*\n`{3,}[a-zA-Z]')


def _stream(chunks):
    ex = StreamingToolExecutor.__new__(StreamingToolExecutor)
    ex._block_opening_buffer = ""
    tracker = {'in_block': False, 'block_type': None, 'fence_transitions': 0,
               'fence_indent': 0, 'accumulated_content': ''}
    st = TextDeltaState(code_block_tracker=tracker)
    logging.disable(logging.CRITICAL)
    try:
        for c in chunks:
            process_text_delta(ex, c, st)
    finally:
        logging.disable(logging.NOTSET)
    return st.assistant_text


def _fixed(text, n):
    return [text[i:i + n] for i in range(0, len(text), n)]


def _random(text, seed):
    rng, out, i = random.Random(seed), [], 0
    while i < len(text):
        n = rng.randint(1, 150)
        out.append(text[i:i + n])
        i += n
    return out


def _fence_lines(text):
    return [l.strip() for l in text.split('\n') if l.strip().startswith(BT)]


@pytest.mark.parametrize("n", [1, 5, 16, 22, 33, 48, 64, 97, 128, 190, 240])
def test_sibling_viz_blocks_gain_no_fence_at_fixed_delta_size(n):
    out = _stream(_fixed(SIBLINGS, n))
    # Positive: every block made it through.
    for lang in set(LANGS):
        assert BT + lang in out
    assert not _EMPTY_THEN_TYPED.search(out)
    assert _fence_lines(out) == _fence_lines(SIBLINGS)


@pytest.mark.parametrize("seed", range(40))
def test_sibling_viz_blocks_gain_no_fence_at_random_delta_sizes(seed):
    out = _stream(_random(SIBLINGS, seed))
    assert out.count(BT + "plotly") == LANGS.count("plotly")
    assert _fence_lines(out) == _fence_lines(SIBLINGS)


@pytest.mark.parametrize("n", [1, 4, 9, 20, 37, 80, len(NESTED)])
def test_genuinely_nested_viz_fence_is_still_flattened(n):
    out = _stream(_fixed(NESTED, n))
    lines = out.split('\n')
    i = lines.index(BT + "mermaid")
    # The outer text block is closed just before the inner opener.
    assert lines[i - 2:i] == [BT, ""]
    assert "some output" in out and "flowchart LR" in out
