"""
AWS utility functions for Ziya.
"""
import os
import sys
from typing import Optional
import boto3
from botocore.client import BaseClient
from botocore.exceptions import ClientError, NoCredentialsError, ProfileNotFound
from app.utils.logging_utils import logger
from app.utils.process_utils import env_hint

def create_fresh_boto3_session(profile_name=None, is_server_startup: bool = False):
    """Create a fresh boto3 session by reloading the modules.
    
    Args:
        profile_name (str): Optional AWS profile name to use
        is_server_startup (bool): If True and the profile is invalid, print
            the error and exit the process immediately (CLI startup UX).
            If False (default), raise KnownCredentialException instead so
            request-time callers (already running inside the event loop)
            can handle it gracefully instead of crashing the server.
        
    Returns:
        boto3.Session: A fresh boto3 session
    """
    logger.debug(f"create_fresh_boto3_session called with profile_name={profile_name}")
    # Implicit profile (see implicit_aws_profile): the "ziya" convenience
    # profile, or the only profile on the machine.  Applied only when the
    # caller passed NO profile and none is named in the environment, so an
    # explicit --profile/ZIYA_AWS_PROFILE/AWS_PROFILE always wins.  The env
    # vars are checked inside the helper, not just the argument: many
    # request-time callers (e.g. check_aws_credentials() with no args)
    # reach this with profile_name=None while the user's --profile is
    # carried in AWS_PROFILE, and preempting that hijacked the session.
    if not profile_name:
        implicit = implicit_aws_profile()
        if implicit:
            profile_name = implicit
            logger.debug(f"No profile specified; using implicit profile {implicit!r} from AWS config")
    try:
        if profile_name:
            return boto3.Session(profile_name=profile_name)
        else:
            return boto3.Session()
    except ProfileNotFound as e:
        requested_profile = profile_name or os.environ.get('AWS_PROFILE') or os.environ.get('AWS_DEFAULT_PROFILE')
        _handle_profile_not_found_error(requested_profile, is_server_startup=is_server_startup)
        raise  # Re-raise to ensure we don't continue
    except Exception as e:
        logger.error(f"Error creating fresh boto3 session: {e}")
        return _create_fallback_session()

def _handle_profile_not_found_error(profile_name: str, is_server_startup: bool = False):
    """Handle ProfileNotFound with a user-friendly error message.

    At server/CLI startup (is_server_startup=True), prints the message and
    exits the process immediately — the previous behavior, appropriate when
    nothing is running yet. At request time (is_server_startup=False), a
    bare SystemExit would otherwise escape the caller's event loop and
    tear down in-flight websocket/streaming connections along with it, so
    this raises KnownCredentialException instead — the same exception type
    every other auth-failure path already knows how to catch and surface
    as a clean, retryable error to the user.
    """
    available_profiles = _get_available_profiles()
    profiles_hint = f"Available profiles: {', '.join(available_profiles)}" if available_profiles else "Run 'aws configure list-profiles' to see available profiles."
    
    error_msg = f"""
❌ AWS Profile Error: The profile '{profile_name}' could not be found.

Please either:
  1. Create the '{profile_name}' profile in ~/.aws/config and ~/.aws/credentials
  2. Use an existing profile: ziya --profile <profile-name>
  3. Set AWS_PROFILE environment variable: export AWS_PROFILE=<existing-profile>

{profiles_hint}
"""
    error_msg = env_hint(error_msg)
    if is_server_startup:
        print(error_msg, file=sys.stderr)
        raise SystemExit(1)
    from app.utils.custom_exceptions import KnownCredentialException
    raise KnownCredentialException(error_msg, is_server_startup=False)

def _get_available_profiles():
    """Get list of available AWS profiles."""
    try:
        import botocore.session
        session = botocore.session.Session()
        return list(session.available_profiles)
    except Exception:
        return []


def implicit_aws_profile() -> Optional[str]:
    """The profile to use when the user named none anywhere, or None.

    Returns None as soon as a profile IS named — ``AWS_PROFILE``,
    ``AWS_DEFAULT_PROFILE`` or ``ZIYA_AWS_PROFILE`` (``--profile`` lands in
    the latter two) — so an explicit choice is never overridden.  Also None
    when static credentials sit in the environment (``AWS_ACCESS_KEY_ID``):
    boto3's default chain honours those ahead of any profile, and picking a
    profile here would silently switch the user onto a different identity.

    Otherwise, in order:

    * ``ziya`` — the convenience profile internal users create by following
      TROUBLESHOOTING.md (``ada profile add --profile=ziya ...``).
    * The sole profile in ``~/.aws``, when there is exactly one.  Without
      this a user with a single profile not literally named ``default`` hit
      the empty default chain and was told to pass ``--profile`` naming the
      only profile they have.  ``default`` itself is excluded because boto3
      already uses it implicitly.
    * None when several profiles exist: choosing between them is the
      user's call, and the ProfileNotFound message lists them.
    """
    if (os.environ.get("AWS_PROFILE") or os.environ.get("AWS_DEFAULT_PROFILE")
            or os.environ.get("ZIYA_AWS_PROFILE")):
        return None
    if os.environ.get("AWS_ACCESS_KEY_ID"):
        return None
    profiles = _get_available_profiles()
    if "ziya" in profiles:
        return "ziya"
    if len(profiles) == 1 and profiles[0] != "default":
        return profiles[0]
    return None

def _create_fallback_session():
    """Attempt to create a session without any profile configuration."""
    try:
        # Temporarily clear profile environment variables that might cause issues
        saved_env = {}
        for key in ['AWS_PROFILE', 'AWS_DEFAULT_PROFILE']:
            if key in os.environ:
                saved_env[key] = os.environ.pop(key)
        
        boto3.setup_default_session()
        session = boto3._get_default_session()
        
        # Restore environment
        os.environ.update(saved_env)
        return session
    except ProfileNotFound as e:
        # Even the fallback hit a profile issue - give user clear guidance
        _handle_profile_not_found_error(str(e).split("'")[1] if "'" in str(e) else "unknown")
    except Exception as e:
        logger.error(f"Fallback session creation failed: {e}")
        raise

def get_current_region():
    """Get the current AWS region from environment variables or boto3 session."""
    region = os.environ.get("AWS_REGION")
    if region:
        return region
        
    # Then check boto3 session
    try:
        session = boto3.Session()
        region = session.region_name
        if region:
            return region
    except Exception as e:
        logger.warning(f"Error getting region from boto3 session: {e}")
        
    # Fall back to default region
    from app.config.models_config import DEFAULT_REGION
    logger.warning(f"Using default region: {DEFAULT_REGION}")
    return DEFAULT_REGION

class ThrottleSafeBedrock(BaseClient):
    """A wrapper for Bedrock client that handles throttling."""
    
    def __init__(self, client):
        self.client = client

    def __getattr__(self, name):
        # Delegate attribute access to the wrapped client so callers see
        # live state (throttled, last_error, etc.) instead of a stale
        # snapshot taken at construction time.  __getattr__ is only called
        # when normal lookup fails, so self.client itself is not affected.
        return getattr(self.client, name)
        
    def unwrap(self):
        """Return the underlying boto3 client, bypassing all wrapper layers.

        Useful for operations (like baseline token counting) that need to
        call boto3 directly without triggering CustomBedrockClient logic.
        """
        raw = self.client
        while hasattr(raw, 'client') and raw.client is not raw:
            raw = raw.client
        return raw

    def invoke_model(self, *args, **kwargs):
        """Invoke a Bedrock model with throttling handling."""
        try:
            return self.client.invoke_model(*args, **kwargs)
        except ClientError as e:
            if e.response['Error']['Code'] == 'ThrottlingException':
                logger.warning("Throttling detected, please try again later")
                raise ValueError("AWS Bedrock is currently throttling requests. Please try again later.")
            raise
            
    def converse(self, *args, **kwargs):
        """Forward converse calls to the client."""
        return self.client.converse(*args, **kwargs)

def check_aws_credentials(is_server_startup=True, profile_name=None, region_name=None):
    """Check if AWS credentials are valid.
    
    Args:
        is_server_startup (bool): Whether this check is being performed during server startup
                                 or during a query in an already running server.
        profile_name (str): Optional AWS profile name to use
        region_name (str): Optional AWS region name to use
    """
    try:
        # Use the same fresh session creation method as the working Bedrock clients
        session = create_fresh_boto3_session(profile_name=profile_name)
        
        if not session:
            return False, "⚠️ AWS CREDENTIALS ERROR: Failed to create AWS session. Please check your credentials."
        
        # Use the same region as the working clients
        if not region_name:
            region_name = os.environ.get("AWS_REGION", "us-west-2")
        
        try:
            sts = session.client('sts', region_name=region_name)
        except Exception as e:
            return False, f"⚠️ AWS CREDENTIALS ERROR: Failed to create STS client: {str(e)}"
            
        # Try to get caller identity
        identity = sts.get_caller_identity()
        logger.debug(f"Successfully authenticated as: {identity.get('Arn', 'Unknown')}")
        return True, None
    except NoCredentialsError:
        from app.utils.provider_detection import build_setup_help
        error_msg = build_setup_help()
        logger.error(f"AWS credentials check failed: No credentials found")
        return False, error_msg
    except ClientError as e:
        if e.response.get('Error', {}).get('Code') == 'InvalidClientTokenId':
            error_msg = "⚠️ AWS CREDENTIALS ERROR: Invalid AWS credentials. Please check your AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY."
            logger.error(f"AWS credentials check failed: Invalid token")
            return False, error_msg
        else:
            error_msg = f"⚠️ AWS CREDENTIALS ERROR: {str(e)}"
            logger.error(f"AWS credentials check failed: {e}")
            return False, error_msg
    except Exception as e:
        logger.error(f"AWS credentials check failed: {e}")

        # First, check if we have any AWS credentials at all
        has_any_credentials = (
            os.environ.get("AWS_ACCESS_KEY_ID") or
            os.environ.get("AWS_SECRET_ACCESS_KEY") or
            os.environ.get("AWS_SESSION_TOKEN") or
            os.path.exists(os.path.expanduser("~/.aws/credentials")) or
            os.path.exists(os.path.expanduser("~/.aws/config"))
        )
        
        if not has_any_credentials:
            from app.utils.provider_detection import build_setup_help
            return False, build_setup_help()
        
        # Create a more user-friendly error message
        error_msg = str(e)
        
        # Log the full error message for debugging
        logger.debug(f"Full error message: {error_msg}")
        
        # Get credential help from active auth provider
        from app.plugins import get_active_auth_provider
        auth_provider = get_active_auth_provider()
        
        from app.utils.infra_errors import (
            authorization_denial, authorization_denied_message, is_auth_failure)
        _denial = authorization_denial(error_msg)
        if _denial:
            return False, authorization_denied_message(_denial, auth_provider)
        if is_auth_failure(e, auth_provider):
            return False, auth_provider.get_credential_help_message(error_context=error_msg)
            
        # Standard error detection for non-Amazon environments
        if "ExpiredToken" in error_msg:
            return False, "⚠️ AWS CREDENTIALS ERROR: Your AWS credentials have expired. Please refresh your credentials."
        elif "InvalidClientTokenId" in error_msg:
            return False, "⚠️ AWS CREDENTIALS ERROR: Invalid AWS credentials. Please check your AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY."
        elif "AccessDenied" in error_msg:
            return False, "⚠️ AWS CREDENTIALS ERROR: Access denied. Your AWS credentials don't have sufficient permissions."
        elif "NoCredentialProviders" in error_msg:
            from app.utils.provider_detection import build_setup_help
            return False, build_setup_help()
        else:
            # Check for network/connectivity errors before falling back to generic credentials message
            network_indicators = ["i/o timeout", "dial tcp", "connection refused", "no such host",
                                  "network is unreachable", "connection timed out", "timed out",
                                  "timeout", "unreachable", "name resolution",
                                  # ada's own iibs client failing before it can form a
                                  # request (corp-network midway redirect returning empty).
                                  "unsupported protocol scheme", "failed to initialize iibs client"]
            error_lower = error_msg.lower()
            if any(indicator in error_lower for indicator in network_indicators):
                return False, (
                    f"⚠️ NETWORK ERROR: Could not reach the credentials provider.\n\n"
                    f"  Detail: {e}\n\n"
                    f"If you are on a corporate network, check that your VPN is connected."
                )
            else:
                return False, f"⚠️ AWS CREDENTIALS ERROR: {e}. Please check your AWS credentials and try again."

def debug_aws_credentials():
    """Debug function to print AWS credential information."""
    
    logger.info("=== AWS CREDENTIAL DEBUG ===")
    
    # Check command line arguments for --profile
    profile_from_args = None
    for i, arg in enumerate(sys.argv):
        if arg == "--profile" and i + 1 < len(sys.argv):
            profile_from_args = sys.argv[i + 1]
            logger.info(f"Found --profile in command line args: {profile_from_args}")
            break
    
    # Check for ZIYA_AWS_PROFILE (set in main.py)
    ziya_aws_profile = os.environ.get("ZIYA_AWS_PROFILE")
    logger.info(f"ZIYA_AWS_PROFILE: {ziya_aws_profile}")
    
    # Check standard AWS environment variables
    logger.info(f"AWS_PROFILE: {os.environ.get('AWS_PROFILE')}")
    logger.info(f"AWS_DEFAULT_PROFILE: {os.environ.get('AWS_DEFAULT_PROFILE')}")
    logger.info(f"AWS_REGION: {os.environ.get('AWS_REGION')}")
    logger.info(f"AWS_ACCESS_KEY_ID: {'Set' if os.environ.get('AWS_ACCESS_KEY_ID') else 'Not set'}")
    logger.info(f"AWS_SECRET_ACCESS_KEY: {'Set' if os.environ.get('AWS_SECRET_ACCESS_KEY') else 'Not set'}")
    logger.info(f"AWS_SESSION_TOKEN: {'Set' if os.environ.get('AWS_SESSION_TOKEN') else 'Not set'}")
    
    # Check boto3 session credentials
    try:
        # Create session with no explicit profile
        default_session = boto3.Session()
        logger.info(f"Default boto3 session profile name: {default_session.profile_name}")
        
        # Create session with profile from args if available
        if profile_from_args:
            profile_session = boto3.Session(profile_name=profile_from_args)
            logger.info(f"Profile-specific boto3 session profile name: {profile_session.profile_name}")
            
            # Check if the profile exists in credentials file
            import botocore.session
            bs = botocore.session.Session()
            available_profiles = bs.available_profiles
            logger.info(f"Available profiles in credentials file: {available_profiles}")
            if profile_from_args in available_profiles:
                logger.info(f"Profile '{profile_from_args}' exists in credentials file")
            else:
                logger.info(f"Profile '{profile_from_args}' NOT FOUND in credentials file")
        
        # Check credentials from default session
        creds = default_session.get_credentials()
        if creds:
            logger.info(f"Boto3 session has credentials: {bool(creds)}")
            logger.info(f"Credential method: {creds.method}")
            # Don't log the actual credentials, just check if they exist
            logger.info(f"Access key ends with: {creds.access_key[-4:] if creds.access_key else 'None'}")
            logger.info(f"Has session token: {bool(creds.token)}")
            
            # Check expiration if available
            if hasattr(creds, 'expiry_time'):
                import datetime
                now = datetime.datetime.now(datetime.timezone.utc)
                expiry = creds.expiry_time
                if expiry:
                    logger.info(f"Credential expiration: {expiry}")
                    logger.info(f"Time until expiration: {expiry - now}")
                else:
                    logger.info("Credentials don't have expiration information")
        else:
            logger.info("No credentials found in boto3 session")
    except Exception as e:
        logger.error(f"Error checking boto3 credentials: {str(e)}")
    
    # Check if we can call STS
    try:
        sts = boto3.client('sts')
        identity = sts.get_caller_identity()
        logger.info(f"STS identity: {identity.get('Arn')}")
    except Exception as e:
        logger.error(f"Error calling STS: {str(e)}")
    
    logger.info("=== END AWS CREDENTIAL DEBUG ===")


# Bedrock data-retention modes, ordered least -> most permissive, per
# https://docs.aws.amazon.com/bedrock/latest/userguide/data-retention.html
#
#     none  <  default  <  aws_review  <  provider_data_share
#
# A model is invocable when the effective mode sits at or ABOVE the mode that
# model requires, so a more permissive setting subsumes a stricter one: an
# account already on provider_data_share satisfies a model asking for
# aws_review, and AWS documents that such an account needs no change.
#
# 'inherit' is deliberately absent from the scale. It expresses no opinion at
# its scope and defers to a broader one (project -> account -> model default),
# so it cannot be compared against a requirement — an account on 'inherit'
# resolves to the model's own default, which for any model that requires an
# opt-in is necessarily below that requirement.
#
# provider_data_share is legacy: AWS does not share content with model
# providers today, so it behaves identically to aws_review while ranking
# above it. New requirements should be expressed as aws_review.
_RETENTION_MODE_ORDER = ("none", "default", "aws_review", "provider_data_share")


def retention_mode_rank(mode: str | None) -> int | None:
    """Position of *mode* on the retention scale, or None if unrankable.

    Returns None for 'inherit', empty values, and any unrecognised string —
    all of which are cases where no ordering comparison can be made.
    """
    if not mode or not isinstance(mode, str):
        return None
    try:
        return _RETENTION_MODE_ORDER.index(mode.strip().lower())
    except ValueError:
        return None


def retention_mode_satisfies(current: str | None, required: str | None) -> bool:
    """True when *current* is at or above *required* on the retention scale.

    Used to avoid rewriting an account switch that is already permissive
    enough. Returns False whenever either side is unrankable, so an
    unknown or 'inherit' current mode is always treated as insufficient
    (the safe direction: it triggers an explicit set rather than assuming
    the model will be invocable).
    """
    req = retention_mode_rank(required)
    cur = retention_mode_rank(current)
    if req is None or cur is None:
        return False
    return cur >= req


def _ensure_data_retention(
    endpoint_label: str,
    url: str,
    required_mode: str,
    region: str,
    profile_name: str | None = None,
    allow_downgrade: bool = False,
    assume_below: bool = False,
) -> tuple[bool, str]:
    """Check an account-level data retention endpoint and set the mode if needed.

    Shared implementation for the bedrock control plane and the mantle
    endpoint, which expose the same GET/PUT contract at different URLs.
    Uses direct SigV4-signed HTTP because boto3 does not expose these APIs.

    The comparison is ORDERING-AWARE, not equality-based: a current mode that
    already sits at or above *required_mode* is left untouched. These switches
    are account/region-wide and shared by every model and every concurrent
    session in the account, so rewriting one to a stricter value to match the
    model being started can break a different model (or another user's
    in-flight session) that needs the more permissive value. Pass
    allow_downgrade=True to force the mode to exactly *required_mode*
    regardless of where it currently sits.

    assume_below=True is for callers that already know the switch is below
    *required_mode* — a call to the model was just rejected with the
    retention gate error.  A failed read then does not stop the write:
    many roles may PUT the switch without being allowed to GET it
    (bedrock:GetAccountDataRetention), and the rejection already answers
    the question the read would ask, so the write can only raise.

    Returns (True, "") on success, (False, error_message) on failure.
    """
    import json as _json
    import requests as _requests
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    try:
        session = create_fresh_boto3_session(profile_name=profile_name)
        creds = session.get_credentials()
        if creds is None:
            return False, "No AWS credentials available"
        creds = creds.get_frozen_credentials()

        # Read the current mode first to avoid an unnecessary write.
        get_req = AWSRequest(method="GET", url=url, headers={})
        SigV4Auth(creds, "bedrock", region).add_auth(get_req)
        get_resp = _requests.get(url, headers=dict(get_req.headers), timeout=10)
        read_err = ""
        if get_resp.status_code != 200:
            read_err = (
                f"Failed to read {endpoint_label} data retention mode: "
                f"HTTP {get_resp.status_code} — {get_resp.text[:400]}"
            )
            if not assume_below:
                # Permission denied on the read only says this identity may
                # not see the switch, not that the switch is wrong: on
                # 2026-10-30 role bedrock-chatter could not start Ziya with
                # the account already at 'aws_review'.  Without the read a
                # write could lower a more permissive mode, so do neither and
                # let the call itself decide; a real gate rejection is then
                # handled by the heal path (assume_below=True).  An explicit
                # downgrade/reset must know the current mode, so it still fails.
                if get_resp.status_code in (401, 403) and not allow_downgrade:
                    logger.warning(
                        f"{read_err}; cannot verify the {endpoint_label} data "
                        f"retention mode in {region}, continuing without changing "
                        f"it (a call rejected for retention will be healed then)"
                    )
                    return True, ""
                return False, read_err
            logger.warning(f"{read_err}; the rejected call shows the mode is below "
                           f"'{required_mode}', writing it without the read")
            current_mode = "unknown"
        else:
            current_mode = get_resp.json().get("mode", "inherit")
        if current_mode == required_mode:
            logger.debug(f"{endpoint_label} data retention mode already '{required_mode}'")
            return True, ""

        if not allow_downgrade and retention_mode_satisfies(current_mode, required_mode):
            logger.debug(
                f"{endpoint_label} data retention mode '{current_mode}' already "
                f"satisfies '{required_mode}' (more permissive); leaving unchanged"
            )
            return True, ""

        logger.info(
            f"{endpoint_label} data retention mode is '{current_mode}'; "
            f"setting to '{required_mode}' for model compatibility"
        )
        body = _json.dumps({"mode": required_mode})
        put_req = AWSRequest(
            method="PUT", url=url,
            headers={"Content-Type": "application/json"}, data=body,
        )
        SigV4Auth(creds, "bedrock", region).add_auth(put_req)
        put_resp = _requests.put(url, headers=dict(put_req.headers), data=body, timeout=10)
        if put_resp.status_code != 200:
            return False, (
                (f"{read_err}; " if read_err else "")
                + f"Failed to set {endpoint_label} data retention mode to '{required_mode}': "
                f"HTTP {put_resp.status_code} — {put_resp.text[:400]}"
            )

        logger.info(f"{endpoint_label} data retention mode set to '{required_mode}'")
        return True, ""

    except Exception as exc:
        return False, f"Error configuring {endpoint_label} data retention mode: {exc}"


def ensure_bedrock_data_retention_mode(
    required_mode: str,
    region: str = "us-east-1",
    profile_name: str | None = None,
    allow_downgrade: bool = False,
    assume_below: bool = False,
) -> tuple[bool, str]:
    """Ensure the bedrock control-plane data retention mode (e.g. for Fable 5.1).

    Raises the account switch to *required_mode* only when it is not already
    at or above it. Pass allow_downgrade=True to force an exact value, and
    assume_below=True when a rejected call already proved the mode is too low
    (a denied read then does not block the write).
    """
    return _ensure_data_retention(
        "Bedrock",
        f"https://bedrock.{region}.amazonaws.com/data-retention",
        required_mode, region, profile_name, allow_downgrade=allow_downgrade,
        assume_below=assume_below,
    )


def ensure_mantle_data_retention_mode(
    required_mode: str,
    region: str = "us-east-1",
    profile_name: str | None = None,
    allow_downgrade: bool = False,
) -> tuple[bool, str]:
    """Ensure the Bedrock Mantle data retention mode (API at /v1/data_retention).

    Raises the mantle switch to *required_mode* only when it is not already
    at or above it. Pass allow_downgrade=True to force an exact value.
    """
    return _ensure_data_retention(
        "Mantle",
        f"https://bedrock-mantle.{region}.api.aws/v1/data_retention",
        required_mode, region, profile_name, allow_downgrade=allow_downgrade,
    )
