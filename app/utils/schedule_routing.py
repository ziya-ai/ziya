"""Run a scheduled card on the cheapest provider a live server is using.

Motivating night (2026-12-25): two servers shared ``~/.ziya``, one set to
Bedrock and one to Google.  The scheduler lock happened to be on the Google
one at 01:00, so a card that names only model sizes (``large``, ``medium``)
ran on Gemini, at a cost the Bedrock server would not have incurred.  Which
provider an unpinned card ran on depended on which server held a lock.

Two parts:

* **Presence.**  Every server's scheduler loop (holder or observer) writes
  ``<ziya home>/servers/<host>-<pid>.json`` with its endpoint and a
  heartbeat.  A provider is a candidate only while a server using it is
  alive (heartbeat within ``LIVE_S``), so a key that merely sits in the
  environment never attracts nightly runs.
* **Choice.**  At fire time, a card whose tree names no provider or exact
  model (``model_endpoint``, ``model_name``, ``model_id_override`` on any
  block, the schedule, the card or the deck) is priced on each candidate:
  every task's model on that endpoint (its tier, or the endpoint's default
  model) at a reference usage profile, through the active rate plan.  The
  cheapest priced candidate this server holds credentials for wins.  An
  endpoint any task cannot be priced on is never chosen; with none priced
  the firing server's own endpoint is used, as before.

The choice reaches the run through ``routing()``, a context variable set
around ``start_run``: the run's task copies it, ``task_executor`` reads it
for a task with no model pin of its own, and
``credential_preflight.current_endpoint`` reads it so the launch and lane
checks test the endpoint the run will use.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import socket
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional

from app.utils.logging_utils import logger

LIVE_S = 90.0
_PIN_FIELDS = ("model_endpoint", "model_name", "model_id_override")

# Token mix of one task call, from run 12787dc2 (583M cache reads, 15.8M
# input, 1.04M output over 1,910 calls).  Only the ratio matters: every
# candidate is priced on the same profile.
REFERENCE_DIMS = {"input": 8_300, "cache_read": 305_000, "output": 550}

_routed: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "schedule_routed_endpoint", default=None)


# -- presence ----------------------------------------------------------------------

def _presence_dir() -> Path:
    from app.utils.paths import get_ziya_home
    return get_ziya_home() / "servers"


def _own_file() -> Path:
    return _presence_dir() / f"{socket.gethostname()}-{os.getpid()}.json"


def own_endpoint() -> Optional[str]:
    try:
        from app.agents.models import ModelManager
        ep = (ModelManager.get_state() or {}).get("endpoint")
        if ep:
            return str(ep)
    except Exception:  # noqa: BLE001 -- no model state (tests, CLI)
        pass
    return os.environ.get("ZIYA_ENDPOINT") or None


def write_presence() -> None:
    """Record this server's endpoint with a fresh heartbeat.  Never raises."""
    try:
        path = _own_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"pid": os.getpid(), "host": socket.gethostname(),
               "port": os.environ.get("ZIYA_PORT"), "endpoint": own_endpoint(),
               "model": os.environ.get("ZIYA_MODEL"), "heartbeat_ms": int(time.time() * 1000)}
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"schedule_routing: presence not written: {e}")


def remove_presence() -> None:
    try:
        _own_file().unlink(missing_ok=True)
    except OSError:
        pass


def live_servers(now_ms: Optional[int] = None) -> List[Dict[str, Any]]:
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    out = []
    try:
        files = list(_presence_dir().glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("endpoint") and \
                now_ms - int(rec.get("heartbeat_ms") or 0) <= LIVE_S * 1000:
            out.append(rec)
    return out


# -- routing -----------------------------------------------------------------------

def routed_endpoint() -> Optional[str]:
    return _routed.get()


@contextlib.contextmanager
def routing(endpoint: Optional[str]) -> Iterator[None]:
    """Route work started inside the block (a run's task copies it) to
    ``endpoint``; None routes nothing."""
    token = _routed.set(endpoint)
    try:
        yield
    finally:
        _routed.reset(token)


def default_model(endpoint: str) -> Optional[str]:
    from app.config.models_config import DEFAULT_MODELS
    return DEFAULT_MODELS.get(endpoint)


# -- choice ------------------------------------------------------------------------

def _walk(block: Any) -> Iterator[Any]:
    if block is None:
        return
    yield block
    for child in getattr(block, "body", None) or []:
        yield from _walk(child)


def pins_model(root: Any, extra_scopes: Iterable[Any] = ()) -> bool:
    """Whether the tree, or a scope above it, names a provider or exact model."""
    scopes = [getattr(b, "scope", None) for b in _walk(root)] + list(extra_scopes)
    return any(getattr(s, f, None) for s in scopes if s is not None for f in _PIN_FIELDS)


def task_tiers(root: Any, inherited: Optional[str] = None) -> List[Optional[str]]:
    """The model tier of each task in the tree (None: the endpoint's default
    model), with a tier set on an enclosing block inherited."""
    if root is None:
        return []
    tier = getattr(getattr(root, "scope", None), "model_tier", None) or inherited
    out: List[Optional[str]] = [tier] if getattr(root, "block_type", None) == "task" else []
    for child in getattr(root, "body", None) or []:
        out += task_tiers(child, tier)
    return out


def _model_id(endpoint: str, model_name: str) -> Optional[str]:
    from app.config.models_config import MODEL_CONFIGS
    mid = (MODEL_CONFIGS.get(endpoint, {}).get(model_name) or {}).get("model_id")
    if isinstance(mid, dict):
        mid = mid.get("global") or mid.get("us") or next(iter(mid.values()), None)
    return mid if isinstance(mid, str) else None


def price_model(endpoint: str, model_name: Optional[str]) -> Optional[float]:
    """Effective cost of one reference call on ``model_name``; None when it
    cannot be priced completely."""
    if not model_name:
        return None
    mid = _model_id(endpoint, model_name)
    if not mid:
        return None
    from app.config.pricing import get_catalog
    from app.cost.pricer import price_record
    from app.cost.rate_plans import resolve_active_plan
    catalog = get_catalog()
    rec = SimpleNamespace(id="ref", ts=time.time(), provider=endpoint, model_id=mid,
                          region=None, tier="standard", dims=dict(REFERENCE_DIMS))
    line = price_record(rec, catalog, resolve_active_plan(catalog))
    if line.effective_cost is None or line.is_partial:
        return None
    return float(line.effective_cost)


def price_tree(endpoint: str, tiers: List[Optional[str]],
               pricer: Optional[Callable[[str, Optional[str]], Optional[float]]] = None
               ) -> Optional[float]:
    from app.config.models_config import resolve_tier_model
    pricer = pricer or price_model
    total = 0.0
    for tier in tiers or [None]:
        model = resolve_tier_model(endpoint, tier) if tier else default_model(endpoint)
        cost = pricer(endpoint, model)
        if cost is None:
            return None
        total += cost
    return total


def _has_credentials(endpoint: str) -> bool:
    from app.utils.credential_preflight import check_endpoint
    return check_endpoint(endpoint)[0]


def choose_endpoint(root: Any, *, own: Optional[str], candidates: Iterable[str],
                    extra_scopes: Iterable[Any] = (),
                    pricer: Optional[Callable[[str, Optional[str]], Optional[float]]] = None,
                    has_credentials: Optional[Callable[[str], bool]] = None
                    ) -> Dict[str, Any]:
    """``{endpoint, reason, costs}``: the endpoint to run ``root`` on.
    Blocking (a credential check may make a network call)."""
    has_credentials = has_credentials or _has_credentials
    if pins_model(root, extra_scopes):
        return {"endpoint": own, "reason": "pinned", "costs": {}}
    tiers = task_tiers(root)
    costs: Dict[str, Optional[float]] = {}
    skipped: Dict[str, str] = {}
    for ep in sorted({c for c in candidates if c} | ({own} if own else set())):
        if ep != own and not has_credentials(ep):
            skipped[ep] = "no credentials on this server"
            continue
        try:
            costs[ep] = price_tree(ep, tiers, pricer)
        except Exception as e:  # noqa: BLE001 -- an unpriceable endpoint is not chosen
            logger.debug(f"schedule_routing: pricing {ep} failed: {e}")
            costs[ep] = None
    priced = {ep: c for ep, c in costs.items() if c is not None}
    out: Dict[str, Any] = {"costs": costs, "tiers": tiers}
    if skipped:
        out["skipped"] = skipped
    if not priced:
        return {**out, "endpoint": own, "reason": "unpriced"}
    best = min(priced, key=lambda ep: (priced[ep], ep != own, ep))
    return {**out, "endpoint": best, "reason": "cheapest"}
