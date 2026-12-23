"""
Folder and file tree cache management service.

Extracted from server.py to provide a clean service boundary for:
- Folder structure caching with background scanning
- File tree incremental updates (add/modify/remove)
- External path management for files outside project root
- Real-time WebSocket broadcasting of file tree changes

All state is module-level (singleton pattern) — functions are stateless
operations on that shared state, safe for concurrent access via locks.
"""
import asyncio
import os
import re
import time
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from app.utils.logging_utils import logger
from app.utils.directory_util import get_ignored_patterns, MAX_SYMLINK_HOPS
from app.utils.file_utils import external_key
from app.utils.external_paths import ProjectExternalPaths, external_paths_for


# Folder structure cache, keyed by absolute directory path
_folder_cache: dict[str, dict] = {}
_cache_lock = threading.Lock()

# External paths explicitly added by the user (outside project root), one
# set per project root.  Used as a set it acts on the current request's
# project; external_paths_for(root) addresses a project by its root.
# See app/utils/external_paths.py.
_explicit_external_paths = ProjectExternalPaths()

# Per-directory background scan threads, keyed by absolute directory path.
# Each project scans in its own thread with its own progress slot, so
# switching projects no longer cancels another project's in-flight scan.
_background_scan_threads: Dict[str, threading.Thread] = {}

# Cache invalidation debouncing
_last_cache_invalidation = 0
_cache_invalidation_debounce = 2.0  # seconds

# Track which projects have had external paths restored this session
_restored_projects: set = set()
# Guards the check-then-add on _restored_projects.  Must be a distinct lock
# from _cache_lock: restore_external_paths_for_project() calls
# add_external_path_to_cache(), which acquires _cache_lock itself, and
# _cache_lock is a plain non-reentrant Lock.
_restored_projects_lock = threading.Lock()

# Active WebSocket connections for file tree updates
active_file_tree_connections: set = set()

# Reference to the main event loop for cross-thread async scheduling.
# Set by server.py during lifespan startup.
_main_event_loop = None


def set_main_event_loop(loop):
    """Called by server.py during startup to provide the event loop reference."""
    global _main_event_loop
    _main_event_loop = loop


async def broadcast_file_tree_update(event_type: str, rel_path: str, token_count: int = 0):
    """Broadcast file tree updates to all connected WebSocket clients."""
    if not active_file_tree_connections:
        logger.debug(f"No active WebSocket connections for file tree updates - {event_type}: {rel_path}")
        return

    logger.debug(f"Broadcasting {event_type} for {rel_path} to {len(active_file_tree_connections)} client(s)")

    message = {
        'type': event_type,
        'path': rel_path,
        'token_count': token_count,
        'timestamp': int(time.time() * 1000)
    }

    disconnected = set()
    for ws in active_file_tree_connections:
        try:
            await ws.send_json(message)
        except Exception as e:
            logger.debug(f"Failed to send to client: {e}")
            disconnected.add(ws)

    for ws in disconnected:
        active_file_tree_connections.discard(ws)


def _schedule_broadcast(event_type: str, rel_path: str, token_count: int = 0):
    """Schedule a broadcast, handling the case where no event loop is running."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(broadcast_file_tree_update(event_type, rel_path, token_count))
    except RuntimeError:
        if _main_event_loop is not None and _main_event_loop.is_running():
            asyncio.run_coroutine_threadsafe(
                broadcast_file_tree_update(event_type, rel_path, token_count),
                _main_event_loop
            )
        else:
            logger.debug(f"Skipping broadcast for {event_type}: {rel_path} (no main event loop)")


def invalidate_folder_cache():
    """Invalidate the folder structure cache with debouncing. Drops oversized external paths."""
    global _last_cache_invalidation
    current_time = time.time()

    with _cache_lock:
        if current_time - _last_cache_invalidation < _cache_invalidation_debounce:
            return

        for dir_key in list(_folder_cache.keys()):
            entry = _folder_cache[dir_key]
            external_paths = None
            if entry.get('data') and '[external]' in entry['data']:
                ext = entry['data']['[external]']
                ext_str_len = len(str(ext)) if ext else 0
                if ext_str_len < 1_000_000:
                    external_paths = ext
                else:
                    logger.warning(f"Dropping oversized external paths ({ext_str_len} chars) during cache invalidation")
            if external_paths is not None:
                entry['data'] = {'[external]': external_paths}
            else:
                entry['data'] = None
            entry['timestamp'] = 0
            entry['scan_complete'] = False
        logger.debug(f"Cache invalidated for {len(_folder_cache)} project(s)")
        _last_cache_invalidation = current_time

    # Also clear directory_util's cache to prevent stale data promotion
    try:
        import app.utils.directory_util as dir_util
        dir_util._folder_cache.clear()
    except Exception:
        pass


def is_path_explicitly_allowed(resolved_path: str, user_codebase_dir: str) -> bool:
    """
    Return True if resolved_path is permitted for file operations.

    A path is allowed when it is:
      1. Inside the project root (normal case), OR
      2. Under a path that was explicitly added to THIS project via
         /api/add-explicit-paths.  A folder added to another project is not.
    """
    if resolved_path.startswith(user_codebase_dir + os.sep) or resolved_path == user_codebase_dir:
        return True
    for external in tuple(external_paths_for(user_codebase_dir)):
        if resolved_path.startswith(external + os.sep) or resolved_path == external:
            return True
    return False


def add_file_to_folder_cache(rel_path: str, base_dir: str = None) -> bool:
    """Add a newly created file to the folder cache without full rescan."""
    if base_dir:
        project_root = os.path.abspath(base_dir)
    else:
        from app.context import get_project_root
        project_root = os.path.abspath(get_project_root())
    entry = _folder_cache.get(project_root)
    if not entry or entry.get('data') is None:
        return False

    try:
        full_path = os.path.join(project_root, rel_path)
        from app.utils.directory_util import estimate_tokens_fast
        token_count = estimate_tokens_fast(full_path)
        # Accept either separator; broadcasts to the frontend must use '/'
        rel_path = rel_path.replace(os.sep, '/')
        path_parts = rel_path.split('/')

        with _cache_lock:
            current_level = entry['data']
            for part in path_parts[:-1]:
                if part not in current_level:
                    current_level[part] = {'children': {}, 'token_count': 0}
                node = current_level[part]
                if 'children' not in node:
                    node['children'] = {}
                current_level = node['children']
            filename = path_parts[-1]
            current_level[filename] = {'token_count': token_count}
            logger.info(f"Added file to cache: {rel_path} ({token_count} tokens)")
            _schedule_broadcast('file_added', rel_path, token_count)
            return True

    except Exception as e:
        logger.error(f"Failed to add file to cache: {rel_path}, error: {e}")
        return False


def update_file_in_folder_cache(rel_path: str, base_dir: str = None) -> bool:
    """Update token count for modified file in cache."""
    if base_dir:
        project_root = os.path.abspath(base_dir)
    else:
        from app.context import get_project_root
        project_root = os.path.abspath(get_project_root())
    entry = _folder_cache.get(project_root)
    if not entry or entry.get('data') is None:
        return False

    try:
        full_path = os.path.join(project_root, rel_path)
        from app.utils.directory_util import estimate_tokens_fast
        token_count = estimate_tokens_fast(full_path)
        rel_path = rel_path.replace(os.sep, '/')
        path_parts = rel_path.split('/')

        with _cache_lock:
            current_level = entry['data']
            for part in path_parts[:-1]:
                if part not in current_level:
                    return False
                node = current_level[part]
                if 'children' not in node:
                    return False
                current_level = node['children']
            filename = path_parts[-1]
            if filename in current_level:
                current_level[filename]['token_count'] = token_count
                logger.debug(f"Updated file in cache: {rel_path} ({token_count} tokens)")
                _schedule_broadcast('file_modified', rel_path, token_count)
                return True
    except Exception as e:
        logger.error(f"Failed to update file in cache: {rel_path}, error: {e}")
    return False


def remove_file_from_folder_cache(rel_path: str, base_dir: str = None) -> bool:
    """Remove deleted file from cache."""
    if base_dir:
        project_root = os.path.abspath(base_dir)
    else:
        from app.context import get_project_root
        project_root = os.path.abspath(get_project_root())
    entry = _folder_cache.get(project_root)
    if not entry or entry.get('data') is None:
        return False

    try:
        rel_path = rel_path.replace(os.sep, '/')
        path_parts = rel_path.split('/')
        with _cache_lock:
            current_level = entry['data']
            for part in path_parts[:-1]:
                if part not in current_level:
                    return False
                node = current_level[part]
                if 'children' not in node:
                    return False
                current_level = node['children']
            filename = path_parts[-1]
            if filename in current_level:
                del current_level[filename]
                logger.info(f"Removed file from cache: {rel_path}")
                _schedule_broadcast('file_deleted', rel_path, 0)
                return True
    except Exception as e:
        logger.error(f"Failed to remove file from cache: {rel_path}, error: {e}")
    return False


def is_under_external_path(path: str) -> bool:
    """True if path is an added external path or inside one (project root excluded)."""
    # Tree code passes '/'-joined paths (and '/C:' drive-colon forms on
    # Windows), while approved paths may use either separator.
    p = path.replace(os.sep, '/')
    if re.match(r'^/[A-Za-z]:', p):
        p = p[1:]
    for external in _explicit_external_paths:
        e = str(external).replace(os.sep, '/')
        if p == e or p.startswith(e + '/'):
            return True
    return False


def _external_root(user_codebase_dir: str) -> dict:
    """The project's [external] root node, created if needed.  Caller holds _cache_lock."""
    entry = _folder_cache.setdefault(user_codebase_dir, {'timestamp': 0, 'data': None})
    if entry['data'] is None:
        entry['data'] = {}
        entry['timestamp'] = time.time()
        logger.info("Initialized empty folder cache for external path addition")
    return entry['data'].setdefault('[external]', {'children': {}, 'token_count': 0})


def add_external_path_to_cache(full_path: str, mode: str = 'shallow') -> bool:
    """Add an external file or directory (outside workspace) to the folder cache.

    External trees can be huge, so a directory is not walked unless asked
    (see app/utils/external_tree.py).  mode sets how much is read now:

    - 'lazy': nothing; the directory is listed when the user expands it.
      Used when restoring saved paths at startup.
    - 'shallow': its own entries, with subdirectories left lazy.  Used when
      the user adds a folder.
    - 'recursive': a bounded full walk.  Used when the folder is added
      straight into context, which needs every file in the tree.
    """
    from app.context import get_project_root
    from app.utils import external_tree as xt
    user_codebase_dir = os.path.abspath(get_project_root())
    real_codebase = os.path.realpath(user_codebase_dir)

    try:
        from app.utils.directory_util import estimate_tokens_fast

        is_dir = os.path.isdir(full_path)
        new = None
        if not is_dir:
            new = {'token_count': estimate_tokens_fast(full_path)}
        elif mode == 'recursive':
            new, complete = xt.scan_tree(full_path, real_codebase, estimate_tokens_fast)
            if not complete:
                logger.warning(f"External path {full_path} is too large to read in full; "
                               f"unread folders are listed when expanded")
        elif mode == 'shallow':
            new = xt.list_dir(full_path, real_codebase, estimate_tokens_fast)

        with _cache_lock:
            ext = _external_root(user_codebase_dir)
            key_path = full_path.replace(os.sep, '/')
            old = xt.get_node(ext, key_path)
            if new is None:
                # Keep what is cached below it (placeholders leading to other
                # added paths), but have all of it re-listed when expanded.
                node = old if xt.is_dir_node(old) else xt.lazy_dir_node()
                xt.mark_unverified(node)
            elif mode == 'shallow' and is_dir:
                node = xt.merge_listing(old, new, distrust_existing=True)
            else:
                node = new
            xt.set_node(ext, key_path, node, listable=is_under_external_path)
            token_count = node.get('token_count', 0)
            logger.info(f"Added external path to cache: {full_path} "
                        f"({mode if is_dir else 'file'}, {token_count} tokens)")
            _schedule_broadcast('file_added', external_key(full_path), token_count)
            return True

    except Exception as e:
        logger.error(f"Failed to add external path to cache: {full_path}, error: {e}")
        return False


def load_external_dir(full_path: str, recursive: bool = False) -> Tuple[dict, bool]:
    """List an added external directory into the cache, for GET /api/external-dir.

    One level by default; with recursive, a bounded full walk.  Returns a
    copy of the directory's merged node and whether the listing is complete.
    Raises OSError if the directory cannot be read.  Does not broadcast:
    the requesting tab merges the returned node itself.
    """
    import copy
    from app.context import get_project_root
    from app.utils import external_tree as xt
    from app.utils.directory_util import estimate_tokens_fast
    user_codebase_dir = os.path.abspath(get_project_root())
    real_codebase = os.path.realpath(user_codebase_dir)
    if recursive:
        new, complete = xt.scan_tree(full_path, real_codebase, estimate_tokens_fast)
    else:
        new, complete = xt.list_dir(full_path, real_codebase, estimate_tokens_fast), True
    with _cache_lock:
        ext = _external_root(user_codebase_dir)
        node = new if recursive else xt.merge_listing(xt.get_node(ext, full_path), new)
        xt.set_node(ext, full_path, node, listable=is_under_external_path)
        return copy.deepcopy(node), complete


def refresh_external_listings(project_root: str) -> int:
    """Re-list, one level each, the external directories whose listing is cached.

    Called on Refresh.  Only folders the user has opened are read again, so
    a Refresh costs what was expanded, not the size of the tree; lazy
    folders stay unread.  Returns the number of directories re-listed.
    """
    from app.utils import external_tree as xt
    from app.utils.directory_util import estimate_tokens_fast
    root = os.path.abspath(project_root)
    real_codebase = os.path.realpath(root)
    with _cache_lock:
        entry = _folder_cache.get(root)
        ext = (entry.get('data') or {}).get('[external]') if entry else None
        paths = xt.loaded_dir_paths(ext) if ext else []
    listings = []
    for path in paths:
        if not is_under_external_path(path):
            continue
        try:
            listings.append((path, xt.list_dir(path, real_codebase, estimate_tokens_fast)))
        except OSError:
            continue
    if not listings:
        return 0
    with _cache_lock:
        entry = _folder_cache.get(root)
        ext = (entry.get('data') or {}).get('[external]') if entry else None
        if not ext:
            return 0
        for path, new in listings:
            old = xt.get_node(ext, path)
            if xt.is_dir_node(old):
                xt.set_node(ext, path, xt.merge_listing(old, new), listable=is_under_external_path)
    logger.info(f"Re-listed {len(listings)} open external folder(s) for {root}")
    return len(listings)


def add_directory_to_folder_cache(rel_path: str, full_path: str, is_inside_workspace: bool) -> bool:
    """Add a directory and its contents to the folder cache."""
    from app.context import get_project_root
    project_root = get_project_root()
    entry = _folder_cache.get(project_root)
    if not entry or entry.get('data') is None:
        return False

    try:
        from app.utils.directory_util import estimate_tokens_fast

        if not is_inside_workspace:
            return add_external_path_to_cache(full_path)

        real_codebase = os.path.realpath(project_root)
        _scan_visited = set()
        _scan_deadline = time.time() + 15.0

        def scan_directory(dir_path, max_depth=10, current_depth=0, symlink_hops=0):
            if current_depth >= max_depth or time.time() > _scan_deadline:
                return {'children': {}, 'token_count': 0}
            try:
                real_dir = os.path.realpath(dir_path)
            except (OSError, ValueError):
                return {'children': {}, 'token_count': 0}
            if real_dir in _scan_visited:
                return {'children': {}, 'token_count': 0}
            _scan_visited.add(real_dir)
            result = {'children': {}, 'token_count': 0}
            total_tokens = 0
            try:
                scanner = os.scandir(dir_path)
            except (PermissionError, OSError):
                return result
            try:
                for de in scanner:
                    entry_name = de.name
                    if entry_name.startswith('.'):
                        continue
                    # Symlink hop budget — matches directory_util policy.
                    try:
                        is_symlink = de.is_symlink()
                    except OSError:
                        continue
                    entry_hops = symlink_hops
                    if is_symlink:
                        entry_hops = symlink_hops + 1
                        if entry_hops > MAX_SYMLINK_HOPS:
                            continue
                    entry_path = de.path
                    try:
                        is_dir = de.is_dir(follow_symlinks=is_symlink)
                        is_file = de.is_file(follow_symlinks=False) if not is_dir else False
                    except OSError:
                        continue
                    try:
                        if is_file:
                            tc = estimate_tokens_fast(entry_path)
                            result['children'][entry_name] = {'token_count': tc}
                            total_tokens += tc
                        elif is_dir:
                            sub = scan_directory(entry_path, max_depth, current_depth + 1, entry_hops)
                            result['children'][entry_name] = sub
                            total_tokens += sub.get('token_count', 0)
                    except (PermissionError, OSError):
                        continue
            finally:
                scanner.close()
            result['token_count'] = total_tokens
            return result

        dir_structure = scan_directory(full_path)

        with _cache_lock:
            path_parts = rel_path.replace(os.sep, '/').split('/')
            current_level = entry['data']
            for part in path_parts[:-1]:
                if part not in current_level:
                    current_level[part] = {'children': {}, 'token_count': 0}
                if 'children' not in current_level[part]:
                    current_level[part]['children'] = {}
                current_level = current_level[part]['children']
            dirname = path_parts[-1] if path_parts else os.path.basename(full_path)
            if 'children' not in dir_structure:
                dir_structure['children'] = {}
            current_level[dirname] = dir_structure
            logger.info(f"Added directory to cache: {rel_path} ({dir_structure.get('token_count', 0)} tokens)")
            _schedule_broadcast('file_added', rel_path, dir_structure.get('token_count', 0))
            return True

    except Exception as e:
        logger.error(f"Failed to add directory to cache: {rel_path}, error: {e}")
        return False


def collect_leaf_file_keys(dir_path: str, is_inside_workspace: bool, user_codebase_dir: str, max_files: int = 5000) -> list:
    """Walk a directory and return tree keys for every leaf file."""
    keys = []
    count = 0
    for root, dirs, files in os.walk(dir_path):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for fname in files:
            if fname.startswith('.'):
                continue
            count += 1
            if count > max_files:
                logger.warning(f"collect_leaf_file_keys hit {max_files} file limit for {dir_path}")
                return keys
            full = os.path.join(root, fname)
            if is_inside_workspace:
                key = os.path.relpath(full, user_codebase_dir).replace(os.sep, '/')
            else:
                key = external_key(full)
            keys.append(key)
    return keys


def collect_documentation_file_keys(dir_path: str, is_inside_workspace: bool, user_codebase_dir: str, max_depth: int = 10, readme_root_only: bool = False, deadline_s: Optional[float] = None) -> list:
    """Walk a directory and return tree keys for AGENTS.md and README.md files.

    AGENTS.md is always collected recursively. When ``readme_root_only`` is set,
    README.md is only collected at ``dir_path`` itself (depth 0), so switching to
    a large project root auto-includes the root README without pulling in every
    nested README.md in the tree.

    ``deadline_s`` bounds the walk.  Once that many seconds have passed the
    walk stops and the files found so far are returned; ``dir_path`` itself
    is always read.  It was added when a walk over a directory of many
    repositories had read 2,032 of its 3,102 directories after 45 s, nearly
    all of that time in ignore-rule matching.  The matching has since been
    made cheap (``gitignore_parser._compile_matcher``) and that walk takes
    0.8 s; the bound stays for trees that are large in themselves.
    """
    from app.utils.gitignore_parser import parse_gitignore_patterns

    # Match the project file tree's rules. Explicit external imports keep
    # their existing behavior rather than inheriting another project's rules.
    should_ignore = parse_gitignore_patterns(
        get_ignored_patterns(user_codebase_dir) if is_inside_workspace else [])
    keys: list = []
    # Counted from here: building the ignore rules is shared and cached.
    stop_at = time.monotonic() + deadline_s if deadline_s else None
    visited = 0
    for root, dirs, files in os.walk(dir_path):
        if stop_at is not None and visited and time.monotonic() > stop_at:
            logger.warning(
                f"Auto-context: stopped looking for documentation files in {dir_path} "
                f"after {deadline_s:g}s ({visited} directories read); "
                "deeper directories were not searched")
            break
        visited += 1
        depth = root[len(dir_path):].count(os.sep)
        if depth >= max_depth:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not d.startswith('.')
                   and not should_ignore(os.path.join(root, d) + os.sep)]
        doc_files = {'AGENTS.md', 'README.md'}
        if readme_root_only and depth > 0:
            doc_files = {'AGENTS.md'}
        for fname in files:
            if fname in doc_files:
                full = os.path.join(root, fname)
                if should_ignore(full):
                    continue
                if is_inside_workspace:
                    key = os.path.relpath(full, user_codebase_dir).replace(os.sep, '/')
                else:
                    key = external_key(full)
                keys.append(key)
    if keys:
        logger.info(f"Auto-context: found {len(keys)} documentation file(s) in {dir_path}")
    return keys


def _snapshot_tree(tree: Dict[str, Any], _depth: int = 0) -> Dict[str, Any]:
    """Deep-copy a live scan tree that another thread is actively mutating.

    The scan publishes its tree as a live reference and fills it in place;
    serving it (dict unpacking, JSON serialization) iterates nested dicts and
    can raise RuntimeError if the scan inserts during iteration. list() the
    items first (atomic snapshot of keys under the GIL) and copy recursively.
    """
    if _depth > 50:
        return {}
    out: Dict[str, Any] = {}
    for attempt in range(3):
        try:
            items = list(tree.items())
            break
        except RuntimeError:
            continue
    else:
        return out
    for k, v in items:
        if isinstance(v, dict):
            try:
                out[k] = _snapshot_tree(v, _depth + 1)
            except RuntimeError:
                # A nested dict mutated faster than its own retry loop could
                # absorb. The retry above guards only THIS level's items()
                # call, so a RuntimeError from any deeper level escaped the
                # whole snapshot and failed the request — the observed
                # "dictionary changed size during iteration". Degrade just
                # this subtree; the response is flagged _stale_and_scanning,
                # so the frontend re-polls and it fills in on a later pass.
                out[k] = {}
        else:
            out[k] = v
    return out


def get_cached_folder_structure(directory: str, ignored_patterns, max_depth: int, synchronous: bool = False) -> Dict[str, Any]:
    """Get folder structure with caching and background scanning.

    Checks both this module's _folder_cache and directory_util's cache
    to avoid redundant scans. Writes results to both.
    """
    from app.utils.directory_util import get_folder_structure, get_scan_progress
    import app.utils.directory_util as dir_util

    directory = os.path.abspath(directory)

    # PenPal #146 [CWE-667]: every other accessor of _folder_cache takes
    # _cache_lock, but this reader initialized its slot unlocked — two
    # concurrent first-time reads of the same directory raced the
    # check-then-set. Guard just the slot init (not the scan below, which must
    # not hold the lock). setdefault makes the RMW atomic under the lock.
    with _cache_lock:
        cache_entry = _folder_cache.setdefault(
            directory, {'timestamp': 0, 'data': None, 'scan_complete': False}
        )
    current_time = time.time()
    cache_age = current_time - cache_entry['timestamp']

    # Read THIS directory's own scan slot. Other projects scanning concurrently
    # have their own slots and are unaffected — switching projects no longer
    # cancels another project's in-flight scan (that was the cross-project
    # thrash bug: a switch killed the old scan, leaving it to re-scan from zero).
    scan_status = get_scan_progress(directory)
    is_scanning = scan_status.get("active", False)

    if is_scanning:
        # Phase 1 of the scan publishes a shallow tree (everything to
        # BFS_DEPTH_THRESHOLD, deeper dirs as expandable placeholders) into
        # partial_tree. If it's available, serve it with _stale_and_scanning so
        # the frontend renders breadth immediately and keeps the scanning
        # indicator on (fetchFolders already handles this flag), instead of
        # showing an empty tree until the full scan completes. The partial is a
        # live reference that deepens as Phase 2 progresses.
        partial_tree = scan_status.get("partial_tree")
        if partial_tree:
            logger.info(f"📂 Serving Phase-1 partial tree for in-progress scan of {directory} ({len(partial_tree)} top-level keys)")
            # Snapshot: partial_tree is a live reference the scan thread is
            # mutating; a shallow copy would share nested children dicts and
            # crash JSON serialization mid-mutation.
            result = {**_snapshot_tree(partial_tree), "_stale_and_scanning": True}
            if cache_entry['data'] and '[external]' in cache_entry['data']:
                result.setdefault('[external]', cache_entry['data']['[external]'])
            return result
        # Phase 1 hasn't published yet — fall back to the empty scanning sentinel.
        return {"_scanning": True, "children": {}}

    # Only serve cached data if an actual project scan has completed.
    # Pre-population by add_external_path_to_cache sets data={} + [external]
    # but does NOT count as a completed scan.
    if cache_entry['data'] is not None and cache_entry.get('scan_complete'):
        if cache_age > 3600:
            return {**cache_entry['data'], "_stale": True}
        return cache_entry['data']

    dir_util_entry = dir_util._folder_cache.get(directory)
    if dir_util_entry and isinstance(dir_util_entry, dict):
        data = dir_util_entry.get('data')
        if data is not None:
            cache_entry['data'] = data
            cache_entry['timestamp'] = dir_util_entry.get('timestamp', current_time)
            cache_entry['scan_complete'] = True
            return data

    if synchronous:
        logger.info(f"Synchronous folder scan for {directory}")
        try:
            result = get_folder_structure(directory, ignored_patterns, max_depth)
            # Merge in any externals that were pre-populated
            if cache_entry['data'] and '[external]' in cache_entry['data']:
                result.setdefault('[external]', cache_entry['data']['[external]'])
            cache_entry['data'] = result
            cache_entry['timestamp'] = time.time()
            cache_entry['scan_complete'] = True
            dir_util._folder_cache[directory] = {
                'timestamp': cache_entry['timestamp'],
                'data': result,
                'directory_mtime': 0
            }
            return result
        except Exception as e:
            logger.error(f"Synchronous scan failed: {e}")
            return {"error": str(e)}

    existing = _background_scan_threads.get(directory)
    if existing is None or not existing.is_alive():
        def background_scan():
            # This scan's own per-directory slot. We also mirror 'active' to the
            # legacy global so the still-no-arg /folder-progress route keeps
            # reporting a scan as running until step 3 points it at the per-dir
            # slot. get_folder_structure mirrors the progress fields itself.
            from app.utils.directory_util import _scan_progress
            slot = dir_util._progress_slot(directory)
            scan_start = time.time()
            logger.info(f"Background folder scan starting for {directory}")
            slot["active"] = True
            slot["start_time"] = scan_start
            slot["last_update"] = scan_start
            slot["progress"] = {"directories": 0, "files": 0, "elapsed": 0}
            _scan_progress["active"] = True  # transitional mirror for no-arg route
            try:
                result = get_folder_structure(directory, ignored_patterns, max_depth)
                _scan_progress["last_update"] = time.time()
                # A *cancelled* scan (the GUI switched to another project
                # mid-scan) or an error dict is NOT a usable tree: committing it
                # would poison the cache with a half-built tree marked
                # scan_complete=True, and every tab would render the truncated
                # tree until a manual refresh. Discard those and leave
                # scan_complete False so the next fetch re-scans.
                #   '_cancelled' / 'cancelled' -> cancelled mid-walk / mid-estimate
                #   'error'                     -> error dict, not a tree
                # A *timeout* partial ('_partial'/'_timeout') is different: it IS
                # a real tree that merely didn't reach full depth. We commit it so
                # huge projects stay responsive; the flag rides along on the data
                # (like the existing '_stale' sibling key) so a later pass can
                # deepen it.
                if isinstance(result, dict) and (
                    result.get('_cancelled') or result.get('cancelled')
                    or result.get('error')
                ):
                    logger.info(f"Background folder scan for {directory} cancelled/errored ({[k for k in ('_cancelled','cancelled','error') if result.get(k)]}); discarding partial result")
                    return
                # Preserve any externals pre-populated before the scan started
                if cache_entry['data'] and '[external]' in cache_entry['data']:
                    result.setdefault('[external]', cache_entry['data']['[external]'])
                cache_entry['data'] = result
                cache_entry['timestamp'] = time.time()
                cache_entry['scan_complete'] = True
                dir_util._folder_cache[directory] = {
                    'timestamp': cache_entry['timestamp'],
                    'data': result,
                    'directory_mtime': 0
                }
                logger.info(f"Background folder scan completed in {time.time() - scan_start:.1f}s")
                # Scope the event to the directory that finished. The file-tree
                # socket is shared by every open window and connections are not
                # per-project, so a pathless scan_complete was read by all of
                # them as their own: a window scanning project A cleared its
                # scanning state the moment unrelated project B finished. That
                # also stopped its progress poller, which is the fallback that
                # fetches the finished tree, leaving it on a partial tree.
                _schedule_broadcast("scan_complete", directory)
            except Exception as e:
                logger.error(f"Background folder scan error: {e}", exc_info=True)
            finally:
                slot["active"] = False
                _scan_progress["active"] = False  # transitional mirror

        t = threading.Thread(target=background_scan, daemon=True)
        _background_scan_threads[directory] = t
        t.start()
        logger.info("Started background folder scan")

    return {"_scanning": True, "children": {}}


def restore_external_paths_for_project(project_root: str) -> None:
    """Re-populate server-side external path caches from persisted project data.

    Runs once per project per process and reads no directory: each saved
    folder goes back on the allowlist and into the tree as a lazy node, to
    be listed when the user expands it.  (It used to walk and token-count
    every saved tree, which held up the first /api/folders after a restart
    for minutes.)  Refresh re-lists opened folders via
    refresh_external_listings.
    """
    global _explicit_external_paths
    abs_root = os.path.abspath(project_root)
    # Concurrent /api/folders requests can reach here at the same time.
    with _restored_projects_lock:
        if abs_root in _restored_projects:
            return
        _restored_projects.add(abs_root)

    try:
        from app.storage.projects import ProjectStorage
        from app.utils.paths import get_ziya_home
        ps = ProjectStorage(get_ziya_home())
        project = ps.get_by_path(abs_root)
        if not project or not project.settings.externalPaths:
            return
        restored = 0
        allowed = external_paths_for(abs_root)
        for ext_path in project.settings.externalPaths:
            if not os.path.exists(ext_path) or ext_path in allowed:
                continue
            allowed.add(ext_path)
            add_external_path_to_cache(ext_path, mode='lazy')
            restored += 1
        if restored:
            logger.info(f"Restored {restored} persisted external path(s) for project {project.id}")
    except Exception as e:
        logger.warning(f"Failed to restore external paths: {e}")
