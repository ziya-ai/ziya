"""
Self-calibrating token estimator that learns from actual Bedrock responses.

Key Insights:
1. Bedrock tells us EXACT token counts in every response (zero cost)
2. Different models have different tokenizers (Claude vs Nova vs Gemini)
3. Different file types have different token densities (.py vs .json vs .md)
4. We can learn from every request and continuously improve estimates

Strategy:
- Start with reasonable defaults per model family
- Record actual usage from Bedrock responses
- Build statistics per (model_family, file_type) pair
- Use learned ratios for estimation, fall back to defaults
- Export aggregate stats for baking into releases
"""

import atexit
import copy
import json
import os
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

from app.utils.logging_utils import logger


def payload_text_chars(*parts: Any) -> int:
    """Characters of TEXT in a payload: strings, text blocks, nested
    ``content`` (tool results, LangChain messages).  Image and document
    blocks contribute nothing.

    This is the char count every chars/token ratio must be built on.  The
    calibrator used to sum ``len(str(message['content']))``, which for a
    block list is the Python repr -- so a pinned 500 KB screenshot counted
    as ~700k characters of "text" that Bedrock bills at ~1.5k tokens.  With
    a few images in context every turn's whole-payload ratio came out ~5x
    too high, and because the per-file split cancels algebraically in the
    attribution, every sample carried that inflated ratio (one user's
    opus-5-5 bucket learned 13.4 chars/token; the tokenizer does ~2.5).
    """
    total = 0
    stack: List[Any] = list(parts)
    while stack:
        p = stack.pop()
        if p is None or isinstance(p, (bool, int, float)):
            continue
        if isinstance(p, str):
            total += len(p)
        elif isinstance(p, (list, tuple)):
            stack.extend(p)
        elif isinstance(p, dict):
            t = p.get('text')
            if isinstance(t, str):
                total += len(t)
            c = p.get('content')
            if c is not None:
                stack.append(c)
            # Google-native messages store turns under 'parts' with
            # _function_call / _function_response entries instead of 'content'.
            pts = p.get('parts')
            if isinstance(pts, list):
                stack.extend(pts)
            fr = p.get('_function_response')
            if isinstance(fr, dict):
                resp = fr.get('response')
                if isinstance(resp, dict) and resp.get('content') is not None:
                    stack.append(resp.get('content'))
            fc = p.get('_function_call')
            if isinstance(fc, dict):
                args = fc.get('args')
                if isinstance(args, dict) and args:
                    total += len(json.dumps(args))
        else:
            c = getattr(p, 'content', None)
            if c is not None:
                stack.append(c)
    return total


# The system prompt up to this line (plus a placeholder) is what the baseline
# probe measures, together with the tool schemas.
CODEBASE_MARKER = 'Below is the current codebase of the user:'


def framework_system_text(system_content: Any) -> str:
    """The system text a baseline covers: the prompt with its codebase
    section replaced by a placeholder.  A block list is not covered."""
    if not isinstance(system_content, str):
        return ""
    if CODEBASE_MARKER in system_content:
        return (system_content.split(CODEBASE_MARKER)[0]
                + f"\n\n{CODEBASE_MARKER}\n\n(No files selected)")
    return system_content


def uncovered_system(system_content: Any, baseline_tokens: Any) -> Any:
    """The system content a request's baseline does NOT already account for.

    With a baseline, that is the text after the codebase marker (nothing,
    when the prompt has no codebase section).  With none, or for a block
    list (see :func:`framework_system_text`), it is all of it.  Estimating
    or apportioning the whole prompt next to a baseline counts the template
    twice: 20,560 estimated for 15,773 billed on a task run whose system
    prompt was 5,433 of the estimate.
    """
    if (isinstance(baseline_tokens, (int, float)) and baseline_tokens > 0
            and isinstance(system_content, str)):
        if CODEBASE_MARKER in system_content:
            return system_content.split(CODEBASE_MARKER, 1)[1]
        return ""
    return system_content


def has_unpriced_blocks(conversation: Any) -> bool:
    """True when a message carries an image or document block, at the top
    level or inside a tool result.  The text estimators price these at zero,
    so the remainder of such a request's bill is not the baseline."""
    for msg in conversation or []:
        content = msg.get('content') if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get('type') in ('image', 'document'):
                return True
            inner = block.get('content')
            if isinstance(inner, list) and any(
                    isinstance(i, dict) and i.get('type') in ('image', 'document') for i in inner):
                return True
    return False


def baseline_tokens_for(calibrator: Any, model_family: str, tools: Any = None) -> int:
    """The baseline of a stream: its own tool set's when ``tools`` is given,
    else the family's current figure.  0 when unknown or not a number."""
    try:
        value = (calibrator.baseline_for(model_family, tools) if tools is not None
                 else calibrator.get_baseline_overhead(model_family))
    except (KeyError, AttributeError, TypeError, ValueError):
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


@dataclass
class CalibrationSample:
    """A single calibration data point from actual Bedrock usage."""
    file_path: str
    content_length: int      # Character count
    actual_tokens: int       # Actual tokens from Bedrock
    file_type: str          # File extension (.py, .ts, etc.)
    model_id: str           # Full model ID
    model_family: str       # Model family (claude, nova, gemini, etc.)
    timestamp: float = field(default_factory=time.time)
    
    @property
    def chars_per_token(self) -> float:
        """Calculate chars/token ratio for this sample."""
        if self.actual_tokens == 0:
            return 4.1  # Fallback
        return self.content_length / self.actual_tokens

class TokenCalibrator:
    """
    Self-calibrating token estimator that learns from actual Bedrock responses.
    
    GENERIC: Learns from ANY file type it encounters.
    MODEL-AWARE: Tracks separately for Claude, Nova, Gemini, etc.
    SELF-IMPROVING: Gets more accurate with every request.
    """
    
    # Physically reasonable bounds for chars_per_token ratios.
    # No real tokenizer produces less than ~1 char/token or more than ~15.
    MIN_CHARS_PER_TOKEN = 1.0
    MAX_CHARS_PER_TOKEN = 15.0
    # Per-family band a whole-payload chars/token ratio must fall in to be
    # believed.  The generic [1, 15] band let inflated samples through:
    # a tokenizer never does 13 chars/token on code or prose, but a char
    # count that included base64 image bytes did, every turn, and piled
    # samples up just under the 15 cap (see payload_text_chars).  Claude's
    # tokenizer runs ~2.4 on line-numbered code and ~4.5 on English prose.
    PLAUSIBLE_RATIO_BANDS: Dict[str, Tuple[float, float]] = {'claude': (1.5, 6.0)}
    
    def __init__(self, cache_file: str = None):
        # Fixed overhead baselines (measured once from first request)
        self.baseline_overhead_tokens = {}  # model_family -> overhead_tokens
        self.baseline_mcp_tokens_per_tool = 0  # Average tokens per MCP tool
        # model_family -> MCP tool count at last baseline measurement, used to
        # detect when the registered tool set changes and re-measure.
        self.baseline_tool_counts = {}
        # model_family -> normalized names of the tools that were in context
        # when the baseline was measured.  The context estimate prices the
        # difference for a project or conversation whose tool set differs.
        self.baseline_tool_names = {}
        self.baselines_measured = set()  # Set of model families with measured baselines
        # model_family -> {tool-set key: {tokens, tool_count, tool_names, at}}.
        # The fields above hold one baseline per family (the last tool set
        # measured or restored); this keeps the others, so a conversation
        # whose tool set differs restores its figure instead of probing.
        self.baseline_by_toolset = {}
        
        # Persistence strategy
        if cache_file:
            self.cache_file = cache_file
        else:
            # Both CLI and server are single-user - store in user home
            # This allows learning to accumulate across CLI and web usage
            cache_dir = os.path.expanduser("~/.ziya")
            os.makedirs(cache_dir, exist_ok=True)
            # Restrict to owner-only; calibration data carries absolute
            # file paths for every file the project has processed
            # [PenPal #106, CWE-200].
            try:
                os.chmod(cache_dir, 0o700)
            except OSError:
                pass
            self.cache_file = os.path.join(cache_dir, 'token_calibration.json')
            
        # Create lock file for safe concurrent access
        # Increase timeout to 10 seconds to handle high concurrency
        from filelock import FileLock
        self.file_lock = FileLock(self.cache_file + '.lock', timeout=10)
        
        # Track if we have pending unsaved data
        self.has_unsaved_data = False
        logger.debug(f"📊 Token calibration storage: {self.cache_file}")
        
        # Reentrant: _save_calibration_data snapshots under it and may be
        # called by a thread that already holds it.
        self.lock = threading.RLock()

        # Background writer.  Saving takes a cross-process FileLock (up to
        # 10 s), re-reads the file and rewrites it; record_actual_usage runs
        # on the server's event loop (StreamingToolExecutor._handle_usage_event),
        # where that stalled the loop (stall watchdog, 2026-10-10).  Callers
        # on hot paths use request_save(); a single daemon thread coalesces
        # requests and writes.  _save_calibration_data() stays synchronous.
        self._save_cond = threading.Condition()
        self._save_requested = 0
        self._save_completed = 0
        self._save_thread: Optional[threading.Thread] = None
        
        # GENERIC STORAGE: model_family -> file_type -> [samples]
        # This automatically learns ANY file type it encounters
        self.samples_by_model_and_type: Dict[str, Dict[str, List[CalibrationSample]]] = defaultdict(lambda: defaultdict(list))
        
        # Computed statistics: model_family -> file_type -> stats
        self.stats_by_model_and_type: Dict[str, Dict[str, Dict[str, float]]] = defaultdict(dict)
        
        # Document file cache: file_path -> {mtime, estimated_tokens, is_accurate, ...}
        self.document_cache: Dict[str, Dict[str, Any]] = {}
        
        # Global ratio per model family
        self.global_by_model: Dict[str, float] = {}
        
        # Ultimate fallback
        self.global_fallback = 4.1
        
        # RELEASE DEFAULTS: Starting point before we have data
        # These get better with each release as we bake in learnings
        # GENERIC: Only provides fallbacks, learns everything else dynamically
        self.release_defaults = {
            'claude': {'default': 4.1},   # Claude models use cl100k_base
            'nova': {'default': 4.0},     # Amazon Nova tokenizer (TBD)
            'gemini': {'default': 4.2},   # Google Gemini tokenizer (TBD)
            'deepseek': {'default': 4.0}, # DeepSeek tokenizer (TBD)
            'default': {'default': 4.1}   # Ultimate fallback
        }
        
        # Load existing calibration data
        self._load_calibration_data()
    
    def _load_calibration_data(self):
        """Load previously calibrated data from disk with safe concurrent access."""
        try:
            if os.path.exists(self.cache_file):
                # Safe concurrent read
                with self.file_lock:
                    with open(self.cache_file, 'r') as f:
                        data = json.load(f)
                
                    # Load nested structure
                    self.stats_by_model_and_type = defaultdict(dict, data.get('stats_by_model_and_type', {}))
                    self.global_by_model = data.get('global_by_model', {})
                    self._load_samples(data)
                    self._discard_implausible_samples()
                    self.document_cache = data.get('document_cache', {})
                    self.global_fallback = data.get('global_fallback', 4.1)
                    
                    # Load baselines
                    self.baseline_overhead_tokens = data.get('baseline_overhead_tokens', {})
                    self.baselines_measured = set(data.get('baselines_measured', []))
                    self.baseline_tool_counts = data.get('baseline_tool_counts', {})
                    self.baseline_tool_names = data.get('baseline_tool_names', {}) or {}
                    self.baseline_by_toolset = self._valid_toolsets(data.get('baseline_by_toolset'))
                
                    # Count total samples and types
                    total_models = len(self.stats_by_model_and_type)
                    total_types = sum(len(types) for types in self.stats_by_model_and_type.values())
                
                    logger.debug(f"📊 Loaded calibration: {total_models} models, {total_types} file types")
                
                    # Show what we know
                    for model_family, types_dict in list(self.stats_by_model_and_type.items())[:3]:
                        logger.debug(f"   {model_family}: {len(types_dict)} types, "
                                   f"ratio: {self.global_by_model.get(model_family, 'N/A'):.2f}")
                    
                    # Verify what we loaded
                    logger.debug(f"📊 LOADED: global_by_model = {self.global_by_model}")
                    
                    # Log baseline info
                    if self.baseline_overhead_tokens:
                        logger.debug(f"📊 LOADED BASELINES: {len(self.baseline_overhead_tokens)} models")
                        for model, overhead in self.baseline_overhead_tokens.items():
                            logger.debug(f"   {model}: {overhead:,} tokens overhead")
                
        except Exception as e:
            logger.debug(f"Could not load calibration data: {e}")
            # Continue with defaults if load fails
    
    def _snapshot(self) -> Dict[str, Any]:
        """Copy of the persisted state, taken under self.lock so the writer
        thread never serializes structures another thread is mutating."""
        with self.lock:
            self.has_unsaved_data = False
            return copy.deepcopy({
                'stats_by_model_and_type': dict(self.stats_by_model_and_type),
                'global_by_model': self.global_by_model,
                'samples': self._samples_for_disk(),
                # document_cache is written by the directory-scan thread
                # without self.lock; dict() is a single C-level copy.
                'document_cache': dict(self.document_cache),
                'global_fallback': self.global_fallback,
                'baseline_overhead_tokens': dict(self.baseline_overhead_tokens),
                'baselines_measured': set(self.baselines_measured),
                'baseline_tool_counts': dict(self.baseline_tool_counts),
                'baseline_tool_names': dict(self.baseline_tool_names),
                'baseline_by_toolset': dict(self.baseline_by_toolset),
            })

    # ── background writer ────────────────────────────────────────────────

    def request_save(self) -> None:
        """Schedule a save on the writer thread and return immediately.

        Requests made while a write is in progress coalesce into one more
        write.  Safe to call from the event loop and from under self.lock.
        """
        with self._save_cond:
            self._save_requested += 1
            if self._save_thread is None or not self._save_thread.is_alive():
                self._save_thread = threading.Thread(
                    target=self._save_worker, name="ziya-calibration-writer",
                    daemon=True)
                self._save_thread.start()
                atexit.register(self.flush)
            self._save_cond.notify_all()

    def _save_worker(self) -> None:
        while True:
            with self._save_cond:
                while self._save_completed >= self._save_requested:
                    self._save_cond.wait()
                target = self._save_requested
            self._save_calibration_data()
            with self._save_cond:
                self._save_completed = max(self._save_completed, target)
                self._save_cond.notify_all()

    def wait_for_save(self, timeout: Optional[float] = None) -> bool:
        """Block until every save requested so far has been written."""
        with self._save_cond:
            target = self._save_requested
            return self._save_cond.wait_for(
                lambda: self._save_completed >= target, timeout=timeout)

    def flush(self) -> None:
        """Write now, on this thread, if a requested save is outstanding.
        Registered with atexit so the daemon writer cannot drop the last
        samples at shutdown."""
        with self._save_cond:
            target = self._save_requested
            if self._save_completed >= target:
                return
        self._save_calibration_data()
        with self._save_cond:
            self._save_completed = max(self._save_completed, target)
            self._save_cond.notify_all()

    def _save_calibration_data(self):
        """Save calibration data to disk with safe concurrent access.

        Synchronous: blocks on the cross-process file lock and disk I/O.
        Do not call it from the event loop; use request_save().
        """
        try:
            logger.info(f"📊 SAVE: Attempting to save to {self.cache_file}")
            temp_file = self.cache_file + '.tmp'
            snap = self._snapshot()
            
            # Safe concurrent write with atomic rename and retry logic
            with self.file_lock:
                # TokenCalibrator is a per-process singleton loaded once at
                # startup (_load_calibration_data). Baseline overhead is
                # established lazily and independently by each process the
                # first time it streams a request for a given model family.
                # record_actual_usage() calls this method on every sample
                # regardless of whether THIS process has established a
                # baseline yet. Serializing only self.baseline_overhead_tokens
                # unconditionally means a process that hasn't (or couldn't)
                # establish its own baseline overwrites a value another
                # process already persisted, under the same file lock, with
                # its own empty/stale in-memory copy -- a last-writer-wins
                # data loss race across concurrent CLI/server processes.
                # Re-read the on-disk baseline fields and merge (on-disk
                # entries win for families this process hasn't measured)
                # before writing.
                on_disk_baselines = {}
                on_disk_measured = set()
                on_disk_tool_counts = {}
                on_disk_tool_names = {}
                on_disk_toolsets = {}
                try:
                    if os.path.exists(self.cache_file):
                        with open(self.cache_file, 'r') as existing:
                            existing_data = json.load(existing)
                        on_disk_baselines = existing_data.get('baseline_overhead_tokens', {}) or {}
                        on_disk_measured = set(existing_data.get('baselines_measured', []) or [])
                        on_disk_tool_counts = existing_data.get('baseline_tool_counts', {}) or {}
                        on_disk_tool_names = existing_data.get('baseline_tool_names', {}) or {}
                        on_disk_toolsets = self._valid_toolsets(existing_data.get('baseline_by_toolset'))
                except (json.JSONDecodeError, OSError, ValueError) as merge_err:
                    logger.debug(f"📊 SAVE: Could not read existing baselines for merge: {merge_err}")
                
                merged_baselines = dict(on_disk_baselines)
                merged_baselines.update(snap['baseline_overhead_tokens'])
                merged_measured = on_disk_measured | snap['baselines_measured']
                merged_tool_counts = dict(on_disk_tool_counts)
                merged_tool_counts.update(snap['baseline_tool_counts'])
                
                data = {
                    'stats_by_model_and_type': snap['stats_by_model_and_type'],
                    'global_by_model': snap['global_by_model'],
                    'samples': snap['samples'],
                    'document_cache': snap['document_cache'],
                    'global_fallback': snap['global_fallback'],
                    'baseline_overhead_tokens': merged_baselines,
                    'baselines_measured': list(merged_measured),
                    'baseline_tool_counts': merged_tool_counts,
                    'baseline_tool_names': {**on_disk_tool_names, **snap['baseline_tool_names']},
                    'baseline_by_toolset': self._merge_toolsets(
                        on_disk_toolsets, snap['baseline_by_toolset']),
                    'last_updated': time.time(),
                    'version': '1.1'
                }
                
                with open(temp_file, 'w') as f:
                    json.dump(data, f, indent=2)
                    f.flush()  # Ensure buffered data is written
                
                # Atomic rename (prevents partial reads)
                os.replace(temp_file, self.cache_file)
                # os.replace() does not carry chmod from the temp file's
                # umask-derived permissions; explicitly restrict here.
                try:
                    os.chmod(self.cache_file, 0o600)
                except OSError:
                    pass
                self.has_unsaved_data = False
                
            logger.debug(f"📊 Saved calibration data to {self.cache_file}")
            logger.info(f"📊 SAVE: Successfully saved to {self.cache_file}")
                
        except Exception as e:
            logger.debug(f"Could not save calibration data: {e}")
            logger.error(f"📊 SAVE ERROR: Failed to save: {e}")
            # Clean up temp file if it exists
            try:
                temp_file = self.cache_file + '.tmp'
                if temp_file and os.path.exists(temp_file):
                    os.remove(temp_file)
            except Exception:
                pass
    
    def establish_baseline_if_needed(
        self,
        model_family: str,
        total_tokens: int,
        file_chars: int,
        mcp_tool_count: int
    ):
        """
        Establish baseline overhead from first request, or re-establish
        if the MCP tool set has changed since last measurement.
        
        Args:
            model_family: Model family being used
            total_tokens: Total tokens from Bedrock
            file_chars: Total characters in file content
            mcp_tool_count: Number of MCP tools in the request
        """
        previous_tool_count = self.baseline_tool_counts.get(model_family, 0)
        if model_family in self.baselines_measured and mcp_tool_count == previous_tool_count:
            return  # Already measured with same tool set
        
        if model_family in self.baselines_measured and mcp_tool_count != previous_tool_count:
            logger.info(f"📊 BASELINE INVALIDATED for {model_family}: "
                       f"tool count changed {previous_tool_count} -> {mcp_tool_count}")
            self.baselines_measured.discard(model_family)
        
        with self.lock:
            # Use naive 4.0 ratio for initial file estimate
            estimated_file_tokens = file_chars // 4
            
            # The difference is our baseline overhead
            baseline_overhead = total_tokens - estimated_file_tokens
            
            # Store baseline
            self.baseline_overhead_tokens[model_family] = baseline_overhead
            self.baseline_tool_counts[model_family] = mcp_tool_count
            self.baselines_measured.add(model_family)
            
            # Also estimate per-tool cost for future reference
            if mcp_tool_count > 0:
                # Assume ~1500 tokens is base system, rest is MCP tools
                mcp_portion = max(0, baseline_overhead - 1500)
                self.baseline_mcp_tokens_per_tool = mcp_portion / mcp_tool_count
            
            logger.info(f"📊 BASELINE ESTABLISHED for {model_family}: {baseline_overhead:,} tokens "
                       f"(~{self.baseline_mcp_tokens_per_tool:.0f} per tool)")
            
            self.request_save()
    
    def get_baseline_overhead(self, model_family: str) -> int:
        """
        Get the baseline overhead for a model family.
        
        Args:
            model_family: Model family (claude, nova, etc.)
            
        Returns:
            Baseline overhead tokens, or 0 if not measured yet
        """
        return self.baseline_overhead_tokens.get(model_family, 0)

    def record_baseline_tool_names(self, model_family: str, tools) -> None:
        """Remember which tools were in context when ``model_family``'s
        baseline was measured.  ``tools`` are the request's tool entries;
        names are stored normalized (no ``mcp_`` prefix), sorted."""
        from app.utils.task_tool_floor import normalize_tool_name
        names = {normalize_tool_name(str((t or {}).get("name") or "")) for t in (tools or [])}
        self.baseline_tool_names[model_family] = sorted(names - {""})

    # ── baselines per tool set ───────────────────────────────────────────
    # Tool sets kept per family; the least recently used goes first.
    BASELINE_TOOLSETS_KEPT = 16

    @staticmethod
    def _toolset_names(tools) -> List[str]:
        from app.utils.task_tool_floor import normalize_tool_name
        names = {normalize_tool_name(str((t or {}).get("name") or "")) for t in (tools or [])}
        return sorted(names - {""})

    @staticmethod
    def _toolset_key(names: List[str]) -> str:
        import hashlib
        return hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _valid_toolsets(raw) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """The persisted per-tool-set baselines, dropping anything malformed."""
        out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        if not isinstance(raw, dict):
            return out
        for family, sets in raw.items():
            if not isinstance(sets, dict):
                continue
            good = {k: v for k, v in sets.items()
                    if isinstance(v, dict) and isinstance(v.get("tool_names"), list)
                    and isinstance(v.get("tokens"), (int, float)) and v["tokens"] > 0}
            if good:
                out[str(family)] = good
        return out

    @classmethod
    def _trim_toolsets(cls, sets: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        if len(sets) <= cls.BASELINE_TOOLSETS_KEPT:
            return sets
        keep = sorted(sets, key=lambda k: float(sets[k].get("at") or 0), reverse=True)
        return {k: sets[k] for k in keep[:cls.BASELINE_TOOLSETS_KEPT]}

    @classmethod
    def _merge_toolsets(cls, on_disk, mine) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """Union per family; for a tool set both hold, the newer entry."""
        out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for family in set(on_disk) | set(mine):
            sets = dict(on_disk.get(family) or {})
            for key, entry in (mine.get(family) or {}).items():
                old = sets.get(key)
                if old is None or float(entry.get("at") or 0) >= float(old.get("at") or 0):
                    sets[key] = entry
            out[family] = cls._trim_toolsets(sets)
        return out

    def remember_baseline(self, model_family: str, tools, tokens: int) -> None:
        """Keep ``tokens`` as the baseline of this tool set, so a later turn
        with the same set restores it (:meth:`recall_baseline`) after another
        set has replaced the family's current figure."""
        if not tokens or tokens <= 0:
            return
        names = self._toolset_names(tools)
        with self.lock:
            sets = self.baseline_by_toolset.setdefault(model_family, {})
            sets[self._toolset_key(names)] = {"tokens": int(tokens), "tool_count": len(tools or []),
                                              "tool_names": names, "at": time.time()}
            self.baseline_by_toolset[model_family] = self._trim_toolsets(sets)

    def recall_baseline(self, model_family: str, tools) -> bool:
        """True when the family's current baseline is the one for ``tools``,
        restoring it from the per-tool-set store if another set replaced it.
        False means this set has not been measured: the caller probes.

        Tool sets are compared by name.  A baseline measured before names
        were recorded cannot be matched and is measured again."""
        names = self._toolset_names(tools)
        key = self._toolset_key(names)
        with self.lock:
            sets = self.baseline_by_toolset.setdefault(model_family, {})
            entry = sets.get(key)
            current = self.baseline_tool_names.get(model_family)
            tokens = self.baseline_overhead_tokens.get(model_family, 0)
            if (model_family in self.baselines_measured and isinstance(current, list)
                    and current == names and tokens and tokens > 0):
                # Current already; also covers a baseline saved before the
                # per-tool-set store existed.
                sets[key] = {"tokens": int(tokens), "tool_names": names, "at": time.time(),
                             "tool_count": self.baseline_tool_counts.get(model_family, len(names))}
                self.baseline_by_toolset[model_family] = self._trim_toolsets(sets)
                return True
            if entry is None:
                return False
            entry["at"] = time.time()
            self.baseline_overhead_tokens[model_family] = int(entry["tokens"])
            self.baseline_tool_counts[model_family] = int(entry.get("tool_count") or len(names))
            self.baseline_tool_names[model_family] = list(entry["tool_names"])
            self.baselines_measured.add(model_family)
            logger.info(f"📊 BASELINE: restored {int(entry['tokens']):,} tokens for {model_family} "
                        f"({len(names)} tools) without a probe")
            return True

    # ── baseline kept in check by real usage ─────────────────────────────
    # A request's bill is baseline + content.  Content is only estimated, so
    # the remainder says something about the baseline only when the baseline
    # is most of the request: at a quarter, a 20% error in the content
    # estimate moves the implied baseline by about 7%.
    BASELINE_OBSERVE_MAX_CONTENT_SHARE = 0.25
    # Differences below this share of the baseline are left alone (no churn).
    BASELINE_OBSERVE_DEADBAND = 0.02
    # Share of the difference taken per observation.
    BASELINE_OBSERVE_STEP = 0.3

    def baseline_for(self, model_family: str, tools) -> int:
        """The baseline recorded for this tool set, without changing the
        family's current figure; that figure when the set has none.

        ``get_baseline_overhead`` returns whatever set a stream last
        recalled, which with two conversations running is not necessarily
        the caller's (a 13k task-run set and a 154k chat set share 'claude')."""
        names = self._toolset_names(tools)
        with self.lock:
            entry = (self.baseline_by_toolset.get(model_family) or {}).get(self._toolset_key(names))
            if entry and entry.get("tokens"):
                return int(entry["tokens"])
            return max(0, int(self.baseline_overhead_tokens.get(model_family, 0) or 0))

    def observe_baseline(self, model_family: str, tools, actual_tokens: int,
                         content_tokens: int) -> Optional[int]:
        """Correct this tool set's baseline from one billed request.

        ``actual_tokens`` is everything billed as input, ``content_tokens``
        the estimate of what the baseline does not cover.  Returns the new
        baseline, or None when nothing changed: the set has no baseline, the
        content share is too large to trust the remainder, or the remainder
        agrees with the baseline already."""
        try:
            actual, content = int(actual_tokens), int(content_tokens)
        except (TypeError, ValueError):
            return None
        if actual <= 0 or content < 0 or content > actual * self.BASELINE_OBSERVE_MAX_CONTENT_SHARE:
            return None
        implied = actual - content
        names = self._toolset_names(tools)
        with self.lock:
            entry = (self.baseline_by_toolset.get(model_family) or {}).get(self._toolset_key(names))
            if not entry or not entry.get("tokens"):
                return None
            current = int(entry["tokens"])
            if abs(implied - current) <= current * self.BASELINE_OBSERVE_DEADBAND:
                return None
            new = max(1, int(round(current + self.BASELINE_OBSERVE_STEP * (implied - current))))
            entry["tokens"] = new
            entry["at"] = time.time()
            entry["observed"] = int(entry.get("observed") or 0) + 1
            if self.baseline_tool_names.get(model_family) == names:
                self.baseline_overhead_tokens[model_family] = new
        logger.info(f"📊 BASELINE: {model_family} ({len(names)} tools) {current:,} -> {new:,} "
                    f"from usage (billed {actual:,}, content ~{content:,})")
        self.request_save()
        return new

    def get_baseline_tool_names(self, model_family: str):
        """Normalized tool names the baseline was measured with, or None when
        none were recorded (a baseline from before names were kept)."""
        names = self.baseline_tool_names.get(model_family)
        return list(names) if isinstance(names, list) else None

    def estimate_tokens_from_chars(
        self,
        total_chars: int,
        model_family: Optional[str] = None,
        include_baseline: bool = False,
    ) -> int:
        """Calibrated whole-payload estimate from a character total.

        For callers that already hold a char count for an assembled payload
        (the context-pressure nudge, the overflow failure record) and only
        need the learned chars/token ratio for the current model family,
        optionally plus the measured fixed overhead (tool schemas + static
        system prompt).  Several such callers hardcoded ``chars // 4``; on
        line-numbered code the learned ratio is ~2.4, so they reported half
        the real size (509k for a payload Bedrock rejected at 1,017,040).

        Ratio resolution mirrors estimate_tokens tiers 3-5: calibrated
        model-wide global, release default for the family, global fallback.
        """
        family = model_family or self._get_current_model_family()
        ratio = self.global_by_model.get(family)
        if ratio is None:
            ratio = self.release_defaults.get(family, {}).get('default', self.global_fallback)
        ratio = max(float(ratio), self.MIN_CHARS_PER_TOKEN)
        tokens = int(max(0, total_chars) / ratio)
        if include_baseline:
            tokens += max(0, self.get_baseline_overhead(family))
        return tokens
    
    def record_actual_usage(
        self,
        conversation_id: str,
        file_contents: Dict[str, str],
        actual_tokens: int,
        model_id: str = None,
        model_family: str = None
    ):
        """
        Record actual token usage from Bedrock to improve estimates.
        
        GENERIC: Learns from ANY file type it encounters.
        
        Args:
            conversation_id: Conversation ID
            file_contents: Dict mapping file_path -> content
            actual_tokens: Actual token count from Bedrock
            model_id: Model ID (e.g., "us.anthropic.claude-sonnet-4-...")
            model_family: Model family (e.g., "claude", "nova", "gemini")
        """
        # Infer model family if not provided
        if not model_family and model_id:
            model_family = self._infer_model_family(model_id)
        elif not model_family:
            model_family = self._get_current_model_family()
        
        with self.lock:
            total_chars = sum(len(content) for content in file_contents.values())
            
            if actual_tokens == 0 or total_chars == 0:
                return
            
            # Calculate actual chars/token ratio for this batch
            actual_ratio = total_chars / actual_tokens
            
            # Sanity check: reject samples with implausible ratios.
            # A ratio below the band means the token count is inflated (e.g.
            # unaccounted tool-definition overhead was attributed to files);
            # above it the char count is (image bytes counted as text).
            lo, hi = self.plausible_band(model_id or model_family)
            if actual_ratio < lo or actual_ratio > hi:
                logger.warning(f"📊 CALIBRATION: Rejecting implausible ratio {actual_ratio:.3f} "
                             f"({total_chars:,} chars / {actual_tokens:,} tokens). "
                             f"Valid range: [{lo}, {hi}]")
                return
            
            # Record under the model's own bucket AND its family bucket.
            # Lookups prefer the model bucket -- fable-5.1 and Sonnet 4 differ
            # by ~30% on the same source, and one 'claude' bucket averaged
            # them -- and fall back to the family for file types this model
            # has not been seen with yet.
            model_key = self._normalize_model_key(model_id)
            buckets = [model_family] if not model_key or model_key == model_family else [model_key, model_family]
            for bucket in buckets:
                self._append_samples(bucket, file_contents, total_chars, actual_tokens,
                                     model_id or 'unknown', model_family)
                self._recalculate_stats(bucket)
            
            logger.info(f"📊 CALIBRATION: {model_family} now has {sum(len(s) for s in self.samples_by_model_and_type[model_family].values())} total samples")
            self.has_unsaved_data = True
            
            # Save more frequently - every 5 samples or immediately on first few
            total_samples = sum(
                len(samples) 
                for model_dict in self.samples_by_model_and_type.values()
                for samples in model_dict.values()
            )
            
            # Save immediately for first 20 samples (to get quick feedback)
            # Then save every 5 samples after that
            should_save = (total_samples <= 20) or (total_samples % 5 == 0)
            
            if should_save:
                logger.info(f"📊 CALIBRATION: Saving to disk (total_samples={total_samples})")
                # Off-thread: this runs on the event loop via
                # StreamingToolExecutor._handle_usage_event.
                self.request_save()
            else:
                logger.debug(f"📊 CALIBRATION: Data recorded but not saved yet ({total_samples} samples, will save at next multiple of 5)")
            
            # Log the recording
            logger.info(f"📊 CALIBRATION ({model_family}): Recorded {len(file_contents)} files, "
                       f"{total_chars:,} chars = {actual_tokens:,} tokens "
                       f"(ratio: {actual_ratio:.2f})")
            
            # Periodic detailed logging (every 50 samples for this model)
            model_samples = sum(len(s) for s in self.samples_by_model_and_type[model_family].values())
            if model_samples % 50 == 0 and model_samples > 0:
                self._log_calibration_update(model_family)
    
    def plausible_band(self, bucket_or_model: Optional[str]) -> Tuple[float, float]:
        """``(lo, hi)`` chars/token a sample for this bucket may have.  The
        bucket may be a family ('claude') or a model key
        ('anthropic.claude-opus-5-5'); both resolve through the family."""
        family = self._infer_model_family(bucket_or_model or '')
        return self.PLAUSIBLE_RATIO_BANDS.get(
            family, (self.MIN_CHARS_PER_TOKEN, self.MAX_CHARS_PER_TOKEN))

    def _discard_implausible_samples(self) -> None:
        """Drop persisted samples outside their bucket's plausible band and
        recompute what depended on them.  A file written before the band
        existed can carry hundreds of inflated samples (and a global ratio
        of 13.4); left in place they keep every estimate in the process
        wrong, and the tributary-fold gate stops folding exactly when the
        context is about to overflow."""
        touched = False
        for bucket in list(self.samples_by_model_and_type):
            lo, hi = self.plausible_band(bucket)
            types = self.samples_by_model_and_type[bucket]
            dropped = 0
            for ext in list(types):
                kept = [s for s in types[ext] if lo <= s.chars_per_token <= hi]
                dropped += len(types[ext]) - len(kept)
                if kept:
                    types[ext] = kept
                else:
                    del types[ext]
                    self.stats_by_model_and_type.get(bucket, {}).pop(ext, None)
            g = self.global_by_model.get(bucket)
            bad_global = g is not None and not (lo <= float(g) <= hi)
            if not dropped and not bad_global:
                continue
            touched = True
            if types:
                self._recalculate_stats(bucket)
            else:
                self.samples_by_model_and_type.pop(bucket, None)
                self.stats_by_model_and_type.pop(bucket, None)
                self.global_by_model.pop(bucket, None)
            logger.info(f"📊 CALIBRATION: {bucket}: discarded {dropped} sample(s) outside "
                        f"[{lo}, {hi}] chars/token"
                        + (f"; global ratio {float(g):.2f} reset" if bad_global else "")
                        + f" -> now {self.global_by_model.get(bucket, 'unset')}")
        # Stale globals for buckets with no samples at all.
        for bucket, g in list(self.global_by_model.items()):
            lo, hi = self.plausible_band(bucket)
            if not (lo <= float(g) <= hi):
                self.global_by_model.pop(bucket, None)
                touched = True
                logger.info(f"📊 CALIBRATION: {bucket}: dropped implausible global ratio {float(g):.2f}")
        if touched:
            self.has_unsaved_data = True

    def _infer_model_family(self, model_id: str) -> str:
        """Infer model family from model ID."""
        model_id_lower = model_id.lower()
        
        if 'claude' in model_id_lower or 'anthropic' in model_id_lower:
            return 'claude'
        elif 'nova' in model_id_lower:
            return 'nova'
        elif 'gemini' in model_id_lower:
            return 'gemini'
        elif 'deepseek' in model_id_lower:
            return 'deepseek'
        elif 'openai' in model_id_lower or 'gpt' in model_id_lower:
            return 'openai'
        else:
            return 'default'
    
    # Region / inference-profile prefixes Bedrock puts in front of a model id.
    # The model behind "us." and "global." has one tokenizer, so both must
    # land in one bucket.
    _MODEL_KEY_PREFIXES = ('us.', 'eu.', 'apac.', 'global.', 'us-gov.', 'jp.', 'au.')

    def _normalize_model_key(self, model_id: Optional[str]) -> Optional[str]:
        """Bucket key for one specific model: lower-cased, region-stripped id."""
        if not model_id or model_id == 'unknown':
            return None
        key = str(model_id).strip().lower()
        for prefix in self._MODEL_KEY_PREFIXES:
            if key.startswith(prefix):
                key = key[len(prefix):]
                break
        return key or None

    def _get_current_model_key(self) -> Optional[str]:
        """Bucket key for this process's current model, or None when unknown.

        Same lazy-import rule as _get_current_model_family: ModelManager is
        consulted only when app.agents.models is already loaded, so the
        directory-scan thread never pays the cold import.
        """
        try:
            import sys
            _mm_mod = sys.modules.get('app.agents.models')
            if _mm_mod is None:
                return None
            model_id = _mm_mod.ModelManager.get_model_id()
            if isinstance(model_id, dict):
                model_id = next(iter(model_id.values()), None)
            return self._normalize_model_key(model_id)
        except Exception as e:
            logger.debug(f"Could not determine model key: {e}")
            return None

    def _append_samples(self, bucket: str, file_contents: Dict[str, str], total_chars: int,
                        actual_tokens: int, model_id: str, model_family: str) -> None:
        """Attribute a batch's tokens to its files by char share; append per type."""
        for file_path, content in file_contents.items():
            ext = Path(file_path).suffix.lower()
            if not ext:
                if 'Makefile' in file_path or 'Dockerfile' in file_path:
                    ext = '.makefile'
                elif 'README' in file_path:
                    ext = '.txt'
                else:
                    ext = '.unknown'
            file_chars = len(content)
            estimated_file_tokens = int((file_chars / total_chars) * actual_tokens)
            if estimated_file_tokens == 0:
                continue
            samples = self.samples_by_model_and_type[bucket][ext]
            samples.append(CalibrationSample(
                file_path=file_path, content_length=file_chars,
                actual_tokens=estimated_file_tokens, file_type=ext,
                model_id=model_id, model_family=model_family))
            # Keep only the most recent 100 per bucket+type
            if len(samples) > 100:
                del samples[:-100]

    def _samples_for_disk(self) -> Dict[str, Dict[str, List[List[int]]]]:
        """Compact (chars, tokens) pairs per bucket/type.  No file paths [CWE-200]."""
        return {
            bucket: {ext: [[s.content_length, s.actual_tokens] for s in samples]
                     for ext, samples in types.items() if samples}
            for bucket, types in self.samples_by_model_and_type.items()
        }

    def _load_samples(self, data: Dict[str, Any]) -> None:
        """Rebuild the sample windows so learning continues across restarts.

        Only stats used to be persisted; the samples behind them were
        per-process, so the first sample after a restart replaced a
        100-sample statistic with a 1-sample one and every restart forgot
        what had been learned.  Files written before samples were persisted
        (version 1.0) are migrated by seeding each stored statistic with
        sample_count copies of its median: central tendency is preserved,
        spread collapses until real samples arrive.
        """
        raw = data.get('samples')
        if isinstance(raw, dict):
            for bucket, types in raw.items():
                for ext, pairs in (types or {}).items():
                    for pair in pairs or []:
                        try:
                            chars, toks = int(pair[0]), int(pair[1])
                        except (TypeError, ValueError, IndexError):
                            continue
                        if chars > 0 and toks > 0:
                            self.samples_by_model_and_type[bucket][ext].append(CalibrationSample(
                                file_path='', content_length=chars, actual_tokens=toks,
                                file_type=ext, model_id='', model_family=bucket))
            return
        for bucket, types in self.stats_by_model_and_type.items():
            for ext, stats in types.items():
                n = min(int(stats.get('sample_count', 0) or 0), 100)
                median = stats.get('median') or stats.get('p50') or stats.get('mean')
                if n <= 0 or not median or median <= 0:
                    continue
                self.samples_by_model_and_type[bucket][ext].extend(
                    CalibrationSample(file_path='', content_length=int(median * 1000),
                                      actual_tokens=1000, file_type=ext,
                                      model_id='', model_family=bucket)
                    for _ in range(n))

    def _get_current_model_family(self) -> str:
        """Get the current model family being used."""
        try:
            # A cold import of app.agents.models transitively pulls in
            # langchain/transformers/torch (~6s). estimate_tokens_fast calls
            # this from the directory-scan thread, so a cold import stalls the
            # first file estimate of every fresh process. Only use
            # ModelManager when it is ALREADY loaded (normal server case);
            # otherwise fall back to default display ratios.
            import sys
            _mm_mod = sys.modules.get('app.agents.models')
            if _mm_mod is None:
                return 'default'
            ModelManager = _mm_mod.ModelManager
            
            endpoint = os.environ.get("ZIYA_ENDPOINT", "bedrock")
            model_name = os.environ.get("ZIYA_MODEL")
            
            if not model_name:
                return 'default'
            
            model_config = ModelManager.get_model_config(endpoint, model_name)
            family = model_config.get('family', 'default')
            
            # Map config families to tokenizer families
            # Multiple config families may use the same tokenizer
            family_mapping = {
                'claude': 'claude',
                'nova': 'nova',
                'nova-pro': 'nova',
                'nova-lite': 'nova',
                'nova-premier': 'nova',
                'gemini-3': 'gemini',
                'gemini-2': 'gemini',
                'gemini-1': 'gemini',
                'deepseek': 'deepseek',
            }
            
            return family_mapping.get(family, 'default')
        except Exception as e:
            logger.debug(f"Could not determine model family: {e}")
            return 'default'
    
    def _recalculate_stats(self, model_family: str = None):
        """
        Recalculate statistics from samples.
        
        Args:
            model_family: If provided, only recalculate for this model.
                         Otherwise recalculate all.
        """
        models_to_calc = [model_family] if model_family else list(self.samples_by_model_and_type.keys())
        
        for model in models_to_calc:
            if model not in self.samples_by_model_and_type:
                continue
            
            model_ratios = []  # For calculating model-wide global
            
            for file_type, samples in self.samples_by_model_and_type[model].items():
                if not samples:
                    continue
                
                # Extract ratios from samples
                ratios = [s.chars_per_token for s in samples]
                ratios.sort()
                
                n = len(ratios)
                if n == 0:
                    continue
                
                # Calculate percentiles
                stats = {
                    'mean': sum(ratios) / n,
                    'median': ratios[n // 2],
                    'p50': ratios[n // 2],
                    'p95': ratios[int(n * 0.95)] if n > 20 else ratios[-1],
                    'p99': ratios[int(n * 0.99)] if n > 100 else ratios[-1],
                    'sample_count': n,
                    'min': ratios[0],
                    'max': ratios[-1]
                }
                
                self.stats_by_model_and_type[model][file_type] = stats
                model_ratios.extend(ratios)
            
            # Calculate model-wide global ratio
            if model_ratios:
                model_ratios.sort()
                median = model_ratios[len(model_ratios) // 2]
                lo, hi = self.plausible_band(model)
                self.global_by_model[model] = max(lo, min(median, hi))
                
                logger.debug(f"📊 {model}: {self.global_by_model[model]:.2f} chars/token "
                           f"({len(model_ratios)} samples, {len(self.samples_by_model_and_type[model])} types)")
    
    def _log_calibration_update(self, model_family: str):
        """Log a detailed calibration update for a specific model."""
        model_stats = self.stats_by_model_and_type.get(model_family, {})
        model_samples = sum(len(s) for s in self.samples_by_model_and_type[model_family].values())
        
        logger.info("\n" + "=" * 80)
        logger.info(f"📊 TOKEN CALIBRATION UPDATE - {model_family.upper()}")
        logger.info("=" * 80)
        logger.info(f"Samples Collected: {model_samples:,}")
        logger.info(f"File Types Learned: {len(model_stats)}")
        logger.info(f"Model Global Ratio: {self.global_by_model.get(model_family, 'N/A'):.2f} chars/token")
        logger.info("")
        
        # Show top 10 most-sampled types
        if model_stats:
            logger.info("Top File Types:")
            sorted_types = sorted(model_stats.items(), 
                                key=lambda x: x[1]['sample_count'], reverse=True)
            
            for ext, stats in sorted_types[:10]:
                logger.info(f"  {ext:12s}: {stats['median']:.2f} chars/token "
                          f"(p95: {stats['p95']:.2f}, samples: {stats['sample_count']})")
        
        logger.info("=" * 80 + "\n")
    
    def estimate_tokens(
        self, 
        content: str, 
        file_path: Optional[str] = None,
        model_family: Optional[str] = None,
        model_id: Optional[str] = None,
    ) -> int:
        """
        Estimate tokens using calibrated data.
        
        Falls back gracefully through multiple tiers:
        1. Calibrated data for this model + file type (most accurate)
        2. Release default for this model + file type
        3. Calibrated global ratio for this model
        4. Release default for this model
        5. Global fallback (4.1 chars/token)
        
        Args:
            content: Text content to estimate
            file_path: Optional file path for type-specific estimation
            model_family: Optional model family (inferred if not provided)
            
        Returns:
            Estimated token count
        """
        if not model_family:
            model_family = self._get_current_model_family()
            logger.debug(f"📊 ESTIMATE: No model_family provided, inferred: '{model_family}'")
        
        # DEBUG: Log what we have available
        logger.debug(f"📊 ESTIMATE-STATE: model_family='{model_family}', "
                    f"global_by_model keys={list(self.global_by_model.keys())}, "
                    f"stats keys={list(self.stats_by_model_and_type.keys())}")
        
        logger.debug(f"📊 ESTIMATE: Estimating {len(content):,} chars for model_family={model_family}, file_path={file_path}")
        
        content_length = len(content)
        if content_length == 0:
            return 0
        
        # Extract file type if path provided
        file_type = None
        if file_path:
            file_type = Path(file_path).suffix.lower() or '.unknown'
        
        # Tier 0: Calibrated data for this exact model + file type.  Falls
        # through to the family bucket for types this model has not seen.
        model_key = self._normalize_model_key(model_id) or self._get_current_model_key()
        if file_type and model_key and model_key != model_family:
            stats = self.stats_by_model_and_type.get(model_key, {}).get(file_type)
            if stats and stats.get('sample_count', 0) > 0:
                chars_per_token = max(stats['p95'], self.MIN_CHARS_PER_TOKEN)
                estimated = int(content_length / chars_per_token)
                logger.debug(f"📊 [{model_key}] Calibrated {file_type}: {estimated:,} tokens "
                           f"(ratio: {chars_per_token:.2f}, {stats['sample_count']} samples)")
                return estimated
        
        # Tier 1: Calibrated model+type specific (BEST)
        if file_type and model_family in self.stats_by_model_and_type:
            if file_type in self.stats_by_model_and_type[model_family]:
                stats = self.stats_by_model_and_type[model_family][file_type]
                
                # Use p95 for conservative estimates (handles outliers)
                chars_per_token = stats['p95']
                chars_per_token = max(chars_per_token, self.MIN_CHARS_PER_TOKEN)
                estimated = int(content_length / chars_per_token)
                
                logger.debug(f"📊 [{model_family}] Calibrated {file_type}: {estimated:,} tokens "
                           f"(ratio: {chars_per_token:.2f}, {stats['sample_count']} samples)")
                
                return estimated
        
        # Tier 2: Release defaults for model+type
        if file_type and model_family in self.release_defaults:
            if file_type in self.release_defaults[model_family]:
                chars_per_token = self.release_defaults[model_family][file_type]
                estimated = int(content_length / chars_per_token)
                
                logger.debug(f"📊 [{model_family}] Release default {file_type}: {estimated:,} tokens")
                return estimated
        
        # Tier 3: Calibrated model-wide global
        if model_family in self.global_by_model:
            chars_per_token = self.global_by_model[model_family]
            chars_per_token = max(chars_per_token, self.MIN_CHARS_PER_TOKEN)
            estimated = int(content_length / chars_per_token)
            
            logger.debug(f"📊 [{model_family}] Using model global: {estimated:,} tokens (ratio: {chars_per_token:.2f})")
            return estimated
        
        logger.debug(f"📊 [{model_family}] NOT FOUND in global_by_model! Keys available: {list(self.global_by_model.keys())}")
        
        # Tier 4: Release default for model
        if model_family in self.release_defaults:
            chars_per_token = self.release_defaults[model_family].get('default', self.global_fallback)
            estimated = int(content_length / chars_per_token)
            
            logger.debug(f"📊 [{model_family}] Model default: {estimated:,} tokens")
            return estimated
        
        # Tier 5: Ultimate fallback
        estimated = int(content_length / self.global_fallback)
        logger.debug(f"📊 [fallback] Global: {estimated:,} tokens (ratio: {self.global_fallback:.2f})")
        
        return estimated
    
    def get_stats(self) -> Dict[str, Any]:
        """Get calibration statistics."""
        with self.lock:
            # Count total samples across all models and types
            total_samples = 0
            for model_dict in self.samples_by_model_and_type.values():
                for samples_list in model_dict.values():
                    total_samples += len(samples_list)
            
            return {
                'total_samples': total_samples,
                'calibrated_models': list(self.stats_by_model_and_type.keys()),
                'global_by_model': self.global_by_model,
                'global_fallback': self.global_fallback,
                'stats_by_model_and_type': dict(self.stats_by_model_and_type)
            }
    
    def get_accuracy_report(self) -> str:
        """Generate human-readable accuracy report."""
        stats = self.get_stats()
        
        lines = [
            "📊 Token Estimation Calibration Report",
            "=" * 60,
            f"Total Samples: {stats['total_samples']:,}",
            f"Calibrated Models: {', '.join(stats['calibrated_models']) if stats['calibrated_models'] else 'None yet'}",
            ""
        ]
        
        # Show statistics per model
        for model_family in sorted(stats['calibrated_models']):
            model_global = stats['global_by_model'].get(model_family, 'N/A')
            lines.append(f"Model: {model_family} (global: {model_global:.2f} chars/token)")
            
            model_stats = stats['stats_by_model_and_type'].get(model_family, {})
            
            # Show top 10 file types for this model
            sorted_types = sorted(
                model_stats.items(),
                key=lambda x: x[1]['sample_count'],
                reverse=True
            )[:10]
            
            for file_type, type_stats in sorted_types:
                lines.append(
                    f"  {file_type:12s}: {type_stats['median']:.2f} chars/token "
                    f"(mean: {type_stats['mean']:.2f}, "
                    f"p95: {type_stats['p95']:.2f}, "
                    f"samples: {type_stats['sample_count']})"
                )
            
            lines.append("")
        
        if not stats['calibrated_models']:
            lines.append("No calibration data yet. Data will be collected automatically.")
        
        return "\n".join(lines)
    
    def export_for_release(self) -> Dict[str, Dict[str, float]]:
        """
        Export calibration data for baking into next release.
        
        Returns:
            Nested dict: model_family -> file_type -> chars_per_token
        """
        with self.lock:
            export_data = {}
            
            for model_family, types_dict in self.stats_by_model_and_type.items():
                export_data[model_family] = {}
                
                for file_type, stats in types_dict.items():
                    # Only export if we have enough samples (20+)
                    if stats['sample_count'] >= 20:
                        # Use median as the recommended value (robust to outliers)
                        export_data[model_family][file_type] = round(stats['median'], 2)
            
            return export_data
    
    def get_aggregated_stats_for_release(self) -> str:
        """
        Generate Python code for updating release defaults.
        Makes it easy to copy-paste improved defaults into code.
        """
        export_data = self.export_for_release()
        
        lines = [
            "# RELEASE DEFAULTS: Model-aware token estimation",
            "# Auto-generated from aggregate production data",
            "# Last updated: " + time.strftime("%Y-%m-%d %H:%M:%S"),
            "",
            "self.release_defaults = {"
        ]
        
        for model_family, types_dict in sorted(export_data.items()):
            lines.append(f"    '{model_family}': {{")
            
            for file_type, ratio in sorted(types_dict.items()):
                sample_count = self.stats_by_model_and_type[model_family][file_type]['sample_count']
                lines.append(f"        '{file_type}': {ratio:.2f},  # {sample_count} samples")
            
            lines.append("        'default': " + f"{export_data[model_family].get('default', 4.1):.2f}")
            lines.append("    },")
        
        lines.append("}")
        
        return "\n".join(lines)

    def get_cached_document_tokens(self, file_path: str) -> Optional[Dict[str, Any]]:
        """Get cached token estimate for a document file."""
        if file_path not in self.document_cache:
            return None
        
        try:
            cached = self.document_cache[file_path]
            current_mtime = os.path.getmtime(file_path)
            
            # Invalidate if file has been modified
            if cached.get('mtime') != current_mtime:
                del self.document_cache[file_path]
                self.has_unsaved_data = True
                return None
            
            return cached
        except (OSError, IOError):
            # File no longer exists or inaccessible
            if file_path in self.document_cache:
                del self.document_cache[file_path]
                self.has_unsaved_data = True
            return None
    
    def cache_document_estimate(
        self, 
        file_path: str, 
        file_size: int,
        estimated_tokens: int,
        is_accurate: bool = False,
        actual_tokens: Optional[int] = None,
        text_length: Optional[int] = None
    ):
        """Cache token estimate for a document file with compression ratio tracking."""
        
        try:
            compression_ratio = file_size / text_length if text_length else None
            self.document_cache[file_path] = {
                'mtime': os.path.getmtime(file_path),
                'file_size': file_size,
                'estimated_tokens': estimated_tokens,
                'is_accurate': is_accurate,
                'actual_tokens': actual_tokens,
                'text_length': text_length,
                'compression_ratio': compression_ratio,
                'last_updated': time.time()
            }
            self.has_unsaved_data = True
            # Will be saved automatically via auto-save timer
        except (OSError, IOError) as e:
            logger.warning(f"Failed to cache document estimate for {file_path}: {e}")

    def get_learned_compression_ratio(self, extension: str) -> Optional[float]:
        """Get median compression ratio for a file extension from cached extractions."""
        import statistics
        
        ratios = []
        for path, cache in self.document_cache.items():
            if path.lower().endswith(extension.lower()):
                if cache.get('is_accurate') and cache.get('compression_ratio'):
                    ratios.append(cache['compression_ratio'])
        
        if len(ratios) >= 3:  # Need at least 3 samples
            median_ratio = statistics.median(ratios)
            logger.debug(f"📊 Learned compression ratio for {extension}: {median_ratio:.1f}x ({len(ratios)} samples)")
            return median_ratio
        
        return None
    
    def get_document_estimate_heuristic(self, file_path: str, file_size: int) -> int:
        """Get token estimate for document using learned compression + chars_per_token."""
        _, ext = os.path.splitext(file_path.lower())
        
        # Structured document formats (not plain text) need special handling
        # These have heavy metadata/formatting overhead beyond just text content
        structured_doc_formats = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx'}
        is_structured_doc = ext in structured_doc_formats
        
        # Get model family from state
        try:
            # Same guard as _get_current_model_family: never trigger the
            # heavy app.agents.models import chain from the estimate path.
            import sys
            _mm_mod = sys.modules.get('app.agents.models')
            if _mm_mod is None:
                raise RuntimeError('app.agents.models not loaded')
            state = _mm_mod.ModelManager.get_state()
            model_id = state.get('model_id', '')
            model_family = self._extract_model_family(model_id)
        except Exception:
            model_family = 'claude'  # Fallback
        
        # Determine file type
        # File type is just the extension with dot (e.g., '.py', '.js')
        file_type = ext if ext else None
        if not file_type:
            file_type = Path(file_path).suffix.lower() or None
        
        # Try to use learned compression ratio
        # Skip learned ratios for structured docs - they were likely learned from extracted text, not raw file size
        compression_ratio = None if is_structured_doc else self.get_learned_compression_ratio(ext)
        
        # Get chars_per_token from learned data or defaults
        chars_per_token = self._get_chars_per_token(model_family, file_type)
        
        if compression_ratio:
            return max(1, int(file_size / compression_ratio / chars_per_token))
        
        # Fallback for structured documents: less aggressive compression assumption
        if is_structured_doc:
            # Structured docs have metadata/formatting overhead: assume 40x compression
            return max(1, int(file_size / 40))
        
        # Fallback for text: conservative default (100x compression, 4.0 chars/token)
        return max(1, int(file_size / 400))
    
    def _get_chars_per_token(self, model_family: str, file_type: Optional[str]) -> float:
        """Get chars_per_token ratio from learned data or defaults."""
        # Learned data for this exact model + file type
        model_key = self._get_current_model_key()
        if file_type and model_key:
            stats = self.stats_by_model_and_type.get(model_key, {}).get(file_type)
            if stats and stats.get('sample_count', 0) > 0:
                return stats['p95']

        # Try learned data for specific file type
        if file_type and model_family in self.stats_by_model_and_type:
            if file_type in self.stats_by_model_and_type[model_family]:
                stats = self.stats_by_model_and_type[model_family][file_type]
                if stats.get('sample_count', 0) > 0:
                    return stats['p95']
        
        # Try release defaults for file type
        if file_type and model_family in self.release_defaults:
            if file_type in self.release_defaults[model_family]:
                return self.release_defaults[model_family][file_type]
        
        # Try global model average
        if model_family in self.global_by_model:
            return self.global_by_model[model_family]
        
        # Final fallback
        return 4.0

    def get_display_ratio(
        self, file_type: Optional[str] = None, model_family: Optional[str] = None,
        model_id: Optional[str] = None,
    ) -> Tuple[float, str]:
        """Return (chars_per_token, source) for size-based display estimation.

        Unlike _get_chars_per_token (which returns p95 for conservative,
        token-minimizing estimates), this returns the MEAN learned ratio.
        The token-budget display should err toward over-counting, not
        under-counting, so the mean is the right central tendency here.

        Content-free: takes only a file extension, never reads the file.
        This keeps the fast tree-scan path (estimate_tokens_fast) fast.

        source is one of:
          'learned_model_type' — mean of learned samples for this exact model+type
          'learned_type' — mean of learned samples for this model FAMILY+type
          'release_type' — baked-in default for this model+type
          'global'       — model-wide or family-wide global ratio (learned median)
          'fallback'     — ultimate 4.1 default
        The caller uses source to decide whether to also apply the legacy
        FILE_TYPE_MULTIPLIER: only for non-type-specific tiers, to avoid
        double-compensating a ratio that already encodes type density.
        """
        if not model_family:
            model_family = self._get_current_model_family()
        model_key = self._normalize_model_key(model_id) or self._get_current_model_key()

        # Tier 0: learned mean for this exact model+type
        if file_type and model_key:
            stats = self.stats_by_model_and_type.get(model_key, {}).get(file_type)
            if stats and stats.get('sample_count', 0) > 0:
                ratio = stats.get('mean') or stats.get('p50') or self.global_fallback
                return max(self.MIN_CHARS_PER_TOKEN,
                           min(ratio, self.MAX_CHARS_PER_TOKEN)), 'learned_model_type'

        # Tier 1: learned mean for this model family+type
        if file_type and model_family in self.stats_by_model_and_type:
            stats = self.stats_by_model_and_type[model_family].get(file_type)
            if stats and stats.get('sample_count', 0) > 0:
                ratio = stats.get('mean') or stats.get('p50') or self.global_fallback
                return max(self.MIN_CHARS_PER_TOKEN,
                           min(ratio, self.MAX_CHARS_PER_TOKEN)), 'learned_type'

        # Tier 2: release default for this model+type
        if file_type and model_family in self.release_defaults:
            if file_type in self.release_defaults[model_family]:
                return self.release_defaults[model_family][file_type], 'release_type'

        # Tier 3: model-wide global (learned median), then family-wide
        if model_key and model_key in self.global_by_model:
            return max(self.MIN_CHARS_PER_TOKEN,
                       min(self.global_by_model[model_key],
                           self.MAX_CHARS_PER_TOKEN)), 'global'

        if model_family in self.global_by_model:
            return max(self.MIN_CHARS_PER_TOKEN,
                       min(self.global_by_model[model_family],
                           self.MAX_CHARS_PER_TOKEN)), 'global'

        # Tier 4: ultimate fallback
        return self.global_fallback, 'fallback'

# Global singleton
_calibrator_instance = None
_calibrator_lock = threading.Lock()

def get_token_calibrator() -> TokenCalibrator:
    """Get or create the global token calibrator singleton."""
    global _calibrator_instance
    with _calibrator_lock:
        if _calibrator_instance is None:
            _calibrator_instance = TokenCalibrator()
        return _calibrator_instance
