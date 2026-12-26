"""
Minimal plugin system for Ziya.

This allows internal or enterprise deployments to extend Ziya with
environment-specific authentication, configuration, and integrations
without modifying the core codebase.
"""

import os
from typing import Any, Dict, List, Optional
from datetime import timedelta
from app.utils.logging_utils import logger
from app.config.env_registry import ziya_env
from app.plugins.interfaces import DataRetentionPolicy, EncryptionPolicy

# Global plugin registries
_auth_providers = []
_directory_scan_providers = []
_config_providers = []
_registry_providers = []
_skill_source_providers = []
_user_skill_root_providers = []
_capability_metadata_providers = []
_agent_definition_providers = []
_sop_root_providers = []
_service_model_providers = []
_formatter_providers = []
_shell_config_providers = []
_tool_result_filter_providers = []
_tool_validator_providers = []
_data_retention_providers = []
_tool_enhancement_providers = []
_encryption_providers = []
_export_providers = []
_extraction_pattern_providers = []
_rate_plan_providers = []
_info_providers = []
_update_providers = []
# auth_type -> RemoteAuthProvider; a remote MCP server's "auth": {"type": X}
# selects the handler that authenticates its HTTP transport.
_remote_auth_providers = {}
_initialized = False
# Set once initialize_shell_config_providers() has run in this process.
_shell_config_initialized = False
# Module names probed, in order, for an enterprise plugin package.
_ENTERPRISE_PLUGIN_MODULES = ('plugins', 'internal.plugins')

def register_auth_provider(provider):
    """
    Register an authentication provider plugin.
    
    Providers are checked in priority order (highest first) to detect
    which environment we're running in.
    """
    _auth_providers.append(provider)
    _auth_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.debug(f"Registered auth provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_config_provider(provider):
    """Register a configuration provider plugin."""
    _config_providers.append(provider)
    logger.debug(f"Registered config provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_registry_provider(provider):
    """Register an MCP registry provider plugin."""
    _registry_providers.append(provider)
    # Suppress in chat mode - only show in server mode
    logger.debug(f"Registered registry provider: {getattr(provider, 'identifier', 'unknown')}")

def register_skill_source_provider(provider):
    """Register a skill source (design/capabilities-hub.md, slice 8a) -- the
    skills analogue of an MCP registry provider."""
    _skill_source_providers.append(provider)
    logger.debug(f"Registered skill source provider: {getattr(provider, 'identifier', 'unknown')}")

def register_user_skill_root_provider(provider):
    """Register a provider of extra user-global skill roots.

    Lets an enterprise harness contribute directories that
    Ziya's skill discovery and read-tool allowlist scan, without hardcoding a
    tool-specific path in open core.  A provider exposes ``roots()`` returning
    Path/str (treated as non-ziya) or ``(path, is_ziya)`` entries."""
    _user_skill_root_providers.append(provider)
    logger.debug(f"Registered user skill root provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_capability_metadata_provider(provider):
    """Register a provider that says where a capability came from.

    The Bench asks it, per skill or MCP server, for the groups to file the
    card under (a list of paths, outermost first: ``[["Package", "Component"]]``)
    and optionally a default placement.  A provider exposes
    ``describe(kind, name, path=None, config=None)`` returning
    ``{"groups": [...], "default": "always"|"ondemand"|"off"|None}``.  The MCP
    half is consulted on the request path, so ``describe`` must be cheap."""
    _capability_metadata_providers.append(provider)
    logger.debug(f"Registered capability metadata provider: {getattr(provider, 'provider_id', 'unknown')}")


def register_shell_config_provider(provider):
    """
    Register a shell configuration provider plugin.

    Providers contribute additional allowed commands, git operations,
    and interpreters that are merged into the base shell config.

    Re-registering a provider_id replaces the earlier instance, so the
    shell-only hook and a later full initialize() can both run in one
    process without registering the provider twice.
    """
    pid = getattr(provider, 'provider_id', None)
    if pid is not None:
        _shell_config_providers[:] = [
            p for p in _shell_config_providers
            if getattr(p, 'provider_id', None) != pid
        ]
    _shell_config_providers.append(provider)
    _shell_config_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.debug(f"Registered shell config provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_formatter_provider(provider):
    """Register a formatter provider plugin."""
    _formatter_providers.append(provider)
    logger.debug(f"Registered formatter provider: {getattr(provider, 'formatter_id', 'unknown')}")

def register_export_provider(provider):
    """
    Register an export target provider plugin.

    Export providers push rendered conversations (with inline diagrams)
    to external services like Slack, Quip, or wiki platforms.
    """
    _export_providers.append(provider)
    _export_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.debug(f"Registered export provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_tool_result_filter_provider(provider):
    """
    Register a tool result filter provider plugin.

    Filters sanitize tool results before they enter conversation context.
    Applied in priority order (highest first); each filter receives the
    output of the previous one.
    """
    _tool_result_filter_providers.append(provider)
    _tool_result_filter_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.debug(f"Registered tool result filter provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_remote_auth_provider(provider):
    """
    Register a remote-MCP authentication handler.

    Keyed by ``provider.auth_type`` (e.g. "midway"); a remote server whose
    config carries ``"auth": {"type": "<auth_type>"}`` has its HTTP client
    built by this provider. A later registration for the same type replaces
    the earlier one.
    """
    auth_type = getattr(provider, 'auth_type', None)
    if not auth_type:
        raise ValueError("RemoteAuthProvider must declare a non-empty auth_type")
    _remote_auth_providers[auth_type] = provider
    logger.debug(f"Registered remote auth provider '{auth_type}': {getattr(provider, 'provider_id', 'unknown')}")

def register_tool_validator_provider(provider):
    """
    Register a tool validator provider plugin.
    
    Validators can provide tool-specific argument validation and
    self-correcting error messages for internal/enterprise tools.
    """
    _tool_validator_providers.append(provider)
    logger.debug(f"Registered tool validator provider: {getattr(provider, 'validator_id', 'unknown')}")

def register_data_retention_provider(provider):
    """
    Register a data retention policy provider.

    When multiple providers register, the most restrictive (shortest)
    TTL for each category wins during policy resolution.
    """
    _data_retention_providers.append(provider)
    _data_retention_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.debug(f"Registered data retention provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_service_model_provider(provider):
    """Register a service model provider plugin."""
    _service_model_providers.append(provider)
    logger.debug(f"Registered service model provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_rate_plan_provider(provider):
    """Register a rate plan provider (cost accounting).

    The highest-priority provider whose ``should_apply()`` is true supplies
    the RatePlan used to price usage; see app/cost/rate_plans.py.
    """
    _rate_plan_providers.append(provider)
    _rate_plan_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.debug(f"Registered rate plan provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_info_provider(provider):
    """Register a provider that adds a section to ``ziya --info``.

    See InfoProvider in app/plugins/interfaces.py.
    """
    _info_providers.append(provider)
    _info_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.debug(f"Registered info provider: {getattr(provider, 'provider_id', 'unknown')}")

def get_info_sections(args) -> List:
    """Collect ``--info`` sections from every info provider, in priority order.

    A provider that raises is reported as a one-row section under its
    provider_id, so one broken diagnostic cannot hide the others or abort
    ``--info``.
    """
    from app.plugins.interfaces import InfoSection
    sections = []
    for provider in _info_providers:
        pid = getattr(provider, 'provider_id', 'unknown')
        try:
            section = provider.get_info_section(args)
        except Exception as e:
            logger.warning(f"Info provider {pid} failed: {e}")
            section = InfoSection(title=pid, rows=[("Error", str(e)[:80])])
        if section is not None:
            sections.append(section)
    return sections

def register_update_provider(provider):
    """Register a provider that reports a newer installed version and how to
    restart into it (the header update chip).  See UpdateProvider in
    app/plugins/interfaces.py; app/utils/update_watch.py polls them.
    """
    _update_providers.append(provider)
    _update_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.debug(f"Registered update provider: {getattr(provider, 'provider_id', 'unknown')}")

def get_update_providers() -> List:
    """Registered update providers, highest priority first."""
    return list(_update_providers)

def get_all_config_providers() -> List:
    """Get all registered config providers (regardless of should_apply)."""
    return _config_providers.copy()

def register_encryption_provider(provider):
    """
    Register an encryption provider plugin.

    When multiple providers register, the most restrictive policy wins
    (enabled beats disabled, shortest rotation interval wins).
    """
    _encryption_providers.append(provider)
    _encryption_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.info(f"Registered encryption provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_directory_scan_provider(provider):
    """
    Register a directory scan customization provider.

    Providers can override recursion depth and inclusion/exclusion
    masks for children of specific directories.
    """
    _directory_scan_providers.append(provider)
    _directory_scan_providers.sort(key=lambda p: getattr(p, 'priority', 0), reverse=True)
    logger.debug(f"Registered directory scan provider: {getattr(provider, 'provider_id', 'unknown')}")

def register_tool_enhancement_provider(provider):
    """
    Register a tool enhancement provider plugin.
    
    Providers supply supplemental description text for MCP tools
    to reduce parameter errors from models.
    """
    _tool_enhancement_providers.append(provider)
    logger.debug(f"Registered tool enhancement provider: {getattr(provider, 'provider_id', 'unknown')}")

def get_tool_enhancements() -> Dict[str, Any]:
    """Get merged tool enhancements from all registered providers.
    
    Returns a dict mapping tool names to enhancement config dicts.
    Later providers override earlier ones for the same tool name.
    """
    merged = {}
    for provider in _tool_enhancement_providers:
        try:
            enhancements = provider.get_tool_enhancements()
            if enhancements:
                merged.update(enhancements)
        except Exception as e:
            logger.warning(f"Failed to get tool enhancements from provider: {e}")
    return merged
def get_shell_config_providers() -> List:
    """Get all registered shell config providers."""
    return _shell_config_providers.copy()

def get_active_auth_provider():
    """
    Get the active authentication provider based on environment detection.
    
    Returns the first provider whose detect_environment() returns True,
    or the default provider if none match.
    """
    for provider in _auth_providers:
        if hasattr(provider, 'detect_environment'):
            try:
                if provider.detect_environment():
                    logger.debug(f"Active auth provider: {provider.provider_id}")
                    return provider
            except Exception as e:
                logger.warning(f"Error in {provider.provider_id}.detect_environment(): {e}")
    
    # Return lowest priority (default) provider
    return _auth_providers[-1] if _auth_providers else None

def get_first_run_setup_help() -> Optional[str]:
    """First-run AWS setup guidance from the highest-priority auth provider.

    Deliberately does NOT go through get_active_auth_provider(): that resolves
    via detect_environment(), which for an enterprise provider can depend on
    finding credentials (the Amazon provider falls back to an STS identity
    call). This is the NO-credentials path, so credential-dependent detection
    is exactly what cannot be trusted here -- an enterprise build would hand
    back community "aws configure" advice on precisely the machines that need
    its own guidance.

    Providers are consulted in priority order. The community default returns
    None, so this is None unless an enterprise plugin supplies text.
    """
    for provider in _auth_providers:
        if not hasattr(provider, 'get_first_run_setup_help'):
            continue
        try:
            text = provider.get_first_run_setup_help()
        except Exception as e:
            logger.warning(
                f"Error getting first-run setup help from "
                f"{getattr(provider, 'provider_id', '?')}: {e}"
            )
            continue
        if isinstance(text, str) and text.strip():
            return text.strip()
    return None

def get_active_config_providers() -> List:
    """Get all config providers that should be applied."""
    active = []
    for provider in _config_providers:
        try:
            if hasattr(provider, 'should_apply') and provider.should_apply():
                active.append(provider)
        except Exception as e:
            logger.warning(f"Error checking {provider.provider_id}.should_apply(): {e}")
    return active

def get_allowed_endpoints() -> Optional[List[str]]:
    """
    Resolve the effective allowed endpoints across all active config providers.

    Returns the intersection of all provider restrictions.
    Returns None if no provider declares a restriction (all endpoints allowed).

    Local endpoints whose server is on the loopback interface are added to a
    restricted list unless an active provider returns False from
    allows_loopback_local(): the allowlist controls where source is sent, and
    a loopback server sends it nowhere. A server on another host stays subject
    to the list.
    """
    restrictions = []
    for provider in get_active_config_providers():
        try:
            if not hasattr(provider, 'get_allowed_endpoints'):
                continue
            allowed = provider.get_allowed_endpoints()
            if allowed is not None:
                restrictions.append(list(allowed))
        except Exception as e:
            logger.warning(f"Error getting allowed endpoints from {getattr(provider, 'provider_id', '?')}: {e}")

    if not restrictions:
        return None
    result = set(restrictions[0])
    for r in restrictions[1:]:
        result &= set(r)
    result |= _loopback_local_endpoints()
    return sorted(result)


def _loopback_local_endpoints() -> set:
    """Local endpoint ids exempt from the allowlist: every one whose server
    is on this host, provided no active provider forbids it. Fails closed."""
    for provider in get_active_config_providers():
        try:
            if hasattr(provider, 'allows_loopback_local') \
                    and not provider.allows_loopback_local():
                return set()
        except Exception as e:
            logger.warning(
                f"Error checking allows_loopback_local on "
                f"{getattr(provider, 'provider_id', '?')}: {e}"
            )
            return set()
    try:
        from app.utils.local_models import (
            scan_local_servers, local_endpoint_is_loopback, LOCAL_ALIAS,
        )
        exempt = {s.endpoint_id for s in scan_local_servers() if s.is_loopback}
        if exempt or local_endpoint_is_loopback(LOCAL_ALIAS):
            exempt.add(LOCAL_ALIAS)
        return exempt
    except Exception as e:
        logger.warning(f"Could not determine local server hosts: {e}")
        return set()

def get_max_approval_ttl() -> Optional[int]:
    """
    Resolve the effective maximum approval-record TTL (seconds) across all
    active config providers.

    Returns the most restrictive (smallest) positive bound any provider
    declares, or None when no provider declares one (approvals unbounded —
    the open-source default).
    """
    bounds = []
    for provider in get_active_config_providers():
        try:
            if not hasattr(provider, 'get_max_approval_ttl'):
                continue
            ttl = provider.get_max_approval_ttl()
            if ttl is not None and int(ttl) > 0:
                bounds.append(int(ttl))
        except Exception as e:
            logger.warning(f"Error getting max approval TTL from {getattr(provider, 'provider_id', '?')}: {e}")
    if not bounds:
        return None
    return min(bounds)

def get_shell_config_additions() -> dict:
    """
    Collect shell config additions from all active shell config providers.

    Returns a dict with keys:
      - additional_commands: list[str]
      - additional_git_operations: list[str]
      - additional_interpreters: list[str]
      - additional_write_patterns: list[str]
      - additional_sensitive_paths: list[str]
      - providers: list[str]  (provider_ids that contributed)
    """
    commands = []
    git_ops = []
    interpreters = []
    write_patterns = []
    sensitive_paths = []
    providers = []

    for provider in _shell_config_providers:
        try:
            if hasattr(provider, 'should_apply') and not provider.should_apply():
                continue
            pid = getattr(provider, 'provider_id', 'unknown')
            providers.append(pid)

            for cmd in provider.get_additional_commands():
                if cmd not in commands:
                    commands.append(cmd)
            for op in provider.get_additional_git_operations():
                if op not in git_ops:
                    git_ops.append(op)
            for interp in provider.get_additional_interpreters():
                if interp not in interpreters:
                    interpreters.append(interp)
            for pat in provider.get_additional_write_patterns():
                if pat not in write_patterns:
                    write_patterns.append(pat)
            # getattr: a provider written before this hook has no method.
            for frag in getattr(provider, 'get_additional_sensitive_paths', lambda: [])():
                if frag and frag not in sensitive_paths:
                    sensitive_paths.append(frag)
        except Exception as e:
            logger.warning(f"Error collecting shell config from {getattr(provider, 'provider_id', '?')}: {e}")

    return {
        "additional_commands": commands,
        "additional_git_operations": git_ops,
        "additional_interpreters": interpreters,
        "additional_write_patterns": write_patterns,
        "additional_sensitive_paths": sensitive_paths,
        "providers": providers,
    }

def get_registry_providers() -> List:
    """Get all registered MCP registry providers."""
    return _registry_providers.copy()


def get_skill_source_providers() -> List:
    """Skill source providers registered by plugins."""
    return _skill_source_providers.copy()

def get_user_skill_root_providers() -> List:
    """Providers of extra user-global skill roots registered by plugins."""
    return _user_skill_root_providers.copy()

def get_capability_metadata_providers() -> List:
    """Providers of capability grouping / default placement."""
    return _capability_metadata_providers.copy()


def capability_metadata(kind: str, name: str, path: Optional[str] = None,
                        config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Merged ``{"groups": [[...], ...], "default": state|None}`` for one capability.

    Groups are unioned across providers in registration order; the first
    provider to name a valid default wins.  A failing provider is skipped:
    grouping is display metadata and must never break the Bench or a turn.
    """
    groups: List[List[str]] = []
    default: Optional[str] = None
    for provider in _capability_metadata_providers:
        try:
            described = provider.describe(kind, name, path=path, config=config) or {}
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Capability metadata provider failed for {kind}:{name}: {e}")
            continue
        for group in described.get("groups") or []:
            segments = [str(s) for s in (group or []) if s]
            if segments and segments not in groups:
                groups.append(segments)
        if default is None and described.get("default") in ("always", "ondemand", "off"):
            default = described["default"]
    return {"groups": groups, "default": default}


def capability_requirements() -> List[Dict[str, Any]]:
    """What installed packages need, from capability metadata providers that
    implement the optional ``requirements()``.

    Each row is ``{"kind": "mcp", "name": str, "group": [package, ...],
    "installable": bool}``; ``installable`` says a registry can supply it.
    A row may also carry ``note`` (one line shown beside the name) and
    ``config`` (``{"command", "args", "env"}``: how the package starts the
    server), which the Bench checks and offers to copy.
    The Bench subtracts what is already configured and shows the rest as
    "not installed here".  A failing provider is skipped.
    """
    from app.utils.launch_preflight import launch_config
    out: List[Dict[str, Any]] = []
    for provider in _capability_metadata_providers:
        fn = getattr(provider, "requirements", None)
        if fn is None:
            continue
        try:
            rows = fn() or []
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Capability requirements provider failed: {e}")
            continue
        for row in rows:
            if not isinstance(row, dict) or not row.get("name"):
                continue
            item = {"kind": str(row.get("kind") or "mcp"), "name": str(row["name"]),
                    "group": [str(s) for s in (row.get("group") or []) if s],
                    "installable": bool(row.get("installable", False))}
            note = row.get("note")
            if isinstance(note, str) and note.strip():
                item["note"] = note.strip()
            config = launch_config(row.get("config"))
            if config:
                item["config"] = config
            out.append(item)
    return out


def register_agent_definition_provider(provider):
    """Register a provider of packaged agent definitions
    (design/agent-overlay.md).  A provider exposes ``definitions()`` returning
    a list of dicts in the shape of app.models.agent_definition.AgentDefinition."""
    _agent_definition_providers.append(provider)
    logger.debug(f"Registered agent definition provider: {getattr(provider, 'provider_id', 'unknown')}")


def get_agent_definition_providers() -> List:
    return _agent_definition_providers.copy()


def register_sop_root_provider(provider):
    """Register a provider of directories holding Agent SOPs (``*.sop.md``,
    app/utils/agent_sops.py).  A provider exposes ``roots()`` returning
    Path/str entries.  Its roots are read after the user's own."""
    _sop_root_providers.append(provider)
    logger.debug(f"Registered SOP root provider: {getattr(provider, 'provider_id', 'unknown')}")


def get_sop_root_providers() -> List:
    return _sop_root_providers.copy()


def agent_definition_rows() -> List[Dict[str, Any]]:
    """Raw definition dicts from every provider, in registration order.
    A failing provider is skipped; validation is the caller's
    (app.services.agent_overlay)."""
    out: List[Dict[str, Any]] = []
    for provider in _agent_definition_providers:
        try:
            rows = provider.definitions() or []
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Agent definition provider failed: {e}")
            continue
        out.extend(r for r in rows if isinstance(r, dict))
    return out


def get_formatter_providers() -> List:
    """Get all registered formatter providers."""
    return _formatter_providers.copy()

def get_export_providers() -> List:
    """Get all registered export providers."""
    return [p for p in _export_providers if p.should_apply()]

def get_directory_scan_providers() -> List:
    """Get all registered directory scan providers."""
    return [p for p in _directory_scan_providers if p.should_apply()]

def get_tool_result_filter_providers() -> List:
    """Get all registered tool result filter providers."""
    return _tool_result_filter_providers.copy()

def get_remote_auth_provider(auth_type: str):
    """Return the handler registered for ``auth_type``, or None."""
    return _remote_auth_providers.get(auth_type) if auth_type else None

def get_tool_validator_providers() -> List:
    """Get all registered tool validator providers."""
    return _tool_validator_providers.copy()

def get_data_retention_providers() -> List:
    """Get all registered data retention providers."""
    return _data_retention_providers.copy()

def get_rate_plan_providers() -> List:
    """Get all registered rate plan providers sorted by priority."""
    return _rate_plan_providers.copy()

def get_service_model_providers() -> List:
    """Get all registered service model providers sorted by priority."""
    return sorted(_service_model_providers, key=lambda p: getattr(p, 'priority', 0), reverse=True)

def get_enabled_service_tool_categories() -> set:
    """
    Collect all builtin tool categories that service model providers
    want enabled.  Returns a set of category name strings.
    """
    enabled = set()
    for provider in get_service_model_providers():
        try:
            if provider.should_apply():
                enabled.update(provider.get_enabled_service_tools())
        except Exception as e:
            logger.warning(f"Service model provider error: {e}")
    return enabled

def register_extraction_pattern_provider(provider):
    """Register an extraction-pattern provider for memory extraction.

    Providers can contribute organization-specific URI patterns and
    salience phrases that don't belong in the open-source codebase.
    """
    _extraction_pattern_providers.append(provider)
    logger.debug(f"Registered extraction pattern provider: {getattr(provider, 'provider_name', 'unknown')}")

def get_extraction_pattern_providers() -> List:
    """Get all registered extraction pattern providers."""
    return _extraction_pattern_providers.copy()

def get_effective_retention_policy() -> DataRetentionPolicy:
    """
    Resolve the effective data retention policy from all registered providers.

    For each TTL category, the most restrictive (shortest non-None) value
    across all active providers is used. This follows least-privilege:
    if any provider demands a shorter TTL, that wins.

    After merging, the ``ZIYA_RETENTION_OVERRIDE_DAYS`` environment variable
    is checked.  When set to a positive number, every TTL category in the
    merged policy is raised to *at least* that many days.  This allows a
    local administrator to relax an overly aggressive corporate policy
    without modifying the plugin itself.  Set to ``0`` for no retention
    limit: every plugin-provided TTL is dropped.

    Returns:
        DataRetentionPolicy with the effective (most restrictive) TTLs.
    """
    active_policies = []
    reasons = []

    for provider in _data_retention_providers:
        try:
            if hasattr(provider, 'should_apply') and not provider.should_apply():
                continue
            policy = provider.get_retention_policy()
            active_policies.append(policy)
            if policy.policy_reason:
                reasons.append(f"{getattr(provider, 'provider_id', '?')}: {policy.policy_reason}")
        except Exception as e:
            logger.warning(f"Error getting retention policy from {getattr(provider, 'provider_id', '?')}: {e}")

    if not active_policies:
        return DataRetentionPolicy(policy_reason="system default (no providers)")

    # Merge: most restrictive (shortest non-None) TTL per category wins
    ttl_fields = [
        'conversation_data_ttl', 'context_cache_ttl', 'prompt_cache_ttl',
        'tool_result_ttl', 'file_state_ttl', 'session_max_ttl', 'default_ttl',
    ]
    merged_kwargs = {}

    for field_name in ttl_fields:
        candidates = [getattr(p, field_name) for p in active_policies if getattr(p, field_name) is not None]
        if candidates:
            merged_kwargs[field_name] = min(candidates)

    # Merge custom_ttls: shortest per key
    all_custom_keys = set()
    for p in active_policies:
        all_custom_keys.update(p.custom_ttls.keys())
    merged_custom = {}
    for key in all_custom_keys:
        candidates = [p.custom_ttls[key] for p in active_policies if key in p.custom_ttls]
        if candidates:
            merged_custom[key] = min(candidates)

    # ── Local override: ZIYA_RETENTION_OVERRIDE_DAYS ─────────────────
    # Raises every TTL to at least N days.  Useful when a corporate
    # plugin enforces a short TTL that doesn't suit local workflows.
    override_env = os.environ.get("ZIYA_RETENTION_OVERRIDE_DAYS")
    if override_env:
        try:
            override_days = float(override_env)
            if override_days == 0:
                # 0 means "no retention limit" — disables all plugin-provided TTLs
                return DataRetentionPolicy(
                    policy_reason="retention-disabled: ZIYA_RETENTION_OVERRIDE_DAYS=0",
                )
            elif override_days > 0:
                override_td = timedelta(days=override_days)
                for field_name in ttl_fields:
                    current = merged_kwargs.get(field_name)
                    if current is not None and current < override_td:
                        logger.info(
                            f"Retention override: {field_name} raised from "
                            f"{current.days}d to {override_days}d "
                            f"(ZIYA_RETENTION_OVERRIDE_DAYS)"
                        )
                        merged_kwargs[field_name] = override_td
                for key, current in list(merged_custom.items()):
                    if current < override_td:
                        logger.info(
                            f"Retention override: custom/{key} raised from "
                            f"{current.days}d to {override_days}d"
                        )
                        merged_custom[key] = override_td
                reasons.append(f"local override: {override_days}d minimum (ZIYA_RETENTION_OVERRIDE_DAYS)")
        except ValueError:
            logger.warning(f"Invalid ZIYA_RETENTION_OVERRIDE_DAYS value: {override_env!r} (expected number)")

    return DataRetentionPolicy(
        **merged_kwargs,
        custom_ttls=merged_custom,
        policy_reason="; ".join(reasons) if reasons else "merged from providers",
    )

def get_encryption_providers() -> List:
    """Return all registered encryption providers."""
    return list(_encryption_providers)

def get_effective_encryption_policy() -> EncryptionPolicy:
    """
    Resolve the effective encryption policy from all registered providers.

    Merge rules (most restrictive wins):
    - enabled: True if ANY provider requires it
    - kek_source: highest-priority provider's source
    - dek_rotation_interval: shortest non-None interval
    - kek_rotation_interval: shortest non-None interval
    - categories_requiring_encryption: union of all providers' sets

    If no provider is registered, checks ZIYA_ENCRYPTION_KEY env var
    for community passphrase-based encryption.

    Returns:
        EncryptionPolicy with the effective merged settings.
    """

    active_policies = []
    reasons = []

    for provider in _encryption_providers:
        try:
            if hasattr(provider, 'should_apply') and not provider.should_apply():
                continue
            policy = provider.get_encryption_policy()
            active_policies.append((provider, policy))
            if policy.policy_reason:
                reasons.append(f"{getattr(provider, 'provider_id', '?')}: {policy.policy_reason}")
        except Exception as e:
            logger.warning(f"Error getting encryption policy from {getattr(provider, 'provider_id', '?')}: {e}")

    # Fallback: check env var for community passphrase-based encryption
    if not active_policies and os.environ.get('ZIYA_ENCRYPTION_KEY'):
        return EncryptionPolicy(
            enabled=True,
            kek_source="passphrase",
            # The user's own opt-in, not a requirement placed on them: when
            # encryption cannot be done the data is still written.
            required=False,
            dek_rotation_interval=timedelta(days=90),
            policy_reason="user-configured via ZIYA_ENCRYPTION_KEY",
        )

    if not active_policies:
        return EncryptionPolicy(policy_reason="system default (encryption disabled)")

    # Merge: most restrictive wins
    enabled = any(p.enabled for _, p in active_policies)
    # KEK source from highest-priority provider that has encryption enabled
    kek_source = "none"
    kek_config: Dict[str, Any] = {}
    for provider, policy in active_policies:
        if policy.enabled and policy.kek_source != "none":
            kek_source = policy.kek_source
            kek_config = policy.kek_config
            break

    dek_intervals = [p.dek_rotation_interval for _, p in active_policies if p.dek_rotation_interval is not None]
    kek_intervals = [p.kek_rotation_interval for _, p in active_policies if p.kek_rotation_interval is not None]
    all_categories: set = set()
    for _, p in active_policies:
        all_categories.update(p.categories_requiring_encryption)

    # never-encrypt is intersected, not unioned: a category stays
    # never-encrypted only if EVERY active provider agrees.  This honors
    # "most restrictive wins" — if any provider omits task_definition
    # from its never-encrypt set, those files are encrypted.  Providers
    # that don't set the field inherit the {"task_definition"} default
    # (see EncryptionPolicy), so the common case is plaintext defs.
    never_sets = [set(p.never_encrypted_categories) for _, p in active_policies]
    never_encrypted = set.intersection(*never_sets) if never_sets else set()

    return EncryptionPolicy(
        enabled=enabled,
        required=any(p.enabled and getattr(p, "required", True) for _, p in active_policies),
        kek_source=kek_source,
        kek_config=kek_config,
        dek_rotation_interval=min(dek_intervals) if dek_intervals else None,
        kek_rotation_interval=min(kek_intervals) if kek_intervals else None,
        categories_requiring_encryption=all_categories,
        never_encrypted_categories=never_encrypted,
        allow_developer_read=all(
            getattr(p, "allow_developer_read", True) for _, p in active_policies),
        policy_reason="; ".join(reasons) if reasons else "merged from providers",
    )

def initialize():
    """Initialize plugin system and load available plugins."""
    global _initialized
    if _initialized:
        return
    
    # Register default providers first
    from app.plugins.default_providers import (
        DefaultAuthProvider, DefaultConfigProvider, DefaultDirectoryScanProvider,
    )
    register_auth_provider(DefaultAuthProvider())
    register_config_provider(DefaultConfigProvider())
    register_directory_scan_provider(DefaultDirectoryScanProvider())
    
    # Only load internal plugins if ZIYA_LOAD_INTERNAL_PLUGINS is set
    if ziya_env('ZIYA_LOAD_INTERNAL_PLUGINS'):
        loaded = False
        for module_name in _ENTERPRISE_PLUGIN_MODULES:
            try:
                import importlib
                internal_plugins = importlib.import_module(module_name)
                internal_plugins.register()
                # Suppress in chat mode - only show in server mode
                logger.debug(f"✓ Enterprise plugins loaded from {module_name}")
                loaded = True
                break
            except ImportError:
                continue
            except Exception as e:
                logger.warning(f"Failed to load enterprise plugins from {module_name}: {e}")
        
        if not loaded:
            logger.debug("No enterprise plugins found")
    else:
        logger.debug("Enterprise plugins disabled")
    
    _initialized = True


def initialize_shell_config_providers() -> None:
    """Register only the enterprise shell-config providers in this process.

    The shell MCP server enforces the command allowlist in its own
    subprocess, where initialize() never runs.  Without this, provider
    additions reached the parent's view of the allowlist but not the
    enforcer.  initialize() itself is not used there: an enterprise
    register() may set up auth, remote registries, encryption or web
    routes, none of which belong in the enforcer.

    An enterprise plugin module opts in by exposing a zero-argument
    ``register_shell_config()`` that calls ``register_shell_config_provider``
    and nothing else.  A module without it contributes nothing here.

    Gated on ZIYA_LOAD_INTERNAL_PLUGINS, as initialize() is.  Runs at most
    once per process, does nothing after initialize() (which registers the
    same providers), and never raises.
    """
    global _shell_config_initialized
    if _initialized or _shell_config_initialized:
        return
    _shell_config_initialized = True
    if not ziya_env('ZIYA_LOAD_INTERNAL_PLUGINS'):
        return

    import importlib
    for module_name in _ENTERPRISE_PLUGIN_MODULES:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        except Exception as e:
            logger.warning(f"Failed to import enterprise plugins from {module_name}: {e}")
            return
        hook = getattr(module, 'register_shell_config', None)
        if not callable(hook):
            logger.debug(f"{module_name} has no register_shell_config(); no shell additions")
            return
        try:
            hook()
            logger.debug(f"Enterprise shell config registered from {module_name}")
        except Exception as e:
            logger.warning(f"Failed to register enterprise shell config from {module_name}: {e}")
        return