"""A credential fetch that was refused a role is an authorization error.

Reported 2026-12-07: a credential broker answered 403 "is not authorized to
assume role" for an accepted identity, and the chat showed "AWS credentials
have expired", the sign-in steps, and can_retry.  The raw detail already
said 403.  Signing in again cannot fix a missing grant.
"""
import inspect
from unittest.mock import MagicMock, patch

import pytest

from app.utils import infra_errors as ie

REQ = "18a82a43-0000-4000-8000-0123456789ab"
ROLE = "arn:aws:iam::111122223333:role/model-user"
# The shape a credential_process broker writes, as botocore wraps it.
BROKER_403 = (
    'Error when retrieving credentials from custom-process: '
    f'time="2026-12-07T19:34:54-08:00" level=warning msg="Cannot assume custom role \\"{ROLE}\\": '
    f'Status 403, Request {REQ} from idp-principal=alice@IDP.EXAMPLE.COM, '
    f'AuthType=SSO,  is not authorized to assume role {ROLE}"\n'
    'time="2026-12-07T19:34:54-08:00" level=warning msg="Check the role\'s assume grants"\n'
    'time="2026-12-07T19:34:54-08:00" level=warning msg="Note: the admin-role fallback has been removed. Please pass a valid role."\n'
    f'2026/12/07 19:34:54 Failed to force refresh the credentials: Request {REQ} from '
    f'idp-principal=alice@IDP.EXAMPLE.COM,  is not authorized to assume role {ROLE}\n')
STS_403 = ("An error occurred (AccessDenied) when calling the AssumeRole operation: "
           "User: arn:aws:iam::444455556666:user/alice is not authorized to perform: "
           "sts:AssumeRole on resource: arn:aws:iam::111122223333:role/model-user.")
EXPIRED_401 = ("Error when retrieving credentials from custom-process: failed to initialize "
               "iibs client: Request to IDP URL https://idp.example.com/ did not redirect. "
               "Status code: 401.You may need to authenticate by running mwinit.")


def test_the_denial_is_parsed_from_the_broker_text():
    d = ie.authorization_denial(BROKER_403)
    assert d == {
        "principal": "alice@IDP.EXAMPLE.COM", "role_arn": ROLE, "role": "model-user",
        "account": "111122223333", "request_id": REQ,
        "notes": ["Check the role's assume grants",
                  "Note: the admin-role fallback has been removed. Please pass a valid role."]}
    sts = ie.authorization_denial(STS_403)
    assert (sts["principal"], sts["role"], sts["account"]) == (
        "arn:aws:iam::444455556666:user/alice", "model-user", "111122223333")


@pytest.mark.parametrize("text", [
    EXPIRED_401,
    "did not redirect. Status code: 403",
    "ExpiredTokenException: The security token included in the request is expired",
    "AccessDeniedException: User is not authorized to perform: bedrock:InvokeModel",
    "Error when retrieving credentials from custom-process: dial tcp: no such host",
    "", None,
])
def test_other_failures_are_not_denials(text):
    assert ie.authorization_denial(text) is None


def test_the_message_names_what_was_refused_and_never_says_sign_in():
    msg = ie.authorization_denied_message(ie.authorization_denial(BROKER_403))
    assert msg.startswith(f"Authenticated as alice@IDP.EXAMPLE.COM, but not authorized to assume role {ROLE}.")
    assert REQ in msg and "Please pass a valid role." in msg and "Check the role's assume grants" in msg
    assert "have expired" not in msg and "mwinit" not in msg
    # The message is itself recognised (a KnownCredentialException carries it).
    again = ie.authorization_denial(msg)
    assert (again["role_arn"], again["request_id"]) == (ROLE, REQ)


def test_the_auth_providers_text_wins_and_a_broken_provider_does_not_hide_the_denial():
    d = ie.authorization_denial(BROKER_403)
    seen = []
    provider = MagicMock(get_authorization_help_message=lambda denial: (seen.append(denial), "ask the owner")[1])
    assert ie.authorization_denied_message(d, provider) == "ask the owner"
    assert seen == [d]

    def boom(denial):
        raise RuntimeError("plugin bug")
    assert ROLE in ie.authorization_denied_message(d, MagicMock(get_authorization_help_message=boom))
    assert ROLE in ie.authorization_denied_message(d, MagicMock(get_authorization_help_message=lambda _d: None))


def test_is_auth_failure_says_no_whatever_the_provider_says():
    from app.utils.custom_exceptions import KnownCredentialException
    eager = MagicMock(is_auth_error=MagicMock(return_value=True))
    assert ie.is_auth_failure(Exception(EXPIRED_401), eager) is True          # control
    assert ie.is_auth_failure(Exception(BROKER_403), eager) is False
    msg = ie.authorization_denied_message(ie.authorization_denial(BROKER_403))
    assert ie.is_auth_failure(KnownCredentialException(msg, is_server_startup=False), eager) is False


def test_the_base_provider_does_not_call_a_denial_an_auth_error():
    from app.plugins.default_providers import DefaultAuthProvider
    p = DefaultAuthProvider()
    assert p.is_auth_error(EXPIRED_401) is True                               # control
    assert p.is_auth_error(BROKER_403) is False
    assert p.get_authorization_help_message({}) is None


# ── what the browser is sent ─────────────────────────────────────────────

def _classify(error, eager_auth=True):
    from app.streaming_tool_executor import StreamingToolExecutor
    ex = StreamingToolExecutor.__new__(StreamingToolExecutor)
    throttle = {'retry_count': 0, 'max_retries': 5, 'base_delay': 2,
                'last_cache_efficiency': 0.0, 'cache_working': None,
                'output_tokens_reduction_factor': 1.0,
                'max_output_tokens_override': None,
                'model_output_retries': 0, 'max_model_output_retries': 1}
    delay = {'current': 0.1, 'min': 0.1, 'max': 3.0, 'decay_factor': 0.6,
             'growth_factor': 2.5, 'last_was_throttled': False}
    provider = MagicMock(is_auth_error=MagicMock(return_value=eager_auth),
                         get_credential_help_message=MagicMock(
                             return_value="AWS credentials have expired. Run 'mwinit'."),
                         get_authorization_help_message=MagicMock(return_value=None))
    with patch('app.plugins.get_active_auth_provider', return_value=provider):
        return ex._classify_and_handle_error(
            error, str(error), 3, [], throttle, delay, [], MagicMock(max_output_tokens=8192))


def test_a_403_yields_an_authorization_chunk_with_no_retry_and_the_raw_detail():
    info = _classify(Exception(BROKER_403))
    chunk = info['error_chunk']
    assert info['type'] == 'authz' and info['should_retry'] is False
    assert chunk['error'] == chunk['error_type'] == 'authorization_error'
    assert chunk['can_retry'] is False and 'retry_message' not in chunk
    assert chunk['detail'] == BROKER_403                                      # raw text kept
    assert (chunk['role_arn'], chunk['account'], chunk['request_id'], chunk['principal']) == (
        ROLE, "111122223333", REQ, "alice@IDP.EXAMPLE.COM")
    assert ROLE in chunk['content'] and REQ in chunk['content']
    assert "have expired" not in chunk['content'] and "mwinit" not in chunk['content']


def test_an_expired_session_still_yields_the_sign_in_guidance_with_retry():
    info = _classify(Exception(EXPIRED_401))
    chunk = info['error_chunk']
    assert info['type'] == 'auth'
    assert chunk['error_type'] == 'authentication_error' and chunk['can_retry'] is True
    assert "mwinit" in chunk['content'] and chunk['detail'] == EXPIRED_401


def test_a_startup_exception_carrying_the_denial_keeps_its_own_text():
    from app.utils.custom_exceptions import KnownCredentialException
    msg = ie.authorization_denied_message(ie.authorization_denial(BROKER_403))
    chunk = _classify(KnownCredentialException(msg, is_server_startup=False))['error_chunk']
    assert chunk['error_type'] == 'authorization_error' and chunk['content'] == msg


def test_a_denial_is_not_waited_out_as_a_lapsed_credential():
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor)
    # The wait is entered only for type 'auth'; a denial's type is 'authz'.
    assert "error_info['type'] == 'auth' and self._auth_wait_applies(" in src
    assert _classify(Exception(BROKER_403))['type'] != 'auth'
    # The provider-event path asks the same question before its AUTH branch.
    at = src.index("_authz = authorization_denial(stream_event.message or \"\")")
    assert at < src.index("elif stream_event.error_type == ErrorType.AUTH:", at)


def test_every_other_surface_checks_for_a_denial_before_auth():
    import app.server as server
    import app.utils.aws_utils as aws_utils
    import app.utils.credential_preflight as preflight
    src = inspect.getsource(server)
    assert src.index("_denial = authorization_denial(error_str)") < src.index(
        "is_auth_error = is_auth_failure(e, auth_provider)")
    src = inspect.getsource(aws_utils.check_aws_credentials)
    assert src.index("authorization_denial(error_msg)") < src.index("is_auth_failure(e, auth_provider)")
    src = inspect.getsource(preflight._bedrock_check)
    assert src.index("authorization_denial(msg)") < src.index("provider.get_credential_help_message(msg)")


def test_the_credential_probe_reports_a_denial_as_one():
    from app.utils import credential_preflight as preflight
    provider = MagicMock(check_credentials=MagicMock(return_value=(False, f"Authentication failed: {BROKER_403}")),
                         get_authorization_help_message=MagicMock(return_value=None))
    with patch('app.plugins.get_active_auth_provider', return_value=provider):
        ok, raw, help_text = preflight._bedrock_check()
    assert ok is False and BROKER_403 in raw
    assert ie.authorization_denial(help_text) and "have expired" not in help_text
    provider.get_credential_help_message.assert_not_called()
