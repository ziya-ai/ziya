"""
Refusal detail: what a provider said about WHY it refused, whether the
refusal-recovery ladder may retry it, and the record the user is shown.

Anthropic-family responses carry ``delta.stop_details = {"type": "refusal",
"category": ..., "explanation": ...}`` beside ``stop_reason: "refusal"``.
Observed categories:

* ``reasoning_extraction`` -- the payload-size-dependent verdict the ladder
  was built for (fable5 2026-08; the field was null when the ladder landed on
  2026-08-11 and populated by 2026-08-20; fable-5-2 2026-11-10).  Retrying
  with a legitimately smaller request is measured to help.
* ``cyber`` -- a prompt-SHAPE verdict (enumerated-rule scaffolds, opus5);
  sending less does not change it.

The ladder therefore runs only when the category is absent (older API shape,
or a provider that reuses ``refusal`` without details -- the original case)
or listed in :data:`RETRYABLE_REFUSAL_CATEGORIES`.  Any other named category
ends the turn with the provider's explanation: automatically resubmitting a
content or security refusal in reduced form is an attempt to get it past the
classifier, which Ziya does not do.

The record (design/refusal-diagnostics.md)
------------------------------------------
A refusal used to reach the user as one sentence naming the category.  The
executor knows more than that at the moment it happens, and
:func:`refusal_record` keeps it: where in the response the refusal landed
(before any output, while reasoning, mid-answer, mid-tool-call), how long the
response had been streaming, what the request held and what was new in it
since the last accepted one, the tokens and what the provider bills for them,
the request id, and what can be done next.  :func:`refusal_chunk` wraps the
record in the executor's error chunk; ``summary`` is the plain-text form for
every consumer that has no card (CLI, task runs, saved ``turnError``).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

RETRYABLE_REFUSAL_CATEGORIES = frozenset({"reasoning_extraction"})

ERROR_TYPE = "refusal"
RECORD_VERSION = 1
PHASES = ("before_output", "reasoning", "answer", "tool_call")
# The executor's rung 1 splits the system prompt on the same marker.
CODEBASE_MARKER = "Below is the current codebase of the user:"
MAX_NEW_ITEMS = 4

# category -> (what it covers, what commonly sets it off).  From the
# provider's page, read 2026-12-01:
# https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback
CATEGORY_INFO: Dict[str, Tuple[str, str]] = {
    "cyber": (
        "The request could enable cyber harm, such as malware or exploit development.",
        "Benign security work can also trigger this category."),
    "bio": (
        "The request could enable biological harm, such as dangerous lab methods.",
        "Beneficial life-sciences work can also trigger this category."),
    "frontier_llm": (
        "The request could help develop competing AI models, which the provider's "
        "commercial terms restrict.",
        "Benign machine-learning work can also trigger this category."),
    "reasoning_extraction": (
        "The request asks the model to reproduce its internal reasoning in the response text.",
        "Usually caused by a prompt, skill or tool description that asks for a thinking "
        "or scratchpad section, or for a reasoning field in the output."),
    "general_harms": (
        "The request falls under a usage-policy area outside the named categories.",
        "Benign work can also trigger this category."),
}

# Categories billed even when the refusal precedes any output (same page,
# "How refusals are billed").  The provider says the set may change, so the
# record words it as the provider's documented rule, not as a fact about
# this request's invoice.
BILLED_BEFORE_OUTPUT = frozenset({"bio", "frontier_llm", "reasoning_extraction"})

_ASSISTANT_ROLES = ("assistant", "ai", "model")


def _text(value: Any) -> Optional[str]:
    # Strings only: an SDK object or a test MagicMock must not turn into
    # "<MagicMock ...>" in a banner.
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _int(value: Any) -> int:
    # bool is an int; a MagicMock attribute is not.
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _seconds(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return round(float(value), 1)
    return None


def stop_details_fields(stop_details: Any) -> Tuple[Optional[str], Optional[str]]:
    """``(category, explanation)`` from a dict (Bedrock JSON) or an object
    (Anthropic SDK).  ``(None, None)`` when absent or unusable."""
    if stop_details is None:
        return None, None
    if isinstance(stop_details, dict):
        return _text(stop_details.get("category")), _text(stop_details.get("explanation"))
    return (_text(getattr(stop_details, "category", None)),
            _text(getattr(stop_details, "explanation", None)))


def refusal_is_recoverable(category: Optional[str]) -> bool:
    """Whether the refusal-recovery ladder may retry a refusal of *category*."""
    return not category or category in RETRYABLE_REFUSAL_CATEGORIES


# ── where it landed, and what it costs ────────────────────────────────────

def phase_of(*, thinking_seen: bool = False, text_chars: int = 0, tool_calls: int = 0,
             output_tokens: int = 0) -> str:
    """Where in the response the refusal arrived.  ``output_tokens`` covers
    reasoning that was generated but not streamed (thinking display off)."""
    if tool_calls > 0:
        return "tool_call"
    if text_chars > 0:
        return "answer"
    if thinking_seen or output_tokens > 0:
        return "reasoning"
    return "before_output"


def billing_of(category: Optional[str], phase: str) -> str:
    """``none`` | ``full`` | ``partial``: the provider's documented rule.
    Mid-response: input and the output already streamed.  Before any output:
    billed only in :data:`BILLED_BEFORE_OUTPUT`."""
    if phase != "before_output":
        return "partial"
    return "full" if category in BILLED_BEFORE_OUTPUT else "none"


_BILLING_TEXT = {
    "partial": "The provider documents that a refusal mid-response bills the input "
               "tokens and the output already streamed.",
    "full": "The provider documents that a refusal in this category is billed as a "
            "normal request, even before any output.",
    "none": "The provider documents that a refusal in this category before any "
            "output is not billed.",
}


def _dur(seconds: Optional[float]) -> str:
    if seconds is None:
        return ""
    if seconds < 1:
        return "under a second"
    whole = int(round(seconds))
    if whole < 60:
        return f"{whole} s"
    return f"{whole // 60} min {whole % 60} s"


# ── what the request held ─────────────────────────────────────────────────

def _size(content: Any) -> int:
    """Text characters of a message's content, in any provider format."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for block in content:
            if isinstance(block, str):
                total += len(block)
            elif isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    total += len(block["text"])
                elif "content" in block:
                    total += _size(block.get("content"))
                elif isinstance(block.get("toolResult"), dict):
                    total += _size(block["toolResult"].get("content"))
        return total
    return 0


def _system_text(system_content: Any) -> str:
    if isinstance(system_content, str):
        return system_content
    if isinstance(system_content, list):
        return "".join(b["text"] for b in system_content
                       if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _tool_results_after(conversation: Sequence[Any], start: int) -> List[Tuple[str, int]]:
    """``(tool name, chars)`` of every tool result after ``conversation[start]``,
    in the Anthropic, OpenAI and Converse message formats.  Names come from
    the calls in ``conversation[start:]``."""
    names: Dict[Any, str] = {}
    out: List[Tuple[str, int]] = []
    for msg in conversation[start:]:
        if not isinstance(msg, dict):
            continue
        for call in msg.get("tool_calls") or []:                    # OpenAI
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and call.get("id"):
                names[call["id"]] = str(fn.get("name") or "")
        content = msg.get("content")
        if msg.get("role") == "tool":
            out.append((names.get(msg.get("tool_call_id")) or "tool", _size(content)))
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id"):  # Anthropic
                names[block["id"]] = str(block.get("name") or "")
            elif isinstance(block.get("toolUse"), dict):             # Converse
                names[block["toolUse"].get("toolUseId")] = str(block["toolUse"].get("name") or "")
            elif block.get("type") == "tool_result":
                out.append((names.get(block.get("tool_use_id")) or "tool",
                            _size(block.get("content"))))
            elif isinstance(block.get("toolResult"), dict):
                inner = block["toolResult"]
                out.append((names.get(inner.get("toolUseId")) or "tool",
                            _size(inner.get("content"))))
    return out


def new_in_request(conversation: Optional[Sequence[Any]]) -> Dict[str, Any]:
    """What the refused request held that the last accepted one did not.

    ``basis``:
      * ``previous_request`` -- the request before this one, in the same
        turn, was accepted; what was added is its tool results (``items``,
        largest first, at most :data:`MAX_NEW_ITEMS`; ``count`` is all of
        them).  This is exact.
      * ``previous_response`` -- the conversation has an earlier response;
        what was added is the user's new message.  The earlier response may
        have come from another model, so this says what is new, not that the
        rest was accepted by this one.
      * ``first_request`` -- nothing came before.
    """
    conv = list(conversation or [])
    last = next((i for i in range(len(conv) - 1, -1, -1)
                 if isinstance(conv[i], dict) and conv[i].get("role") in _ASSISTANT_ROLES), -1)
    if last < 0:
        return {"basis": "first_request", "count": 0, "items": []}
    results = _tool_results_after(conv, last)
    if results:
        ranked = sorted(results, key=lambda r: -r[1])[:MAX_NEW_ITEMS]
        return {"basis": "previous_request", "count": len(results),
                "items": [{"kind": "tool_result", "tool": name, "chars": chars}
                          for name, chars in ranked]}
    return {"basis": "previous_response", "count": 1, "items": [{"kind": "user_message"}]}


def _sent(system_content: Any, conversation: Optional[Sequence[Any]],
          tool_count: Any) -> Dict[str, int]:
    system = _system_text(system_content)
    marker = system.find(CODEBASE_MARKER)
    conv = [m for m in (conversation or []) if isinstance(m, dict)]
    return {
        "systemChars": len(system),
        "fileContextChars": len(system) - marker - len(CODEBASE_MARKER) if marker >= 0 else 0,
        "conversationChars": sum(_size(m.get("content")) for m in conv),
        "messages": len(conv),
        "tools": _int(tool_count),
    }


# ── what the user is told ─────────────────────────────────────────────────

def _headline(category: Optional[str], phase: str) -> str:
    who = "the provider's safety classifier" if category else "the model provider"
    return ("Declined by " if phase == "before_output" else "Stopped by ") + who


def _when(phase: str, streamed_s: Optional[float], text_chars: int) -> str:
    after = f"{_dur(streamed_s)} in, " if streamed_s is not None else ""
    if phase == "reasoning":
        return (f"The response was stopped {after}while the model was reasoning; "
                "no answer text was produced.")
    if phase == "answer":
        return (f"The response was stopped {after}after {text_chars:,} characters of the "
                "answer had streamed; that text is incomplete.")
    if phase == "tool_call":
        return (f"The response was stopped {after}while the model was writing a tool call; "
                "the call was not run.")
    return "The request was declined before any output."


def _retry(recoverable: bool, phase: str, retries: int) -> Tuple[str, str]:
    """``(state, sentence)``."""
    if not recoverable:
        return ("not_retried_category",
                "Ziya did not retry: a smaller request does not change this kind of refusal.")
    if phase in ("answer", "tool_call"):
        return ("not_retried_started",
                "Ziya did not retry: the response had already started.")
    if retries > 0:
        times = "once" if retries == 1 else f"{retries} times"
        return ("retried",
                f"Ziya retried {times} with reduced context and the provider declined again.")
    return ("nothing_to_reduce",
            "Ziya had nothing to remove from the request for an automatic retry.")


def _actions(category: Optional[str], basis: str, request_id: Optional[str]) -> List[Dict[str, str]]:
    report = {"id": "report", "text": (
        "If this was a false positive, report it to the provider"
        + (" with the request ID." if request_id else "."))}
    # Measured for the refusals the ladder retries (module docstring): the
    # same conversation passes once large context is left out.
    reduce = {"id": "reduce_context", "text": (
        "Remove or mute large recent messages or files and send again. For this kind "
        "of refusal a smaller request has been measured to pass.")}
    if category == "reasoning_extraction":
        return [
            {"id": "keep_reasoning_in_thinking", "text": (
                "Remove prompt, skill or tool-description text that asks the model to write "
                "out its reasoning (a thinking or scratchpad section, a reasoning field in "
                "JSON or in a tool argument), and ask for a short explanation instead. The "
                "provider recommends changing the prompt over retrying on another model.")},
            reduce,
            report,
        ]
    mute = {"id": "mute_exchange", "text": (
        "The tool output this turn added stays in the conversation. If the next turn is "
        "declined as well, mute this turn so that output is no longer sent."
        if basis == "previous_request" else
        "If later turns here are declined too, mute the declined exchange so it is no "
        "longer sent with them.")}
    rephrase = {"id": "rephrase", "text": (
        "Reword the request, or say what it is for, and send it again. The same request "
        "to the same model is usually declined again.")}
    switch = {"id": "switch_model", "text": (
        "Send it to a different model. The provider sets safeguards per model and "
        "documents retrying on another model as the way to handle a classifier decline.")}
    if not category:
        # No category: the case the ladder was built for, where size decides.
        return [reduce, rephrase, switch, mute, report]
    ordered = [mute, rephrase, switch] if basis == "previous_request" else [rephrase, switch, mute]
    return ordered + [report]


def _options_sentence(category: Optional[str]) -> str:
    if category == "reasoning_extraction":
        return ("Options: remove prompt, skill or tool text that asks the model to write "
                "out its reasoning, or remove large recent context, then send again.")
    if not category:
        return ("Options: remove or mute large recent messages or files, reword the "
                "request, or send it to a different model.")
    return ("Options: reword the request, send it to a different model, or mute the "
            "declined message so later turns do not resend it.")


def refusal_record(*, category: Optional[str] = None, explanation: Optional[str] = None,
                   iteration: int = 0, thinking_seen: bool = False, text_chars: int = 0,
                   tool_calls: int = 0, usage: Any = None, elapsed_s: Any = None,
                   streamed_s: Any = None, model: Any = None, provider: Any = None,
                   request_id: Any = None, system_content: Any = None,
                   conversation: Optional[Sequence[Any]] = None, tool_count: Any = None,
                   retries: int = 0) -> Dict[str, Any]:
    """Everything known about one refusal, as a JSON-safe dict.

    ``usage`` is the executor's ``IterationUsage`` (or any object or dict
    with the same four fields).  ``elapsed_s`` counts from the request being
    sent; ``streamed_s`` from the first content event, so a long wait for the
    first byte is not reported as time spent responding.  ``retries`` is the
    number of reduced requests the ladder actually sent.  Pure.
    """
    category = _text(category)
    explanation = _text(explanation)
    request_id = _text(request_id)
    get = usage.get if isinstance(usage, dict) else (lambda k: getattr(usage, k, None))
    tokens = {
        "input": _int(get("input_tokens")), "cacheRead": _int(get("cache_read_tokens")),
        "cacheWrite": _int(get("cache_write_tokens")), "output": _int(get("output_tokens")),
    }
    text_chars, tool_calls, retries = _int(text_chars), _int(tool_calls), _int(retries)
    thinking = thinking_seen is True          # a MagicMock attribute is not "seen"
    phase = phase_of(thinking_seen=thinking, text_chars=text_chars, tool_calls=tool_calls,
                     output_tokens=tokens["output"])
    streamed = _seconds(streamed_s) if phase != "before_output" else None
    recoverable = refusal_is_recoverable(category)
    retry_state, retry_text = _retry(recoverable, phase, retries)
    billing = billing_of(category, phase)
    new = new_in_request(conversation)
    meaning, note = CATEGORY_INFO.get(category or "", (None, None))
    headline = _headline(category, phase)
    when = _when(phase, streamed, text_chars)
    summary = " ".join(part for part in (
        f"{headline} (category: {category or 'not given'}).", when,
        f"Provider's explanation: {explanation}" if explanation else "",
        retry_text, _options_sentence(category)) if part)
    return {
        "version": RECORD_VERSION,
        "category": category, "explanation": explanation,
        "meaning": meaning, "note": note,
        "headline": headline, "when": when, "summary": summary,
        "phase": phase, "iteration": _int(iteration),
        "elapsedSeconds": _seconds(elapsed_s), "streamedSeconds": streamed,
        "streamed": {"thinking": thinking, "textChars": text_chars, "toolCalls": tool_calls},
        "recoverable": recoverable, "retries": retries,
        "retry": retry_state, "retryText": retry_text,
        "tokens": tokens, "billing": billing, "billingText": _BILLING_TEXT[billing],
        "model": _text(model), "provider": _text(provider), "requestId": request_id,
        "sent": _sent(system_content, conversation, tool_count),
        "newInRequest": new,
        "actions": _actions(category, new["basis"], request_id),
    }


def refusal_chunk(**kwargs: Any) -> Dict[str, Any]:
    """The executor's error chunk for a refusal: tagged (``error`` /
    ``error_type`` = ``refusal``), with the plain summary as ``content`` and
    the record under ``refusal``.  Never raises: a failure to build the
    record still yields a chunk that names the category."""
    try:
        record = refusal_record(**kwargs)
        content = record["summary"]
    except Exception:  # noqa: BLE001 -- a diagnostic must not replace the error it describes
        record = None
        category = _text(kwargs.get("category"))
        explanation = _text(kwargs.get("explanation"))
        content = (f"The provider declined this request (refusal category: "
                   f"{category or 'not given'})." + (f" {explanation}" if explanation else ""))
    chunk: Dict[str, Any] = {"type": "error", "error": ERROR_TYPE, "error_type": ERROR_TYPE,
                             "content": content, "can_retry": False}
    if record is not None:
        chunk["refusal"] = record
    return chunk


def relay_fields(chunk: Any) -> Dict[str, Any]:
    """Extra keys for the error frame the server sends the client."""
    record = chunk.get("refusal") if isinstance(chunk, dict) else None
    return {"refusal": record} if isinstance(record, dict) else {}
