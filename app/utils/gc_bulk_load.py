"""Building a large long-lived structure without a full collection per
quarter of growth.

CPython up to 3.13 collects its oldest generation when the objects promoted
into it since the last such collection reach a quarter of the number that
survived that one.  A collection of the oldest generation visits every
tracked object in the process and holds the GIL from start to end.  A
thread that builds a structure of millions of objects therefore runs one
each time the heap has grown by a quarter, each longer than the one before.

Stall reports of 2026-12-21: the thread hydrating the AST index ran
generation-2 collections of 3,841, 4,489 and 5,825 ms within 37 s, and in
each of them no ``to_thread`` job started for 5 to 7 s.  Measured here on a
4,385-file index (2.9 M tracked objects) loaded into a new process: 14
generation-2 collections, 1.12 s in total, the longest 0.23 s.

Inside ``bulk_load()`` the oldest generation is not collected.  The two
young generations still are, by every thread, so short-lived garbage is
freed as usual; cyclic garbage that has reached the oldest generation waits
until the block ends.

What the block alone does not remove: every collection of the oldest
generation after it visits the whole index again.  On a host whose index
held 66 M of the server's 72 M objects (2026-12-22) those were 10 to 16 s
each, 25 of them in one session (231 s), and nothing in the process ran
during any of them.  ``bulk_load(freeze=True)`` therefore ends with
``gc.freeze()``: every object alive at that moment moves to the permanent
generation, which collections do not visit (20 M objects: 1.10 s per full
collection before, under 1 ms after).  Reference counting still frees a
frozen object the moment nothing refers to it, so a replaced index is
freed as before.  What freezing gives up: an object alive at that moment
that later dies inside a reference cycle is not freed.  The index has one
cycle (the enhancer and its engine map), broken on eviction
(``ZiyaASTEnhancer.release``); other objects caught by a freeze are what
happens to be alive at an index load, which is once per project per
process.

Python 3.14.0 to 3.14.4 shipped an incremental collector that ignores the
third threshold; the block changes nothing there.  3.14.5 went back to the
generational collector of 3.13, so the block applies again from that
release on.
"""
from __future__ import annotations

import gc
import threading
from contextlib import contextmanager
from typing import Iterator, Optional, Tuple

# A count of young collections that is never reached.
NO_FULL_COLLECTION = 1 << 30

_lock = threading.Lock()
_depth = 0
_saved: Optional[Tuple[int, ...]] = None
# A block that asked for a freeze ended normally; the last block to leave
# freezes.
_freeze_due = False


def active() -> bool:
    """True while some thread is inside ``bulk_load()``."""
    return _depth > 0


def frozen_count() -> int:
    """Objects in the permanent generation (0 where gc.freeze is absent)."""
    try:
        return gc.get_freeze_count()
    except AttributeError:
        return 0


@contextmanager
def bulk_load(freeze: bool = False) -> Iterator[None]:
    """Hold off collections of the oldest generation for the block.

    Process-wide, because the collector's thresholds are.  Blocks may nest
    or overlap between threads: the thresholds found by the first to enter
    are restored when the last one leaves.  With ``freeze``, a block that
    ends normally has the heap frozen when the last block leaves (module
    docstring); a block that raised does not ask for it.
    """
    global _depth, _saved, _freeze_due
    with _lock:
        if _depth == 0:
            _saved = tuple(gc.get_threshold())
            gc.set_threshold(_saved[0], _saved[1], NO_FULL_COLLECTION)
        _depth += 1
    ok = False
    try:
        yield
        ok = True
    finally:
        with _lock:
            if ok and freeze:
                _freeze_due = True
            _depth -= 1
            if _depth == 0 and _saved is not None:
                gc.set_threshold(*_saved)
                _saved = None
                if _freeze_due:
                    _freeze_due = False
                    if hasattr(gc, "freeze"):
                        gc.freeze()
