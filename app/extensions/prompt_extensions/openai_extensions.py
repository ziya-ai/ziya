"""
OpenAI-specific prompt extensions.

Native OpenAI tool-instruction cleanup and GPT-6 troubleshooting guidance
shared with Bedrock-hosted OpenAI models.
"""

import re
from app.utils.prompt_extensions import prompt_extension
from app.utils.logging_utils import logger


@prompt_extension(
    name="openai_gpt_family_extension",
    extension_type="family",
    target="openai-gpt",
    config={
        "enabled": True,
        "priority": 20,
    },
)
def openai_gpt_family_extension(prompt: str, context: dict) -> str:
    """
    Adjust prompt for OpenAI GPT family models.

    Removes XML-based tool instructions (OpenAI uses native function calling)
    and adds GPT-specific guidance.
    """
    if not context.get("config", {}).get("enabled", True):
        return prompt

    # Strip XML tool instructions that conflict with native function calling
    cleaned = re.sub(
        r"\n\n## MCP Tool Usage - CRITICAL INSTRUCTIONS.*",
        "",
        prompt,
        flags=re.DOTALL,
    )

    if len(cleaned) < len(prompt):
        logger.info("OPENAI_EXTENSION: Removed conflicting XML tool instructions")

    return gpt6_troubleshooting_extension(cleaned, context)


@prompt_extension(
    name="gpt6_troubleshooting_extension",
    extension_type="family",
    target="oss_openai_gpt",
    config={"enabled": True, "priority": 20},
)
def gpt6_troubleshooting_extension(prompt: str, context: dict) -> str:
    """Guide GPT-6 on either provider without changing other GPT models."""
    if not context.get("config", {}).get("enabled", True):
        return prompt
    # Use the request's model, never the process-wide default. Native OpenAI
    # calls this after cleanup; Bedrock invokes it through its family hook.
    model = context.get("model_name") or context.get("model_id") or ""
    if not re.match(r"^(?:(?:us|eu|apac|global)\.)?(?:openai\.)?gpt-6(?:\.\d+)*(?:-|$)", model):
        return prompt
    return prompt + """

GPT-6: TROUBLESHOOT REPORTED PROBLEMS
When the user presents a problem, failure, unexpected behavior, or error,
start troubleshooting in the same turn unless they explicitly ask only to
document, summarize, or defer it. Do not stop at cataloging symptoms,
creating a tracking item, listing possible causes, or offering to investigate.

Use the evidence already in context, then read the relevant code or logs,
inspect state, and run permitted diagnostics or tests to distinguish causes.
Take the first concrete investigative step now; a plan is not a substitute
for investigation. Do not ask whether to investigate or ask for information
you can obtain with your available tools.

Follow testable hypotheses through to evidence. Report what you established,
the supporting evidence, and the fix or precise blocker. Do not present an
untested hypothesis as a confirmed cause. Preserve existing write policies,
approval requirements, and explicit limits on changes: initiative to diagnose
does not authorize destructive actions or unrelated fixes.
"""
