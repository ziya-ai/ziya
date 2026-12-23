"""
Consent gate for interactive tool calls (design/consent-runtime.md step 3).

Sits in ``app.tool_execution.execute_single_tool`` immediately before a tool
is dispatched.  If the tool's consent mode is ``ask`` and no standing grant
covers this (tool, op) for this conversation/session, it opens a record in the
shared ``ConsentLedger``, emits ``consent_opened`` on the stream, suspends the
chat-turn relay's disconnect grace (so a turn parked on a decision is never
cancelled for having no viewer), and waits for a human answer to land through
``POST /api/consent/{request_id}``.  The model then sees either the tool's
result or an explicit refusal.

Consent mode resolution (``consent_mode``):

    permissions.json  →  {"consent": {"tools": {<tool>: {"default": <mode>,
                                                         "ops": {<op>: <mode>}}}}}
    else the tool's declared ``consent_default`` attribute
    else "off"

Modes: ``off`` (tool does not participate — today's behaviour for every
tool), ``ask`` (per-call human consent), ``always`` (enabled unattended; from
the gate's point of view identical to ``off``, but it is a distinct state
because reaching it from ``ask`` is the signed widening — step 4).

The op of a call is ``args[tool.consent_op_key]`` when the tool declares
``consent_op_key`` (the git tool declares ``"op"``), else ``"*"``.  Grants are
per (tool, op): approving ``commit`` never approves ``push``.

Durations for an approval (design/scope-consent.md D2):

    once          this call only
    conversation  keyed on conversation id; a fork starts cold
    project       every conversation of the project, until revoked

Both standing durations persist in ``<root>/.ziya/consent-grants.json``
(``app/utils/consent_grants.py``).  For a write outside the policy the human
also picks a *path scope* from the ladder the gate offers on
``consent_opened`` (the file, an ancestor directory, the whole project); the
rule sentence shown for that choice is the one stored on the grant.  When the
call creates files, a directory or project rung also offers a *verb*: keep
the approval for creating new files only (the default) or for any write (D5).

Every function here is defensive: a failure inside the gate must degrade to
"no gate" (the pre-existing behaviour), never to a stuck turn.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Set, Tuple

from .consent_ledger import (
    ConsentCancelled,
    ConsentLedger,
    FileConsentStore,
    conversation_request_id,
)

logger = logging.getLogger(__name__)

MODE_OFF = "off"
MODE_ASK = "ask"
MODE_ALWAYS = "always"
_MODES = (MODE_OFF, MODE_ASK, MODE_ALWAYS)

SCOPE_ONCE = "once"
SCOPE_CONVERSATION = "conversation"
SCOPE_PROJECT = "project"
SCOPES = (SCOPE_ONCE, SCOPE_CONVERSATION, SCOPE_PROJECT)

# An unanswered chat consent expires as a reject after this long, so a held
# turn ends deterministically (design §Open: proposed 24 h).
DEFAULT_TTL_MS = 24 * 3600 * 1000

# The terminal item the gate generator yields; the caller consumes it rather
# than forwarding it to the client.
DECISION_EVENT = "_consent_decision"

# Relay hold reason prefix; one hold per request so overlapping asks compose.
_HOLD_PREFIX = "consent:"


# ── mode resolution ───────────────────────────────────────────────────────

def _consent_config() -> Dict[str, Any]:
    try:
        from app.mcp.permissions import get_permissions_manager
        perms = get_permissions_manager().get_permissions() or {}
        cfg = perms.get("consent") or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"consent config unavailable: {exc}")
        return {}


def consent_mode(tool_name: str, op: str, tool_instance: Any = None) -> str:
    """Resolve the consent mode for one (tool, op).  Never raises."""
    tools = (_consent_config().get("tools") or {})
    entry = tools.get(tool_name)
    if isinstance(entry, dict):
        ops = entry.get("ops") or {}
        mode = ops.get(op) if isinstance(ops, dict) else None
        if mode in _MODES:
            return mode
        mode = entry.get("default")
        if mode in _MODES:
            return mode
    elif isinstance(entry, str) and entry in _MODES:
        return entry
    return declared_mode(tool_instance, op)


def declared_mode(tool_instance: Any, op: str) -> str:
    """The mode a tool declares for itself, ignoring configuration.

    ``consent_op_defaults`` (``{op: mode}``) wins over ``consent_default`` so
    a tool can exempt its read-only ops — the git tool's ``status`` must
    not prompt.  This is also the FAIL-CLOSED fallback when configuration
    cannot be read: a tool that declares ``ask`` stays ``ask``.  Never raises.
    """
    try:
        per_op = getattr(tool_instance, "consent_op_defaults", None)
        if isinstance(per_op, dict) and per_op.get(op) in _MODES:
            return per_op[op]
        declared = getattr(tool_instance, "consent_default", None)
        if declared in _MODES:
            return declared
    except Exception:  # noqa: BLE001
        pass
    return MODE_OFF


def human_only_ops(tool_instance: Any) -> Set[str]:
    """Ops a tool requires a human to approve on EVERY call.

    A tool declares ``consent_human_only_ops = ("op", ...)``.  For those ops
    no configuration (permissions.json ``always``) and no standing grant
    skips the prompt, and the panel offers only
    ``once``.  The git tool uses it for history rewriting (``commit_amend``,
    ``push_force``).  An autonomous project skips the prompt only for a call
    the tool itself waives from its preflight (``human_only_waived``).
    Never raises.
    """
    try:
        ops = getattr(tool_instance, "consent_human_only_ops", None)
        if isinstance(ops, (list, tuple, set, frozenset)):
            return {o for o in ops if isinstance(o, str) and o}
    except Exception:  # noqa: BLE001
        pass
    return set()


def human_only_waived(tool_instance: Any, op: str, preflight: Any) -> bool:
    """Whether the tool says THIS call of a human-only op needs no human.

    A tool declares ``consent_human_only_waived(op, preflight) -> bool``; the
    gate asks it only when the project runs the tool in autonomous mode.
    The git tool waives an amend whose replaced commit is on no remote
    branch.  Only a literal True from a real plan waives: no hook, no
    preflight, a hook that raises or any other value all mean "ask".
    """
    hook = getattr(tool_instance, "consent_human_only_waived", None)
    if not callable(hook) or not isinstance(preflight, dict):
        return False
    try:
        return hook(op, preflight) is True
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"consent_human_only_waived failed: {exc}")
        return False


def set_consent_mode(tool_name: str, mode: str, op: Optional[str] = None) -> None:
    """Persist a consent mode for a tool (or one op of it) in permissions.json.

    Widening to ``always`` is the signed step (step 4); this function is the
    unsigned write used for ``off``/``ask`` and by the signed path once it has
    verified the approval.  Callers are responsible for that gate.
    """
    if mode not in _MODES:
        raise ValueError(f"mode must be one of {_MODES}, got {mode!r}")
    from app.mcp.permissions import get_permissions_manager
    mgr = get_permissions_manager()
    perms = mgr.get_permissions() or {}
    consent = perms.setdefault("consent", {})
    tools = consent.setdefault("tools", {})
    entry = tools.get(tool_name)
    if not isinstance(entry, dict):
        entry = {"default": entry} if isinstance(entry, str) else {}
        tools[tool_name] = entry
    if op:
        entry.setdefault("ops", {})[op] = mode
    else:
        entry["default"] = mode
    mgr.save_permissions(perms)


def op_for_call(tool_instance: Any, args: Dict[str, Any],
                conversation_id: Optional[str] = None) -> str:
    """The consent op for one call.

    A tool whose op depends on state rather than on one argument (e.g.
    memory_delete: "did THIS conversation save the memory?") declares
    ``consent_op_for(args, conversation_id) -> str``.  It wins over
    ``consent_op_key``.  A hook that raises yields "*", which resolves to
    the tool's declared default, so a broken hook fails to that default
    rather than to an exempt op.  Callers without a conversation pass
    None; the hook must treat that as the least-trusted case.
    """
    hook = getattr(tool_instance, "consent_op_for", None)
    if callable(hook):
        try:
            op = hook(dict(args or {}), conversation_id)
            return str(op) if op not in (None, "") else "*"
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"consent_op_for failed: {exc}")
            return "*"
    key = getattr(tool_instance, "consent_op_key", None)
    if key and isinstance(args, dict):
        val = args.get(key)
        if val not in (None, ""):
            return str(val)
    return "*"


# ── standing grants ───────────────────────────────────────────────────────

# Standing grants live in app/utils/consent_grants.py (persistent, prefix
# matching).  ``GrantCache`` stays as the name callers and tests know.
from .consent_grants import GrantStore as GrantCache  # noqa: E402

_grants = GrantCache()


def grants() -> GrantCache:
    return _grants


def _log_stored(request_id: str, made: List[Any]) -> None:
    """One log line per standing grant an approval leaves.  The consent
    record is pruned a day after it closes; this line and the grant's own
    origin fields are what later says where a grant came from."""
    for g in made:
        if g is not None:
            logger.info(f"consent: standing grant {g.id} stored from {request_id}: "
                        f"{g.tool} {g.kind or g.op or ''} level={g.level}")


# ── ledger access ─────────────────────────────────────────────────────────

def _consents_dir() -> Path:
    from app.utils.paths import get_ziya_home
    return Path(get_ziya_home()) / "consents"


_ledger: Optional[ConsentLedger] = None


def ledger() -> ConsentLedger:
    """The process-wide chat-consent ledger (``conv:*`` records)."""
    global _ledger
    if _ledger is None:
        _ledger = ConsentLedger(FileConsentStore(_consents_dir()))
    return _ledger


# Set by reset_for_tests: the project root the gate falls back to when a
# call carries none.  Grants persist under <root>/.ziya, so a test that ran
# the gate without a root used to write into the repo's own .ziya.
_test_root: Optional[str] = None


def reset_for_tests(base_dir: Optional[Path] = None) -> None:
    global _ledger, _test_root
    _ledger = ConsentLedger(FileConsentStore(base_dir)) if base_dir else None
    _grants.reset()
    if base_dir:
        root = Path(base_dir) / "project"
        root.mkdir(parents=True, exist_ok=True)
        _test_root = str(root)
    else:
        _test_root = None


# ── preflight ─────────────────────────────────────────────────────────────

async def _preflight(
    tool_instance: Any, args: Dict[str, Any], project_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Tool-declared ``preflight(**args) -> dict`` (sync or async), or None."""
    fn = getattr(tool_instance, "preflight", None)
    if not callable(fn):
        return None
    try:
        kw = dict(args or {})
        # The gate runs before the executor injects ``_workspace_path``, so
        # hand the preflight the SAME root the execution will use.  It rides
        # the preflight call only, never the payload args the panel shows.
        if project_root:
            kw.setdefault("_workspace_path", project_root)
        out = fn(**kw)
        if hasattr(out, "__await__"):
            out = await out
        return out if isinstance(out, dict) else {"value": out}
    except Exception as exc:  # noqa: BLE001 — preflight is advisory
        return {"error": str(exc)[:300]}


def _unwrap(tool: Any) -> Any:
    return getattr(tool, "tool_instance", tool)


def fails_closed(tool: Any, args: Dict[str, Any]) -> bool:
    """True when a gate malfunction must REFUSE this call rather than dispatch.

    The executor degrades a broken gate to "ungated" so an ordinary tool is
    never stuck behind a consent bug.  That is wrong for a tool that declares
    ``ask`` for this op: unattended execution is exactly what it opted out
    of.  Configuration is deliberately not consulted — it may be what broke.
    Never raises; an unreadable tool is treated as not declaring ``ask``.
    """
    try:
        inst = _unwrap(tool)
        return declared_mode(inst, op_for_call(inst, args or {})) == MODE_ASK
    except Exception:  # noqa: BLE001
        return False


# ── the gate ──────────────────────────────────────────────────────────────

ANSWERED_BY_PREFLIGHT = "preflight"
ANSWERED_BY_POLICY = "write policy"
# A parked request approved because a grant made elsewhere came to cover it.
ANSWERED_BY_GRANT = "standing grant"
_DETAIL_CAP = 2000
_ARG_DISPLAY_CAP = 4000


def _wants_scope_preflight(inst: Any) -> bool:
    """A tool whose writes can fall outside the write policy declares
    ``scope_preflight = True`` so its preflight runs even when consent is off."""
    try:
        return getattr(inst, "scope_preflight", False) is True
    except Exception:  # noqa: BLE001
        return False


def _is_refusal(preflight: Any) -> bool:
    # ``error: True`` is the tool's own refusal.  A preflight that RAISED
    # comes back as ``{"error": "<text>"}`` and stays advisory.
    return isinstance(preflight, dict) and preflight.get("error") is True


def _outside_policy(preflight: Any) -> list:
    if not isinstance(preflight, dict):
        return []
    from app.utils.write_grants import outside_entries
    return outside_entries(preflight.get("outside_policy") or [])


def _grant_root(project_root: Optional[str]) -> Optional[str]:
    if project_root:
        return project_root
    if _test_root:
        return _test_root
    try:
        from app.context import get_project_root
        return get_project_root()
    except Exception:  # noqa: BLE001
        return None


EDIT_MAX_CHARS = 20000


def editable_args(tool_instance: Any, op: str) -> List[str]:
    """Argument names the human may rewrite in the approval panel for this op.

    A tool declares ``consent_editable_args = {op: (arg, ...)}``.  The value
    the human approves then replaces the model's (git ``commit`` /
    ``stash_push`` message).  Only string arguments that do not change WHAT
    the call touches belong here: the preflight shown is not recomputed.
    Never raises; anything malformed means nothing is editable.
    """
    try:
        per_op = getattr(tool_instance, "consent_editable_args", None)
        if not isinstance(per_op, dict):
            return []
        keys = per_op.get(op) or ()
        return [k for k in keys if isinstance(k, str) and k]
    except Exception:  # noqa: BLE001
        return []


def sanitize_edits(edits: Any, allowed: List[str]) -> Dict[str, str]:
    """The subset of ``edits`` the gate will apply: allowed keys, string
    values, within EDIT_MAX_CHARS.  Anything else is dropped (the API has
    already refused it with a 422; this is the second line)."""
    if not isinstance(edits, dict) or not allowed:
        return {}
    return {k: v for k, v in edits.items()
            if k in allowed and isinstance(v, str) and len(v) <= EDIT_MAX_CHARS}


def _display_args(args: Dict[str, Any]) -> Dict[str, Any]:
    """Args for the panel and the ledger file: long strings (file_write
    content) are truncated.  Execution always uses the real args."""
    out: Dict[str, Any] = {}
    for k, v in (args or {}).items():
        if isinstance(v, str) and len(v) > _ARG_DISPLAY_CAP:
            v = v[:_ARG_DISPLAY_CAP] + f"… ({len(v) - _ARG_DISPLAY_CAP} more characters)"
        out[k] = v
    return out


def _not_run_text(label: str, reason: str, detail: Any) -> str:
    text = f"`{label}` was not run: {reason or 'the call cannot run'}."
    if isinstance(detail, dict):
        extra = {k: v for k, v in detail.items() if k not in ("error", "op", "message")}
        if extra:
            import json
            blob = json.dumps(extra, default=str)
            text += " Details: " + (blob if len(blob) <= _DETAIL_CAP else blob[:_DETAIL_CAP] + "…")
    return text + " Fix the arguments and call again, or ask the user how to proceed."


def refusal_text(tool_name: str, op: str, answer: Dict[str, Any]) -> str:
    who = (answer.get("answered_by") or "the user").strip() or "the user"
    reason = (answer.get("answer") or "").strip()
    label = f"{tool_name}" + (f" {op}" if op and op != "*" else "")
    if who in (ANSWERED_BY_PREFLIGHT, ANSWERED_BY_POLICY):
        # Nobody declined anything: the call could not run as asked.
        return _not_run_text(label, reason, answer.get("detail"))
    text = f"Tool call refused: {who} declined to allow `{label}`."
    if reason:
        text += f" Reason: {reason}"
    text += " Do not retry this call; ask the user how to proceed or choose a different approach."
    return text


async def consent_gate(
    *,
    tool_name: str,
    tool_id: str,
    args: Dict[str, Any],
    conversation_id: Optional[str],
    tool: Any = None,
    cancel_requested: Optional[Callable[[], bool]] = None,
    ttl_ms: int = DEFAULT_TTL_MS,
    project_root: Optional[str] = None,
    headless: bool = False,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Yield stream events, ending with a ``DECISION_EVENT``.

    The decision event is ``{"type": DECISION_EVENT, "approved": bool,
    "answer": {...} | None, "asked": bool}``.  ``asked`` is False when the
    gate did not need to consult anyone (mode off/always, or a standing
    grant), so callers can tell "approved silently" from "approved by hand".

    ``headless``: the turn has a conversation but nobody who can answer a
    request made under it -- a background turn (app/utils/background_turn.py)
    whose stream the client drains and discards.  A call that would ask is
    refused instead of parked: parked, it waits ``ttl_ms`` (24 h) behind SSE
    keepalives, which is the handoff drawer's spinner never returning.
    Standing grants still apply.
    """
    inst = _unwrap(tool)
    op = op_for_call(inst, args, conversation_id)

    # Per-project mode (app/utils/project_tool_modes.py) is the most specific
    # layer and wins over permissions.json.  ``disabled`` refuses outright —
    # the loader should not have advertised the tool, so reaching here means
    # a stale tool list or a direct call.
    project_mode = None
    try:
        from app.utils.project_tool_modes import mode_for as _project_mode_for
        project_mode = _project_mode_for(tool_name, project_root)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"project tool mode unavailable for {tool_name}: {exc}")
    if project_mode == "disabled":
        answer = {"decision": "reject", "answer": "this tool is disabled for this project",
                  "answered_by": "project settings", "scope": SCOPE_ONCE}
        yield {"type": DECISION_EVENT, "approved": False, "answer": answer, "asked": False}
        return

    try:
        if project_mode == "autonomous":
            mode = MODE_ALWAYS
        elif project_mode == "gated":
            # Gate every op the tool considers mutating; its read-only ops
            # (declared ``off``, e.g. git ``status``) still run unprompted.
            mode = MODE_OFF if declared_mode(inst, op) == MODE_OFF else MODE_ASK
        else:
            mode = consent_mode(tool_name, op, inst)
    except Exception as exc:  # noqa: BLE001
        # Fail closed to what the tool declares: a config read error must not
        # turn an ``ask`` tool into an unattended one.
        mode = declared_mode(inst, op)
        logger.warning(f"consent mode lookup failed for {tool_name}; using declared {mode!r}: {exc}")

    human_only = op in human_only_ops(inst)
    if human_only:
        mode = MODE_ASK
    root = _grant_root(project_root)
    needs_ask = mode == MODE_ASK and (
        human_only or not _grants.covers(tool_name, op, conversation_id, root))
    preflight: Optional[Dict[str, Any]] = None
    if needs_ask or _wants_scope_preflight(inst):
        preflight = await _preflight(inst, args, project_root)
    if (human_only and project_mode == "autonomous" and not _is_refusal(preflight)
            and human_only_waived(inst, op, preflight)):
        # The tool's own plan says this call is not the case the human-only
        # rule exists for; the autonomous project then covers it like any
        # other op.  Out-of-policy paths below still ask.
        logger.info(f"consent: {tool_name} {op} waived by the tool under autonomous mode")
        human_only = False
        needs_ask = False

    # Part B (design/scope-consent.md): a plan that already knows the call
    # cannot succeed is returned to the model, not put in front of a human.
    if _is_refusal(preflight):
        answer = {"decision": "reject", "answered_by": ANSWERED_BY_PREFLIGHT,
                  "answer": str(preflight.get("message") or "the call cannot run"),
                  "scope": SCOPE_ONCE, "detail": preflight}
        yield {"type": DECISION_EVENT, "approved": False, "answer": answer, "asked": False}
        return

    # A call that writes outside the write policy asks unless a standing
    # grant (conversation / project) for this tool covers every path: the
    # exact file, an ancestor directory, or the whole project, as approved.
    # No consent mode, (tool, op) grant or autonomous project skips it,
    # because approving the paths is the widening.  A remembered approval
    # still yields only a per-call grant for exactly these paths.
    outside = _outside_policy(preflight)
    if not outside and not needs_ask:
        yield {"type": DECISION_EVENT, "approved": True, "answer": None, "asked": False}
        return
    if outside and not needs_ask:
        out_paths = [o["path"] for o in outside]
        if _grants.covers_paths(tool_name, conversation_id, root, out_paths,
                                actions={o["path"]: o.get("action") for o in outside}):
            yield {"type": DECISION_EVENT, "approved": True, "answer": None, "asked": False,
                   "write_grant": {"root": root, "paths": out_paths},
                   "remembered_paths": True}
            return

    if not conversation_id or headless:
        # No conversation → nowhere for an answer to arrive (no relay, no
        # panel).  Refuse rather than hang: an ``ask``-mode tool with no human
        # reachable is by definition not approved.  A headless turn has a
        # conversation but no surface that renders its request (see the
        # docstring), so it is refused the same way.
        if outside:
            answer = {"decision": "reject", "answered_by": ANSWERED_BY_POLICY, "scope": SCOPE_ONCE,
                      "answer": ("these paths are outside the write policy and there is no "
                                 "conversation to ask for approval: "
                                 + ", ".join(o["path"] for o in outside[:20])),
                      "detail": {"outside_policy": outside}}
        else:
            answer = {"decision": "reject", "answer": "no interactive conversation to ask",
                      "answered_by": "system", "scope": SCOPE_ONCE}
        yield {"type": DECISION_EVENT, "approved": False, "answer": answer, "asked": False}
        return

    request_id = conversation_request_id(conversation_id, tool_id)
    payload = {
        "kind": "tool_call",
        "tool": tool_name,
        "op": op,
        "args": _display_args(args),
        "preflight": preflight,
        "tool_id": tool_id,
    }
    from app.utils import consent_grants as _cg
    ladder: list = []
    if outside:
        payload["outside_policy"] = outside
        out_paths = [o["path"] for o in outside]
        # D1/D3: the rungs the human may approve at, each with the rule it
        # would store, and the rung this conversation last chose for this
        # tool when it still contains these paths.
        # D5: when every path is a create, the wide rungs also offer "new
        # files only", ahead of the general write.
        ladder = _cg.ladder_with_rules(_cg.scope_ladder(root, out_paths), tool_name,
                                       [o.get("action") for o in outside])
        payload["scope_ladder"] = ladder
        suggested = _grants.suggested_rung(conversation_id, tool_name, root, out_paths)
        if suggested is not None:
            payload["suggested_scope"] = suggested
    if needs_ask and not human_only:
        payload["op_rules"] = {
            lvl: _cg.rule_sentence(tool_name, lvl, None, None, op) for lvl in _cg.LEVELS}
    editable = editable_args(inst, op)
    if editable:
        payload["editable"] = editable
    led = ledger()
    rec = led.open(request_id, payload, owner_id=conversation_id, ttl_ms=ttl_ms)
    hold_reason = _HOLD_PREFIX + request_id
    held = False
    try:
        from app.agents import chat_turn_relay as _relay
        held = await _relay.hold(conversation_id, hold_reason)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"relay hold unavailable: {exc}")

    yield {
        "type": "consent_opened",
        "request_id": request_id,
        "conversation_id": conversation_id,
        "tool_id": tool_id,
        "payload": payload,
        "scopes": [SCOPE_ONCE] if human_only else list(SCOPES),
        "opened_at": rec.opened_at,
        "ttl_ms": ttl_ms,
        "at": time.time(),
    }

    # A request parked here is released when a standing grant approved
    # somewhere else (another call of this turn, another conversation of the
    # project) comes to cover everything it asked for, so the human does not
    # have to find and answer each waiting panel.  Checked on the ledger's
    # poll; ``count=False`` so waiting records no use of a grant.
    def _covered_now(count: bool = False) -> bool:
        if human_only:
            return False
        try:
            if outside and not _grants.covers_paths(
                    tool_name, conversation_id, root, [o["path"] for o in outside],
                    actions={o["path"]: o.get("action") for o in outside}, count=count):
                return False
            if needs_ask and not _grants.covers(tool_name, op, conversation_id, root, count=count):
                return False
            return True
        except Exception as exc:  # noqa: BLE001 -- a failed re-check keeps waiting
            logger.debug(f"standing-grant re-check failed for {request_id}: {exc}")
            return False

    released = False

    def _stop_waiting() -> bool:
        nonlocal released
        if cancel_requested is not None and cancel_requested():
            return True
        if _covered_now():
            released = True
            return True
        return False

    answer: Optional[Dict[str, Any]] = None
    try:
        answer = await led.await_answer(request_id, _stop_waiting)
    except ConsentCancelled:
        answer = {"decision": "reject", "answer": "cancelled", "answered_by": "system",
                  "scope": SCOPE_ONCE}
        if released:
            # Settle the record so every window drops the panel.  First
            # answer wins: a human answer that landed meanwhile is kept.
            auto = {"decision": "approve", "scope": SCOPE_ONCE,
                    "answered_by": ANSWERED_BY_GRANT,
                    "answer": "covered by a standing grant approved elsewhere"}
            try:
                settled = led.record_answer(
                    request_id, "approve", scope=SCOPE_ONCE,
                    answer=auto["answer"], answered_by=ANSWERED_BY_GRANT)
                answer = dict(settled.answer) if settled is not None and settled.answer else auto
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"could not settle released consent {request_id}: {exc}")
                answer = auto
            if answer.get("answered_by") == ANSWERED_BY_GRANT:
                _covered_now(count=True)
                logger.info(f"consent: {request_id} released by a standing grant")
    finally:
        try:
            led.close(request_id)
        except Exception:  # noqa: BLE001
            pass
        if held:
            try:
                await _relay.release(conversation_id, hold_reason)
            except Exception:  # noqa: BLE001
                pass

    decision = str(answer.get("decision") or "reject").lower()
    scope = str(answer.get("scope") or SCOPE_ONCE)
    if human_only:
        # Nothing standing is recorded for these ops, whatever the client
        # sent: the next call asks again.
        scope = SCOPE_ONCE
    if scope not in SCOPES:
        scope = SCOPE_ONCE
    approved = decision == "approve"
    rule = ""
    # Stored on every grant this answer leaves, so the grants table can
    # say which approval a rule came from.
    origin = {"conversation_id": conversation_id, "tool_call_id": tool_id,
              "answered_by": answer.get("answered_by") or ""}
    if approved and needs_ask:
        # A standing duration covers the (tool, op) from now on.  Only an
        # ``ask`` tool records this: a policy-only ask (file_write) has no
        # (tool, op) consent to remember.
        rule = _cg.rule_sentence(tool_name, scope, None, None, op)
        _log_stored(request_id, [_grants.remember(
            scope, tool_name, op, conversation_id, root, rule, origin=origin)])
    write_grant = None
    verb: Optional[str] = None
    if approved and outside:
        # The grant handed to the executor is for THIS call and exactly
        # these paths.  What is remembered is the rung the human chose,
        # checked against the ladder that was offered.
        write_grant = {"root": root, "paths": [o["path"] for o in outside]}
        rung = _cg.rung_for(ladder, answer.get("path_scope"))
        rung_path = rung.get("path") if rung is not None else None
        _grants.note_rung(conversation_id, tool_name, root, rung_path)
        files = ladder[0]["paths"] if ladder and rung is None else None
        # D5: the verb is checked against what that rung offered, like the
        # rung itself; anything else is the rung's narrowest.
        verb = _cg.verb_for(rung, answer.get("verb"))
        action = _cg.action_of(verb)
        rule = _cg.rule_sentence(tool_name, scope, rung, files, action=action)
        _log_stored(request_id, _grants.remember_paths(
            scope, tool_name, conversation_id, write_grant["root"], write_grant["paths"],
            rung=rung_path, rule=rule, origin={**origin, "paths": write_grant["paths"]},
            action=action))
    # Edits apply to THIS call only; a standing grant never carries them.
    arg_edits = sanitize_edits(answer.get("edits"), editable) if approved else {}

    yield {
        "type": "consent_answered",
        "request_id": request_id,
        "conversation_id": conversation_id,
        "tool_id": tool_id,
        "decision": decision,
        "scope": scope,
        "answered_by": answer.get("answered_by") or "",
        "answer": answer.get("answer") or "",
        # The rule now standing, verbatim as the panel showed it ("" when
        # nothing was remembered).
        "rule": rule if approved else "",
        "path_scope": answer.get("path_scope") if approved else None,
        # What the grant is kept for ("create" | "write"); None when the
        # rung offered no choice.
        "verb": verb if approved else None,
        "write_grant_paths": list(write_grant["paths"]) if write_grant else [],
        "edited_args": sorted(arg_edits),
        "at": time.time(),
    }
    yield {"type": DECISION_EVENT, "approved": approved, "answer": answer, "asked": True,
           "write_grant": write_grant, "arg_edits": arg_edits or None}
