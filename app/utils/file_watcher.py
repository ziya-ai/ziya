import os
import time
import platform
import threading
from typing import Dict, Set, Optional, Callable, Tuple
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler, FileSystemEvent
from app.utils.logging_utils import logger
from app.utils.file_state_manager import FileStateManager
from app.utils.file_utils import read_file_content, is_processable_file
from app.utils.gitignore_parser import parse_gitignore_patterns
from app.utils.directory_util import get_ignored_patterns


class FileChangeHandler(FileSystemEventHandler):
    """Handler for file system events to update file state manager."""
    
    def __init__(self, file_state_manager: FileStateManager, base_dir: str, cache_invalidation_callback: Optional[Callable] = None):
        self.file_state_manager = file_state_manager
        self.base_dir = os.path.abspath(base_dir)
        self.cache_invalidation_callback = cache_invalidation_callback
        # Track modified files to avoid duplicate events
        self.recently_modified: Dict[str, float] = {}
        # Debounce period in seconds - increased for rapid editor saves
        self.debounce_period = 1.0  # Reduced to be more responsive
        # Track recent events for better debouncing
        self.recent_events: Dict[str, float] = {}
        # Track atomic write sequences (delete -> create -> modify)
        self.atomic_write_sequences: Dict[str, Dict[str, float]] = {}
        # Cache invalidation debouncing
        self.last_cache_invalidation = 0
        # Periodic cleanup tracking
        self._last_cleanup = time.time()
        # Pending-deletion debouncer. Editor saves can manifest as a delete
        # followed shortly by a create/modify; we hold deletes for a short
        # grace period and cancel them if a create/modify lands first.
        # rel_path -> (deadline, abs_path), committed by ONE sweeper thread.
        # A Timer thread per delete started hundreds of threads for one
        # checkout or clean (stall report of 2026-12-06).
        self._pending_deletes: Dict[str, Tuple[float, str]] = {}
        self._pending_deletes_lock = threading.Lock()
        self._pending_wakeup = threading.Event()
        self._sweeper: Optional[threading.Thread] = None
        
        # Initialize gitignore patterns lazily — scanning for .gitignore files
        # across a large home directory is expensive and blocks startup.
        self._ignored_patterns_loaded = False
        self.ignored_patterns = []
        self.should_ignore_fn = lambda path: False  # placeholder until loaded
        # Per-directory .gitignore cache for inline checks.
        # Maps directory path → set of ignore patterns found in that dir's .gitignore.
        self._inline_gitignore_cache: Dict[str, Optional[set]] = {}
        logger.debug(f"FileChangeHandler initialized with {len(self.ignored_patterns)} gitignore patterns")
    
    def _is_editor_temp_file(self, path: str) -> bool:
        """Check if file is a temporary editor file."""
        basename = os.path.basename(path)
        # Vi/Vim temp files
        if basename.endswith('~') or basename.startswith('.') and basename.endswith('.swp'):
            return True
        # Vi numbered temp files (like 4913)
        if basename.isdigit():
            return True
        # Emacs temp files
        if basename.startswith('#') and basename.endswith('#'):
            return True
        # Python atomic write temp files (e.g., file.pyc.4347779232)
        if '.pyc.' in basename and basename.split('.pyc.')[1].isdigit():
            return True
        # __pycache__ directory files
        if '__pycache__' in path:
            return True
        return False
        
    def _ensure_ignore_patterns_loaded(self):
        """Load gitignore patterns on first use (lazy init)."""
        if not self._ignored_patterns_loaded:
            self._ignored_patterns_loaded = True
            self.ignored_patterns = get_ignored_patterns(self.base_dir)
            self.should_ignore_fn = parse_gitignore_patterns(self.ignored_patterns)
            logger.debug(f"Lazy-loaded {len(self.ignored_patterns)} gitignore patterns")

    def _check_inline_gitignore(self, abs_path: str) -> bool:
        """Check .gitignore files in the path hierarchy for patterns that match.

        When the file watcher's base_dir is above the project root (e.g. HOME),
        the bulk gitignore scan may time out before finding the project's
        .gitignore.  This method walks up from the file's directory, reads any
        .gitignore files it finds, and checks if the file should be ignored.

        Results are cached per-directory so each .gitignore is read at most once.
        """
        file_dir = os.path.dirname(abs_path)
        file_name = os.path.basename(abs_path)

        # Walk up from the file's directory towards base_dir
        current = file_dir
        while current and len(current) >= len(self.base_dir):
            gitignore_path = os.path.join(current, '.gitignore')

            # Check cache first
            if current not in self._inline_gitignore_cache:
                patterns = None
                if os.path.isfile(gitignore_path):
                    try:
                        with open(gitignore_path, 'r', encoding='utf-8') as f:
                            raw_patterns = []
                            for line in f:
                                line = line.strip()
                                if line and not line.startswith('#'):
                                    raw_patterns.append((line, current))
                        if raw_patterns:
                            patterns = parse_gitignore_patterns(raw_patterns)
                    except (OSError, UnicodeDecodeError):
                        pass
                self._inline_gitignore_cache[current] = patterns

                # Cap cache size to prevent unbounded growth
                if len(self._inline_gitignore_cache) > 500:
                    # Evict oldest half
                    keys = list(self._inline_gitignore_cache.keys())
                    for k in keys[:len(keys) // 2]:
                        del self._inline_gitignore_cache[k]

            check_fn = self._inline_gitignore_cache.get(current)
            if check_fn is not None:
                # Check the full file path against patterns anchored to this dir
                if check_fn(abs_path):
                    return True
                # Also check parent directories between current and the file
                check_dir = file_dir
                while check_dir != current and len(check_dir) > len(current):
                    if check_fn(check_dir):
                        return True
                    check_dir = os.path.dirname(check_dir)

            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent

        return False

    def _should_ignore_path(self, abs_path: str) -> bool:
        """Check if a path should be ignored based on gitignore patterns and dot directories."""
        try:
            # Fast check: skip any path containing a dot-directory component
            # (e.g. .cache, .git, .local, .npm, etc.)
            for part in abs_path.split(os.sep):
                if part.startswith('.') and len(part) > 1:
                    return True
                # Skip tmp directories — build artifacts, runtime farms, etc.
                # generate massive churn that the file watcher should never track.
                if part == 'tmp':
                    return True

            self._ensure_ignore_patterns_loaded()
            if self.should_ignore_fn(abs_path):
                return True
            
            parent_dir = os.path.dirname(abs_path)
            while parent_dir and parent_dir != self.base_dir and len(parent_dir) > len(self.base_dir):
                if self.should_ignore_fn(parent_dir):
                    return True
                parent_dir = os.path.dirname(parent_dir)

            # Inline .gitignore check: when base_dir is above the project root,
            # the bulk scan may have missed the project's .gitignore.  Walk up
            # from the file and check any .gitignore files in the hierarchy.
            if self._check_inline_gitignore(abs_path):
                return True
            
            return False
        except Exception as e:
            logger.warning(f"Error checking if path should be ignored: {abs_path}, {str(e)}")
            return False
            
    def _should_process_event(self, rel_path: str, event_type: str) -> bool:
        """Check if we should process this event based on debouncing."""
        current_time = time.time()
        event_key = f"{rel_path}:{event_type}"
        
        self._prune_stale_tracking(current_time)
        # Handle atomic write sequences - suppress delete/create events if modify follows quickly
        if event_type in ['deleted', 'created']:
            if rel_path not in self.atomic_write_sequences:
                self.atomic_write_sequences[rel_path] = {}
            
            self.atomic_write_sequences[rel_path][event_type] = current_time
            
            # If we see delete -> create -> modify sequence within 0.5 seconds, suppress delete and create
            if event_type == 'deleted':
                # Start tracking this potential atomic write.
                # Schedule a deferred check: if no create follows within 0.5s,
                # process the delete. For now, let it through — on_deleted
                # already checks os.path.exists before removing from cache.
                pass  # Fall through to normal processing
            elif event_type == 'created':
                # Check if this follows a recent delete
                delete_time = self.atomic_write_sequences[rel_path].get('deleted', 0)
                if current_time - delete_time < 0.5:
                    # This is likely an atomic write - suppress the create event too
                    return False
        
        # For modify events, always process but clean up atomic write tracking
        if event_type == 'modified':
            # Clean up old atomic write tracking for this file
            if rel_path in self.atomic_write_sequences:
                # Check if this was part of an atomic write sequence
                sequence = self.atomic_write_sequences[rel_path]
                was_atomic_write = ('deleted' in sequence and 'created' in sequence and 
                                  current_time - sequence.get('created', 0) < 0.5)
                del self.atomic_write_sequences[rel_path]
                # Log that this was an atomic write for debugging
                if was_atomic_write:
                    logger.debug(f"Detected atomic write sequence for {rel_path}")
            
        if event_key in self.recent_events:
            if current_time - self.recent_events[event_key] < self.debounce_period:
                return False
        
        self.recent_events[event_key] = current_time
        return True
        
    def _prune_stale_tracking(self, now: float) -> None:
        """Prune stale entries from tracking dicts every 30 seconds."""
        if now - self._last_cleanup < 30:
            return
        self._last_cleanup = now
        cutoff = now - 5.0  # Events older than 5s are irrelevant for debouncing
        self.recent_events = {
            k: v for k, v in self.recent_events.items() if v > cutoff
        }
        self.recently_modified = {
            k: v for k, v in self.recently_modified.items() if v > cutoff
        }
        self.atomic_write_sequences = {
            k: v for k, v in self.atomic_write_sequences.items()
            if any(t > cutoff for t in v.values())
        }

    def on_modified(self, event: FileSystemEvent):
        """Handle file modification events."""
        if event.is_directory:
            # Directory metadata changed — not actionable for cache updates.
            # New directories are handled in on_created.
            return
            
        # Get the relative path from the base directory, '/'-separated because
        # conversation state and the frontend key files that way on every OS
        abs_path = os.path.abspath(event.src_path)
        if not abs_path.startswith(self.base_dir):
            return
            
        rel_path = os.path.relpath(abs_path, self.base_dir).replace(os.sep, '/')

        # If a delete for this path was pending (atomic save in flight),
        # cancel it — the modify proves the file is alive.
        self._cancel_pending_delete(rel_path)
        
        # Skip editor temp files
        if self._is_editor_temp_file(abs_path):
            return
        
        # Skip files that match gitignore patterns.  Before the check
        # below, which opens the file.
        if self._should_ignore_path(abs_path):
            logger.debug(f"Ignoring modified file (matches gitignore): {rel_path}")
            return

        # Skip non-processable files
        if not is_processable_file(abs_path):
            return
            
        # Enhanced debouncing
        should_process = self._should_process_event(rel_path, "modified")
        
        # Always log file updates immediately, regardless of debouncing
        is_in_context = any(
            rel_path in files 
            for conv_id, files in self.file_state_manager.conversation_states.items()
            if not conv_id.startswith('precision_')
        )
        
        context_status = " (in context)" if is_in_context else " (not in context)"
        if is_in_context:
            logger.info(f"📝 File updated: {rel_path}{context_status}")
        else:
            logger.debug(f"📝 File updated: {rel_path}{context_status}")
        
        if not should_process:
            return
        
        # Skip backup files
        if abs_path.endswith('.backup') or '.backup.' in abs_path:
            return
        
        # Read the file content
        try:
            content = read_file_content(abs_path)
            if not content:
                if is_in_context:
                    logger.warning(f"Failed to read content from modified file: {rel_path}")
                return
                
            # Update all conversations that include this file
            self._update_conversations(rel_path, content)
            
            # Update folder cache incrementally instead of invalidating
            from app.services.folder_service import update_file_in_folder_cache as _update_cache
            if _update_cache(rel_path, base_dir=self.base_dir):
                logger.debug(f"✅ Incrementally updated cache for modified file: {rel_path}")
            else:
                # Fallback to invalidation if incremental update fails
                self._debounced_cache_invalidation()
            
        except Exception as e:
            logger.error(f"Error processing modified file {rel_path}: {str(e)}")
    
    def on_created(self, event: FileSystemEvent):
        """Handle file creation events."""
        # Get the relative path from the base directory
        abs_path = os.path.abspath(event.src_path)
        if not abs_path.startswith(self.base_dir):
            return

        rel_path = os.path.relpath(abs_path, self.base_dir).replace(os.sep, '/')

        # If a delete for this path was pending (atomic save in flight),
        # cancel it — the create proves this is a save, not a removal.
        if not event.is_directory:
            self._cancel_pending_delete(rel_path)

        if event.is_directory:
            # A new directory was created. We can't incrementally add it to
            # the cache because we don't know its contents yet, but we need
            # to invalidate so the next refresh picks it up.
            if self._should_ignore_path(abs_path):
                return
            logger.info(f"📁 Directory created: {rel_path}")
            self._debounced_cache_invalidation()
            return
            
        # Skip editor temp files
        if self._is_editor_temp_file(abs_path):
            return
        
        # Skip files that match gitignore patterns.  Before the check
        # below, which opens the file.
        if self._should_ignore_path(abs_path):
            logger.debug(f"Ignoring created file (matches gitignore): {rel_path}")
            return

        # Skip non-processable files
        if not is_processable_file(abs_path):
            return
            
        if not self._should_process_event(rel_path, "created"):
            return
            
        # Skip backup files (matches on_modified skip at line ~179)
        abs_path = os.path.abspath(event.src_path)
        if abs_path.endswith('.backup') or '.backup.' in abs_path:
            return

        # Suppress false create events fired by editors after a modify.
        # Only suppress when we previously saw a modify for this file within
        # the last second — a genuinely new file won't have a prior modify.
        full_path = os.path.join(self.base_dir, rel_path)
        if os.path.exists(full_path):
            modify_key = f"{rel_path}:modified"
            last_modify = self.recent_events.get(modify_key, 0)
            if last_modify > 0 and time.time() - last_modify < 1.0:
                logger.debug(f"Suppressing false create event for recently modified file: {rel_path}")
                return
            
        is_in_context = any(
            rel_path in files
            for conv_id, files in self.file_state_manager.conversation_states.items()
            if not conv_id.startswith('precision_')
        )
        
        if is_in_context:
            logger.info(f"File created: {rel_path} (in context)")
        else:
            logger.debug(f"File created: {rel_path}")
        
        # Try to add to cache incrementally
        from app.services.folder_service import add_file_to_folder_cache as _add_cache
        cache_updated = _add_cache(rel_path, base_dir=self.base_dir)
        
        if not cache_updated:
            # Cache update failed (probably because cache is None after refresh)
            # But we should STILL notify the frontend so it can update its UI
            logger.debug(f"Cache not ready, broadcasting file creation anyway: {rel_path}")
            
            # Calculate token count for the new file
            full_path = os.path.join(self.base_dir, rel_path)
            from app.utils.directory_util import estimate_tokens_fast
            token_count = estimate_tokens_fast(full_path)
            
            # Broadcast directly even without cache update
            from app.services.folder_service import _schedule_broadcast
            try:
                _schedule_broadcast('file_added', rel_path, token_count)
            except Exception as e:
                logger.debug(f"Failed to schedule broadcast for file creation: {e}")
            
            # Fallback to invalidation if incremental add fails
            self._debounced_cache_invalidation()
    
    def on_deleted(self, event: FileSystemEvent):
        """Handle file deletion events."""
        if event.is_directory:
            return
            
        # Get the relative path from the base directory
        abs_path = os.path.abspath(event.src_path)
        if not abs_path.startswith(self.base_dir):
            return
            
        rel_path = os.path.relpath(abs_path, self.base_dir).replace(os.sep, '/')
        
        # Skip editor temp files
        if self._is_editor_temp_file(abs_path):
            return
        
        # Skip backup files
        if abs_path.endswith('.backup') or '.backup.' in abs_path:
            return

        # Skip files that match gitignore patterns
        if self._should_ignore_path(abs_path):
            logger.debug(f"Ignoring deleted file (matches gitignore): {rel_path}")
            return
            
        if not self._should_process_event(rel_path, "deleted"):
            return

        # Debounce: defer the actual deletion handling so an atomic save
        # (delete → create/modify within ~200 ms) can cancel it before
        # we log/evict. The Timer runs on its own thread so dispatch
        # returns immediately — no synchronous blocking of the watchdog
        # event loop.
        self._schedule_pending_delete(rel_path, abs_path)

    def _schedule_pending_delete(self, rel_path: str, abs_path: str) -> None:
        """Schedule a debounced commit of a delete event.

        If on_created or on_modified for the same path fires before the
        timer expires, the timer is cancelled and the deletion is treated
        as a transient artifact of an atomic save.
        """
        delay = 0.2  # 200 ms grace window — covers vim/git/make rewrite gaps
        with self._pending_deletes_lock:
            self._pending_deletes[rel_path] = (time.monotonic() + delay, abs_path)
            if self._sweeper is None or not self._sweeper.is_alive():
                self._sweeper = threading.Thread(
                    target=self._sweep_pending_deletes, name="watcher-deletes", daemon=True)
                self._sweeper.start()
        self._pending_wakeup.set()

    def _sweep_pending_deletes(self) -> None:
        """Commit each pending delete once its grace period has passed.
        Exits when nothing is pending; the next delete starts it again."""
        while True:
            with self._pending_deletes_lock:
                if not self._pending_deletes:
                    self._sweeper = None
                    return
                now = time.monotonic()
                due = [(rel, abs_path) for rel, (deadline, abs_path)
                       in self._pending_deletes.items() if deadline <= now]
                for rel, _abs in due:
                    del self._pending_deletes[rel]
                next_at = min((d for d, _ in self._pending_deletes.values()),
                              default=now)
                self._pending_wakeup.clear()
            for rel, abs_path in due:
                try:
                    self._commit_pending_delete(rel, abs_path)
                except Exception as e:  # noqa: BLE001 -- one bad path must not stop the rest
                    logger.debug(f"Pending delete commit failed for {rel}: {e}")
            if not due:
                self._pending_wakeup.wait(max(0.0, next_at - time.monotonic()))

    def _cancel_pending_delete(self, rel_path: str) -> None:
        """Cancel a deferred delete commit if one is pending."""
        with self._pending_deletes_lock:
            pending = self._pending_deletes.pop(rel_path, None)
        if pending is not None:
            logger.debug(f"Cancelled pending delete for {rel_path} (atomic save)")

    def _commit_pending_delete(self, rel_path: str, abs_path: str) -> None:
        """Sweeper callback: commit the deletion if the file is still gone."""
        with self._pending_deletes_lock:
            # The sweeper already removed this entry.  One that is pending
            # again (a fresh delete) has a later deadline and is kept.
            pending = self._pending_deletes.get(rel_path)
            if pending is not None and pending[0] <= time.monotonic():
                del self._pending_deletes[rel_path]

        # Final existence check before committing. The 200 ms grace window
        # handles delete-then-create editor patterns; this check still
        # matters because the create event might have fired but been
        # dropped (e.g. ignored extension) — in that case the file *is*
        # back on disk and we should not log a deletion.
        if os.path.exists(abs_path):
            logger.debug(f"Suppressing spurious delete (file reappeared): {rel_path}")
            return

        # Check if this file was in any conversation context
        was_in_context = any(
            rel_path in files
            for conv_id, files in self.file_state_manager.conversation_states.items()
            if not conv_id.startswith('precision_')
        )

        logger.info(f"File deleted: {rel_path}" + (" (was in context)" if was_in_context else ""))

        # Remove from cache incrementally instead of invalidating
        from app.services.folder_service import remove_file_from_folder_cache as _remove_cache
        if _remove_cache(rel_path, base_dir=self.base_dir):
            logger.debug(f"✅ Incrementally removed file from cache: {rel_path}")
        else:
            # Fallback to invalidation if incremental remove fails
            self._debounced_cache_invalidation()
    
    def _debounced_cache_invalidation(self):
        """Call cache invalidation with debouncing to prevent excessive calls."""
        if not self.cache_invalidation_callback:
            return
            
        current_time = time.time()
        
        # Only call if enough time has passed since last call
        if current_time - self.last_cache_invalidation < 3.0:  # 3 second debounce
            return
            
        self.last_cache_invalidation = current_time
        self.cache_invalidation_callback()
    
    def _update_conversations(self, file_path: str, content: str):
        """Update all conversations that include this file."""
        # Periodically clean up temporary conversations (every 10 file changes)
        if not hasattr(self, '_update_count'):
            self._update_count = 0
        self._update_count += 1
        if self._update_count % 10 == 0:
            self.file_state_manager.cleanup_temporary_conversations()
        
        updated_conversations = []
        
        for conv_id, files in self.file_state_manager.conversation_states.items():
            # Skip temporary precision_ conversations
            if conv_id.startswith('precision_'):
                continue
                
            if file_path in files:
                # Update the file state
                changed_lines = self.file_state_manager.update_file_state(conv_id, file_path, content)
                if changed_lines:
                    updated_conversations.append(conv_id)
                    logger.debug(f"Updated file {file_path} in conversation {conv_id} with {len(changed_lines)} changed lines")
        
        if updated_conversations:
            logger.info(f"Updated {file_path} in {len(updated_conversations)} conversation{'s' if len(updated_conversations) > 1 else ''}")
            # Save the updated state
            self.file_state_manager._save_state()
            
            # Only invalidate cache when we actually updated conversations
            self._debounced_cache_invalidation()
        else:
            # Periodically clean up old atomic write tracking
            if not hasattr(self, '_last_cleanup') or time.time() - self._last_cleanup > 60:
                self.cleanup_old_atomic_sequences()
                self._last_cleanup = time.time()
            # Don't log or invalidate cache for files not in any conversations
    
    def cleanup_old_atomic_sequences(self):
        """Remove old atomic write sequence tracking entries."""
        current_time = time.time()
        to_remove = [
            path for path, events in self.atomic_write_sequences.items()
            if all(current_time - timestamp > 5.0 for timestamp in events.values())
        ]
        for path in to_remove:
            del self.atomic_write_sequences[path]


class FileWatcher:
    """Watches for file system changes and updates file state manager."""
    
    _instance = None
    _lock = threading.Lock()
    
    def __new__(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(FileWatcher, cls).__new__(cls)
                cls._instance.initialized = False
        return cls._instance
    
    def initialize(self, file_state_manager: FileStateManager, base_dir: str, cache_invalidation_callback: Optional[Callable] = None):
        """Initialize the file watcher."""
        if self.initialized:
            return
            
        self.base_dir = os.path.abspath(base_dir)
        self.file_state_manager = file_state_manager
        self.event_handler = FileChangeHandler(file_state_manager, self.base_dir, cache_invalidation_callback)
        self.gitignore_handler = GitignoreChangeHandler(self.event_handler)
        self.observer = Observer()

        # On Linux, watchdog uses inotify which walks the entire tree synchronously
        # to add per-directory watches. This can hang for minutes on huge directories.
        # Defer the recursive walk to a background thread so the server starts immediately.
        # On macOS (FSEvents), recursive=True is kernel-level and doesn't walk.
        is_linux = platform.system() == 'Linux'

        if is_linux:
            # Start non-recursive immediately (watches root dir only)
            self.observer.schedule(self.event_handler, self.base_dir, recursive=False)
            self.observer.schedule(self.gitignore_handler, self.base_dir, recursive=False)
            logger.info("File watcher started (non-recursive, will upgrade in background)")
            # Upgrade to recursive in a background thread after server is ready
            def _upgrade_to_recursive():
                time.sleep(5)  # Let server finish starting
                try:
                    self.observer.unschedule_all()
                    self.observer.schedule(self.event_handler, self.base_dir, recursive=True)
                    self.observer.schedule(self.gitignore_handler, self.base_dir, recursive=True)
                    logger.info("File watcher upgraded to recursive mode")
                except Exception as e:
                    logger.warning(f"Failed to upgrade file watcher to recursive: {e}")
            threading.Thread(target=_upgrade_to_recursive, daemon=True, name="WatcherUpgrade").start()
        else:
            self.observer.schedule(self.event_handler, self.base_dir, recursive=True)
            self.observer.schedule(self.gitignore_handler, self.base_dir, recursive=True)

        self.observer.start()
        self.initialized = True
        
        logger.info(f"File watcher initialized for directory: {self.base_dir}")
    
    def stop(self):
        """Stop the file watcher."""
        if not self.initialized:
            return
            
        self.observer.stop()
        self.observer.join()
        self.initialized = False
        
        logger.info("File watcher stopped")


class GitignoreChangeHandler(FileSystemEventHandler):
    """Handler for .gitignore file changes to update ignore patterns."""
    
    def __init__(self, file_change_handler: FileChangeHandler):
        self.file_change_handler = file_change_handler
        self.debounce_period = 1.0
        self.last_refresh_time = 0
        
    def on_modified(self, event: FileSystemEvent):
        """Handle .gitignore file modification events."""
        if event.is_directory:
            return
            
        # Check if this is a .gitignore file
        if not os.path.basename(event.src_path) == '.gitignore':
            return
            
        # Debounce to avoid multiple refreshes
        current_time = time.time()
        if current_time - self.last_refresh_time < self.debounce_period:
            return
            
        self.last_refresh_time = current_time
        
        logger.info(f".gitignore file modified: {event.src_path}")
        self._refresh_gitignore_patterns()
    
    def on_created(self, event: FileSystemEvent):
        """Handle .gitignore file creation events."""
        if event.is_directory:
            return
            
        # Check if this is a .gitignore file
        if not os.path.basename(event.src_path) == '.gitignore':
            return
            
        logger.info(f".gitignore file created: {event.src_path}")
        self._refresh_gitignore_patterns()
    
    def _refresh_gitignore_patterns(self):
        """Refresh gitignore patterns in the file change handler."""
        try:
            base_dir = self.file_change_handler.base_dir
            self.file_change_handler.ignored_patterns = get_ignored_patterns(base_dir)
            self.file_change_handler.should_ignore_fn = parse_gitignore_patterns(self.file_change_handler.ignored_patterns)
            logger.info(f"Refreshed gitignore patterns: {len(self.file_change_handler.ignored_patterns)} patterns")
        except Exception as e:
            logger.error(f"Error refreshing gitignore patterns: {str(e)}")


# Singleton instance
_file_watcher = None

def get_file_watcher() -> FileWatcher:
    """Get the file watcher singleton instance."""
    global _file_watcher
    if _file_watcher is None:
        _file_watcher = FileWatcher()
    return _file_watcher


def initialize_file_watcher(file_state_manager: FileStateManager, base_dir: Optional[str] = None, cache_invalidation_callback: Optional[Callable] = None):
    """Initialize the file watcher with the given file state manager."""
    if base_dir is None:
        base_dir = os.environ.get("ZIYA_USER_CODEBASE_DIR", os.getcwd())
    
    watcher = get_file_watcher()
    watcher.initialize(file_state_manager, base_dir, cache_invalidation_callback)
    return watcher
