"""A replayed file_write must not read as a ```diff fence the model emitted.

The frontend persists a direct write as the unified diff of what it changed
(renderToolPart.ts, renderAs='diff').  Replayed, that is a ``diff --git``
block inside an assistant message -- the same shape as a diff fence for a
non-writable path.  2026-11-30, twice in one conversation: the model made
direct writes, said "the diff above" of a fifth file it never emitted, and
the correction pass that followed read its history and answered that "both
changes were emitted as diff fences".  The replay now says what the block is.

The prompt half of the fix (app/agents/prompts.py): the fence for a
non-writable path is emitted BEFORE the direct writes, because in a run of
tool calls the text step after them is the one that gets skipped.
"""
from app.utils import tool_history_rewrite as thr
from app.utils.tool_history_rewrite import rewrite_tool_history
from tests.test_tributary_fold import A, H, _shell, _big

F4 = "`" * 4
PATCH = ("diff --git a/app/x.py b/app/x.py\n--- a/app/x.py\n+++ b/app/x.py\n"
         "@@ -1,2 +1,2 @@\n-old\n+new\n context")


def _write_block(tool="mcp_file_write", body=PATCH):
    return f"{F4}tool:{tool}|🔐 file write: app/x.py|diff\n{body}\n{F4}"


def _replay(text):
    out = rewrite_tool_history([H(), A(text), H(), A("later")], elide_redundant=False, fold=False)
    return out[1]["content"]


def test_replayed_direct_write_carries_the_note_and_keeps_the_diff():
    txt = _replay("Writing.\n\n" + _write_block() + "\n\nDone; the diff above is applied.")
    assert thr.DIRECT_WRITE_NOTE in txt
    assert "direct write by the file_write tool" in txt
    assert "not a ```diff fence this response emitted" in txt
    # The record of the change is still there, right after the note.
    assert txt.index(thr.DIRECT_WRITE_NOTE) < txt.index("diff --git a/app/x.py")
    assert "+new" in txt
    # It sits inside the envelope, not in the prose.
    assert txt.index('‹tool_result') < txt.index(thr.DIRECT_WRITE_NOTE) < txt.index('‹/tool_result›')


def test_unprefixed_tool_name_and_write_file_alias_are_labelled_too():
    for tool in ("file_write", "write_file", "mcp_file_write"):
        assert thr.DIRECT_WRITE_NOTE in _replay(_write_block(tool) + "\n\nok")


def test_a_write_result_that_is_not_a_diff_is_left_alone():
    # Full-file writes report a JSON result, not a diff; nothing to disambiguate.
    txt = _replay(_write_block(body='{"success": true, "message": "Updated app/x.py"}') + "\n\nok")
    assert thr.DIRECT_WRITE_NOTE not in txt and '"success": true' in txt


def test_other_tools_with_diff_shaped_output_are_not_labelled():
    # A shell `git diff` is a read of a diff, not a direct write.
    txt = _replay("Look.\n\n" + _shell("git diff", PATCH) + "\n\n" + _big("x", 3))
    assert thr.DIRECT_WRITE_NOTE not in txt and "diff --git" in txt


def test_an_elided_write_body_is_not_double_labelled():
    assert thr.DIRECT_WRITE_NOTE not in thr.render_envelope(
        thr.find_tool_blocks(_write_block())[0], elision_note="[Ziya: elided]")


def test_prompt_orders_the_fence_before_the_direct_writes():
    from app.agents import prompts
    import inspect
    src = inspect.getsource(prompts)
    assert "emit every ```diff fence for a non-writable path\nFIRST, then make the direct writes" in src
    assert "A file_write result is a tool result, not a diff you\nemitted" in src
