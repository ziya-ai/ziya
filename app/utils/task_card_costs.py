"""What a Task Card's scopes put into every model call of a task, in tokens.

A Task block's prompt starts with the tool definitions it is offered and the
full text of every skill in its scope, and both are sent again with each
model call of the block.  An empty ``scope.tools`` means every tool: measured
on this install (2026-12-01) that was 195 definitions and 92,173 tokens, 64 %
of a block's first call, against 5,826 for a scope naming three tools.  The
authoring-time lint (``task_card_validation._check_costs``) reports those
figures while the card can still be changed for nothing; this module
supplies them from the live tool set and skill store.

Nothing here starts an MCP server, writes a record or raises: a figure that
cannot be obtained is ``None``, and the lint then says nothing.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.utils.logging_utils import logger

# Characters of an as-sent tool definition (``json.dumps`` of its name,
# description and input schema) per token.  Fitted on 383 definitions whose
# token counts were measured one request each on 2026-12-01: 444,751
# characters, 167,152 tokens.  Per server (three or more tools) the estimate
# is within -5 % .. +20 % of the measured count, median +2 %.
TOOL_DEF_CHARS_PER_TOKEN = 2.66


def _as_sent(tool: Any) -> Dict[str, Any]:
    """A tool's definition as the executor sends it (``_convert_tool_schema``):
    the server's real schema from ``metadata``, else the tool's own."""
    md = getattr(tool, "metadata", None)
    schema = md.get("input_schema") if isinstance(md, dict) else None
    if schema is None:
        schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
    if not isinstance(schema, dict):
        try:
            schema = schema.model_json_schema()
        except Exception:  # noqa: BLE001 -- what the executor falls back to
            schema = {"type": "object", "properties": {}}
    return {"name": getattr(tool, "name", "") or "",
            "description": getattr(tool, "description", "") or "",
            "input_schema": schema}


def definition_tokens(tools: Iterable[Any]) -> int:
    """Estimated tokens of a tools array holding ``tools``."""
    chars = sum(len(json.dumps(_as_sent(t))) for t in tools)
    return int(chars / TOOL_DEF_CHARS_PER_TOKEN)


class LiveCardCosts:
    """Prices for one project, from this process's tool set and skill store."""

    def __init__(self, project_id: Optional[str], project_root: Optional[str]):
        self.project_id = project_id
        self.project_root = project_root
        self._tools: Dict[Tuple[str, ...], Optional[Tuple[int, int]]] = {}
        self._skills: Dict[str, Optional[Tuple[str, int]]] = {}

    def tools(self, names: Optional[Iterable[str]] = None) -> Optional[Tuple[int, int]]:
        """``(definitions, tokens)`` a task is sent when its scope names
        ``names``; every tool on hand when it names none.  None when the
        tool set is not loaded in this process."""
        key = tuple(sorted(n for n in (names or ()) if n))
        if key not in self._tools:
            self._tools[key] = self._price_tools(list(key))
        return self._tools[key]

    def _price_tools(self, names: List[str]) -> Optional[Tuple[int, int]]:
        try:
            from app.mcp.manager import get_mcp_manager
            if not get_mcp_manager().is_initialized:
                return None
            # The steps StreamingToolExecutor._load_and_prepare_tools takes
            # for a task: the registered tools, the project's tool modes,
            # the bench filter (shelved and not-yet-loaded servers are not
            # in context), then the scope's allowlist plus the floor.
            from app.mcp.enhanced_tools import DirectMCPTool, create_secure_mcp_tools
            from app.utils.bench_prompt import apply_mcp_filter, mcp_filter_for_root
            from app.utils.project_tool_modes import apply_to_tools
            from app.utils.task_tool_floor import filter_tools_by_scope
            tools = list(create_secure_mcp_tools())
            tools, _added, _removed = apply_to_tools(tools, self.project_root, wrap=DirectMCPTool)
            filt = mcp_filter_for_root(self.project_root, None, tools=tools,
                                       tool_allowlist=names or None)
            tools, _withheld = apply_mcp_filter(tools, filt)
            if names:
                tools = filter_tools_by_scope(tools, names)
            return len(tools), definition_tokens(tools)
        except Exception as e:  # noqa: BLE001 -- no figure, no finding
            logger.debug(f"task_card_costs: tools not priced: {e}")
            return None

    def skill(self, ref: str) -> Optional[Tuple[str, int]]:
        """``(name, characters)`` of the text a skill in ``scope.skills`` adds
        to the system prompt; None when it cannot be found.  Characters, not
        tokens: measured skill text ran from 2.1 to 3.1 characters per token,
        so the lint states a range rather than one figure."""
        if ref not in self._skills:
            self._skills[ref] = self._price_skill(ref)
        return self._skills[ref]

    def _price_skill(self, ref: str) -> Optional[Tuple[str, int]]:
        if not self.project_id or not (ref or "").strip():
            return None
        try:
            from app.services.token_service import TokenService
            from app.storage.skills import SkillStorage
            from app.utils.paths import get_project_dir
            from app.utils.skill_match import find_skill
            from app.utils.skill_resources import skill_activation_body
            storage = SkillStorage(get_project_dir(self.project_id), TokenService(),
                                   workspace_path=self.project_root or None)
            # By id or by any spelling of its name, as the task executor
            # resolves scope.skills (task_executor._load_skill_prompts).
            skill = storage.get(ref)
            if not skill:
                found = find_skill(ref, storage.list())
                skill = (storage.get(found.id)
                         if found is not None and not getattr(found, "prompt", "") else found)
            if not skill:
                return None
            body = skill_activation_body(skill)
            if not body:
                return None
            return skill.name, len(f"[Active Skill: {skill.name}]\n{body}")
        except Exception as e:  # noqa: BLE001 -- no figure, no finding
            logger.debug(f"task_card_costs: skill {ref!r} not priced: {e}")
            return None
