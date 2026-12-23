"""
Bedrock client cache — creates and caches boto3 bedrock-runtime clients.

Extracted from ModelManager to break the circular dependency:
    providers/bedrock → agents/models → providers/

This module is a leaf: it imports only from app/utils/ and stdlib.
Both app/providers/bedrock.py and app/agents/models.py import from here.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

from app.utils.logging_utils import logger

# Process-global client cache. Keyed by config hash → ThrottleSafeBedrock.
_client_cache: Dict[str, Any] = {}
_current_config_hash: Optional[str] = None

# Single flight per configuration (see get_persistent_bedrock_client).
# _build_locks is never cleared, so one configuration always has one lock.
_build_guard = threading.Lock()
_build_locks: Dict[str, threading.Lock] = {}
# config hash -> number of failed builds; and the latest failure with its number.
_build_attempts: Dict[str, int] = {}
_build_failures: Dict[str, Tuple[int, BaseException]] = {}


def get_client_config_hash(aws_profile: str, region: str, model_id: str) -> str:
    """Generate a stable hash for client configuration to enable reuse."""
    config_string = f"{aws_profile}_{region}_{model_id}"
    return hashlib.md5(config_string.encode()).hexdigest()[:8]


def get_persistent_bedrock_client(
    aws_profile: str,
    region: str,
    model_id: str,
    model_config: Optional[Dict[str, Any]] = None,
) -> Any:
    """
    Get or create a persistent Bedrock client for the given configuration.

    Reuses existing clients when the (profile, region, model_id) triple
    matches a previously created client.  New clients are wrapped with
    CustomBedrockClient (for model-config-aware request building) and
    ThrottleSafeBedrock (for transparent retry on 429s).
    """
    global _current_config_hash

    from app.utils.aws_utils import get_current_region

    # Callers read the region from ModelManager state, which is None until a
    # model init has run. boto3 only self-resolves from AWS_DEFAULT_REGION or
    # the profile, so None reaches bedrock-runtime as NoRegionError for users
    # without either. Resolve it here so no caller can pass None through.
    if not region:
        region = get_current_region()

    config_hash = get_client_config_hash(aws_profile, region, model_id)

    cached = _client_cache.get(config_hash)
    if cached is not None:
        logger.debug(f"Reusing persistent Bedrock client for {aws_profile}/{region}/{model_id}")
        return cached

    # One build per configuration at a time.  Task Card tasks and delegates
    # construct their executors together; without this every one of them
    # missed the cache at once and built its own session, STS client and
    # bedrock-runtime client (stall report of 2026-12-21: 21 default-executor
    # workers in botocore's loader, five "Authenticated as" lines in a row).
    # The callers that waited on a build that failed get its error instead
    # of each retrying it in turn; a caller that arrives later tries again.
    with _build_guard:
        lock = _build_locks.setdefault(config_hash, threading.Lock())
        failed_before = _build_attempts.get(config_hash, 0)
    with lock:
        cached = _client_cache.get(config_hash)
        if cached is not None:
            logger.debug(f"Reusing persistent Bedrock client for {aws_profile}/{region}/{model_id}")
            return cached
        failure = _build_failures.get(config_hash)
        if failure is not None and failure[0] > failed_before:
            raise failure[1]
        try:
            client = _build_client(aws_profile, region, model_id, model_config)
        except Exception as exc:
            with _build_guard:
                n = _build_attempts.get(config_hash, 0) + 1
                _build_attempts[config_hash] = n
                _build_failures[config_hash] = (n, exc)
            raise
        _client_cache[config_hash] = client
        _build_failures.pop(config_hash, None)
        _current_config_hash = config_hash
        return client


def _build_client(aws_profile: str, region: str, model_id: str,
                  model_config: Optional[Dict[str, Any]]) -> Any:
    """A new wrapped bedrock-runtime client: a boto3 session, the STS
    identity check with its retries, then the client.  The caller holds the
    configuration's build lock and stores the result."""
    from app.utils.aws_utils import ThrottleSafeBedrock, create_fresh_boto3_session
    from app.utils.custom_bedrock import CustomBedrockClient

    logger.info(f"Creating new persistent Bedrock client for {aws_profile}/{region}/{model_id}")

    session = create_fresh_boto3_session(profile_name=aws_profile)

    # Credential check with retry for transient failures
    from botocore.config import Config as BotoConfig
    sts = session.client(
        "sts", region_name=region,
        config=BotoConfig(connect_timeout=5, read_timeout=5),
    )
    max_retries, retry_delays = 2, [0.5, 1.0]
    for attempt in range(max_retries):
        try:
            identity = sts.get_caller_identity()
            logger.info(f"Authenticated as: {identity.get('Arn', 'Unknown')}")
            break
        except Exception as cred_error:
            err = str(cred_error)
            is_transient = any(s in err for s in [
                "Unable to locate credentials", "Could not connect",
                "Temporary failure", "timed out", "ConnectTimeoutError",
            ])
            is_permanent = any(s in err for s in [
                "InvalidClientTokenId", "ExpiredToken", "InvalidToken",
            ])
            if is_transient and not is_permanent and attempt < max_retries - 1:
                time.sleep(retry_delays[attempt])
            else:
                from app.utils.custom_exceptions import (
                    KnownCredentialException, ProviderUnreachableException)
                from app.utils.infra_errors import is_network_failure_text
                # When creds are simply absent (vs expired/invalid), surface the
                # full multi-provider setup guide instead of a raw boto3 error.
                if "Unable to locate credentials" in err:
                    from app.utils.provider_detection import build_setup_help
                    msg = build_setup_help()
                elif is_network_failure_text(f"{type(cred_error).__name__}: {err}"):
                    # STS was never reached (DNS, refused, connect timeout).
                    # This is an outage, not a credential problem, so it must
                    # not say "credentials": the stream classifier and the
                    # frontend both key on that word to show the
                    # re-authenticate banner.
                    msg = (
                        f"Cannot reach AWS STS at sts.{region}.amazonaws.com "
                        f"(DNS or network failure, not an authentication problem). "
                        f"Check your network or VPN connection and retry. "
                        f"Underlying error: {cred_error}"
                    )
                    raise ProviderUnreachableException(msg, is_server_startup=False)
                else:
                    msg = f"AWS credentials check failed: {cred_error}"
                raise KnownCredentialException(msg, is_server_startup=False)

    # Every stream of this configuration goes through this one client, and
    # the stream pool (bedrock-io, app/providers/bedrock.py) is sized by
    # BEDROCK_THREAD_POOL_SIZE.  urllib3 does not block on a full pool: a
    # stream beyond max_pool_connections opens a TLS connection and discards
    # it afterwards.  Keep one per stream worker so they are reused.  Read
    # from the environment here because this module must not import providers.
    pool_size = max(25, int(os.environ.get("BEDROCK_THREAD_POOL_SIZE", "256")))
    bedrock_client = session.client(
        "bedrock-runtime", region_name=region,
        config=BotoConfig(
            read_timeout=300, max_pool_connections=pool_size,
            retries={"max_attempts": 2, "mode": "adaptive"},
        ),
    )

    custom_client = CustomBedrockClient(bedrock_client, model_config=model_config)
    return ThrottleSafeBedrock(custom_client)


def clear_cache() -> None:
    """Reset the client cache (used by ModelManager._reset_state)."""
    global _current_config_hash
    _client_cache.clear()
    with _build_guard:
        _build_attempts.clear()
        _build_failures.clear()
    _current_config_hash = None
