"""
Model configuration and management routes.

Extracted from server.py during Phase 3 refactoring.
Contains all /api/* model configuration endpoints.
"""
import asyncio
import json
import os
import logging

from fastapi import APIRouter, HTTPException, Request, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from typing import Dict, Any, Optional, List

from app.agents.models import ModelManager
from app.config import models_config as config
from app.config.models_config import DEFAULT_MAX_OUTPUT_TOKENS
from app.config.app_config import DEFAULT_PORT
from app.utils.logging_utils import logger

router = APIRouter(tags=["models"])

class SetModelRequest(BaseModel):
    model_config = {"extra": "allow"}
    model_id: str

class ModelSettingsRequest(BaseModel):
    # extra="ignore": unknown fields are dropped rather than retained. With the
    # old extra="allow", any JSON key flowed through model_dump() into
    # os.environ as ZIYA_<KEY>, letting an unauthenticated caller inject policy
    # vars (ZIYA_ALLOW_ALL_ENDPOINTS, ZIYA_RETENTION_DAYS, ...).
    model_config = {"extra": "ignore"}
    temperature: float = Field(default=0.3, ge=0, le=1)
    top_k: int = Field(default=15, ge=0, le=500)
    max_output_tokens: int = Field(default=DEFAULT_MAX_OUTPUT_TOKENS, ge=1)
    # Declared so the frontend's input-token control is actually persisted.
    # Optional (not defaulted to a number) so that a client which omits it
    # leaves the current value alone rather than resetting it: the handler
    # only writes ZIYA_MAX_INPUT_TOKENS when a value is supplied. Clamped
    # against the running model's real ceiling in the handler, since the
    # ceiling is per-model and cannot be expressed as a static Field bound.
    max_input_tokens: Optional[int] = Field(default=None, ge=1)
    thinking_mode: bool = Field(default=False)
    # How much reasoning streams back when thinking is on; the honest option
    # set per model comes from /api/model-capabilities (thinking_options).
    thinking_display: Optional[str] = Field(default=None, pattern='^(quiet|summary|full)$')
    thinking_level: Optional[str] = Field(default=None, pattern='^(low|medium|high)$')
    thinking_effort: Optional[str] = Field(default=None, pattern='^(low|medium|high|xhigh|max)$')

@router.get('/api/available-models')
def get_available_models(endpoint: Optional[str] = None):
    """Get list of available models for the current endpoint."""
    endpoint = endpoint or os.environ.get("ZIYA_ENDPOINT", "bedrock")

    # Endpoint restriction from enterprise config.
    # ZIYA_ALLOW_ALL_ENDPOINTS=1 bypasses the policy for dev/testing.
    if os.environ.get("ZIYA_ALLOW_ALL_ENDPOINTS") != "1":
        try:
            from app.plugins import get_allowed_endpoints
            allowed_endpoints = get_allowed_endpoints()
            if allowed_endpoints is not None and endpoint not in allowed_endpoints:
                logger.warning(f"Endpoint '{endpoint}' not in policy list {allowed_endpoints}, using first allowed")
                endpoint = allowed_endpoints[0]
        except (ImportError, RuntimeError, OSError):
            pass  # Plugin system unavailable

    # Personal model allowlist from ~/.ziya/models.json
    try:
        from app.config.models_config import get_user_allowed_models
        user_allowed = get_user_allowed_models()
    except (ImportError, RuntimeError, OSError):
        user_allowed = None

    try:
        from app.utils.local_models import is_local_endpoint
        if is_local_endpoint(endpoint):
            # A local endpoint's catalog is whatever its server reports, not
            # the import-time placeholder; register (memoised) and resolve
            # the alias before listing.  The picker is the one place a
            # stale scan is wrong (models added to the server, a different
            # one loaded), so ask for one no older than SCAN_UI_MAX_AGE_S;
            # the other requests this modal open makes reuse it.
            try:
                from app.utils.local_models import (
                    SCAN_UI_MAX_AGE_S, register_local_endpoints, resolve_local_alias,
                )
                register_local_endpoints(max_age=SCAN_UI_MAX_AGE_S)
                endpoint = resolve_local_alias(endpoint)
            except Exception as e:
                logger.warning(f"local endpoint registration failed: {e}")
        models = []
        for name, config in ModelManager.MODEL_CONFIGS[endpoint].items():
            if user_allowed is not None and name not in user_allowed:
                continue
            model_id = config.get("model_id", name)
            
            # For region-specific model IDs, use a simplified representation
            if isinstance(model_id, dict):
                # Use the first region's model ID as a representative
                representative_id = next(iter(model_id.values()))
                display_name = f"{name} ({representative_id})"
                
                # Add region information if available
                if "region" in config:
                    preferred_region = config["region"]
                    display_name = f"{name} ({representative_id}, {preferred_region})"
            else:
                display_name = f"{name} ({model_id})"
                
            # Always include all models regardless of region
            models.append({
                "id": name,  # Use the alias as the ID for consistency
                "name": name,
                "alias": name,
                "display_name": display_name,
                "preferred_region": config.get("region", None),  # Include preferred region if available
                # Local servers only: whether the server holds this model in
                # memory now (None = not reported).  The picker marks and
                # sorts loaded models first.
                "loaded": config.get("loaded"),
            })
            
        # Log the models being returned
        logger.debug(f"Available models: {json.dumps(models)}")
        return models
    except Exception as e:
        logger.error(f"Error getting available models: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get('/api/endpoints')
def get_endpoints():
    """List the model endpoints this install is permitted to use.

    Powers the endpoint pulldown in the model config modal: the frontend
    cannot know the enterprise allowlist, so it has to be told. The list is
    clamped the same way get_available_models / set_model clamp it, so a
    policy-forbidden endpoint is never offered as a choice. Community
    builds have no restriction and get every configured endpoint;
    ZIYA_ALLOW_ALL_ENDPOINTS=1 bypasses the clamp for dev/testing.

    ``default_model`` is what the UI should select when the user switches
    to that endpoint, since aliases do not carry across endpoints.

    ``available`` reports whether that endpoint has credentials, read from
    the startup snapshot in app.utils.provider_detection (no per-request
    filesystem probe). Unavailable endpoints are still listed — with a
    ``hint`` naming the variable to set — rather than hidden, so the user
    can see that e.g. Google exists and what it needs, instead of the
    option silently not being there.

    Local servers appear one per running server (``local-dwarfstar``,
    ``local-ollama``) with a ``label`` for display; the bare ``local`` alias
    is listed only when no server answered, so it can show as unavailable.
    """
    active = os.environ.get("ZIYA_ENDPOINT", config.DEFAULT_ENDPOINT)
    try:
        from app.utils.local_models import (
            SCAN_UI_MAX_AGE_S, register_local_endpoints, local_endpoint_label,
        )
        local_ids = register_local_endpoints(max_age=SCAN_UI_MAX_AGE_S)
    except Exception as e:
        logger.warning(f"local endpoint registration failed: {e}")
        local_ids, local_endpoint_label = [], (lambda _ep: None)  # noqa: E731
    names = list(ModelManager.MODEL_CONFIGS.keys())
    if local_ids:
        names = [n for n in names if n != "local"]

    if os.environ.get("ZIYA_ALLOW_ALL_ENDPOINTS") != "1":
        try:
            from app.plugins import get_allowed_endpoints
            allowed = get_allowed_endpoints()
            if allowed is not None:
                names = [n for n in names if n in allowed]
        except (ImportError, RuntimeError, OSError):
            pass  # Plugin system unavailable — no restriction to apply

    try:
        from app.utils.provider_detection import (
            get_availability, missing_credential_hint,
        )
        availability = get_availability()
    except (ImportError, RuntimeError, OSError):
        availability = {}
        missing_credential_hint = lambda _ep: None  # noqa: E731

    endpoints = []
    for name in names:
        # Absent from the snapshot => unknown, not unavailable. Reporting
        # unknown as False would grey out a working endpoint.
        avail = availability.get(name, True)
        endpoints.append({
            "id": name,
            "label": local_endpoint_label(name) if name.startswith("local") else None,
            "default_model": ModelManager.DEFAULT_MODELS.get(name),
            "model_count": len(ModelManager.MODEL_CONFIGS.get(name, {})),
            "available": avail,
            "hint": None if avail else missing_credential_hint(name),
        })

    return {
        "active": active,
        "endpoints": endpoints,
    }

def _endpoint_aliases(endpoint: str) -> Dict[str, str]:
    """Short names of an endpoint's models that point at a configured entry."""
    from app.config.models_config import MODEL_ALIASES
    models = ModelManager.MODEL_CONFIGS.get(endpoint, {})
    return {a: t for a, t in MODEL_ALIASES.get(endpoint, {}).items() if t in models}


@router.get('/api/model-tiers')
def get_model_tiers(endpoint: Optional[str] = None):
    """List the portable model tiers and what each resolves to on an endpoint.

    Powers the Task Card / delegate model-tier picker: the six portable
    rungs (xsmall … frontier) plus, for the given endpoint, the concrete
    model name each currently resolves to via resolve_tier_model. A tier
    with no exactly-tagged model still resolves (to the nearest defined
    rung) — ``exact`` flags whether the resolution came from a model
    literally tagged with that tier or from the nearest-rung fallback, so
    the UI can distinguish "small = nova-lite" from "medium ≈ sonnet5".
    """
    endpoint = endpoint or os.environ.get("ZIYA_ENDPOINT", "bedrock")

    # PenPal #123 [CWE-200]: clamp a caller-supplied endpoint to the
    # enterprise allowlist, mirroring get_available_models / set_model. This
    # read route accepts an ?endpoint= param, so without the clamp a caller
    # could enumerate the tier->model resolution for a policy-forbidden
    # endpoint. Community builds return None (no restriction) so this is a
    # no-op there; ZIYA_ALLOW_ALL_ENDPOINTS=1 bypasses for dev/testing.
    if os.environ.get("ZIYA_ALLOW_ALL_ENDPOINTS") != "1":
        try:
            from app.plugins import get_allowed_endpoints
            allowed_endpoints = get_allowed_endpoints()
            if allowed_endpoints is not None and endpoint not in allowed_endpoints:
                logger.warning(f"Endpoint '{endpoint}' not in policy list {allowed_endpoints}, using first allowed")
                endpoint = allowed_endpoints[0]
        except (ImportError, RuntimeError, OSError):
            pass  # Plugin system unavailable
    try:
        from app.config.models_config import (
            MODEL_TIER_NAMES, resolve_tier_model, MODEL_CONFIGS,
        )
        endpoint_models = MODEL_CONFIGS.get(endpoint, {})
        # tier -> first model literally tagged with it (exact match).
        tagged: Dict[str, str] = {}
        for name, cfg in endpoint_models.items():
            t = cfg.get("tier")
            if t and t not in tagged:
                tagged[t] = name
        tiers = []
        for tier in MODEL_TIER_NAMES:
            resolved = resolve_tier_model(endpoint, tier)
            tiers.append({
                "tier": tier,
                "resolved_model": resolved,
                "exact": tier in tagged,
            })
        return {"endpoint": endpoint, "tiers": tiers}
    except Exception as e:
        logger.error(f"Error getting model tiers: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

def _developer_mode_enabled() -> bool:
    """Whether this server runs in developer mode (design/developer-mode.md)."""
    try:
        from app.utils import developer_mode
        return developer_mode.enabled()
    except Exception:  # noqa: BLE001 -- unreadable means off
        return False


def _flight_recorder_enabled() -> bool:
    """ZIYA_FLIGHT_RECORDER, as frontend/src/utils/flightRecorder.ts reads it."""
    from app.utils.client_flight import enabled
    return enabled()


@router.get('/api/config')
def get_config():
    """Get application configuration for frontend."""
    # Base config from environment
    # Cache the merged config to avoid re-reading plugin files on every poll.
    # Invalidated only on model change or explicit refresh.
    if not hasattr(get_config, '_cache'):
        get_config._cache = None

    if get_config._cache is not None:
        return get_config._cache
    from app.utils.version_util import get_current_version
    
    config = {
        'theme': os.environ.get('ZIYA_THEME', 'light'),
        'defaultModel': os.environ.get('ZIYA_MODEL'),
        'endpoint': os.environ.get('ZIYA_ENDPOINT', 'bedrock'),
        'port': int(os.environ.get('ZIYA_PORT', DEFAULT_PORT)),
        'mcpEnabled': os.environ.get('ZIYA_ENABLE_MCP', 'true').lower() in ('true', '1', 'yes'),
        'version': get_current_version(),
        'ephemeralMode': os.environ.get('ZIYA_EPHEMERAL_MODE', 'false').lower() in ('true', '1', 'yes'),
        'memoryEnabled': os.environ.get('ZIYA_ENABLE_MEMORY', '').lower() in ('true', '1', 'yes'),
        'developerMode': _developer_mode_enabled(),
        'flightRecorder': _flight_recorder_enabled(),
        'projectRoot': os.environ.get('ZIYA_USER_CODEBASE_DIR', os.getcwd()),
    }
    # Merge frontend config from active config providers
    try:
        from app.plugins import get_all_config_providers
        for provider in get_all_config_providers():
            logger.debug(f"Checking provider: {provider.provider_id}")
            if hasattr(provider, 'get_defaults'):
                defaults = provider.get_defaults()
                logger.debug(f"Provider {provider.provider_id} defaults keys: {defaults.keys()}")
                if 'frontend' in defaults:
                    logger.debug(f"Found frontend config in {provider.provider_id}: {defaults['frontend']}")
                    config['frontend'] = defaults['frontend']
    except Exception as e:
        logger.warning(f"Error loading frontend config from providers: {e}")
    
    get_config._cache = config
    return config

@router.get('/api/current-model')
def get_current_model():
    """Get detailed information about the currently active model."""
    try:
        logger.debug("Current model info request received")
        
        # Get model alias (name) from ModelManager
        model_alias = ModelManager.get_model_alias()
        
        # Get model ID and endpoint
        model_id = ModelManager.get_model_id()
        endpoint = os.environ.get("ZIYA_ENDPOINT", config.DEFAULT_ENDPOINT)
        
        # Get model settings through ModelManager
        model_settings = ModelManager.get_model_settings()

        # Get model config for token limits
        model_config = ModelManager.get_model_config(endpoint, model_alias)
        
        # Ensure model_settings has the correct token limits
        if "max_output_tokens" not in model_settings:
            model_settings["max_output_tokens"] = model_config.get("max_output_tokens", 4096)
        
        # Use extended context limit if supported, otherwise use standard token_limit
        base_token_limit = model_config.get("token_limit", 4096)
        if model_config.get("supports_extended_context"):
            base_token_limit = model_config.get("extended_context_limit", base_token_limit)
        
        if "max_input_tokens" not in model_settings:
            model_settings["max_input_tokens"] = base_token_limit
            
        # Ensure temperature and top_k have default values if not present
        model_settings["temperature"] = model_settings.get("temperature", 0.3)
        model_settings["top_k"] = model_settings.get("top_k", 15)
        
        # Get region information
        region = os.environ.get("AWS_REGION", ModelManager._state.get('aws_region', 'us-west-2'))
        
        # Format the actual model ID for display
        display_model_id = model_id
        if isinstance(model_id, dict):
            # If we're using a region-specific model ID, use the one for the current region
            if region.startswith('eu-') and 'eu' in model_id:
                display_model_id = model_id['eu']
            elif region.startswith('us-') and 'us' in model_id:
                display_model_id = model_id['us']
            else:
                # Use the first available region's model ID
                display_model_id = next(iter(model_id.values()))

        # Log the response we're sending
        logger.debug(f"Sending current model info: model_id={model_alias}, display_model_id={display_model_id}, settings={json.dumps(model_settings)}")
        
        logger.debug("Sending current model configuration:")
        logger.debug(f"  Model ID: {model_id}")
        logger.debug(f"  Display Model ID: {display_model_id}")
        logger.debug(f"  Model Alias: {model_alias}")
        logger.debug(f"  Endpoint: {endpoint}")
        logger.debug(f"  Region: {region}")
        logger.debug(f"  Settings: {model_settings}")

        # Return complete model information
        return {
            'model_id': model_alias,  # Use the alias (like "sonnet3.7") for model selection
            'model_alias': model_alias,  # Explicit alias field
            'actual_model_id': model_id,  # Full model ID object or string
            'display_model_id': display_model_id,  # Region-specific model ID for display
            'inference_endpoint': ModelManager._state.get('inference_endpoint'),  # Actual string sent to Bedrock
            'endpoint': endpoint,
            'region': region,
            'settings': model_settings,
            'token_limit': model_config.get("extended_context_limit" if model_config.get("supports_extended_context") else "token_limit", 4096),
            'ephemeral': os.environ.get("ZIYA_EPHEMERAL_MODE", "false").lower() in ("true", "1", "yes")
        }
    except Exception as e:
        logger.error(f"Error getting current model: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to get current model: {str(e)}")

@router.get('/api/model-id')
def get_model_id():
    """Get the model ID in a simplified format for the frontend."""
    # Always return the model alias (name) rather than the full model ID
    return {'model_id': ModelManager.get_model_alias()}

# Serializes model mutations: set_model and update_model_settings both
# mutate shared ZIYA_* env vars and ModelManager._state with manual rollback;
# concurrent requests would interleave and corrupt state.
_model_mutation_lock = asyncio.Lock()


@router.post('/api/set-model')
async def set_model(request: SetModelRequest):
    """Set the active model for the current endpoint."""
    async with _model_mutation_lock:
        return await _set_model_locked(request)


async def _set_model_locked(request: SetModelRequest):
    """Offload the synchronous model-change body to a worker thread.

    The reinitialization work below (ModelManager.initialize_model
    with force_reinit, agent chain/executor recreation) is CPU-bound and had
    been running directly on the event loop. A concurrent folder scan -- itself
    offloaded to a worker thread by commit a491a51 but still GIL-bound -- would
    then starve this event-loop-bound handler, so a model change appeared to
    hang until the scan finished. Running the body as a peer worker thread lets
    the two contend for the GIL cooperatively instead of blocking the loop.
    None of it may force a collection: gc.collect() holds the GIL for the
    whole pass, so it freezes the loop from a worker thread as well.
    Caller must hold _model_mutation_lock (still held across the offload).
    """
    return await asyncio.to_thread(_set_model_sync, request)


def _set_model_sync(request: SetModelRequest):
    """Synchronous body of set_model; caller must hold _model_mutation_lock."""
    
    try:
        model_id = request.model_id
        logger.info(f"Received model change request: {model_id}")

        # Enforce endpoint restriction from enterprise config providers
        if os.environ.get("ZIYA_ALLOW_ALL_ENDPOINTS") != "1":
            try:
                from app.plugins import get_allowed_endpoints
                allowed_endpoints = get_allowed_endpoints()
                if allowed_endpoints is not None:
                    target_endpoint = os.environ.get("ZIYA_ENDPOINT", "bedrock")
                    if target_endpoint not in allowed_endpoints:
                        raise HTTPException(
                            status_code=403,
                            detail=f"Endpoint '{target_endpoint}' is not permitted. Allowed: {allowed_endpoints}"
                        )
            except HTTPException:
                raise
            except (ImportError, RuntimeError, OSError):
                pass  # Plugin policy system unavailable

        # Enforce personal model allowlist from ~/.ziya/models.json
        try:
            from app.config.models_config import get_user_allowed_models
            user_allowed = get_user_allowed_models()
            if user_allowed is not None and isinstance(model_id, str) and model_id not in user_allowed:
                raise HTTPException(
                    status_code=403,
                    detail=f"Model '{model_id}' is not in your allowed model list."
                )
        except HTTPException:
            raise
        except (ImportError, RuntimeError, OSError):
            pass  # Model allowlist unavailable

        if not model_id:
            logger.error("Empty model ID provided")
            raise HTTPException(status_code=400, detail="Model ID is required")

        # Get current endpoint
        endpoint = os.environ.get("ZIYA_ENDPOINT", "bedrock")
        current_model = os.environ.get("ZIYA_MODEL")
        # _state always carries the 'aws_region' key (as None until Bedrock
        # init), so dict.get's default never fired; on a local endpoint with
        # no AWS_REGION this was None and .startswith() below raised 500.
        current_region = (os.environ.get("AWS_REGION")
                          or ModelManager._state.get('aws_region')
                          or 'us-west-1')

        logger.info(f"Current state - Endpoint: {endpoint}, Model: {current_model}")

        found_alias = None
        found_endpoint = None
        
        # Search through all endpoints and models to find the matching alias and its endpoint
        for ep, models in ModelManager.MODEL_CONFIGS.items():
            # Direct match by alias
            if model_id in models:
                found_alias = model_id
                found_endpoint = ep
                break
            # Search by model_id value
            for alias, model_config_item in models.items():
                config_model_id = model_config_item.get('model_id')
                
                # Case 1: Both are dictionaries - check if they match
                if isinstance(model_id, dict) and isinstance(config_model_id, dict):
                    # Check if dictionaries have the same structure and values
                    if model_id == config_model_id:
                        found_alias = alias
                        found_endpoint = ep
                        break
                    
                    # Check if any region-specific IDs match
                    # This handles partial matches where only some regions are specified
                    matching_regions = 0
                    for region in model_id:
                        if region in config_model_id and model_id[region] == config_model_id[region]:
                            matching_regions += 1
                    
                    # If we have at least one matching region and no mismatches
                    if matching_regions > 0 and all(
                        region not in config_model_id or model_id[region] == config_model_id[region]
                        for region in model_id
                    ):
                        found_alias = alias
                        found_endpoint = ep
                        break
                
                # Case 2: Direct string comparison
                elif model_id == config_model_id:
                    found_alias = alias
                    found_endpoint = ep
                    break
                
                # Case 3: String model_id matches one of the values in a dictionary config_model_id
                elif isinstance(model_id, str) and isinstance(config_model_id, dict):
                    if any(val == model_id for val in config_model_id.values()):
                        found_alias = alias
                        found_endpoint = ep
                        break
                
                # Case 4: Dictionary model_id contains a value that matches string config_model_id
                elif isinstance(model_id, dict) and isinstance(config_model_id, str):
                    if any(val == config_model_id for val in model_id.values()):
                        found_alias = alias
                        found_endpoint = ep
                        break

            # The inner break only exits the model loop; without this the outer
            # loop keeps scanning later endpoints and can overwrite the match.
            if found_alias:
                break

        if not found_alias:
            logger.error(f"Invalid model identifier: {model_id}")
            raise HTTPException(
                status_code=400,
                detail=f"Invalid model identifier: {model_id}. Valid models are: "
                       f"{', '.join(ModelManager.MODEL_CONFIGS[endpoint].keys())}"
            )

        # If model hasn't actually changed, return early
        if found_alias == current_model:
            logger.info(f"Model {found_alias} is already active, no change needed")
            return {"status": "success", "model": found_alias, "changed": False}

        # Check if we need to adjust the region based on the model.  Look the
        # config up on the model's OWN endpoint — a cross-endpoint change
        # (e.g. bedrock -> google) has found_endpoint != endpoint here.
        model_config = ModelManager.get_model_config(found_endpoint, found_alias)
        model_id = model_config.get("model_id")
        
        # If the model has region-specific IDs, ensure we're using the right region
        if isinstance(model_id, dict):
            # Check if we're in an EU region
            is_eu_region = current_region.startswith("eu-")
            
            # If we're in an EU region but the model has EU-specific ID, make sure we use it
            if is_eu_region and "eu" in model_id:
                logger.info(f"Using EU-specific model ID for {found_alias} in region {current_region}")
                # No need to change region as it's already set correctly
            elif not is_eu_region and "us" in model_id:
                logger.info(f"Using US-specific model ID for {found_alias} in region {current_region}")

        # Update environment variable
        logger.info(f"Setting model to: {found_alias}")

        # Reinitialize all model related state
        old_state = {
            'model_id': os.environ.get("ZIYA_MODEL"),
            'endpoint': os.environ.get("ZIYA_ENDPOINT"),
            'model': ModelManager._state.get('model'),
            'current_model_id': ModelManager._state.get('current_model_id')
        }
        logger.info(f"Saved old state: {old_state}")

        try:
            logger.info(f"Reinitializing model with alias: {found_alias}")
            ModelManager._reset_state()
            logger.info(f"State after reset: {ModelManager._state}")

            # Set the new model in environment
            os.environ["ZIYA_MODEL"] = found_alias
            os.environ["ZIYA_ENDPOINT"] = found_endpoint
            logger.info(f"Set ZIYA_ENDPOINT environment variable to: {found_endpoint}")
            logger.info(f"Set ZIYA_MODEL environment variable to: {found_alias}")

            # Reinitialize with agent
            try:
                new_model = ModelManager.initialize_model(force_reinit=True)
                logger.info(f"Model initialization successful: {type(new_model)}")
            except Exception as model_init_error:
                logger.error(f"Model initialization failed: {str(model_init_error)}", exc_info=True)
                raise model_init_error

            # Verify the model was actually changed by checking the model ID and updating global references
            expected_model_id = ModelManager.MODEL_CONFIGS[found_endpoint][found_alias]['model_id']
            actual_model_id = ModelManager.get_model_id(new_model)
            logger.info(f"Model ID verification - Expected: {expected_model_id}, Actual: {actual_model_id}")
            
            if actual_model_id != expected_model_id:
                logger.error(f"Model initialization failed - expected ID: {expected_model_id}, got: {actual_model_id}")
                # Restore previous state
                os.environ["ZIYA_MODEL"] = old_state['model_id'] if old_state['model_id'] else ModelManager.DEFAULT_MODELS["bedrock"]
                # The endpoint must be rolled back together with the model id.
                # Leaving ZIYA_ENDPOINT pointing at the target endpoint while
                # ZIYA_MODEL points at the old model leaves every subsequent
                # lookup mismatched, with no way to recover short of a restart.
                if old_state['endpoint']:
                    os.environ["ZIYA_ENDPOINT"] = old_state['endpoint']
                ModelManager._state.update(old_state)
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to change model - expected {expected_model_id}, got {actual_model_id}"
                )
            logger.info(f"Successfully changed model to {found_alias} ({actual_model_id})")
            # Update the global model reference — must reset LazyLoadedModel
            # so model.get_model() returns the new instance
            from app.agents.agent import model, create_agent_chain, create_agent_executor
            model.reset()

            # Recreate agent chain and executor with new model
            try:
                # Check if this is a Google model with native function calling
                endpoint = os.environ.get("ZIYA_ENDPOINT", "bedrock")
                model_name = os.environ.get("ZIYA_MODEL")
                
                # Pipeline providers (e.g. BedrockMantleProvider for fable5/mythos5,
                # which live under the "bedrock" endpoint via endpoint_override:
                # "bedrock-mantle") are LLMProvider instances driven directly by the
                # streaming executor. They are NOT LangChain Runnables, so wrapping
                # them in an XML agent raises "Expected a Runnable, callable or dict".
                from app.providers.base import LLMProvider
                if isinstance(new_model, LLMProvider):
                    logger.info(f"Model {model_name} is a pipeline provider ({new_model.provider_name}), skipping XML agent creation")
                    agent = None  # No XML agent needed
                    agent_executor = None  # No executor needed
                # For models with native function calling, skip XML agent creation
                #
                # Decided by the model's own config, NOT by an endpoint allowlist.
                # A hardcoded allowlist silently excluded newer OpenAI-compatible
                # endpoints (meta, zai) whose wrappers are plain DirectOpenAIModel
                # objects — not Runnables — so they fell through to create_xml_agent
                # and raised "Expected a Runnable, callable or dict".
                #
                # The `agent` / `agent_executor` values below are not retained:
                # the request path streams via StreamingToolExecutor, not an XML
                # agent. The only reason to branch here is that create_agent_chain
                # raises on non-Runnable models, so the branch is a crash guard
                # rather than a behavioral switch.
                #
                # Note the default below (False) is deliberately NOT aligned with
                # get_model_capabilities(), which defaults undeclared *bedrock*
                # models to True. Aligning them would stop create_agent_chain from
                # refreshing ModelManager._state['llm_with_stop'] for Bedrock.
                elif model_name:
                    model_config = ModelManager.get_model_config(endpoint, model_name)
                    uses_native_calling = model_config.get("native_function_calling", False)
                    
                    if uses_native_calling:
                        logger.info(f"Model {model_name} uses native function calling, skipping XML agent creation")
                        # Store the model directly without wrapping in XML agent
                        agent = None  # No XML agent needed
                        agent_executor = None  # No executor needed
                    else:
                        # Create XML agent for models that need it
                        agent = create_agent_chain(new_model)
                        agent_executor = create_agent_executor(agent)
                else:
                    # For Bedrock and other models, create XML agent normally
                    agent = create_agent_chain(new_model)
                    agent_executor = create_agent_executor(agent)
                
                # Get the updated llm_with_stop from ModelManager
                llm_with_stop = ModelManager._state.get('llm_with_stop')
                logger.info("Created new agent chain and executor")
            except Exception as agent_error:
                logger.error(f"Failed to create agent: {str(agent_error)}", exc_info=True)
                raise agent_error

            logger.info("Agent chain and executor updated for new model")

            # Invalidate config cache so next /api/config poll picks up new model
            invalidate_config_cache()

            # Return success response
            return {
                "status": "success",
                "model": found_alias, 
                "previous_model": old_state['model_id'],
                "model_display_name": ModelManager.MODEL_CONFIGS[found_endpoint][found_alias].get("display_name", found_alias),
                "changed": True,
                "message": "Model and routes successfully updated"
            }

        except ValueError as e:
            logger.error(f"Model initialization error: {str(e)}", exc_info=True)
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Failed to initialize model {found_alias}: {str(e)}", exc_info=True)
            # Restore previous state
            logger.info(f"Restoring previous state: {old_state}")

            os.environ["ZIYA_MODEL"] = old_state['model_id'] if old_state['model_id'] else ModelManager.DEFAULT_MODELS["bedrock"]
            if old_state['endpoint']:
                os.environ["ZIYA_ENDPOINT"] = old_state['endpoint']
            if old_state['model']:
                ModelManager._state.update(old_state)
            else:
                logger.warning("No previous model state to restore")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to initialize model {found_alias}: {str(e)}"
            )

    except HTTPException:
        # HTTPException is an Exception subclass, so the broad handler below
        # was swallowing every deliberate status this route raises (400 for a
        # bad/empty model id, 403 for a policy or allowlist denial) and
        # re-emitting it as 500. The frontend distinguishes these: a 403
        # "endpoint not permitted" must not surface as a server error.
        raise
    except Exception as e:
        logger.error(f"Error in set_model: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to change model: {str(e)}")

@router.get('/api/model-capabilities')
def get_model_capabilities(model: str = None, endpoint: Optional[str] = None):
    """Get the capabilities of a model.

    ``endpoint`` lets the caller ask about a model on an endpoint other than
    the running one — required by the model config modal, which offers an
    endpoint pulldown and must show the target model's limits before any
    switch is applied. Defaults to the active endpoint.
    """

    endpoint = endpoint or os.environ.get("ZIYA_ENDPOINT", "bedrock")

    # Clamp a caller-supplied endpoint to the enterprise allowlist, matching
    # get_available_models / get_model_tiers / set_model. Without it this read
    # route would disclose the model catalog of a forbidden endpoint.
    if os.environ.get("ZIYA_ALLOW_ALL_ENDPOINTS") != "1":
        try:
            from app.plugins import get_allowed_endpoints
            allowed_endpoints = get_allowed_endpoints()
            if allowed_endpoints is not None and endpoint not in allowed_endpoints:
                logger.warning(f"Endpoint '{endpoint}' not in policy list {allowed_endpoints}, using first allowed")
                endpoint = allowed_endpoints[0]
        except (ImportError, RuntimeError, OSError):
            pass  # Plugin system unavailable

    if endpoint not in ModelManager.MODEL_CONFIGS:
        return {"error": f"Unknown endpoint: {endpoint}"}
    # If model parameter is provided, get capabilities for that model
    # Otherwise use current model
    model_alias = None

    if model:
        try:
            # Try to parse as JSON if it's a dictionary
            try:
                model_dict = json.loads(model)
                if isinstance(model_dict, dict):
                    # Handle dictionary model ID
                    for alias, config in ModelManager.MODEL_CONFIGS[endpoint].items():
                        config_model_id = config.get('model_id')
                        
                        # Case 1: Both are dictionaries - check if they match
                        if isinstance(config_model_id, dict):
                            # Check if dictionaries have the same structure and values
                            if model_dict == config_model_id:
                                model_alias = alias
                                break
                            
                            # Check if any region-specific IDs match
                            matching_regions = 0
                            for region in model_dict:
                                if region in config_model_id and model_dict[region] == config_model_id[region]:
                                    matching_regions += 1
                            
                            # If we have at least one matching region and no mismatches
                            if matching_regions > 0 and all(
                                region not in config_model_id or model_dict[region] == config_model_id[region]
                                for region in model_dict
                            ):
                                model_alias = alias
                                break
                    
                    if not model_alias:
                        return {"error": f"Unknown model ID: {model}"}
            except json.JSONDecodeError:
                # Not JSON, treat as string
                pass
        except Exception as e:
            logger.error(f"Error parsing model parameter: {str(e)}")
            
        # If we didn't find a match with JSON parsing or it wasn't JSON, try string matching
        if not model_alias:
            # Check if it's a direct model alias
            if model in ModelManager.MODEL_CONFIGS[endpoint]:
                model_alias = model
            elif model in _endpoint_aliases(endpoint):
                # A short name ("haiku", "fable"), as get_model_config and
                # /api/set-model accept: answer for the model it names.
                model_alias = _endpoint_aliases(endpoint)[model]
            else:
                # Check if it's a model ID that matches any config
                for alias, config in ModelManager.MODEL_CONFIGS[endpoint].items():
                    config_model_id = config.get('model_id')
                    
                    # Direct string comparison
                    if config_model_id == model:
                        model_alias = alias
                        break
                    
                    # Check if it's a value in a dictionary model ID
                    if isinstance(config_model_id, dict) and any(val == model for val in config_model_id.values()):
                        model_alias = alias
                        break
                
                if not model_alias:
                    return {"error": f"Unknown model ID: {model}"}
    else:
        model_alias = os.environ.get("ZIYA_MODEL")

    try:
        base_model_config = ModelManager.get_model_config(endpoint, model_alias)
        logger.debug(f"base_model_config: {json.dumps(base_model_config)}")

        # Get the *current effective settings* which include env overrides
        effective_settings = ModelManager.get_model_settings()
        logger.debug(f"effective_settings: {json.dumps(effective_settings)}")

        capabilities = {
            "supports_thinking": effective_settings.get("thinking_mode", base_model_config.get("supports_thinking", False)),
            "supports_vision": base_model_config.get("supports_vision", False),
        }

        # Reasoning display selector: which tiers this model can honour and
        # what to call them, computed from the merged config so a model that
        # gains an adaptive/level/summary knob moves group without UI edits.
        # Published even when thinking is currently off, otherwise the
        # control would vanish the moment a user chose Off.
        from app.utils.thinking_options import describe_thinking_options, normalize_display
        thinking_desc = describe_thinking_options(base_model_config, endpoint)
        capabilities["thinking_group"] = thinking_desc["group"]
        capabilities["thinking_options"] = thinking_desc["options"]
        capabilities["thinking_option_labels"] = thinking_desc["labels"]
        capabilities["thinking_help"] = thinking_desc["help"]
        capabilities["thinking_title"] = thinking_desc["title"]
        capabilities["thinking_display"] = normalize_display(
            effective_settings.get("thinking_display", os.environ.get("ZIYA_THINKING_DISPLAY")))
        
        # Add thinking level support for Gemini 3 models
        if base_model_config.get("family") == "gemini-3":
            capabilities["supports_thinking_level"] = True
            capabilities["thinking_level_default"] = base_model_config.get("thinking_level", "high")
            capabilities["thinking_level"] = effective_settings.get("thinking_level", capabilities["thinking_level_default"])

        # Add adaptive thinking support for Claude 4.6+ models
        if base_model_config.get("supports_adaptive_thinking"):
            capabilities["supports_adaptive_thinking"] = True
            capabilities["thinking_effort_default"] = base_model_config.get("thinking_effort_default", "high")
            capabilities["thinking_effort"] = effective_settings.get(
                "thinking_effort",
                os.environ.get("ZIYA_THINKING_EFFORT", capabilities["thinking_effort_default"])
            )
            capabilities["supported_efforts"] = base_model_config.get("supported_efforts", ["low", "medium", "high", "max"])
            capabilities["is_advanced_model"] = base_model_config.get("is_advanced_model", False)

        # Get base token limit, using extended context if supported
        base_token_limit = base_model_config.get("token_limit", 4096)
        if base_model_config.get("supports_extended_context"):
            base_token_limit = base_model_config.get("extended_context_limit", base_token_limit)
            logger.debug(f"Using extended context limit: {base_token_limit}")
        else:
            logger.debug(f"Using standard token limit: {base_token_limit}")

        # Get CURRENT effective token limits
        effective_max_output_tokens = effective_settings.get("max_output_tokens", base_model_config.get("max_output_tokens", 4096))
        # Use max_input_tokens from effective settings, fallback to extended token_limit from base config
        max_input_tokens = effective_settings.get("max_input_tokens", base_token_limit)

        # Add token limits to capabilities
        effective_max_input_tokens = effective_settings.get("max_input_tokens", base_token_limit)
 
        # Get ABSOLUTE maximums from base config for ranges
        absolute_max_output_tokens = base_model_config.get("max_output_tokens", 4096)

        logger.debug(f"absolute_max_output_tokens from base_model_config: {absolute_max_output_tokens}") # DEBUG
        logger.debug(f"effective_max_output_tokens from effective_settings: {effective_max_output_tokens}") # DEBUG

        # Get absolute max input tokens from base config (using extended context if supported)
        absolute_max_input_tokens = base_token_limit
        logger.debug(f"absolute_max_input_tokens from base_model_config: {absolute_max_input_tokens}") # DEBUG

        # Add token limits to capabilities
        capabilities["max_output_tokens"] = effective_max_output_tokens # Current value
        capabilities["max_input_tokens"] = effective_max_input_tokens # Current value
        capabilities["token_limit"] = effective_max_input_tokens # Use max_input_tokens for consistency
        
        # Add parameter ranges, gated on what the model actually supports.
        # Some models (e.g. Claude Opus 4.7) reject temperature/top_k/top_p
        # outright, so we emit null ranges and let the frontend hide those
        # controls entirely.
        from app.config.models_config import get_supported_parameters
        supported_params = get_supported_parameters(endpoint, model_alias)

        if "temperature" in supported_params:
            capabilities["temperature_range"] = {"min": 0, "max": 1, "default": effective_settings.get("temperature", base_model_config.get("temperature", 0.3))}
        else:
            capabilities["temperature_range"] = None

        if "top_k" in supported_params and endpoint == "bedrock":
            base_top_k_range = base_model_config.get("top_k_range", {"min": 0, "max": 500, "default": 15})
            base_top_k_range["default"] = effective_settings.get("top_k", base_top_k_range.get("default", 15))
            capabilities["top_k_range"] = base_top_k_range
        else:
            capabilities["top_k_range"] = None

        # get_supported_parameters returns a dict (param → constraints).  Wrap
        # in set() for the difference operation — `set - dict` is a TypeError.
        capabilities["unsupported_parameters"] = sorted({"temperature", "top_k", "top_p"} - set(supported_params))
        # Add range for max_output_tokens using the absolute max
        capabilities["max_output_tokens_range"] = {"min": 1, "max": absolute_max_output_tokens, "default": effective_max_output_tokens}
        logger.debug(f"max_output_tokens_range being set: {capabilities['max_output_tokens_range']}") # DEBUG         # Add range for max_input_tokens using the absolute max

        # Add range for max_input_tokens using the absolute max
        capabilities["max_input_tokens_range"] = {"min": 1, "max": absolute_max_input_tokens, "default": effective_max_input_tokens}
        
        # Log the capabilities we're sending
        logger.debug(f"Sending model capabilities for {model_alias}: {capabilities}")
        return capabilities
    except Exception as e:
        logger.error(f"Error getting model capabilities: {str(e)}")
        return {"error": str(e)}

@router.post('/api/model-settings')
async def update_model_settings(settings: ModelSettingsRequest):
    """Update model settings (serialized with set_model)."""
    async with _model_mutation_lock:
        return await _update_model_settings_locked(settings)


async def _update_model_settings_locked(settings: ModelSettingsRequest):
    """Offload the synchronous settings-update body to a worker thread.

    The forced reinit at the end of the body builds a boto3 session and, for
    models with a required retention mode, makes two signed HTTP round trips
    (10 s timeout each) before constructing the provider.  This coroutine
    awaited nothing, so all of it ran on the event loop.  Same arrangement as
    _set_model_locked.  Caller must hold _model_mutation_lock (still held
    across the offload).
    """
    return await asyncio.to_thread(_update_model_settings_sync, settings)


def _update_model_settings_sync(settings: ModelSettingsRequest):
    """Synchronous body of update_model_settings; caller must hold _model_mutation_lock."""
    from app.agents.agent import model
    from app.agents.wrappers.nova_wrapper import NovaBedrock
    original_settings = settings.model_dump()
    try:
        # A thinking_mode change needs a full state reset (kwargs and agent
        # chain caches included) before the forced reinit below. This used
        # to happen in ModelSettingsMiddleware, before the request reached
        # this lock; a reinit failure then left the process with blank state
        # and no AWS_REGION. Keyed on the fields the client actually sent so
        # a plain temperature change does not tear the model down.
        if "thinking_mode" in settings.model_fields_set:
            logger.info("thinking_mode supplied — resetting ModelManager state before reinit")
            ModelManager._reset_state()

        # Log the requested settings

        # Get current model configuration
        endpoint = os.environ.get("ZIYA_ENDPOINT", "bedrock")
        model_name = os.environ.get("ZIYA_MODEL")
        model_config = ModelManager.get_model_config(endpoint, model_name)
        
        # Store original model config values for reference
        original_config_values = model_config.copy()
        
        # Check if we need to switch regions based on model-specific region preference
        new_model = getattr(settings, "model", None)
        if new_model and new_model != model_name:
            # Get the new model's configuration
            new_model_config = ModelManager.get_model_config(endpoint, new_model)
            
            # Check if the new model has a preferred region
            if "region" in new_model_config:
                preferred_region = new_model_config["region"]
                logger.info(f"Model {new_model} has preferred region: {preferred_region}")
                
                # Set the AWS_REGION environment variable to the preferred region
                os.environ["AWS_REGION"] = preferred_region
                logger.info(f"Switched region to {preferred_region} for model {new_model}")

        # Clamp a caller-supplied input ceiling to what the running model can
        # actually accept. The ceiling is per-model, so it cannot be a static
        # Field bound; without this a client could raise it above the model's
        # real context window, which makes the frontend's budget gauge report
        # headroom that does not exist and defers the failure to an API 400.
        if settings.max_input_tokens is not None:
            model_ceiling = model_config.get("token_limit", 4096)
            if model_config.get("supports_extended_context"):
                model_ceiling = model_config.get("extended_context_limit", model_ceiling)
            if settings.max_input_tokens > model_ceiling:
                logger.warning(
                    f"Requested max_input_tokens={settings.max_input_tokens} exceeds "
                    f"{model_name}'s ceiling of {model_ceiling}; clamping."
                )
                settings.max_input_tokens = model_ceiling
            # Mirror the clamp into the echoed settings so the frontend shows
            # the value that was actually stored, not the one it asked for.
            original_settings["max_input_tokens"] = settings.max_input_tokens

        # Store all settings in environment variables with ZIYA_ prefix
        # Defense in depth alongside extra="ignore": only these keys may mutate
        # process env via this route, so even a future model field cannot set
        # policy-bearing ZIYA_* variables.
        _SETTABLE_KEYS = {
            'temperature', 'top_k', 'top_p', 'max_output_tokens',
            'max_input_tokens', 'thinking_mode', 'thinking_level',
            'thinking_effort', 'thinking_display',
        }
        for key, value in settings.model_dump().items():
            if key not in _SETTABLE_KEYS:
                logger.debug(f"  Ignoring non-settable model setting key: {key}")
                continue
            if value is not None:  # Only set if value is provided
                env_key = f"ZIYA_{key.upper()}"
                logger.info(f"  Set {env_key}={value}")
                
                # Special handling for thinking_level - preserve string value
                if key == 'thinking_level':
                    os.environ[env_key] = value
                    continue

                elif isinstance(value, bool):
                    os.environ[env_key] = "1" if value else "0"
                else:
                    os.environ[env_key] = str(value)

        # Create a kwargs dictionary with all settings
        model_kwargs = {}
        # Map settings to model parameter names
        param_mapping = {
            'temperature': 'temperature',
            'top_k': 'top_k',
            'max_output_tokens': 'max_tokens',
            # Only include max_input_tokens if the model supports it
            # This will be filtered by filter_model_kwargs if not supported
        }

        for setting_name, param_name in param_mapping.items():
            value = getattr(settings, setting_name, None)
            if value is not None:
                model_kwargs[param_name] = value
                
        # Filter kwargs to only include supported parameters
        logger.info(f"Model kwargs before filtering: {model_kwargs}")
        filtered_kwargs = ModelManager.filter_model_kwargs(model_kwargs, model_config)
        logger.info(f"Filtered model kwargs: {filtered_kwargs}")

        # Update the model's kwargs directly
        if hasattr(model, 'model'):
            # For wrapped models (e.g., RetryingChatBedrock)
            if hasattr(model.model, 'model_kwargs'):
                # Replace the entire model_kwargs dict
                model.model.model_kwargs = filtered_kwargs
                logger.info(f"Updated model.model.model_kwargs: {model.model.model_kwargs}")
                model.model.max_tokens = int(os.environ["ZIYA_MAX_OUTPUT_TOKENS"])
        elif hasattr(model, 'model_kwargs'):
            # For direct model instances
            model.model_kwargs = filtered_kwargs
            # Don't try to set max_tokens directly on NovaBedrock models
            if not isinstance(model, NovaBedrock):
                try:
                    model.max_tokens = int(os.environ["ZIYA_MAX_OUTPUT_TOKENS"])  # Use the environment variable value
                except (ValueError, AttributeError) as e:
                    logger.warning(f"Could not set max_tokens directly on model: {e}")
                    # The max_tokens is already in model_kwargs, so this is just a warning

        # Force model reinitialization to apply new settings
        model = ModelManager.initialize_model(force_reinit=True, settings_override=original_settings)

        # Get the model's current settings for verification
        current_kwargs = {}
        if hasattr(model, 'model') and hasattr(model.model, 'model_kwargs'):
            current_kwargs = model.model.model_kwargs
        elif hasattr(model, 'model_kwargs'):
            current_kwargs = model.model_kwargs

        logger.info("Current model settings after update:")
        for key, value in current_kwargs.items():
            logger.info(f"  {key}: {value}")

        # Also check the model's max_tokens attribute directly
        if hasattr(model, 'max_tokens'):
            logger.info(f"  Direct max_tokens: {model.max_tokens}")
        if hasattr(model, 'model') and hasattr(model.model, 'max_tokens'):
            logger.info(f"  model.model.max_tokens: {model.model.max_tokens}")

        # Return the original requested settings to ensure the frontend knows what was requested

        return {
            'status': 'success',
            'message': 'Model settings updated',
            'settings': original_settings,
            'applied_settings': current_kwargs
        }

    except Exception as e:
        logger.error(f"Error updating model settings: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Error updating model settings: {str(e)}"
        )

def invalidate_config_cache():
    """Invalidate the config cache so next /api/config poll picks up changes."""
    if hasattr(get_config, '_cache'):
        get_config._cache = None
