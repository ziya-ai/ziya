"""
Credential preflight for unattended work, for every endpoint Ziya can run on.

A Task Card run, a scheduled fire or a parallel fan-out lane that starts
after the credential it needs has died does not fail fast: each lane runs
its first model call into the dead endpoint, the provider's retry ladder
spends minutes deciding it is hopeless, and the run ends with a record whose
only content is the error.  Run 5f83000a (2026-11-05) held three hours after
its credential expired.  A cheap check before the work starts turns that into
a HELD run that names the cause and can be resumed once the credential is
renewed.

What "cheap" means per endpoint:

``bedrock``
    the active ``AuthProvider``'s ``check_credentials`` (an STS round trip,
    seconds cold), so an enterprise auth plugin's notion of "valid" is the
    one consulted.  Slow enough that it runs off the event loop and is cached.
API-key endpoints (``anthropic``, ``openai``, ``zai``, ``meta``, …)
    the key is present in the environment (``provider_detection``'s registry
    of accepted variables).  Presence, not validity: a remote probe per lane
    would be a request to the very service being protected.  ``google`` also
    accepts application-default credentials.
``local``
    nothing to check: a local server has no credential.
anything else
    no check available; "cannot verify" is never "invalid".

Results are cached per endpoint for ``TTL_SECS`` so a 100-lane fan-out does
not make 100 STS calls, and ``invalidate`` is called when a lane observes an
authentication fault so the next lane re-checks instead of trusting a
minute-old OK.  ``ZIYA_SKIP_LAUNCH_PREFLIGHT=1`` disables every check (a
stubbed executor under test, a card doing only shell and file work, an
offline environment).  A failure of the check ITSELF never blocks.

One check of an endpoint is out at a time.  Callers on an event loop
(``check_endpoint_async``, ``credential_failure_async``) await the check in
flight instead of each starting one, and the check runs on a two-thread pool
of its own (``ziya-cred-check``), not on the loop's default executor.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from app.utils.logging_utils import logger

TTL_SECS = 60.0
SKIP_ENV = "ZIYA_SKIP_LAUNCH_PREFLIGHT"
#: Endpoints whose model calls need no credential.
NO_CREDENTIAL_ENDPOINTS = frozenset({"local"})

_lock = threading.Lock()
_cache: Dict[str, Tuple[bool, str, float]] = {}
# endpoint -> the lock a check of it runs under (check_endpoint and
# credential_failure share it, so one endpoint has one check out at a time).
_flights: Dict[str, threading.Lock] = {}
# endpoint -> (number of credential_failure probes finished, the last answer).
_probed: Dict[str, Tuple[int, Optional[str]]] = {}
# Checks asked for from an event loop run here, never on the loop's default
# executor.  A check builds a client, may run a credential process and makes
# a network call; on a dead network it does not return for a long time, and
# the default executor is what every asyncio.to_thread in the server shares.
_CHECK_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ziya-cred-check")
# key -> the check of that key in flight on an event loop (_shared).
_inflight: Dict[tuple, "asyncio.Future"] = {}

# The check's own request timing out, as botocore and urllib3 word it.  Such
# a check did not reach the service that judges the credential.
_CHECK_TIMED_OUT = re.compile(
    r"timeout on endpoint url|(?:read|connect|connection)\s+timed out"
    r"|connection to \S+ timed out", re.I)


def skipped() -> bool:
    return os.environ.get(SKIP_ENV, "").strip().lower() in ("1", "true", "yes")


def current_endpoint() -> Optional[str]:
    """The endpoint the next model call will use, or None when no model has
    been initialised and nothing names one.

    Deliberately NOT defaulted to bedrock: a process with no model state (a
    test, a tool-only card) would otherwise run an STS probe on every lane
    and hold the run on a credential it was never going to use.  Unknown
    endpoint means "cannot verify", and that never blocks.

    A scheduled run routed to another provider (app/utils/schedule_routing.py)
    is checked against that provider, not the server's.
    """
    try:
        from app.utils.schedule_routing import routed_endpoint
        routed = routed_endpoint()
        if routed:
            return routed
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.agents.models import ModelManager
        ep = (ModelManager.get_state() or {}).get("endpoint")
        if ep:
            return str(ep)
    except Exception:  # noqa: BLE001 -- state may not be initialised (tests, CLI)
        pass
    return os.environ.get("ZIYA_ENDPOINT") or None


def invalidate(endpoint: Optional[str] = None) -> None:
    """Drop the cached verdict so the next check runs for real.  Called when
    a lane observes an authentication fault."""
    with _lock:
        if endpoint is None:
            _cache.clear()
        else:
            _cache.pop(endpoint, None)


def _google_adc_present() -> bool:
    p = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if p and Path(p).is_file():
        return True
    return (Path.home() / ".config" / "gcloud" / "application_default_credentials.json").is_file()


def _bedrock_check() -> Tuple[bool, str, str]:
    """``(ok, provider message, help text)`` from the active auth provider.
    Blocking (an STS round trip).  ``provider message`` is the provider's
    own words, kept so a caller can tell a rejected credential from a
    check that never reached the identity provider."""
    from app.plugins import get_active_auth_provider
    provider = get_active_auth_provider()
    if provider is None:
        return True, "no auth provider; not verified", ""
    try:
        from app.agents.models import ModelManager
        state = ModelManager.get_state() or {}
    except Exception:  # noqa: BLE001
        state = {}
    ok, msg = provider.check_credentials(
        profile_name=state.get("aws_profile"), region=state.get("aws_region"))
    if ok:
        return True, msg or "credentials valid", ""
    # A refused role is not fixed by renewing anything: say what was
    # refused instead of the provider's renewal steps.
    from app.utils.infra_errors import authorization_denial, authorization_denied_message
    _denial = authorization_denial(msg)
    if _denial:
        return False, msg or "", authorization_denied_message(_denial, provider)
    # The provider's own guidance names the renewal step for THIS
    # environment (the community default says how to configure AWS
    # credentials; an enterprise plugin names its own login tool).
    help_text = provider.get_credential_help_message(msg) or msg
    return False, msg or "", help_text or "credentials are not valid"


def credential_failure(endpoint: Optional[str]) -> Optional[str]:
    """Help text when ``endpoint``'s credential is invalid NOW, else None.

    For the streaming executor's read-timeout path, which knows nothing
    about endpoints: a stream that times out while the session credential
    has expired (observed on Bedrock with an expired enterprise SSO session,
    2026-11-30) was retried five times, each retry logging a full urllib3
    traceback and nothing that named the cause.  The check is the launch
    preflight's, per endpoint, run uncached.  None when the credential is
    valid, when the check itself hit the network (that outage is what the
    timeout already reports; it is not an expired credential), when the
    endpoint needs no credential or has no check, when ``SKIP_ENV`` is set,
    or when the check cannot run.  Blocking for bedrock; a caller on an
    event loop uses :func:`credential_failure_async`.  Never raises.

    The answer is never taken from the TTL cache, but one probe of an
    endpoint is out at a time: a caller that waited for a probe takes that
    probe's answer, whatever it was.  The streams of a fan-out time out
    together, and each built its own client, ran its own credential process
    and made its own STS call (stall reports of 2026-12-20: all 22
    default-executor workers in here, twelve times in ten hours)."""
    if skipped() or not endpoint:
        return None
    with _lock:
        flight = _flights.setdefault(endpoint, threading.Lock())
        seen = _probed.get(endpoint, (0, None))[0]
    with flight:
        with _lock:
            count, answer = _probed.get(endpoint, (0, None))
        if count != seen:
            return answer                  # a probe finished while this caller waited
        answer = _probe_failure(endpoint)
        with _lock:
            _probed[endpoint] = (count + 1, answer)
        return answer


def _probe_failure(endpoint: str) -> Optional[str]:
    """One uncached probe for :func:`credential_failure`.  Never raises."""
    try:
        if endpoint == "bedrock":
            ok, raw, help_text = _bedrock_check()
        else:
            ok, help_text = _check_uncached(endpoint)
            raw = help_text
    except Exception as e:  # noqa: BLE001 -- "cannot verify" is not "invalid"
        logger.debug(f"credential probe after read timeout could not run for {endpoint!r}: {e}")
        return None
    now = time.monotonic()
    if ok:
        with _lock:
            _cache[endpoint] = (True, raw, now)
        return None
    from app.utils.infra_errors import is_network_failure_text
    if is_network_failure_text(raw) or _CHECK_TIMED_OUT.search(raw or ""):
        logger.debug(f"credential probe after read timeout hit the network, not verified: {raw}")
        return None
    with _lock:
        _cache[endpoint] = (False, help_text, now)
    return help_text


def _check_uncached(endpoint: str) -> Tuple[bool, str]:
    """The endpoint-specific check.  Blocking for bedrock; never raises."""
    if endpoint in NO_CREDENTIAL_ENDPOINTS:
        return True, "no credential required"
    if endpoint == "bedrock":
        ok, msg, help_text = _bedrock_check()
        return (True, msg) if ok else (False, help_text)
    from app.utils.provider_detection import credential_error, credential_keys_for, resolve_credential
    if not credential_keys_for(endpoint):
        return True, f"no credential check registered for endpoint {endpoint!r}"
    if resolve_credential(endpoint) is not None:
        return True, "credential present"
    if endpoint == "google" and _google_adc_present():
        return True, "application-default credentials present"
    return False, credential_error(endpoint)


def check_endpoint(endpoint: Optional[str] = None, *, ttl_s: float = TTL_SECS,
                   force: bool = False) -> Tuple[bool, str]:
    """``(ok, message)`` for ``endpoint`` (default: the current one).

    Blocking (bedrock does a network call); async callers use
    :func:`check_endpoint_async`.  ``ok`` is False only when the check ran
    and said so; a skipped, unavailable or crashed check is ``True``.
    """
    if skipped():
        return True, f"skipped ({SKIP_ENV})"
    ep = endpoint or current_endpoint()
    if not ep:
        return True, "no endpoint initialised; not verified"
    now = time.monotonic()
    if not force:
        with _lock:
            hit = _cache.get(ep)
        if hit is not None and now - hit[2] < ttl_s:
            return hit[0], hit[1]
    # One check per endpoint at a time.  The lanes of a fan-out start
    # together, all miss the cache, and each built its own client and made
    # its own STS call (stall report of 2026-12-18: seven at once, with the
    # event loop waiting for the GIL behind them).  A caller that waited
    # takes the result of the check that ran meanwhile.
    with _lock:
        flight = _flights.setdefault(ep, threading.Lock())
    with flight:
        with _lock:
            hit = _cache.get(ep)
        if hit is not None and hit[2] >= now:
            return hit[0], hit[1]
        try:
            ok, msg = _check_uncached(ep)
        except Exception as e:  # noqa: BLE001 -- "cannot verify" is not "invalid"
            logger.debug(f"credential preflight for {ep!r} could not run: {e}")
            ok, msg = True, f"not verified ({type(e).__name__})"
        with _lock:
            _cache[ep] = (ok, msg, time.monotonic())
    if not ok:
        logger.warning(f"🔑 credential preflight: {ep!r} failed: {msg.splitlines()[0] if msg else ''}")
    return ok, msg


async def check_endpoint_async(endpoint: Optional[str] = None, *,
                               ttl_s: float = TTL_SECS, force: bool = False) -> Tuple[bool, str]:
    """``check_endpoint`` off the event loop (the bedrock path blocks)."""
    if skipped():
        return True, f"skipped ({SKIP_ENV})"
    ep = endpoint or current_endpoint()
    if not ep:
        return True, "no endpoint initialised; not verified"
    if not force:
        with _lock:
            hit = _cache.get(ep)
        if hit is not None and time.monotonic() - hit[2] < ttl_s:
            return hit[0], hit[1]
    return await _shared(("check", ep, bool(force), ttl_s),
                         lambda: check_endpoint(ep, ttl_s=ttl_s, force=force))


async def credential_failure_async(endpoint: Optional[str]) -> Optional[str]:
    """:func:`credential_failure` for a caller on an event loop.

    Every caller that asks about ``endpoint`` while a probe of it is out
    awaits that one probe: N streams timing out together cost one thread and
    one check, and none of them holds a default-executor worker while it
    waits.  A call made after the probe has answered starts a new one.

    Whether there is anything to check (``SKIP_ENV``, no endpoint) is
    ``credential_failure``'s decision, as it was when callers reached it
    through ``asyncio.to_thread``."""
    return await _shared(("failure", endpoint), lambda: credential_failure(endpoint))


async def _shared(key: tuple, fn: Callable[[], Any]) -> Any:
    """Run blocking ``fn`` on the check pool, once for every caller on this
    loop that asks for ``key`` while it runs.  A cancelled caller leaves the
    check running for the others."""
    loop = asyncio.get_running_loop()
    with _lock:
        fut = _inflight.get(key)
        if fut is None or fut.done() or fut.get_loop() is not loop:
            # The caller's context, as asyncio.to_thread would carry it.
            fut = loop.run_in_executor(_CHECK_POOL, contextvars.copy_context().run, fn)
            _inflight[key] = fut
            fut.add_done_callback(functools.partial(_flight_done, key))
    return await asyncio.shield(fut)


def _flight_done(key: tuple, fut: "asyncio.Future") -> None:
    # Retrieved here, so a check whose callers were all cancelled is not
    # logged as an exception nobody collected.
    fut.cancelled() or fut.exception()
    with _lock:
        if _inflight.get(key) is fut:
            del _inflight[key]


def reset_for_tests() -> None:
    invalidate()
    with _lock:
        _probed.clear()
        _inflight.clear()
