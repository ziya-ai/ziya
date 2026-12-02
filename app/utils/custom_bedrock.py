"""
Custom Bedrock client wrapper that ensures max_tokens is correctly passed to the API.
"""

import json
import os
import re
import time
from app.utils.logging_utils import logger
from app.utils.extended_context_manager import get_extended_context_manager
from app.utils.conversation_context import get_conversation_id
from app.utils.context_debug import is_context_overflow_error
from app.utils.service_tier import is_service_tier_unsupported_error
from typing import Dict, List, Optional

# Module global to store current conversation_id (workaround for thread boundary issues)
_current_conversation_id: Optional[str] = None

# Request identity for the in-flight provider call, set by
# StreamingToolExecutor for the same thread-boundary reason as
# _current_conversation_id above.  Used only to attribute a swallowed
# context-overflow rejection to the round and iteration it belongs to;
# both are optional and diagnostics degrade gracefully without them.
_current_request_id: Optional[str] = None
_current_iteration: int = 0

class CustomBedrockClient:
    """
    Custom Bedrock client that intercepts the invoke_model_with_response_stream method.
    This ensures max_tokens is correctly passed to the API.
    
    The key issue is that the Bedrock API for Claude models has a context limit that includes
    both the input tokens and the max_tokens value. When the sum exceeds the model's context limit,
    we get an error like:
    
    "input length and `max_tokens` exceed context limit: 179563 + 64000 > 204698"
    
    This wrapper ensures that max_tokens is properly set in the request body and dynamically
    adjusts it if needed to avoid context limit errors.
    """
    
    # Constants for Claude models
    CLAUDE_CONTEXT_LIMIT = 204698  # Based on observed error messages
    CLAUDE_SAFETY_MARGIN = 1000    # Safety margin to avoid edge cases
    _extended_context_failures: Dict[str, float] = {}  # conv_id -> failure timestamp
    _EXTENDED_CONTEXT_FAILURE_TTL = 120  # seconds before a failure record expires
    
    def __init__(self, client, max_tokens=None, model_config=None):
        """Initialize the custom client."""
        # No forced gc.collect() here: a full collection of a large server
        # heap takes seconds, and this runs wherever a client is first
        # built for a model, including on the event loop.

        # Use the provided client directly instead of creating a new one
        # This preserves the ability to create fresh clients when needed while
        # avoiding unnecessary client creation during normal operation
        self.client = client
        
        
        # Validate the client is working properly
        try:
            # Use region_name which is more reliable than service_name
            _ = self.client.meta.region_name
            logger.debug("Bedrock client validation successful")
        except (AttributeError, RecursionError) as e:
            logger.debug(f"Client validation failed, creating fallback: {e}")
            import boto3
            region = getattr(getattr(client, 'meta', None), 'region_name', 'us-west-2')
            self.client = boto3.client('bedrock-runtime', region_name=region)
        
        self.user_max_tokens = max_tokens
        self.default_max_tokens = 4000  # Default fallback if not specified
        self.last_error = None
        self.last_extended_context_notification = None
        self.model_config = model_config or {}
        self.extended_context_manager = get_extended_context_manager()
        self.throttled = False  # Track if we've hit throttling
        
        # Get the region from the client
        self.region = self.client.meta.region_name if hasattr(self.client, 'meta') else None
        logger.debug(f"Initialized CustomBedrockClient with user_max_tokens={max_tokens}, region={self.region}")

        # Do NOT publish self.region to os.environ["AWS_REGION"].  This
        # wrapper is also built for every BedrockRegionRouter failover
        # region; writing the process-wide variable there re-homed the whole
        # server (get_current_region() reads it) to the failover region for
        # every later request.  Observed 2026-10-07: an opus5.5 failover to
        # eu-west-1 sent fable5.1 to eu-west-1, whose data-retention switch
        # had never been set.  The session region is owned by ModelManager.
        
        # Store the original methods
        self.original_invoke = self.client.invoke_model_with_response_stream
        if hasattr(self.client, 'invoke_model'):
            self.original_invoke_model = self.client.invoke_model
        
        # Replace the streaming method with our custom implementation
        self.invoke_model_with_response_stream = self._create_custom_invoke_streaming()
        
        # Replace the non-streaming method if it exists
        if hasattr(self.client, 'invoke_model'):
            self.invoke_model = self._create_custom_invoke_non_streaming()
    
    def _supports_extended_context(self) -> bool:
        """Check if the current model supports extended context."""
        # Cache the result to avoid repeated logging
        if not hasattr(self, '_cached_supports_extended_context'):
            supports = self.model_config.get("supports_extended_context", False)
            logger.debug(f"🔍 EXTENDED_CONTEXT: Model config supports_extended_context = {supports}")
            logger.debug(f"🔍 EXTENDED_CONTEXT: Model config keys = {list(self.model_config.keys())}")
            self._cached_supports_extended_context = supports
        return self._cached_supports_extended_context
    
    def _get_extended_context_header(self) -> Optional[str]:
        """Get the extended context header for the current model."""
        return self.model_config.get("extended_context_header")
    
    def _retry_with_reduced_max_tokens(self, kwargs, error_message, conversation_id):
        """Retry once with ``max_tokens`` shrunk to fit the reported input.

        Reads the input/limit figures out of the provider's overflow error;
        returns the retried response, or None when the error carries no
        figures (the caller then re-raises).  Needs no conversation id, so
        it is the one recovery available to a direct caller.
        """
        limit_info = self._extract_context_limit_info(error_message)
        if not limit_info or not isinstance(kwargs.get('body'), str):
            return None
        current_limit = (self.extended_context_manager.get_context_limit(
            conversation_id, self.CLAUDE_CONTEXT_LIMIT)
            if conversation_id else self.CLAUDE_CONTEXT_LIMIT)
        safe_max_tokens = self._calculate_safe_max_tokens(
            limit_info["input_tokens"], current_limit)
        body_dict = json.loads(kwargs['body'])
        original_max_tokens = body_dict.get("max_tokens", "not set")
        body_dict["max_tokens"] = safe_max_tokens
        kwargs['body'] = json.dumps(body_dict)
        logger.info(f"Retrying with adjusted max_tokens: {original_max_tokens} -> {safe_max_tokens}")
        return self.original_invoke(**kwargs)

    def _get_context_limits(self) -> tuple[int, int]:
        """Get the standard and extended context limits."""
        standard_limit = self.model_config.get("token_limit", self.CLAUDE_CONTEXT_LIMIT)
        extended_limit = self.model_config.get("extended_context_limit", standard_limit)
        return standard_limit, extended_limit
    
    def _extract_conversation_id_from_request(self, kwargs: Dict) -> Optional[str]:
        """Extract conversation_id from the request context."""
        # First try to get from module global (workaround for thread boundary issues)
        global _current_conversation_id
        if _current_conversation_id:
            logger.debug(f"🔍 EXTENDED_CONTEXT: Found conversation_id in module global: {_current_conversation_id}")
            return _current_conversation_id
        
        # Try to get from thread-local context
        conversation_id = get_conversation_id()
        if conversation_id:
            logger.debug(f"🔍 EXTENDED_CONTEXT: Found conversation_id in thread-local: {conversation_id}")
            return conversation_id
        
        logger.debug("🔍 EXTENDED_CONTEXT: No conversation_id found")
        return None
    
    def _should_use_extended_context(self, conversation_id: Optional[str] = None) -> bool:
        """Determine if extended context should be used for this conversation."""
        if not self._supports_extended_context():
            return False
        
        # Check if extended context is globally enabled
        if self.extended_context_manager._global_extended_context_enabled:
            return True
        
        # Check conversation-specific state
        if conversation_id:
            return self.extended_context_manager.is_using_extended_context(conversation_id)
        
        return False
    
    def should_use_extended_context_proactively(self, content_length: int, conversation_id: str) -> bool:
        """Determine if we should use extended context proactively before hitting limits."""
        if not self._supports_extended_context() or not conversation_id:
            return False
        
        # Don't use extended context if already active
        if self._should_use_extended_context(conversation_id):
            return False
            
        # Estimate tokens (rough: 4 chars per token)
        estimated_tokens = content_length // 4
        standard_limit, _ = self._get_context_limits()
        proactive_threshold = int(standard_limit * 0.85)  # 85% of standard limit
        return estimated_tokens > proactive_threshold
    
    def _add_extended_context_headers(self, kwargs: Dict, conversation_id: Optional[str] = None) -> Dict:
        """Add extended context headers to the request if needed."""
        if self._should_use_extended_context(conversation_id):
            header_value = self._get_extended_context_header()
            if header_value:
                # For streaming API, we need to add the header to the request body
                if 'body' in kwargs and isinstance(kwargs['body'], str):
                    try:
                        body_dict = json.loads(kwargs['body'])
                        # Add anthropic_beta to the request body
                        body_dict['anthropic_beta'] = [header_value]
                        kwargs['body'] = json.dumps(body_dict)
                        logger.debug(f"Added extended context header to body: anthropic_beta=[{header_value}]")
                    except (json.JSONDecodeError, KeyError) as e:
                        logger.warning(f"Failed to add extended context header to body: {e}")
                else:
                    # For non-streaming API, use additionalModelRequestFields
                    if 'additionalModelRequestFields' not in kwargs:
                        kwargs['additionalModelRequestFields'] = {}
                    kwargs['additionalModelRequestFields']['anthropic_beta'] = [header_value]
                    logger.debug(f"Added extended context header: anthropic_beta=[{header_value}]")
        
        return kwargs
    
    def _retry_with_extended_context(self, kwargs: Dict, error_message: str, conversation_id: Optional[str] = None):
        """Retry the request with extended context enabled."""
        if not conversation_id or not self._supports_extended_context():
            raise Exception(error_message)
        
        # Activate extended context for this conversation
        standard_limit, extended_limit = self._get_context_limits()
        model_id = self.model_config.get("model_id", "unknown")
        model_name = model_id.get("us", "unknown") if isinstance(model_id, dict) else model_id
        
        notification_message = self.extended_context_manager.activate_extended_context(
            conversation_id,
            model_name,
            standard_limit,
            extended_limit
        )
        
        # Add extended context headers
        kwargs = self._add_extended_context_headers(kwargs, conversation_id)
        
        # Store the notification message for later retrieval
        self.last_extended_context_notification = notification_message
        
        # Notify user about extended context activation
        logger.info(
            f"🚀 EXTENDED CONTEXT: Retrying with {extended_limit:,} token context window for {model_name} "
            f"(conversation {conversation_id})"
        )
        
        # Retry the request with extended context headers
        logger.debug(f"🚀 EXTENDED_CONTEXT: About to retry streaming call with extended context")
        
        # Single attempt — timeout retries are handled by StreamingToolExecutor
        # with asyncio.sleep (non-blocking) instead of time.sleep (blocks event loop)
        try:
            result = self.original_invoke(**kwargs)
            logger.debug(f"🚀 EXTENDED_CONTEXT: Streaming retry completed successfully")
            return result
        except Exception as retry_error:
            retry_error_str = str(retry_error)
            # A service-tier rejection must reach BedrockProvider with its
            # wording intact: that is what the provider keys its standard-
            # tier retry and per-model memo on.  The blanket
            # ValidationException branch below would rewrite it into a
            # context-size error, so the model would never be marked and
            # the tier would be re-probed on every call.  Reachable on the
            # first call to a model inside a task run when the proactive
            # path sends extended context before the plain attempt.
            if is_service_tier_unsupported_error(retry_error_str):
                logger.debug(
                    f"service tier rejected for {kwargs.get('modelId')} on the "
                    f"extended-context attempt; caller retries at the standard tier"
                )
                raise
            logger.error(f"🚀 EXTENDED_CONTEXT: Retry failed with error: {retry_error_str}")
            
            # Enhanced error handling for extended context failures
            if "timeout" in retry_error_str.lower():
                logger.warning("🔄 EXTENDED_CONTEXT: Extended context request timed out - substantial content may have been generated")
                enhanced_error = Exception(f"Extended context request timed out: {retry_error_str}")
                enhanced_error.response_metadata = {
                    'has_preserved_content': True,
                    'preserved_content': 'Extended context generation was interrupted by timeout but likely produced substantial content before interruption.',
                    'suggestion': 'Try reducing context size or breaking the request into smaller parts.'
                }
                raise enhanced_error
            
            # If it's still a validation error or connection error, convert to a user-friendly message
            # But preserve inference profile errors
            if "inference profile" in retry_error_str.lower() or "on-demand throughput" in retry_error_str.lower():
                logger.error(f"Extended context retry failed with inference profile error: {retry_error_str}")
                raise retry_error
            elif ("Input is too long" in retry_error_str or "prompt is too long" in retry_error_str or 
                "Connection was closed" in retry_error_str or
                "ValidationException" in retry_error_str):
                logger.error("Extended context retry failed - content may be too large even for extended context")
                raise Exception("The selected content is too large even for extended context. Please reduce the number of files or select smaller files.")
            else:
                raise retry_error
    
    def _create_custom_invoke_streaming(self):
        """Create a custom implementation of invoke_model_with_response_stream."""
        def custom_invoke(**kwargs):
            logger.debug(f"CustomBedrockClient.invoke_model_with_response_stream called with kwargs keys: {list(kwargs.keys())}")
            
            # Extract conversation_id from request context
            conversation_id = self._extract_conversation_id_from_request(kwargs)
            logger.debug(f"🔍 EXTENDED_CONTEXT: Extracted conversation_id = {conversation_id}")
            
            # CRITICAL: Check if we're already using extended context for this conversation
            # If yes, start with extended headers to avoid "Input is too long" error
            already_using_extended = conversation_id and self._should_use_extended_context(conversation_id)
            
            if already_using_extended:
                logger.info(f"🔍 EXTENDED_CONTEXT: Conversation {conversation_id} already extended, starting with headers")
                kwargs = self._add_extended_context_headers(kwargs, conversation_id)
            else:
                # First time - headers will be None, we'll activate on error if needed
                kwargs = self._add_extended_context_headers(kwargs, conversation_id)
            
            # PROACTIVE EXTENDED CONTEXT: Check if we should use extended context before attempting
            if 'body' in kwargs and isinstance(kwargs['body'], str) and conversation_id:
                if self.should_use_extended_context_proactively(len(kwargs['body']), conversation_id):
                    logger.debug(f"🚀 PROACTIVE_EXTENDED_CONTEXT: Large request detected, activating extended context")
                    return self._retry_with_extended_context(kwargs, "Proactive extended context activation", conversation_id)
            
            # If body is in kwargs, modify it to include max_tokens
            if 'body' in kwargs and isinstance(kwargs['body'], str):
                try:
                    # First attempt with user-configured max_tokens
                    adjusted_body = self._prepare_request_body(kwargs['body'], kwargs.get('modelId', ''))
                    kwargs['body'] = adjusted_body
                    
                    try:
                        # Try the API call
                        return self.original_invoke(**kwargs)
                    except Exception as e:
                        error_message = str(e)
                        self.last_error = error_message
                        # A service-tier rejection is not a failure of this
                        # request: BedrockProvider retries once at the
                        # standard tier and remembers the answer per model,
                        # so it happens once per model per process (a Task
                        # Card whose blocks use several tiers probes each
                        # model once).  Hand it straight back without the
                        # WARNING/ERROR lines that made it look fatal.
                        if is_service_tier_unsupported_error(error_message):
                            logger.debug(
                                f"service tier rejected for {kwargs.get('modelId')}; "
                                f"caller retries at the standard tier"
                            )
                            raise
                        logger.warning(f"🔄 INITIAL_ERROR: {error_message}")
                        
                        # Check for throttling errors - let higher level retry handle it
                        # But keep timeout retries here since they need immediate retry
                        if ("ThrottlingException" in error_message or 
                            "Too many tokens" in error_message or
                            "rate limit" in error_message.lower()):
                            # Don't retry here — let StreamingToolExecutor handle
                            # throttling retries with asyncio.sleep (non-blocking)
                            raise
                        
                        # Timeout errors: don't retry here with blocking time.sleep.
                        # Let StreamingToolExecutor handle retries with asyncio.sleep
                        # so the event loop stays responsive to health checks and other requests.
                        if "timeout" in error_message.lower():
                            logger.warning(f"🔄 TIMEOUT: Propagating to caller for async retry: {error_message[:100]}")
                            raise

                        # Check if it's a context limit error
                        if is_context_overflow_error(error_message) and conversation_id:

                            # Record the overflow BEFORE any extended-context
                            # retry.  This layer catches the rejection and
                            # transparently retries with extended headers, so a
                            # successful retry used to leave the overflow with
                            # no trace anywhere -- which is why the debug panel
                            # reported zero failures across thousands of
                            # recorded iterations.  The serialised body is the
                            # payload the provider actually rejected, so it is
                            # handed through as the failure frame.
                            try:
                                from app.utils.context_debug import record_failure
                                _ov_system = None
                                _ov_messages = None
                                try:
                                    _ov_body = json.loads(kwargs.get('body') or '{}')
                                    _ov_system = _ov_body.get('system')
                                    _ov_messages = _ov_body.get('messages')
                                except (TypeError, ValueError):
                                    pass
                                record_failure(
                                    conversation_id,
                                    globals().get('_current_iteration') or 0,
                                    error_message=error_message,
                                    request_id=globals().get('_current_request_id'),
                                    system_content=_ov_system,
                                    conversation=_ov_messages,
                                    origin="custom_bedrock",
                                )
                            except Exception as _ov_e:  # noqa: BLE001 - diagnostics must never break the retry
                                logger.debug(f"context_debug overflow record failed (non-fatal): {_ov_e}")

                            # Check if we've recently failed with extended context for this conversation
                            failure_time = self._extended_context_failures.get(conversation_id)
                            if (failure_time is not None
                                    and time.time() - failure_time < self._EXTENDED_CONTEXT_FAILURE_TTL):
                                logger.info(f"Already tried extended context for {conversation_id}, failing fast")
                                raise
                            
                            # Try extended context if supported and not already using it
                            if (self._supports_extended_context() and 
                                not self._should_use_extended_context(conversation_id)):
                                
                                logger.info(f"First context limit error for {conversation_id}, trying extended context")
                                self._extended_context_failures[conversation_id] = time.time()
                                
                                return self._retry_with_extended_context(kwargs, error_message, conversation_id)

                            # Extended context did not apply (unsupported model, or
                            # already active): fit max_tokens to the reported
                            # input size and retry once.
                            reduced = self._retry_with_reduced_max_tokens(kwargs, error_message, conversation_id)
                            if reduced is not None:
                                return reduced

                        elif is_context_overflow_error(error_message):
                            # No conversation id (CLI one-shot, direct callers):
                            # extended context is per conversation, but shrinking
                            # max_tokens needs only the numbers in the error.
                            reduced = self._retry_with_reduced_max_tokens(kwargs, error_message, None)
                            if reduced is not None:
                                return reduced

                        # Check if we should proactively use extended context
                        elif (self._supports_extended_context() and 
                              conversation_id and 
                              not self._should_use_extended_context(conversation_id) and
                              'body' in kwargs):
                            # Proactively check if content size warrants extended context
                            body_size = len(kwargs['body']) if isinstance(kwargs['body'], str) else 0
                            estimated_tokens = body_size // 4
                            standard_limit, _ = self._get_context_limits()
                            proactive_threshold = int(standard_limit * 0.85)  # 85% of standard limit
                            if estimated_tokens > proactive_threshold:
                                logger.debug(f"🚀 PROACTIVE_EXTENDED_CONTEXT: Large request ({estimated_tokens:,} tokens > {proactive_threshold:,} threshold), using extended context")
                                return self._retry_with_extended_context(kwargs, "Proactive extended context", conversation_id)
                            
                            # Otherwise, try standard context reduction
                            reduced = self._retry_with_reduced_max_tokens(kwargs, error_message, conversation_id)
                            if reduced is not None:
                                return reduced
                        
                        # Re-raise the original exception if we can't handle it
                        raise
                except Exception as e:
                    if is_service_tier_unsupported_error(str(e)):
                        # Already noted at DEBUG above; the caller handles it.
                        raise
                    # Log more details about the error
                    logger.error(f"Error in custom invoke: {e}")
                    if 'modelId' in kwargs:
                        logger.error(f"Model ID being used: {kwargs['modelId']} "
                                     f"(client region={self.region})")
                    
                    # For streaming calls, let StreamingToolExecutor handle extended context
                    # to avoid breaking async context
                    logger.debug("🔍 EXTENDED_CONTEXT: Skipping CustomBedrockClient retry for streaming - letting StreamingToolExecutor handle it")
                    raise
            else:
                # If no body or not a string, just call the original method
                return self.original_invoke(**kwargs)
        
        return custom_invoke
    
    def _create_custom_invoke_non_streaming(self):
        """Create a custom implementation of invoke_model."""
        def custom_invoke_model(**kwargs):
            logger.debug(f"CustomBedrockClient.invoke_model called with kwargs keys: {list(kwargs.keys())}")
            
            # Extract conversation_id from request context
            conversation_id = self._extract_conversation_id_from_request(kwargs)
            
            # Add extended context headers if needed
            kwargs = self._add_extended_context_headers(kwargs, conversation_id)
            
            # If body is in kwargs, modify it to include max_tokens
            if 'body' in kwargs and isinstance(kwargs['body'], str):
                try:
                    # First attempt with user-configured max_tokens
                    adjusted_body = self._prepare_request_body(kwargs['body'], kwargs.get('modelId', ''))
                    kwargs['body'] = adjusted_body
                    
                    try:
                        # Try the API call
                        return self.original_invoke_model(**kwargs)
                    except Exception as e:
                        error_message = str(e)
                        self.last_error = error_message
                        
                        # Check if it's a context limit error
                        if ("input length and `max_tokens` exceed context limit" in error_message or
                            "Input is too long" in error_message or "prompt is too long" in error_message):
                            logger.warning(f"Context limit error detected: {error_message}")
                            
                            # Try extended context if supported and not already using it
                            if (self._supports_extended_context() and 
                                conversation_id and 
                                not self._should_use_extended_context(conversation_id)):
                                
                                # Activate extended context and retry
                                standard_limit, extended_limit = self._get_context_limits()
                                model_id = self.model_config.get("model_id", "unknown")
                                model_name = model_id.get("us", "unknown") if isinstance(model_id, dict) else model_id
                                
                                self.extended_context_manager.activate_extended_context(
                                    conversation_id,
                                    model_name,
                                    standard_limit,
                                    extended_limit
                                )
                                
                                # Add extended context headers
                                kwargs = self._add_extended_context_headers(kwargs, conversation_id)
                                
                                logger.info(
                                    f"🚀 EXTENDED CONTEXT: Retrying with {extended_limit:,} token context window for {model_name} "
                                    f"(conversation {conversation_id})"
                                )
                                
                                return self.original_invoke_model(**kwargs)
                            
                            # Otherwise, try standard context reduction
                            limit_info = self._extract_context_limit_info(error_message)
                            if limit_info:
                                # Calculate a safe max_tokens value
                                current_limit = (self.extended_context_manager.get_context_limit(
                                    conversation_id, self.CLAUDE_CONTEXT_LIMIT) 
                                    if conversation_id else self.CLAUDE_CONTEXT_LIMIT)
                                
                                safe_max_tokens = self._calculate_safe_max_tokens(
                                    limit_info["input_tokens"],
                                    current_limit
                                )
                                
                                # Adjust the request body with the safe max_tokens
                                body_dict = json.loads(kwargs['body'])
                                original_max_tokens = body_dict.get("max_tokens", "not set")
                                body_dict["max_tokens"] = safe_max_tokens
                                kwargs['body'] = json.dumps(body_dict)
                                
                                logger.info(f"Retrying with adjusted max_tokens: {original_max_tokens} -> {safe_max_tokens}")
                                
                                # Retry with adjusted parameters
                                return self.original_invoke_model(**kwargs)
                        
                        # Re-raise the original exception if we can't handle it
                        raise
                except Exception as e:
                    logger.error(f"Error in custom invoke_model: {e}")
                    # Fall back to original method if our customization fails
                    return self.original_invoke_model(**kwargs)
            else:
                # If no body or not a string, just call the original method
                return self.original_invoke_model(**kwargs)
        
        return custom_invoke_model
    
    def _prepare_request_body(self, body_str, model_id=''):
        """Prepare the request body with the appropriate max_tokens value."""
        try:
            body_dict = json.loads(body_str)
            
            # Get the effective max_tokens value to use
            effective_max_tokens = self._get_effective_max_tokens()
            
            # Only set max_tokens if it's not already in the body
            if 'max_tokens' not in body_dict and 'maxTokens' not in body_dict and effective_max_tokens is not None:
                # Check if this is a Nova Pro model (has different parameter requirements)
                if 'nova-pro' in model_id.lower():
                    # Nova Pro doesn't support token limit parameters, skip adding them
                    logger.debug(f"Skipping token limit for Nova Pro model: {model_id}")
                elif 'nova-micro' in model_id.lower():
                    # Nova Micro models don't accept max_tokens parameter
                    logger.debug(f"Skipping token limit for Nova Micro model: {model_id}")
                else:
                    body_dict['max_tokens'] = effective_max_tokens
                    logger.debug(f"Added max_tokens={effective_max_tokens} to request body")

            # Handle context caching parameters
            if 'messages' in body_dict:
                has_cache_control = self._process_cache_control(body_dict['messages'])
                
                # Add contextTtlInSeconds if we have cache control
                if has_cache_control and 'contextTtlInSeconds' not in body_dict:
                    body_dict['contextTtlInSeconds'] = 3600  # 1 hour default
                    logger.info(f"🕐 CACHE: Set TTL to 3600 seconds (1 hour)")
            
            return json.dumps(body_dict)
        except Exception as e:
            logger.error(f"Error preparing request body: {e}")
            return body_str

    def _process_cache_control(self, messages: List[Dict]) -> bool:
        """Process cache control parameters in messages. Returns True if any cache control was found."""
        has_cache_control = False
        
        for message in messages:
            if isinstance(message, dict):
                # Check for cache_control in additional_kwargs (LangChain format)
                if 'additional_kwargs' in message and isinstance(message['additional_kwargs'], dict):
                    cache_control = message['additional_kwargs'].get('cache_control')
                    if cache_control:
                        message['cache_control'] = cache_control
                        has_cache_control = True
                        logger.info(f"🏷️  CACHE: Applied cache control: {cache_control}")
        
        return has_cache_control
    
    def _get_effective_max_tokens(self):
        """Get the effective max_tokens value to use, considering environment variables."""
        # Check if there's an environment variable override
        env_max_tokens = os.environ.get("ZIYA_MAX_OUTPUT_TOKENS")
        if env_max_tokens:
            try:
                return int(env_max_tokens)
            except ValueError:
                logger.warning(f"Invalid ZIYA_MAX_OUTPUT_TOKENS value: {env_max_tokens}")
        
        # Fall back to the user-configured value or default
        return self.user_max_tokens if self.user_max_tokens is not None else self.default_max_tokens
    
    def _extract_context_limit_info(self, error_message):
        """Extract context limit information from an error message."""
        # Pattern to match: "input length and `max_tokens` exceed context limit: 179563 + 64000 > 204698"
        pattern = r"input length and `max_tokens` exceed context limit: (\d+) \+ (\d+) > (\d+)"
        match = re.search(pattern, error_message)
        
        if match:
            return {
                "input_tokens": int(match.group(1)),
                "max_tokens": int(match.group(2)),
                "context_limit": int(match.group(3))
            }
        return None
    
    def _calculate_safe_max_tokens(self, input_tokens, context_limit=CLAUDE_CONTEXT_LIMIT):
        """Calculate a safe max_tokens value based on input size and context limit."""
        # Calculate available tokens for output
        available_tokens = context_limit - input_tokens - self.CLAUDE_SAFETY_MARGIN
        
        # Ensure we have at least 1000 tokens for output
        min_output_tokens = 1000
        safe_max_tokens = max(available_tokens, min_output_tokens)
        
        # Cap at a reasonable maximum (e.g., 32K)
        max_reasonable_tokens = 32000
        safe_max_tokens = min(safe_max_tokens, max_reasonable_tokens)
        
        return safe_max_tokens
    
    def __getattr__(self, name):
        """Forward all other attributes to the original client."""
        return getattr(self.client, name)
