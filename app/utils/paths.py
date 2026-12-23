"""
Path utilities for Ziya session management.
"""
import os
from pathlib import Path

_prepared_homes: set = set()


def get_ziya_home() -> Path:
    """Get the Ziya home directory, creating if necessary."""
    # Allow override via environment variable
    if 'ZIYA_HOME' in os.environ:
        home = Path(os.environ['ZIYA_HOME'])
    else:
        home = Path.home() / '.ziya'
    # Created and hardened once per path per process.  It was a mkdir and a
    # chmod on every call, from some 150 call sites, each giving up the GIL;
    # stall reports of December 2026 caught the event loop and pool threads
    # in here.  The environment is still read every call, so a changed
    # ZIYA_HOME is honoured.
    key = str(home)
    if key in _prepared_homes:
        return home
    home.mkdir(parents=True, exist_ok=True)
    # PenPal #134 [CWE-200]: ~/.ziya holds key material (keyring.json, the
    # PBKDF2 salt) and cached source contents. A plain mkdir leaves it at the
    # umask default (typically 0o755 = world-traversable), so during the brief
    # window before any per-file chmod a cross-user local process could reach
    # a sensitive file inside it. Harden the directory itself to owner-only so
    # the containing dir denies traversal regardless of any inner file's mode.
    # Best-effort: a chmod failure (e.g. exotic FS) must not break startup.
    try:
        os.chmod(home, 0o700)
    except OSError:
        pass
    _prepared_homes.add(key)
    return home

def get_project_dir(project_id: str) -> Path:
    """Get the directory for a specific project."""
    return get_ziya_home() / 'projects' / project_id


# ---------------------------------------------------------------------------
# Memory store location and write mode.
#
# Every memory artifact (memories.json, mindmap.json, probationary.jsonl,
# embeddings.npz, domain_clocks.json, feedback_stats.jsonl,
# organize_history.json) lives in one directory.  ``get_memory_dir`` is the
# single resolver for it so a run can be pointed at a different store:
#
#   ZIYA_MEMORY_DIR=/path       use this directory instead of <home>/memory
#   ZIYA_MEMORY_READONLY=1      the store is a reference set for this run;
#                               every writer becomes a no-op and
#                               post-conversation extraction is skipped
#
# Both are set by ``--memory-dir`` / ``--memory-bundle`` / ``--memory-readonly``
# (app/config/environment.py).  Writers check ``memory_writes_allowed()``
# rather than the variable so the rule lives in one place.
# ---------------------------------------------------------------------------

MEMORY_DIR_ENV = "ZIYA_MEMORY_DIR"
MEMORY_READONLY_ENV = "ZIYA_MEMORY_READONLY"


def get_memory_dir() -> Path:
    """Directory holding the memory store for this process."""
    override = os.environ.get(MEMORY_DIR_ENV)
    d = Path(override).expanduser() if override else get_ziya_home() / "memory"
    d.mkdir(parents=True, exist_ok=True)
    return d


def memory_writes_allowed() -> bool:
    """False when the memory store is a read-only reference set."""
    return os.environ.get(MEMORY_READONLY_ENV, "").strip().lower() not in ("1", "true", "yes")


# ---------------------------------------------------------------------------
# Classified storage accessors (design/capabilities-hub.md, slice 1).
#
# Writers should compose paths through these rather than inline
# ``Path.home() / ".ziya" / ...``.  The classes exist so a later sweeper can
# age ``cache`` and ``scratch`` without touching durable state, and so the
# storage-layout consolidation (design/backlog-storage-layout-consolidation.md)
# has a target to migrate existing sites toward.  Nothing existing is moved.
# ---------------------------------------------------------------------------

_STATE_NAME_RE = __import__('re').compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')


def _check_name(name: str) -> str:
    # Names become path segments; refuse separators and dotfiles so a caller
    # cannot escape the class directory or shadow a hidden key file.
    if not _STATE_NAME_RE.match(name) or name in ('.', '..'):
        raise ValueError(f"invalid storage name: {name!r}")
    return name


def user_state_file(name: str) -> Path:
    """Durable per-user state: ``~/.ziya/state/<name>.json``."""
    d = get_ziya_home() / 'state'
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{_check_name(name)}.json"


def project_state_file(project_id: str, name: str) -> Path:
    """Durable per-project, per-machine state:
    ``~/.ziya/projects/<id>/state/<name>.json``."""
    d = get_project_dir(_check_name(project_id)) / 'state'
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{_check_name(name)}.json"


def cache_dir(name: str) -> Path:
    """Regenerable data eligible for TTL sweeping: ``~/.ziya/cache/<name>/``."""
    d = get_ziya_home() / 'cache' / _check_name(name)
    d.mkdir(parents=True, exist_ok=True)
    return d


def scratch_dir(name: str) -> Path:
    """Transient working files, sweepable at any time: ``~/.ziya/scratch/<name>/``."""
    d = get_ziya_home() / 'scratch' / _check_name(name)
    d.mkdir(parents=True, exist_ok=True)
    return d


def validate_relative_path(base_path: str, relative_path: str) -> bool:
    """Ensure relative_path doesn't escape base_path."""
    # A single plain name can leave the base only by being a symlink: for
    # any other entry, resolve(base / name) is resolve(base) / name.  One
    # lstat answers that, where resolving both paths is an lstat per path
    # component, each giving up the GIL.  Storage classes ask this for every
    # record id, on the event loop (stall reports of December 2026: twelve
    # with the loop in this function under ``_run_file``).
    rel = os.fspath(relative_path) if isinstance(relative_path, (str, os.PathLike)) else ""
    if (isinstance(rel, str) and rel and rel not in (".", "..") and "\x00" not in rel
            and "/" not in rel and os.sep not in rel
            and not (os.altsep and os.altsep in rel)
            and not (os.name == "nt" and ":" in rel)):
        try:
            if not os.path.islink(os.path.join(os.fspath(base_path), rel)):
                return True
        except (OSError, ValueError):
            pass
    base = Path(base_path).resolve()
    full = (base / relative_path).resolve()
    
    try:
        full.relative_to(base)
        return True
    except ValueError:
        return False
