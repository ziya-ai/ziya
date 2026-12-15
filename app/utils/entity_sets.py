"""
Named entity sets (design/data-reuse-spec.md §5, contract C16).

An entity set is a named, versioned list of ids (hosts, devices, tenants)
that a conversation saves once and then cites by reference instead of
re-pasting or re-parsing it: ``@name`` means the latest version,
``@name@vN`` pins version N.

Storage (C16)::

    store_root()/entity_sets/<proj16>/<name>/v<n>.json
    <proj16> = sha256(canonical_root(project_root))[:16]

Each version file is immutable: it is created exclusively (a second writer
of the same version gets ``FileExistsError``) and never rewritten.  A save
whose ids, kind and note equal the latest version's returns that version
with ``unchanged: true`` instead of creating a new one.  There is no
delete in v1.

Slice 1 resolves ``@name`` in ``analyze.inputs`` only; the remaining
resolution sites land with the partitioned-dataset work.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
KIND_RE = re.compile(r"^[a-z_]{1,32}$")
REF_RE = re.compile(r"^@([a-z][a-z0-9_]{0,63})(?:@v(\d+))?$")
_VERSION_FILE_RE = re.compile(r"^v(\d+)\.json$")

MAX_IDS = 1_000_000
MAX_ID_CHARS = 512
MAX_NOTE_CHARS = 2000
_SAVE_ATTEMPTS = 20


class EntitySetError(ValueError):
    """User-facing entity-set error (bad name, unknown set or version)."""


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

def canonical_root(project_root: Any) -> str:
    """The project root as the file system spells it.

    Symlinks are resolved; on macOS the on-disk letter case is taken from
    the file system (``realpath`` keeps the case that was typed, so ``MyProj``
    and ``myproj`` were one directory with two keys); Unicode is NFC.
    """
    real = os.path.realpath(str(project_root))
    try:
        import fcntl
        getpath = getattr(fcntl, "F_GETPATH", None)
        if getpath is not None:
            fd = os.open(real, os.O_RDONLY)
            try:
                raw = fcntl.fcntl(fd, getpath, b"\0" * 1024)
                real = raw.split(b"\0", 1)[0].decode("utf-8", "surrogateescape") or real
            finally:
                os.close(fd)
    except (ImportError, OSError, ValueError):
        pass                      # not macOS, or the directory is gone: realpath stands
    return unicodedata.normalize("NFC", real)


def project_key(project_root: Any) -> str:
    """``sha256(canonical_root(project_root))[:16]``: the one project key
    for entity sets and datasets (design/dataset-reuse.md, section 5)."""
    if not project_root:
        raise EntitySetError("Entity sets need a project root.")
    return hashlib.sha256(canonical_root(project_root).encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _root(project_root: Any) -> Path:
    from app.utils.dataset_store import store_root
    return store_root() / "entity_sets" / project_key(project_root)


def _check_name(name: Any) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise EntitySetError(
            f"Invalid entity-set name {name!r}: lowercase letter first, then up to 63 "
            "lowercase letters, digits or underscores.")
    return name


def _set_dir(project_root: Any, name: str) -> Path:
    return _root(project_root) / _check_name(name)


def _versions(set_dir: Path) -> List[int]:
    if not set_dir.is_dir():
        return []
    out = []
    for p in set_dir.iterdir():
        m = _VERSION_FILE_RE.match(p.name)
        if m:
            out.append(int(m.group(1)))
    return sorted(out)


def _read_version(set_dir: Path, version: int) -> Dict[str, Any]:
    path = set_dir / f"v{int(version)}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise EntitySetError(
            f"Entity set {set_dir.name!r} has no version {version}.") from None
    except (OSError, ValueError) as e:
        raise EntitySetError(f"Entity set {set_dir.name!r} v{version} is unreadable: {e}") from None


# --------------------------------------------------------------------------- #
# Ids
# --------------------------------------------------------------------------- #

def normalize_ids(ids: Iterable[Any]) -> List[str]:
    """Sorted, unique, non-empty strings.  Ints become their decimal text;
    bools, floats, None and nested values are refused."""
    if ids is None or isinstance(ids, (str, bytes)):
        raise EntitySetError("ids must be a list of strings or integers.")
    seen = set()
    for v in ids:
        if isinstance(v, bool) or not isinstance(v, (str, int)):
            raise EntitySetError(f"Entity ids must be strings or integers, got {type(v).__name__}: {v!r}")
        s = str(v).strip()
        if not s:
            raise EntitySetError("Entity ids must not be empty.")
        if len(s) > MAX_ID_CHARS:
            raise EntitySetError(f"Entity id longer than {MAX_ID_CHARS} characters: {s[:40]!r}…")
        seen.add(s)
        if len(seen) > MAX_IDS:
            raise EntitySetError(f"An entity set holds at most {MAX_IDS:,} ids.")
    if not seen:
        raise EntitySetError("An entity set needs at least one id.")
    return sorted(seen)


def ids_sha256(ids: List[str]) -> str:
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Exclusive version create
# --------------------------------------------------------------------------- #

def _write_version_exclusive(path: Path, record: Dict[str, Any]) -> None:
    """Create *path* holding *record*; ``FileExistsError`` if it exists.

    The body goes to a private temp file first and is hard-linked into
    place, so the final name appears complete or not at all; where hard
    links are unavailable the file is created with ``O_EXCL``.
    """
    body = json.dumps(record, indent=1, sort_keys=True).encode("utf-8")
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise
        except OSError:
            fd2 = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd2, "wb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def _summary(rec: Dict[str, Any], versions: Optional[List[int]] = None) -> Dict[str, Any]:
    out = {k: rec.get(k) for k in ("name", "version", "kind", "n", "sha256", "note",
                                    "supersedes", "created_at", "conversation_id")}
    out["ref"] = f"@{rec['name']}@v{rec['version']}"
    if versions is not None:
        out["versions"] = versions
    return out


def save(project_root: Any, name: str, ids: Iterable[Any], *, kind: str = "id",
         note: str = "", conversation_id: Optional[str] = None) -> Dict[str, Any]:
    """Save *ids* as the next version of *name*.

    Identical ids, kind and note to the latest version -> that version with
    ``unchanged: True``.  Otherwise ``v<latest+1>`` is created exclusively.
    Returns the summary (no ids) plus ``ref`` = ``@name@vN``.
    """
    set_dir = _set_dir(project_root, name)
    if not isinstance(kind, str) or not KIND_RE.match(kind):
        raise EntitySetError(f"Invalid kind {kind!r}: 1-32 lowercase letters or underscores.")
    note = "" if note is None else str(note)
    if len(note) > MAX_NOTE_CHARS:
        raise EntitySetError(f"note is longer than {MAX_NOTE_CHARS} characters.")
    norm = normalize_ids(ids)
    sha = ids_sha256(norm)
    set_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(set_dir, 0o700)
    except OSError:
        pass

    for _ in range(_SAVE_ATTEMPTS):
        versions = _versions(set_dir)
        latest = versions[-1] if versions else 0
        if latest:
            prev = _read_version(set_dir, latest)
            if prev.get("sha256") == sha and prev.get("kind") == kind and (prev.get("note") or "") == note:
                return {**_summary(prev), "unchanged": True}
        rec = {
            "name": name, "version": latest + 1, "kind": kind, "ids": norm, "n": len(norm),
            "sha256": sha, "note": note, "supersedes": latest or None,
            "project_root": os.path.realpath(str(project_root)),
            "conversation_id": conversation_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        try:
            _write_version_exclusive(set_dir / f"v{latest + 1}.json", rec)
        except FileExistsError:
            continue  # another writer took this version; re-read and retry
        return {**_summary(rec), "unchanged": False}
    raise EntitySetError(f"Could not save entity set {name!r}: too many concurrent writers.")


def parse_name_or_ref(value: str, version: Optional[int] = None) -> Tuple[str, Optional[int]]:
    """``'name'`` / ``'@name'`` / ``'@name@vN'`` -> (name, version or None)."""
    if not isinstance(value, str):
        raise EntitySetError(f"Invalid entity-set reference {value!r}.")
    v = value.strip()
    if v.startswith("@"):
        m = REF_RE.match(v)
        if not m:
            raise EntitySetError(
                f"Invalid entity-set reference {value!r}: use '@name' or '@name@vN'.")
        name, pinned = m.group(1), (int(m.group(2)) if m.group(2) else None)
        if pinned is not None and version is not None and int(version) != pinned:
            raise EntitySetError(f"{value!r} pins v{pinned} but version={version} was also given.")
        return name, pinned if pinned is not None else version
    return _check_name(v), version


def get(project_root: Any, name: str, version: Optional[int] = None) -> Dict[str, Any]:
    """The full record (with ``ids``) of *name* at *version* (latest when
    None).  *name* may also be ``@name`` or ``@name@vN``."""
    name, version = parse_name_or_ref(name, version)
    set_dir = _set_dir(project_root, name)
    versions = _versions(set_dir)
    if not versions:
        raise EntitySetError(f"Unknown entity set {name!r} in this project.")
    v = versions[-1] if version is None else int(version)
    if v not in versions:
        raise EntitySetError(
            f"Entity set {name!r} has no version {v}; versions: {versions}.")
    rec = _read_version(set_dir, v)
    return {**rec, "ref": f"@{name}@v{v}", "versions": versions}


def set_names(project_root: Any, name_contains: Optional[str] = None) -> List[str]:
    """Names of the sets in this project, sorted; no version file is read."""
    try:
        root = _root(project_root)
    except EntitySetError:
        return []
    if not root.is_dir():
        return []
    needle = (name_contains or "").lower()
    return sorted(d.name for d in root.iterdir()
                  if d.is_dir() and NAME_RE.match(d.name) and needle in d.name)


def list_sets(project_root: Any, *, name_contains: Optional[str] = None,
              limit: Optional[int] = None, offset: int = 0) -> List[Dict[str, Any]]:
    """One summary per set in this project (its latest version), by name.

    Only the sets on the requested page are read: a listing reads each
    set's whole latest version, ids included.
    """
    names = set_names(project_root, name_contains)
    if not names:
        return []
    names = names[max(0, int(offset or 0)):]
    if limit is not None:
        names = names[:max(0, int(limit))]
    root = _root(project_root)
    out = []
    for d in (root / n for n in names):
        versions = _versions(d)
        if not versions:
            continue
        try:
            rec = _read_version(d, versions[-1])
        except EntitySetError:
            continue
        out.append(_summary(rec, versions))
    return out


def resolve_ref(project_root: Any, value: Any) -> Tuple[Any, Dict[str, Any]]:
    """``"@name"`` -> (ids of latest, {"name", "version", "sha256"});
    ``"@name@vN"`` pinned; any other value -> (value, {})."""
    if not isinstance(value, str) or not REF_RE.match(value.strip()):
        return value, {}
    rec = get(project_root, value.strip())
    return list(rec["ids"]), {"name": rec["name"], "version": rec["version"], "sha256": rec["sha256"]}


def ids_table_file(project_root: Any, name: str, version: int) -> Path:
    """A Parquet file with one ``id VARCHAR`` column holding the set's ids,
    for ``analyze`` to read.  Derived from the immutable version file and
    cached beside it (named by the version and the ids' sha256)."""
    rec = get(project_root, name, version)
    set_dir = _set_dir(project_root, rec["name"])
    path = set_dir / f"v{rec['version']}.{rec['sha256'][:16]}.ids.parquet"
    if path.is_file():
        return path
    import duckdb
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    con = duckdb.connect()
    try:
        con.execute("CREATE TABLE t AS SELECT unnest(?::VARCHAR[]) AS id", [list(rec["ids"])])
        con.execute(f"COPY t TO '{str(tmp).replace(chr(39), chr(39) * 2)}' (FORMAT parquet)")
    finally:
        con.close()
    os.replace(tmp, path)
    return path


__all__ = [
    "NAME_RE", "KIND_RE", "REF_RE", "EntitySetError",
    "save", "get", "list_sets", "resolve_ref", "ids_table_file",
    "normalize_ids", "ids_sha256", "project_key", "parse_name_or_ref",
]
