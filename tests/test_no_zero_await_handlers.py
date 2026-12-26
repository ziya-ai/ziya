"""
Repo-wide guard: no HTTP handler under app/api or app/routes may be a
zero-await ``async def``.

THE DEFECT CLASS.  A FastAPI handler declared ``async def`` that contains no
``await`` runs its entire body ON the asyncio event loop.  Nothing in it ever
yields, so for the handler's whole duration no other request in the process
is served.  In isolation that costs milliseconds.  Under startup load — two
background folder scans and two AST indexers, all CPU-bound Python holding
the GIL in bursts — even a tiny disk read inside such a coroutine parks the
loop for seconds, because the loop thread cannot get the GIL back to finish
the read.  The size of the I/O does not matter: a 252 KB skill-store read
stalled the loop as badly as a 483 MB run-record read.

The log shape is "nothing, then everything at once": a stretch with no
requests completing, followed by a burst of them all finishing within a few
hundred milliseconds as soon as the parked coroutine returns.  On
2026-10-09 the stall watchdog's dumps attributed six such stalls to
specific handlers (chats, task_runs, bench, task_cards, folder_routes,
ast_routes) plus the embedding backfill, and a sweep then found ~147 more
handlers of the same shape across ~28 files.  They were converted together.

THE REMEDY.  Make the handler plain ``def`` — Starlette dispatches it to its
AnyIO worker threadpool, off the loop — or, when the handler genuinely needs
the running loop, keep ``async def`` and move the blocking call into
``await asyncio.to_thread(...)``.

This test exists so that a 148th instance cannot land unnoticed.  The
per-module guards (tests/test_*_not_event_loop_blocking.py) pin the modules
that were fixed; this one covers every module, including ones that do not
exist yet.

THE INDIRECT FORM.  Counting the awaits written in the handler misses a
handler whose only await is a coroutine in the same module that awaits
nothing: the chain still never leaves the loop.  ``update_model_settings``
had that shape and stalled the server on 2026-12-03 while passing the check
above.  ``_never_suspending_handlers`` follows such awaits.
"""

import ast
from pathlib import Path

from tests.test_chat_api_not_event_loop_blocking import (
    _ON_LOOP_BY_DESIGN as _CHATS_ON_LOOP_BY_DESIGN, _route_handlers,
)

REPO = Path(__file__).resolve().parent.parent
SCAN_DIRS = [REPO / "app" / "api", REPO / "app" / "routes"]

MIN_FILES = 20
MIN_HANDLERS = 150

# Handlers that are ``async def`` with no await on purpose: they read and
# write memory only and must run on the event loop.  One list, kept where
# each entry is explained and checked (the per-module guard for
# app/api/chats.py); an entry is exempt in the file it was written for only.
ON_LOOP_BY_DESIGN = {("app/api/chats.py", name) for name in _CHATS_ON_LOOP_BY_DESIGN}


def _scan():
    """Return (files_scanned, handlers, offenders).

    handlers is ``[(relpath, name, lineno, is_async, n_awaits)]``; offenders
    is the subset that are ``async def`` with zero awaits.  Files that do not
    parse are skipped (they would fail their own import tests anyway).
    """
    files = 0
    handlers = []
    for d in SCAN_DIRS:
        for path in sorted(d.rglob("*.py")):
            try:
                found = _route_handlers(path.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            files += 1
            rel = path.relative_to(REPO).as_posix()
            handlers.extend((rel, *h) for h in found)
    offenders = [h for h in handlers
                 if h[3] and h[4] == 0 and (h[0], h[1]) not in ON_LOOP_BY_DESIGN]
    return files, handlers, offenders


def test_no_zero_await_async_handlers_anywhere():
    files, handlers, offenders = _scan()
    assert files >= MIN_FILES, (
        f"only scanned {files} files under app/api and app/routes; the "
        f"directory layout has probably changed and this guard is blind"
    )
    assert len(handlers) >= MIN_HANDLERS, (
        f"only found {len(handlers)} route handlers in {files} files; the "
        f"decorator detection has probably broken and this guard is vacuous"
    )
    assert offenders == [], (
        "These HTTP handlers are 'async def' but await nothing, so their "
        "body runs ON the event loop and blocks every other request while "
        "it runs (seconds, under startup GIL contention):\n"
        + "\n".join(f"  {p}:{ln} {name}" for p, name, ln, _a, _n in offenders)
        + "\n\nRemedy: make the handler plain 'def' (Starlette runs it in its "
        "threadpool), or, if it truly needs the running loop, keep 'async "
        "def' and wrap the blocking call in 'await asyncio.to_thread(...)'."
    )


def test_on_loop_exemptions_name_real_zero_await_handlers(monkeypatch):
    """An exemption that no longer matches a zero-await ``async def`` handler
    is stale and must be removed; and with the exemptions lifted the scan
    reports exactly those handlers, so the exemption is what passes them."""
    import tests.test_no_zero_await_handlers as me
    exempt = set(ON_LOOP_BY_DESIGN)
    assert exempt, "no exemptions left: drop this test and the list"
    monkeypatch.setattr(me, "ON_LOOP_BY_DESIGN", set())
    _files, _handlers, offenders = _scan()
    assert {(p, name) for p, name, _ln, _a, _n in offenders} == exempt


def test_detector_flags_a_synthetic_zero_await_handler():
    """Guard the guard: the detector must flag the exact pattern."""
    src = (
        "router = None\n"
        "@router.get('/x')\n"
        "async def blocking_handler():\n"
        "    return open('f').read()\n"
    )
    assert _route_handlers(src) == [("blocking_handler", 3, True, 0)]


def test_detector_passes_plain_def_and_awaiting_coroutine():
    src = (
        "import asyncio\n"
        "router = None\n"
        "@router.get('/a')\n"
        "def fine():\n"
        "    return open('f').read()\n"
        "@router.post('/b')\n"
        "async def offloaded():\n"
        "    return await asyncio.to_thread(open, 'f')\n"
    )
    got = {n: (a, w) for n, _ln, a, w in _route_handlers(src)}
    assert got == {"fine": (False, 0), "offloaded": (True, 1)}


# -- the indirect form --------------------------------------------------------

def _own_nodes(fn):
    """AST nodes of ``fn``'s body, not descending into nested functions."""
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        yield node
        stack.extend(
            child for child in ast.iter_child_nodes(node)
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        )


def _never_suspending_handlers(source: str):
    """Return ``[(name, lineno)]`` for async handlers that cannot reach a
    real await.

    An ``await`` of a coroutine defined at module level in the same file
    counts only if that coroutine can itself reach one, followed to any
    depth.  Anything else that is awaited (``asyncio.to_thread``, a method,
    an imported coroutine) is taken to suspend, as is ``async for``.
    ``async with`` is not counted: taking a lock does not move the body off
    the loop.
    """
    tree = ast.parse(source)
    coroutines = {n.name: n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)}

    def suspends(fn, seen=()):
        if fn.name in seen:
            return False
        for node in _own_nodes(fn):
            if isinstance(node, ast.AsyncFor):
                return True
            if isinstance(node, ast.Await):
                call = node.value
                local = (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                         and coroutines.get(call.func.id))
                if not local or suspends(local, seen + (fn.name,)):
                    return True
        return False

    handlers = {(name, lineno) for name, lineno, is_async, _n in _route_handlers(source)
                if is_async}
    return sorted(
        (node.name, node.lineno) for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and (node.name, node.lineno) in handlers and not suspends(node)
    )


def test_no_handler_awaits_only_coroutines_that_never_suspend():
    files = 0
    offenders = []
    for d in SCAN_DIRS:
        for path in sorted(d.rglob("*.py")):
            try:
                found = _never_suspending_handlers(path.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            files += 1
            rel = path.relative_to(REPO).as_posix()
            offenders.extend((rel, name, lineno) for name, lineno in found)
    assert files >= MIN_FILES, f"only scanned {files} files; this guard is blind"
    # A handler with no await at all is reported by the direct test above.
    direct = {(p, name, ln) for p, name, ln, _a, _n in _scan()[2]}
    offenders = [o for o in offenders
                 if o not in direct and (o[0], o[1]) not in ON_LOOP_BY_DESIGN]
    assert offenders == [], (
        "These HTTP handlers await only coroutines in their own module that "
        "never suspend (or only take an 'async with'), so the whole chain "
        "runs ON the event loop:\n"
        + "\n".join(f"  {p}:{ln} {name}" for p, name, ln in offenders)
        + "\n\nRemedy: move the synchronous body into a plain function and "
        "'await asyncio.to_thread(...)' it from the coroutine."
    )


_LOCKED_SHAPE = (
    "import asyncio\n"
    "router = None\n"
    "_lock = asyncio.Lock()\n"
    "@router.post('/settings')\n"
    "async def update(settings):\n"
    "    async with _lock:\n"
    "        return await _update_locked(settings)\n"
    "async def _update_locked(settings):\n"
    "    BODY\n"
)


def test_indirect_detector_flags_the_model_settings_shape():
    src = _LOCKED_SHAPE.replace("BODY", "return reinitialise(settings)")
    assert _never_suspending_handlers(src) == [("update", 5)]
    # The direct check counts the 'async with' and the await and passes it.
    assert _route_handlers(src) == [("update", 5, True, 2)]


def test_indirect_detector_passes_once_the_chain_offloads():
    src = _LOCKED_SHAPE.replace(
        "BODY", "return await asyncio.to_thread(reinitialise, settings)")
    assert _never_suspending_handlers(src) == []


def test_indirect_detector_follows_chains_and_survives_recursion():
    src = (
        "import asyncio\n"
        "router = None\n"
        "@router.get('/chain')\n"
        "async def chain():\n"
        "    return await _hop()\n"
        "async def _hop():\n"
        "    return await _leaf()\n"
        "async def _leaf():\n"
        "    return open('f').read()\n"
        "@router.get('/loop')\n"
        "async def loop(n):\n"
        "    return await _again(n)\n"
        "async def _again(n):\n"
        "    return await _again(n - 1) if n else 0\n"
        "@router.get('/lock-only')\n"
        "async def lock_only():\n"
        "    async with _lock:\n"
        "        return open('f').read()\n"
        "@router.get('/method')\n"
        "async def method(request):\n"
        "    return await request.json()\n"
        "@router.get('/sync')\n"
        "def sync():\n"
        "    return open('f').read()\n"
    )
    assert _never_suspending_handlers(src) == [("chain", 4), ("lock_only", 16), ("loop", 11)]
