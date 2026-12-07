"""
Disk-based AST cache.

Persists per-file AST data to .ziya/ast_cache/ so that unchanged files
don't need to be re-parsed on subsequent startups.  Each project gets its
own cache file, keyed by a hash of the absolute project root.

Cache format (gzipped JSON):
    {
        "version": 3,
        "files": {
            "<abs_path>": {
                "mtime": <float>,
                "size":  <int>,
                "ast":   <dict>          # UnifiedAST.to_compact() output
            }
        }
    }
"""

import gzip
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

from app.utils.logging_utils import logger

# 3: per-file ASTs in the compact form with a per-file attribute table
# (UnifiedAST.to_compact).  A cache of another version is discarded and
# the project is re-indexed once.
CACHE_VERSION = 3


def _cache_dir() -> Path:
    """Return (and create) the ast_cache directory under .ziya/."""
    home = Path(os.environ.get("ZIYA_HOME", Path.home() / ".ziya"))
    d = home / "ast_cache"
    d.mkdir(parents=True, exist_ok=True)
    # Restrict to owner-only; cache entries carry absolute file paths and
    # full parsed AST structure for the project [PenPal #106, CWE-200].
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _cache_path(project_root: str) -> Path:
    """Deterministic cache file for a project root."""
    h = hashlib.sha256(project_root.encode()).hexdigest()[:16]
    return _cache_dir() / f"{h}.json.gz"


_WS = " \t\n\r"
_raw_decode = json.JSONDecoder().raw_decode


def _skip_ws(s: str, i: int) -> int:
    while s[i] in _WS:
        i += 1
    return i


def _iter_entries(s: str):
    """Yield ``(path, entry)`` from the cache document, one entry at a time.

    ``json.load`` on the whole document is a single C call that holds the
    GIL until it returns (2.5 s for a 343 MB cache), during which the event
    loop cannot run even though this is a background thread.  Decoding each
    entry with its own call lets other threads take the GIL between
    entries, and a consumer that drops each entry after use never holds
    the whole parsed cache.  Yields nothing for another cache version;
    raises on malformed or truncated input.
    """
    i = _skip_ws(s, 0)
    if s[i] != "{":
        raise ValueError("AST cache is not a JSON object")
    i = _skip_ws(s, i + 1)
    version = None
    held = None  # entries read before the version was known
    while s[i] != "}":
        key, i = _raw_decode(s, i)
        i = _skip_ws(s, i)
        if s[i] != ":":
            raise ValueError("AST cache: expected ':'")
        i = _skip_ws(s, i + 1)
        if key == "files" and s[i] == "{":
            if version is None:
                held = []
            elif version != CACHE_VERSION:
                logger.debug("AST cache version mismatch, discarding")
                return
            i = _skip_ws(s, i + 1)
            while s[i] != "}":
                fpath, i = _raw_decode(s, i)
                i = _skip_ws(s, i)
                if s[i] != ":":
                    raise ValueError("AST cache: expected ':'")
                entry, i = _raw_decode(s, _skip_ws(s, i + 1))
                if held is None:
                    yield fpath, entry
                else:
                    held.append((fpath, entry))
                i = _skip_ws(s, i)
                if s[i] == ",":
                    i = _skip_ws(s, i + 1)
            i += 1
        else:
            value, i = _raw_decode(s, i)
            if key == "version":
                version = value
        i = _skip_ws(s, i)
        if s[i] == ",":
            i = _skip_ws(s, i + 1)
    if held is not None:
        if version != CACHE_VERSION:
            logger.debug("AST cache version mismatch, discarding")
            return
        yield from held


def _read_text(project_root: str) -> Optional[str]:
    path = _cache_path(project_root)
    if not path.exists():
        return None
    with gzip.open(path, "rb") as f:
        return f.read().decode("utf-8")


def iter_cache(project_root: str):
    """Yield ``(abs_path, entry)`` for each file in the cache of
    *project_root*, decoding one entry at a time.

    Use this to build an index: the parsed form of a large cache is
    several times the size of the index built from it, and a caller that
    keeps only what it builds from each entry never holds more than one.
    A missing cache or one of another version yields nothing.  A cache
    damaged part-way yields the entries before the damage and stops.
    """
    try:
        text = _read_text(project_root)
    except Exception as e:
        logger.debug(f"AST cache load failed ({e}), will re-index")
        return
    if text is None:
        return
    try:
        yield from _iter_entries(text)
    except Exception as e:
        logger.debug(f"AST cache unreadable past this point ({e}); the rest will be re-indexed")


def load_cache(project_root: str) -> Dict[str, Any]:
    """
    Load the whole AST cache for *project_root* into one dict.

    Returns a dict mapping absolute file paths to
    ``{"mtime": float, "size": int, "ast": dict}``.
    Returns an empty dict on miss, corruption, or version mismatch.
    Indexing uses ``iter_cache`` instead, which does not hold every entry.
    """
    try:
        text = _read_text(project_root)
        return dict(_iter_entries(text)) if text is not None else {}
    except Exception as e:
        logger.debug(f"AST cache load failed ({e}), will re-index")
        return {}


def save_cache(project_root: str, file_entries: Dict[str, Any]) -> None:
    """
    Persist the AST cache for *project_root*.

    *file_entries* maps absolute paths to
    ``{"mtime": float, "size": int, "ast": dict}``.  Only ``items()`` and
    ``len()`` are used, and each entry is written before the next is asked
    for, so a caller can build entries on demand.
    """
    path = _cache_path(project_root)
    # Written beside the cache and renamed over it: a reader (the server
    # loading what the index worker wrote, another server) sees the old
    # cache or the new one, never part of one, and drops no files because
    # of a cache cut short.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        start = time.monotonic()
        # One json.dumps per entry: the C encoder (json.dump to a file uses
        # the much slower pure-Python one), without holding the GIL for the
        # whole document.
        dumps = json.dumps
        from app.utils.background_pace import checkpoint
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=3) as f:
            f.write('{"version":%d,"files":{' % CACHE_VERSION)
            first = True
            for file_path, entry in file_entries.items():
                checkpoint()
                f.write(("" if first else ",") + dumps(file_path) + ":"
                        + dumps(entry, separators=(",", ":")))
                first = False
            f.write("}}")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        elapsed = time.monotonic() - start
        size_kb = path.stat().st_size / 1024
        logger.info(
            f"AST cache saved: {len(file_entries)} files, "
            f"{size_kb:.0f} KB, {elapsed:.1f}s"
        )
    except Exception as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        logger.warning(f"AST cache save failed: {e}")


def is_fresh(entry: Dict[str, Any], file_path: str) -> bool:
    """
    Check whether a cache entry is still valid for the file on disk.

    Compares mtime and size — cheap stat() vs expensive parse.
    """
    try:
        st = os.stat(file_path)
        return (
            abs(st.st_mtime - entry.get("mtime", 0)) < 0.01
            and st.st_size == entry.get("size", -1)
        )
    except OSError:
        return False
