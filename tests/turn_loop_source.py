"""Source text of the turn loop, for the tests that assert on it.

The loop was one function, ``StreamingToolExecutor._stream_with_tools_impl``
in ``app/streaming_tool_executor.py``.  It is now ``run_turn`` in
``app/agents/turn_loop/loop.py`` plus the phase functions it calls in the
sibling modules (design/stream-loop-decomposition.md).  Many tests pinned a
piece of the loop by reading that one function's text: an anchor, a slice
between two anchors, a count.

``run_turn_source`` gives those tests the loop as one function again, built
from the code that runs: each phase call in ``run_turn`` (and each handler
call inside a phase) is replaced by the body of what it calls, at the call's
indentation, a ``turn.flow = X`` / ``return``
pair becomes the ``continue`` / ``break`` / ``return`` the loop performs for
it, and the ``turn.`` in front of a shared value is dropped.  Those are the
three edits the split made, undone; nothing else differs from the files.
The executor is the parameter ``executor`` (it was ``self``).

New tests should call a phase or drive the loop
(tests/test_stream_loop_characterization.py) instead of reading text.
"""
import ast
import io
import re
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXECUTOR_PATH = ROOT / "app" / "streaming_tool_executor.py"
LOOP_PACKAGE = ROOT / "app" / "agents" / "turn_loop"
_NEXT_METHOD = re.compile(r"\n    (?:async )?def ")
_STATE = re.compile(r"(?<![\w.])turn\.(?=[A-Za-z_])")
_COPY = re.compile(r"^\s*turn\.(\w+) = \1$")
_FLOW = re.compile(r"^(\s*)turn\.flow = (CONTINUE|BREAK|RETURN)(.*)$")
# A phase or handler call (async for / await), or a call of a plain helper
# that takes only (executor, turn) and returns nothing.
_CALL = re.compile(r"^(\s*)(?:async for _event in |await )?(\w+)\(executor, turn(?:, [\w.]+)*\):?$")
_CHECK = re.compile(r"^\s*if turn\.flow is (?:CONTINUE|BREAK|RETURN):$")
_WORD = {"CONTINUE": "continue", "BREAK": "break", "RETURN": "return"}


def _string_interior_lines(text):
    """1-based numbers of the lines that lie inside a multi-line string."""
    frozen, starts = set(), []
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.STRING and tok.end[0] > tok.start[0]:
            frozen.update(range(tok.start[0] + 1, tok.end[0] + 1))
        elif tok.type == getattr(tokenize, "FSTRING_START", -1):
            starts.append(tok.start[0])
        elif tok.type == getattr(tokenize, "FSTRING_END", -1):
            first = starts.pop()
            if tok.end[0] > first:
                frozen.update(range(first + 1, tok.end[0] + 1))
    return frozen


def _undo(rows, frozen_flags):
    """Undo the split's edits to names and control flow in ``rows``."""
    out, i = [], 0
    while i < len(rows):
        row, frozen = rows[i], frozen_flags[i]
        if not frozen and _COPY.match(row):
            i += 1
            continue
        m = None if frozen else _FLOW.match(row)
        if m and i + 1 < len(rows) and rows[i + 1] == m.group(1) + "return":
            row = m.group(1) + _WORD[m.group(2)] + m.group(3)
            i += 1
        out.append(_STATE.sub("", row))
        i += 1
    return out


def _inline(rows, flags, bodies):
    """``rows`` with every phase or handler call replaced by the body of
    what it calls (which may call further handlers), at the call's
    indentation.  Returns the rows and their inside-a-string flags."""
    out, out_flags, i = [], [], 0
    while i < len(rows):
        row = rows[i]
        if not flags[i] and row.strip() == "turn.flow = None" and i + 1 < len(rows) \
                and _CALL.match(rows[i + 1]):
            i += 1
            continue
        call = None if flags[i] else _CALL.match(row)
        if call and call.group(2) in bodies:
            sub, sub_flags = _inline(*bodies[call.group(2)], bodies)
            indent = call.group(1)[4:]
            out += [indent + r if indent and not f and r.strip() else r for r, f in zip(sub, sub_flags)]
            out_flags += sub_flags
            i += 2 if row.rstrip().endswith(":") else 1          # the ``yield _event`` row
            while i + 1 < len(rows) and _CHECK.match(rows[i]):
                i += 2
            continue
        out.append(row)
        out_flags.append(flags[i])
        i += 1
    return out, out_flags


# Plain functions the hand split of complete_tool_call made, which the
# source-text tests read as calls.  Helpers made later by extract_block.py
# are inlined; these stay calls so that view does not change.
_KEPT_AS_CALLS = {"queue_tool_call"}


def _returns_a_value(fn):
    """True if ``fn`` itself (not a function nested in it) returns a value."""
    stack = list(fn.body)
    while stack:
        m = stack.pop()
        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(m, ast.Return) and m.value is not None:
            return True
        stack += [c for c in ast.iter_child_nodes(m)
                  if not isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))]
    return False


def _phase_bodies(package):
    bodies = {}
    for path in sorted(Path(package).glob("*.py")):
        if path.name == "loop.py":
            continue
        text = path.read_text(encoding="utf-8")
        lines, frozen = text.split("\n"), _string_interior_lines(text)
        for node in ast.parse(text).body:
            if isinstance(node, ast.FunctionDef):
                # A plain helper is inlined only when it takes (executor,
                # turn, ...) and returns no value: then its call is a whole
                # statement and its body can stand in its place.  Its further
                # parameters are the caller's locals passed under the same
                # names (.ziya/ste_decomp/extract_block.py --pass).
                if [a.arg for a in node.args.args][:2] != ["executor", "turn"] or _returns_a_value(node):
                    continue
                if node.name in _KEPT_AS_CALLS:
                    continue
            elif not isinstance(node, ast.AsyncFunctionDef):
                continue
            if [a.arg for a in node.args.args][:2] != ["executor", "turn"]:
                continue
            first = node.body[0].end_lineno          # the docstring
            nums = range(first + 1, node.end_lineno + 1)
            bodies[node.name] = ([lines[n - 1] for n in nums], [n in frozen for n in nums])
    return bodies


def run_turn_source(package=LOOP_PACKAGE) -> str:
    """The loop as one function (see the module docstring)."""
    package = Path(package)
    text = (package / "loop.py").read_text(encoding="utf-8")
    lines, frozen = text.split("\n"), _string_interior_lines(text)
    start = next(i for i, row in enumerate(lines) if row.startswith("async def run_turn("))
    rows = [row for row in lines[start:] if row != "    turn = TurnState()"]
    flags = [(start + i + 1) in frozen for i, row in enumerate(lines[start:])
             if row != "    turn = TurnState()"]
    return "\n".join(_undo(*_inline(rows, flags, _phase_bodies(package))))


def executor_module_source() -> str:
    """The executor module with the loop where its method is: everything a
    test that read ``streaming_tool_executor.py`` used to see, in the same
    order.  The method that now hands over to ``run_turn`` is followed by
    ``run_turn_source()``."""
    text = EXECUTOR_PATH.read_text(encoding="utf-8")
    marker = "    def _stream_with_tools_impl("
    at = text.index(marker)
    end = _NEXT_METHOD.search(text, at + len(marker)).start()
    return text[:end] + "\n\n" + run_turn_source() + text[end:]


def executor_class_source() -> str:
    """``executor_module_source`` from ``class StreamingToolExecutor`` on."""
    text = executor_module_source()
    return text[text.index("class StreamingToolExecutor"):]
