"""One definition of "the infrastructure failed, not the work".

Shared by the service-model resolver, the embedding provider, the task
system and the memory replay harness, so all four agree on what counts as
an outage.  Until 2026-09-27 each had its own list or none: the memory
subsystem treated an expired credential like any other exception and
failed open (contradiction -> AGREES, comparison -> ADD, embedding ->
None), the replay cache stored outages as answers, and the task system had
its own ``infra_kind`` vocabulary.

``ServiceInfraError`` is a BaseException on purpose.  ``app/memory`` wraps
its 12 model-call sites in 34 ``except Exception`` handlers that guess an
answer when the call fails; a BaseException passes every one of them and
reaches the subsystem entry point, which pauses memory instead
(app/utils/memory_pause.py).  It carries ``infra_kind`` so the task
executor's hold logic recognises it too.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

INFRA_TYPES = frozenset({
    "CredentialRetrievalError", "NoCredentialsError", "PartialCredentialsError",
    "TokenRetrievalError", "SSOTokenLoadError", "UnauthorizedSSOTokenError",
    "ExpiredTokenException", "ExpiredToken", "UnrecognizedClientException",
    "EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError",
    "ConnectionClosedError", "ProxyConnectionError", "ConnectionError",
    "ConnectionResetError", "ConnectionRefusedError", "TimeoutError",
    "ClientConnectorError", "ServerDisconnectedError", "ThrottlingException",
    "ServiceUnavailableException", "ModelNotReadyException",
    "InternalServerException", "TaskInfraError", "ServiceInfraError",
})
INFRA_MESSAGE = re.compile(
    r"credential|expired token|token (has )?expired|security token.*invalid|"
    r"could not connect|connection (was )?(closed|reset|refused|aborted)|"
    r"timed out|read timeout|throttl|too many requests|service unavailable|"
    r"temporarily unavailable|name resolution|network is unreachable|"
    r"endpoint url|run 'mwinit'|failed to initialize iibs client|"
    r"request to idp url|no such host|dial tcp", re.I)

# A credential *retrieval* that failed for a network reason.  botocore wraps
# a credential_process failure in CredentialRetrievalError, whose message
# contains "credentials" and, for an enterprise SSO provider, its IdP host; the
# ada/iibs client reports a dropped network as "failed to initialize iibs
# client: Request to IDP URL https://<idp-host>...".  Every auth classifier
# that keys on those words (an enterprise auth plugin's is_auth_error
# does exactly that) calls this an expired credential and tells the user to
# run mwinit, when the fix is to wait for the network.  Observed 2026-09-28
# 13:45: a connectivity blip surfaced as "Authentication Required" in chat
# and paused memory as ``authentication_error``.
#
# Checked BEFORE any credential/token pattern, here and in
# ``is_auth_failure``, so it is authoritative regardless of what an auth
# provider plugin's own ``is_auth_error`` says.
#
# The first fifteen entries were accumulated one incident at a time in
# AuthProvider.is_auth_error (app/plugins/interfaces.py) before being moved
# here; tests/test_infra_errors_credential_network.py pins that set so a
# later edit cannot drop one.  Provenance worth keeping:
#   - "unsupported protocol scheme" / "failed to initialize iibs client":
#     ada's iibs client failing to even form a request when a corp-network
#     midway redirect returned an empty body -- observed as
#     'failed to initialize iibs client: Get "": unsupported protocol scheme ""'.
#     Happens before any auth exchange, so it is a client-init glitch.
#   - "request to idp url": the same client dying mid-redirect on a dropped
#     network (2026-09-28 13:45), whose message also carries the IdP host.
#   - botocore connection classes are matched by lowercased type name
#     ("endpointconnectionerror", "connecttimeouterror", "readtimeouterror")
#     because infra_kind() feeds the type name into the text it checks.
#   - "connect timeout on endpoint url": botocore's message when packets
#     are dropped (a network switch, VPN down, a link outage).  The auth
#     providers report str(e) only, so the type name above never reached
#     the text; a credential check that could not connect was read as an
#     expired credential (audit, 2026-12-02).
NETWORK_FAILURE_INDICATORS = (
    "no such host", "dial tcp", "lookup ", "i/o timeout",
    "context deadline exceeded", "temporary failure in name resolution",
    "name or service not known", "connection refused", "connection reset",
    "connection aborted", "network is unreachable",
    "could not connect to the endpoint", "connect timeout on endpoint url",
    "endpointconnectionerror",
    "connecttimeouterror", "readtimeouterror", "unsupported protocol scheme",
    "failed to initialize iibs client", "request to idp url",
    "tls handshake timeout", "no route to host",
)


# The identity provider answered, and refused.  ada wraps this in the same
# "failed to initialize iibs client: Request to IDP URL ..." text it uses
# for a dropped network, but an HTTP status proves the request got there:
# "... did not redirect. Status code: 401.You may need to authenticate by
# running mwinit."  Observed 2026-11-23 09:34: an expired Midway session
# was shown as "Network connectivity issue" and paused memory as
# ``connection_error``, because the two wrapper phrases are in
# NETWORK_FAILURE_INDICATORS.  Keyed on the status code only: whether ada
# appends "You may need to authenticate" to network failures as well is
# not known.
_IDP_REJECTED = re.compile(r"did not redirect\. status code: 40[13]\b", re.I)


def is_provider_timeout_text(text: Optional[str]) -> bool:
    """Provider silence or an explicitly stale SigV4 request, not bad credentials.

    Do not classify every InvalidSignatureException as transient: a signature
    mismatch is different from a request that aged out before acceptance.
    """
    lowered = (text or "").lower()
    return (
        ("stream stalled" in lowered and "no data for" in lowered)
        or ("invalidsignatureexception" in lowered and "signature expired:" in lowered)
    )


# str() of botocore's connection exceptions.  The class name is never part
# of the message, so a classifier that looks for "ConnectionClosedError" or
# "EndpointConnectionError" does not match the real error (2026-12-06: a
# closed connection was classified UNKNOWN and ended the turn unretried).
_CONNECTION_DROP_PHRASES = (
    "connection was closed before we received a valid response",  # ConnectionClosedError
    "could not connect to the endpoint url",                      # EndpointConnectionError
    "connect timeout on endpoint url",                            # ConnectTimeoutError
    "failed to connect to proxy url",                             # ProxyConnectionError
)


def is_connection_drop_text(text: Optional[str]) -> bool:
    """True when ``text`` is botocore reporting that the connection to the
    endpoint could not be made or was closed before a response arrived.
    Nothing was received, so sending the request again is safe."""
    lowered = (text or "").lower()
    return any(p in lowered for p in _CONNECTION_DROP_PHRASES)


def is_network_failure_text(text: Optional[str]) -> bool:
    """True when ``text`` describes a dropped/unreachable network, whatever
    else (credential words included) it also says.  False when it shows the
    identity provider answering with 401/403: that is a rejected session."""
    lowered = (text or "").lower()
    if _IDP_REJECTED.search(lowered):
        return False
    return any(ind in lowered for ind in NETWORK_FAILURE_INDICATORS)


# The identity was accepted and the role was refused.  A credential broker
# reports this on the same credential_process channel as an expired session
# ("Error when retrieving credentials from custom-process: ... Status 403
# ... is not authorized to assume role arn:..."), and every classifier that
# keys on the word "credentials" called it an expired credential and told
# the user to sign in again.  Signing in again cannot fix a missing grant
# (reported 2026-12-07: the denial was reproduced with a fresh session).
# STS says the same thing as "is not authorized to perform: sts:AssumeRole".
# Not matched: "did not redirect. Status code: 403" (_IDP_REJECTED, a
# rejected session) and AccessDenied on a model call.
_AUTHZ_DENIED = re.compile(r"not authorized to (?:assume|perform: sts:AssumeRole)", re.I)
_ROLE_ARN = re.compile(r"arn:aws[\w-]*:iam::(\d{12}):role/([\w+=,.@/-]*[\w+=,@/-])")
_PRINCIPAL = re.compile(r"(?:\b[\w-]*principal=|\bUser:\s*)([^,\s\"\\]+)")
_REQUEST_ID = re.compile(
    r"\bRequest(?:[ -]?ID)?:?\s+"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.I)
_BROKER_WARNING = re.compile(r'level=warning msg="((?:[^"\\]|\\.)*)"')


def authorization_denial(text: Optional[str]) -> Optional[Dict[str, Any]]:
    """What a credential fetch said when the role was refused, else None.

    ``{principal, role_arn, role, account, request_id, notes}``; a field
    the text does not carry is None.  ``notes`` are the broker's other
    warnings (its own hint about where the grant lives), in order.
    """
    s = str(text or "")
    lowered = s.lower()
    if not (_AUTHZ_DENIED.search(s)
            or ("status 403" in lowered and "cannot assume" in lowered)):
        return None
    out: Dict[str, Any] = {"principal": None, "role_arn": None, "role": None,
                           "account": None, "request_id": None, "notes": []}
    m = _ROLE_ARN.search(s)
    if m:
        out.update(role_arn=m.group(0), account=m.group(1), role=m.group(2))
    m = _PRINCIPAL.search(s)
    if m:
        out["principal"] = m.group(1)
    m = _REQUEST_ID.search(s)
    if m:
        out["request_id"] = m.group(1)
    for note in _BROKER_WARNING.findall(s):
        note = note.replace('\\"', '"').strip()
        if note and not _AUTHZ_DENIED.search(note) and note not in out["notes"]:
            out["notes"].append(note)
    return out


def authorization_denied_message(denial: Dict[str, Any], auth_provider: Any = None) -> str:
    """The text shown for a denial.  The active auth provider's
    ``get_authorization_help_message`` wins when it returns one (it knows
    where grants are managed in its environment)."""
    hook = getattr(auth_provider, "get_authorization_help_message", None)
    if callable(hook):
        try:
            text = hook(denial)
            if isinstance(text, str) and text:
                return text
        except Exception:  # noqa: BLE001 -- a broken plugin must not hide the denial
            pass
    who = (f"Authenticated as {denial['principal']}, but not"
           if denial.get("principal") else "Not")
    lines = [
        f"{who} authorized to assume role {denial.get('role_arn') or 'the configured role'}.",
        "",
        "This is an access-grant problem, not an expired credential: signing in",
        "again will not help. Ask the owner of the account or role to grant this",
        "identity permission to assume it.",
    ]
    if denial.get("notes"):
        lines += ["", "The credential broker reported:"] + [f"  - {n}" for n in denial["notes"]]
    if denial.get("request_id"):
        lines += ["", f"Request ID: {denial['request_id']}"]
    return "\n".join(lines)


def authorization_error_chunk(denial: Dict[str, Any], detail: str, auth_provider: Any = None,
                              message: Optional[str] = None) -> Dict[str, Any]:
    """The error frame for a denial.  ``detail`` is the raw broker text,
    always kept.  Not retryable: the same identity is refused until the
    grant changes.  ``message`` is text already built for this denial."""
    return {
        'type': 'error', 'error': 'authorization_error',
        'error_type': 'authorization_error',
        'content': message or authorization_denied_message(denial, auth_provider),
        'detail': detail, 'can_retry': False,
        'principal': denial.get('principal'), 'role_arn': denial.get('role_arn'),
        'account': denial.get('account'), 'request_id': denial.get('request_id'),
    }


def is_auth_failure(error: BaseException, auth_provider: Any = None) -> bool:
    """The one decision every chat/stream error path should make: is this
    an authentication failure the user must fix (re-authenticate), as
    opposed to an outage to wait out?

    A ``KnownCredentialException`` is authoritative, except for its
    ``ProviderUnreachableException`` subclass: that is the credential
    pre-flight failing to reach STS on the network (DNS, refused, connect
    timeout), raised as a credential-class exception only so the startup
    handlers keep the server up.  Otherwise a network-shaped message is
    never auth, and only then is the active auth provider's own
    ``is_auth_error`` consulted.  Centralised because the core previously
    trusted the provider's answer directly, and the enterprise provider's
    override had no network exclusion.
    """
    error_str = str(error)
    if is_provider_timeout_text(error_str):
        return False
    # A refused role is not an authentication failure, whatever exception
    # carries it: callers check authorization_denial() first, and one that
    # does not shows the raw text instead of "sign in again".
    if authorization_denial(error_str):
        return False
    try:
        from app.utils.custom_exceptions import (
            KnownCredentialException, ProviderUnreachableException)
        if isinstance(error, ProviderUnreachableException):
            return False
        if isinstance(error, KnownCredentialException):
            return True
    except ImportError:  # pragma: no cover
        pass
    if is_network_failure_text(error_str):
        return False
    return bool(auth_provider and auth_provider.is_auth_error(error_str))


# Kinds understood by app.utils.infra_gate / TaskInfraError.
# The throttle is tested first.  Bedrock's token-rate throttle reads
# "ThrottlingException ... Too many tokens, please wait before trying
# again", and "token" also names an expired credential: read as one, it set
# a supervised tree waiting on a credential check that passes, and every
# waiting conversation was sent back into the throttling service at once.
_KIND_BY_PATTERN = (
    (re.compile(r"throttl|too many (?:requests|tokens)", re.I), "throttling"),
    (re.compile(r"credential|token|mwinit|UnrecognizedClient", re.I), "authentication_error"),
    (re.compile(r"timed out|timeout", re.I), "timeout"),
)


def infra_kind(exc: Optional[BaseException]) -> str:
    """The task-system ``infra_kind`` for an outage, else ``""``."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if is_provider_timeout_text(str(exc)):
            return "timeout"
        k = getattr(exc, "infra_kind", "")
        if k:
            return k
        text = f"{type(exc).__name__}: {exc}"
        if type(exc).__name__ in INFRA_TYPES or INFRA_MESSAGE.search(str(exc) or ""):
            # A credential fetch that died on the network is a connection
            # outage, not an expired credential, even though its message
            # says "credentials".
            if is_network_failure_text(text):
                return "connection_error"
            for pat, kind in _KIND_BY_PATTERN:
                if pat.search(text):
                    return kind
            return "connection_error"
        exc = exc.__cause__ or exc.__context__
    return ""


def is_infra_error(exc: Optional[BaseException]) -> bool:
    """True when ``exc`` (or anything in its cause chain) is an outage."""
    return bool(infra_kind(exc))


def infra_kind_text(text: Optional[str]) -> str:
    """``infra_kind`` for an error already reduced to text, such as the
    ``turnError`` saved on a conversation record: the kind, or "" when the
    text does not describe an outage.  The same two signals ``infra_kind``
    reads off an exception (a type name from INFRA_TYPES, a message matching
    INFRA_MESSAGE), with the network check first so a credential fetch that
    died on the network is a connection outage, as there."""
    s = str(text or "")
    if not s:
        return ""
    if is_provider_timeout_text(s):
        return "timeout"
    lowered = s.lower()
    if not (INFRA_MESSAGE.search(s) or any(t.lower() in lowered for t in INFRA_TYPES)):
        return ""
    if is_network_failure_text(s):
        return "connection_error"
    for pat, kind in _KIND_BY_PATTERN:
        if pat.search(s):
            return kind
    return "connection_error"


# -- retrying one provider call -----------------------------------------------
# ``retryable_kind`` is for a loop that sends the SAME request again.  It is
# ``infra_kind`` (the one outage classifier) minus the outage a retry cannot
# fix (an expired or refused credential), plus server errors, which
# ``infra_kind`` does not name because botocore reports them as a plain
# ``ClientError``.  A request the provider rejected (validation, access
# denied, context too long, any other 4xx) is permanent: sending it again
# gets the same answer, after the backoff.
RETRYABLE_KINDS = frozenset({"throttling", "timeout", "connection_error",
                             "transient_service_error"})
# ClientError codes.  The server-error ones match the streaming path's
# ``is_transient`` list (StreamingToolExecutor._classify_and_handle_error).
_SERVER_ERROR_CODES = frozenset({
    "InternalServerException", "InternalServerError", "InternalFailure",
    "ServiceUnavailableException", "ServiceUnavailable", "ModelNotReadyException",
    "ModelStreamErrorException",
})
_THROTTLE_CODES = frozenset({"ThrottlingException", "Throttling", "TooManyRequestsException"})
_PERMANENT_CODES = frozenset({
    "ValidationException", "AccessDeniedException", "ResourceNotFoundException",
    "UnrecognizedClientException", "ExpiredTokenException", "ExpiredToken",
    "InvalidSignatureException", "BadRequestException",
})
# The same, when the error has been reduced to text (LangChain wraps the
# ClientError in a ValueError; a provider SDK may not carry a code).
_PERMANENT_TEXT = re.compile(
    r"ValidationException|AccessDeniedException|ResourceNotFoundException|"
    r"\bbad request\b|input is too long|prompt is too long|too many input tokens|"
    r"context length|maximum context|context window", re.I)
_SERVER_ERROR_TEXT = re.compile(
    r"internalServerException|ServiceUnavailableException|"
    r"The system encountered an unexpected error|Bedrock returned an empty response|"
    r"modelStreamErrorException|Model produced invalid sequence", re.I)


def _status_and_code(exc: BaseException):
    resp = getattr(exc, "response", None)
    code = status = None
    if isinstance(resp, dict):
        code = (resp.get("Error") or {}).get("Code")
        status = (resp.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    if status is None:
        status = getattr(exc, "status_code", None)
    return code, (status if isinstance(status, int) else None)


def retryable_kind(exc: Optional[BaseException]) -> str:
    """The kind of a failure that sending the same request again may cure
    (one of ``RETRYABLE_KINDS``), or ``""`` for a permanent one.

    The cause chain is read link by link for a provider error code or HTTP
    status, which decide.  Failing that, the text: a rejection is permanent
    even if it also says "timed out"; then the server-error markers; then
    ``infra_kind``, whose ``authentication_error`` is not retryable.
    """
    if exc is None:
        return ""
    seen, link, texts = set(), exc, []
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        # A request that aged out before the provider accepted it is a 403
        # InvalidSignatureException, and is sent again (as on the streaming path).
        if is_provider_timeout_text(str(link)):
            return "timeout"
        code, status = _status_and_code(link)
        if code in _THROTTLE_CODES or status == 429:
            return "throttling"
        if code in _SERVER_ERROR_CODES or (status is not None and status >= 500):
            return "transient_service_error"
        if code in _PERMANENT_CODES or (status is not None and 400 <= status < 500
                                        and status != 408):
            return ""
        if status == 408:
            return "timeout"
        texts.append(f"{type(link).__name__}: {link}")
        link = link.__cause__ or link.__context__
    text = "\n".join(texts)
    if authorization_denial(text) or _PERMANENT_TEXT.search(text):
        return ""
    if _SERVER_ERROR_TEXT.search(text):
        return "transient_service_error"
    kind = infra_kind(exc)
    return kind if kind in RETRYABLE_KINDS else ""


class ServiceInfraError(BaseException):
    """A service-model or embedding call failed for an infrastructure reason.

    Raised by ``call_service_model`` and ``BedrockTitanProvider.embed_text``
    in place of the underlying botocore/HTTP error, so callers can tell an
    outage from a model answer without their own lists.
    """

    def __init__(self, cause: BaseException, where: str = ""):
        self.cause = cause
        self.where = where
        self.infra_kind = infra_kind(cause) or "connection_error"
        super().__init__(f"{type(cause).__name__}: {str(cause)[:400]}")
        self.__cause__ = cause
