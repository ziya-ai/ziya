"""
In-memory candidate filter for chat search.

Search (app/storage/chat_search.py) used to open, decrypt and parse every
chat file in scope on every query: ~9 s for an all-projects search over
2,350 chats / 1.5 GB, and several overlapping searches (one per debounced
keystroke) pushed each past the browser's 25 s deadline, after which the
client silently fell back to a partial IndexedDB scan.

This module keeps, per chat file, a bitmap of the character trigrams its
searchable text contains.  A query is reduced to the trigrams it must
contain; only chats whose bitmap has all of them are opened and run through
the unchanged matcher.  So the filter decides *which files to read*, never
*what matches*: results are identical to a full scan, provided the filter
never drops a chat that would match.  That guarantee rests on:

  * Trigrams are taken over the alphabet ``[a-z0-9_]`` after case folding.
    A query trigram comes from a run of those characters in the query; the
    whitespace-tolerant pattern (compile_query) matches each query token as
    contiguous text, so the same run, and so the same trigram, is in the
    document.  Characters outside the alphabet only ever drop trigrams from
    the query, which widens the candidate set.
  * Folding matches ``re.IGNORECASE`` for every non-ASCII character it
    equates with an ASCII one (KELVIN SIGN, LONG S, dotted/dotless I).
  * Case-sensitive searches use the same folded filter: a superset.
  * A query with no usable trigram (only punctuation, or tokens shorter
    than three characters) returns None and the caller does a full scan.

Trigrams alone stop discriminating once a chat is large: a multi-megabyte
conversation holds nearly every common trigram, so a two-word phrase passed
93% of a 472 MB project's bytes and a string that occurs nowhere still had
about 100 MB parsed and matched.  Each chat therefore also has a Bloom
filter of its 5-grams, taken over the same alphabet plus one character for
a whitespace run, so a gram can span the gap between two words.  The same
argument holds: the pattern matches a query's words as contiguous text
separated by whitespace runs, so every 5-gram of the query with its
whitespace runs written as single spaces is a 5-gram of a matching chat's
text normalised the same way.  A Bloom filter can only pass a chat it
should have dropped.  It is built with numpy; without numpy only the
trigram bitmap is kept.

What is held: per chat, the file's (mtime_ns, size), project id, active
flag, a 6,332-byte bitmap and a Bloom filter of 128 bytes to 1 MB sized to
the text (about 4% of the text's size in total; 29.7 MB for a 472 MB
project, where the bitmaps alone were 11.6 MB).  No message text is kept.  Each search
re-stats the files in scope and re-indexes the ones that changed, so writes
by other processes sharing the Ziya home are picked up without hooks.  The
index is built on first use, under a lock, so concurrent searches wait for
one build instead of each scanning everything.

Kill switch: ``ZIYA_DISABLE_CHAT_SEARCH_INDEX=1``.
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from app.utils.logging_utils import logger

try:
    import numpy as _np
except Exception:  # noqa: BLE001 - the index works without it, less selectively
    _np = None

_ALPHA = "abcdefghijklmnopqrstuvwxyz0123456789_"
_A = len(_ALPHA)
N_TRIGRAMS = _A ** 3
BITMAP_BYTES = (N_TRIGRAMS + 7) // 8
_CH = {c: i for i, c in enumerate(_ALPHA)}

# Non-ASCII characters re.IGNORECASE treats as equal to an ASCII letter.
_FOLD = str.maketrans({"\u212a": "k", "\u017f": "s", "\u0130": "i", "\u0131": "i"})
_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")


_FOLD_CHARS = ("\u212a", "\u017f", "\u0130", "\u0131")


def _fold_chars(text: str) -> str:
    # str.translate with a dict table is a per-character Python-level lookup
    # (~20 ms per MB); over a 400 MB project that was 60% of the first-use
    # index build and pushed it past the browser's 25 s search deadline.
    # The four characters it maps are almost never present, and a substring
    # probe for each is a C-speed scan.
    if any(c in text for c in _FOLD_CHARS):
        text = text.translate(_FOLD)
    return text


def _fold(text: str) -> str:
    return _fold_chars(text).lower()


def _trigram_codes(tokens) -> Set[int]:
    tris = {t[i:i + 3] for t in tokens for i in range(len(t) - 2)}
    ch = _CH
    return {(ch[t[0]] * _A + ch[t[1]]) * _A + ch[t[2]] for t in tris}


def query_codes(query: str) -> List[int]:
    """Trigram codes every matching chat must contain (empty: no filter)."""
    return sorted(_trigram_codes(_TOKEN_RE.findall(_fold(query or ""))))


def _py_bitmap(text: str) -> bytes:
    bm = bytearray(BITMAP_BYTES)
    for c in _trigram_codes(set(_TOKEN_RE.findall(_fold(text)))):
        bm[c >> 3] |= 1 << (c & 7)
    return bytes(bm)


# 5-gram Bloom filter.  The alphabet is _ALPHA plus one class for a
# whitespace run.
GRAM = 5
_SPACE = _A
_GA = _A + 1
_INVALID = 255
# One bit per this many bytes of text, rounded up to a power of two.  About
# 7% of a chat's characters start a distinct 5-gram, so this is 4 to 8 bits
# per gram.  The size is not capped low: the largest chats hold most of a
# project's bytes (the top 100 of 1,837 held 40%), and a 32 KB cap left
# their filters full, which passed 18% of the bytes for a query that one
# megabyte per chat brings to 7%.
BLOOM_BYTES_PER_BIT = 4
BLOOM_MIN_LOG2 = 10
BLOOM_MAX_LOG2 = 23
_MUL = 2654435761
# Text is processed this many bytes at a time, so indexing a 24 MB chat
# allocates a few megabytes of work arrays, not several hundred.
_CHUNK = 1 << 20
# What str.isspace, and so the pattern's \s, accepts.
ASCII_WS = "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f "
NON_ASCII_WS = ("\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
                "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000")
_NON_ASCII_WS_RE = re.compile("[" + NON_ASCII_WS + "]")
_CLASS = {c: i for i, c in enumerate(_ALPHA)}
_CLASS[" "] = _SPACE

if _np is not None:
    _LUT = _np.full(256, _INVALID, dtype=_np.uint8)
    for _i, _c in enumerate(_ALPHA):
        _LUT[ord(_c)] = _i
        # Upper case folds here; str.lower() over the whole text cost more
        # than everything else in the build.  The only characters outside
        # ASCII that lower-case to one in the alphabet are in _FOLD.
        _LUT[ord(_c.upper())] = _i
    for _c in ASCII_WS:
        _LUT[ord(_c)] = _SPACE


def gram_codes(query: str) -> List[int]:
    """5-gram codes every matching chat must contain (empty: no filter)."""
    cls = [_CLASS.get(ch) for ch in " ".join(_fold(query or "").split())]
    out = set()
    for i in range(len(cls) - GRAM + 1):
        code = 0
        for x in cls[i:i + GRAM]:
            if x is None:
                break
            code = code * _GA + x
        else:
            out.add(code)
    return sorted(out)


def _bloom_log2(n_bytes: int) -> int:
    want = max(1, n_bytes // BLOOM_BYTES_PER_BIT - 1).bit_length()
    return min(BLOOM_MAX_LOG2, max(BLOOM_MIN_LOG2, want))


def _bloom_bit(code: int, log2: int) -> int:
    return ((code * _MUL) & 0xFFFFFFFF) >> (32 - log2)


def _np_signature(text: str) -> Tuple[bytes, bytes]:
    np = _np
    text = _fold_chars(text)
    if not text.isascii() and _NON_ASCII_WS_RE.search(text):
        text = _NON_ASCII_WS_RE.sub(" ", text)
    c = _LUT[np.frombuffer(text.encode("utf-8", "surrogatepass"), dtype=np.uint8)]
    space = c == _SPACE
    if space.any():
        # One class per whitespace run, as the query's runs become one space.
        keep = np.ones(len(c), dtype=bool)
        keep[1:] = ~(space[1:] & space[:-1])
        c = c[keep]
    n = len(c)
    tri = np.zeros(BITMAP_BYTES * 8, dtype=np.uint8)
    log2 = _bloom_log2(n)
    bloom = np.zeros(1 << log2, dtype=np.uint8)
    mul, shift, ga = np.uint32(_MUL), np.uint32(32 - log2), np.uint32(_GA)
    for lo in range(0, max(n - 2, 0), _CHUNK):
        w = c[lo:lo + _CHUNK + GRAM - 1]
        k = len(w) - 2
        if k > 0:
            a, b, d = w[:k], w[1:k + 1], w[2:k + 2]
            ok = (a < _A) & (b < _A) & (d < _A)
            code = (a.astype(np.uint32) * _A + b) * _A + d
            tri[code[ok]] = 1
        k = len(w) - GRAM + 1
        if k > 0:
            code = np.zeros(k, dtype=np.uint32)
            ok = np.ones(k, dtype=bool)
            for j in range(GRAM):
                part = w[j:j + k]
                ok &= part != _INVALID
                code = code * ga + part
            bloom[(code[ok] * mul) >> shift] = 1
    return (np.packbits(tri, bitorder="little").tobytes(),
            np.packbits(bloom, bitorder="little").tobytes())


def text_signature(text: str) -> Tuple[bytes, Optional[bytes]]:
    """(trigram bitmap, 5-gram Bloom filter or None) of a chat's text."""
    if _np is None:
        return _py_bitmap(text), None
    return _np_signature(text)


def text_bitmap(text: str) -> bytes:
    return text_signature(text)[0]


def bloom_may_contain(bloom: bytes, codes) -> bool:
    log2 = len(bloom).bit_length() + 2
    for code in codes:
        h = _bloom_bit(code, log2)
        if not bloom[h >> 3] & (1 << (h & 7)):
            return False
    return True


def chat_text(data: dict) -> str:
    """The text _search_one_chat matches against: title plus message bodies."""
    from app.storage.chat_search import _to_searchable_text
    parts = [data.get("title") if isinstance(data.get("title"), str) else ""]
    messages = data.get("messages")
    if isinstance(messages, list):
        for m in messages:
            if isinstance(m, dict):
                parts.append(_to_searchable_text(m.get("content")))
    return "\n".join(parts)


@dataclass
class _Entry:
    project_id: str
    stamp: Tuple[int, int]
    active: bool
    bitmap: Optional[bytes]     # None: the file could not be read
    failed_at: float = 0.0
    bloom: Optional[bytes] = None   # None: built without numpy


# An unreadable file (no decryption key, a write in progress) is retried
# after this long, or at once if it changes.  Not retrying at all would hide
# it for the server's lifetime if the key becomes reachable later; retrying
# on every search re-read 2,283 encrypted files per query (~0.6 s) on a
# server without the key.
UNREADABLE_RETRY_S = 60.0


def _is_chat_file(name: str) -> bool:
    return (name.endswith(".json") and not name.startswith("_")
            and not name.endswith(".bindings.json"))


class ChatSearchIndex:
    def __init__(self) -> None:
        self._entries: Dict[str, _Entry] = {}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._entries)

    def memory_bytes(self) -> int:
        return sum(BITMAP_BYTES + len(e.bloom or b"")
                   for e in self._entries.values() if e.bitmap)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def _refresh(self, projects_dir: Path, project_id: str,
                 all_projects: bool) -> List[str]:
        """Bring the entries in scope up to date; return their keys."""
        from app.storage.chat_search import _read_chat_data
        if all_projects:
            dirs = [d for d in projects_dir.iterdir() if d.is_dir()]
        else:
            d = projects_dir / project_id
            dirs = [d] if d.is_dir() else []
        in_scope: List[str] = []
        prefixes = []
        n_read = 0
        now = time.monotonic()
        for proj_dir in dirs:
            chats = proj_dir / "chats"
            prefixes.append(str(chats) + os.sep)
            if not chats.is_dir():
                continue
            with os.scandir(chats) as it:
                for de in it:
                    if not _is_chat_file(de.name):
                        continue
                    try:
                        st = de.stat()
                    except OSError:
                        continue
                    key = de.path
                    stamp = (st.st_mtime_ns, st.st_size)
                    cur = self._entries.get(key)
                    stale = cur is None or cur.stamp != stamp or (
                        cur.bitmap is None
                        and now - cur.failed_at > UNREADABLE_RETRY_S)
                    if stale:
                        # A pause on the paced warm-up thread; nothing elsewhere.
                        from app.utils.background_pace import checkpoint
                        checkpoint()
                        n_read += 1
                        data = _read_chat_data(Path(key))
                        if data:
                            bitmap, bloom = text_signature(chat_text(data))
                            cur = _Entry(proj_dir.name, stamp,
                                         data.get("isActive") is not False,
                                         bitmap, bloom=bloom)
                        else:
                            # Excluded, as the full scan skips it too.
                            cur = _Entry(proj_dir.name, stamp, False, None, now)
                        self._entries[key] = cur
                    in_scope.append(key)
        # Drop entries for files that no longer exist in the scanned dirs.
        live = set(in_scope)
        for key in [k for k in self._entries
                    if k not in live and any(k.startswith(p) for p in prefixes)]:
            del self._entries[key]
        if n_read:
            logger.debug(f"chat_search_index: (re)indexed {n_read} file(s); "
                         f"{len(self._entries)} entries, "
                         f"{self.memory_bytes() / 1e6:.1f} MB")
        return in_scope

    def candidates(self, ziya_home: Path, project_id: str, all_projects: bool,
                   query: str) -> Optional[List[Tuple[str, Path]]]:
        """(project_id, path) of chats that may match, or None for no filter."""
        codes = query_codes(query)
        grams = gram_codes(query)
        if not codes and not grams:
            return None
        projects_dir = ziya_home / "projects"
        if not projects_dir.exists():
            return []
        t0 = time.perf_counter()
        probes = [(c >> 3, 1 << (c & 7)) for c in codes]
        gram_probes: Dict[int, list] = {}    # by Bloom filter length
        out: List[Tuple[str, Path]] = []
        with self._lock:
            keys = self._refresh(projects_dir, project_id, all_projects)
            for key in keys:
                e = self._entries[key]
                if not e.active or e.bitmap is None:
                    continue
                bm = e.bitmap
                if not all(bm[i] & b for i, b in probes):
                    continue
                bl = e.bloom
                if grams and bl is not None:
                    gp = gram_probes.get(len(bl))
                    if gp is None:
                        log2 = len(bl).bit_length() + 2
                        bits = {_bloom_bit(g, log2) for g in grams}
                        gp = gram_probes[len(bl)] = [
                            (h >> 3, 1 << (h & 7)) for h in bits]
                    if not all(bl[i] & b for i, b in gp):
                        continue
                out.append((e.project_id, Path(key)))
        logger.debug(f"chat_search_index: {len(out)}/{len(keys)} candidates for "
                     f"{query!r} in {(time.perf_counter() - t0) * 1000:.0f}ms")
        return out

    def warm(self, projects_dir: Path, project_id: str) -> int:
        """Index one project's chats ahead of the first search (the startup
        warm-up).  One project per lock hold, so a search arriving
        meanwhile waits for one project, not every one.  Returns the
        number of chats in scope."""
        with self._lock:
            return len(self._refresh(projects_dir, project_id, False))


_INDEX = ChatSearchIndex()


def is_enabled() -> bool:
    return os.environ.get("ZIYA_DISABLE_CHAT_SEARCH_INDEX", "").strip().lower() \
        not in ("1", "true", "yes")


def candidate_files(ziya_home: Path, project_id: str, all_projects: bool,
                    query: str) -> Optional[List[Tuple[str, Path]]]:
    """Module entry point; None means "no filter, scan everything"."""
    if not is_enabled():
        return None
    try:
        return _INDEX.candidates(ziya_home, project_id, all_projects, query)
    except Exception as e:
        logger.warning(f"chat_search_index unavailable, full scan: {e}")
        return None


def get_index() -> ChatSearchIndex:
    return _INDEX
