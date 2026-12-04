"""A credential check that could not reach the network is not an expired
credential.

After a read timeout the executor asks whether the credential is still
valid (``credential_preflight.credential_failure``).  On a network that
drops packets (a network switch, VPN down, a link outage) the check's own
STS call failed with botocore's ``Connect timeout on endpoint URL``, which
no network pattern recognised: the timeout was reported as expired
credentials, the turn ended without its retries, and the launch preflight
was told the credential was bad for a minute (pre-restart audit,
2026-12-02).

How long the check itself waits is deliberately left to the SDK's
defaults: its patience is what rides through a short outage.
"""
import pytest

from app.utils import credential_preflight as cp
from app.utils.infra_errors import is_auth_failure, is_network_failure_text

HELP = "Your session has expired.\nRun mwinit -o and try again."
CONNECT = ('AWS credentials invalid: Connect timeout on endpoint URL: '
           '"https://sts.us-west-2.amazonaws.com/"')


class _Prov:
    def __init__(self, ok, msg):
        self.ok, self.msg, self.calls = ok, msg, 0

    def check_credentials(self, profile_name=None, region=None):
        self.calls += 1
        return self.ok, self.msg

    def get_credential_help_message(self, ctx=None):
        return HELP


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cp.reset_for_tests()
    monkeypatch.delenv(cp.SKIP_ENV, raising=False)
    yield
    cp.reset_for_tests()


@pytest.mark.parametrize("message", [
    CONNECT,
    'Authentication failed: Read timeout on endpoint URL: "https://sts.us-west-2.amazonaws.com/"',
    "Authentication failed: HTTPSConnectionPool(host='sts.us-west-2.amazonaws.com', port=443): "
    "Read timed out. (read timeout=60)",
    "AWS credentials invalid: Connection to sts.us-west-2.amazonaws.com timed out. "
    "(connect timeout=60)",
])
def test_a_check_that_timed_out_keeps_the_timeout_verdict(monkeypatch, message):
    prov = _Prov(False, message)
    monkeypatch.setattr("app.plugins.get_active_auth_provider", lambda: prov)
    assert cp.credential_failure("bedrock") is None
    assert prov.calls == 1                                    # it was asked
    assert "bedrock" not in cp._cache                         # the launch preflight is not told "bad"


@pytest.mark.parametrize("message", [
    "Midway credentials have expired",
    "Invalid AWS credentials",
    "Authentication failed: An error occurred (ExpiredToken) when calling the "
    "GetCallerIdentity operation: The security token included in the request is expired",
    "Your session has timed out. Sign in again.",
])
def test_control_a_rejected_credential_is_still_reported(monkeypatch, message):
    prov = _Prov(False, message)
    monkeypatch.setattr("app.plugins.get_active_auth_provider", lambda: prov)
    assert cp.credential_failure("bedrock") == HELP
    assert cp._cache["bedrock"][0] is False


def test_a_connect_timeout_is_a_network_failure_for_every_classifier():
    class Enterprise:
        def is_auth_error(self, text):                        # keys on "credentials", as the plugin does
            return "credential" in text.lower()

    assert is_network_failure_text(CONNECT)
    assert is_auth_failure(Exception(CONNECT), Enterprise()) is False
    # Control: the same provider's verdict stands for a rejected credential.
    assert is_auth_failure(Exception("AWS credentials invalid: ExpiredToken"), Enterprise()) is True


def test_the_check_keeps_the_sdks_own_patience(monkeypatch):
    """No timeout or retry setting is passed to the STS client: a check made
    during a network switch gets the SDK's full wait before it gives up."""
    import boto3
    from app.plugins.default_providers import DefaultAuthProvider
    seen = {}

    class Sts:
        def get_caller_identity(self):
            return {"Arn": "arn:aws:sts::1:assumed-role/x"}

    class Session:
        def __init__(self, **kw):
            pass

        def client(self, name, **kw):
            seen[name] = kw
            return Sts()

    monkeypatch.setattr(boto3, "Session", Session)
    assert DefaultAuthProvider().check_credentials()[0] is True
    assert seen == {"sts": {}}
