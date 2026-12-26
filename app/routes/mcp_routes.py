"""
API routes for MCP (Model Context Protocol) management.

Handlers that await nothing are plain ``def``: Starlette runs them on its
worker threadpool, so their config/store reads and tool-token counting never
park the event loop (the frontend polls /status and /shell-config from
startup).  Only handlers that genuinely await the MCP manager or a registry
provider stay ``async``.  Guarded by
tests/test_mcp_routes_not_event_loop_blocking.py.
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
import os
import json
import asyncio
from typing import Dict, List, Any, Optional, Literal
from pathlib import Path
from dataclasses import asdict

from app.mcp.manager import get_mcp_manager
from app.utils.logging_utils import logger
from app.utils.json_storage import read_json_file, write_json_file
from app.config.shell_config import DEFAULT_SHELL_CONFIG, get_default_shell_config
from app.config.write_policy import DEFAULT_WRITE_POLICY, get_write_policy_manager
from app.mcp.permissions import get_permissions_manager
from app.agents.agent import estimate_token_count
from app.config.models_config import MODEL_CONFIGS
from app.mcp.registry_manager import get_registry_manager
from app.utils.mcp_config_redact import redact_server_config

router = APIRouter(prefix="/api/mcp", tags=["mcp"])
from app.config.env_registry import ziya_env


def _build_shell_server_config(env: dict, enabled: bool = True) -> dict:
    """Assemble the in-memory config every shell-config route hands to
    ``restart_server``.

    ``workspace_scoped`` must be set explicitly. Without it the manager falls
    back to keyword auto-detection over the script path, which matches only by
    accident (a checkout under a directory named "workspace") — on a pip
    install the shell server silently became global-scoped after any config
    save and ran commands in the server's cwd instead of the project.
    """
    import sys as _sys
    _shell_script = str(Path(__file__).resolve().parent.parent / "mcp_servers" / "shell_server.py")
    return {
        "command": _sys.executable,
        "args": ["-u", _shell_script],
        "workspace_scoped": True,
        "enabled": enabled,
        "builtin": True,
        "description": "Provides shell command execution",
        "env": dict(env),
    }


def _carry_file_signature(new_env: dict, file_env: dict) -> dict:
    """Copy the on-disk ZIYA_SCOPE_SIG into *new_env* when it still applies.

    A signature covers an escalation delta, not a raw field list. If the env
    being spawned has the same delta as the signed file (a reorder, a
    floor-only edit, or an edit to a non-privileged field like the timeout),
    the file's signature is valid for it as-is; if its delta is a subset of
    what the signature covers (an escalation was removed), it gets a bundled
    signature (scope_canonical.rebind_signature). Dropping it in either case
    would clamp the subprocess to the floor for no reason — while the modal,
    which reads the file, kept saying "authorized". A widened delta gets no
    signature: the subprocess then fails closed with an accurate "no
    signature accompanied the escalated values" notice.
    The subprocess re-verifies either way; this never widens anything.
    """
    out = dict(new_env)
    out.pop("ZIYA_SCOPE_SIG", None)
    sig = (file_env or {}).get("ZIYA_SCOPE_SIG")
    if not sig:
        return out
    try:
        from app.config import scope_canonical as sc
        carried = sc.rebind_signature(
            sig,
            sc.compute_delta(sc.parse_env_scope(file_env)),
            sc.compute_delta(sc.parse_env_scope(out)))
    except Exception as e:  # noqa: BLE001 — conservative: no sig on error
        logger.warning(f"signature carry-forward check failed: {e}")
        return out
    if carried:
        out["ZIYA_SCOPE_SIG"] = carried
    return out


def _compute_signature_status(server_env: dict) -> dict:
    """Report the escalation-signature state of a shell env block (ASR F-004).

    Lets the UI show whether the current shell config carries escalations beyond
    the default floor, and whether those are covered by a valid root signature —
    without the frontend needing to know the floor (which is defined in Python).

    Returns:
        {
          "hasEscalation": bool,   # any privilege-bearing field beyond floor
          "authorized": bool,      # escalation is signed & valid (or none exists)
          "pendingDelta": {field: [values]},  # the beyond-floor entries
        }
    Never raises — on any error reports a conservative "unauthorized escalation"
    so the UI nudges toward re-signing rather than falsely showing "all signed".
    """
    try:
        from app.config import scope_canonical as sc
        scope = sc.parse_env_scope(server_env or {})
        delta = sc.compute_delta(scope)
        if not delta:
            return {"hasEscalation": False, "authorized": True, "pendingDelta": {}}
        authorized = sc.is_env_scope_authorized(server_env or {})
        pending = {k: (v if isinstance(v, list) else [str(v)])
                   for k, v in delta.items()}
        return {
            "hasEscalation": True,
            "authorized": bool(authorized),
            "pendingDelta": pending,
        }
    except Exception as e:  # noqa: BLE001 — never break config GET over this
        logger.warning(f"signature status compute failed: {e}")
        return {"hasEscalation": True, "authorized": False, "pendingDelta": {}}


def _ziya_home() -> Path:
    """The Ziya home (ZIYA_HOME when set).  The manager writes the session
    nonce there and ziya-approve reads the pending request and writes the
    grant there, so the session-grant routes must use the same directory."""
    from app.utils.paths import get_ziya_home
    return get_ziya_home()


def _session_pending_status(ziya_home: Path) -> dict:
    """Report the staged-but-unsigned temporary shell request, if any.

    Reads the transient pending file written by request-session-grant and
    computes its beyond-floor delta with the same canonical code the
    persistent banner uses, so the staged banner can list WHAT is being
    requested rather than only that something is.

    Returns {"pending": bool, "delta": {field: [values]}}. Never raises: a
    present-but-unreadable file still reports pending=True (with an empty
    delta) so the Apply/Discard affordances stay reachable for a file the
    signer would also see.
    """
    path = ziya_home / "pending_session_shell.json"
    if not path.exists():
        return {"pending": False, "delta": {}}
    try:
        env = json.loads(path.read_text())
        if not isinstance(env, dict):
            return {"pending": True, "delta": {}}
        delta = _compute_signature_status(env).get("pendingDelta", {})
        return {"pending": True, "delta": delta}
    except Exception as e:  # noqa: BLE001 — never break config GET over this
        logger.warning(f"pending session status compute failed: {e}")
        return {"pending": True, "delta": {}}


class MCPServerConfig(BaseModel):
    model_config = {"extra": "allow"}
    name: str
    command: List[str]
    args: Optional[List[str]] = None
    env: Optional[Dict[str, str]] = None
    enabled: bool = True

class ShellConfig(BaseModel):
    model_config = {"extra": "allow"}
    enabled: bool = DEFAULT_SHELL_CONFIG["enabled"]
    allowedCommands: List[str] = DEFAULT_SHELL_CONFIG["allowedCommands"]
    gitOperationsEnabled: bool = DEFAULT_SHELL_CONFIG["gitOperationsEnabled"]
    safeGitOperations: List[str] = DEFAULT_SHELL_CONFIG["safeGitOperations"]
    timeout: int = DEFAULT_SHELL_CONFIG["timeout"]
    persist: bool = False  # New field to indicate whether to save to config file
    safeWritePaths: List[str] = DEFAULT_WRITE_POLICY["safe_write_paths"]
    allowedWritePatterns: List[str] = DEFAULT_WRITE_POLICY["allowed_write_patterns"]
    allowedInterpreters: List[str] = DEFAULT_WRITE_POLICY["allowed_interpreters"]
    alwaysBlocked: List[str] = DEFAULT_WRITE_POLICY["always_blocked"]

class ServerToggleRequest(BaseModel):
    model_config = {"extra": "allow"}
    server_name: str
    enabled: bool

PermissionLevel = Literal["enabled", "disabled", "ask"]

class ServerPermissionUpdateRequest(BaseModel):
    model_config = {"extra": "allow"}
    server_name: str
    permission: PermissionLevel

class ToolPermissionUpdateRequest(BaseModel):
    model_config = {"extra": "allow"}
    server_name: str
    tool_name: str
    permission: PermissionLevel

class PermissionsData(BaseModel):
    model_config = {"extra": "allow"}
    defaults: Dict[str, Any]
    servers: Dict[str, Any]

def count_tool_tokens(tool_schema: Dict[str, Any]) -> int:
    """
    Count tokens used by a tool schema using existing token counter.
    
    Args:
        tool_schema: The tool schema dictionary (inputSchema)
        
    Returns:
        Estimated token count for this tool
    """
    if not tool_schema:
        return 0
    
    try:
        # Serialize the schema to JSON (as it would appear in the context)
        schema_json = json.dumps(tool_schema, separators=(',', ':'))
        return estimate_token_count(schema_json)
    except Exception:
        # Fallback to string representation if JSON serialization fails
        return estimate_token_count(str(tool_schema))

def count_server_tool_tokens(tools: List[Dict[str, Any]]) -> int:
    """
    Count total tokens used by all tools from a server.
    
    Claude models internally reformat tool definitions into a structured
    prompt with type annotations, formatting instructions, and schema
    expansion.  This costs roughly 2.8x more tokens than raw tiktoken
    counting of the JSON.  We apply the multiplier so the frontend
    estimate matches what the API actually charges.
    
    Args:
        tools: List of tool dictionaries with 'name', 'description', 'inputSchema'
        
    Returns:
        Total estimated token count for all tools
    """
    raw_total = 0
    
    for tool in tools:
        # Count tokens in tool name
        raw_total += estimate_token_count(tool.get('name', ''))
        
        # Count tokens in tool description
        raw_total += estimate_token_count(tool.get('description', ''))
        
        # Count tokens in input schema
        input_schema = tool.get('inputSchema', {})
        raw_total += count_tool_tokens(input_schema)
    
    # Calibrated against Anthropic's count_tokens API with ~69 tools
    # (see tests/backend_system_tests/token/test_tool_token_overhead.py):
    #   raw tiktoken ~ 31k -> actual API cost ~ 90k (multiplier ~ 2.9)
    TOOL_OVERHEAD_MULTIPLIER = 1.1
    return int(raw_total * TOOL_OVERHEAD_MULTIPLIER)

def format_token_count(tokens: int) -> str:
    """Format token count for display."""
    if tokens >= 1000000:
        return f"{tokens / 1000000:.1f}M"
    if tokens >= 1000:
        return f"{tokens / 1000:.1f}K"
    return str(tokens)

def calculate_model_instruction_tokens() -> Dict[str, Any]:
    """
    Calculate token counts for instructions across all enabled models.
    
    Returns:
        Dictionary with total tokens and per-model breakdown
    """
    
    # Get the current endpoint and model
    endpoint = os.environ.get("ZIYA_ENDPOINT", "bedrock")
    current_model = os.environ.get("ZIYA_MODEL", "sonnet4.5")
    
    # Get all available models for the endpoint
    available_models = MODEL_CONFIGS.get(endpoint, {})
    
    # For now, we'll estimate based on typical instruction sizes
    # In a future enhancement, we could read actual instruction files
    # and calculate their exact token counts using estimate_token_count()
    
    # Typical instruction sizes (approximate)
    INSTRUCTION_ESTIMATES = {
        # Base system instructions
        "base_instructions": 5000,
        # Tool use instructions
        "tool_instructions": 3000,
        # Code formatting instructions
        "code_instructions": 2000,
        # Context handling instructions
        "context_instructions": 1500,
    }
    
    # Calculate total instruction tokens
    total_instructions = sum(INSTRUCTION_ESTIMATES.values())
    
    # Count how many models are enabled (for now, just the current one)
    # In a multi-model scenario, you'd track which models are actually enabled
    enabled_models = [current_model]
    
    return {
        "total_instruction_tokens": total_instructions,
        "enabled_models": len(enabled_models),
        "total_models": len(available_models),
        "per_model_cost": total_instructions,
        "breakdown": INSTRUCTION_ESTIMATES,
        "models": enabled_models
    }

@router.get("/status")
def get_mcp_status(conversation_id: Optional[str] = None):
    """
    Get the status of all MCP servers.
    
    Returns:
        Dictionary with MCP server status information
    """
    try:
        # Check if MCP is enabled
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {
                "initialized": False,
                "disabled": True,
                "message": "MCP is disabled. Use --mcp flag to enable MCP integration.",
                "servers": {},
                "config_path": None
            }
            
        mcp_manager = get_mcp_manager()
        
        if not mcp_manager.is_initialized:
            return {
                "initialized": False,
                "servers": {},
                "config_path": mcp_manager.config_path
            }
        
        status = mcp_manager.get_server_status()
        config_info = mcp_manager.get_config_search_info()
        server_configs = mcp_manager.server_configs
        
        # Add dynamic tools as a virtual server - only when tools are actually active
        from app.mcp.dynamic_tools import get_dynamic_loader
        dynamic_loader = get_dynamic_loader()
        active_dynamic_tools = dynamic_loader.get_active_tools()
        tool_triggers = dynamic_loader.get_all_triggers()
        available_tools_info = dynamic_loader.get_available_tools_info()
        
        # Only show on-demand tools section when tools are actually loaded
        if active_dynamic_tools and len(active_dynamic_tools) > 0:
            # Build detailed descriptions with trigger information
            tool_details = []
            for tool_name, tool_instance in active_dynamic_tools.items():
                # Get tool display name and trigger info
                triggers = tool_triggers.get(tool_name, [])
                trigger_desc = ", ".join(triggers) if triggers else "unknown trigger"
                
                # Get a friendly name for the tool
                if tool_name == "analyze_pcap":
                    friendly_name = "PCAP Network Analyzer"
                else:
                    # Default: capitalize and clean up underscores
                    friendly_name = tool_name.replace('_', ' ').title()
                
                tool_details.append({
                    "name": friendly_name,
                    "tool_name": tool_name,
                    "triggers": triggers,
                    "trigger_desc": trigger_desc
                })
            
            # Add on-demand tools as a virtual server entry
            status["ondemand"] = {
                "connected": True,
                "resources": 0,
                "tools": len(active_dynamic_tools),
                "prompts": 0,
                "capabilities": {},
                "builtin": True,
                "is_ondemand": True,  # Special flag to identify this as on-demand
                "tool_details": tool_details  # Include detailed trigger information
            }
            
            # Add to server_configs
            server_configs["ondemand"] = {
                "enabled": True,
                "description": "On-demand Tools",
                "builtin": True,
                "is_ondemand": True,
                "tool_details": tool_details,
                "available_tools": available_tools_info
            }
        
        # Calculate token costs for each server (including disabled ones)
        permissions_manager = get_permissions_manager()
        permissions = permissions_manager.get_permissions()
        
        server_token_costs = {}
        server_tool_details = {}
        breakdown_servers: Dict[str, Dict[str, Any]] = {}
        total_tool_tokens = 0
        enabled_tool_tokens = 0
        
        for server_name, client in mcp_manager.clients.items():
            is_enabled = server_configs.get(server_name, {}).get("enabled", True)
            if client.is_connected:
                # Convert tools to dict format for token counting
                tools_dict = [
                    {
                        'name': tool.name,
                        'description': tool.description or '',
                        'inputSchema': tool.inputSchema
                    }
                    for tool in client.tools
                ]
                token_count = count_server_tool_tokens(tools_dict)
                server_token_costs[server_name] = token_count
                total_tool_tokens += token_count
                breakdown_servers[server_name] = {
                    "enabled": bool(is_enabled), "total": token_count,
                    "enabled_tokens": 0, "tools": {},
                }
                
                # Calculate enabled tool tokens by filtering out disabled tools
                if is_enabled:
                    server_perms = permissions.get('servers', {}).get(server_name, {})
                    default_tool_perm = permissions.get('defaults', {}).get('tool', 'enabled')
                    enabled_tools_dict = []
                    tool_tokens: Dict[str, int] = {}
                    
                    for tool in client.tools:
                        tool_perms = server_perms.get('tools', {}).get(tool.name, {})
                        tool_permission = tool_perms.get('permission', default_tool_perm)
                        
                        if tool_permission == 'enabled':
                            enabled_tools_dict.append({
                                'name': tool.name,
                                'description': tool.description or '',
                                'inputSchema': tool.inputSchema
                            })

                        tool_tokens[tool.name] = count_server_tool_tokens([{
                            'name': tool.name,
                            'description': tool.description or '',
                            'inputSchema': tool.inputSchema
                        }])
                    
                    # Count tokens only for enabled tools
                    enabled_token_count = count_server_tool_tokens(enabled_tools_dict)
                    enabled_tool_tokens += enabled_token_count
                    
                    server_tool_details[server_name] = {
                        "total_tools": len(tools_dict),
                        "enabled_tools": len(enabled_tools_dict),
                        "enabled_tokens": enabled_token_count,
                        "tool_tokens": tool_tokens,
                    }
                    breakdown_servers[server_name].update(
                        enabled_tokens=enabled_token_count,
                        tools={t['name']: tool_tokens[t['name']] for t in enabled_tools_dict},
                    )
                    
                    logger.debug(f"Server {server_name}: {len(enabled_tools_dict)}/{len(tools_dict)} tools enabled, {enabled_token_count}/{token_count} tokens")
        
        # Add dynamic tools to token calculation
        if active_dynamic_tools:
            # Calculate token cost for active dynamic tools
            dynamic_tools_dict = [
                {
                    'name': tool_instance.name,
                    'description': tool_instance.description,
                    'inputSchema': tool_instance.InputSchema.schema()
                }
                for tool_instance in active_dynamic_tools.values()
            ]
            
            dynamic_token_count = count_server_tool_tokens(dynamic_tools_dict)
            server_token_costs["ondemand"] = dynamic_token_count
            total_tool_tokens += dynamic_token_count
            enabled_tool_tokens += dynamic_token_count
            # Trigger-loaded dynamic tools are in the tool list: on hand.
            breakdown_servers["ondemand"] = {
                "enabled": True, "total": dynamic_token_count,
                "enabled_tokens": dynamic_token_count,
                "tools": {t['name']: 0 for t in dynamic_tools_dict},
            }
            
            logger.debug(f"Dynamic tools: {len(active_dynamic_tools)} tools, {dynamic_token_count} tokens")
        
        # Calculate instruction token costs
        instruction_costs = calculate_model_instruction_tokens()
        # What is actually sent, split by bench placement for this
        # conversation (app/utils/mcp_token_breakdown.py).
        from app.context import get_project_root_or_none
        from app.utils.mcp_token_breakdown import breakdown_for_request
        token_breakdown = breakdown_for_request(
            breakdown_servers, get_project_root_or_none(), conversation_id,
            count_text=estimate_token_count,
            instruction_tokens=instruction_costs.get("per_model_cost", 0),
        )
        
        return {
            "initialized": True,
            "servers": status,
            "total_servers": len(status),
            "connected_servers": sum(1 for s in status.values() if s["connected"]),
            "config_path": config_info["config_path"],
            "config_exists": config_info["config_exists"],
            "config_search_paths": config_info["search_paths"],
            "config_error": config_info.get("config_error"),
            "config_findings": config_info.get("config_findings", []),
            # Redacted: the response is readable by any page that reaches
            # the server, and mcp_config.json entries carry API keys and tokens.
            "server_configs": {name: redact_server_config(cfg)
                               for name, cfg in server_configs.items()},
            "server_sources": (mcp_manager.get_server_sources()
                               if hasattr(mcp_manager, "get_server_sources")
                               else {}),
            "token_costs": {
                "servers": server_token_costs,
                "total_tool_tokens": total_tool_tokens,
                "enabled_tool_tokens": enabled_tool_tokens,
                "server_details": server_tool_details,
                "instructions": instruction_costs,
                "breakdown": token_breakdown,
            }
        }
        
    except Exception as e:
        logger.error(f"Error getting MCP status: {e}")
        raise HTTPException(status_code=500, detail=f"Error getting MCP status: {str(e)}")

@router.get("/resources")
def get_mcp_resources():
    """
    Get all available MCP resources.
    
    Returns:
        List of MCP resources from all connected servers
    """
    try:
        # Check if MCP is enabled
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {"resources": [], "disabled": True}
            
        mcp_manager = get_mcp_manager()
        
        if not mcp_manager.is_initialized:
            return {"resources": []}
        
        resources = mcp_manager.get_all_resources()
        
        return {
            "resources": [
                {
                    "uri": resource.uri,
                    "name": resource.name,
                    "description": resource.description,
                    "mimeType": resource.mimeType,
                    "server": getattr(resource, 'server', 'unknown')
                }
                for resource in resources
            ]
        }
        
    except Exception as e:
        logger.error(f"Error getting MCP resources: {e}")
        raise HTTPException(status_code=500, detail=f"Error getting MCP resources: {str(e)}")

@router.get("/tools")
def get_mcp_tools():
    """
    Get all available MCP tools.
    
    Returns:
        List of MCP tools from all connected servers
    """
    try:
        # Check if MCP is enabled
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {"tools": [], "disabled": True}
        
        # Add detailed status information for debugging
        mcp_manager = get_mcp_manager()
        status = mcp_manager.get_server_status()
        connected_servers = [name for name, info in status.items() if info["connected"]]
        logger.info(f"MCP tools request - Connected servers: {connected_servers}")
        logger.info(f"MCP tools request - Server details: {status}")
            
        mcp_manager = get_mcp_manager()
        
        if not mcp_manager.is_initialized:
            logger.warning("MCP manager not initialized when tools requested")
            return {"tools": []}
        
        tools = mcp_manager.get_all_tools()
        logger.info(f"Retrieved {len(tools)} tools for frontend")
        
        return {
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.inputSchema,
                    "server": getattr(tool, '_server_name', 'unknown')
                }
                for tool in tools
            ],
            "debug_info": {
                "total_tools": len(tools),
                "connected_servers": len([c for c in mcp_manager.clients.values() if c.is_connected]),
                "server_status": status
            }
        }
        
    except Exception as e:
        logger.error(f"Error getting MCP tools: {e}")
        raise HTTPException(status_code=500, detail=f"Error getting MCP tools: {str(e)}")

@router.get("/prompts")
def get_mcp_prompts():
    """
    Get all available MCP prompts.
    
    Returns:
        List of MCP prompts from all connected servers
    """
    try:
        # Check if MCP is enabled
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {"prompts": [], "disabled": True}
            
        mcp_manager = get_mcp_manager()
        
        if not mcp_manager.is_initialized:
            return {"prompts": []}
        
        prompts = mcp_manager.get_all_prompts()
        
        return {
            "prompts": [
                {
                    "name": prompt.name,
                    "description": prompt.description,
                    "arguments": prompt.arguments,
                    "server": getattr(prompt, 'server', 'unknown')
                }
                for prompt in prompts
            ]
        }
        
    except Exception as e:
        logger.error(f"Error getting MCP prompts: {e}")
        raise HTTPException(status_code=500, detail=f"Error getting MCP prompts: {str(e)}")

@router.post("/initialize")
async def initialize_mcp():
    """
    Initialize or reinitialize the MCP manager.
    
    Returns:
        Success status and connection results
    """
    try:
        # Check if MCP is enabled
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {
                "success": False,
                "message": "MCP is disabled. Use --mcp flag to enable MCP integration."
            }
            
        mcp_manager = get_mcp_manager()
        logger.info("MCP reinitialize requested - will re-search for config files")
        
        # Shutdown existing connections
        if mcp_manager.is_initialized:
            await mcp_manager.shutdown()
        
        # Initialize with current configuration
        success = await mcp_manager.initialize()
        
        if success:
            status = mcp_manager.get_server_status()
            return {
                "success": True,
                "message": "MCP manager initialized successfully",
                "servers": status
            }
        else:
            return {
                "success": False,
                "message": "MCP manager initialization failed"
            }
            
    except Exception as e:
        logger.error(f"Error initializing MCP: {e}")
        raise HTTPException(status_code=500, detail=f"Error initializing MCP: {str(e)}")

def _approve_command(*args: str) -> str:
    """The approval command for this server's OS (see scope_canonical)."""
    from app.config.scope_canonical import approve_command
    return approve_command(*args)


@router.get("/shell-config")
def get_shell_config():
    """
    Get current shell configuration from the running MCP manager.
    
    Returns:
        Current shell server configuration
    """
    try:
        # Check if MCP is enabled
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {
                "enabled": False,
                "disabled": True,
                "message": "MCP is disabled. Use --mcp flag to enable MCP integration."
            }
            
        mcp_manager = get_mcp_manager()
        
        if not mcp_manager.is_initialized:
            return {
                **get_default_shell_config(),
                "enabled": False
            }
        
        # Check if shell server is connected
        shell_client = mcp_manager.clients.get("shell")
        if shell_client and shell_client.is_connected:
            # Get current server config directly from the MCP manager
            server_config = mcp_manager.server_configs.get("shell", {})
            server_env = server_config.get("env", {})

            # Source-of-truth for the signature banner is the on-disk config,
            # NOT the in-memory env. `ziya-approve` signs the file; the shell
            # subprocess re-reads the file on restart and re-runs the
            # escalation-signature gate against it. Computing signatureStatus
            # from anything else (e.g. a merge with the in-memory env) lets the
            # banner advertise an escalation the signer cannot see and the
            # subprocess would clamp — the exact divergence this fixes. The
            # merged view below is used ONLY to populate the displayed lists;
            # the signature verdict is computed strictly from _file_env.
            from app.config.shell_config import _read_mcp_config
            _file_env = _read_mcp_config().get("mcpServers", {}).get("shell", {}).get("env", {})
            if _file_env:
                server_env = {**server_env, **_file_env}
            
            # Extract allowed commands from environment configuration
            # Use environment commands if present, otherwise use defaults
            allowed_commands = DEFAULT_SHELL_CONFIG["allowedCommands"].copy()
            
            if "ALLOW_COMMANDS" in server_env and server_env["ALLOW_COMMANDS"].strip():
                env_commands = [cmd.strip() for cmd in server_env["ALLOW_COMMANDS"].split(",") if cmd.strip()]
                if env_commands:
                    allowed_commands = env_commands
                    logger.info(f"Using environment override commands: {allowed_commands}")
            
            # Extract git operations from environment or use defaults  
            git_operations_enabled = server_env.get("GIT_OPERATIONS_ENABLED", "true").lower() in ("true", "1", "yes")
            git_operations = DEFAULT_SHELL_CONFIG["safeGitOperations"].copy()
            if "SAFE_GIT_OPERATIONS" in server_env:
                git_operations = [op.strip() for op in server_env["SAFE_GIT_OPERATIONS"].split(",") if op.strip()]
            
            # Extract timeout from environment
            timeout = int(server_env.get("COMMAND_TIMEOUT", DEFAULT_SHELL_CONFIG["timeout"]))
            
            # Extract write policy from environment
            safe_write_paths = [p.strip() for p in server_env.get("SAFE_WRITE_PATHS", ",".join(DEFAULT_WRITE_POLICY["safe_write_paths"])).split(",") if p.strip()]
            allowed_write_patterns = [p.strip() for p in server_env.get("ALLOWED_WRITE_PATTERNS", "").split(",") if p.strip()]
            allowed_interpreters = [p.strip() for p in server_env.get("ALLOWED_INTERPRETERS", ",".join(DEFAULT_WRITE_POLICY["allowed_interpreters"])).split(",") if p.strip()]
            always_blocked = [p.strip() for p in server_env.get("ALWAYS_BLOCKED_COMMANDS", ",".join(DEFAULT_WRITE_POLICY["always_blocked"])).split(",") if p.strip()]

            # Whether an ephemeral escalation has been staged to the transient
            # pending file (by "Apply (this session)") but not yet activated.
            # Lets the UI rehydrate the "Apply now" affordance after a modal
            # close/reopen, since that staging lives on disk, not in the config.
            # The delta lets the staged banner list the request, not just flag it.
            _pending_status = _session_pending_status(_ziya_home())

            # Applied temporary grant, if any. The manager stashes it in
            # _session_grants and forwards it at every shell spawn; report it
            # here ONLY if it verifies for the current nonce (the same check
            # the subprocess runs), so the UI's "Temporary grant active"
            # indicator can never claim a grant the subprocess would clamp.
            # Closes the gap where an applied grant was invisible: the staged
            # banner cleared on apply and nothing showed the live state.
            from app.utils.session_grant_status import session_grant_status
            _session_grant = session_grant_status(
                getattr(mcp_manager, "_session_grants", {}).get("shell"),
                getattr(mcp_manager, "_session_nonce", "") or "",
                ephemeral_pubkey_b64=getattr(mcp_manager, "_ephemeral_pubkey_b64", None),
            )

            return {
                "enabled": True,
                "allowedCommands": allowed_commands,
                "gitOperationsEnabled": git_operations_enabled,
                "safeGitOperations": git_operations,
                "timeout": timeout,
                "safeWritePaths": safe_write_paths,
                "allowedWritePatterns": allowed_write_patterns,
                "allowedInterpreters": allowed_interpreters,
                "alwaysBlocked": always_blocked,
                "signatureStatus": _compute_signature_status(_file_env),
                "approveCommand": _approve_command(),
                "sessionPending": _pending_status["pending"],
                "sessionPendingDelta": _pending_status["delta"],
                "sessionGrant": _session_grant,
            }
        else:
            # Shell server not connected, but check the actual server config
            # to see if it's supposed to be enabled
            default_config = get_default_shell_config()
            timeout = int(os.environ.get("COMMAND_TIMEOUT", default_config["timeout"]))
            
            # Check if shell server is in server_configs and what its enabled state is
            server_config = mcp_manager.server_configs.get("shell", {})
            configured_enabled = server_config.get("enabled", True)
            
            return {
                **default_config,
                "enabled": configured_enabled,
                "connected": False,  # Add this to distinguish config vs connection state
                "timeout": timeout,
                "safeWritePaths": DEFAULT_WRITE_POLICY["safe_write_paths"],
                "allowedWritePatterns": DEFAULT_WRITE_POLICY["allowed_write_patterns"],
                "allowedInterpreters": DEFAULT_WRITE_POLICY["allowed_interpreters"],
                "alwaysBlocked": DEFAULT_WRITE_POLICY["always_blocked"],
                "approveCommand": _approve_command(),
            }
        
    except Exception as e:
        logger.error(f"Error getting shell config: {e}")
        raise HTTPException(status_code=500, detail=f"Error getting shell config: {str(e)}")

# Restart the shell server, re-reading the persisted config from disk so a
# signature written out-of-process by ziya-approve takes effect. The running
# server's in-memory config never sees that file edit; this rebuilds the shell
# env from the file (picking up ZIYA_SCOPE_SIG) and respawns the subprocess so
# the escalation-signature gate re-runs against the now-signed config.
@router.post("/shell-config/restart")
async def restart_shell_server():
    try:
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {"success": False, "message": "MCP is disabled."}
        mcp_manager = get_mcp_manager()
        if not mcp_manager or not mcp_manager.is_initialized:
            return {"success": False, "message": "MCP manager not initialized"}
        from app.config.shell_config import _read_mcp_config
        file_env = _read_mcp_config().get("mcpServers", {}).get("shell", {}).get("env", {})
        # Restart means "re-read the signed config from disk" (per the button's
        # contract). Rebuild env from the file ONLY — do not layer stale
        # in-memory keys on top, or an in-memory-only escalation would be
        # spawned and survive a restart that is supposed to discard it. The
        # default floor is enforced inside the subprocess (not seeded here),
        # and task-level escalations are re-applied at spawn from os.environ
        # via ESCALATION_ENV_KEYS, so a file-only rebuild drops nothing needed.
        file_only_env = dict(file_env)
        shell_cfg = _build_shell_server_config(file_only_env)
        mcp_manager.server_configs["shell"] = shell_cfg
        ok = await mcp_manager.restart_server("shell", shell_cfg)
        mcp_manager.invalidate_tools_cache()
        if ok:
            return {
                "success": True,
                "message": "Shell server restarted; signature re-checked.",
                "signatureStatus": _compute_signature_status(file_only_env),
            }
        return {"success": False, "message": "Shell server restart failed (see logs)."}
    except Exception as e:
        logger.error(f"Error restarting shell server: {e}")
        raise HTTPException(status_code=500, detail=f"Error restarting shell server: {str(e)}")
 
@router.post("/shell-config/apply-session-grant")
async def apply_session_grant():
    """Apply an ephemeral session grant minted by ``ziya-approve --session``.

    Loads the signed grant record from disk into the manager's in-memory
    transport state and restarts the shell subprocess so it receives the grant
    (alongside the current session nonce) and re-verifies it at init. The
    manager does NOT adjudicate validity — the subprocess fails closed if the
    signature/nonce/scope_hash do not check out. The grant is void on the next
    full server start (the nonce changes), never written to the durable config.
    """
    try:
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {"success": False, "message": "MCP is disabled."}
        mcp_manager = get_mcp_manager()
        if not mcp_manager or not mcp_manager.is_initialized:
            return {"success": False, "message": "MCP manager not initialized"}

        record = mcp_manager.apply_session_grant("shell")
        if record is None:
            return {
                "success": False,
                "message": f"No session grant found. Run `{_approve_command('--session')}` "
                           "while the server is running to mint one.",
            }

        # Advisory pre-verification (UX only — the subprocess remains the
        # enforcement authority and re-verifies at spawn). Without this, a
        # grant that can never verify (bound to a previous server session, or
        # minted for ANOTHER server sharing ~/.ziya, or malformed) sails
        # through: the restart succeeds, the one-shot staging files are
        # burned, and the subprocess clamps to the floor with nothing but a
        # stderr line — the user "applied" an escalation that silently never
        # took effect (2026-08-22 ffmpeg incident). Refuse loudly instead and
        # leave the staged files intact for a retry without a fresh sudo
        # ceremony.
        from app.config.scope_canonical import verify_session_grant
        _delta = record.get("delta") if isinstance(record.get("delta"), dict) else None
        _nonce = getattr(mcp_manager, "_session_nonce", "") or ""
        _refusal = None
        if _delta is None:
            _refusal = "the grant record is malformed (no escalation delta)"
        elif record.get("nonce") != _nonce:
            _refusal = (
                "the grant is bound to a different server session — it is "
                "stale, or was minted while another Ziya server owned "
                f"~/.ziya/.session_nonce. Re-run `{_approve_command('--session')}` "
                "while THIS server is running, then apply again"
            )
        elif not verify_session_grant(
            _delta,
            json.dumps(record),
            _nonce,
            ephemeral_pubkey_b64=getattr(mcp_manager, "_ephemeral_pubkey_b64", None),
        ):
            _refusal = "the grant signature/scope did not verify against the trusted key"
        if _refusal:
            # Un-stash the unusable grant so future spawns don't forward it
            # (the subprocess would clamp to the floor on every spawn).
            getattr(mcp_manager, "_session_grants", {}).pop("shell", None)
            return {
                "success": False,
                "message": f"Session grant NOT applied: {_refusal}. "
                           "Staged files were left in place.",
            }

        from app.config.shell_config import _read_mcp_config
        # Same file-only env rebuild as /restart: the grant rides the manager's
        # separate _session_grants forwarding path (applied at spawn), NOT the
        # config env, so durable config semantics are unchanged.
        file_env = _read_mcp_config().get("mcpServers", {}).get("shell", {}).get("env", {})
        shell_cfg = _build_shell_server_config(file_env)
        mcp_manager.server_configs["shell"] = shell_cfg
        ok = await mcp_manager.restart_server("shell", shell_cfg)
        mcp_manager.invalidate_tools_cache()
        if ok:
            # The grant is now live in the manager's in-memory _session_grants
            # (forwarded at every spawn for this server start), so the on-disk
            # staging input and grant record are spent. Remove them ONLY after
            # BOTH the advisory verification above and a successful restart,
            # so any failed apply leaves them intact for a retry. The live
            # authority is the in-memory grant + nonce; deleting the files
            # does not revoke it.
            for _spent in ("pending_session_shell.json", "session_grant_shell.json"):
                try:
                    (_ziya_home() / _spent).unlink()
                except OSError:
                    pass
            return {
                "success": True,
                "message": f"Session grant applied (provider={record.get('provider')}); "
                           "active for this server session only.",
                "signatureStatus": _compute_signature_status(dict(file_env)),
            }
        return {"success": False, "message": "Shell restart failed applying session grant (see logs)."}
    except Exception as e:
        logger.error(f"Error applying session grant: {e}")
        raise HTTPException(status_code=500, detail=f"Error applying session grant: {str(e)}")

@router.post("/shell-config/request-session-grant")
def request_session_grant(config: ShellConfig):
    """Stage an EPHEMERAL escalation request for `ziya-approve --session`.

    Writes the requested shell env to a TRANSIENT file
    (~/.ziya/pending_session_shell.json) in the same shape as the config's
    mcpServers.shell.env block — but NEVER touches the durable config. The
    signer derives the delta from this file, mints a nonce-bound grant, and the
    grant (not the config) carries the escalation values to the subprocess.
    This is the "Apply for this session" path: nothing escalated lands on disk
    in the config; the grant is void on the next server restart.

    This endpoint only stages the request; it does not escalate anything on its
    own (the subprocess still gates on the signed grant). It deliberately does
    not restart the shell — the flow is: stage -> `ziya-approve --session` ->
    "Apply now".
    """
    try:
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {"success": False, "message": "MCP is disabled."}
        mcp_manager = get_mcp_manager()
        if not mcp_manager or not mcp_manager.is_initialized:
            return {"success": False, "message": "MCP manager not initialized"}

        # Identical env shape to update_shell_config so the signer's canonical
        # parse_env_scope/compute_delta yields exactly the requested delta.
        pending_env = {
            "ALLOW_COMMANDS": ",".join(config.allowedCommands),
            "GIT_OPERATIONS_ENABLED": "true" if config.gitOperationsEnabled else "false",
            "SAFE_GIT_OPERATIONS": ",".join(config.safeGitOperations),
            "COMMAND_TIMEOUT": str(config.timeout),
            "SAFE_WRITE_PATHS": ",".join(config.safeWritePaths),
            "ALLOWED_WRITE_PATTERNS": ",".join(config.allowedWritePatterns),
            "ALLOWED_INTERPRETERS": ",".join(config.allowedInterpreters),
            "ALWAYS_BLOCKED_COMMANDS": ",".join(config.alwaysBlocked),
        }
        pending_path = _ziya_home() / "pending_session_shell.json"
        pending_path.parent.mkdir(parents=True, exist_ok=True)
        with open(pending_path, "w") as f:
            json.dump(pending_env, f, indent=2)
        try:
            os.chmod(pending_path, 0o600)
        except OSError:
            pass
        return {
            "success": True,
            "message": f"Session escalation staged. Run `{_approve_command('--session')}`, "
                       "then click \"Apply for this session\".",
            # Same delta the GET reports, so the banner can list the request
            # immediately without re-fetching (a re-fetch would reset the
            # modal's edited fields to the persisted config).
            "pendingDelta": _compute_signature_status(pending_env).get("pendingDelta", {}),
        }
    except Exception as e:
        logger.error(f"Error staging session grant request: {e}")
        raise HTTPException(status_code=500, detail=f"Error staging session request: {str(e)}")

@router.post("/shell-config/discard-session-grant")
def discard_session_grant():
    """Abandon a staged (but not-yet-activated) ephemeral escalation.

    Removes the transient staging input and any minted-but-unapplied grant
    record from disk. This does NOT revoke an already-applied grant: once
    "Apply now" succeeds the authority is the in-memory grant + nonce, which a
    full server restart voids. This only clears pending on-disk artifacts so
    the "Apply now" affordance stops being offered for a request you dropped.
    """
    try:
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {"success": False, "message": "MCP is disabled."}
        removed = False
        for _spent in ("pending_session_shell.json", "session_grant_shell.json"):
            try:
                (_ziya_home() / _spent).unlink()
                removed = True
            except OSError:
                pass
        return {
            "success": True,
            "message": "Staged session escalation discarded." if removed
                       else "No staged session escalation to discard.",
        }
    except Exception as e:
        logger.error(f"Error discarding session grant: {e}")
        raise HTTPException(status_code=500, detail=f"Error discarding session request: {str(e)}")

class GitGrantHazardsRequest(BaseModel):
    commands: List[str] = Field(default_factory=list)


@router.post("/git-grant-hazards")
def git_grant_hazards(req: GitGrantHazardsRequest):
    """What each explicit ``git <sub>`` entry in an allowlist admits
    (design/git-tool.md step 6).  Read-only; the shell-config modal calls it
    as the user edits so the warning shows before Save."""
    from app.utils.git_grant_hazards import assess_all
    return {"hazards": [h.to_dict() for h in assess_all(req.commands)]}


@router.post("/shell-config")
async def update_shell_config(config: ShellConfig):
    """
    Update shell configuration and restart the shell server.
    If persist=true, also saves the configuration to ~/.ziya/mcp_config.json.
    """
    try:
        # Check if MCP is enabled
        if not os.environ.get("ZIYA_ENABLE_MCP", "true").lower() in ("true", "1", "yes"):
            return {
                "success": False,
                "message": "MCP is disabled. Use --mcp flag to enable MCP integration."
            }
            
        mcp_manager = get_mcp_manager()
        if not mcp_manager:
            return {"success": False, "message": "MCP manager not initialized"}
        
        # Update the server config to reflect the enabled state
        # This is the critical missing piece that prevents reconnection!
        if "shell" in mcp_manager.server_configs:
            mcp_manager.server_configs["shell"]["enabled"] = config.enabled
            logger.info(f"Updated shell server enabled state to: {config.enabled}")
        
        # Create new shell server configuration
        import sys
        _shell_script = str(Path(__file__).resolve().parent.parent / "mcp_servers" / "shell_server.py")
        new_env = {
            "ALLOW_COMMANDS": ",".join(config.allowedCommands),
            "GIT_OPERATIONS_ENABLED": "true" if config.gitOperationsEnabled else "false",
            "SAFE_GIT_OPERATIONS": ",".join(config.safeGitOperations),
            "COMMAND_TIMEOUT": str(config.timeout),
            "SAFE_WRITE_PATHS": ",".join(config.safeWritePaths),
            "ALLOWED_WRITE_PATTERNS": ",".join(config.allowedWritePatterns),
            "ALLOWED_INTERPRETERS": ",".join(config.allowedInterpreters),
            "ALWAYS_BLOCKED_COMMANDS": ",".join(config.alwaysBlocked),
        }
        new_shell_config = _build_shell_server_config(new_env, enabled=config.enabled)
        
        # Handle persistence to config file if requested
        if config.persist:
            try:
                
                # Use the standard config path
                config_path = Path.home() / ".ziya" / "mcp_config.json"
                config_path.parent.mkdir(parents=True, exist_ok=True)
                
                # Load existing config or create new one
                if config_path.exists():
                    with open(config_path, 'r') as f:
                        mcp_config = json.load(f)
                else:
                    mcp_config = {"mcpServers": {}}
                
                # Ensure mcpServers section exists
                if "mcpServers" not in mcp_config:
                    mcp_config["mcpServers"] = {}
                
                # Update or create shell server config
                if "shell" not in mcp_config["mcpServers"]:
                    mcp_config["mcpServers"]["shell"] = {
                        "command": sys.executable,
                        "args": ["-u", _shell_script],
                        "enabled": config.enabled,
                        "description": "Shell command execution server"
                    }
                
                # Update the env section with new configuration
                if "env" not in mcp_config["mcpServers"]["shell"]:
                    mcp_config["mcpServers"]["shell"]["env"] = {}

                # Snapshot the escalation DELTA on disk before overwriting, so we
                # can tell whether this save changes what the signature covers
                # (see signature-voiding below).  The signature is over the delta
                # beyond the floor, not over the raw field values: a floor-only
                # edit (e.g. ticking a floor git operation) leaves it valid.
                # Same comparison _carry_file_signature makes for the spawn env.
                from app.config import scope_canonical as sc
                _old_delta = sc.compute_delta(sc.parse_env_scope(
                    dict(mcp_config["mcpServers"]["shell"]["env"])))
                
                mcp_config["mcpServers"]["shell"]["env"]["ALLOW_COMMANDS"] = ",".join(config.allowedCommands)
                mcp_config["mcpServers"]["shell"]["env"]["GIT_OPERATIONS_ENABLED"] = "true" if config.gitOperationsEnabled else "false"
                mcp_config["mcpServers"]["shell"]["env"]["SAFE_GIT_OPERATIONS"] = ",".join(config.safeGitOperations)
                mcp_config["mcpServers"]["shell"]["env"]["COMMAND_TIMEOUT"] = str(config.timeout)
                mcp_config["mcpServers"]["shell"]["env"]["SAFE_WRITE_PATHS"] = ",".join(config.safeWritePaths)
                mcp_config["mcpServers"]["shell"]["env"]["ALLOWED_WRITE_PATTERNS"] = ",".join(config.allowedWritePatterns)
                mcp_config["mcpServers"]["shell"]["env"]["ALLOWED_INTERPRETERS"] = ",".join(config.allowedInterpreters)
                mcp_config["mcpServers"]["shell"]["env"]["ALWAYS_BLOCKED_COMMANDS"] = ",".join(config.alwaysBlocked)
                mcp_config["mcpServers"]["shell"]["enabled"] = config.enabled
                
                # ASR mandate: YOLO_MODE must never be persisted to disk. This
                # branch is a read-modify-write that otherwise preserves any
                # pre-existing keys (e.g. ZIYA_SCOPE_SIG), so a YOLO_MODE value
                # that ever reached the file would survive future saves. Strip
                # it unconditionally so it can only ever live in process memory.
                mcp_config["mcpServers"]["shell"]["env"].pop("YOLO_MODE", None)

                # A persisted ZIYA_SCOPE_SIG covers one signed delta. If this
                # save widened the escalation, the signature no longer covers
                # the config: drop it. If it only removed escalations (a strict
                # subset of what was signed), rebind it as a bundled signature
                # so the remaining approved privileges stay live.  Edits within
                # the floor, reorders and non-privileged fields leave the delta,
                # and so the signature, intact.  Computed after the YOLO strip
                # so it reflects exactly what is written.
                _env_out = mcp_config["mcpServers"]["shell"]["env"]
                _new_delta = sc.compute_delta(sc.parse_env_scope(_env_out))
                _rebound = sc.rebind_signature(
                    _env_out.get(sc.SIG_ENV_KEY), _old_delta, _new_delta)
                if _rebound:
                    _env_out[sc.SIG_ENV_KEY] = _rebound
                else:
                    _env_out.pop(sc.SIG_ENV_KEY, None)
                
                # Save back to file
                with open(config_path, 'w') as f:
                    json.dump(mcp_config, f, indent=2)
                
                logger.info(f"Persisted shell configuration to {config_path}")

                # A durable Save supersedes any pending ephemeral staging: the
                # escalation now lives in the signed-or-clamped config path, so
                # a leftover transient request/grant would only produce a stale
                # "Apply now" affordance. Clear both so the two paths cannot
                # disagree. (Does not revoke an already-applied in-memory grant;
                # that is voided on the next server restart.)
                for _spent in ("pending_session_shell.json", "session_grant_shell.json"):
                    try:
                        (config_path.parent / _spent).unlink()
                    except OSError:
                        pass

                persist_message = f" Configuration saved to {config_path} and will persist between sessions."
                
            except Exception as persist_error:
                logger.error(f"Failed to persist configuration: {persist_error}")
                persist_message = f" Warning: Failed to save to config file: {persist_error}"
        else:
            persist_message = ""
        
        # The in-memory env was built from the request and so carried no
        # signature even when the file's ZIYA_SCOPE_SIG still covered exactly
        # this escalation; the subprocess then clamped to the floor while the
        # modal (which reads the file) reported "authorized". Carry the file's
        # signature forward when the delta is unchanged. Read the file AFTER
        # the persist block so a save that voided the sig is honoured.
        from app.config.shell_config import _read_mcp_config as _read_cfg
        _file_env_now = _read_cfg().get("mcpServers", {}).get("shell", {}).get("env", {})
        new_shell_config["env"] = _carry_file_signature(new_shell_config["env"], _file_env_now)

        if config.enabled:
            # Update the server configuration in MCP manager before restarting
            mcp_manager.server_configs["shell"] = new_shell_config
            
            # Restart the shell server with new configuration
            logger.info(f"Attempting to restart shell server with config: {new_shell_config}")
            success = await mcp_manager.restart_server("shell", new_shell_config)
            
            if not success:
                # Get detailed error information
                shell_client = mcp_manager.clients.get("shell")
                error_details = "Unknown error"
                if shell_client and shell_client.process:
                    try:
                        stderr_output = shell_client.process.stderr.read() if shell_client.process.stderr else ""
                        if stderr_output:
                            error_details = f"Shell server stderr: {stderr_output}"
                    except Exception as e:
                        error_details = f"Could not read shell server error: {str(e)}"
                
                logger.error(f"Shell server restart failed. Details: {error_details}")
                return {"success": False, "message": f"Failed to restart shell server: {error_details}"}
            
            if success:
                logger.info(f"Shell server restarted with new config: {config.allowedCommands}")
                
                # Invalidate tools cache to ensure fresh tool list with updated shell tools
                mcp_manager.invalidate_tools_cache()
                
                return {
                    "success": True, 
                    "message": f"Shell server updated for this session. Basic commands: {', '.join(config.allowedCommands[:5])}{'...' if len(config.allowedCommands) > 5 else ''}, Git operations: {'enabled' if config.gitOperationsEnabled else 'disabled'}.{persist_message}"
                }
        else:
            # Disable shell server by disconnecting it
            if "shell" in mcp_manager.clients:
                await mcp_manager.clients["shell"].disconnect()
                del mcp_manager.clients["shell"]
                logger.info("Shell server client disconnected")
            
            # Critical: Update the server config to prevent reconnection
            if "shell" in mcp_manager.server_configs:
                mcp_manager.server_configs["shell"]["enabled"] = False
                logger.info("Shell server marked as disabled in server configs")
            
            # Invalidate tools cache to ensure fresh tool list without shell tools
            mcp_manager.invalidate_tools_cache()
            
            return {"success": True, "message": f"Shell server disabled for this session.{persist_message}"}
        
    except Exception as e:
        logger.error(f"Error updating shell config: {e}")
        raise HTTPException(status_code=500, detail=f"Error updating shell config: {str(e)}")

class ServerReauthorizeRequest(BaseModel):
    model_config = {"extra": "allow"}
    server_name: str
    # When true, the human has reviewed the flagged descriptions and accepts
    # them despite a blocking injection-pattern match (session-scoped override).
    force: bool = False

@router.post("/reauthorize-server")
def reauthorize_server(request: ServerReauthorizeRequest):
    """
    Clear a rug-pull quarantine for a server (CWE-345) and accept its
    current tool definitions as the new approved baseline. Explicit,
    human-initiated action — this endpoint is the only way to lift
    quarantine once tool definitions have changed unexpectedly.
    """
    try:
        mcp_manager = get_mcp_manager()
        if not mcp_manager.is_initialized:
            return {"success": False, "message": "MCP manager not initialized"}
        result = mcp_manager.reauthorize_server(request.server_name, force=request.force)
        return result
    except Exception as e:
        logger.error(f"Error reauthorizing server {request.server_name}: {e}")
        raise HTTPException(status_code=500, detail=f"Error reauthorizing server: {str(e)}")

class OAuthServerRequest(BaseModel):
    server_name: str


def _oauth_server_config(server_name: str) -> Dict[str, Any]:
    cfg = (get_mcp_manager().server_configs or {}).get(server_name)
    if not cfg or not cfg.get("url"):
        raise HTTPException(status_code=404, detail=f"No remote MCP server named '{server_name}'")
    return cfg


@router.post("/oauth/sign-in")
async def oauth_sign_in(request: OAuthServerRequest):
    """Start an OAuth sign-in for a remote MCP server.

    Returns ``{"status": "redirect", "authorization_url"}`` for the GUI to
    open, ``"connected"`` when a stored or refreshed token was enough, or
    ``"error"`` with a message.  The browser's return lands on
    /oauth/callback; the server is then reconnected.
    """
    from app.utils import mcp_oauth
    cfg = _oauth_server_config(request.server_name)
    try:
        if mcp_oauth.oauth_settings(cfg, request.server_name) is None:
            return {"status": "error",
                    "message": f"'{request.server_name}' is not configured for OAuth "
                               f"(add \"oauth\": {{}} to its entry in mcp_config.json)"}
    except mcp_oauth.OAuthConfigError as e:
        return {"status": "error", "message": str(e)}
    mcp_manager = get_mcp_manager()

    async def reconnect():
        await mcp_manager.restart_server(request.server_name)

    return await mcp_oauth.start_sign_in(request.server_name, cfg, on_success=reconnect)


@router.get("/oauth/callback")
def oauth_callback(request: Request):
    """The authorization server's redirect back to Ziya.

    Only a ``state`` issued by a sign-in this process started is accepted;
    any other request gets an error page and changes nothing.
    """
    from app.utils import mcp_oauth
    ok, html = mcp_oauth.handle_callback(dict(request.query_params))
    return HTMLResponse(html, status_code=200 if ok else 400)


@router.post("/oauth/sign-out")
async def oauth_sign_out(request: OAuthServerRequest):
    """Forget a server's OAuth tokens and registration, then reconnect it
    (which reports that a sign-in is required)."""
    from app.utils import mcp_oauth
    cfg = _oauth_server_config(request.server_name)
    cleared = mcp_oauth.clear_tokens(request.server_name, cfg["url"])
    await get_mcp_manager().restart_server(request.server_name)
    return {"success": True, "cleared": cleared}


@router.post("/toggle-server")
async def toggle_server(request: ServerToggleRequest):
    """
    Enable or disable a specific MCP server.
    """
    try:
        # Check if MCP is enabled
        if not ziya_env("ZIYA_ENABLE_MCP"):
            return {
                "success": False,
                "message": "MCP is disabled. Use --mcp flag to enable MCP integration."
            }
            
        mcp_manager = get_mcp_manager()

        # Add debug logging
        logger.info(f"Toggle server request: {request.server_name} -> {request.enabled}")
        logger.info(f"MCP manager initialized: {mcp_manager.is_initialized}")

        if not mcp_manager.is_initialized:
            return {"success": False, "message": "MCP manager not initialized"}

        logger.info(f"Available server configs: {list(mcp_manager.server_configs.keys()) if mcp_manager.server_configs else 'None'}")
        # Redact the "auth" subtree before logging: server_configs is
        # populated verbatim from mcp_config.json, which may carry an
        # inline bearer token under config["auth"]["token"]. Logging the
        # raw dict at INFO level persists that token into any captured
        # stdout/log storage on every toggle call [PenPal #145, CWE-532].
        # Also env values, headers and an inline OAuth client secret.
        from app.utils.mcp_config_redact import redact_server_config
        safe_config = redact_server_config(mcp_manager.server_configs.get(request.server_name))
        logger.info(f"Server config for {request.server_name}: {safe_config}")
        
        # PenPal #131 [CWE-667] Race 1: perform the enable/disable RMW as a
        # single locked operation in the manager, rather than mutating
        # server_configs / _server_enabled_overrides / clients unlocked here.
        result = await mcp_manager.set_server_enabled(request.server_name, request.enabled)
        return result
        
    except Exception as e:
        logger.error(f"Error toggling server {request.server_name}: {e}")
        raise HTTPException(status_code=500, detail=f"Error toggling server: {str(e)}")

class WritePolicyUpdate(BaseModel):
    model_config = {"extra": "allow"}
    project_id: str
    safe_write_paths: Optional[List[str]] = None
    direct_write_mode: Optional[str] = None
    allowed_write_patterns: Optional[List[str]] = None
    allowed_interpreters: Optional[List[str]] = None
    always_blocked: Optional[List[str]] = None

@router.get("/write-policy/{project_id}")
def get_project_write_policy(project_id: str):
    """Get effective write policy for a project."""
    try:
        from app.storage.projects import ProjectStorage
        from app.utils.paths import get_ziya_home
        storage = ProjectStorage(get_ziya_home())
        project = storage.get(project_id)
        project_root = project.path if project else ""

        manager = get_write_policy_manager()
        manager.load_for_project(project_id, project_root)
        return {"policy": manager.get_effective_policy(), "project_id": project_id}
    except Exception as e:
        logger.error(f"Error getting write policy: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/write-policy")
def update_project_write_policy(request: WritePolicyUpdate):
    """Update per-project write policy overrides."""
    try:
        overrides = {}
        if request.direct_write_mode is not None:
            if request.direct_write_mode not in ("none", "new_files", "all_files"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid direct_write_mode: '{request.direct_write_mode}'. Must be 'none', 'new_files', or 'all_files'.",
                )
            overrides["direct_write_mode"] = request.direct_write_mode
        if request.safe_write_paths is not None:
            overrides["safe_write_paths"] = request.safe_write_paths
        if request.allowed_write_patterns is not None:
            # Normalize: split any comma-separated patterns into individual
            # entries so fnmatch sees one glob per list element.
            normalized = []
            for p in request.allowed_write_patterns:
                normalized.extend(s.strip() for s in p.split(',') if s.strip())
            overrides["allowed_write_patterns"] = normalized
        if request.allowed_interpreters is not None:
            overrides["allowed_interpreters"] = request.allowed_interpreters
        if request.always_blocked is not None:
            overrides["always_blocked"] = request.always_blocked

        manager = get_write_policy_manager()
        manager.update_project_policy(request.project_id, overrides)
        return {"success": True, "policy": manager.get_effective_policy()}
    except Exception as e:
        logger.error(f"Error updating write policy: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/permissions")
def get_mcp_permissions():
    """Get MCP permission settings."""
    manager = get_permissions_manager()
    return manager.get_permissions()

@router.post("/permissions/server")
def update_server_permission(request: ServerPermissionUpdateRequest):
    """Update permission for a specific server."""
    manager = get_permissions_manager()
    manager.update_server_permission(request.server_name, request.permission)
    return {"success": True, "message": f"Server '{request.server_name}' {request.permission}."}

@router.post("/permissions/tool")
def update_tool_permission(request: ToolPermissionUpdateRequest):
    """Update permission for a specific tool on a server."""
    manager = get_permissions_manager()
    manager.update_tool_permission(request.server_name, request.tool_name, request.permission)
    return {"success": True, "message": f"Permission for tool '{request.tool_name}' on server '{request.server_name}' updated."}

@router.get("/servers/{server_name}/details")
def get_mcp_server_details(server_name: str):
    """Get details (tools, resources, prompts) for a specific MCP server."""
    try:
        mcp_manager = get_mcp_manager()
        
        # Handle dynamic tools virtual server
        if server_name == "ondemand" or server_name == "dynamic":
            from app.mcp.dynamic_tools import get_dynamic_loader
            dynamic_loader = get_dynamic_loader()
            active_tools = dynamic_loader.get_active_tools()
            
            return {
                "tools": [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "inputSchema": tool.InputSchema.schema()
                    }
                    for tool in active_tools.values()
                ],
                "resources": [],
                "prompts": [],
                "logs": ["Dynamic tools loaded based on file selection"]
            }
        
        mcp_manager = get_mcp_manager()
        if not mcp_manager.is_initialized:
            raise HTTPException(status_code=404, detail="MCP not initialized")
        if server_name not in mcp_manager.clients:
            # No client for this name. A server rejected during config load is
            # removed from server_configs entirely, so it has no panel here to
            # populate — its explanation is reported by the config-findings
            # panel, which names the offending key and line. A 404 is therefore
            # correct rather than a dead end: every reachable state that has a
            # server panel also has a client, because preflight failures
            # register a diagnostic-carrying stub.
            raise HTTPException(status_code=404, detail="Server not found")
        
        client = mcp_manager.clients[server_name]
        
        return {
            "tools": [asdict(tool) for tool in client.tools],
            "resources": [asdict(resource) for resource in client.resources],
            "prompts": [asdict(prompt) for prompt in client.prompts],
            "logs": client.logs if hasattr(client, 'logs') else [],
            "startup_stage": getattr(client, "startup_stage", None),
            "preflight_failure": getattr(client, "preflight_failure", None),
            "startup_failure": getattr(client, "startup_failure", None),
        }
    except HTTPException:
        # Deliberate status codes (404 for unknown/uninitialized) must reach the
        # client unchanged. Without this the broad handler below rewrites them
        # as 500, so the frontend cannot tell "no such server" from "server
        # error" — a debugging dead end of the same kind this change removes.
        raise
    except Exception as e:
        logger.error(f"Error getting details for server {server_name}: {e}")
        raise HTTPException(status_code=500, detail=f"Error getting server details: {str(e)}")

# ============================================================================
# MCP REGISTRY ROUTES
# ============================================================================

async def _get_provider_stats(provider_id: str, provider) -> Dict[str, Any]:
    """Fetch a single provider's service count with timeout/error handling.

    Extracted so /registry/providers can fetch all providers concurrently
    instead of paying each provider's timeout sequentially.

    Returns {'count': int, 'error': Optional[str]}. The error message (when
    present) is surfaced to the frontend so a provider outage shows *why* it
    failed (e.g. "CLI not available. Install with: ...") instead of just an
    opaque zero count.
    """
    try:
        logger.info(f"Fetching services from provider {provider_id}...")
        services_result = await asyncio.wait_for(
            provider.list_services(max_results=1000),
            timeout=30.0
        )
        service_count = len(services_result['services'])
        logger.info(f"Provider {provider_id} successfully returned {service_count} services")
        return {'count': service_count, 'error': None}
    except asyncio.TimeoutError:
        logger.warning(f"Provider {provider_id} timed out after 30 seconds")
        return {'count': 0, 'error': f"Provider '{provider_id}' timed out after 30 seconds"}
    except Exception as e:
        logger.error(f"Provider {provider_id} failed: {type(e).__name__}: {e}")
        # Only log full traceback for unexpected errors, not network issues
        if not any(keyword in str(e).lower() for keyword in ['timeout', 'connection', 'network', 'unreachable']):
            logger.exception(f"Unexpected error from provider {provider_id}:")
        return {'count': 0, 'error': str(e)}


@router.get("/registry/providers")
async def get_registry_providers():
    """Get list of available registry providers."""
    from datetime import datetime
    try:
        # Force initialize providers like CLI does
        from app.mcp.registry.registry import initialize_registry_providers, get_provider_registry
        initialize_registry_providers()
        manager = get_registry_manager()
        provider_ids = manager.get_available_providers()
        
        registry = get_provider_registry()
        
        # Load enabled/disabled state from config (would be stored in a config file)
        # For now, assume all are enabled
        enabled_providers = set()  # This would come from a config file
        
        # Resolve providers first, then fetch all their stats concurrently
        # instead of paying each provider's up-to-30s timeout sequentially.
        resolved = [
            (provider_id, registry.get_provider(provider_id))
            for provider_id in provider_ids
        ]
        resolved = [(pid, p) for pid, p in resolved if p is not None]
        
        provider_stats = await asyncio.gather(
            *(_get_provider_stats(pid, p) for pid, p in resolved)
        )
        
        providers = []
        for (provider_id, provider), stat in zip(resolved, provider_stats):
            providers.append({
                'id': provider.identifier,
                'name': provider.name,
                'isInternal': provider.is_internal,
                'supportsSearch': provider.supports_search,
                'enabled': provider_id not in enabled_providers if enabled_providers else True,
                'stats': {
                    'totalServices': stat['count'],
                    'lastError': stat['error'] is not None,
                    'errorMessage': stat['error'],
                    'lastFetched': datetime.now().isoformat()
                }
            })
        
        return {'providers': providers}
        
    except Exception as e:
        logger.error(f"Error getting registry providers: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class ToggleRegistryRequest(BaseModel):
    model_config = {"extra": "allow"}
    provider_id: str
    enabled: bool

@router.post("/registry/providers/toggle")
def toggle_registry_provider(request: ToggleRegistryRequest):
    """Enable or disable a registry provider."""
    try:
        # This would update a configuration file or database
        # For now, just return success (the actual implementation would 
        # store this state and use it when initializing providers)
        
        logger.info(f"Registry {request.provider_id} {'enabled' if request.enabled else 'disabled'}")
        
        # In a real implementation, this would:
        # 1. Update a config file with enabled/disabled providers
        # 2. Restart the registry aggregator to pick up changes
        # 3. Clear any cached data from disabled providers
        
        return {
            'success': True,
            'provider_id': request.provider_id,
            'enabled': request.enabled,
            'message': f"Registry {request.provider_id} {'enabled' if request.enabled else 'disabled'}"
        }
        
    except Exception as e:
        logger.error(f"Error toggling registry provider: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class AddRegistryRequest(BaseModel):
    model_config = {"extra": "allow"}
    name: str
    baseUrl: str
    authType: str = 'none'
    authToken: Optional[str] = None
    authUsername: Optional[str] = None
    authPassword: Optional[str] = None

@router.post("/registry/providers/add")
def add_custom_registry(request: AddRegistryRequest):
    """Add a custom registry provider."""
    try:
        # This would create a new custom registry provider
        # For now, just return an error indicating it's not implemented
        
        return {
            'success': False,
            'error': 'Custom registry addition not yet implemented',
            'message': 'This feature will be available in a future update'
        }
        
    except Exception as e:
        logger.error(f"Error adding custom registry: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/registry/providers/{provider_id}/refresh")
async def refresh_registry_provider(provider_id: str):
    """Refresh a specific registry provider's data."""
    try:
        from app.mcp.registry.registry import get_provider_registry
        
        registry = get_provider_registry()
        provider = registry.get_provider(provider_id)
        
        if not provider:
            raise HTTPException(status_code=404, detail=f"Provider {provider_id} not found")
        
        # Force refresh by calling list_services with a flag
        # This would clear any caches and fetch fresh data
        result = await provider.list_services(max_results=1000)

        # This refreshes the PROVIDER but bypasses the aggregator, which
        # memoises both its unified listing and its search fan-out. Without
        # invalidating them, a refresh appears to do nothing for up to 5 min.
        from app.mcp.registry.aggregator import get_registry_aggregator
        get_registry_aggregator().invalidate_caches()
        
        return {
            'success': True,
            'provider_id': provider_id,
            'services_count': len(result['services']),
            'message': f"Registry {provider_id} refreshed successfully"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        error_str = str(e)
        # Handle auth errors gracefully
        if 'NotAuthorizedException' in error_str or 'Not Authorized' in error_str:
            logger.warning(f"Registry {provider_id} access not available (permissions required)")
            return {
                'success': False,
                'provider_id': provider_id,
                'services_count': 0,
                'message': f"Registry {provider_id} requires additional permissions"
            }
        logger.error(f"Error refreshing registry provider: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/registry/services")
async def get_registry_services(
    max_results: int = 2000,  # Increased to handle large registries
    provider_filter: Optional[str] = None
):
    """Get available services from all registries."""
    try:
        manager = get_registry_manager()
        
        # Parse provider filter
        providers = provider_filter.split(',') if provider_filter else None
        
        services = await manager.get_available_services(
            max_results=max_results,
            provider_filter=providers
        )
        
        # Add builtin tools as internal registry services
        builtin_services = []
        
        # Add time server as builtin
        builtin_services.append({
            'serviceId': 'builtin_time',
            'serviceName': 'Time Server',
            'serviceDescription': 'Provides current date and time information • Always available',
            'supportLevel': 'Recommended',
            'status': 'stable',
            'version': 1,
            'installationType': 'builtin',
            'createdAt': '2024-01-01T00:00:00.000Z',
            'lastUpdatedAt': '2024-01-01T00:00:00.000Z',
            'securityReviewLink': None,
            'repositoryUrl': None,
            'tags': ['builtin', 'utility', 'time'],
            'author': 'Ziya Team',
            'provider': {
                'id': 'builtin',
                'name': 'Ziya Builtin',
                'isInternal': True,
                'availableIn': ['builtin']
            },
            'downloadCount': 0,
            'starCount': 0,
            '_builtin_server': 'time',
            '_dependencies_available': True,
            '_available_tools': ['get_current_time']
        })
        
        # Add shell server as builtin
        builtin_services.append({
            'serviceId': 'builtin_shell',
            'serviceName': 'Shell Command Server',
            'serviceDescription': 'Execute shell commands with configurable safety controls • Configurable command allowlist and git operations',
            'supportLevel': 'Recommended',
            'status': 'stable',
            'version': 1,
            'installationType': 'builtin',
            'createdAt': '2024-01-01T00:00:00.000Z',
            'lastUpdatedAt': '2024-01-01T00:00:00.000Z',
            'securityReviewLink': None,
            'repositoryUrl': None,
            'tags': ['builtin', 'shell', 'commands', 'git'],
            'author': 'Ziya Team',
            'provider': {
                'id': 'builtin',
                'name': 'Ziya Builtin',
                'isInternal': True,
                'availableIn': ['builtin']
            },
            'downloadCount': 0,
            'starCount': 0,
            '_builtin_server': 'shell',
            '_dependencies_available': True,
            '_available_tools': ['run_shell_command']
        })
        
        try:
            from app.mcp.builtin_tools import BUILTIN_TOOL_CATEGORIES, get_builtin_tools_for_category, check_pcap_dependencies
            
            for category, config in BUILTIN_TOOL_CATEGORIES.items():
                # Skip hidden categories
                if config.get("hidden", False):
                    continue
                    
                # Check dependencies
                dependencies_available = True
                if category == "pcap_analysis":
                    dependencies_available = check_pcap_dependencies()
                
                # Get available tools
                tool_classes = get_builtin_tools_for_category(category)
                tool_names = []
                if dependencies_available:
                    try:
                        tool_names = [tool_class().name for tool_class in tool_classes]
                    except (AttributeError, TypeError, ValueError):
                        tool_names = []
                
                builtin_service = {
                    'serviceId': f'builtin_{category}',
                    'serviceName': config['name'],
                    'serviceDescription': config['description'] + f" • {len(tool_names)} tools available" if tool_names else config['description'] + " • Dependencies required",
                    'supportLevel': 'Recommended',  # Builtin tools are recommended
                    'status': 'stable',
                    'version': 1,
                    'installationType': 'builtin',
                    'createdAt': '2024-01-01T00:00:00.000Z',
                    'lastUpdatedAt': '2024-01-01T00:00:00.000Z',
                    'securityReviewLink': None,
                    'repositoryUrl': None,
                    'tags': ['builtin', 'enterprise', 'internal'],
                    'author': 'Ziya Team',
                    'provider': {
                        'id': 'builtin',
                        'name': 'Ziya Builtin',
                        'isInternal': True,
                        'availableIn': ['builtin']
                    },
                    'downloadCount': 0,
                    'starCount': 0,
                    '_builtin_category': category,
                    '_dependencies_available': dependencies_available,
                    '_available_tools': tool_names
                }
                builtin_services.append(builtin_service)
        except ImportError:
            pass
        
        # Convert external services to JSON-serializable format
        services_data = []
        
        # Handle builtin services
        for service in builtin_services:
            services_data.append(service)  # Already in correct format
        
        # Handle external services  
        for service in services:
            if hasattr(service, 'provider_metadata'):
                sources = service.provider_metadata.get('available_in', 
                    [service.provider_metadata.get('provider_id')])
            else:
                sources = ['unknown']
                
            sources = [s for s in sources if s]
            
            services_data.append({
                'serviceId': service.service_id,
                'serviceName': service.service_name,
                'serviceDescription': service.service_description,
                'supportLevel': service.support_level.value if hasattr(service.support_level, 'value') else service.support_level,
                'status': service.status.value if hasattr(service.status, 'value') else service.status,
                'version': service.version,
                'installationType': service.installation_type.value if hasattr(service.installation_type, 'value') else service.installation_type,
                'createdAt': service.created_at.isoformat() if hasattr(service.created_at, 'isoformat') else service.created_at,
                'lastUpdatedAt': service.last_updated_at.isoformat() if hasattr(service.last_updated_at, 'isoformat') else service.last_updated_at,
                'securityReviewLink': getattr(service, 'security_review_url', None),
                'repositoryUrl': getattr(service, 'repository_url', None),
                'tags': getattr(service, 'tags', []),
                'author': getattr(service, 'author', None),
                'provider': {
                    'id': service.provider_metadata.get('provider_id') if hasattr(service, 'provider_metadata') else 'unknown',
                    'name': sources[0] if sources else 'unknown',
                    'isInternal': service.provider_metadata.get('is_internal', False) if hasattr(service, 'provider_metadata') else False,
                    'availableIn': sources
                },
                'downloadCount': getattr(service, 'download_count', 0),
                'starCount': getattr(service, 'star_count', 0)
            })
        
        return {'services': services_data, 'total': len(services_data)}
        
    except Exception as e:
        logger.error(f"Error getting registry services: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class ToolSearchRequest(BaseModel):
    model_config = {"extra": "allow"}
    query: str
    maxTools: int = 20
    providers: Optional[List[str]] = None

@router.post("/registry/tools/search")
async def search_registry_tools(request: ToolSearchRequest):
    """Search for tools across registries."""
    try:
        manager = get_registry_manager()
        
        results = await manager.search_services_by_tools(
            query=request.query,
            provider_filter=request.providers
        )
        
        # Convert to JSON-serializable format
        results_data = []
        for result in results:
            service = result.service
            sources = service.provider_metadata.get('available_in',
                [service.provider_metadata.get('provider_id')])
            sources = [s for s in sources if s]
            
            results_data.append({
                'service': {
                    'serviceId': service.service_id,
                    'serviceName': service.service_name,
                    'serviceDescription': service.service_description,
                    'supportLevel': service.support_level.value,
                    'installationType': service.installation_type.value,
                    'tags': service.tags,
                    'provider': {
                        'id': service.provider_metadata.get('provider_id'),
                        'availableIn': sources
                    }
                },
                'matchingTools': [
                    {
                        'toolName': tool.tool_name,
                        'mcpServerId': tool.service_id,
                        'description': tool.description
                    }
                    for tool in result.matching_tools
                ],
                'relevanceScore': result.relevance_score
            })
        
        return {'results': results_data, 'total': len(results_data)}
        
    except Exception as e:
        logger.error(f"Error searching tools: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class InstallServiceRequest(BaseModel):
    model_config = {"extra": "allow"}
    service_id: str
    provider_id: Optional[str] = None

@router.post("/registry/services/install")
async def install_registry_service(request: InstallServiceRequest):
    """Install a service from the registry."""
    try:
        manager = get_registry_manager()
        
        result = await manager.install_service(
            service_id=request.service_id,
            provider_id=request.provider_id
        )
        
        # A failed install must not answer 200. The frontend keys off the HTTP
        # status, so returning an error dict with 200 is what made a server
        # that never started look installed — registry description shown, zero
        # tools, no reason given.
        #
        # The detail is a structured record rather than one flattened string:
        # the registry CLI's own diagnosis (e.g. an access-denied on a version
        # set with a remediation link) is multi-line, and the client log tail
        # and hint were previously discarded here, so the browser had nothing
        # to render but a truncated toast. 'message' preserves the old flat
        # shape for any reader that expects a string.
        if result.get('status') == 'error':
            message = result.get('error') or 'Installation failed'
            for extra in ('detail', 'hint'):
                if result.get(extra):
                    message = f"{message}\n\n{result[extra]}"
            raise HTTPException(status_code=400, detail={
                'message': message,
                'error': result.get('error') or 'Installation failed',
                'detail': result.get('detail'),
                'hint': result.get('hint'),
                'failure_code': result.get('failure_code'),
                'logs': list(result.get('logs') or [])[-20:],
                'server_name': result.get('server_name'),
            })

        return result
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error installing service: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class UninstallServiceRequest(BaseModel):
    model_config = {"extra": "allow"}
    server_name: str

@router.post("/registry/services/uninstall")
async def uninstall_registry_service(request: UninstallServiceRequest):
    """Uninstall a registry service."""
    try:
        manager = get_registry_manager()
        
        result = await manager.uninstall_service(request.server_name)

        # Same contract as install: a failure must not answer 200. The
        # frontend keys off the HTTP status, so returning the error dict with
        # 200 showed "Service uninstalled successfully" for a server that was
        # not found or was refused as non-registry.
        if result.get('status') == 'error':
            raise HTTPException(status_code=400, detail=result.get('error') or 'Uninstall failed')

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error uninstalling service: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# Builtin Tools API endpoints
class BuiltinToolToggleRequest(BaseModel):
    model_config = {"extra": "allow"}
    """Request model for toggling builtin tools."""
    category: str
    enabled: bool

@router.get("/builtin-tools/status")
def get_builtin_tools_status():
    """Get status of all builtin tool categories."""
    try:
        from app.mcp.builtin_tools import (
            BUILTIN_TOOL_CATEGORIES,
            is_builtin_category_enabled,
            get_builtin_tools_for_category,
            check_pcap_dependencies
        )
        
        categories = {}
        
        for category, config in BUILTIN_TOOL_CATEGORIES.items():
            # Skip hidden categories
            if config.get("hidden", False):
                continue
                
            # Check if dependencies are available
            dependencies_available = True
            if category == "pcap_analysis":
                dependencies_available = check_pcap_dependencies()
            
            # Get available tools for this category
            available_tool_classes = get_builtin_tools_for_category(category)
            
            categories[category] = {
                "name": config["name"],
                "description": config["description"],
                "enabled": is_builtin_category_enabled(category),
                "enabled_by_default": config["enabled_by_default"],
                "dependencies_available": dependencies_available,
                "requires_dependencies": config.get("requires_dependencies", []),
                "available_tools": [tool_class().name for tool_class in available_tool_classes],
                "tool_count": len(available_tool_classes)
            }
        
        return {
            "success": True,
            "categories": categories
        }
        
    except Exception as e:
        logger.error(f"Error getting builtin tools status: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/builtin-tools/toggle")
def toggle_builtin_tool_category(request: BuiltinToolToggleRequest):
    """Enable or disable a builtin tool category."""
    try:
        from app.mcp.builtin_tools import BUILTIN_TOOL_CATEGORIES, set_builtin_category_enabled
        
        if request.category not in BUILTIN_TOOL_CATEGORIES:
            raise HTTPException(status_code=400, detail=f"Unknown builtin tool category: {request.category}")
        
        # Persists to the user state store, mirrors into the env var and
        # clears both caches (design/capabilities-hub.md "Environment").
        set_builtin_category_enabled(request.category, request.enabled)
        
        action = "enabled" if request.enabled else "disabled"
        logger.info(f"Builtin tool category '{request.category}' {action}")
        
        return {
            "success": True,
            "message": f"Builtin tool category '{request.category}' {action}",
            "category": request.category,
            "enabled": request.enabled
        }
        
    except Exception as e:
        logger.error(f"Error toggling builtin tool category: {e}")
        raise HTTPException(status_code=500, detail=str(e))
@router.get("/registry/services/installed")
async def get_installed_registry_services():
    """Get list of installed registry services."""
    try:
        manager = get_registry_manager()
        mcp_manager = get_mcp_manager()
        
        from app.utils.mcp_installed_listing import (
            installed_entry_to_api, correlate_server_to_registry,
        )
        # Services explicitly installed via the registry. The manager returns
        # snake_case records; the frontend's InstalledService type is camelCase
        # and ServiceCard drops any entry without `serviceId`, so convert here.
        services = [
            installed_entry_to_api(svc) for svc in manager.get_installed_services()
        ]
        
        # Service IDs already accounted for
        accounted_service_ids = set()
        for svc in services:
            accounted_service_ids.add(svc.get('serviceId'))
        
        # Add builtin MCP servers (time, shell) if they're enabled
        if mcp_manager.is_initialized:
            # Check time server
            if 'time' in mcp_manager.clients:
                time_client = mcp_manager.clients['time']
                if time_client.is_connected:
                    accounted_service_ids.add('builtin_time')
                    services.append({
                        'serverName': 'time',
                        'serviceId': 'builtin_time',
                        'serviceName': 'Time Server',
                        'enabled': True,
                        'provider': {'id': 'builtin', 'name': 'Ziya Builtin'}
                    })
            
            # Check shell server
            if 'shell' in mcp_manager.clients:
                shell_client = mcp_manager.clients['shell']
                shell_config = mcp_manager.server_configs.get('shell', {})
                is_enabled = shell_config.get('enabled', True)
                if shell_client.is_connected or is_enabled:
                    accounted_service_ids.add('builtin_shell')
                    services.append({
                        'serverName': 'shell',
                        'serviceId': 'builtin_shell',
                        'serviceName': 'Shell Command Server',
                        'enabled': is_enabled,
                        'provider': {'id': 'builtin', 'name': 'Ziya Builtin'}
                    })
            
            # Now correlate any other MCP servers with registry entries
            # Get all available services from registry for correlation
            try:
                all_registry_services = await manager.get_available_services(max_results=10000)
                
                for server_name, client in mcp_manager.clients.items():
                    # Skip if already accounted for
                    if any(s.get('serverName') == server_name for s in services):
                        continue
                    
                    if not client.is_connected:
                        continue
                    
                    server_config = mcp_manager.server_configs.get(server_name, {})
                    # A registry install is listed above from its config
                    # record; never re-derive it by name matching.
                    if server_config.get('registry_provider'):
                        continue
                    
                    matched_service = correlate_server_to_registry(
                        server_name, server_config, all_registry_services
                    )
                    
                    if matched_service and matched_service.service_id not in accounted_service_ids:
                        accounted_service_ids.add(matched_service.service_id)
                        services.append({
                            'serverName': server_name,
                            'serviceId': matched_service.service_id,
                            'serviceName': matched_service.service_name,
                            'version': matched_service.version,
                            'supportLevel': matched_service.support_level.value if hasattr(matched_service.support_level, 'value') else matched_service.support_level,
                            'installedAt': None,
                            'enabled': server_config.get('enabled', True),
                            'provider': {
                                'id': matched_service.provider_metadata.get('provider_id') if hasattr(matched_service, 'provider_metadata') else 'unknown',
                                'name': matched_service.provider_metadata.get('provider_id') if hasattr(matched_service, 'provider_metadata') else 'Unknown',
                                'isInternal': matched_service.provider_metadata.get('is_internal', False) if hasattr(matched_service, 'provider_metadata') else False,
                                'availableIn': matched_service.provider_metadata.get('available_in', []) if hasattr(matched_service, 'provider_metadata') else []
                            },
                            'installationType': matched_service.installation_type.value if hasattr(matched_service.installation_type, 'value') else matched_service.installation_type,
                            'repositoryUrl': matched_service.repository_url if hasattr(matched_service, 'repository_url') else None,
                            'securityReviewLink': matched_service.security_review_url if hasattr(matched_service, 'security_review_url') else None,
                            'serviceDescription': matched_service.service_description,
                            '_manually_configured': True  # Flag to indicate this wasn't installed via registry
                        })
                
            except Exception as e:
                logger.warning(f"Error correlating MCP servers with registry: {e}")
        
        return {'services': services, 'total': len(services)}
        
    except Exception as e:
        logger.error(f"Error getting installed services: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/registry/services/{service_id}/preview")
async def get_service_preview(service_id: str, provider_id: Optional[str] = None):
    """Get preview of a service without installing it."""
    try:
        from app.mcp.registry.registry import get_provider_registry
        
        registry = get_provider_registry()
        
        # Find the provider
        if provider_id:
            provider = registry.get_provider(provider_id)
        else:
            # Search all providers
            providers = registry.get_available_providers(include_internal=True)
            provider = None
            for p in providers:
                try:
                    service = await p.get_service_detail(service_id)
                    provider = p
                    break
                except Exception:
                    continue
        
        if not provider:
            raise HTTPException(status_code=404, detail=f"Service {service_id} not found")
        
        # Get service detail
        service = await provider.get_service_detail(service_id)
        
        # Get installation preview
        preview = await provider.get_installation_preview(service_id)
        
        return {
            'serviceId': service.service_id,
            'serviceName': service.service_name,
            'serviceDescription': service.service_description,
            'supportLevel': service.support_level.value,
            'installationType': service.installation_type.value,
            'repositoryUrl': service.repository_url,
            'tags': service.tags,
            # Provenance the browse list does not carry; a reviewer needs the
            # CTI/bindle to know who owns what they are about to run.
            'status': service.status.value,
            'version': service.version,
            'createdAt': service.created_at.isoformat(),
            'lastUpdatedAt': service.last_updated_at.isoformat(),
            'cti': (service.provider_metadata or {}).get('cti'),
            'bindleId': (service.provider_metadata or {}).get('bindleId'),
            'providerId': provider.identifier,
            'installationInstructions': service.installation_instructions,
            'preview': preview,
            'requiredEnvVars': service.installation_instructions.get('env_vars', []),
            'securityReviewUrl': service.security_review_url
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting service preview: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class FavoritesRequest(BaseModel):
    model_config = {"extra": "allow"}
    favorites: List[str]

@router.post("/registry/favorites")
def update_favorites(request: FavoritesRequest):
    """Update user's favorite services."""
    # Store in user config, encryption-aware [PenPal #143, CWE-311].
    config_path = Path.home() / ".ziya" / "registry_favorites.json"
    config_path.parent.mkdir(exist_ok=True)
    
    write_json_file(config_path, {'favorites': request.favorites})
    
    return {'success': True, 'favorites': request.favorites}

@router.get("/registry/favorites")
def get_favorites():
    """Get user's favorite services."""
    config_path = Path.home() / ".ziya" / "registry_favorites.json"
    
    data = read_json_file(config_path)
    if data is not None:
        return {'favorites': data.get('favorites', [])}
    
    return {'favorites': []}
