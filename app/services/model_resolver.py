"""
Lightweight service model resolver.

Maps (endpoint, service_category) → a callable that performs a simple
text-in / text-out completion.  Used by subsystems that need a cheap
model call (memory extraction, summarization, classification) without
coupling to a specific provider.

Resolution order for each service category:
  1. Environment variable override (ZIYA_{CATEGORY}_MODEL)
  2. Plugin-registered ServiceModelProvider config
  3. Endpoint-aware default (Nova Lite for Bedrock, Flash Lite for
     Google, GPT-4.1-mini for OpenAI, Haiku for Anthropic)
  4. Fallback: primary model (expensive, last resort)

Adding a new endpoint:
  - Add an entry to _ENDPOINT_DEFAULTS
  - Add a _create_*_client function
  - Register it in _CLIENT_FACTORIES
"""

import os
import json
from typing import Any, Callable, Dict, Optional

from app.utils.logging_utils import logger

from app.config.env_registry import ziya_env

# Default lightweight models per endpoint, per service category.
# "default" key is the fallback for any category not explicitly listed.
# Built dynamically from models_config.DEFAULT_SERVICE_MODELS so
# model IDs are centralized in one place, not duplicated here.
def _build_endpoint_defaults() -> Dict[str, Dict[str, Dict[str, Any]]]:
    try:
        from app.config.models_config import DEFAULT_SERVICE_MODELS
    except ImportError:
        DEFAULT_SERVICE_MODELS = {}

    result: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for endpoint, model_id in DEFAULT_SERVICE_MODELS.items():
        entry: Dict[str, Any] = {"model_id": model_id}
        if endpoint == "bedrock":
            entry["region"] = "us-east-1"
        result[endpoint] = {"default": entry}

    # Apply category-specific overrides (e.g. memory_extraction → Haiku)
    try:
        from app.config.models_config import SERVICE_MODEL_OVERRIDES
    except ImportError:
        SERVICE_MODEL_OVERRIDES = {}

    for category, ep_map in SERVICE_MODEL_OVERRIDES.items():
        for endpoint, model_id in ep_map.items():
            if endpoint not in result:
                result[endpoint] = {}
            entry = {"model_id": model_id}
            if endpoint == "bedrock":
                entry["region"] = "us-east-1"
            result[endpoint][category] = entry

    return result

_ENDPOINT_DEFAULTS = _build_endpoint_defaults()


def _tier_category_config(
    category: str, endpoint: str, region: str,
) -> Optional[Dict[str, Any]]:
    """Resolve a tier-declared service category (SERVICE_MODEL_TIERS)
    to a concrete model_id on *endpoint*, or None when the category is
    not tier-declared or nothing resolves.

    Bridges the two model namespaces: resolve_tier_model returns a
    model NAME from MODEL_CONFIGS (the interactive registry), while
    the bare service clients here need the raw model_id.  An endpoint
    with no MODEL_CONFIGS table falls back to bedrock — and reports
    bedrock — for the same model-id/client pairing reason documented
    on the endpoint-default fallback in resolve_service_model.
    """
    try:
        from app.config.models_config import (
            MODEL_CONFIGS, SERVICE_MODEL_TIERS, resolve_tier_model,
        )
    except ImportError:
        return None
    tier = SERVICE_MODEL_TIERS.get(category)
    if not tier:
        return None
    resolved_endpoint = endpoint if endpoint in MODEL_CONFIGS else "bedrock"
    name = resolve_tier_model(resolved_endpoint, tier)
    entry = MODEL_CONFIGS.get(resolved_endpoint, {}).get(name) or {}
    model_id = entry.get("model_id")
    if isinstance(model_id, dict):
        # Regionalized id ({us, global, ...}): prefer the us profile,
        # else any — same handling shape as _unsupported_params walk.
        model_id = model_id.get("us") or next(iter(model_id.values()), "")
    if not model_id:
        return None
    return {
        "endpoint": resolved_endpoint,
        "model_id": model_id,
        "region": region,
    }


def _local_service_model(endpoint: str, region: str) -> Optional[Dict[str, Any]]:
    """Service model for a local endpoint, or None if ``endpoint`` is not one.

    Prefers the model the conversation is already running (ZIYA_MODEL) when
    the server lists it.  A local server holds one large model at a time:
    asking it for a different one -- the server's default, which is just
    its first listed model -- forces a load that evicts the chat model, and
    the next chat turn either reloads it or, on a Mac near its memory
    ceiling, fails with a 507.  Observed 2026-10-19 on oMLX: memory triage
    after turn 1 loaded GLM-5.3 (103 GB), evicting the 94 GB Qwen the user
    was chatting with; turn 2 could not load it back.  The default is only
    for a ZIYA_MODEL the server does not list.

    Runs before the tier step so a tier-declared category (improve_judge)
    does not round to that same server default.
    """
    from app.utils.local_models import is_local_endpoint
    if not is_local_endpoint(endpoint):
        return None
    # local-<runtime> ids are registered at runtime, after this module's
    # table was built; read the live tables for that server.
    from app.utils.local_models import register_local_endpoints, resolve_local_alias
    from app.config.models_config import DEFAULT_SERVICE_MODELS, MODEL_CONFIGS
    register_local_endpoints()
    ep = resolve_local_alias(endpoint)
    active = os.environ.get("ZIYA_MODEL")
    mid = active if active and active in MODEL_CONFIGS.get(ep, {}) else DEFAULT_SERVICE_MODELS.get(ep)
    if not mid:
        return None
    return {"endpoint": ep, "model_id": mid, "region": region}


def resolve_service_model(
    category: str = "default",
) -> Dict[str, Any]:
    """Resolve the model config for a service category.

    Returns a dict with at minimum:
      - endpoint: str (bedrock, google, openai, anthropic)
      - model_id: str
      - region: str (for bedrock)

    The caller uses this to create the appropriate client.
    """
    endpoint = ziya_env("ZIYA_ENDPOINT")

    # 1. Check explicit env var override: ZIYA_{CATEGORY}_MODEL
    env_model = os.environ.get(f"ZIYA_{category.upper()}_MODEL")
    env_region = os.environ.get(
        f"ZIYA_{category.upper()}_REGION",
        os.environ.get("AWS_REGION", "us-east-1"),
    )
    # Allow overriding the endpoint per-service too
    env_endpoint = os.environ.get(f"ZIYA_{category.upper()}_ENDPOINT", endpoint)

    if env_model:
        return {
            "endpoint": env_endpoint,
            "model_id": env_model,
            "region": env_region,
        }

    # 2. Check plugin-registered ServiceModelProvider
    try:
        from app.plugins import get_all_service_model_providers
        for provider in get_all_service_model_providers():
            config = provider.get_service_model_config()
            if category in config:
                cat_config = config[category]
                return {
                    "endpoint": cat_config.get("endpoint", endpoint),
                    "model_id": cat_config.get("model", cat_config.get("model_id", "")),
                    "region": cat_config.get("region", env_region),
                }
    except Exception:
        pass  # No plugin system or no providers

    # 2.4 Local endpoint: the chat's own model, before the tier step --
    # see _local_service_model for why.
    local_cfg = _local_service_model(endpoint, env_region)
    if local_cfg is not None:
        return local_cfg

    # 2.5 Tier-declared category (SERVICE_MODEL_TIERS): resolve the
    # portable rung through the same per-model tier tags that
    # TaskScope.model_tier uses, so the category follows the endpoint's
    # tier assignments as models are added/retired instead of pinning a
    # literal id that rots.  Sits BELOW env and plugin deliberately —
    # those are user/org intervention points and must keep winning.
    tier_cfg = _tier_category_config(category, endpoint, env_region)
    if tier_cfg is not None:
        return tier_cfg

    # 3. Endpoint-aware default
    # An endpoint with no service-model table of its own falls back to
    # Bedrock's — and must report the BEDROCK endpoint alongside it. Keeping
    # the caller's endpoint here pairs a Bedrock model ID with a non-Bedrock
    # client (e.g. POSTing 'us.amazon.nova-lite-v1:0' to api.meta.ai), which
    # fails on every service call. The endpoint and the model ID have to come
    # from the same table.
    resolved_endpoint = endpoint if endpoint in _ENDPOINT_DEFAULTS else "bedrock"
    ep_defaults = _ENDPOINT_DEFAULTS[resolved_endpoint]
    cat_defaults = ep_defaults.get(category, ep_defaults.get("default", {}))

    return {
        "endpoint": resolved_endpoint,
        "model_id": cat_defaults.get("model_id", ""),
        "region": cat_defaults.get("region", env_region),
    }


async def call_service_model(
    category: str,
    system_prompt: str,
    user_message: str,
    max_tokens: int = 2048,
    temperature: float = 0.2,
) -> str:
    """Call a lightweight service model and return the text response.

    This is the main entry point for subsystems that need a cheap
    model call. Handles endpoint routing transparently.
    """
    config = resolve_service_model(category)
    ep = config["endpoint"]

    # An outage (credentials, network, throttling) is raised as a typed
    # BaseException so callers cannot mistake it for a model answer: the
    # memory pipeline's ``except Exception`` fallbacks (AGREES / ADD / no
    # dedup) used to fire on expired credentials.  See app/utils/infra_errors.
    from app.utils.infra_errors import ServiceInfraError, is_infra_error
    try:
        if ep == "bedrock":
            return await _call_bedrock(config, system_prompt, user_message, max_tokens, temperature)
        elif ep == "google":
            return await _call_google(config, system_prompt, user_message, max_tokens, temperature)
        elif ep == "anthropic":
            return await _call_anthropic(config, system_prompt, user_message, max_tokens, temperature)
        elif ep in ("openai", "zai", "meta", "local"):
            return await _call_openai_compatible(config, system_prompt, user_message, max_tokens, temperature)
        elif ep.startswith("local-"):
            return await _call_openai_compatible(config, system_prompt, user_message, max_tokens, temperature)
        else:
            logger.warning(f"ServiceModelResolver: unknown endpoint '{ep}', falling back to bedrock")
            return await _call_bedrock(config, system_prompt, user_message, max_tokens, temperature)
    except Exception as e:
        if is_infra_error(e):
            raise ServiceInfraError(e, where=f"call_service_model[{category}]") from e
        raise


def _unsupported_params_for_model_id(model_id: str) -> set:
    """Look up which inference parameters a model rejects, by model id.

    Some models (e.g. Opus 4.7) reject sampling parameters with a 400
    ValidationException.  The list is declared on the per-model entry
    in MODEL_CONFIGS as ``unsupported_parameters``.  Walk the config
    looking for an entry whose ``model_id`` matches (handling both
    bare-string and {us,eu} dict forms).  Used by every service path.
    """
    try:
        from app.config.models_config import MODEL_CONFIGS
    except ImportError:
        return set()
    for endpoint_cfg in MODEL_CONFIGS.values():
        for entry in endpoint_cfg.values():
            mid = entry.get("model_id")
            if isinstance(mid, dict):
                if model_id in mid.values():
                    return set(entry.get("unsupported_parameters", []))
            elif mid == model_id:
                return set(entry.get("unsupported_parameters", []))
    return set()


# Service-call Bedrock clients, one per (profile, region).  Separate from
# app/providers/bedrock_client_cache.py (the interactive clients, keyed per
# profile/region/model_id and wrapped with CustomBedrockClient): nothing on
# this path binds a model to the client -- modelId, inferenceConfig and the
# service tier are per-converse() arguments -- so one client serves every
# model and conversation on the same profile and region.  boto3 clients are
# thread-safe; the Session that builds one is not, so each Session is used
# only under the lock to create its client and is never shared afterwards.
import threading as _threading

_SERVICE_CLIENTS: Dict[tuple, Any] = {}
_SERVICE_CLIENTS_LOCK = _threading.Lock()


def _service_bedrock_client(profile: str, region: str) -> Any:
    """Cached bedrock-runtime client for service calls.  Blocking: botocore
    scans its data directories and reads credential files, so call it via
    asyncio.to_thread."""
    key = (profile, region)
    with _SERVICE_CLIENTS_LOCK:
        client = _SERVICE_CLIENTS.get(key)
        if client is None:
            import boto3
            from botocore.config import Config as BotoConfig
            client = boto3.Session(profile_name=profile).client(
                "bedrock-runtime",
                region_name=region,
                # Shared by concurrent service calls; botocore's default pool
                # of 10 would discard connections under parallel extraction.
                config=BotoConfig(read_timeout=30, max_pool_connections=25,
                                  retries={"max_attempts": 2, "mode": "adaptive"}),
            )
            _SERVICE_CLIENTS[key] = client
        return client


def _drop_service_bedrock_client(profile: str, region: str, client: Any) -> None:
    """Evict ``client`` if it is still the cached one (another call may
    already have replaced it)."""
    with _SERVICE_CLIENTS_LOCK:
        if _SERVICE_CLIENTS.get((profile, region)) is client:
            del _SERVICE_CLIENTS[(profile, region)]


def clear_service_client_cache() -> None:
    with _SERVICE_CLIENTS_LOCK:
        _SERVICE_CLIENTS.clear()


async def _call_bedrock(config, system_prompt, user_message, max_tokens, temperature) -> str:
    """Call via Bedrock Converse API."""
    import asyncio

    profile = os.environ.get("ZIYA_AWS_PROFILE") or os.environ.get("AWS_PROFILE", "default")
    region = config.get("region", "us-east-1")

    # Client construction scans botocore's data directories and reads
    # credential files; the stall watchdog caught that on the event loop.
    client = await asyncio.to_thread(_service_bedrock_client, profile, region)
    unsupported = _unsupported_params_for_model_id(config["model_id"])
    inference_config: dict = {"maxTokens": max_tokens}
    if "temperature" not in unsupported:
        inference_config["temperature"] = temperature

    # Inside a Task Card run, request the discounted Flex tier (see
    # app.utils.service_tier).  Empty outside a run or once this model
    # has rejected the tier in this process.
    from app.utils import service_tier as _service_tier
    tier_kwargs = _service_tier.converse_kwargs(config["model_id"])

    # Run synchronous boto3 call in a thread to avoid blocking the event loop.
    # Without this, background memory extraction starves all other coroutines.
    async def _converse(c, extra):
        return await asyncio.to_thread(
            c.converse,
            modelId=config["model_id"],
            system=[{"text": system_prompt}],
            messages=[{"role": "user", "content": [{"text": user_message}]}],
            inferenceConfig=inference_config,
            **extra,
        )

    async def _send(extra):
        # A cached client keeps the credentials it was built with, so a
        # refresh written to ~/.aws/credentials (ada) is not seen until it is
        # rebuilt.  On an auth failure, rebuild once from a fresh Session.
        nonlocal client
        try:
            return await _converse(client, extra)
        except Exception as e:
            from app.utils.infra_errors import infra_kind
            if infra_kind(e) != "authentication_error":
                raise
            _drop_service_bedrock_client(profile, region, client)
            client = await asyncio.to_thread(_service_bedrock_client, profile, region)
            return await _converse(client, extra)

    try:
        response = await _send(tier_kwargs)
    except Exception as e:
        if not (tier_kwargs and _service_tier.is_service_tier_unsupported_error(str(e))):
            raise
        # Tier rejection is per model: remember it and retry once at standard.
        _service_tier.mark_unsupported(config["model_id"], tier_kwargs["serviceTier"]["type"])
        response = await _send({})
    return _extract_converse_text(response)


async def _call_google(config, system_prompt, user_message, max_tokens, temperature) -> str:
    """Call via Google GenAI SDK (google-genai)."""
    try:
        from google import genai
        from google.genai import types
        import asyncio
        from app.providers.google_direct import _get_or_create_client
        from app.utils.provider_detection import resolve_credential

        api_key = resolve_credential("google")
        client = _get_or_create_client(genai, api_key)
        gen_config = types.GenerateContentConfig(
            system_instruction=system_prompt or None,
            max_output_tokens=max_tokens,
            temperature=temperature,
        )
        response = await asyncio.to_thread(
            client.models.generate_content,
            model=config["model_id"],
            contents=user_message,
            config=gen_config,
        )
        return response.text or ""
    except ImportError:
        logger.warning("google-genai not installed, falling back to bedrock")
        return await _call_bedrock(config, system_prompt, user_message, max_tokens, temperature)


async def _call_anthropic(config, system_prompt, user_message, max_tokens, temperature) -> str:
    """Call via the native Anthropic SDK (anthropic direct)."""
    try:
        import asyncio
        import anthropic
        from app.utils.provider_detection import resolve_credential

        api_key = resolve_credential("anthropic")
        client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
        kwargs: Dict[str, Any] = {
            "model": config["model_id"],
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": user_message}],
        }
        if system_prompt:
            kwargs["system"] = system_prompt
        if "temperature" not in _unsupported_params_for_model_id(config["model_id"]):
            kwargs["temperature"] = temperature
        response = await asyncio.to_thread(client.messages.create, **kwargs)
        parts = [
            getattr(block, "text", "")
            for block in (getattr(response, "content", None) or [])
            if getattr(block, "type", None) == "text"
        ]
        return "".join(parts)
    except ImportError:
        logger.warning("anthropic SDK not installed, falling back to bedrock")
        return await _call_bedrock(config, system_prompt, user_message, max_tokens, temperature)


async def _call_openai_compatible(config, system_prompt, user_message, max_tokens, temperature) -> str:
    """Call via OpenAI-compatible API (OpenAI, z.ai, Meta, and local servers)."""
    extra_kwargs: Dict[str, Any] = {}
    try:
        import asyncio
        from openai import OpenAI
        # z.ai / Meta / local servers need explicit base URLs and keys;
        # OpenAI reads OPENAI_API_KEY from the environment.
        # Keys come from the credential registry (app.utils.provider_detection)
        # so this third copy of the alias chain cannot drift from the others.
        from app.utils.provider_detection import resolve_credential
        if config.get("endpoint") == "zai":
            client = OpenAI(
                api_key=resolve_credential("zai"),
                base_url=os.environ.get("ZAI_BASE_URL", "https://api.z.ai/api/paas/v4"),
            )
        elif config.get("endpoint") == "meta":
            client = OpenAI(
                api_key=resolve_credential("meta"),
                base_url=os.environ.get("META_BASE_URL", "https://api.meta.ai/v1"),
            )
        elif str(config.get("endpoint", "")).startswith("local"):
            from app.utils.local_models import (
                local_endpoint_base_url, resolve_local_alias,
                local_endpoint_api_key, discover_and_apply,
            )
            ep = resolve_local_alias(config["endpoint"])
            client = OpenAI(
                api_key=local_endpoint_api_key(ep),
                base_url=local_endpoint_base_url(ep),
            )
            discover_and_apply(config["model_id"], endpoint=ep)
            from app.config.models_config import MODEL_CONFIGS
            envelope = MODEL_CONFIGS.get(ep, {}).get(config["model_id"], {}).get("request_extra_body")
            if isinstance(envelope, dict):
                extra_kwargs["extra_body"] = envelope
        else:
            client = OpenAI()  # Uses OPENAI_API_KEY from env
        # Mirror _call_bedrock: never send temperature to a model that
        # declares it unsupported.  Without this every OpenAI service call
        # (memory extraction, intent judge) 400s on gpt-5.5 / 6.x.
        if "temperature" not in _unsupported_params_for_model_id(config["model_id"]):
            extra_kwargs["temperature"] = temperature
        # GPT-5.x / 6.x reject `max_tokens`; the openai endpoint declares the
        # name it wants (ENDPOINT_DEFAULTS["openai"]["max_tokens_param"]).
        from app.config.models_config import ENDPOINT_DEFAULTS
        max_tokens_key = (ENDPOINT_DEFAULTS.get(config.get("endpoint"), {})
                          .get("max_tokens_param") or "max_tokens")
        extra_kwargs[max_tokens_key] = max_tokens
        response = await asyncio.to_thread(
            client.chat.completions.create,
            model=config["model_id"],
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            **extra_kwargs,
        )
        return response.choices[0].message.content or ""
    except ImportError:
        logger.warning("openai SDK not installed, falling back to bedrock")
        return await _call_bedrock(config, system_prompt, user_message, max_tokens, temperature)


def _extract_converse_text(response: dict) -> str:
    """Extract text from a Bedrock Converse API response."""
    text = ""
    for block in response.get("output", {}).get("message", {}).get("content", []):
        if "text" in block:
            text += block["text"]
    return text
