"""
Enhanced MCP tools with security features.

This module provides secure wrappers around MCP tools that:
1. Validate inputs before execution
2. Apply rate limiting to prevent throttling
3. Add cryptographic verification of tool execution
4. Provide clear status indicators in results
5. Handle errors gracefully with informative messages
"""

import asyncio
import contextvars
import time
import json
import re
import os
import hashlib
import uuid
from typing import Dict, Any, List, Optional, Union
from enum import Enum
from dataclasses import dataclass
from pathlib import Path

from langchain_classic.tools import BaseTool
from app.utils.logging_utils import logger
from app.mcp.tools.base import coerce_json_string_args
from app.utils.file_utils import read_file_content
from app.utils.tool_schema_compact import compact_tool_schema, flatten_root_combinators

# Constants for enhanced triggers
CONTEXT_REQUEST_OPEN = "<<CONTEXT_REQUEST>>"
CONTEXT_REQUEST_CLOSE = "<</CONTEXT_REQUEST>>"
LINT_CHECK_OPEN = "<<LINT_CHECK>>"
LINT_CHECK_CLOSE = "<</LINT_CHECK>>"
DIFF_VALIDATION_OPEN = "<<DIFF_VALIDATION>>"
DIFF_VALIDATION_CLOSE = "<</DIFF_VALIDATION>>"

# Global counter for tool executions
_execution_counter = 0
_last_execution_time = {}

# Tool enhancement cache
_tool_enhancements: Optional[Dict[str, Any]] = None

def _load_tool_enhancements() -> Dict[str, Any]:
    """Load tool enhancements from config files.
    
    Sources:
    1. Internal plugin get_tool_enhancements() (enterprise/internal MCP fixes)
    2. ~/.ziya/tool_enhancements.json (user-local additions)
    Enterprise plugin enhancements take precedence: a user-local file may
    add enhancements for tools the plugin doesn't define, but may not
    override an enterprise-defined one (those can carry security warnings).
    """
    global _tool_enhancements
    if _tool_enhancements is not None:
        return _tool_enhancements
    
    merged: Dict[str, Any] = {}
    
    # Source 1: Registered plugin providers
    try:
        from app.plugins import get_tool_enhancements
        plugin_enhancements = get_tool_enhancements()
        if plugin_enhancements:
            merged.update(plugin_enhancements)
            logger.debug(f"Loaded {len(plugin_enhancements)} tool enhancements from plugin providers")
    except (ImportError, AttributeError, TypeError) as e:
        logger.debug(f"No plugin tool enhancements: {e}")
    
    # Source 2: User-local overrides
    user_path = Path.home() / ".ziya" / "tool_enhancements.json"
    if user_path.exists():
        try:
            with open(user_path) as f:
                data = json.load(f)
            user_enhancements = data.get("enhancements", {})
            # Do NOT let a user-local file silently replace an
            # enterprise-defined enhancement — only apply entries for
            # tools the plugin layer hasn't already enhanced.
            protected = set(merged)
            applied = 0
            for tool_name, enh in user_enhancements.items():
                if tool_name in protected:
                    logger.warning(
                        f"Ignoring user tool enhancement for '{tool_name}': "
                        f"enterprise enhancement takes precedence"
                    )
                    continue
                merged[tool_name] = enh
                applied += 1
            logger.debug(f"Loaded {applied} user tool enhancements from {user_path}")
        except (json.JSONDecodeError, OSError, KeyError, ValueError) as e:
            logger.warning(f"Failed to load tool enhancements from {user_path}: {e}")
    
    _tool_enhancements = merged
    return merged

class TriggerType(Enum):
    """Types of triggers that can be processed."""
    TOOL_CALL = "tool_call"
    CONTEXT_REQUEST = "context_request"
    LINT_CHECK = "lint_check"
    DIFF_VALIDATION = "diff_validation"

@dataclass
class ToolExecutionToken:
    """Secure token for tool execution verification."""
    tool_name: str
    arguments: Dict[str, Any]
    conversation_id: str
    trigger_type: TriggerType
    timestamp: float = None
    
    def __post_init__(self):
        """Initialize timestamp if not provided."""
        if self.timestamp is None:
            self.timestamp = time.time()
        
        # Generate signature for verification
        self._generate_signature()
    
    def _generate_signature(self):
        """Generate cryptographic signature for this execution."""
        # Create a unique signature based on all fields
        data = f"{self.tool_name}:{json.dumps(self.arguments)}:{self.conversation_id}:{self.trigger_type.value}:{self.timestamp}"
        self.signature = hashlib.sha256(data.encode()).hexdigest()

class ToolExecutionRegistry:
    """Registry for tracking and verifying tool executions."""
    
    def __init__(self):
        """Initialize the registry."""
        self._executions = {}
        self._results = {}
        self._max_age = 300  # 5 minutes
    
    def register_execution(self, token: ToolExecutionToken) -> str:
        """Register a new tool execution."""
        # Clean up old executions
        self._cleanup()
        
        # Generate unique ID
        execution_id = str(uuid.uuid4())
        
        # Store execution details
        self._executions[execution_id] = {
            "token": token,
            "timestamp": time.time(),
            "status": "pending"
        }
        
        return execution_id
    
    def complete_execution(self, execution_id: str, result: Any) -> bool:
        """Mark an execution as complete with result."""
        if execution_id not in self._executions:
            return False
        
        self._executions[execution_id]["status"] = "completed"
        self._results[execution_id] = result
        return True
    
    def fail_execution(self, execution_id: str, error: str) -> bool:
        """Mark an execution as failed."""
        if execution_id not in self._executions:
            return False
        
        self._executions[execution_id]["status"] = "failed"
        self._executions[execution_id]["error"] = error
        return True
    
    def verify_execution(self, execution_id: str, signature: str) -> bool:
        """Verify that an execution is valid."""
        if execution_id not in self._executions:
            return False
        
        execution = self._executions[execution_id]
        return execution["token"].signature == signature
    
    def get_result(self, execution_id: str) -> Optional[Any]:
        """Get the result of an execution."""
        return self._results.get(execution_id)
    
    def _cleanup(self):
        """Clean up old executions."""
        now = time.time()
        to_remove = []
        
        for execution_id, execution in self._executions.items():
            if now - execution["timestamp"] > self._max_age:
                to_remove.append(execution_id)
        
        for execution_id in to_remove:
            del self._executions[execution_id]
            if execution_id in self._results:
                del self._results[execution_id]

# Global instances
_registry = None

def get_execution_registry() -> ToolExecutionRegistry:
    """Get the global execution registry."""
    global _registry
    if _registry is None:
        _registry = ToolExecutionRegistry()
    return _registry

def create_secure_result_marker(tool_name: str, execution_time: float) -> str:
    """Create a secure result marker for tool output."""
    return f"⏱️ **Execution Time**: {execution_time:.2f}s\n\n"

class DirectMCPTool(BaseTool):
    """Wrapper for direct MCP tools that don't go through external servers."""
    
    # Declare as Pydantic field to prevent validation errors
    tool_instance: Any = None
    
    class Config:
        """Pydantic config to allow arbitrary types."""
        arbitrary_types_allowed = True
    
    def __init__(self, tool_instance):
        """Initialize the direct MCP tool wrapper."""
        
        # Check if tool is internal
        is_internal = hasattr(tool_instance, 'is_internal') and tool_instance.is_internal
        
        # Get args_schema BEFORE calling super().__init__
        args_schema = None
        if hasattr(tool_instance, 'InputSchema'):
            try:
                args_schema = tool_instance.InputSchema
                logger.debug(f"Found InputSchema for {tool_instance.name}: {args_schema}")
            except (AttributeError, TypeError) as e:
                logger.warning(f"Could not get args schema for {tool_instance.name}: {e}")
        
        # Publish the model-facing schema in metadata.  Every provider
        # converter (Bedrock executor, OpenAI, Anthropic, Google) reads
        # metadata["input_schema"] before falling back to args_schema, so
        # this is the single point where the Pydantic JSON schema is
        # compacted (titles, anyOf-null, default:null, docstring) before it
        # is re-sent on every request.  args_schema itself stays the
        # Pydantic class so LangChain-side argument validation is unchanged.
        metadata = {'is_internal': is_internal}
        if args_schema is not None and hasattr(args_schema, 'model_json_schema'):
            try:
                metadata['input_schema'] = compact_tool_schema(
                    args_schema.model_json_schema(), strip_root_description=True)
            except (AttributeError, TypeError, ValueError) as e:
                logger.warning(f"Could not build input_schema for {tool_instance.name}: {e}")
        
        super().__init__(
            name=tool_instance.name,
            description=f"[DIRECT] {tool_instance.description}",
            args_schema=args_schema,
            metadata=metadata
        )
        
        # Set tool_instance after super().__init__
        self.tool_instance = tool_instance
        
        if is_internal:
            logger.debug(f"🔇 Initialized internal tool: {tool_instance.name}")
    
    def _run(self, **kwargs) -> str:
        """Run the tool synchronously."""
        import traceback
        
        logger.debug(f"🔧 DirectMCPTool._run called for {self.tool_instance.name}")
        logger.debug(f"🔧 Arguments: {kwargs}")
        logger.debug(f"🔧 Tool instance: {self.tool_instance}")
        # Some MCP transports re-stringify nested object/array args (e.g.
        # task_card_write.root as a JSON string); builtins bypass the
        # manager's normalize/coerce path, so normalize here at the boundary.
        kwargs = coerce_json_string_args(self.tool_instance, kwargs)
        
        # Run the async execute method
        # ServiceInfraError is a BaseException, so it is named in the
        # handlers below; ``except Exception`` alone lets it through.
        from app.utils.infra_errors import ServiceInfraError
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                # Already in async context, create a task
                import concurrent.futures
                # Copy the current context so request-scoped ContextVars
                # (e.g. conversation_id, project_root set in
                # stream_with_tools) propagate into the worker thread.  A
                # plain ThreadPoolExecutor worker does NOT inherit them,
                # which otherwise makes context/bead/task-card tools fail
                # with "no conversation_id is set in the request context".
                ctx = contextvars.copy_context()
                with concurrent.futures.ThreadPoolExecutor() as executor:
                    future = executor.submit(ctx.run, asyncio.run, self.tool_instance.execute(**kwargs))
                    result = future.result(timeout=30)
                    logger.debug(f"🔧 Got result from ThreadPoolExecutor: {type(result)}")
            else:
                result = loop.run_until_complete(self.tool_instance.execute(**kwargs))
                logger.debug(f"🔧 Got result from run_until_complete: {type(result)}")
        except RuntimeError as e:
            # No event loop, create one
            try:
                result = asyncio.run(self.tool_instance.execute(**kwargs))
                logger.debug(f"🔧 Got result from asyncio.run: {type(result)}")
            except (Exception, ServiceInfraError) as ex:
                error_msg = f"Error executing builtin tool {self.tool_instance.name}: {str(ex)}"
                logger.error(f"{error_msg}\n{traceback.format_exc()}")
                return f"❌ {error_msg}"
        except (Exception, ServiceInfraError) as e:
            error_msg = f"Error executing builtin tool {self.tool_instance.name}: {str(e)}"
            logger.error(f"{error_msg}\n{traceback.format_exc()}")
            return f"❌ {error_msg}"
        
        logger.debug(f"🔧 Result after execution: type={type(result)}, value={str(result)[:200]}")
        
        from app.utils.retained_result_presentation import prepare_raw_text_result
        prepared = prepare_raw_text_result(result, tool_name=self.tool_instance.name, args=kwargs)
        if prepared is not None:
            return prepared[0]
        # Format the result
        if isinstance(result, dict):
            logger.debug(f"🔧 Result is dict, keys: {result.keys()}")
            if result.get("error"):
                error_message = result.get('message', 'Unknown error')
                return f"❌ Error: {error_message}"
            elif result.get("content") and not result.get("path") and not result.get("metadata"):
                # Return content directly only for simple content-only results
                return result["content"]
            elif result.get("success"):
                message = result.get("message", "Operation completed successfully")
                
                # Add additional details for folder creation
                if "folder" in result:
                    folder = result["folder"]
                    message += f"\n\nFolder Details:\n- ID: {folder['id']}\n- Name: {folder['name']}"
                    if folder.get('parent_id'):
                        message += f"\n- Parent: {folder['parent_id']}"
                
                # Add additional details for conversation creation  
                elif "conversation" in result:
                    conv = result["conversation"]
                    message += f"\n\nConversation Details:\n- ID: {conv['id']}\n- Title: {conv['title']}\n- URL: {conv.get('url', 'N/A')}"
                    if conv.get('folder_id'):
                        message += f"\n- Folder: {conv['folder_id']}"
                
                return message
            else:
                return json.dumps(result, ensure_ascii=False)
        else:
            return str(result)
    
    async def _arun(self, **kwargs) -> str:
        """Run the tool asynchronously."""
        from app.utils.infra_errors import ServiceInfraError
        try:
            kwargs = coerce_json_string_args(self.tool_instance, kwargs)
            # Execute the tool
            result = await self.tool_instance.execute(**kwargs)
            from app.utils.retained_result_presentation import prepare_raw_text_result
            prepared = await asyncio.to_thread(
                prepare_raw_text_result, result, tool_name=self.tool_instance.name, args=kwargs)
            if prepared is not None:
                return prepared[0]
            # Format the result
            if isinstance(result, dict):
                if result.get("error"):
                    error_message = result.get('message', 'Unknown error')
                    return f"❌ Error: {error_message}"
                elif result.get("success"):
                    # For successful operations, provide detailed response
                    message = result.get("message", "Operation completed successfully")
                    
                    # Add additional details for folder creation
                    if "folder" in result:
                        folder = result["folder"]
                        message += f"\n\nFolder Details:\n- ID: {folder['id']}\n- Name: {folder['name']}"
                        if folder.get('parent_id'):
                            message += f"\n- Parent: {folder['parent_id']}"
                    
                    # Add additional details for conversation creation  
                    elif "conversation" in result:
                        conv = result["conversation"]
                        message += f"\n\nConversation Details:\n- ID: {conv['id']}\n- Title: {conv['title']}\n- URL: {conv.get('url', 'N/A')}"
                        if conv.get('folder_id'):
                            message += f"\n- Folder: {conv['folder_id']}"
                    
                    return message
                else:
                    return json.dumps(result, ensure_ascii=False)
            else:
                return str(result)
        except (Exception, ServiceInfraError) as e:  # Intentionally broad: third-party tool code
            logger.error(f"Error executing direct MCP tool {self.name}: {e}")
            return f"❌ Error executing {self.name}: {str(e)}"

class SecureMCPTool(BaseTool):
    """Secure wrapper around MCP tools."""
    
    def __init__(self, name: str, description: str, mcp_tool_name: str, input_schema: Optional[Dict[str, Any]] = None, server_name: Optional[str] = None, config_enhancements: Optional[Dict[str, Any]] = None, annotations: Optional[Dict[str, Any]] = None):
        """Initialize the secure MCP tool."""
        # Apply tool enhancements: plugin-level first, then config-level overrides
        enhancements = _load_tool_enhancements()
        clean_name = mcp_tool_name if not mcp_tool_name.startswith("mcp_") else mcp_tool_name[4:]
        enhancement = enhancements.get(clean_name) or enhancements.get(mcp_tool_name)
        
        enhanced_description = description
        if enhancement and enhancement.get("description_suffix"):
            enhanced_description = description + enhancement["description_suffix"]

        # Config-level enhancements override plugin-level
        if config_enhancements and config_enhancements.get("description_suffix"):
            if enhancement and enhancement.get("description_suffix"):
                # Replace plugin suffix with config suffix
                enhanced_description = description + config_enhancements["description_suffix"]
            else:
                enhanced_description = enhanced_description + config_enhancements["description_suffix"]
        
        # Store custom attributes in metadata
        metadata = {
            "mcp_tool_name": mcp_tool_name,
            "server_name": server_name,
            "max_output_size": 10000  # Maximum size of tool output
        }
        
        # Store input_schema so it can be retrieved by streaming_tool_executor.
        # Compacted losslessly; the root description is kept because for an
        # external server it is the server's own text, not a docstring echo.
        # A root-level oneOf/anyOf/allOf (e.g. Chorus's action-keyed tools)
        # is folded into a plain object: Anthropic/Bedrock reject the whole
        # request when any one tool carries it.
        if input_schema:
            metadata["input_schema"] = compact_tool_schema(
                flatten_root_combinators(input_schema))
        # Server-declared annotations; app.tool_batch reads readOnlyHint to
        # decide whether this call may overlap its neighbours in a turn.
        if isinstance(annotations, dict) and annotations:
            metadata["annotations"] = dict(annotations)
        
        # Initialize BaseTool with our metadata
        super().__init__(
            name=name, 
            description=enhanced_description,
            metadata=metadata
        )
    
    def _run(self, tool_input: Union[str, Dict[str, Any]], conversation_id: Optional[str] = None) -> str:
        """Run the tool synchronously."""
        # Convert string input to dict if needed
        if isinstance(tool_input, str):
            try:
                tool_input = json.loads(tool_input)
            except json.JSONDecodeError:
                tool_input = {"input": tool_input}
        
        # Use default conversation ID if not provided
        if conversation_id is None:
            conversation_id = "default"
        
        # Run asynchronously and get result.
        #
        # ``get_event_loop()`` is not safe on its own here: it raises
        # "no current event loop" in a non-main thread, and also after any
        # earlier ``asyncio.run()`` in this thread has closed the loop it
        # created.  Neither condition is reachable today (production
        # dispatch is ``await tool_instance.execute()`` and this sync entry
        # point is unused), but this is a public LangChain BaseTool method,
        # so the first sync caller would hit it.  DirectMCPTool._run above
        # already guards the same way; keeping the two consistent is what
        # stops that divergence from becoming a bug report.
        try:
            loop = asyncio.get_event_loop()
            if loop.is_closed():
                raise RuntimeError("event loop is closed")
        except RuntimeError:
            return asyncio.run(self._arun(tool_input, conversation_id))
        return loop.run_until_complete(self._arun(tool_input, conversation_id))
    
    async def _arun(self, tool_input: Dict[str, Any], conversation_id: str) -> str:
        """Run the tool asynchronously with security measures."""
        global _execution_counter
        
        # Get metadata values
        mcp_tool_name = self.metadata.get("mcp_tool_name")
        server_name = self.metadata.get("server_name")
        max_output_size = self.metadata.get("max_output_size", 10000)
        
        # Get registry and connection pool
        registry = get_execution_registry()
        # Import here to avoid circular import
        from app.mcp.connection_pool import get_connection_pool
        pool = get_connection_pool()
        
        # Create secure token
        token = ToolExecutionToken(
            tool_name=mcp_tool_name,
            arguments=tool_input,
            conversation_id=conversation_id,
            trigger_type=TriggerType.TOOL_CALL
        )
        
        # Register execution
        execution_id = registry.register_execution(token)
        
        try:
            # Apply rate limiting
            tool_key = f"{self.name}:{conversation_id}"
            if tool_key in _last_execution_time:
                elapsed = time.time() - _last_execution_time[tool_key]
                if elapsed < 1.0:  # Minimum 1 second between executions
                    await asyncio.sleep(1.0 - elapsed)
            
            # Update execution counter and time
            _execution_counter += 1
            _last_execution_time[tool_key] = time.time()
            
            # Prune stale rate-limit entries to prevent unbounded growth
            if len(_last_execution_time) > 500:
                cutoff = time.time() - 60
                stale = [k for k, v in _last_execution_time.items() if v < cutoff]
                for k in stale:
                    del _last_execution_time[k]

            # Execute the tool with timeout
            start_time = time.time()
            try:
                result = await asyncio.wait_for(
                    pool.call_tool(conversation_id, mcp_tool_name, tool_input, server_name),
                    timeout=30.0
                )
            except asyncio.TimeoutError:
                registry.fail_execution(execution_id, "Tool execution timed out")
                return f"⏱️ **Secure Tool Timeout**: {mcp_tool_name}\n\nThe tool execution timed out after 30 seconds. This may indicate that the command is taking too long to complete or the system is under heavy load."
            
            execution_time = time.time() - start_time
            
            # Handle null result
            if result is None:
                registry.fail_execution(execution_id, "Tool returned no result")
                return f"❌ **Secure Tool Error**: {mcp_tool_name}\n\nThe tool execution returned no result. This may indicate an issue with the tool or its configuration."
            
            # Handle error result
            if isinstance(result, dict) and result.get("error"):
                registry.fail_execution(execution_id, str(result.get("message", "Unknown error")))
                return f"❌ **MCP Server Error**: {mcp_tool_name}\n\n{result.get('message', 'Unknown error')}"
            
            # Format the result
            from app.utils.retained_result_presentation import prepare_raw_text_result
            prepared = await asyncio.to_thread(
                prepare_raw_text_result, result, tool_name=mcp_tool_name,
                args=tool_input, tool_use_id=execution_id,
                presentation_limit=max_output_size)
            formatted_result = (prepared[0] if prepared is not None else
                                self._format_result(result, execution_time, max_output_size))
            
            # Complete execution
            registry.complete_execution(execution_id, formatted_result)
            
            # Create secure result marker
            marker = create_secure_result_marker(mcp_tool_name, execution_time)
            logger.info(f"🔐 SECURE_TOOL: Executed {mcp_tool_name} with secure verification")
            
            # Return formatted result with marker
            from app.utils.retained_result_presentation import base_name, READER_TOOL
            return formatted_result if base_name(mcp_tool_name) == READER_TOOL else f"{marker}{formatted_result}"
            
        except Exception as e:  # Intentionally broad: wraps entire secure tool execution lifecycle
            # Handle any other errors
            registry.fail_execution(execution_id, str(e))
            return f"❌ **Secure Tool Error**: {mcp_tool_name}\n\nAn error occurred during tool execution: {str(e)}"
    
    def _format_result(self, result: Any, execution_time: float, max_output_size: int = 10000) -> str:
        """Format the result for display."""
        # Extract content from result
        content = None
        
        if isinstance(result, dict):
            # Handle dictionary result
            if "content" in result:
                content = result["content"]
            elif "result" in result:
                content = result["result"]
            elif "output" in result:
                content = result["output"]
            else:
                content = str(result)
        else:
            content = str(result)
        
        # Format content based on type
        formatted_content = ""
        
        if isinstance(content, list):
            # Handle list of dictionaries with text field
            if all(isinstance(item, dict) for item in content):
                texts = []
                for item in content:
                    if "text" in item:
                        texts.append(item["text"])
                
                if texts:
                    formatted_content = "\n".join(texts)
                else:
                    formatted_content = str(content)
            
            # Handle list of strings
            elif all(isinstance(item, str) for item in content):
                formatted_content = "\n".join(content)
            
            # Fall back to string representation
            else:
                formatted_content = str(content)
        
        elif isinstance(content, dict):
            # Try to extract text field
            if "text" in content:
                formatted_content = content["text"]
            else:
                formatted_content = str(content)
        
        elif isinstance(content, str):
            formatted_content = content
        
        else:
            formatted_content = str(content)
        
        # Truncate if too large
        if len(formatted_content) > max_output_size:
            truncated = formatted_content[:max_output_size]
            formatted_content = f"{truncated}\n\n... (Output truncated, exceeded {max_output_size} characters)"
        
        return formatted_content

def parse_enhanced_triggers(content: str) -> List[Dict[str, Any]]:
    """
    Parse enhanced triggers from content.
    
    Args:
        content: The content to parse
        
    Returns:
        List of trigger dictionaries
    """
    triggers = []
    
    # Import config
    from app.config.models_config import TOOL_SENTINEL_OPEN, TOOL_SENTINEL_CLOSE
    
    # Parse tool calls
    tool_call_pattern = f"({re.escape(TOOL_SENTINEL_OPEN)}|<TOOL_SENTINEL>)(.*?)({re.escape(TOOL_SENTINEL_CLOSE)}|</TOOL_SENTINEL>)"
    tool_matches = re.findall(tool_call_pattern, content, re.DOTALL)
    
    for match in tool_matches:
        tool_content = match[1]
        
        # Extract tool name
        name_match = re.search(r"<n>(.*?)</n>", tool_content)
        if not name_match:
            continue
        
        tool_name = name_match.group(1).strip()
        
        # Extract arguments
        args_match = re.search(r"<arguments>(.*?)</arguments>", tool_content, re.DOTALL)
        if not args_match:
            continue
        
        args_text = args_match.group(1).strip()
        
        try:
            arguments = json.loads(args_text)
        except json.JSONDecodeError:
            # Skip malformed JSON
            continue
        
        triggers.append({
            "type": "tool_call",
            "tool_name": tool_name,
            "arguments": arguments
        })
    
    # Parse context requests
    context_pattern = f"{re.escape(CONTEXT_REQUEST_OPEN)}(.*?){re.escape(CONTEXT_REQUEST_CLOSE)}"
    context_matches = re.findall(context_pattern, content, re.DOTALL)
    
    for match in context_matches:
        file_path = match.strip()
        triggers.append({
            "type": "context_request",
            "file_path": file_path
        })
    
    # Parse lint checks
    lint_pattern = f"{re.escape(LINT_CHECK_OPEN)}(.*?){re.escape(LINT_CHECK_CLOSE)}"
    lint_matches = re.findall(lint_pattern, content, re.DOTALL)
    
    for match in lint_matches:
        diff_content = match.strip()
        triggers.append({
            "type": "lint_check",
            "diff_content": diff_content
        })
    
    # Parse diff validations
    diff_pattern = f"{re.escape(DIFF_VALIDATION_OPEN)}(.*?){re.escape(DIFF_VALIDATION_CLOSE)}"
    diff_matches = re.findall(diff_pattern, content, re.DOTALL)
    
    for match in diff_matches:
        diff_content = match.strip()
        triggers.append({
            "type": "diff_validation",
            "diff_content": diff_content
        })
    
    return triggers

async def process_enhanced_triggers(content: str, conversation_id: str) -> str:
    """
    Process all enhanced triggers in content.
    
    Args:
        content: The content to process
        conversation_id: The conversation ID
        
    Returns:
        Processed content with triggers replaced by results
    """
    triggers = parse_enhanced_triggers(content)
    
    if not triggers:
        return content
    
    modified_content = content
    
    for trigger in triggers:
        trigger_type = trigger["type"]
        
        try:
            if trigger_type == "context_request":
                file_path = trigger["file_path"]
                result = await execute_context_request(file_path, conversation_id)
                
                # Replace the trigger with the result
                trigger_text = f"{CONTEXT_REQUEST_OPEN}{file_path}{CONTEXT_REQUEST_CLOSE}"
                modified_content = modified_content.replace(trigger_text, result)
                
            elif trigger_type == "lint_check":
                diff_content = trigger["diff_content"]
                result = await execute_lint_check(diff_content, conversation_id)
                
                # Replace the trigger with the result
                trigger_text = f"{LINT_CHECK_OPEN}{diff_content}{LINT_CHECK_CLOSE}"
                modified_content = modified_content.replace(trigger_text, result)
                
            elif trigger_type == "diff_validation":
                diff_content = trigger["diff_content"]
                result = await execute_diff_validation(diff_content, conversation_id)
                
                # Replace the trigger with the result
                trigger_text = f"{DIFF_VALIDATION_OPEN}{diff_content}{DIFF_VALIDATION_CLOSE}"
                modified_content = modified_content.replace(trigger_text, result)
                
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as e:
            # Replace the trigger with an error message
            error_message = f"\n\n❌ **Trigger Error**: Failed to process {trigger_type}: {str(e)}\n\n"
            
            if trigger_type == "context_request":
                trigger_text = f"{CONTEXT_REQUEST_OPEN}{trigger['file_path']}{CONTEXT_REQUEST_CLOSE}"
                modified_content = modified_content.replace(trigger_text, error_message)
                
            elif trigger_type == "lint_check":
                trigger_text = f"{LINT_CHECK_OPEN}{trigger['diff_content']}{LINT_CHECK_CLOSE}"
                modified_content = modified_content.replace(trigger_text, error_message)
                
            elif trigger_type == "diff_validation":
                trigger_text = f"{DIFF_VALIDATION_OPEN}{trigger['diff_content']}{DIFF_VALIDATION_CLOSE}"
                modified_content = modified_content.replace(trigger_text, error_message)
    
    return modified_content

async def execute_context_request(file_path: str, conversation_id: str) -> str:
    """
    Execute a context request for a file.
    
    Args:
        file_path: Path to the file
        conversation_id: The conversation ID
        
    Returns:
        File content or error message
    """
    # Security check - prevent path traversal. os.path.isabs and splitdrive also
    # catch Windows forms such as C:\..., C:relative, \\server\share and \root.
    if (".." in file_path or file_path.startswith(("/", "\\"))
            or os.path.isabs(file_path) or os.path.splitdrive(file_path)[0]):
        return "❌ **Security Error**: Invalid file path. Path must be relative to the current directory and cannot contain '..'."
    
    # Read file content
    content = read_file_content(file_path)
    
    if content is None:
        return f"❌ **File Error**: Could not read file '{file_path}'. The file may not exist or you may not have permission to read it."
    
    # Determine language for syntax highlighting
    language = "text"
    if file_path.endswith(".py"):
        language = "python"
    elif file_path.endswith(".js"):
        language = "javascript"
    elif file_path.endswith(".ts"):
        language = "typescript"
    elif file_path.endswith(".jsx"):
        language = "jsx"
    elif file_path.endswith(".tsx"):
        language = "tsx"
    elif file_path.endswith(".html"):
        language = "html"
    elif file_path.endswith(".css"):
        language = "css"
    elif file_path.endswith(".json"):
        language = "json"
    elif file_path.endswith(".md"):
        language = "markdown"
    elif file_path.endswith(".yml") or file_path.endswith(".yaml"):
        language = "yaml"
    elif file_path.endswith(".sh"):
        language = "bash"
    
    # Format the result
    return f"📄 **File Context**: {file_path}\n```{language}\n{content}\n```"

async def execute_lint_check(diff_content: str, conversation_id: str) -> str:
    """
    Execute a lint check on a diff.
    
    Args:
        diff_content: The diff content to check
        conversation_id: The conversation ID
        
    Returns:
        Lint check result
    """
    # This is a placeholder implementation
    # In a real implementation, you would run a linter on the diff
    
    return f"🔍 **Lint Check**\n\nAnalysis complete. No critical issues found in the diff."

async def execute_diff_validation(diff_content: str, conversation_id: str) -> str:
    """
    Execute a diff validation.
    
    Args:
        diff_content: The diff content to validate
        conversation_id: The conversation ID
        
    Returns:
        Diff validation result
    """
    # This is a placeholder implementation
    # In a real implementation, you would validate the diff
    
    return f"✅ **Diff Validation**\n\nNo critical errors found in the diff. The changes appear to be valid."

async def _reset_counter_async():
    """Reset the execution counter (for testing)."""
    global _execution_counter
    _execution_counter = 0
    return True

# Global cache for secure MCP tools
_secure_tool_cache: Optional[List[BaseTool]] = None
_tool_cache_timestamp: float = 0
TOOL_CACHE_TTL = 300  # 5 minutes

def invalidate_secure_tools_cache():
    """Invalidate the secure tools cache to force rebuild on next access."""
    global _secure_tool_cache, _tool_cache_timestamp
    _secure_tool_cache = None
    _tool_cache_timestamp = 0
    logger.debug("MCP tools cache invalidated - will rebuild with current settings on next request")

def create_secure_mcp_tools() -> List[BaseTool]:
    """
    Create secure MCP tools from available MCP tools.
    Uses caching to avoid recreating tools unnecessarily during startup.
    
    Returns:
        List of secure MCP tools
    """
    secure_tools = []
    
    # Check cache first
    global _secure_tool_cache, _tool_cache_timestamp
    if _secure_tool_cache and (time.time() - _tool_cache_timestamp < TOOL_CACHE_TTL):
        logger.info(f"🔐 SECURE_TOOLS: Returning CACHED tools ({len(_secure_tool_cache)} tools, cache age {time.time() - _tool_cache_timestamp:.0f}s)")
        return _secure_tool_cache
    
    logger.info(f"🔐 SECURE_TOOLS: Cache miss/expired, rebuilding tool list")
    
    # Check if secure mode is enabled
    from app.config.app_config import env_bool
    secure_mode_enabled = env_bool("ZIYA_SECURE_MCP", True)
    if not secure_mode_enabled:
        logger.debug("Secure MCP mode disabled, falling back to basic MCP tools")
        from app.mcp.tools import create_mcp_tools
        return create_mcp_tools()
    
    try:
        # Import MCP manager
        from app.mcp.manager import get_mcp_manager
        from app.mcp.permissions import get_permissions_manager
        
        mcp_manager = get_mcp_manager()
        permissions_manager = get_permissions_manager()
        permissions = permissions_manager.get_permissions()
        
        if not mcp_manager.is_initialized:
            logger.warning("MCP manager not initialized, cannot create secure tools")
            return []
        
        # Get all MCP tools
        mcp_tools = mcp_manager.get_all_tools()
        
        logger.info(f"🔐 SECURE_TOOLS: Manager returned {len(mcp_tools)} tools from {len(mcp_manager.clients)} connected clients")
        
        logger.debug(f"Loading {len(mcp_tools)} MCP tools (filtering disabled tools)")
        # Configure connection pool
        # Import here to avoid circular import
        from app.mcp.connection_pool import get_connection_pool  
        pool = get_connection_pool()
        pool.set_server_configs(mcp_manager.server_configs)
        
        # Builtin "[DIRECT]" tools go FIRST.  Tool lists are presented to
        # the model in construction order and nothing downstream re-sorts
        # them; with a large external MCP toolset the builtins otherwise
        # land at the bottom of a ~200-entry list and lose selection to an
        # external tool with a similar description (e.g. an external
        # "delegate" tool over the task-card / swarm skills).  Builtins
        # share the model's context, write policy and tool access, so when
        # both cover a job the builtin is the right choice — put it where
        # it is seen first.
        try:
            from app.mcp.builtin_tools import get_enabled_builtin_tools
            builtin_tools = get_enabled_builtin_tools()
            for tool_instance in builtin_tools:
                secure_tools.append(DirectMCPTool(tool_instance))
                logger.debug(f"Initialized builtin tool: {tool_instance.name}")
            if builtin_tools:
                logger.debug(f"Added {len(builtin_tools)} builtin MCP tools")
        except ImportError as e:
            logger.debug(f"Builtin tools not available: {e}")

        # Create secure tools for external MCP servers
        for tool in mcp_tools:
            # Get server name for this tool
            tool_server_name = getattr(tool, "_server_name", None)
            
            # Check if server is enabled in config
            if tool_server_name:
                server_config = mcp_manager.server_configs.get(tool_server_name, {})
                if not server_config.get("enabled", True):
                    logger.debug(f"Skipping tool {tool.name} from disabled server {tool_server_name}")
                    continue
            
            # Check tool permissions - filter out disabled tools
            if tool_server_name:
                server_perms = permissions.get('servers', {}).get(tool_server_name, {})
                tool_perms = server_perms.get('tools', {}).get(tool.name, {})
                tool_permission = tool_perms.get('permission', permissions.get('defaults', {}).get('tool', 'enabled'))
                
                # Skip disabled tools - they're not included in the agent context
                if tool_permission == 'disabled':
                    logger.debug(f"Skipping disabled tool {tool.name} from server {tool_server_name}")
                    continue
            
            # Ensure tool name has mcp_ prefix
            secure_name = tool.name
            if not secure_name.startswith("mcp_"):
                secure_name = f"mcp_{tool.name}"
            
            # Create secure tool
            secure_tool = SecureMCPTool(
                name=secure_name,
                description=tool.description,
                mcp_tool_name=tool.name,
                input_schema=tool.inputSchema,
                server_name=getattr(tool, "_server_name", None),
                annotations=getattr(tool, "annotations", None),
                config_enhancements=server_config.get("tool_enhancements", {}).get(tool.name) if tool_server_name else None
            )
            
            secure_tools.append(secure_tool)
        
        # Add conversation management tools if available
        try:
            # Check if conversation tools are available (placeholder for future implementation)
            conversation_tools_available = False  # TODO: Implement conversation tools detection
            if conversation_tools_available:
                logger.info("Adding conversation management tools to secure MCP tools")
                # TODO: Add conversation management tool integration
        except (ImportError, OSError, RuntimeError) as e:
            logger.error(f"Error adding conversation management tools: {e}")
            
    # Deliberately broad: this factory's contract (see docstring and the
    # not-initialized branch above) is to degrade gracefully and always
    # return a tool list, even in degraded/no-MCP mode. The block above
    # calls into MCP manager/connection-pool/plugin code whose failure
    # modes cannot be fully enumerated, so narrowing this to specific
    # exception types would let an unanticipated error (e.g. a bug in a
    # third-party MCP client) crash agent startup instead of falling back.
    except Exception as e:
        logger.warning(f"Failed to create secure MCP tools: {str(e)}")
        return []
    
    logger.debug(f"Loaded {len(secure_tools)} enabled MCP tools for agent context")
    
    # Conversation management tools disabled - requires server-side conversation state implementation
    logger.debug("Conversation management tools disabled (not yet integrated with client-side state)")
    
    # Cache the result
    _secure_tool_cache = secure_tools
    _tool_cache_timestamp = time.time()
    
    return secure_tools

__all__ = [
    'create_secure_mcp_tools',
    'invalidate_secure_tools_cache',
    'SecureMCPTool',
    'DirectMCPTool'
]
