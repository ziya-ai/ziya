"""
Ziya AST Enhancer.

This module integrates the AST parsing capabilities with Ziya,
enhancing context generation with semantic code information.
"""

import os
import logging
import threading
from typing import Callable, Dict, List, Optional, Any, Set
import time

logger = logging.getLogger(__name__)

from .registry import ParserRegistry
from .unified_ast import UnifiedAST
from .. import background_pace
from ..gc_bulk_load import bulk_load
from .query_engine import ASTQueryEngine
from .python_parser import PythonASTParser
from .typescript_parser import TypeScriptASTParser
from .html_css_parser import HTMLCSSParser

class _EngineMap(dict):
    """``query_engines``: the 'project' engine is stored; a per-file engine
    is built the first time it is asked for.

    Building one for every file up front duplicated the project engine's
    indices (2.4 M objects for 3,888 files) for the sake of single-file
    lookups that most sessions never make.
    """

    def __init__(self, owner):
        super().__init__()
        self._owner = owner

    def __missing__(self, key):
        unified_ast = self._owner.ast_cache.get(key)
        if unified_ast is None:
            raise KeyError(key)
        engine = self[key] = ASTQueryEngine(unified_ast)
        return engine

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key):
        return dict.__contains__(self, key) or key in self._owner.ast_cache


class _CacheEntries:
    """What ``save_cache`` writes, built one file at a time from the index
    in memory, so saving never holds the whole serialised cache."""

    def __init__(self, ast_cache: dict, file_meta: dict):
        self._files = [(fp, ast, file_meta[fp])
                       for fp, ast in list(ast_cache.items()) if fp in file_meta]

    def __len__(self) -> int:
        return len(self._files)

    def items(self):
        for file_path, unified_ast, meta in self._files:
            yield file_path, {"mtime": meta["mtime"], "size": meta["size"],
                              "ast": unified_ast.to_compact()}


class ZiyaASTEnhancer:
    """Enhancer for Ziya using AST capabilities."""
    
    def __init__(self, ast_resolution='medium'):
        """Initialize the AST enhancer."""
        try:
            self.parser_registry = ParserRegistry()
            self._register_parsers()
        except Exception as e:
            logger.error(f"Error initializing ZiyaASTEnhancer: {e}")
            raise
        
        # AST resolution settings
        self.ast_resolution = ast_resolution
        self.resolution_settings = {
            'disabled': {'symbols_per_file': 0, 'deps_per_file': 0},
            'minimal': {'symbols_per_file': 5, 'deps_per_file': 3},
            'medium': {'symbols_per_file': 20, 'deps_per_file': 10},
            'detailed': {'symbols_per_file': 50, 'deps_per_file': 20},
            'comprehensive': {'symbols_per_file': 100, 'deps_per_file': 50}
        }
        
        self.ast_cache = {}
        self.query_engines = _EngineMap(self)
        # {path: {"mtime", "size"}} of the file each AST in ast_cache was
        # built from.  Decides what a re-index must parse again.
        self._file_meta: Dict[str, Dict[str, Any]] = {}
        self.project_ast = UnifiedAST()
        self.UnifiedAST = UnifiedAST  # Store reference for re-initialization
        self.resolution_estimates = {}
        # PenPal #133 (CWE-400): cache the resolution estimates. They are a pure
        # function of ast_cache contents (each GET /api/ast/resolutions otherwise
        # regenerates the FULL AST context for all 5 resolution levels). Reset to
        # None whenever ast_cache is rebuilt (process_codebase), recomputed lazily.
        self._estimates_cache: Optional[Dict[str, Dict[str, Any]]] = None
        # generate_ast_context() output per resolution.  Valid while
        # project_ast is the object held in _context_anchor and ast_cache has
        # the same number of files: every index pass and cache hydration
        # replaces project_ast.  GET /api/ast/status is polled and asks for
        # the token count each time; uncached, six polls at once each rebuilt
        # the whole context (stall reports of 2026-12-04).
        self._context_cache: Dict[str, str] = {}
        self._context_anchor: Any = None
        self._context_lock = threading.Lock()
        # Length of the last context built per resolution, for a caller
        # that must not wait for a build (the status poll).
        self._last_context_chars: Dict[str, int] = {}
        # True while process_codebase runs: the index changes with every
        # file, so a context built meanwhile is stale at once.
        self._indexing = False
    
    def _register_parsers(self):
        """Register available parsers."""
        # Register all language parsers
        self.parser_registry.register_parser(PythonASTParser)
        self.parser_registry.register_parser(TypeScriptASTParser)
        self.parser_registry.register_parser(HTMLCSSParser)

        # Register tree-sitter parsers for C/C++, Rust, Go, Java
        try:
            from .treesitter_parser import TreeSitterParser, _LANG_CONFIGS, _TS_AVAILABLE
            if _TS_AVAILABLE:
                for lang_key, cfg in _LANG_CONFIGS.items():
                    parser_instance_class = type(
                        f"TreeSitter_{lang_key}", (TreeSitterParser,),
                        {"_lang_key_default": lang_key,
                         "__init__": lambda self, lk=lang_key: TreeSitterParser.__init__(self, lk),
                         "get_file_extensions": classmethod(lambda cls, c=cfg: c["extensions"])})
                    self.parser_registry.register_parser(parser_instance_class)
                logger.info(f"Registered tree-sitter parsers for {len(_LANG_CONFIGS)} languages")
        except Exception as e:
            logger.debug(f"Tree-sitter parsers not available: {e}")
        
    # Directories to always skip — test fixtures contain intentionally
    # broken syntax, and .ziya/ is scratch state.
    _SKIP_DIRS = frozenset({
        'diff_test_cases', 'test_cases', 'node_modules', '__pycache__',
        '.ziya', '.git', '.svn', '.hg', 'dist', 'build', '.venv', 'venv',
        '.pytest_cache', '.mypy_cache', '.tox', 'egg-info',
        # Brazil workspace artifacts: env/ holds resolved runtime deps (can be
        # 10s of GB); env-*/ and *-runtime-* are per-package variants. These
        # aren't source and contain heavy symlink webs.
        'env', 'env-runtime', 'env-tests', 'build-tools', 'brazil-output',
    })

    def _hydrate_from_cache(self, cached_files) -> int:
        """Serve the last persisted index immediately, before any re-index.

        Populates ast_cache and the project engine straight from the disk
        cache: no tree walk, no gitignore matching.  Tool queries work from
        this point on; the re-index that follows only improves on it
        (changed files re-parsed, deleted files pruned, the project AST
        rebuilt).  *cached_files* is a mapping, or an iterable of
        ``(path, entry)`` pairs such as ``iter_cache`` gives; with the
        latter each parsed entry is released as soon as its AST is built.
        Returns the number of files hydrated.
        """
        if self.ast_cache or not cached_files:
            return 0
        items = cached_files.items() if hasattr(cached_files, "items") else cached_files
        project_ast = UnifiedAST()
        file_meta: Dict[str, Dict[str, Any]] = {}
        n = 0
        # Millions of objects that all stay: without bulk_load the collector
        # walks the whole heap each time it has grown by a quarter, holding
        # the GIL (generation-2 collections of 3.8, 4.5 and 5.8 s in this
        # loop, stall reports of 2026-12-21).
        with bulk_load(freeze=True):
            for file_path, entry in items:
                try:
                    unified_ast = UnifiedAST.from_compact(entry["ast"])
                    meta = {"mtime": entry["mtime"], "size": entry["size"]}
                except Exception as e:  # noqa: BLE001 — one bad entry must not block the rest
                    logger.debug(f"AST: cache entry for {file_path} unusable: {e}")
                    continue
                self.ast_cache[file_path] = unified_ast
                file_meta[file_path] = meta
                project_ast.merge(unified_ast)
                n += 1
            self._file_meta = file_meta
            if not n:
                return 0
            self.project_ast = project_ast
            self.query_engines['project'] = ASTQueryEngine(project_ast)
        logger.info(f"AST: serving {n} files from the disk cache while re-indexing")
        return n

    def _process_directory(self, codebase_dir: str, should_ignore_fn, max_depth: int, progress_callback=None) -> None:
        """
        Process all files in the directory and build ASTs.

        Uses a single os.walk pass with a file count cap and time deadline
        to avoid runaway scanning in large directory trees.

        Args:
            codebase_dir: Path to the codebase root
            should_ignore_fn: Function to check if a path should be ignored
            max_depth: Maximum directory depth to traverse
            progress_callback: Optional callback to report progress
        """
        # Load disk cache for this project
        from .disk_cache import iter_cache, save_cache, is_fresh
        abs_codebase = os.path.abspath(codebase_dir)
        # The disk cache only seeds an empty index.  An index already in
        # memory carries the mtime and size each AST was built from
        # (_file_meta), so re-indexing it reads nothing from the cache.
        if not self.ast_cache:
            self._file_meta = {}
            self._hydrate_from_cache(iter_cache(abs_codebase))
        cache_hits = 0
        # Files parsed fresh and files dropped this pass.  With neither, the
        # cache on disk is already current and is not written again.
        reparsed = 0
        pruned = 0

        files_processed = 0
        files_total = 0
        eligible_files = []
        start_time = time.time()
        # AST walks of large source trees can legitimately take a couple of
        # minutes; default to 180s and allow operators to raise it further via
        # ZIYA_AST_TIMEOUT. File cap likewise bumped to 50k with override via
        # ZIYA_AST_FILE_CAP — 10k was too tight for real monorepos.
        _ast_timeout = float(os.environ.get("ZIYA_AST_TIMEOUT", "180"))
        walk_deadline = start_time + _ast_timeout
        _FILE_CAP = int(os.environ.get("ZIYA_AST_FILE_CAP", "50000"))
        capped = False
        walk_truncated = False

        # Single walk: collect eligible file paths with cap and deadline
        for root, dirs, files in os.walk(codebase_dir, followlinks=False):
            if time.time() > walk_deadline:
                logger.warning(f"AST: directory walk hit {_ast_timeout:.0f}s deadline, indexing files found so far")
                walk_truncated = True
                break

            rel_path = os.path.relpath(root, codebase_dir)
            depth = 0 if rel_path == '.' else rel_path.count(os.sep) + 1
            if depth >= max_depth:
                dirs.clear()
                continue

            dirs[:] = [d for d in dirs
                       if d not in self._SKIP_DIRS
                       and not should_ignore_fn(os.path.join(root, d))]

            for file in files:
                file_path = os.path.join(root, file)
                if should_ignore_fn(file_path):
                    continue
                if self.parser_registry.get_parser(file_path):
                    eligible_files.append(file_path)
                    if len(eligible_files) >= _FILE_CAP:
                        capped = True
                        break
            if capped:
                logger.warning(f"AST: hit {_FILE_CAP} file cap, indexing partial set")
                break

        files_total = len(eligible_files)
        if progress_callback:
            progress_callback(0, files_total, 0)
        logger.debug(f"AST: found {files_total} parseable files")

        # Process collected files
        for file_path in eligible_files:
            # On the background indexing thread, pause between files so the
            # event loop gets the GIL (app/utils/background_pace.py).
            background_pace.checkpoint()
            rel_file_path = os.path.relpath(file_path, codebase_dir)
            parser_class = self.parser_registry.get_parser(file_path)
            if not parser_class:
                continue
            if 'node_modules' in rel_file_path and parser_class.__name__ == 'TypeScriptASTParser':
                continue

            try:
                meta = self._file_meta.get(file_path)
                unified_ast = None
                if meta and is_fresh(meta, file_path):
                    unified_ast = self.ast_cache.get(file_path)
                if unified_ast is not None:
                    cache_hits += 1
                else:
                    with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                        file_content = f.read()
                    parser = parser_class()
                    native_ast = parser.parse(file_path, file_content)
                    unified_ast = parser.to_unified_ast(native_ast, file_path)
                    reparsed += 1
                    try:
                        st = os.stat(file_path)
                        self._file_meta[file_path] = {"mtime": st.st_mtime, "size": st.st_size}
                    except OSError:
                        self._file_meta.pop(file_path, None)

                self.ast_cache[file_path] = unified_ast

                # A per-file engine built for the previous AST is stale; the
                # next request builds one for the new AST.
                engine = dict.get(self.query_engines, file_path)
                if engine is not None and engine.ast is not unified_ast:
                    self.query_engines.pop(file_path, None)
                # Not merged into project_ast here: merge() keeps the FIRST
                # node per id, so a re-parsed file would lose to the stale
                # hydrated copy.  The project AST is rebuilt below instead.

                files_processed += 1
                if files_processed % 10 == 0 or files_processed == files_total:
                    if progress_callback:
                        progress_percentage = int((files_processed / files_total) * 100) if files_total > 0 else 0
                        progress_callback(files_processed, files_total, progress_percentage)
                    logger.debug(f"AST indexing: {files_processed}/{files_total} files ({time.time() - start_time:.1f}s)")

            except Exception as e:
                logger.debug(f"AST: skipped {rel_file_path}: {e}")
        
        # Drop files that no longer exist (or are now ignored).  A walk cut
        # by the deadline cannot tell "gone" from "not reached", so hydrated
        # entries then stay, up to the cap.  A capped walk's files ARE the
        # index: hydrated entries beyond them used to stay too, and each
        # capped walk could add a different 50,000, so one project reached
        # 99,572 files and 66 M objects (2026-12-22).
        seen = set(eligible_files)
        stale_files = [fp for fp in self.ast_cache if fp not in seen]
        if walk_truncated and not capped:
            stale_files = stale_files[:max(0, len(self.ast_cache) - _FILE_CAP)]
        if stale_files:
            for stale in stale_files:
                self.ast_cache.pop(stale, None)
                self.query_engines.pop(stale, None)
                self._file_meta.pop(stale, None)
                pruned += 1

        # Rebuild the project-wide AST from the final per-file set and swap
        # it in whole, so readers see either the hydrated or the fresh
        # project view, never a half-merged one.
        project_ast = UnifiedAST()
        for unified_ast in self.ast_cache.values():
            project_ast.merge(unified_ast)
        self.project_ast = project_ast
        self.query_engines['project'] = ASTQueryEngine(project_ast)
        
        elapsed = time.time() - start_time
        logger.info(
            f"AST: indexed {files_processed}/{files_total} files in {elapsed:.1f}s "
            f"({cache_hits} from cache)"
        )

        # Persist cache to disk for next startup — unless it is already
        # current (nothing re-parsed, no files added or removed).
        if not (reparsed or pruned):
            logger.info("AST cache unchanged, skipping save")
        else:
            save_cache(abs_codebase, _CacheEntries(self.ast_cache, self._file_meta))

    def process_codebase(self, codebase_dir: str, ignored_patterns: Optional[List[str]] = None, max_depth: int = 15,
                         on_progress: Optional[Callable[[int, int, int], None]] = None,
                         build_context: bool = True) -> Dict[str, Any]:
        """
        Process the entire codebase and build AST representations.

        Detects hostile directories (home, filesystem root) and bails early.
        
        Args:
            codebase_dir: Path to the codebase directory
            ignored_patterns: List of patterns to ignore
            max_depth: Maximum depth for folder traversal
            
        Returns:
            Dict containing AST processing results
        """
        # ast_cache is about to change, so any cached resolution estimates
        # (PenPal #133) are stale — drop them; next request recomputes once.
        self._estimates_cache = None
        # Import gitignore utilities
        from app.utils.gitignore_parser import parse_gitignore_patterns
        from app.utils.directory_util import get_ignored_patterns
        
        # Bail out for directories that are too broad to index usefully
        abs_dir = os.path.abspath(codebase_dir)
        if self._too_broad(abs_dir):
            logger.warning(
                f"AST indexing skipped: '{abs_dir}' is too broad to index. "
                f"Open a specific project directory for full AST support."
            )
            return {
                # Distinguishes this deliberate early-return from a real
                # processing failure — see context_enhancer.py's handling.
                "skipped": True,
                "files_processed": 0,
                "ast_context": "# AST Analysis\n\nProject directory is too broad for AST indexing. Open a specific project folder.",
                "token_count": 10,
                "file_list": [],
            }

        if ignored_patterns is None:
            ignored_patterns = []
        
        logger.debug(f"AST: processing {codebase_dir}, max_depth={max_depth}")
        
        start_time = time.time()
        
        # Get proper gitignore patterns
        gitignore_patterns = get_ignored_patterns(codebase_dir)
        should_ignore_fn = parse_gitignore_patterns(gitignore_patterns)
        
        logger.debug(f"AST: {len(gitignore_patterns)} gitignore patterns")
        
        # Create a progress callback that updates the global status
        def progress_callback(processed: int, total: int, percentage: int):
            try:
                from app.utils.context_enhancer import _ast_indexing_status
                _ast_indexing_status.update({
                    'indexed_files': processed,
                    'total_files': total,
                    'completion_percentage': percentage,
                    'elapsed_seconds': time.time() - start_time
                })
                logger.debug(f"Progress update: {processed}/{total} files ({percentage}%)")
            except Exception as e:
                logger.error(f"Error updating progress: {e}")
            if on_progress is not None:
                try:
                    on_progress(processed, total, percentage)
                except Exception as e:  # noqa: BLE001 -- progress is cosmetic
                    logger.debug(f"AST progress hook failed: {e}")
        
        try:
            # Process files
            self._indexing = True
            try:
                self._process_directory(codebase_dir, should_ignore_fn, max_depth, progress_callback)
            finally:
                self._indexing = False
            
            if not build_context:
                # The index worker: the server builds the context it serves.
                return {"files_processed": len(self.ast_cache), "file_list": []}
            # Generate AST context
            ast_context = self.generate_ast_context()
            
            # Ensure we have a token count
            if not ast_context:
                ast_context = "# AST Analysis\n\nNo files processed for AST analysis."
            
            # Calculate token count (rough estimate: 1 token ≈ 4.1 characters based on validation)
            token_count = int(len(ast_context) / 4.1)
            
            elapsed_time = time.time() - start_time
            files_processed = len(self.ast_cache)
            
            logger.info(f"✅ AST indexed {files_processed} files in {elapsed_time:.1f}s "
                        f"({len(ast_context)} chars, ~{token_count} tokens)")
            
            # Return a properly formatted result dictionary
            return {
                "files_processed": files_processed,
                "ast_context": ast_context,
                "token_count": max(token_count, 1),  # Ensure at least 1 token
                "context_length": len(ast_context),
                "file_list": list(self.ast_cache.keys())
            }
        except Exception as e:
            logger.error(f"Error processing codebase: {e}")
            import traceback
            logger.error(f"AST processing traceback: {traceback.format_exc()}")
            
            # Return a minimal context to avoid breaking the application
            return {
                "files_processed": 0,
                "ast_context": f"# AST Analysis\n\nError processing codebase: {str(e)}",
                "token_count": 10,
                "file_list": list(self.ast_cache.keys()),
            }
    
    @staticmethod
    def _too_broad(abs_dir: str) -> bool:
        """Home, a filesystem root, /tmp or /var: too broad to index."""
        hostile_dirs = {
            os.path.abspath(os.path.expanduser("~")),
            "/",
            os.path.abspath("/tmp"),
            os.path.abspath("/var"),
        }
        # By real path too: on macOS /tmp is a link to /private/tmp, and a
        # project opened there was indexed (3,337 files, 2026-12-22).
        hostile_dirs |= {os.path.realpath(d) for d in hostile_dirs}
        # Any filesystem root, including a Windows drive root such as C:\
        return (os.path.dirname(abs_dir) == abs_dir or abs_dir in hostile_dirs
                or os.path.realpath(abs_dir) in hostile_dirs)

    @staticmethod
    def _cache_stamp(path) -> Optional[tuple]:
        try:
            st = os.stat(path)
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    def index_codebase(self, codebase_dir: str, ignored_patterns: Optional[List[str]] = None,
                       max_depth: int = 15) -> Dict[str, Any]:
        """``process_codebase`` with the walk and the parsing in a child process.

        Parsing is pure Python (6.2 s for 690 files) and held the GIL
        against the event loop for all of it, paced or not (stall reports
        of 2026-12-06).  The child (app/utils/ast_parser/index_worker.py)
        runs process_codebase, which writes the disk cache; this process
        then loads from the cache only the files that changed.  Until the
        child is done the last cache is served.

        In this process instead when ZIYA_AST_INDEX_IN_PROCESS is set or the
        child fails.  When the child runs out of time the last cache is kept:
        doing the same work here would bring the stall back.
        """
        from . import index_worker
        abs_dir = os.path.abspath(codebase_dir)
        if index_worker.in_process_requested() or self._too_broad(abs_dir):
            return self.process_codebase(codebase_dir, ignored_patterns, max_depth)
        from .disk_cache import _cache_path, iter_cache
        self._estimates_cache = None
        start_time = time.time()
        if not self.ast_cache:
            self._file_meta = {}
            self._hydrate_from_cache(iter_cache(abs_dir))
        before = self._cache_stamp(_cache_path(abs_dir))

        def progress(processed: int, total: int, percentage: int) -> None:
            try:
                from app.utils.context_enhancer import _ast_indexing_status
                _ast_indexing_status.update({
                    'indexed_files': processed, 'total_files': total,
                    'completion_percentage': percentage,
                    'elapsed_seconds': time.time() - start_time,
                })
            except Exception as e:  # noqa: BLE001
                logger.debug(f"AST progress update failed: {e}")

        try:
            index_worker.run_index_subprocess(abs_dir, max_depth, self.ast_resolution,
                                              on_progress=progress)
        except index_worker.IndexWorkerTimeout as e:
            logger.warning(f"AST: {e}; serving the last indexed state")
        except index_worker.IndexWorkerError as e:
            logger.warning(f"AST: {e}; indexing in this process instead")
            return self.process_codebase(codebase_dir, ignored_patterns, max_depth)
        else:
            if not self.ast_cache or self._cache_stamp(_cache_path(abs_dir)) != before:
                self._indexing = True
                try:
                    self._load_changes_from_cache(abs_dir)
                finally:
                    self._indexing = False

        ast_context = self.generate_ast_context() or "# AST Analysis\n\nNo files processed for AST analysis."
        token_count = int(len(ast_context) / 4.1)
        logger.info(f"✅ AST indexed {len(self.ast_cache)} files in {time.time() - start_time:.1f}s "
                    f"(parsed in a worker process; {len(ast_context)} chars, ~{token_count} tokens)")
        return {
            "files_processed": len(self.ast_cache),
            "ast_context": ast_context,
            "token_count": max(token_count, 1),
            "context_length": len(ast_context),
            "file_list": list(self.ast_cache.keys()),
        }

    def _load_changes_from_cache(self, abs_dir: str) -> int:
        """Bring the index in memory up to the disk cache the worker wrote:
        load the entries whose file changed, drop files the cache no longer
        lists, rebuild the project AST.  Returns the number of files changed."""
        # With no cache to hydrate from (a first index), every file is loaded
        # here: the same bulk load as _hydrate_from_cache.
        with bulk_load(freeze=True):
            return self._load_changes(abs_dir)

    def release(self) -> None:
        """Drop the index.  The enhancer and its engine map refer to each
        other, so an evicted enhancer is freed only by a full collection,
        and not at all once frozen (app/utils/gc_bulk_load.py).  Emptied,
        the cycle holds nothing and the index is freed by reference
        counting."""
        self.ast_cache = {}
        self._file_meta = {}
        dict.clear(self.query_engines)
        self.project_ast = UnifiedAST()
        self._estimates_cache = None

    def _load_changes(self, abs_dir: str) -> int:
        from .disk_cache import iter_cache
        seen: Set[str] = set()
        changed = 0
        for file_path, entry in iter_cache(abs_dir):
            background_pace.checkpoint()
            seen.add(file_path)
            meta = self._file_meta.get(file_path)
            if (meta and file_path in self.ast_cache
                    and meta.get("mtime") == entry.get("mtime")
                    and meta.get("size") == entry.get("size")):
                continue
            try:
                unified_ast = UnifiedAST.from_compact(entry["ast"])
                new_meta = {"mtime": entry["mtime"], "size": entry["size"]}
            except Exception as e:  # noqa: BLE001 — one bad entry must not block the rest
                logger.debug(f"AST: cache entry for {file_path} unusable: {e}")
                continue
            self.ast_cache[file_path] = unified_ast
            self._file_meta[file_path] = new_meta
            self.query_engines.pop(file_path, None)
            changed += 1
        if seen:
            for stale in [fp for fp in self.ast_cache if fp not in seen]:
                self.ast_cache.pop(stale, None)
                self.query_engines.pop(stale, None)
                self._file_meta.pop(stale, None)
                changed += 1
        if changed or not dict.__contains__(self.query_engines, 'project'):
            project_ast = UnifiedAST()
            for unified_ast in list(self.ast_cache.values()):
                background_pace.checkpoint()
                project_ast.merge(unified_ast)
            self.project_ast = project_ast
            self.query_engines['project'] = ASTQueryEngine(project_ast)
        return changed

    def calculate_resolution_estimates(self) -> Dict[str, Dict[str, Any]]:
        """
        Calculate estimated token counts for each resolution level.
        
        Returns:
            Dictionary mapping resolution levels to their estimated sizes
        """
        # PenPal #133 (CWE-400): serve the memoized estimates when the AST cache
        # hasn't changed since they were computed. process_codebase() resets
        # _estimates_cache to None on every rebuild, so a stale result is never
        # served; the expensive all-levels regeneration below runs at most once
        # per index instead of on every GET /api/ast/resolutions.
        if self._estimates_cache is not None:
            return self._estimates_cache
        estimates = {}
        
        for resolution_name, settings in self.resolution_settings.items():
            # Each level is built by name.  This loop used to set
            # self.ast_resolution to each level in turn; the 'disabled'
            # level's ``continue`` skipped the restore, so every later level
            # saved 'disabled' as the value to restore and the instance was
            # left disabled.  A turn reading it meanwhile got another level.
            
            # Handle disabled case
            if resolution_name == 'disabled':
                estimates[resolution_name] = {
                    'token_count': 0,
                    'context_length': 0,
                    'symbols_per_file': 0,
                    'deps_per_file': 0
                }
                continue
            
            # Generate context with this resolution
            context = self.generate_ast_context(resolution_name)
            token_count = len(context) // 4  # Rough token estimate
            
            estimates[resolution_name] = {
                'token_count': token_count,
                'context_length': len(context),
                'symbols_per_file': settings['symbols_per_file'],
                'deps_per_file': settings['deps_per_file']
            }
        
        self.resolution_estimates = estimates
        self._estimates_cache = estimates
        return estimates
    
    def generate_ast_context(self, resolution: Optional[str] = None) -> str:
        """
        Generate a compact textual summary of the codebase AST.

        Produces one-line-per-symbol output with type signatures,
        grouped by file.  Omits verbose metadata (node/edge counts,
        node-type breakdowns) that waste tokens without helping the model.
        ``resolution`` names a level; None means the instance's own.
        """
        return self._context(resolution, block=True) or ""

    def token_count(self, block: bool = True) -> Optional[int]:
        """Estimated tokens of the context at the instance's resolution.

        With ``block=False`` (GET /api/ast/status, polled): when another
        thread is building the context, or the index is being rebuilt, the
        count of the last context built is returned instead of building
        one (None before the first).  Seventeen polls waited on the lock
        behind one build during indexing, each holding a request thread
        (stall report of 2026-12-06).
        """
        ctx = self._context(None, block=block)
        if ctx is None:
            last = self._last_context_chars.get(self.ast_resolution)
            return None if last is None else last // 4
        return len(ctx) // 4

    def _context(self, resolution: Optional[str], block: bool) -> Optional[str]:
        """The context text; None when ``block`` is False and it would
        have to wait for, or start, a build that is not useful now."""
        resolution = resolution or self.ast_resolution
        if resolution == 'disabled':
            return ""
        if not self.ast_cache:
            return ""
        if not self.project_ast or not self.project_ast.nodes:
            return ""
        # The lock makes concurrent callers wait for one build instead of
        # each doing their own.
        if not self._context_lock.acquire(blocking=block):
            return None
        try:
            anchor = (self.project_ast, len(self.ast_cache))
            held = self._context_anchor
            stale = held is None or held[0] is not anchor[0] or held[1] != anchor[1]
            if stale and not block and self._indexing:
                return None
            if stale:
                self._context_cache = {}
                self._context_anchor = anchor
            cached = self._context_cache.get(resolution)
            if cached is None:
                cached = self._build_ast_context(resolution)
                self._context_cache[resolution] = cached
                self._last_context_chars[resolution] = len(cached)
            return cached
        finally:
            self._context_lock.release()

    def _build_ast_context(self, resolution: str) -> str:
        """The summary text for one resolution; see generate_ast_context."""
        lines: list[str] = []
        lines.append("# Code Structure Summary")

        # File-type breakdown (one line)
        file_types = {}
        for file_path in self.ast_cache.keys():
            ext = os.path.splitext(file_path)[1]
            file_types[ext] = file_types.get(ext, 0) + 1
        lines.append(f"Files: {len(self.ast_cache)} | Types: {dict(sorted(file_types.items()))}")

        settings = self.resolution_settings[resolution]

        for file_path, ast in list(self.ast_cache.items()):
            rel_path = os.path.relpath(file_path)
            symbols = self._extract_key_symbols(ast)
            deps = self._extract_dependencies(ast)
            if not symbols and not deps:
                continue

            lines.append(f"\n## {rel_path}")
            for s in symbols[:settings['symbols_per_file']]:
                lines.append(f"  {s}")
            for d in deps[:settings['deps_per_file']]:
                lines.append(f"  {d}")

        return "\n".join(lines)
    
    def _extract_key_symbols(self, ast: UnifiedAST) -> List[str]:
        """Extract key symbols with type signatures from the AST."""
        symbols = []
        for node in list(ast.nodes.values()):
            attrs = node.attributes or {}
            if node.node_type == "class":
                bases = attrs.get("bases") or attrs.get("extends") or []
                filtered_bases = [b for b in bases if b]
                base_str = f"({', '.join(filtered_bases)})" if filtered_bases else ""
                symbols.append(f"class {node.name}{base_str}")
            elif node.node_type in ("function", "method"):
                params = attrs.get("params") or attrs.get("parameters") or []
                if isinstance(params, list) and params and isinstance(params[0], dict):
                    param_strs = [p.get("name", "?") for p in params]
                else:
                    param_strs = [str(p) for p in params] if params else []
                ret = attrs.get("return_type") or attrs.get("returnType") or ""
                sig = f"({', '.join(param_strs)})"
                ret_str = f" -> {ret}" if ret else ""
                prefix = "async " if attrs.get("is_async") else ""
                symbols.append(f"{prefix}def {node.name}{sig}{ret_str}")
            elif node.node_type == "interface":
                symbols.append(f"interface {node.name}")
            elif node.node_type == "variable":
                vtype = attrs.get("type") or attrs.get("variableType") or ""
                type_str = f": {vtype}" if vtype else ""
                symbols.append(f"var {node.name}{type_str}")
        return symbols
    
    def _extract_dependencies(self, ast: UnifiedAST) -> List[str]:
        """Extract dependencies from the AST."""
        deps = []
        
        # Extract imports and references
        for node in list(ast.nodes.values()):
            if node.node_type == "import":
                deps.append(f"import {node.name}")
        
        return deps
    
    def enhance_query_context(self, query: str, file_context: Optional[str] = None) -> Dict[str, Any]:
        """
        Add semantic information to the query context.
        
        Args:
            query: User query
            file_context: Optional file context
            
        Returns:
            Enhanced context information
        """
        context = {
            'semantic_context': {},
            'code_structures': {}
        }
        
        # If we have a specific file context, use its AST
        if file_context and file_context in self.query_engines:
            query_engine = self.query_engines[file_context]
            
        return context
