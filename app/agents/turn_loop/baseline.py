"""The framework-overhead baseline probe.

Token estimates need to know what a request costs before any conversation
is added: the tool definitions plus the system template.  That figure is
measured once per model family and tool set, by asking the provider, and
kept by the token calibrator.  The turn loop decides WHETHER a probe is
due (``calibrator.recall_baseline``); this module runs it.

Three properties the callers rely on:

* One probe at a time per model family
  (``app/utils/baseline_single_flight.py``).  A turn that does not get the
  claim skips the probe and uses the result the holder saves.  Without
  this, 22 turns started together each blocked a default-executor worker
  on a provider response (stall report of 2026-12-13).
* The claim is released on every exit, cancellation included.
* A failed probe never fails the turn.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, List, Optional

from app.utils.logging_utils import get_mode_aware_logger

logger = get_mode_aware_logger(__name__)


async def establish_baseline(provider: Any, calibrator: Any, model_family: str,
                             system_content: Optional[str],
                             bedrock_tools: Optional[List[dict]], *,
                             chat_mode: bool = False) -> bool:
    """Measure and record the baseline for ``model_family`` and this tool
    set.  Returns False when another turn holds the probe for the family
    (nothing was measured), True when this call ran it, whether or not the
    measurement succeeded."""
    from app.utils import baseline_single_flight as _bsf
    if not _bsf.try_claim(model_family):
        logger.info(f"📊 BASELINE: probe for {model_family} already in flight "
                    f"on another turn, skipping")
        return False
    logger.info(f"📊 BASELINE: Establishing baseline for {model_family} (first time)")

    try:
        # Deferred (within-reach) tools are held out of context by
        # the provider; measure and key the baseline without them.
        from app.utils.mcp_ondemand import in_context_tools
        _baseline_tools = in_context_tools(bedrock_tools)
        mcp_tool_count = len(_baseline_tools)

        # Baseline measures FRAMEWORK overhead (tools + system
        # template), not the per-request file context: swap the
        # codebase section for a placeholder before measuring.
        # Without the strip the whole codebase lands in the
        # persisted baseline AND is estimated again as
        # system_tokens on every request (est ≈ 2x actual).
        # One definition, shared with the estimator
        # (token_calibrator.uncovered_system), so they cannot drift.
        from app.utils.token_calibrator import framework_system_text
        baseline_system_text = framework_system_text(system_content)
        logger.info(f"📊 BASELINE: {len(baseline_system_text):,} chars, {mcp_tool_count} tools")

        # The provider owns how (and whether) its backend can be
        # asked; this layer only persists the answer. A None means
        # "can't measure" (OpenAI-compatible and Converse families
        # on Bedrock, Google, OpenAI direct) and we estimate.
        baseline_tokens = None
        if provider is not None:
            _measure = provider.measure_baseline_tokens
            baseline_tokens = await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: _measure(baseline_system_text, _baseline_tools),
            )

        if baseline_tokens:
            _baseline_src = "provider measurement"
        else:
            tool_json_size = len(json.dumps(_baseline_tools)) if _baseline_tools else 0
            # Tool definitions are re-rendered by the backend;
            # ~2.5x raw JSON is a reasonable upper-middle guess.
            estimated_tool_tokens = int(tool_json_size * 2.5 / 3.5)
            estimated_sys_tokens = int(len(baseline_system_text) / 3.5)
            baseline_tokens = estimated_tool_tokens + estimated_sys_tokens
            _baseline_src = f"estimated (tools: {estimated_tool_tokens:,}, system: {estimated_sys_tokens:,})"

        calibrator.baseline_overhead_tokens[model_family] = baseline_tokens
        calibrator.baselines_measured.add(model_family)
        calibrator.baseline_tool_counts[model_family] = mcp_tool_count
        calibrator.record_baseline_tool_names(model_family, _baseline_tools)
        # Kept per tool set, so a turn with this set does not
        # probe again after another set has replaced the figure.
        calibrator.remember_baseline(model_family, _baseline_tools, baseline_tokens)
        # Off the event loop: the save is a synchronous file write
        # and this runs inside the stream (see token_calibrator).
        calibrator.request_save()
        if not chat_mode:
            logger.info(f"✅ BASELINE: {baseline_tokens:,} tokens via {_baseline_src} "
                        f"({len(baseline_system_text):,} chars, {mcp_tool_count} tools)")
    except Exception as e:  # noqa: BLE001
        # Providers swallow their own backend errors; this is the
        # last line. A failed calibration must never abort the
        # user's request — the narrow tuple that used to live here
        # let botocore's ValidationException kill the stream.
        logger.warning(f"📊 BASELINE: Establishment failed (will retry next time): {e}")
    finally:
        _bsf.release(model_family)
    return True
