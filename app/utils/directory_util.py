import glob
import os
import sys
import time
import re
import threading
import signal
from typing import List, Tuple, Dict, Any, Optional
import mimetypes
from pathlib import Path
from app.config.env_registry import ziya_env

from app.utils.file_utils import is_binary_file, is_document_file, is_processable_file, read_file_content
from app.utils.document_extractor import is_tool_backed_file
from app.utils.logging_utils import logger
from app.utils.gitignore_parser import parse_gitignore_patterns

# Per-directory folder structure cache.
# Keys are absolute directory paths; values have {timestamp, data, directory_mtime}.
_folder_cache: Dict[str, Dict[str, Any]] = {}

# Global progress tracking
_scan_progress = {"active": False, "progress": {}, "cancelled": False, "start_time": 0, "last_update": 0, "estimated_total": 0, "partial_tree": None}

# Per-directory scan-progress slots. Concurrent scans of different projects no
# longer share one progress record: each directory gets its own slot here.
# directory=None on the accessors selects the legacy global slot above,
# preserving every existing no-arg caller's behavior unchanged.
_scan_progress_by_dir: Dict[str, Dict[str, Any]] = {}


def _new_progress_slot() -> Dict[str, Any]:
    """A fresh, fully-initialized scan-progress record."""
    return {"active": False, "progress": {}, "cancelled": False,
            "start_time": 0, "last_update": 0, "estimated_total": 0,
            "partial_tree": None}


def _progress_slot(directory: Optional[str] = None) -> Dict[str, Any]:
    """Return the mutable progress dict for `directory`.

    directory=None selects the legacy global slot (`_scan_progress`), so all
    existing no-arg callers are unchanged. A non-None directory returns its
    per-directory slot, creating one on first use. This is the single point
    that maps a directory to its scan state for the per-project model.
    """
    if directory is None:
        return _scan_progress
    slot = _scan_progress_by_dir.get(directory)
    if slot is None:
        slot = _new_progress_slot()
        _scan_progress_by_dir[directory] = slot
    return slot

# Add new globals for background scanning
_scan_thread: Optional[threading.Thread] = None
_scan_lock = threading.Lock()
    
# Track visited directories to prevent infinite loops
_visited_directories = set()

# Global cache for ignored patterns to avoid re-scanning on every API call
# Keyed by directory so that concurrently-active projects (workspace-scoped
# instances, project switches) don't evict each other's entries — the old
# single-slot cache thrashed and re-walked the tree on every alternation.
_ignored_patterns_cache: Dict[str, Tuple[List[Tuple[str, str]], float]] = {}
_ignored_patterns_cache_lock = threading.Lock()
# Per-directory build locks: concurrent requests for the SAME directory wait
# for one build instead of duplicating a potentially 60s tree walk; requests
# for DIFFERENT directories build in parallel.
_ignored_patterns_build_locks: Dict[str, threading.Lock] = {}
IGNORED_PATTERNS_CACHE_TTL = 3600  # 1 hour - gitignore files rarely change
# Symlink traversal policy: follow up to N symlink hops by default. A shared
# asset symlinked at the repo root counts as 1 hop; symlinks encountered
# *inside* that shared asset would be hop 2+. Brazil-style cross-package
# symlink webs typically need >1 hop to traverse, so default 1 allows
# legitimate root-level shared-asset symlinks while preventing blowup.
# Explicit --include overrides the budget.
MAX_SYMLINK_HOPS = ziya_env("ZIYA_SYMLINK_HOPS")

def _get_cached_patterns(directory: str) -> Optional[List[Tuple[str, str]]]:
    """Return fresh cached patterns for directory, or None if absent/stale."""
    global _ignored_patterns_cache
    with _ignored_patterns_cache_lock:
        if not isinstance(_ignored_patterns_cache, dict):
            # External cache-invalidation code may reset this to None; heal it.
            _ignored_patterns_cache = {}
            return None
        entry = _ignored_patterns_cache.get(directory)
    if entry and (time.time() - entry[1]) < IGNORED_PATTERNS_CACHE_TTL:
        logger.debug(f"♻️ Using cached gitignore patterns ({len(entry[0])} patterns)")
        return entry[0]
    return None


def get_ignored_patterns(directory: str) -> List[Tuple[str, str]]:
    """Per-directory cached wrapper around _build_ignored_patterns.

    A per-directory build lock ensures concurrent callers for the same
    directory share one (potentially slow) tree walk, while different
    directories never block or evict each other.
    """
    cached = _get_cached_patterns(directory)
    if cached is not None:
        return cached
    with _ignored_patterns_cache_lock:
        build_lock = _ignored_patterns_build_locks.setdefault(directory, threading.Lock())
    with build_lock:
        # Another thread may have finished the build while we waited.
        cached = _get_cached_patterns(directory)
        if cached is not None:
            return cached
        patterns = _build_ignored_patterns(directory)
        with _ignored_patterns_cache_lock:
            _ignored_patterns_cache[directory] = (patterns, time.time())
        return patterns


def _build_ignored_patterns(directory: str) -> List[Tuple[str, str]]:
    global _included_symlink_names

    logger.info(f"🔍 Building gitignore patterns for {directory}...")
    # Use the directory argument as-is — it was already resolved by the caller.
    user_codebase_dir = directory
    
    scan_start_time = time.time()
    
    # Get include directories that should override default exclusions
    include_dirs = ziya_env("ZIYA_INCLUDE_DIRS")
    include_patterns_override = set()
    if include_dirs:
        logger.info(f"Include directories specified (will override defaults): {include_dirs}")
        for include_path in include_dirs.split(','):
            include_path = include_path.strip()
            if not include_path:
                continue
            
            # Normalize the path to handle both absolute and relative paths
            if os.path.isabs(include_path):
                # For absolute paths, get the basename for pattern matching
                basename = os.path.basename(include_path.rstrip(os.sep + '/'))
                include_patterns_override.add(basename)
            else:
                # For relative paths, use as-is
                # Strip trailing slashes for consistent matching
                include_patterns_override.add(include_path.rstrip(os.sep + '/'))
            
            logger.info(f"Will override default exclusions for pattern: {include_path}")
    
    # Track which included patterns are symlinks so other functions
    # know to follow them (default policy: don't follow symlinks)
    _included_symlink_names = set()
    for pattern in include_patterns_override:
        candidate = os.path.join(user_codebase_dir, pattern)
        if os.path.islink(candidate):
            _included_symlink_names.add(pattern)

    # Check if we're using include-only mode
    include_only_dirs = ziya_env("ZIYA_INCLUDE_ONLY_DIRS")
    if include_only_dirs:
        logger.info(f"Using include-only mode with patterns: {include_only_dirs}")
        # In include-only mode, we ignore everything except the specified directories/patterns
        # First, create a pattern that matches everything
        ignored_patterns: List[Tuple[str, str]] = [
            ("*", user_codebase_dir)  # Ignore everything by default
        ]
        
        # Then, for each specified directory or pattern, add a negation pattern
        for include_pattern in include_only_dirs.split(','):
            include_pattern = include_pattern.strip()
            if not include_pattern:
                continue
                
            # Check if this is a wildcard pattern (e.g., *.py)
            is_wildcard = '*' in include_pattern or '?' in include_pattern
            
            if is_wildcard:
                # For wildcard patterns, we need to handle them differently
                # The gitignore parser already supports wildcards with negation
                logger.info(f"Including files matching pattern: {include_pattern}")
                
                # Add negation pattern for the wildcard
                # In gitignore syntax, !*.py means "don't ignore Python files"
                ignored_patterns.append(("!" + include_pattern, user_codebase_dir))
                
                # If it's a file extension pattern like *.py, also include it in all subdirectories
                if include_pattern.startswith('*.'):
                    ignored_patterns.append(("!**/" + include_pattern, user_codebase_dir))
                    logger.info(f"Also including pattern in all subdirectories: **/{include_pattern}")
            else:
                # For directory/file paths, we need to un-ignore all parent directories
                # for the gitignore parser to allow traversal down to the target path
                
                # Split the path into components
                path_parts = include_pattern.split('/')
                
                # Add negation patterns for each parent directory leading to the target
                # This is for nested paths like 'Package/src' to work
                # Without this, gitignore won't traverse into 'Package' to find 'src'
                accumulated_path = ""
                for i, part in enumerate(path_parts):
                    if i == 0:
                        accumulated_path = part
                    else:
                        accumulated_path = accumulated_path + "/" + part
                    
                    # Add negation for this path level
                    ignored_patterns.append(("!" + accumulated_path, user_codebase_dir))
                    logger.info(f"Including parent path for traversal: {accumulated_path}")
                
                # Add the wildcard pattern for all subdirectories of the final target
                # This is in addition to the individual parent patterns above
                logger.info(f"Including only: {include_pattern} and its subdirectories")
                ignored_patterns.append(("!" + include_pattern + "/**", user_codebase_dir))
                
        # Return early - in include-only mode we don't use the standard exclusion patterns
        return ignored_patterns
    
    # Standard exclusion patterns (used when not in include-only mode)
    ignored_patterns: List[Tuple[str, str]] = [
        # Common large directories that should always be skipped
        ("Library", user_codebase_dir),  # Skip entire Library directory on macOS
        ("Library/Developer", user_codebase_dir),
        ("Library/Caches", user_codebase_dir),
        ("Library/Application Support", user_codebase_dir),
        (".Trash", user_codebase_dir),
        ("Downloads", user_codebase_dir),
        ("Applications", user_codebase_dir),
        
        # Standard project exclusions
        ("poetry.lock", user_codebase_dir),
        ("package-lock.json", user_codebase_dir),
        (".DS_Store", user_codebase_dir),
        (".git", user_codebase_dir),
        (".svn", user_codebase_dir),
        (".hg", user_codebase_dir),
        (".cache", user_codebase_dir),
        (".cargo", user_codebase_dir),
        (".npm", user_codebase_dir),
        ("node_modules", user_codebase_dir),
        ("dist", user_codebase_dir),
        ("__pycache__", user_codebase_dir),
        ("*.pyc", user_codebase_dir),
        (".venv", user_codebase_dir), # Common virtual environment folder
        ("venv", user_codebase_dir),  # Common virtual environment folder
        (".vscode", user_codebase_dir), # VSCode settings
        (".idea", user_codebase_dir),   # JetBrains IDE settings
        ("target", user_codebase_dir),  # Rust build artifacts
        ("pkg", user_codebase_dir),     # Go packages
        ("vendor", user_codebase_dir),  # Vendor dependencies
        (".pytest_cache", user_codebase_dir),
        ("temp_merge/", user_codebase_dir),  # Temporary merge directories at any level
        # Brazil workspace artifacts: env/ holds resolved runtime deps (can be
        # tens of GB with heavy symlink webs); build-tools/ and brazil-output/
        # are build artifacts. Excluding these by name is safe — legitimate
        # Python virtualenvs use .venv/venv, not env.
        ("env", user_codebase_dir),
        ("build-tools", user_codebase_dir),
        ("brazil-output", user_codebase_dir),
    ]
    
    # Add additional exclude directories from environment variable if it exists
    additional_excludes = ziya_env("ZIYA_ADDITIONAL_EXCLUDE_DIRS")
    if additional_excludes:
        logger.info(f"Processing additional excludes: {additional_excludes}")
        for pattern in additional_excludes.split(','):
            pattern = pattern.strip()
            if pattern:
                ignored_patterns.append((pattern, user_codebase_dir))
                logger.info(f"Added exclude pattern: {pattern}")
    
    scan_duration = time.time() - scan_start_time
    
    # Warn if we found an excessive number of patterns (performance killer)
    if len(ignored_patterns) > 1000:
        logger.warning(f"⚠️ Found {len(ignored_patterns)} gitignore patterns - this will slow down scanning significantly")
        logger.warning(f"💡 Consider using --include-only to scan specific directories only")
        print(f"\n⚠️ Found {len(ignored_patterns)} gitignore patterns - scanning will be slower", file=sys.stderr)
        print(f"💡 Tip: Use 'ziya --include-only path/to/project' for faster startup\n", file=sys.stderr, flush=True)
    
    # Only log at debug level to reduce noise
    pattern_msg = f"Total ignore patterns: {len(ignored_patterns)}"
    logger.debug(pattern_msg)
    
    # If scanning took more than 5 seconds, warn the user
    if scan_duration > 5.0:
        print(f"\n⏱️  .gitignore scan took {scan_duration:.1f}s", file=sys.stderr)
        print("💡 Tip: Large directory trees slow down startup significantly", file=sys.stderr)
        print(f"   Consider starting Ziya in a smaller directory\n", file=sys.stderr, flush=True)
    
    for pattern, base in ignored_patterns:
        logger.debug(f"Ignore pattern: {pattern} (base: {base})")
    
    def read_gitignore(path: str) -> List[Tuple[str, str]]:
        gitignore_patterns: List[Tuple[str, str]] = []
        
        # Show progress for very large scans
        if scan_duration > 10.0 and (time.time() - scan_start_time) % 5 < 0.1:
            print(f"\r⏳ Still scanning... ({time.time() - scan_start_time:.0f}s)", 
                  end='', file=sys.stderr, flush=True)
        
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line_number, line in enumerate(f, 1):
                    line = line.strip()
                    if line and not line.startswith("#"):
                        try:
                            # Test if the pattern would create a valid regex
                            from app.utils.gitignore_parser import rule_from_pattern
                            test_rule = rule_from_pattern(line, base_path=os.path.dirname(path))
                            if test_rule:
                                gitignore_patterns.append((line, os.path.dirname(path)))
                        except re.error as e:
                            logger.warning(f"Skipping invalid gitignore pattern '{line}' in {path}:{line_number}: {e}")
        except FileNotFoundError:
            logger.debug(f".gitignore not found at {path}")
        except Exception as e:
            logger.warning(f"Error reading .gitignore at {path}: {e}")
        return gitignore_patterns

    # Shared state for get_patterns_recursive: visited set prevents symlink/hardlink loops,
    # wall-clock deadline prevents unbounded scanning in enormous trees.
    # Deadline is generous by default (60s) because legitimate large source
    # trees can take tens of seconds; override via ZIYA_GITIGNORE_TIMEOUT.
    _gitignore_visited = set()
    _gitignore_timeout = ziya_env("ZIYA_GITIGNORE_TIMEOUT")
    _gitignore_deadline = time.time() + _gitignore_timeout
    _GITIGNORE_MAX_ENTRIES_PER_DIR = 10000
    _deadline_warned = False

    # Don't descend into directories we've already decided to exclude — reading
    # .gitignore from .git/objects/xx/ or env/cargo-brazil/registry/ is pure
    # waste and can dominate startup on large trees. Build a name-set from the
    # hardcoded exclusions (patterns without slashes or globs are pure names).
    _skip_descend_names = {
        p for p, _ in ignored_patterns
        if p and '/' not in p and '*' not in p and '?' not in p
        and not p.startswith('!') and not p.startswith('.DS')
    }

    def get_patterns_recursive(path: str, symlink_hops: int = 0) -> List[Tuple[str, str]]:
        """Recursively find gitignore patterns with optimizations for speed."""
        patterns: List[Tuple[str, str]] = []
        
        # Periodic progress for deep recursion
        if (time.time() - scan_start_time) > 10.0 and (time.time() - scan_start_time) % 3 < 0.1:
            print(f"\r🔍 Scanning deep directories... ({time.time() - scan_start_time:.0f}s elapsed)", 
                  end='', file=sys.stderr, flush=True)
        
        # Wall-clock bail-out
        if time.time() > _gitignore_deadline:
            nonlocal _deadline_warned
            if not _deadline_warned:
                _deadline_warned = True
                logger.warning(f"Gitignore scan hit {_gitignore_timeout:.0f}s deadline, skipping deeper directories")
            return patterns
        
        gitignore_path = os.path.join(path, ".gitignore")
        if os.path.exists(gitignore_path):
            patterns.extend(read_gitignore(gitignore_path))
        
        # Calculate current depth relative to starting directory
        try:
            relative_path = os.path.relpath(path, directory)
            current_depth = 0 if relative_path == '.' else len(relative_path.split(os.sep))
        except ValueError:
            # Can't calculate relative path (different drives on Windows)
            current_depth = 0
        
        # Limit recursion depth for gitignore scanning (5 levels should be more than enough)
        MAX_GITIGNORE_DEPTH = 5
        if current_depth >= MAX_GITIGNORE_DEPTH:
            logger.debug(f"Reached max gitignore scan depth at {path}")
            return patterns
        
        # Symlink/hardlink loop protection via realpath visited set
        try:
            real_path = os.path.realpath(path)
        except (OSError, ValueError):
            return patterns
        if real_path in _gitignore_visited:
            return patterns
        _gitignore_visited.add(real_path)

        # Use os.scandir() for faster iteration than glob
        try:
            entries = os.scandir(path)
        except (PermissionError, OSError) as e:
            logger.debug(f"Cannot access directory {path}: {e}")
            return patterns
        
        entry_count = 0
        for entry in entries:
            # Symlink hop budget: follow up to MAX_SYMLINK_HOPS (default 1).
            # Explicit --include overrides the budget.
            try:
                is_symlink = entry.is_symlink()
            except OSError:
                continue
            entry_hops = symlink_hops
            if is_symlink and entry.name not in include_patterns_override:
                entry_hops = symlink_hops + 1
                if entry_hops > MAX_SYMLINK_HOPS:
                    continue
            try:
                if not entry.is_dir(follow_symlinks=is_symlink):
                    continue
            except OSError:
                # ELOOP (self-referential symlink), dangling link, EACCES, etc.
                # An entry we cannot stat cannot hold a .gitignore.
                continue

            # Cap entries per directory to avoid blocking on huge flat dirs
            entry_count += 1
            if entry_count > _GITIGNORE_MAX_ENTRIES_PER_DIR:
                logger.warning(f"Skipping remaining entries in {path} (>{_GITIGNORE_MAX_ENTRIES_PER_DIR} children)")
                break

            # Skip descent into known-excluded directory names (.git, node_modules,
            # env, target, build, __pycache__, etc.) — they won't yield gitignores.
            if entry.name in _skip_descend_names:
                continue
            
            subdir = entry.path + os.sep
            
            # Skip directories with problematic characters that cause regex errors
            dir_name = entry.name
            if '[' in dir_name or ']' in dir_name:
                logger.debug(f"Skipping directory with brackets: {subdir}")
                continue
            try:
                patterns.extend(get_patterns_recursive(subdir, entry_hops))
            except re.error as e:
                logger.warning(f"Skipping directory due to regex error: {subdir} - {e}")
                continue

        return patterns

    root_gitignore_path = os.path.join(user_codebase_dir, ".gitignore")
    if os.path.exists(root_gitignore_path) and os.path.isfile(root_gitignore_path):
        ignored_patterns.extend(read_gitignore(root_gitignore_path))

    # Skip recursive gitignore scanning for home directories - too slow and not useful
    home_dir = os.path.expanduser("~")
    is_home = os.path.abspath(directory).startswith(home_dir) and os.path.abspath(directory) == home_dir
    
    if is_home:
        logger.info("Skipping recursive .gitignore scan for home directory (using defaults only)")
    else:
        # Only scan recursively for project directories
        ignored_patterns.extend(get_patterns_recursive(directory))
        logger.debug(f"Found {len(ignored_patterns)} total patterns after recursive scan")
    
    # Filter out root-level patterns that are overridden by --include
    # This happens AFTER all gitignore files are read so we can filter patterns from root .gitignore
    # This allows traversing into included directories while respecting nested .gitignore files
    if include_patterns_override:
        original_count = len(ignored_patterns)
        ignored_patterns = [
            (pattern, base) for pattern, base in ignored_patterns
            if not (
                # Only remove patterns from the root level that match the include path
                # Compare both with and without trailing slashes since gitignore patterns
                # can have trailing slashes but command line args might not
                base == user_codebase_dir and
                any(
                    pattern.rstrip('/') == override or 
                    pattern == override or
                    pattern.rstrip('/') == override.rstrip('/')
                    for override in include_patterns_override
                )
            )
        ]
        removed_count = original_count - len(ignored_patterns)
        if removed_count > 0:
            logger.info(f"Removed {removed_count} default exclusion patterns due to --include overrides")
            logger.info(f"Overridden patterns: {[p for p, _ in ignored_patterns if p in include_patterns_override]}")
    
    return ignored_patterns

def get_complete_file_list(user_codebase_dir: str, ignored_patterns: List[str], included_relative_dirs: List[str]) -> Dict[str, Dict]:
    should_ignore_fn = parse_gitignore_patterns(ignored_patterns)
    file_dict: Dict[str, Dict] = {}
    # Guardrails: avoid multi-minute walks on build trees / Brazil workspaces.
    # os.walk defaults to followlinks=False — set explicitly to make the intent
    # obvious, since build/ trees often contain symlink webs. Deadline is set
    # generously (120s) for large source trees; override via ZIYA_FILE_LIST_TIMEOUT.
    _filelist_timeout = ziya_env("ZIYA_FILE_LIST_TIMEOUT")
    deadline = time.time() + _filelist_timeout
    MAX_FILES = 200_000
    hit_limit = False
    for pattern in included_relative_dirs:
        if hit_limit:
            break
        for root, dirs, files in os.walk(
            os.path.normpath(os.path.join(user_codebase_dir, pattern)),
            followlinks=False,
        ):
            if time.time() > deadline:
                logger.warning(f"get_complete_file_list: hit {_filelist_timeout:.0f}s deadline at {root}, returning partial list")
                hit_limit = True
                break
            # Filter out ignored directories and hidden directories
            # Append trailing slash to directory paths for gitignore matching.
            dirs[:] = [d for d in dirs 
                      if not should_ignore_fn(os.path.join(root, d) + os.sep) 
                      and not d.startswith('.')]

            for file in files:
                file_path = os.path.join(root, file)
                if not should_ignore_fn(file_path) and not is_binary_file(file_path) and not file.startswith('.'):
                    file_dict[file_path] = {}
                    if len(file_dict) >= MAX_FILES:
                        logger.warning(f"get_complete_file_list: hit {MAX_FILES} file cap, returning partial list")
                        hit_limit = True
                        break
            if hit_limit:
                break

    return file_dict

def is_image_file(file_path: str) -> bool:
    image_extensions = ['.jpg', '.jpeg', '.png', '.gif', '.bmp', '.svg', '.ico']
    return any(file_path.lower().endswith(ext) for ext in image_extensions)

# Define multipliers for different file types 
# These are calibrated to compensate for systematic underestimation in token counting
# Base multiplier of ~2.0 to address observed 50% shortfall
FILE_TYPE_MULTIPLIERS = {
    # Code files - fine-tuned based on validation testing
    '.py': 1.0, '.js': 1.0, '.ts': 1.0, '.java': 1.0, '.cpp': 1.0,
    '.c': 1.0, '.h': 1.0, '.rs': 1.0, '.go': 1.0, '.php': 1.0,
    '.jsx': 1.0, '.tsx': 1.0, '.rb': 1.0, '.cs': 1.0, '.swift': 1.0,
    # Structured data files (typically denser)
    '.json': 1.2, '.xml': 1.1,
    # Markup files
    '.html': 0.9, '.css': 1.0,
    # Configuration files
    '.yaml': 1.1, '.yml': 1.1, '.toml': 0.8,
    # Documentation
    '.md': 0.9, '.txt': 1.0,
    # Logs
    '.log': 0.9,
    # Default for other text-based files
    'default': 1.0
}
 
def get_file_type_multiplier(file_path: str) -> float:
    """Get the token density multiplier for a given file type."""
    _, ext = os.path.splitext(file_path)
    ext = ext.lower()
    return FILE_TYPE_MULTIPLIERS.get(ext, FILE_TYPE_MULTIPLIERS['default'])

def detect_large_directory_and_warn(directory: str) -> None:
    """Detect if we're scanning a potentially large directory and warn the user."""
    
    # Check if this is a home directory
    home_dir = os.path.expanduser("~")
    # Only the literal home directory warns purely by location. Near-home
    # subdirectories must clear the size threshold below, so small/empty
    # project dirs under $HOME no longer warn spuriously.
    is_home = os.path.abspath(directory) == home_dir
    
    # Quick sampling: check how many entries are in the root
    try:
        root_entries = len(os.listdir(directory))
    except (PermissionError, OSError):
        root_entries = 0
    
    # Warn if this looks like it will be slow
    if is_home or root_entries > 50:
        print("\n" + "="*70, file=sys.stderr)
        print("⚠️  SCANNING LARGE DIRECTORY - THIS MAY TAKE SEVERAL MINUTES", file=sys.stderr)
        print("="*70, file=sys.stderr)
        print(f"📁 Directory: {directory}", file=sys.stderr)
        print(f"📊 Root contains {root_entries} entries", file=sys.stderr)
        print("\n💡 TIP: For faster startup, start Ziya in a project root directory", file=sys.stderr)
        print("   Or use: ziya --directory <project-path>", file=sys.stderr)
        print("   Or use: --include-only <path> to scan specific directories", file=sys.stderr)
        print("="*70 + "\n", file=sys.stderr)

def estimate_directory_count(directory: str, ignored_patterns: List[Tuple[str, str]], max_depth: int = 3, progress: Optional[Dict[str, Any]] = None) -> int:
    """Quick estimate of total directories to scan (only go 3 levels deep for estimate).

    `progress` is the scan-progress slot whose 'cancelled' flag aborts the
    estimate early; None selects the legacy global slot so existing callers
    are unchanged.
    """
    _progress = progress if progress is not None else _scan_progress
    should_ignore_fn = parse_gitignore_patterns(ignored_patterns)
    count = 0
    # Estimation is depth-limited (2 levels) + count-capped (1000 dirs); the
    # wall-clock bound is a safety net, not the primary limit.
    _estimate_deadline = time.time() + ziya_env("ZIYA_ESTIMATE_TIMEOUT")
    
    # CRITICAL: Skip Library directory in estimation to avoid hanging
    if 'Library' in directory or directory.endswith('/Library'):
        logger.info("Skipping Library directory in estimation")
        return 0
    
    def quick_count(path: str, depth: int, symlink_hops: int = 0) -> int:
        # Even more aggressive depth limit for estimation
        if depth > 2:  # Only scan 2 levels deep for estimate
            return 0
        
        # Check for cancellation
        if time.time() > _estimate_deadline:
            return 0

        if _progress.get("cancelled"):
            return 0
        
        nonlocal count
        try:
            entries = os.scandir(path)
            for entry in entries:
                is_symlink = entry.is_symlink()
                entry_hops = symlink_hops
                if is_symlink and entry.name not in _included_symlink_names:
                    entry_hops = symlink_hops + 1
                    if entry_hops > MAX_SYMLINK_HOPS:
                        continue
                if not entry.is_dir(follow_symlinks=is_symlink):
                    continue
                entry_path = entry.path
                
                # Skip Library and other known slow directories
                basename = entry.name
                if basename in {'Library', 'Applications', 'Downloads', '.Trash'}:
                    continue
                
                if should_ignore_fn(entry_path):
                    continue
                count += 1
                quick_count(entry_path, depth + 1, entry_hops)
                
                # Add a limit to prevent estimation from taking too long
                if count > 1000:  # Stop counting after 1000 dirs found
                    return count
        except (PermissionError, OSError):
            pass
        return count
    
    count = quick_count(directory, 0)
    
    # Extrapolate to full depth based on estimation depth vs actual max_depth
    if count > 0:
        scaled = count * (max_depth // 2) if max_depth > 2 else count
        return min(scaled, count * 10)  # Cap at 10x to avoid ridiculous estimates
    return 0

def get_folder_structure(directory: str, ignored_patterns: List[Tuple[str, str]], max_depth: int) -> Dict[str, Any]:
    """
    Get the folder structure of a directory with token counts.
    Now returns immediately with estimated counts, accurate counts calculated in background.
    
    Args:
        directory: The directory to get the structure of
        ignored_patterns: Patterns to ignore
        max_depth: Maximum depth to traverse
        
    Returns:
        Dict with folder structure including token counts
    """
    logger.debug(f"🔍 PERF: Starting ULTRA-FAST folder scan for directory: {directory}")
    
    # CRITICAL FIX: Don't call get_cached_folder_structure_with_tokens here
    # That function can trigger background scans that call THIS function -> infinite recursion
    # Warn users if this looks like it will be slow (before expensive operations)
    detect_large_directory_and_warn(directory)

    # Use compatibility layer for tiktoken with automatic fallbacks
    from app.utils.tiktoken_compat import tiktoken
    should_ignore_fn = parse_gitignore_patterns(ignored_patterns)
    
    # Ensure max_depth is at least 15 if not specified
    if max_depth <= 0:
        max_depth = ziya_env("ZIYA_MAX_DEPTH")
    
    logger.debug(f"Getting folder structure for {directory} with max depth {max_depth}")
    
    # Track scanning progress
    scan_stats = {
        'directories_scanned': 0,
        'files_processed': 0,
        'start_time': time.time(),
        'slow_directories': [],
        # Set where a limit actually stops the walk.  Run time alone does not
        # mean the tree is partial: a scan may finish after the limit.
        'timed_out': False,
    }
    
    # Update global progress
    global _scan_progress
    # Per-directory progress slot for this scan. Progress fields are still
    # mirrored to the legacy global for older no-arg readers, but CANCELLATION
    # is per-slot only: this scan resets and checks its OWN slot, so starting
    # a scan can no longer un-cancel (or be killed by) another project's scan.
    # The no-arg cancel_scan() broadcasts to every slot instead.
    progress = _progress_slot(directory)
    progress["cancelled"] = False
    # Drop any partial tree from a previous scan so a poll during this scan's
    # startup can't be served a stale project's shallow tree.
    progress["partial_tree"] = None
    _scan_progress["partial_tree"] = None
    _now = time.time()
    progress["start_time"] = _now
    progress["last_update"] = _now
    _scan_progress["start_time"] = _now
    _scan_progress["last_update"] = _now
    
    # Check for early cancellation before expensive operations
    if progress.get("cancelled"):
        logger.info("Scan cancelled before starting")
        return {"error": "Scan cancelled by user", "cancelled": True}
    
    logger.debug("Estimating directory count for progress tracking...")
    # Quick estimate of total work for better progress reporting
    try:
        # Skip estimation for home directories - it's too slow
        home_dir = os.path.expanduser("~")
        is_home = os.path.abspath(directory).startswith(home_dir)
        
        if is_home:
            logger.debug("Skipping estimation for home directory (too large)")
            estimated_total = 0
        else:
            estimated_total = estimate_directory_count(directory, ignored_patterns, progress=progress)
        
        # Check cancellation after estimation
        if progress.get("cancelled"):
            logger.info("Scan cancelled during estimation")
            progress["active"] = False
            _scan_progress["active"] = False
            return {"error": "Scan cancelled by user", "cancelled": True}
        
    except Exception as e:
        logger.warning(f"Failed to estimate directory count: {e}")
        estimated_total = 0
    
    progress["estimated_total"] = estimated_total
    _scan_progress["estimated_total"] = estimated_total
    logger.debug(f"Estimated ~{estimated_total} directories to scan" if estimated_total > 0 else "Starting scan without estimate (will show raw counts)")
    # Set a maximum time limit for scanning. Default 120s accommodates large
    # source trees; extreme cases can extend via ZIYA_SCAN_TIMEOUT.
    max_scan_time = ziya_env("ZIYA_SCAN_TIMEOUT", default=120)
    
    # Track progress for intelligent timeout
    last_progress_check = {'time': time.time(), 'directories': 0}
    
    # Add progress tracking
    last_progress_time = time.time()
    progress_interval = 2.0  # Log progress every 2 seconds
    last_stderr_progress_time = time.time()

    # Per-scan visited set. The old module-global set was shared by every
    # concurrent scan and cleared at each scan start — a scan starting for
    # project B mid-scan of project A wiped A's symlink-loop protection.
    visited_dirs: set = set()
    
    # Process the root directory using breadth-first strategy:
    # Scan everything up to BFS_DEPTH_THRESHOLD first so the UI has a
    # usable tree quickly, then go deeper for directories that were deferred.
    BFS_DEPTH_THRESHOLD = 6
    deferred_dirs: list = []  # [(parent_children_dict, entry_name, entry_path, depth, effective_max)]

    MAX_DEFERRED = 5000  # Prevent OOM on extremely wide trees
    MAX_ENTRIES_PER_DIR = 10000  # Skip pathologically large flat directories

    def process_dir_bfs(path: str, depth: int, effective_max: int = 0, symlink_hops: int = 0,
                        node: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Process a directory, deferring children beyond BFS_DEPTH_THRESHOLD.

        Args:
            effective_max: When > 0, overrides the global max_depth for this
                subtree (set by DirectoryScanProvider customizations).
            symlink_hops: Count of symlink hops taken to reach this directory.
            node: When provided, it is filled IN PLACE — the caller has
                already attached it to the parent's children, so polls of the
                live partial tree see this subtree populate progressively.
        """
        nonlocal last_progress_check

        dir_basename = os.path.basename(path.rstrip(os.sep))

        if dir_basename in {
            'Library', 'CoreSimulator', 'Containers', 'Caches', 'Logs',
            'Application Support', 'Developer', 'News', 'Trial',
            '.Trash', 'Downloads', 'Applications', 'Movies', 'Music', 'Pictures'
        }:
            return {'token_count': 0}

        local_max = effective_max if effective_max > 0 else max_depth

        if depth > local_max:
            return {'token_count': 0}

        try:
            real_path = os.path.realpath(path)
        except (OSError, ValueError):
            return {'token_count': 0}
        if real_path in visited_dirs:
            return {'token_count': 0}
        visited_dirs.add(real_path)

        dir_start_time = time.time()

        if progress.get("cancelled"):
            progress["active"] = False
            _scan_progress["active"] = False
            return {'token_count': 0, 'cancelled': True}

        current_time = time.time()
        elapsed = current_time - scan_stats['start_time']

        if elapsed - (last_progress_check['time'] - scan_stats['start_time']) > 10:
            dirs_since = scan_stats['directories_scanned'] - last_progress_check['directories']
            if dirs_since > 0:
                last_progress_check = {'time': current_time, 'directories': scan_stats['directories_scanned']}
            elif elapsed > max_scan_time:
                scan_stats['timed_out'] = True
                return {'token_count': 0, 'timeout': True}

        if elapsed > max_scan_time * 2:
            scan_stats['timed_out'] = True
            return {'token_count': 0, 'timeout': True}

        nonlocal last_progress_time
        scan_stats['directories_scanned'] += 1
        _prog = {
            "directories": scan_stats['directories_scanned'],
            "files": scan_stats['files_processed'],
            "elapsed": int(elapsed)
        }
        progress["progress"] = _prog
        _scan_progress["progress"] = _prog
        _pt = time.time()
        progress["last_update"] = _pt
        _scan_progress["last_update"] = _pt

        # Yield the GIL so the uvicorn event loop -- which runs in this same
        # process -- can serve requests while the scan proceeds. This walk is
        # pure-Python CPU work with no I/O waits of its own, so without an
        # explicit yield it starves static chunk fetches and /api handlers,
        # making lazy-loaded UI components appear not to respond at all.
        if scan_stats['directories_scanned'] % 32 == 0:
            time.sleep(0.001)
        else:
            time.sleep(0)

        # Fill the caller-attached node in place when given, so the live
        # partial tree published to pollers populates as the scan proceeds.
        result = node if node is not None else {'token_count': 0, 'children': {}}
        result.setdefault('children', {})
        total_tokens = 0

        # Ask directory-scan providers for per-child customizations
        scan_custom = None
        try:
            from app.plugins import get_directory_scan_providers
            for prov in get_directory_scan_providers():
                scan_custom = prov.customize_scan(path, depth, max_depth)
                if scan_custom is not None:
                    break
        except Exception as exc:
            logger.debug(f"Directory scan provider error: {exc}")

        try:
            dir_scanner = os.scandir(path)
        except (PermissionError, OSError) as e:
            logger.debug(f"Cannot access directory {path}: {e}")
            return {'token_count': 0}

        # Materialize entries with a circuit breaker for pathologically large dirs.
        # os.scandir is lazy; we consume entries one at a time to stay interruptible.
        entries = []
        try:
            for de in dir_scanner:
                entries.append(de)
                if len(entries) > MAX_ENTRIES_PER_DIR:
                    logger.warning(f"⚠️ Directory {path} has >{MAX_ENTRIES_PER_DIR} entries, truncating scan")
                    break
        except (PermissionError, OSError) as e:
            logger.debug(f"Error reading directory entries {path}: {e}")
        finally:
            dir_scanner.close()

        for de in entries:
            entry = de.name
            if progress.get("cancelled"):
                break

            current_time = time.time()
            elapsed = current_time - scan_stats['start_time']
            if current_time - last_progress_time > progress_interval:
                progress_pct = f" ({scan_stats['directories_scanned']}/{estimated_total}, {scan_stats['directories_scanned']*100//max(estimated_total,1)}%)" if estimated_total > 0 else ""
                logger.debug(f"📊 Scan progress: {scan_stats['directories_scanned']} dirs{progress_pct}, {scan_stats['files_processed']} files in {elapsed:.1f}s")
                last_progress_time = current_time

                nonlocal last_stderr_progress_time
                if current_time - last_stderr_progress_time > 5.0:
                    import sys
                    print(f"\r⏳ Scanning... {scan_stats['directories_scanned']} directories, "
                          f"{scan_stats['files_processed']} files ({elapsed:.0f}s elapsed)",
                          end='', file=sys.stderr, flush=True)
                    last_stderr_progress_time = current_time

            if entry.startswith('.'):
                continue

            entry_path = de.path
            # Symlink hop budget: follow up to MAX_SYMLINK_HOPS (default 1).
            # A shared asset linked at the root is 1 hop; any symlink found
            # while already inside a symlinked subtree is 2+ and is skipped.
            # Combined with the permanent realpath visited-set, this prevents
            # Brazil-style cross-package symlink webs from exploding the scan
            # while still allowing legitimate root-level shared-asset links.
            # Explicit --include names override the hop budget.
            try:
                is_symlink = de.is_symlink()
            except OSError:
                continue
            entry_hops = symlink_hops
            if is_symlink:
                if entry not in _included_symlink_names:
                    entry_hops = symlink_hops + 1
                    if entry_hops > MAX_SYMLINK_HOPS:
                        continue
            try:
                is_dir = de.is_dir(follow_symlinks=is_symlink)
                is_file = de.is_file(follow_symlinks=False) if not is_dir else False
            except OSError:
                continue

            check_path = entry_path + os.sep if is_dir else entry_path
            if should_ignore_fn(check_path):
                continue

            if is_dir:
                # Apply scan customization masks
                if scan_custom is not None:
                    if entry in scan_custom.exclude_children:
                        continue
                    if (scan_custom.include_only_children is not None
                            and entry not in scan_custom.include_only_children):
                        continue

                # Determine effective max_depth for this child
                child_max = local_max
                if scan_custom is not None:
                    override = scan_custom.child_max_depth_overrides.get(entry)
                    if override is not None:
                        child_max = override
                    elif scan_custom.default_child_max_depth is not None:
                        child_max = scan_custom.default_child_max_depth

                if depth < child_max:
                    if len(deferred_dirs) >= MAX_DEFERRED:
                        # Too many deferred dirs — skip to prevent OOM
                        pass
                    elif depth >= BFS_DEPTH_THRESHOLD:
                        # Defer: record a placeholder so the UI sees the directory exists
                        result['children'][entry] = {'token_count': 0, 'children': {}}
                        deferred_dirs.append((result['children'], entry, entry_path, depth + 1, child_max, entry_hops))
                    else:
                        # Attach the child node BEFORE recursing so the live
                        # partial tree shows this directory (and its contents
                        # as they are found) during the recursion, not only
                        # after the whole subtree completes.
                        child_node: Dict[str, Any] = {'token_count': 0, 'children': {}}
                        result['children'][entry] = child_node
                        sub_result = process_dir_bfs(entry_path, depth + 1, child_max, entry_hops, node=child_node)
                        if sub_result['token_count'] > 0 or sub_result.get('children'):
                            total_tokens += sub_result['token_count']
                            result['token_count'] = total_tokens
                        else:
                            result['children'].pop(entry, None)
            elif is_file:
                tokens = estimate_tokens_fast(entry_path)
                if tokens >= 0 or tokens == -1:
                    scan_stats['files_processed'] += 1
                    result['children'][entry] = {'token_count': tokens}
                    if tokens > 0:
                        total_tokens += tokens
                        result['token_count'] = total_tokens

        result['token_count'] = total_tokens

        dir_time = time.time() - dir_start_time
        if dir_time > 2.0:
            scan_stats['slow_directories'].append((path, dir_time, 'slow_directory'))

        return result

    def _rollup_token_counts(node: Dict[str, Any], _depth: int = 0) -> int:
        """Recompute directory token_counts bottom-up over the whole tree.

        Phase-2 (deferred) subtrees fill their placeholder nodes in place,
        but their totals were never propagated upward, so tokens found below
        BFS_DEPTH_THRESHOLD were missing from every ancestor directory's
        token_count. One in-memory pass after the walk fixes all totals.
        Files (no 'children' key) keep their own counts; negative markers
        (unreadable/binary, -1) contribute 0 to parent sums.
        """
        children = node.get('children')
        if not children or _depth > 60:
            tc = node.get('token_count', 0)
            return tc if isinstance(tc, int) and tc > 0 else 0
        total = 0
        for child in list(children.values()):
            if isinstance(child, dict):
                total += _rollup_token_counts(child, _depth + 1)
        node['token_count'] = total
        return total

    # Live tree: publish the root's children dict BEFORE the walk begins.
    # process_dir_bfs fills nodes in place (attach-before-recurse), so a
    # concurrent poll sees top-level entries within the first scandir and
    # watches the tree deepen progressively, instead of waiting for all of
    # Phase 1 (minutes on big trees) before the first paint.
    root_result: Dict[str, Any] = {'token_count': 0, 'children': {}}
    progress["partial_tree"] = root_result['children']
    _scan_progress["partial_tree"] = root_result['children']

    # Phase 1: BFS — scan everything up to BFS_DEPTH_THRESHOLD
    process_dir_bfs(directory, 1, node=root_result)

    # Phase 2: Process deferred deep directories (breadth-first order)
    if deferred_dirs:
        logger.info(f"📂 BFS Phase 2: Processing {len(deferred_dirs)} deferred deep directories")
    while deferred_dirs:
        if progress.get("cancelled"):
            break
        elapsed = time.time() - scan_stats['start_time']
        if elapsed > max_scan_time * 2:
            logger.warning(f"Timeout during BFS phase 2 at {elapsed:.1f}s, {len(deferred_dirs)} dirs remaining")
            scan_stats['timed_out'] = True
            break
        parent_children, entry_name, entry_path, depth, eff_max, hops = deferred_dirs.pop(0)
        # Fill the existing placeholder in place so polls of the live tree
        # see deep directories populate progressively during Phase 2.
        placeholder = parent_children.get(entry_name)
        if not isinstance(placeholder, dict):
            placeholder = {'token_count': 0, 'children': {}}
            parent_children[entry_name] = placeholder
        sub_result = process_dir_bfs(entry_path, depth, eff_max, hops, node=placeholder)
        if not (sub_result['token_count'] > 0 or sub_result.get('children')):
            # Remove empty placeholder
            parent_children.pop(entry_name, None)

    # Bubble Phase-2 subtree tokens up to ancestor directory totals (also
    # corrects totals when Phase 2 was cut short by cancel/timeout).
    _rollup_token_counts(root_result)
    
    # Check if we need to include external paths
    # Note: The ignore pattern override above handles paths within the codebase
    # This section handles absolute paths outside the codebase directory
    include_dirs = ziya_env("ZIYA_INCLUDE_DIRS")
    if include_dirs:
        logger.info(f"Processing external paths: {include_dirs}")
        external_paths = include_dirs.split(',')
        
        # Process each external path
        for ext_path in external_paths:
            ext_path = ext_path.strip()
            if not ext_path:
                continue
                
            # Resolve the path relative to the project root if not absolute.
            # Paths inside the project root are already handled by the
            # pattern-override mechanism in get_ignored_patterns() — they
            # just need their default exclusion removed, not a second tree
            # entry.  Only truly external paths (outside the project root)
            # should be grafted onto the tree here.
            resolved = os.path.realpath(os.path.join(directory, ext_path)) if not os.path.isabs(ext_path) else os.path.realpath(ext_path)
            project_real = os.path.realpath(directory)
            if resolved == project_real or resolved.startswith(project_real + os.sep):
                logger.debug(f"Skipping --include path '{ext_path}' — it is inside the project root and already handled by pattern overrides")
                continue

            # Skip if path doesn't exist
            if not os.path.exists(ext_path):
                logger.warning(f"External path does not exist: {ext_path}")
                continue
                
            # Skip if not a directory
            if not os.path.isdir(ext_path):
                logger.warning(f"External path is not a directory: {ext_path}")
                continue
                
            logger.info(f"Including external path: {ext_path}")
            
            # Resolve the real path so ignore patterns match resolved paths
            # (scandir follows symlinks, producing real paths not symlink paths)
            ext_real_path = os.path.realpath(ext_path)
            original_should_ignore_fn = should_ignore_fn
            if ext_real_path != os.path.realpath(directory):
                ext_patterns = list(ignored_patterns)
                # Duplicate all patterns scoped to the external dir's real path
                for pat, _ in ignored_patterns:
                    ext_patterns.append((pat, ext_real_path))
                # Load .gitignore from the external directory
                ext_gitignore = os.path.join(ext_real_path, '.gitignore')
                if os.path.isfile(ext_gitignore):
                    try:
                        with open(ext_gitignore, 'r') as f:
                            for line in f:
                                line = line.rstrip('\n\r')
                                if line and not line.startswith('#'):
                                    ext_patterns.append((line, ext_real_path))
                    except (IOError, OSError):
                        pass
                should_ignore_fn = parse_gitignore_patterns(ext_patterns)

            # Process the external directory
            ext_result = process_dir_bfs(ext_real_path, 1)

            # Restore original ignore function for subsequent external paths
            should_ignore_fn = original_should_ignore_fn
            
            # Add the external directory to the root result
            if ext_result['token_count'] > 0 or ext_result.get('children'):
                # Use the basename as the key
                basename = os.path.basename(ext_path)
                # If the basename already exists, use the full path
                if basename in root_result.get('children', {}):
                    basename = ext_path.replace('/', '_').replace('\\', '_')
                
                # Add to root result
                if 'children' not in root_result:
                    root_result['children'] = {}
                root_result['children'][basename] = ext_result
                root_result['token_count'] += ext_result['token_count']
                logger.info(f"Added external path {ext_path} as {basename} with {ext_result['token_count']} tokens")
    
    # Mark scanning as complete
    progress["active"] = False
    _scan_progress["active"] = False
    # Scan finished; the authoritative tree is now cached by the caller.
    progress["partial_tree"] = None
    _scan_progress["partial_tree"] = None
    
    # Return just the children of the root to match expected format
    total_time = time.time() - scan_stats['start_time']
    
    # Print completion message to stdout for visibility
    print(f"✅ Folder scan completed: {scan_stats['directories_scanned']} dirs, {scan_stats['files_processed']} files in {total_time:.1f}s")
    
    if scan_stats['timed_out']:
        logger.debug(f"Partial results: {scan_stats['directories_scanned']} dirs, {scan_stats['files_processed']} files")
        # Ensure we return whatever we have so far
        if not root_result.get('children'):
            logger.error("No partial results available after timeout")
            return {"error": f"Scan timed out after {total_time:.0f}s with no results", "timeout": True}
    
    if scan_stats['slow_directories']:
        logger.debug(f"Found {len(scan_stats['slow_directories'])} slow operations:")
        for path, duration, reason in scan_stats['slow_directories'][:5]:  # Log top 5
            logger.debug(f"  {path}: {duration:.2f}s ({reason})")
            
    result = root_result.get('children', {})
    logger.debug(f"root_result keys: {list(root_result.keys())}")
    logger.debug(f"root_result has {len(root_result.get('children', {}))} children")
    
    # Add metadata flags at the top level, not inside children
    if scan_stats['timed_out']:
        logger.warning(
            f"Folder scan stopped at its time limit after {total_time:.0f}s "
            f"(ZIYA_SCAN_TIMEOUT: {max_scan_time}s without progress, "
            f"{max_scan_time * 2}s overall), returning partial results with "
            f"{len(result)} top-level entries")
        # Return metadata alongside children, not inside children
        return {
            **result,
            '_timeout': True,
            '_partial': True
        }
    
    # Check if cancelled
    if progress.get("cancelled"):
        return {
            **result,
            '_cancelled': True
        }
    
    logger.debug(f"Returning folder structure with {len(result)} top-level entries")
    return result

def estimate_tokens_calibrated(file_path: str, content: Optional[str] = None) -> int:
    """
    Estimate tokens using model-aware calibrated data.
    
    Falls back gracefully if calibration not available.
    """
    try:
        from app.utils.token_calibrator import get_token_calibrator
        
        calibrator = get_token_calibrator()
        
        # Read content if not provided
        if content is None:
            content = read_file_content(file_path)
            if not content:
                return 0
        
        return calibrator.estimate_tokens(content, file_path)
        
    except Exception as e:
        # Fall back to fast estimation silently
        logger.debug(f"Calibrated estimation unavailable, using fast: {e}")
        return estimate_tokens_fast(file_path)

def estimate_tokens_fast(file_path: str) -> int:
    """Fast token estimation based on file size and type."""
    try:
        from app.utils.token_calibrator import get_token_calibrator
        # Check for tool-backed files first (before any file I/O)
        if is_tool_backed_file(file_path):
            return -1  # Special marker for tool-backed files
        
        # Get file size
        file_size = os.path.getsize(file_path)
        
        # Handle document files specially (PDF, DOCX, XLSX, PPTX)
        # These are compressed binary formats where file_size != text content size
        _, ext = os.path.splitext(file_path.lower())
        from app.utils.document_extractor import archive_kind, estimate_archive_tokens
        if archive_kind(file_path):
            # Sized from the archive itself and the extractor's own caps;
            # the file_size/40 document heuristic below is far off for an
            # archive of text.
            return estimate_archive_tokens(file_path)

        if ext in {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx'}:
            calibrator = get_token_calibrator()
            
            # Check cache first
            cached = calibrator.get_cached_document_tokens(file_path)
            if cached and cached.get('is_accurate'):
                # Return accurate count if available
                return cached.get('actual_tokens', 0)
            elif cached:
                # Return cached estimate if available
                return cached.get('estimated_tokens', 0)

            # Large PDFs get replaced by a stub (outline + head/tail excerpts)
            # at context-include time, so the heuristic file_size/40 massively
            # overstates actual context cost.  Short-circuit to the stub's
            # approximate token budget so the file-tree display matches reality.
            # should_use_pdf_rag only does a cheap pypdf page-count check, not
            # a full index build.
            if ext == '.pdf':
                try:
                    from app.utils.pdf_rag import should_use_pdf_rag
                    if should_use_pdf_rag(file_path):
                        return 3000  # approximate stub size: metadata + outline + 4 pages + instructions
                except Exception as e:
                    logger.debug(f"should_use_pdf_rag check failed for {file_path}: {e}")
            
            # Use calibrator's heuristic which has correct compression ratios
            return calibrator.get_document_estimate_heuristic(file_path, file_size)
        
        # For very large files (>10MB), estimate tokens without reading
        # This prevents hanging on huge files while keeping them visible
        if file_size > 10 * 1024 * 1024:  # 10MB
            logger.debug(f"Large file detected: {file_path} ({file_size / (1024*1024):.1f}MB) - using size-based estimate")
            # Rough estimate: 4.1 chars per token
            base_chars_per_token = 4.1
            estimated_tokens = int(file_size / base_chars_per_token)
            multiplier = get_file_type_multiplier(file_path)
            return int(estimated_tokens * multiplier)
        
        # Quick binary check using file extension
        _, ext = os.path.splitext(file_path.lower())
        if ext in {'.pyc', '.pyo', '.pyd', '.ico', '.png', '.jpg', '.jpeg', '.gif', '.svg', '.pcap', '.pcapng',
                  '.core', '.bin', '.exe', '.dll', '.so', '.dylib', '.class',
                  '.woff', '.woff2', '.ttf', '.eot', '.zip', '.key', '.crt', '.p12', '.pfx',
                  '.der', '.pem', '.stl', '.obj', '.fbx', '.blend'}:  # Binary 3D formats only
            return 0
        
        # Size-based estimate using the calibrator's LEARNED chars/token ratio
        # for this model+file-type, so the file-tree display tracks the same
        # calibration that learns from real API responses. Content-free: uses
        # only the extension, never reads the file (keeps the scan fast).
        #
        # The legacy FILE_TYPE_MULTIPLIER is a per-type fudge factor; applying
        # it on top of a learned per-type ratio would double-compensate. So we
        # apply the multiplier ONLY when the ratio is NOT type-specific
        # (global/fallback tiers) — preserving today's behavior for file types
        # the calibrator hasn't learned yet.
        try:
            calibrator = get_token_calibrator()
            chars_per_token, source = calibrator.get_display_ratio(ext)
        except Exception:
            chars_per_token, source = 4.1, 'fallback'
        if chars_per_token <= 0:
            chars_per_token = 4.1
            source = 'fallback'

        estimated_tokens = file_size / chars_per_token
        if source in ('global', 'fallback'):
            estimated_tokens *= get_file_type_multiplier(file_path)
        return int(estimated_tokens)
    except (OSError, IOError):
        return 0

# Folder-structure cache, keyed by (directory, max_depth, gitignore_hash).
# Entries older than TOKEN_CACHE_TTL are evicted on access; whole cache
# is capped at TOKEN_CACHE_MAX_ENTRIES.
_token_cache: Dict[str, Dict[str, Any]] = {}
_token_cache_times: Dict[str, float] = {}   # per-entry timestamps
_cache_lock = threading.Lock()
TOKEN_CACHE_TTL = 300          # 5 minutes
TOKEN_CACHE_MAX_ENTRIES = 16   # typical use is 1-2 per codebase

# Global thread management for background token calculation
_background_thread = None
_background_thread_lock = threading.Lock()

# Background accurate token counts, keyed by the normalized directory they
# were computed for, then by path relative to it.  Was a flat {rel: count}
# dict overwritten by whichever directory's background pass finished last,
# so a request for another project could be answered with that project's
# count for any file sharing a relative path (app/__init__.py, README.md).
_accurate_token_cache: Dict[str, Dict[str, int]] = {}


def _accurate_cache_key(directory: str) -> str:
    return os.path.realpath(os.path.abspath(directory))


def get_cached_accurate_counts(directory: Optional[str]) -> Dict[str, int]:
    """Background accurate counts for *directory*; empty when none."""
    if not directory:
        return {}
    return _accurate_token_cache.get(_accurate_cache_key(directory), {})

def ensure_background_token_calculation(directory: str, ignored_patterns: List[Tuple[str, str]], max_depth: int):
    """
    Ensure background token calculation is running for the given directory.
    This is the single entry point for starting background calculation.
    """
    if not is_background_calculation_running():
        logger.debug(f"🔍 PERF: Ensuring background token calculation for {directory}")
        start_background_token_calculation(directory, ignored_patterns, max_depth)
    else:
        logger.debug("🔍 PERF: Background token calculation already running")

def get_cached_folder_structure_with_tokens(directory: str, ignored_patterns: List[Tuple[str, str]], max_depth: int) -> Optional[Dict[str, Any]]:
    """Get cached folder structure if available and fresh."""
    cache_key = f"{directory}:{max_depth}:{hash(str(ignored_patterns))}"
    current_time = time.time()

    with _cache_lock:
        ts = _token_cache_times.get(cache_key, 0)
        if cache_key in _token_cache and (current_time - ts) < TOKEN_CACHE_TTL:
            logger.debug("🔍 PERF: Returning cached folder structure with tokens")
            ensure_background_token_calculation(directory, ignored_patterns, max_depth)
            return _token_cache[cache_key]
        # Drop stale entry if present
        if cache_key in _token_cache:
            _token_cache.pop(cache_key, None)
            _token_cache_times.pop(cache_key, None)

    return None

def cache_folder_structure_with_tokens(directory: str, ignored_patterns: List[Tuple[str, str]], max_depth: int, result: Dict[str, Any]):
    """Cache folder structure with tokens (with TTL eviction + size cap)."""
    cache_key = f"{directory}:{max_depth}:{hash(str(ignored_patterns))}"
    current_time = time.time()

    with _cache_lock:
        # Evict TTL-expired entries on write
        stale = [k for k, ts in _token_cache_times.items()
                 if (current_time - ts) >= TOKEN_CACHE_TTL]
        for k in stale:
            _token_cache.pop(k, None)
            _token_cache_times.pop(k, None)

        _token_cache[cache_key] = result
        _token_cache_times[cache_key] = current_time

        # Cap total entries — oldest-first eviction if over the cap
        if len(_token_cache) > TOKEN_CACHE_MAX_ENTRIES:
            overflow = len(_token_cache) - TOKEN_CACHE_MAX_ENTRIES
            sorted_keys = sorted(_token_cache_times.items(), key=lambda kv: kv[1])
            for k, _ in sorted_keys[:overflow]:
                _token_cache.pop(k, None)
                _token_cache_times.pop(k, None)

        logger.debug(f"🔍 PERF: Cached folder structure with {len(result)} entries")

def start_background_token_calculation(directory: str, ignored_patterns: List[Tuple[str, str]], max_depth: int):
    """Start background thread to calculate accurate token counts (with deduplication)."""
    global _background_thread, _background_thread_lock
    
    with _background_thread_lock:
        # Check if a background thread is already running
        if _background_thread is not None and _background_thread.is_alive():
            logger.debug("🔍 PERF: Background token calculation already in progress, skipping duplicate request")
            return
        
        logger.debug(f"🔍 PERF: Starting new background token calculation thread for {directory}")
    
    def calculate_accurate_tokens():
        try:
            logger.debug(f"🔍 PERF: Starting background accurate token calculation for {directory}")
            
            # Early return is still in place - remove it when ready to re-enable
            logger.debug("🔍 PERF: Background token calculation temporarily disabled")
            return
            
            # Use compatibility layer for tiktoken with automatic fallbacks
            from app.utils.tiktoken_compat import tiktoken
            
            if tiktoken is None:
                return
            encoding = tiktoken.get_encoding("cl100k_base")
            should_ignore_fn = parse_gitignore_patterns(ignored_patterns)
            
            accurate_counts = {}
            files_processed = 0
            
            for root, dirs, files in os.walk(directory):
                # Filter directories
                dirs[:] = [d for d in dirs 
                          if not should_ignore_fn(os.path.join(root, d)) 
                          and not d.startswith('.') 
                          and (not os.path.islink(os.path.join(root, d)) or d in _included_symlink_names)]
                
                for file in files:
                    file_path = os.path.join(root, file)
                    if should_ignore_fn(file_path) or file.startswith('.'):
                        continue
                    
                    if not is_processable_file(file_path):
                        continue
                    
                    try:
                        # Same function the on-demand endpoint uses, so a
                        # cached count and a computed one always agree (the
                        # old inline copy skipped files over 50k tokens and
                        # the per-model calibration).
                        adjusted_count = get_accurate_token_count(file_path)
                        if adjusted_count > 0:
                            rel_path = os.path.relpath(file_path, directory)
                            accurate_counts[rel_path] = adjusted_count
                            files_processed += 1
                            if files_processed % 1000 == 0:
                                logger.debug(f"🔍 PERF: Background processed {files_processed} files so far")
                    except Exception as e:
                        logger.debug(f"Error processing {file_path}: {e}")
                        continue
            
            # Update cache with accurate counts
            logger.debug(f"🔍 PERF: Background calculation complete: {files_processed} files processed")
            # Store accurate counts in a separate cache for API access
            logger.debug(f"🔍 PERF: Storing {len(accurate_counts)} accurate token counts in cache")
            _accurate_token_cache[_accurate_cache_key(directory)] = accurate_counts
            
            # Also update the folder structure cache with accurate counts
            cache_key = f"{directory}:{max_depth}:{hash(str(ignored_patterns))}"
            with _cache_lock:
                if cache_key in _token_cache:
                    _token_cache[cache_key]["_accurate_tokens"] = accurate_counts
                    logger.debug(f"🔍 PERF: Updated folder cache with {len(accurate_counts)} accurate token counts")
            
        except Exception as e:
            logger.error(f"Background token calculation failed: {e}")
        finally:
            # Clean up thread reference when done
            global _background_thread
            with _background_thread_lock:
                _background_thread = None
            logger.debug("🔍 PERF: Background token calculation thread completed")
    
    with _background_thread_lock:
        _background_thread = threading.Thread(target=calculate_accurate_tokens, daemon=True, name="TokenCalculation")
        _background_thread.start()
        logger.debug(f"🔍 PERF: Background thread started: {_background_thread.name}")

def is_background_calculation_running() -> bool:
    """Check if background token calculation is currently running."""
    global _background_thread, _background_thread_lock
    
    with _background_thread_lock:
        return _background_thread is not None and _background_thread.is_alive()

def get_background_calculation_status() -> dict:
    """Get status of background token calculation."""
    return {
        "running": is_background_calculation_running(),
        "thread_name": _background_thread.name if _background_thread and _background_thread.is_alive() else None
    }

def get_accurate_token_count(file_path: str) -> int:
    """
    Get accurate token count for a specific file using tiktoken.
    This is the slow but precise method - use sparingly.
    """
    from app.utils.token_calibrator import get_token_calibrator
    # Use compatibility layer for tiktoken with automatic fallbacks
    from app.utils.tiktoken_compat import tiktoken
    
    try:
        # Tool-backed files should return special marker
        if is_tool_backed_file(file_path):
            return -1  # Special marker
        
        # Handle document files (PDF, DOCX, XLSX, PPTX) by extracting text
        _, ext = os.path.splitext(file_path.lower())
        from app.utils.document_extractor import archive_kind
        if ext in {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx'} or archive_kind(file_path):
            # For large PDFs, extract_document_text would synchronously build
            # a BM25 index over every page — for a 5000-page manual this can
            # block the event loop for minutes and hang the server.  Detect
            # that case early and return the stub-size estimate.  The index
            # gets built lazily when the model first calls a pdf_* MCP tool.
            if ext == '.pdf':
                try:
                    from app.utils.pdf_rag import should_use_pdf_rag
                    if should_use_pdf_rag(file_path):
                        logger.info(f"📄 Large PDF {os.path.basename(file_path)} — returning stub-size estimate (index build deferred)")
                        return 3000
                except Exception as e:
                    logger.debug(f"should_use_pdf_rag check failed for {file_path}: {e}")

            from app.utils.document_extractor import extract_document_text
            
            if not is_document_file(file_path):
                return 0
            
            # Extract text content
            text = extract_document_text(file_path)
            if not text:
                logger.warning(f"Failed to extract text from document: {file_path}")
                return 0
            
            # Count tokens in extracted text
            encoding = tiktoken.get_encoding("cl100k_base")
            token_count = len(encoding.encode(text))
            
            # Update cache with accurate count
            calibrator = get_token_calibrator()
            cached = calibrator.get_cached_document_tokens(file_path)
            if cached:
                calibrator.cache_document_estimate(
                    file_path,
                    file_size=cached.get('file_size', os.path.getsize(file_path)),
                    estimated_tokens=cached.get('estimated_tokens', 0),
                    is_accurate=True,
                    actual_tokens=token_count,
                    text_length=len(text)
                )
                logger.info(f"📄 Document {os.path.basename(file_path)}: "
                          f"{cached.get('estimated_tokens', 0):,} (est) → {token_count:,} (actual) tokens")
            
            return token_count
        
        encoding = tiktoken.get_encoding("cl100k_base")
        
        # Skip binary files
        if not is_processable_file(file_path):
            logger.debug(f"Skipping binary/unprocessable file: {file_path}")
            return 0
                
        # Read file and count tokens
        content = read_file_content(file_path)
        if content:
            # No size ceiling.  A large file still goes into the prompt in
            # full, and returning 0 here made /api/accurate-token-count report
            # it as a valid zero rather than an error (a 373 KB tsx counted as
            # nothing while the provider billed ~97k tokens for it).
            raw = len(encoding.encode(content))
            return _calibrate_accurate_count(file_path, len(content), raw)
        return 0
    except Exception as e:
        logger.debug(f"Error counting tokens in {file_path}: {e}")
        return 0


def _calibrate_accurate_count(file_path: str, char_count: int, tiktoken_count: int) -> int:
    """Scale a cl100k tiktoken count to the current model's learned density.

    tiktoken's cl100k_base is not the tokenizer of any model Ziya sends to;
    on fable-5.1 it under-counts source by ~40% (manager.py: 29.7k cl100k vs
    49.2k billed).  The calibrator already learns chars/token per model and
    file type from real usage events, and the tree estimate uses it — but
    this "accurate" path bypassed it, and the gauge prefers this path
    whenever it is non-zero.  Route through the same learned ratio, never
    reporting less than tiktoken.  The learned ratio is measured on prompt
    text (with line-number prefixes), so applying it to raw file chars still
    under-counts by the prefix share; that residual is the context-estimate
    endpoint's job, not this function's.
    """
    try:
        from app.utils.token_calibrator import get_token_calibrator
        _, ext = os.path.splitext(file_path.lower())
        ratio, source = get_token_calibrator().get_display_ratio(ext)
    except Exception as e:
        logger.debug(f"Calibrated ratio unavailable for {file_path}: {e}")
        return tiktoken_count
    if source == 'fallback' or ratio <= 0:
        return tiktoken_count
    return max(tiktoken_count, int(char_count / ratio))

def get_scan_progress(directory=None):
    """Get current scan progress.

    directory=None returns the legacy global slot (unchanged behavior); a
    directory returns that project's per-scan progress.
    """
    return _progress_slot(directory).copy()

def cancel_scan(directory=None):
    """Cancel a scan operation.

    directory=None is a cancel-all broadcast (used at server shutdown): it
    sets the cancelled flag on the legacy global slot AND every per-directory
    slot so all in-flight scans stop. A directory cancels only that project's
    scan. Returns whether any addressed slot was active at cancel time.
    """
    if directory is None:
        _scan_progress["cancelled"] = True
        any_active = bool(_scan_progress.get("active"))
        for slot in list(_scan_progress_by_dir.values()):
            slot["cancelled"] = True
            any_active = any_active or bool(slot.get("active"))
        return any_active
    slot = _progress_slot(directory)
    slot["cancelled"] = True
    return slot["active"]

def get_basic_folder_structure(directory: str) -> Dict[str, Any]:
    """
    Get a basic folder structure as fallback when full scanning fails.
    This provides minimal functionality instead of perpetual scanning state.
    """
    try:
        basic_structure = {"children": {}}
        
        # Try to list immediate directory contents only
        for item in os.listdir(directory):
            if item.startswith('.'):
                continue  # Skip hidden files/folders
            item_path = os.path.join(directory, item)
            if os.path.isdir(item_path):
                basic_structure["children"][item] = {"children": {}, "token_count": 0}
            elif os.path.isfile(item_path):
                basic_structure["children"][item] = {"token_count": 0}
                
        return basic_structure
    except Exception as e:
        logger.error(f"Even basic folder structure failed: {e}")
        return {"children": {}, "_error": f"Directory access failed: {str(e)}"}
