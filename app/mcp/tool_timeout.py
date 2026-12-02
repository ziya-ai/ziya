"""Select the tool deadline consistently for MCP transport and manager waits."""
from typing import Any


def requested_timeout(tool_name: str, arguments: Any, tools) -> Any:
    """Explicit timeout, shell task default, then the selected tool's schema.

    Return the raw explicit/schema value: callers retain their existing
    numeric conversion and invalid-value fallback. This selects waiting
    time only; grant authorization remains in the execution policy.
    """
    args = arguments if isinstance(arguments, dict) else {}
    explicit = args.get("timeout")
    if explicit is not None:
        return explicit
    if tool_name == "run_shell_command":
        scope = args.get("_task_scope")
        if isinstance(scope, dict):
            try:
                raw = scope.get("shell_timeout_secs")
                granted = int(raw) if raw else None
            except (TypeError, ValueError, OverflowError):
                granted = None
            if granted is not None and granted > 0:
                return granted
    for tool in tools or ():
        if tool.name == tool_name:
            schema = tool.inputSchema
            properties = schema.get("properties") if isinstance(schema, dict) else None
            prop = properties.get("timeout") if isinstance(properties, dict) else None
            return prop.get("default") if isinstance(prop, dict) else None
    return None
