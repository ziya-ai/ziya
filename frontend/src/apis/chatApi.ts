import { SetStateAction, Dispatch } from 'react';
import { message } from 'antd';
import { Message, ImageAttachment } from '../utils/types';
import { AppConfig, DEFAULT_CONFIG } from '../types/config';
import { enhanceToolDisplayHeader, stripRedundantCdForDisplay } from '../utils/mcpFormatter';
import { renderToolPart, toolPartFromEvent } from '../utils/renderToolPart';
import { handleToolStart, handleToolDisplay, ToolEventContext } from '../utils/mcpToolHandlers';
import { Project } from '../types/project';
import { applyDiffWaitEvent } from '../utils/diffWaitStore';
import { holdBoundaryMessage, serverMessageIdAfterHold } from '../utils/holdBoundary';
import { projectSync } from '../utils/projectSync';
import { createStreamRelay } from '../utils/streamRelay';
import { createTailTracker } from '../utils/contentTail';
import { escapeHtml } from '../utils/htmlSanitize';

import { extractSingleFileDiff, buildDiffRejectionNotice } from '../utils/diffUtils';
import { drainSseFrames } from './sseFramer';
import { applyContinuationRewind } from './continuationProtocol';
import { resolveModelPin, ResolvedModelPin } from '../utils/modelPins';
import { reportStreamModel } from '../services/modelSyncService';
import { markPickedUp, clearPickups } from '../utils/capabilityPickup';
import { SERVER_MESSAGE_ID_HEADER, THINKING_TURN_ID_HEADER, serverThinkingTurnId, stampServerMessageId } from '../utils/chatTurnReattach';
import { finalTurnStatus, streamEndReasonOf } from '../utils/unreadOutcome';
import { announceStreamBroken } from '../utils/streamBreakRecovery';
import { announceTurnFailed, isTransientTurnError } from '../utils/turnAutoResume';
import { attachViaMux, muxCarriesViewedTurn, trackDedicatedStream } from '../utils/chatTurnMux';
import { fetchApplyTimed } from '../utils/applyTiming';
import { bumpFlightCounter } from '../utils/flightRecorder';
import { trackLiveTurn } from '../utils/turnFlightGauge';
import { announceReferencesChanged } from './referencesApi';
import { isModelMemoryError, renderModelMemoryErrorBanner } from '../utils/modelMemoryErrorBanner';
import { recoveryMessageContent, stashRecovery, takeRecovery } from '../utils/contextRecovery';
import { hasRefusal, refusalMessageContent, refusalPartial, stashRefusal, takeRefusal, visibleText } from '../utils/refusalRecord';
import { applyRecoveryHoldEvent } from '../utils/contextRecoveryHold';
import { isInstallationChangedError, renderInstallationChangedBanner } from '../utils/installationChangedBanner';
import { authorizationErrorDetail, isAuthorizationDeniedError, renderAuthorizationDeniedBanner } from '../utils/authorizationDeniedBanner';
import { isSilentEmptyStream, SILENT_EMPTY_STREAM_MESSAGE } from '../utils/silentEmptyStream';
import { isServerErrorFrame } from '../utils/streamErrorFrame';
import { appendGroupEnd, groupStartDisplay, memberHeader, opensGroup } from '../utils/toolGroupDisplay';
import { isWaitTool, runningBody, RUNNING_SENTINEL } from '../utils/toolWaitTimer';
import { elideInlineImages } from '../utils/elideInlineImages';
import { requestSelection, turnFiles } from '../utils/conversationSelection';
import { isSendableMessage, contentWithDocuments, humansAfterEach } from '../utils/messageBody';
import { lastTurnStamp } from '../utils/researchMode';
import {
    applyThinkingEvent,
    thinkingMarker,
    newThinkingTurnId,
    evictOldThinkingTurns,
    ThinkingBlockData,
} from '../utils/thinkingBlocks';
// WebSocket for real-time feedback
class FeedbackWebSocket {
    private ws: WebSocket | null = null;
    private conversationId: string | null = null;
    private connectionPromise: Promise<void> | null = null;
    private isConnected: boolean = false;
    private isConnecting: boolean = false;

    connect(conversationId: string): Promise<void> {
        // Prevent duplicate connections for the same conversation
        if (this.conversationId === conversationId && (this.isConnected || this.isConnecting)) {
            console.log('🔄 FEEDBACK: Already connected/connecting to:', conversationId);
            return this.connectionPromise || Promise.resolve();
        }

        // Disconnect any existing connection before creating new one
        if (this.ws && this.isConnected) {
            console.log('🔄 FEEDBACK: Disconnecting previous WebSocket before new connection');
            this.disconnect();
        }

        this.isConnecting = true;
        this.connectionPromise = new Promise((resolve, reject) => {
            this.conversationId = conversationId;

            // Use the same protocol as the current page (ws:// for http://, wss:// for https://)
            const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
            const wsUrl = `${protocol}//${window.location.host}/ws/feedback/${conversationId}`;

            console.log('🔄 FEEDBACK: Attempting WebSocket connection to:', wsUrl);
            this.ws = new WebSocket(wsUrl);
            // Capture this specific socket so stale event handlers from a
            // replaced connection can't corrupt current connection state.
            const socket = this.ws;

            // Set a connection timeout
            const connectionTimeout = setTimeout(() => {
                reject(new Error('WebSocket connection timeout'));
            }, 5000);

            this.ws.onopen = () => {
                clearTimeout(connectionTimeout);
                this.isConnected = true;
                this.isConnecting = false;
                console.log('🔄 FEEDBACK: WebSocket connected');
                resolve();
            };

            this.ws.onerror = (error) => {
                clearTimeout(connectionTimeout);
                this.isConnected = false;
                this.isConnecting = false;
                console.error('🔄 FEEDBACK: WebSocket error:', error);
                console.error('🔄 FEEDBACK: WebSocket URL was:', wsUrl);
                console.error('🔄 FEEDBACK: WebSocket readyState:', this.ws?.readyState);
                reject(error);
            };

            this.ws.onclose = () => {
                clearTimeout(connectionTimeout);
                // Ignore close events from sockets we've already replaced
                if (this.ws !== null && this.ws !== socket) return;
                this.isConnected = false;
                this.isConnecting = false;
                // Keep the global readiness flag honest — otherwise senders
                // claim 'queued' on a socket that silently died (idle
                // timeout, server restart, reload race).
                (window as any).feedbackWebSocketReady = false;
                console.log('🔄 FEEDBACK: WebSocket closed');
            };

            this.ws.onmessage = (event) => {
                try {
                    const data = JSON.parse(event.data);
                    console.log('🔄 FEEDBACK: Received message from server:', data);

                    // Handle feedback acknowledgment
                    if (data.type === 'feedback_acknowledged') {
                        console.log('🔄 FEEDBACK: Acknowledgment received for:', data.feedback_id);
                        document.dispatchEvent(new CustomEvent('feedbackAcknowledged', {
                            detail: {
                                feedbackId: data.feedback_id,
                                conversationId: this.conversationId
                            }
                        }));
                    }
                } catch (error) {
                    console.warn('🔄 FEEDBACK: Error parsing WebSocket message:', error);
                }
            };
        });

        return this.connectionPromise;
    }

    sendFeedback(toolId: string, feedback: string, feedbackId?: string): boolean {
        // Guard against sending on closed/closing WebSocket. Returns false
        // when the message was NOT handed to the socket — callers must treat
        // that as delivery failure, not fire-and-forget.
        if (!this.ws || !this.isConnected || this.ws.readyState !== WebSocket.OPEN) {
            console.warn('🔄 FEEDBACK: Cannot send - WebSocket not ready:', { isConnected: this.isConnected, readyState: this.ws?.readyState });
            return false;
        }

        this.ws.send(JSON.stringify({
            type: 'tool_feedback',
            tool_id: toolId,
            message: feedback,
            // The caller's id comes back in the feedback_delivered ack, which
            // is how the retention store knows which message was delivered.
            feedback_id: feedbackId || (window as any).__lastFeedbackId || Date.now().toString()
        }));
        console.log('🔄 FEEDBACK: Sent feedback:', feedback);
        return true;
    }

    disconnect() {
        // Prevent duplicate disconnect calls
        if (!this.ws || (!this.isConnected && !this.isConnecting)) {
            console.log('🔄 FEEDBACK: Already disconnected or never connected');
            return;
        }

        console.log('🔄 FEEDBACK: Disconnecting WebSocket for:', this.conversationId);

        // Mark as disconnecting immediately to prevent race conditions
        this.isConnected = false;
        this.isConnecting = false;

        // Close the WebSocket connection
        try {
            this.ws?.close();
        } catch (error) {
            console.error('🔄 FEEDBACK: Error closing WebSocket:', error);
        }

        this.ws = null;
        this.conversationId = null;
        this.connectionPromise = null;
    }
}

const feedbackWebSocket = new FeedbackWebSocket();

// Make WebSocket available globally for components
(window as any).feedbackWebSocket = feedbackWebSocket;

type ProcessingState = 'idle' | 'sending' | 'awaiting_model_response' | 'held_for_priority' | 'processing_tools' | 'awaiting_tool_response' | 'tool_throttling' | 'tool_limit_reached' | 'model_thinking' | 'error';
interface ErrorResponse {
    error: string;
    detail: string;
    conversation_id?: string;
    event?: string;
    status_code?: number;
    retry_after?: string;
    throttle_info?: {
        auto_attempts_exhausted?: boolean;
        total_auto_attempts?: number;
        can_user_retry?: boolean;
        backoff_used?: number[];
    };
    ui_action?: string;
    user_message?: string;
    preserved_content?: string;
    originalRequestData?: any;
}

// A turn with only attachments has empty text and is still a message.
const isValidMessage = (message: any) => isSendableMessage(message);

/**
 * Extract error information from SSE message content
 */
function extractErrorFromSSE(content: string): ErrorResponse | null {
    if (!content) return null;

    // Only check for errors in properly formatted SSE data that starts with "data: "
    // This prevents false positives from tool execution results or code examples
    if (!content.startsWith('data: ')) {
        return null;
    }

    try {
        // Try to parse as JSON first (most reliable error format)
        const dataContent = content.substring(6); // Remove "data: " prefix

        if (dataContent.trim() === '[DONE]') {
            return null;
        }

        try {
            const parsed = JSON.parse(dataContent);

            // Skip tool results - they're not errors even if they contain error text
            // This includes all tool-related message types that might contain error keywords in legitimate content
            if (parsed.tool_result || parsed.type === 'tool_start' || parsed.type === 'tool_display' ||
                parsed.type === 'tool_execution' || parsed.tool_name || parsed.tool_id ||
                (parsed.type && parsed.type.startsWith('tool_')) ||
                // Check for JSON structures containing tool data
                JSON.stringify(parsed).includes('"tool_result"')) {
                return null;
            }


            // Only treat as error if it's actually structured as an error response
            // This prevents false positives from content that mentions error keywords
            if (!parsed.error && !parsed.detail && !parsed.status_code) {
                return null; // Not an error structure, just content
            }

            // Check for explicit error objects
            if (parsed.error && parsed.error.type && parsed.error.detail) {
                return {
                    error: parsed.error.type,
                    detail: parsed.error.detail,
                    status_code: parsed.error.status_code
                };
            }

            // A refused role, by the server's tag: ahead of the keyword
            // checks below, which read its text ("credentials") as an
            // expired credential.
            const authzDetail = authorizationErrorDetail(parsed);
            if (authzDetail) {
                return { error: 'authorization_error', detail: authzDetail, status_code: 403 };
            }

            // CRITICAL: Check for authentication/credential errors BEFORE requiring status_code
            // Server sends {error: 'message', error_type: 'authentication_error'}
            if (parsed.error_type === 'authentication_error' ||
                (parsed.error && typeof parsed.error === 'string' && (parsed.error.includes('credential') ||
                    parsed.error.includes('authentication') ||
                    parsed.error.includes('AWS credentials') ||
                    parsed.error.includes('mwinit')))) {
                return {
                    error: 'authentication_error',
                    detail: parsed.retry_message || parsed.error || 'Authentication error',
                    status_code: 401
                };
            }

            // Also check retry_message field for credential errors
            if (parsed.retry_message && typeof parsed.retry_message === 'string' &&
                (parsed.retry_message.includes('credential') || parsed.retry_message.includes('mwinit'))) {
                return {
                    error: 'authentication_error',
                    detail: parsed.retry_message,
                    status_code: 401
                };
            }

            // Check for direct error format
            if (parsed.error || parsed.detail) {
                return {
                    error: parsed.error || 'unknown_error',
                    detail: parsed.detail || parsed.error || 'An unknown error occurred',
                    status_code: parsed.status_code
                };
            }

            // Check for error content in JSON format (like the tool names error)
            if (parsed.type === 'error' && parsed.content) {
                // Check if it's a ValidationException
                if (parsed.content.includes('ValidationException')) {
                    if (parsed.content.includes('Input is too long')) {
                        return {
                            error: 'context_size_error',
                            detail: 'The selected content is too large for this model. Please reduce the number of files or use a model with a larger context window.',
                            status_code: 413
                        };
                    } else {
                        return {
                            error: 'validation_error',
                            detail: parsed.content,
                            status_code: 400
                        };
                    }
                }
                // Handle other error types
                return {
                    error: 'unknown_error',
                    detail: parsed.content,
                    status_code: 500
                };
            }

            // Not an error JSON object
            return null;

        } catch (e) {
            // Not valid JSON, check for specific error patterns in plain text
            // But only if it looks like an actual error message, not tool output

            // Check for validation errors - but only in error-formatted messages
            if (dataContent.includes('ValidationException')) {
                // Make sure this isn't part of tool execution output
                if (!dataContent.includes('tool_execution') &&
                    !dataContent.includes('⟩') && !dataContent.includes('⟨') &&
                    !dataContent.includes('```') && // Not in code block
                    dataContent.includes('error')) { // Must have error context

                    if (dataContent.includes('Input is too long')) {
                        return {
                            error: 'context_size_error',
                            detail: 'The selected content is too large for this model. Please reduce the number of files or use a model with a larger context window.',
                            status_code: 413
                        };
                    } else {
                        // Handle other ValidationExceptions with a generic message
                        return {
                            error: 'validation_error',
                            detail: 'Model parameter error: ' + dataContent.replace(/^data:\s*/, '').trim(),
                            status_code: 400
                        };
                    }
                }
            }

            // Authentication errors in plain text.  Only the server's own
            // marker or an explicit expired-credential phrasing counts; the
            // bare word "authentication" matched any line that merely
            // discussed auth, and a network-shaped line (a credential fetch
            // that died on the wire) is an outage, never an auth failure —
            // the same rule as app/utils/infra_errors.is_auth_failure.
            const networkShaped = /no such host|dial tcp|i\/o timeout|connection (refused|reset|aborted)|network is unreachable|failed to initialize iibs client|request to idp url|could not connect to the endpoint/i.test(dataContent);
            if (!networkShaped &&
                /authentication_error|AWS credentials have expired|credentials have expired|run 'mwinit'|ExpiredToken/i.test(dataContent)) {
                return {
                    error: 'auth_error',
                    detail: 'AWS credentials have expired. Please refresh your credentials and try again.',
                    status_code: 401
                };
            }
            if ((dataContent.includes('ThrottlingException') || dataContent.includes('Too many requests')) &&
                !dataContent.includes('reached max retries') &&
                !dataContent.includes('tool_execution') && !dataContent.includes('⟩') && !dataContent.includes('⟨') &&
                !dataContent.includes('```') && // Not in code block
                !dataContent.includes('diff --git') && // Not in diff
                !dataContent.includes('MATH_INLINE') && // Not in tool output
                !dataContent.includes('Shell Command') && // Not in shell command output
                !dataContent.includes('result') && // Not in tool result
                !dataContent.includes('"type": "text"') && // Not regular text content
                !dataContent.includes('"content":') && // Not content field
                (dataContent.includes('"error"') && dataContent.includes('"detail"'))) { // Must be structured error
                return {
                    error: 'throttling_error',
                    detail: 'Too many requests to AWS Bedrock. Please wait a moment before trying again.',
                    status_code: 429
                };
            }

            // Check for exhausted retry throttling errors
            if ((dataContent.includes('ThrottlingException') || dataContent.includes('Too many requests')) &&
                (dataContent.includes('reached max retries') || dataContent.includes('exhausted')) &&
                !dataContent.includes('tool_execution') && !dataContent.includes('```')) {
                return {
                    error: 'throttling_error_exhausted',
                    detail: 'AWS Bedrock rate limit exceeded. All automatic retries have been exhausted.',
                    status_code: 429
                };
            }

            // Catch-all for any other error-like content that wasn't handled above
            if (dataContent.includes('Exception') && dataContent.includes('error') &&
                !dataContent.includes('tool_execution') &&
                !dataContent.includes('⟩') && !dataContent.includes('⟨') &&
                !dataContent.includes('```')) {
                return {
                    error: 'unknown_error',
                    detail: dataContent.replace(/^data:\s*/, '').trim(),
                    status_code: 500
                };
            }

            return null;
        }
    } catch (error) {
        console.warn('Error in extractErrorFromSSE:', error);
        return null;
    }

}

/**
 * Extract error from nested ops structure in LangChain output
 */
function extractErrorFromNestedOps(chunk: string): ErrorResponse | null {
    try {
        // Try to find JSON objects in the chunk

        // First check for validation errors in plain text
        if (chunk.includes('ValidationException')) {
            if (chunk.includes('Input is too long')) {
                return {
                    error: 'context_size_error',
                    detail: 'The selected content is too large for this model. Please reduce the number of files or use a model with a larger context window.',
                    status_code: 413
                };
            } else {
                // Handle other ValidationExceptions with a generic message
                return {
                    error: 'validation_error',
                    detail: 'Model parameter error: ' + chunk.replace(/^data:\s*/, '').trim(),
                    status_code: 400
                };
            }
        }

        const jsonMatches = chunk.match(/(\{.*?\})/g);
        if (!jsonMatches) return null;

        for (const jsonStr of jsonMatches) {
            try {
                const data = JSON.parse(jsonStr);

                // Skip tool-related data structures completely
                if (data.tool_result || data.type === 'tool_start' || data.type === 'tool_display' ||
                    data.type === 'tool_execution' || data.tool_name || data.tool_id ||
                    (data.type && data.type.startsWith('tool_'))) {
                    continue;
                }
                // A refused role, by the server's tag (see extractErrorFromSSE).
                const nestedAuthzDetail = authorizationErrorDetail(data);
                if (nestedAuthzDetail) {
                    return { error: 'authorization_error', detail: nestedAuthzDetail, status_code: 403 };
                }
                // Check for authentication errors (these may not have status_code)
                if (data.error_type === 'authentication_error' ||
                    data.error === 'authentication_error' ||
                    (data.error && typeof data.error === 'string' &&
                        (data.error.includes('credential') ||
                            data.error.includes('Authentication failed') ||
                            data.error.includes('AWS credentials') ||
                            data.error.includes('mwinit'))) ||
                    (data.retry_message && typeof data.retry_message === 'string' &&
                        (data.retry_message.includes('credential') ||
                            data.retry_message.includes('mwinit')))) {
                    return {
                        error: 'authentication_error',
                        detail: data.retry_message ||
                            data.error ||
                            data.content ||
                            data.detail ||
                            'Authentication failed',
                        status_code: 401
                    };
                }

                // Only treat as error if it has error AND status_code (actual error response structure)
                // This prevents false positives when model discusses errors in tool output
                if ((data.error || data.detail) && data.status_code) {
                    return {
                        error: data.error || 'unknown_error',
                        detail: data.detail || data.error || 'An unknown error occurred',
                        status_code: data.status_code
                    };
                }

                // Check for ops array with errors
                if (data.ops && Array.isArray(data.ops)) {
                    for (const op of data.ops) {
                        if (op.value && typeof op.value === 'object') {
                            // Only treat as error if it has error AND status_code
                            if ((op.value.error || op.value.detail) && op.value.status_code) {
                                return {
                                    error: op.value.error || 'unknown_error',
                                    detail: op.value.detail || op.value.error || 'An unknown error occurred',
                                    status_code: op.value.status_code
                                };
                            }

                            // Check for error in messages array - but be careful not to match code examples
                            if (op.value.messages && Array.isArray(op.value.messages)) {
                                for (const msg of op.value.messages) {
                                    // Check for validation errors in message content
                                    if (msg.content && typeof msg.content === 'string' &&
                                        msg.content.includes('ValidationException')) {
                                        if (msg.content.includes('Input is too long')) {
                                            return { error: 'context_size_error', detail: 'The selected content is too large for this model. Please reduce the number of files or use a model with a larger context window.', status_code: 413 };
                                        } else {
                                            // Handle other ValidationExceptions with a generic message
                                            return { error: 'validation_error', detail: 'Model parameter error: ' + msg.content.replace(/^data:\s*/, '').trim(), status_code: 400 };
                                        }
                                    }

                                    if (msg.content && typeof msg.content === 'string') {
                                        // Only check for errors outside of code blocks
                                        const isInCodeBlock = /```[\s\S]*?(?:Error:|error:)[\s\S]*?```/m.test(msg.content);
                                        if (!isInCodeBlock) {
                                            const errorResponse = extractErrorFromSSE(msg.content);
                                            if (errorResponse) return errorResponse;
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            } catch (e) {
                // Not valid JSON, try next match
            }
        }

        // Catch-all for actual Exception patterns (not discussions about exceptions)
        // Only trigger if it looks like an actual error traceback or exception message
        if (chunk.includes('Exception:') &&
            !chunk.includes('tool_execution') &&
            !chunk.includes('```') &&
            (chunk.includes('Traceback') || chunk.includes('at line') || chunk.match(/Exception:\s*[A-Z]/))) {
            return {
                error: 'unknown_error',
                detail: chunk.replace(/^data:\s*/, '').trim(),
                status_code: 500
            };
        }

        return null;
    } catch (error) {
        console.warn('Error in extractErrorFromNestedOps:', error);
        return null;
    }
}

/**
 * Handle stream error response
 */
async function handleStreamError(response: Response): Promise<Error> {
    try {
        const text = await response.text();
        console.log("Error response text:", text);

        try {
            const data = JSON.parse(text);
            if (data.detail || data.error) {
                return new Error(data.detail || data.error);
            }
        } catch (e) {
            // Not JSON, use text directly
        }

        return new Error(text || `HTTP error ${response.status}`);
    } catch (error) {
        return new Error(`HTTP error ${response.status}`);
    }
}

/**
     * Show error message inline if it's long, otherwise as popup
     */
function showError(errorDetail: string, conversationId: string, addMessageToConversation: (message: Message, conversationId: string, isNonCurrentConversation?: boolean) => void, messageType: 'error' | 'warning' = 'error', errorType?: string) {
    // Every message this adds reports a failure, so it is saved as one and
    // the sidebar marks the conversation red rather than with a check.
    const addRawMessage = addMessageToConversation;
    addMessageToConversation = (m: Message, id: string) =>
        addRawMessage({ ...m, turnStatus: 'error' }, id);
    // A refused prompt whose error frame carried a recovery record: the
    // transcript shows the recovery card instead of a banner.
    const recovery = takeRecovery(conversationId);
    if (recovery) {
        addMessageToConversation({
            role: 'assistant',
            content: recoveryMessageContent(),
            contextRecovery: recovery,
            _timestamp: Date.now(),
        } as Message, conversationId);
        return;
    }
    // A provider refusal whose error frame carried its record: the
    // transcript shows the refusal card (design/refusal-diagnostics.md).
    const refusal = takeRefusal(conversationId);
    if (refusal) {
        addMessageToConversation({
            role: 'assistant',
            content: refusalMessageContent(refusal),
            refusal,
            _timestamp: Date.now(),
        } as Message, conversationId);
        return;
    }
    // The model endpoint could not be reached: the question is sent again
    // without the user, a bounded number of times (utils/turnAutoResume.ts).
    if (isTransientTurnError(errorDetail, errorType)) {
        announceTurnFailed({ conversationId, cause: 'connection_error' });
    }

    if (errorDetail.length > 100) {
        // Sanitize server-supplied error text to prevent XSS
        const safeDetail = escapeHtml(errorDetail);
        // Convert newlines to <br> so multi-line content stays contained within
        // HTML elements — bare \n\n causes the markdown processor to break out.
        const safeDetailHtml = safeDetail.replace(/\n/g, '<br>');
        // Server running from a deleted install (or a missing CA bundle):
        // checked first so no other banner claims it and offers a Retry
        // that cannot succeed until the server is restarted.
        if (isInstallationChangedError(errorDetail, errorType)) {
            addMessageToConversation({
                role: 'assistant',
                content: renderInstallationChangedBanner(errorDetail, safeDetailHtml, escapeHtml),
                _timestamp: Date.now()
            }, conversationId);
            return;
        }
        // A refused role: its own banner, with no Retry, ahead of the
        // credentials banner that its text would otherwise select.
        if (isAuthorizationDeniedError(errorDetail, errorType)) {
            addMessageToConversation({
                role: 'assistant',
                content: renderAuthorizationDeniedBanner(safeDetailHtml),
                _timestamp: Date.now()
            }, conversationId);
            return;
        }
        // Check if this is an authentication error that should have a retry button
        const isAuthError = errorType === 'authentication_error' || errorDetail.includes('credential') || errorDetail.includes('mwinit') || errorDetail.includes('AWS credentials');
        // Context-size errors get the same treatment: visible text + retry button, no collapsible.
        const isContextSizeError = errorType === 'context_size_error' || errorDetail.includes('too large') || errorDetail.includes('too long') || errorDetail.includes('tokens >') || errorDetail.includes('prompt is too');
        // Local model server out of RAM (oMLX memory guard etc.). Checked before the
        // context-size banner because the oMLX text says "reduce context length".
        const isModelMemory = isModelMemoryError(errorDetail, errorType);
        // Connection/endpoint failures (e.g. botocore EndpointConnectionError during
        // an AWS-side outage) are transient and retriable, but previously fell through
        // to the generic collapsed <details> block with no retry affordance and raw
        // boto3 text. Give them the same visible-banner treatment as context-size errors.
        const isConnectionError = errorType === 'connection_error' || errorDetail.includes('Could not connect to the endpoint') || errorDetail.includes('EndpointConnectionError') || errorDetail.includes('Connection aborted') || errorDetail.includes('Connection broken');

        // Auth errors get a prominent, immediately-visible banner instead of the
        // generic collapsed <details> block.  Extract an actionable hint from the
        // raw error text so the user doesn't have to parse URL soup.
        if (isAuthError) {
            // Try to extract the actionable sentence from the raw error.
            // Common patterns: "You may need to authenticate by running mwinit."
            //                  "Please refresh your credentials"
            //                  "Run: mwinit"
            let actionHint = '';
            const hintPatterns = [
                /You may need to[^.]*\./i,
                /Please\s+(?:run|refresh|renew|authenticate)[^.]*\./i,
                /Run:\s*\S+/i,
                /credentials have expired[^.]*/i,
                /AWS credentials[^.]*/i,
            ];
            for (const pattern of hintPatterns) {
                const match = errorDetail.match(pattern);
                if (match) { actionHint = match[0].trim(); break; }
            }
            if (!actionHint) {
                actionHint = errorDetail.includes('mwinit')
                    ? 'Your credentials have expired. Run mwinit to re-authenticate.'
                    : 'Your AWS credentials have expired or are invalid. Please refresh them and retry.';
            }

            const authMessage: Message = {
                role: 'assistant',
                content: `<div class="auth-error-banner" style="margin: 16px 0; padding: 16px 20px; background: var(--auth-error-bg, linear-gradient(135deg, #fff2f0 0%, #fff7f0 100%)); border: 1px solid var(--auth-error-border, #ffccc7); border-left: 4px solid var(--auth-error-accent, #ff4d4f); border-radius: 6px; color: var(--auth-error-text, #434343);">
<div style="display: flex; align-items: center; gap: 10px; margin-bottom: 12px;">
<span style="font-size: 24px;">🔐</span>
<span style="font-size: 16px; font-weight: 600; color: var(--auth-error-heading, #cf1322);">Authentication Required</span>
</div>
<div style="font-size: 14px; line-height: 1.6; margin-bottom: 16px;">
${escapeHtml(actionHint)}
</div>
<div style="display: flex; align-items: center; gap: 12px;">
<button class="auth-error-retry-button" data-conversation-id="${conversationId}" style="padding: 10px 24px; background-color: #1890ff; color: white; border: none; border-radius: 6px; cursor: pointer; font-size: 14px; font-weight: 500; box-shadow: 0 2px 4px rgba(0,0,0,0.1); transition: background-color 0.2s;" onmouseover="this.style.backgroundColor='#40a9ff'" onmouseout="this.style.backgroundColor='#1890ff'">🔄 Retry Request</button>
</div>
<details style="margin-top: 14px; border-top: 1px solid var(--auth-error-border, #ffd6cc); padding-top: 10px;">
<summary style="cursor: pointer; font-size: 12px; color: var(--auth-error-muted, #8c8c8c);">Technical details</summary>
<div style="margin-top: 8px; white-space: pre-wrap; font-family: monospace; font-size: 12px; color: var(--auth-error-detail, #8c1f1f); max-height: 200px; overflow-y: auto;">
${safeDetailHtml}
</div>
</details>
</div>`,
                _timestamp: Date.now()
            };
            addMessageToConversation(authMessage, conversationId);
            return;
        }

        if (isModelMemory) {
            addMessageToConversation({
                role: 'assistant',
                content: renderModelMemoryErrorBanner(errorDetail, safeDetailHtml, conversationId, escapeHtml),
                _timestamp: Date.now()
            }, conversationId);
            return;
        }

        // Context-size errors: show text directly with a retry button.
        // No <details> collapse — the message is short and actionable.
        if (isContextSizeError) {
            const contextSizeMessage: Message = {
                role: 'assistant',
                content: `<div class="context-size-error-banner" style="margin: 16px 0; padding: 16px 20px; background: var(--auth-error-bg, linear-gradient(135deg, #fff2f0 0%, #fff7f0 100%)); border: 1px solid var(--auth-error-border, #ffccc7); border-left: 4px solid var(--auth-error-accent, #ff4d4f); border-radius: 6px; color: var(--auth-error-text, #434343);">
<div style="display: flex; align-items: center; gap: 10px; margin-bottom: 12px;">
<span style="font-size: 24px;">📏</span>
<span style="font-size: 16px; font-weight: 600; color: var(--auth-error-heading, #cf1322);">Content Too Large</span>
</div>
<div style="font-size: 14px; line-height: 1.6; margin-bottom: 16px;">
${safeDetailHtml}
</div>
<div style="display: flex; align-items: center; gap: 12px;">
<button class="context-error-retry-button" data-conversation-id="${conversationId}" style="padding: 10px 24px; background-color: #1890ff; color: white; border: none; border-radius: 6px; cursor: pointer; font-size: 14px; font-weight: 500; box-shadow: 0 2px 4px rgba(0,0,0,0.1); transition: background-color 0.2s;" onmouseover="this.style.backgroundColor='#40a9ff'" onmouseout="this.style.backgroundColor='#1890ff'">🔄 Retry Request</button>
</div>
</div>`,
                _timestamp: Date.now()
            };
            addMessageToConversation(contextSizeMessage, conversationId);
            return;
        }

        // Connection/endpoint errors: same visible-banner-with-retry treatment.
        // Reuses the context-error-retry-button class/event plumbing rather than
        // introducing a fourth parallel button type, since the recovery action
        // (resend the last message) is identical.
        if (isConnectionError) {
            const connectionErrorMessage: Message = {
                role: 'assistant',
                content: `<div class="connection-error-banner" style="margin: 16px 0; padding: 16px 20px; background: var(--auth-error-bg, linear-gradient(135deg, #fff2f0 0%, #fff7f0 100%)); border: 1px solid var(--auth-error-border, #ffccc7); border-left: 4px solid var(--auth-error-accent, #ff4d4f); border-radius: 6px; color: var(--auth-error-text, #434343);">
<div style="display: flex; align-items: center; gap: 10px; margin-bottom: 12px;">
<span style="font-size: 24px;">📡</span>
<span style="font-size: 16px; font-weight: 600; color: var(--auth-error-heading, #cf1322);">Connection Failed</span>
</div>
<div style="font-size: 14px; line-height: 1.6; margin-bottom: 16px;">
Could not reach the model endpoint. This is usually temporary — a network blip or a brief service outage.
</div>
<div style="display: flex; align-items: center; gap: 12px;">
<button class="context-error-retry-button" data-conversation-id="${conversationId}" style="padding: 10px 24px; background-color: #1890ff; color: white; border: none; border-radius: 6px; cursor: pointer; font-size: 14px; font-weight: 500; box-shadow: 0 2px 4px rgba(0,0,0,0.1); transition: background-color 0.2s;" onmouseover="this.style.backgroundColor='#40a9ff'" onmouseout="this.style.backgroundColor='#1890ff'">🔄 Retry Request</button>
</div>
<details style="margin-top: 14px; border-top: 1px solid var(--auth-error-border, #ffd6cc); padding-top: 10px;">
<summary style="cursor: pointer; font-size: 12px; color: var(--auth-error-muted, #8c8c8c);">Technical details</summary>
<div style="margin-top: 8px; white-space: pre-wrap; font-family: monospace; font-size: 12px; color: var(--auth-error-detail, #8c1f1f); max-height: 200px; overflow-y: auto;">
${safeDetailHtml}
</div>
</details>
</div>`,
                _timestamp: Date.now()
            };
            addMessageToConversation(connectionErrorMessage, conversationId);
            return;
        }

        // Show inline as a collapsible message
        const errorMessage: Message = {
            role: 'assistant',  // CRITICAL: Use 'assistant' role so message renders (system messages are filtered in Conversation.tsx:206)
            content: `<details style="margin: 16px 0; padding: 12px; background: ${messageType === 'error' ? '#fff2f0' : '#fffbe6'}; border: 1px solid ${messageType === 'error' ? '#ffccc7' : '#ffe58f'}; border-radius: 6px;">
<summary style="cursor: pointer; font-weight: bold; color: ${messageType === 'error' ? '#cf1322' : '#d46b08'}; display: flex; align-items: center; gap: 8px;">
<span>${messageType === 'error' ? '❌' : '⚠️'}</span>
<span>${messageType === 'error' ? 'Error' : 'Warning'} Details</span>
<span style="font-weight: normal; opacity: 0.7;">(Click to expand)</span>
</summary>
<div style="margin-top: 12px; padding-top: 12px; border-top: 1px solid ${messageType === 'error' ? '#ffd6cc' : '#fff1b8'}; white-space: pre-wrap; font-family: monospace; font-size: 13px; color: ${messageType === 'error' ? '#8c1f1f' : '#8c5f00'};">
${safeDetail}
</div>${isAuthError ? `
<div style="margin-top: 16px; padding-top: 12px; border-top: 1px solid ${messageType === 'error' ? '#ffd6cc' : '#fff1b8'}; text-align: center;">
<button 
    class="auth-error-retry-button" 
    data-conversation-id="${conversationId}"
    style="padding: 10px 20px; background-color: #1890ff; color: white; border: none; border-radius: 6px; cursor: pointer; font-size: 14px; font-weight: 500; box-shadow: 0 2px 4px rgba(0,0,0,0.1); transition: background-color 0.2s;"
    onmouseover="this.style.backgroundColor='#40a9ff'" 
    onmouseout="this.style.backgroundColor='#1890ff'">🔄 Retry Request</button>
</div>` : ''}
</details>`,
            _timestamp: Date.now()
        };
        addMessageToConversation(errorMessage, conversationId);
    } else {
        // Show as popup for short messages
        if (messageType === 'error') {
            message.error(errorDetail);
        } else {
            message.warning(errorDetail);
        }
    }
}

/**
 * Repair unbalanced code fences in streamed content.
 * When hallucinated or malformed content introduces orphan fence markers,
 * this closes any unclosed fences so the saved markdown is valid.
 */
function repairUnbalancedFences(content: string): string {
    const lines = content.split('\n');
    const fenceStack: string[] = [];

    for (const line of lines) {
        const trimmed = line.trimStart();
        const match = trimmed.match(/^(`{3,}|~{3,})(.*?)$/);
        if (!match) continue;

        const fenceChars = match[1];
        const rest = match[2].trim();
        const fenceType = fenceChars[0];

        if (fenceStack.length > 0) {
            const top = fenceStack[fenceStack.length - 1];
            // CommonMark closing fence: same char type, >= opening length, no info string
            if (fenceType === top[0] && fenceChars.length >= top.length && !rest) {
                fenceStack.pop();
                continue;
            }
        }

        // Only open a new fence when not already inside one
        // (inside a code block, non-matching fences are literal text)
        if (fenceStack.length === 0) {
            fenceStack.push(fenceChars);
        }
    }

    if (fenceStack.length > 0) {
        console.warn(`🔧 FENCE_REPAIR: Auto-closing ${fenceStack.length} unclosed fence(s)`);
        let repaired = content;
        while (fenceStack.length > 0) {
            const unclosed = fenceStack.pop()!;
            repaired += '\n' + unclosed + '\n';
        }
        return repaired;
    }
    return content;
}

export const sendPayload = async (
    messages: Message[],
    question: string,
    checkedItems: string[],
    conversationId: string,
    activeSkillPrompts: string | undefined,
    images: ImageAttachment[] | undefined,
    // Whether this conversation already has streamed text, read by the
    // caller.  Not the stream map itself: an async function keeps its
    // parameters for as long as it is suspended, which here is the whole
    // turn, and the map is replaced on every flush of every stream.  Each
    // turn in flight held the generation it was sent with, and through it
    // a superseded copy of the text of every other turn then streaming.
    streamAlreadyActive: boolean,
    setStreamedContentMap: Dispatch<SetStateAction<Map<string, string>>>,
    setIsStreaming: Dispatch<SetStateAction<boolean>>,
    removeStreamingConversation: (id: string) => void,
    addMessageToConversation: (message: Message, conversationId: string, isNonCurrentConversation?: boolean) => void,
    isStreamingToCurrentConversation: boolean = true,
    setProcessingState?: (state: ProcessingState) => void,
    setReasoningContentMap?: Dispatch<SetStateAction<Map<string, ThinkingBlockData[]>>>,
    throttlingRecoveryDataRef?: { toolResults?: any[]; partialContent?: string },
    currentProject?: { id: string; name: string; path: string } | null,
    resolvedModelPin?: ResolvedModelPin | null,
    // Reattach to a turn the server is already running (or recently
    // finished) for this conversation, instead of submitting a new one.
    // The response is GET /api/chat/turn/{id}/stream — a replay of what
    // was missed followed by the live tail, in the same SSE shape — so
    // everything after the fetch is shared with a fresh send.
    reattach: boolean = false,
    // Research selectors for this turn (utils/researchMode.ts); null at the
    // defaults, in which case nothing is sent.
    researchMode: Record<string, string> | null = null
): Promise<string> => {
    // A fresh user turn clears the previous turn's ✦ pickups; a reattach
    // continues the same turn and keeps them (design/capabilities-hub.md).
    if (!reattach) clearPickups(conversationId);
    // Counted for the flight recorder.  An attach replays the turn's
    // buffered frames and does not change the streaming set, so the stream
    // start/end counters do not see it.
    bumpFlightCounter(reattach ? 'turnAttach' : 'turnSend');
    let eventSource: any = null;
    let currentContent = '';
    // The last 60 characters of currentContent, for the hallucination
    // failsafe's overlap window.  Tracked here because reading them from
    // currentContent copies the whole turn (utils/contentTail.ts).
    const streamTail = createTailTracker(60);
    let readerRef: ReadableStreamDefaultReader<Uint8Array> | null = null;
    let containsDiff = false;
    let errorOccurred = false;
    // Set by the server's {done: true} frame: the turn ran to its end.
    let sawDone = false;
    // Reason of a stream_end frame (the relay's 'cancelled' / 'interrupted').
    let streamEndReason: string | null = null;
    let errorAlreadyDisplayed = false;  // Track if we've shown an error to prevent duplicates
    // Data frames processed this turn, heartbeats excluded.  Zero at the end
    // of the stream means the server reported nothing (silentEmptyStream.ts).
    let dataFramesSeen = 0;
    // Thinking state for THIS turn.  ``thinkingLocal`` is the synchronous
    // source of truth for index assignment -- deriving indices from React
    // state inside a setState callback let two chunks in one batch read the
    // same length and emit duplicate markers.  React state is a mirror,
    // written after the index is already fixed.
    let thinkingTurnId = newThinkingTurnId();
    let thinkingLocal: ThinkingBlockData[] = [];
    let hallucinationDetected = false;  // Failsafe: track if model is generating fake tool output
    // ── Screen Wake Lock ──────────────────────────────────────────────
    // Prevent the display from dimming / OS from sleeping while a
    // stream is active.  Keeping the display awake stops the OS power
    // manager from suspending the network stack, which is the #1 cause
    // of "Stream interrupted" during screensaver / lid-close events.
    //
    // The lock auto-releases when the tab becomes hidden; the
    // visibilitychange handler re-acquires it when the user returns so
    // the remainder of a long stream still benefits.
    let _wakeLock: any = null;
    const _acquireWakeLock = async () => {
        try {
            if ('wakeLock' in navigator && document.visibilityState === 'visible') {
                _wakeLock = await (navigator as any).wakeLock.request('screen');
                _wakeLock.addEventListener('release', () => {
                    console.log('🔓 Screen Wake Lock released');
                    _wakeLock = null;
                });
                console.log('🔒 Screen Wake Lock acquired — display will stay on during streaming');
            }
        } catch (e) {
            // Non-fatal: Wake Lock fails when page is hidden or unsupported.
            console.debug('Screen Wake Lock not available:', (e as Error).message);
        }
    };
    const _onVisibilityChangeForWakeLock = () => {
        if (document.visibilityState === 'visible' && !isAborted && !errorOccurred) {
            _acquireWakeLock();
        }
    };

    const BROADCAST_INTERVAL_MS = 300;
    // Mirror of this stream for other same-project tabs.  Offered from
    // flushStreamedContent, which every mutation of currentContent calls,
    // so tool blocks reach a mirroring tab as well as prose.
    const crossTabRelay = createStreamRelay(
        content => projectSync.post('streaming-chunk', { conversationId, content }),
        BROADCAST_INTERVAL_MS);
    // Every end path calls removeStreamingConversation, which posts
    // streaming-ended.  A trailing relay after that would re-mark the
    // conversation as streaming in the mirroring tabs, so close it first.
    const endStreamingConversation = removeStreamingConversation;
    removeStreamingConversation = (id: string) => {
        if (id === conversationId) crossTabRelay.close();
        endStreamingConversation(id);
    };

    let toolInputsMap = new Map<string, any>(); // Store tool inputs by tool ID
    // Parallel batches whose container is open in this stream (utils/toolGroupDisplay.ts).
    const openedToolGroups = new Set<string>();
    // Diff-apply holds whose response has been saved as a message (utils/holdBoundary.ts).
    const committedHoldSegments = new Set<string>();
    // ── Batched streaming map update ──────────────────────────────────
    // Instead of calling setStreamedContentMap(prev => new Map(prev).set(…))
    // on every SSE chunk (which creates a new Map + triggers re-render each
    // time), we coalesce updates into one setState per animation frame.
    // `currentContent` is the source of truth; React only needs the latest
    // snapshot once per frame.
    let _streamFallbackId: ReturnType<typeof setTimeout> | null = null;
    // Minimum interval between React state updates during streaming.
    // Each flush creates a new Map and triggers a full re-render of the
    // conversation view (including markdown re-parse of ALL accumulated
    // content).  At rAF cadence (16ms) with large responses this
    // saturates the CPU.  150ms ≈ 7 flushes/sec — visually smooth
    // while giving React + layout 90% of the CPU back.
    const FLUSH_MIN_INTERVAL_MS = 150;
    // Set when the stream completes — prevents stale _doFlush timers from
    // re-inserting content into streamedContentMap after cleanup deleted it.
    let _streamFinalized = false;

    const _doFlush = () => {
        _streamFallbackId = null;
        if (_streamFinalized) return; // Stream ended — cleanup already ran
        const snapshot = currentContent;
        setStreamedContentMap(prev => {
            if (prev.get(conversationId) === snapshot) return prev; // no-op
            const next = new Map(prev);
            next.set(conversationId, snapshot);
            return next;
        });
    };

    const flushStreamedContent = () => {
        // Guard against post-abort flushes — once aborted, no more React state updates
        if (isAborted) return;
        // Before the scheduled check: this runs in the SSE handler, not a
        // timer, so a hidden owner tab's timer throttling does not delay it.
        crossTabRelay.offer(currentContent);
        if (_streamFallbackId !== null) return; // already scheduled
        _streamFallbackId = setTimeout(_doFlush, FLUSH_MIN_INTERVAL_MS);
    };

    // Store original params but also track accumulated content for retry
    let originalRequestParams = {
        messages,
        question,
        checkedItems,
        conversationId
    };

    // Connect feedback WebSocket
    let feedbackConnected = false;
    try {
        // Check if already connected before attempting connection
        if ((window as any).feedbackWebSocketReady && feedbackWebSocket['conversationId'] === conversationId) {
            console.log('🔄 FEEDBACK: WebSocket already connected for this conversation');
            feedbackConnected = true;
        } else {
            console.log('🔄 FEEDBACK: Attempting to connect WebSocket for conversation:', conversationId);
            await feedbackWebSocket.connect(conversationId);
            console.log('🔄 FEEDBACK: WebSocket connected successfully');

            // Notify components that WebSocket is ready
            (window as any).feedbackWebSocketReady = true;
            feedbackConnected = true;
        }
    } catch (e) {
        console.error('🔄 FEEDBACK: Failed to connect WebSocket:', e);
        console.warn('Failed to connect feedback WebSocket:', e);
        (window as any).feedbackWebSocketReady = false;
    }

    // Create an AbortController to handle cancellation
    const abortController = new AbortController();
    const { signal } = abortController;

    let isAborted = false;

    // Set up abort event listener
    const abortListener = (event: CustomEvent) => {
        if (event.detail.conversationId === conversationId) {
            const abortedContent = currentContent; // Capture before cleanup
            console.log('🔄 ABORT: Received abort event for conversation:', conversationId);
            console.log(`Aborting stream for conversation: ${conversationId}`);
            abortController.abort();
            isAborted = true;
            // Mark finalized and cancel any scheduled flush. _doFlush only
            // checks _streamFinalized, so a timer already queued when the
            // abort arrives would otherwise re-insert this stream's content
            // into streamedContentMap after removeStreamingConversation
            // cleared it, making the conversation look permanently active.
            _streamFinalized = true;
            if (_streamFallbackId !== null) {
                clearTimeout(_streamFallbackId);
                _streamFallbackId = null;
            }

            // Forcefully close the stream reader so reader.read() rejects immediately.
            // This doesn't depend on browser AbortSignal propagation through ReadableStream,
            // which can be delayed — especially when no data is flowing (deep thinking).
            try { readerRef?.cancel().catch(() => { }); } catch (_) { /* stream may already be closed */ }


            console.log('Sending abort notification to server');
            // Also notify the server about the abort
            try {
                console.log('🔄 ABORT: Sending server-side abort notification');
                fetch('/api/abort-stream', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ conversation_id: conversationId }),
                }).catch(e => {
                    // Ignore errors from the abort request
                    console.warn('Error sending abort notification to server:', e);
                });
            } catch (e) { }

            removeStreamingConversation(conversationId);

            // Save any accumulated content as a message BEFORE clearing streaming state.
            // This prevents the scroll from jumping: the streamed content div unmounts
            // when removeStreamingConversation deletes the map entry, so we need the
            // content preserved as a conversation message first.
            if (abortedContent && abortedContent.trim()) {
                const abortedMessage: Message = {
                    role: 'assistant',
                    content: abortedContent,
                    turnStatus: 'stopped',
                    _timestamp: Date.now()
                };
                addMessageToConversation(abortedMessage, conversationId);
            }
            setIsStreaming(false);

            // Clean up feedback WebSocket on abort
            (window as any).feedbackWebSocketReady = false;
            feedbackWebSocket.disconnect();
        }
    };

    // If a stream is already active for this conversation, abort it BEFORE
    // registering this call's listener. The dispatched event must reach the
    // previous sendPayload's listener (still keyed on window) and must not
    // reach ours — otherwise the new AbortController is aborted by its own
    // dispatch and the request below fails immediately with AbortError.
    // Never on a reattach: the abort listener POSTs /api/abort-stream, which
    // cancels the server-side turn -- the very turn a reattach is rejoining.
    // decideReattach already refuses when this browser is streaming it.
    if (!reattach && streamAlreadyActive) {
        console.warn('🔄 Stream already active for conversation:', conversationId);
        console.warn('Aborting existing stream before starting new one');
        document.dispatchEvent(new CustomEvent('abortStream', { detail: { conversationId } }));
        await new Promise(resolve => setTimeout(resolve, 300));
    }

    // Remove any stale listener from a previous sendPayload call for the same conversation
    if ((window as any)[`abortListener_${conversationId}`]) {
        document.removeEventListener('abortStream', (window as any)[`abortListener_${conversationId}`]);
    }
    document.addEventListener('abortStream', abortListener as unknown as EventListener);
    (window as any)[`abortListener_${conversationId}`] = abortListener;

    // Flight-recorder gauge `turns` (utils/turnFlightGauge.ts): what this
    // call holds while it is suspended, which no other gauge counts.
    const untrackLiveTurn = trackLiveTurn(messages, reattach, {
        contentChars: () => currentContent.length,
        toolInputs: () => toolInputsMap,
    });

    try {
        // Filter out empty messages
        const messagesToSend = messages.filter(isValidMessage);

        setIsStreaming(true);
        let response = reattach
            // Turns in other conversations share one connection.  The one on
            // screen keeps a stream of its own only while that connection is
            // an HTTP one: on a WebSocket it costs none of the browser's six
            // (utils/chatTurnMux.ts).
            ? await (isStreamingToCurrentConversation && !muxCarriesViewedTurn()
                ? fetch(`/api/chat/turn/${encodeURIComponent(conversationId)}/stream`, {
                    method: 'GET',
                    signal,
                })
                : attachViaMux(conversationId, signal))
            : await getApiResponse(messagesToSend, question, checkedItems, conversationId, signal, currentProject, activeSkillPrompts, undefined, undefined, resolvedModelPin, false, researchMode);
        console.log("Initial API response:", response.status, response.statusText);

        if (!response.ok) {
            if (response.status === 503) {
                console.log("Service unavailable, attempting retry");
                await handleStreamError(response);
                // Add a small delay before retrying
                await new Promise(resolve => setTimeout(resolve, 2000));
                // Retry the request once
                let retryResponse = await getApiResponse(messagesToSend, question, checkedItems, conversationId, signal, currentProject, activeSkillPrompts, undefined, undefined, resolvedModelPin, false, researchMode);
                if (!retryResponse.ok) {
                    throw await handleStreamError(retryResponse);
                }
                response = retryResponse;
            } else if (response.status === 401) {
                console.log("Authentication error");
                // Handle auth failure explicitly
                throw await handleStreamError(response);
            } else {
                console.log("Other error:", response.status);
                // Handle other errors
                throw await handleStreamError(response);
            }
        }

        if (!response.body) {
            throw new Error('No body in response');
        }

        // A stream on its own connection is handed off to the shared one
        // when its conversation leaves the screen (utils/chatTurnMux.ts).
        // Same status, headers and bytes; a stream already shared is returned as is.
        response = trackDedicatedStream(conversationId, response, signal);
        // The assignment above discards the narrowing from the earlier
        // check, so the wrapped response is checked again.
        if (!response.body) {
            throw new Error('No body in response');
        }

        // Layer-2 model sync: the server names the model that actually
        // streams this response.  A 'global'-sourced value that differs
        // from the tab's last-known model proves the global model was
        // changed elsewhere (another tab/browser) — reconcile the label.
        reportStreamModel(response.headers.get('X-Ziya-Model'),
            response.headers.get('X-Ziya-Model-Source'));

        // A turn the server started saves its own assistant message.  Every
        // message this pipeline adds for it takes that message's id, so the
        // record ends with one message, not two.
        // `let`: after a diff-apply hold the rest of the turn is a second
        // message, saved under the hold's segment id (utils/holdBoundary.ts).
        let serverMessageId = response.headers.get(SERVER_MESSAGE_ID_HEADER);
        if (serverMessageId) {
            const addMessage = addMessageToConversation;
            addMessageToConversation = (m, c, nonCurrent) =>
                addMessage(stampServerMessageId(m, serverMessageId), c, nonCurrent);
        }

        // A server-started turn saves its text with thinking markers under
        // an id of its own, and that text replaces what this tab streamed.
        // Keying the blocks by the same id keeps them resolving afterwards.
        thinkingTurnId = serverThinkingTurnId(response.headers.get(THINKING_TURN_ID_HEADER)) ?? thinkingTurnId;

        // Use ReadableStream API for more reliable streaming
        const reader = response.body.getReader();
        readerRef = reader;
        const decoder = new TextDecoder();
        let buffer = ''; // Buffer for incomplete SSE messages

        // Activate Screen Wake Lock now that the stream is established
        await _acquireWakeLock();
        document.addEventListener('visibilitychange', _onVisibilityChangeForWakeLock);

        // Process chunks as they arrive
        const processChunk = (chunk: string, flush: boolean = false) => {
            const drained = drainSseFrames(buffer, chunk, flush);
            const messages = drained.frames;
            buffer = drained.remainder;

            // Any data from the server proves it's alive — reset the health-check failure counter
            document.dispatchEvent(new Event('serverAliveProof'));

            // Process complete messages
            for (const sseMessage of messages) {
                if (!sseMessage.trim()) continue;
                if (!sseMessage.startsWith('data:')) {
                    // SSE comment lines (starting with ':') are normal keepalives per the spec.
                    // Silently ignore them unless they contain something other than a keepalive marker.
                    const trimmed = sseMessage.trim();
                    if (trimmed.startsWith(':')) continue;

                    console.warn('🚨 ORPHAN SSE FRAGMENT (len=' + sseMessage.length + '):',
                        sseMessage.substring(0, 300));
                }

                // Check if it's an SSE data line
                if (sseMessage.startsWith('data:')) {
                    let dataContent = sseMessage.slice(5).trim();

                    // Handle multiple data: messages concatenated in the extracted content
                    // This happens when heartbeat messages get bundled with content messages
                    if (dataContent.includes('\n\ndata:') || dataContent.includes('\ndata:')) {
                        console.log('🔧 MULTI-DATA-FIX: Found concatenated data messages, splitting them');

                        // Split by data: boundaries and process each individually
                        const dataParts = dataContent.split(/\n\n?data:\s*/);
                        console.log('🔧 MULTI-DATA-FIX: Split into', dataParts.length, 'data parts');

                        // Process each part separately
                        for (let i = 0; i < dataParts.length; i++) {
                            const part = dataParts[i].trim();
                            if (!part) continue;

                            console.log(`🔧 MULTI-DATA-FIX: Processing data part ${i + 1}:`, part.substring(0, 100));

                            // Skip heartbeat messages entirely to prevent buffer pollution
                            if (part.includes('"heartbeat": true') || part.includes('"type": "heartbeat"')) {
                                console.log('🔧 MULTI-DATA-FIX: Skipping heartbeat message');
                                continue;
                            }

                            // Process the individual data part using the same logic below
                            processSingleDataMessage(part);
                        }

                        // Skip the original processing since we handled all parts above
                        continue;
                    }

                    // Process single data message (original logic)
                    processSingleDataMessage(dataContent);
                }
            }
        };

        // Extract the single data message processing logic into a separate function
        const processSingleDataMessage = (data: string) => {
            // Declare at function scope so it's accessible in all try blocks
            let jsonData: any;
            let unwrappedData: any;
            if (data.trim() === '[DONE]') sawDone = true;

            try {
                // Skip heartbeat messages entirely
                if (data.includes('"heartbeat": true') || data.includes('"type": "heartbeat"')) {
                    return;
                }
                dataFramesSeen++;

                // Parse JSON first to check message type
                jsonData = JSON.parse(data);
                if (jsonData && jsonData.done === true && !jsonData.type) sawDone = true;
                streamEndReason = streamEndReasonOf(jsonData) ?? streamEndReason;

                // Unwrap tool_start and tool_result if they're wrapped
                unwrappedData = jsonData;
                if (jsonData.tool_start) {
                    unwrappedData = jsonData.tool_start;
                } else if (jsonData.type === 'processing' || jsonData.type === 'processing_state') {
                    // Handle processing/thinking events IMMEDIATELY before error detection
                    // These must not fall through to the generic error handler
                    if (jsonData.type === 'processing') {
                        const phase = jsonData.phase || 'processing';
                        const elapsed = jsonData.elapsed_seconds || 0;
                        if (typeof setProcessingState === 'function') {
                            setProcessingState('model_thinking');
                        }
                    } else {
                        const state = jsonData.state || 'idle';
                        if (typeof setProcessingState === 'function') {
                            setProcessingState(state);
                        }
                    }
                    return;
                } else if (jsonData.tool_result) {
                    unwrappedData = jsonData.tool_result;
                    unwrappedData.type = 'tool_display';
                }

                // CRITICAL FIX: Check for errors BEFORE any other processing
                // This ensures errors are never skipped due to other conditions
                if (jsonData.error || jsonData.error_type === 'authentication_error') {
                    // Don't skip error processing - continue to the error handling code below
                    // But mark that we detected an error early
                    (window as any)._errorDetectedInChunk = true;
                }

                // Check if this is a hunk status update
                if (jsonData.request_id && jsonData.details && jsonData.details.hunk_statuses) {
                    // Dispatch a custom event with the hunk status update
                    window.dispatchEvent(new CustomEvent('hunkStatusUpdate', {
                        detail: {
                            requestId: jsonData.request_id,
                            hunkStatuses: jsonData.details.hunk_statuses
                        }
                    }));
                }

                // Handle context sync notifications from backend
                // Only for the conversation on screen: the file selection is
                // per tab and is sent with every conversation's turns.  A
                // background conversation has the file on its own record.
                if (unwrappedData.type === 'context_sync' && isStreamingToCurrentConversation) {
                    console.log('📂 CONTEXT_SYNC:', unwrappedData);

                    const addedFiles = unwrappedData.added_files || [];

                    if (addedFiles.length > 0) {
                        // Update frontend context to match backend
                        // This is just UI state sync - backend already has the files
                        try {
                            // Dispatch event for FolderContext to handle
                            window.dispatchEvent(new CustomEvent('syncContextFromBackend', {
                                detail: {
                                    addedFiles,
                                    reason: unwrappedData.reason
                                }
                            }));

                            console.log(`✅ Context UI synced: added ${addedFiles.join(', ')}`);
                        } catch (error) {
                            console.error('Error syncing context:', error);
                        }
                    }
                }

                // Live UI sync for model-driven context-management tools.
                // When the model adds or removes a file via context_add_file /
                // context_remove_file, the chat record on the server is updated
                // immediately — but the file tree and ActiveContextBar still
                // show the user's view. Reuse the same syncContextFromBackend
                // event the diff-validation flow uses so the file tree picks
                // up the change without waiting for a chat reload.
                // Only for the conversation on screen, like the syncs above.
                // A background conversation's removal is kept on its own
                // record (_modelRemovedFiles) by the server.
                if (unwrappedData.type === 'tool_display'
                    && (unwrappedData.tool_name === 'context_add_file'
                        || unwrappedData.tool_name === 'context_remove_file')
                    && isStreamingToCurrentConversation) {
                    try {
                        // Tool result may arrive as an object or as a JSON
                        // string depending on which provider stringified it.
                        const raw = unwrappedData.result;
                        const result = typeof raw === 'string'
                            ? (() => { try { return JSON.parse(raw); } catch { return null; } })()
                            : raw;
                        if (result && result.success && result.path) {
                            const isAdd = unwrappedData.tool_name === 'context_add_file';
                            window.dispatchEvent(new CustomEvent('syncContextFromBackend', {
                                detail: {
                                    addedFiles: isAdd ? [result.path] : [],
                                    removedFiles: isAdd ? [] : [result.path],
                                    reason: 'model_context_management',
                                },
                            }));
                            console.log(`📂 MODEL_CONTEXT: ${isAdd ? 'added' : 'removed'} ${result.path}`);
                        }
                    } catch (e) {
                        console.warn('Failed to parse context-management tool result:', e);
                    }
                }

                // Model-driven sidebar organisation (folder_*, chat_move,
                // chat_rename, chat_fork).  The server record changed mid-turn;
                // ChatContext answers this event by pulling folders and chat
                // summaries now, instead of on the 30 s poll.  Without it the
                // post-turn save of the CURRENT conversation (_version=now)
                // could push its stale title/folder back over the change.
                if (unwrappedData.type === 'tool_display'
                    && /^(folder_(list|create|update|delete)|chat_(move|rename|fork|post|spawn))$/
                        .test(String(unwrappedData.tool_name || '').replace(/^mcp_/, ''))) {
                    const raw = unwrappedData.result;
                    const result = typeof raw === 'string'
                        ? (() => { try { return JSON.parse(raw); } catch { return null; } })()
                        : raw;
                    if (result && result.success) {
                        window.dispatchEvent(new CustomEvent('conversationOrganizedFromBackend', {
                            detail: { tool: unwrappedData.tool_name, result },
                        }));
                    }
                }

                // file_write auto-added a small file it wrote to this
                // conversation's context (app/utils/auto_context.py); show it
                // in the file tree. Large files are only tracked, not added.
                if (unwrappedData.type === 'tool_display'
                    && unwrappedData.tool_name === 'file_write'
                    && isStreamingToCurrentConversation) {
                    const raw = unwrappedData.result;
                    const result = typeof raw === 'string'
                        ? (() => { try { return JSON.parse(raw); } catch { return null; } })()
                        : raw;
                    const auto = result && result.auto_context;
                    if (auto && auto.tier === 'included' && auto.path) {
                        window.dispatchEvent(new CustomEvent('syncContextFromBackend', {
                            detail: { addedFiles: [auto.path], removedFiles: [], reason: 'auto_context_write' },
                        }));
                    }
                }

                // Live UI sync for model-staged / model-launched task cards.
                // task_card_stage creates a card + a staged binding, and
                // task_card_launch a run + a bound binding, server-side
                // mid-turn; useTaskBindings only re-fetches on this event,
                // so without it the tile would not appear until a reload.
                // task_card_write moves the card's staged tile to the
                // revising turn (app/utils/task_card_revision.py), which is
                // also a binding change.
                if (unwrappedData.type === 'tool_display'
                    && (unwrappedData.tool_name === 'task_card_stage'
                        || unwrappedData.tool_name === 'task_card_launch'
                        || unwrappedData.tool_name === 'task_card_write')) {
                    try {
                        const raw = unwrappedData.result;
                        const result = typeof raw === 'string'
                            ? (() => { try { return JSON.parse(raw); } catch { return null; } })()
                            : raw;
                        if (result && result.success && result.binding_id) {
                            window.dispatchEvent(new CustomEvent('task-binding-created'));
                        }
                        // Any tile already showing this card re-reads it.
                        if (result && result.success && result.card_id
                            && unwrappedData.tool_name === 'task_card_write') {
                            window.dispatchEvent(new CustomEvent('task-card-saved', {
                                detail: { cardId: result.card_id },
                            }));
                        }
                    } catch (e) {
                        console.warn(`Failed to parse ${unwrappedData.tool_name} result:`, e);
                    }
                }

                // The server refused one or more diffs and is asking the model
                // for a correction. Record which fences (by content hash) so
                // the renderer greys and disables exactly those, and tell the
                // reader why the stream paused. This event used to be logged
                // and discarded: the failed diff stayed appliable, the pause
                // was unexplained, and the correction's relationship to the
                // original was left to a heuristic that misses re-anchored or
                // merged hunks.
                if (unwrappedData.type === 'validation_retry') {
                    console.log('📝 validation_retry:', unwrappedData);
                    const rejected = Array.isArray(unwrappedData.rejected) ? unwrappedData.rejected : [];
                    currentContent += buildDiffRejectionNotice(rejected, unwrappedData.content);
                    flushStreamedContent();
                    return;
                }

                // Per-diff validation status (informational only - no rewind)
                if (unwrappedData.type === 'diff_validation_failed' ||
                    unwrappedData.type === 'diff_validation_status') {
                    console.log(`📝 ${unwrappedData.type}:`, unwrappedData);
                    return;
                }

                // Diff regeneration notifications are now just informational
                if (unwrappedData.type === 'diff_regeneration_requested') {
                    console.log('🔄 DIFF_REGENERATION:', unwrappedData);
                    // Context already enhanced by backend, just log it
                    if (unwrappedData.context_enhanced) {
                        console.log('📂 Backend enhanced context with:', unwrappedData.added_files);
                    }
                }

                // Filter internal tools using flag from backend
                if ((unwrappedData.type === 'tool_start' || unwrappedData.type === 'tool_display') &&
                    unwrappedData.is_internal === true) {
                    console.log('🔇 INTERNAL_TOOL: Skipping display for', unwrappedData.tool_name);
                    return; // Skip displaying this tool entirely
                }

                // CRITICAL: Check if this is tool-related content BEFORE doing any pattern detection
                const isToolContent = unwrappedData.type === 'tool_start' ||
                    unwrappedData.type === 'tool_display' ||
                    unwrappedData.type === 'tool_execution' ||
                    unwrappedData.tool_name ||
                    unwrappedData.tool_id;

                // Only check for diff patterns in non-tool content
                if (!isToolContent && !containsDiff && (
                    data.includes('```diff') || data.includes('diff --git') ||
                    data.match(/^@@ /) || data.match(/^\+\+\+ /) || data.match(/^--- /))) {
                    containsDiff = true;
                }
            } catch (e) {
                // JSON parse error, continue processing
            }


            // Check for partial response preservation warnings
            if (jsonData && jsonData.warning === 'partial_response_preserved') {
                console.warn('⚠️ PARTIAL RESPONSE PRESERVED:', jsonData.detail);
                console.log('Preserved content:', jsonData.partial_content);

                if (jsonData.partial_content && !currentContent.includes(jsonData.partial_content)) {
                    currentContent += jsonData.partial_content;
                    flushStreamedContent();
                }
            }

            // Check for errors using our new function - but be more careful
            // Skip error checking if the data looks like it contains tool execution results
            const containsCodeBlock = data.includes('```');
            const containsToolExecution = data.includes('tool_execution') || data.includes('⟩') || data.includes('⟨');

            // CRITICAL FIX: Check parsed JSON directly for error patterns
            // extractErrorFromSSE expects "data: " prefix which was already stripped
            let errorResponse: ErrorResponse | null = null;
            // An error frame the server wrote is handled whatever the stream
            // held before it (utils/streamErrorFrame.ts).
            if ((isServerErrorFrame(jsonData) || !(containsCodeBlock || containsDiff || containsToolExecution))
                && !errorAlreadyDisplayed) {
                if (jsonData && (jsonData.error || jsonData.error_type || jsonData.type === 'error')) {
                    const errorText = jsonData.error || jsonData.content || jsonData.detail || '';
                    if (jsonData.recovery) stashRecovery(conversationId, jsonData.recovery);
                    // A provider refusal carries its record.  The reasoning this
                    // turn streamed goes with it, unless a partial response is
                    // kept: then the reasoning stays where it is, in that message.
                    if (jsonData.refusal) {
                        stashRefusal(conversationId, jsonData.refusal,
                            visibleText(currentContent) ? undefined
                                : { turnId: thinkingTurnId, blocks: thinkingLocal.length });
                    }

                    if (jsonData.error_type === 'refusal') {
                        // Routed by type, ahead of the keyword checks below: the
                        // provider's explanation is free text and must not select
                        // the credentials or context-size banner by a word in it.
                        errorResponse = { error: 'refusal', detail: errorText, status_code: 200 };
                    } else if (authorizationErrorDetail(jsonData)) {
                        // A refused role, routed by type for the same reason.
                        errorResponse = {
                            error: 'authorization_error', detail: authorizationErrorDetail(jsonData)!, status_code: 403,
                        };
                    } else if (errorText.includes('ValidationException') && errorText.includes('Input is too long')) {
                        // ValidationException handling (context too large)
                        errorResponse = {
                            error: 'context_size_error',
                            detail: 'The selected content is too large for this model. Please reduce the number of files or use a model with a larger context window.',
                            status_code: 413
                        };
                    } else if (errorText.includes('ValidationException')) {
                        errorResponse = {
                            error: 'validation_error',
                            detail: errorText,
                            status_code: 400
                        };
                    } else if (
                        // Check error_type field
                        jsonData.error_type === 'authentication_error' ||
                        // Check if error field IS 'authentication_error'
                        jsonData.error === 'authentication_error' ||
                        // Check content/detail/retry_message for credential keywords
                        errorText.includes('credential') ||
                        errorText.includes('ExpiredToken') ||
                        errorText.includes('mwinit') ||
                        errorText.includes('AWS credentials') ||
                        // Also check retry_message specifically (server puts helpful message there)
                        (jsonData.retry_message && (
                            jsonData.retry_message.includes('credential') ||
                            jsonData.retry_message.includes('mwinit') ||
                            jsonData.retry_message.includes('expired')
                        ))
                    ) {
                        errorResponse = {
                            error: 'authentication_error',
                            detail: jsonData.retry_message || jsonData.content || errorText || 'Authentication failed. Please refresh your credentials.',
                            status_code: 401
                        };
                    } else {
                        // GENERIC FALLTHROUGH: Any error with meaningful text should be displayed
                        // This ensures unknown errors still show their message to the user
                        errorResponse = {
                            error: jsonData.error_type || 'unknown_error',
                            detail: errorText || jsonData.retry_message || 'An unknown error occurred',
                            status_code: jsonData.status_code || 500
                        };
                    }
                }
            }

            // NEW LOGIC: Distinguish between fatal and recoverable errors
            const hasSubstantialContent = currentContent.length > 1000;
            const isRecoverableError = errorResponse && (
                errorResponse.error === 'timeout' ||
                errorResponse.detail?.includes('timeout') ||
                errorResponse.detail?.includes('ReadTimeoutError') ||
                errorResponse.detail?.includes('Read timeout') ||
                (errorResponse.error === 'stream_error' && hasSubstantialContent)
            );

            if (errorResponse) {
                errorAlreadyDisplayed = true;  // Prevent duplicate error displays

                console.log('❌ ERROR DETECTED:', {
                    errorType: errorResponse.error,
                    contentLength: currentContent.length,
                    dataPreview: data.substring(0, 200),
                    conversationId: conversationId
                });

                // Handle recoverable errors after substantial content differently
                if (hasSubstantialContent && isRecoverableError) {
                    console.log('Recoverable error after substantial content - preserving and continuing:', {
                        contentLength: currentContent.length,
                        errorType: errorResponse.error,
                        errorDetail: errorResponse.detail
                    });

                    // Show warning but continue processing
                    showError(`Stream interrupted by ${errorResponse.error} after generating ${Math.round(currentContent.length / 1000)}KB of content. Content preserved.`, conversationId, addMessageToConversation, 'warning');
                    errorAlreadyDisplayed = true;
                }

                // CRITICAL: Always use the conversation_id from the original request
                // Don't let server errors override the target conversation
                const actualTargetId = conversationId; // Always use the original request's conversation ID

                console.log("Error routing debug:", {
                    originalConversationId: conversationId,
                    errorConversationId: errorResponse.conversation_id,
                    actualTargetId
                });

                const targetConversationId = actualTargetId;

                console.log("Current content when error detected:", currentContent.substring(0, 200) + "...");
                console.log("Current content length:", currentContent.length);
                console.log("Error detected in SSE data:", errorResponse);
                console.log("Error routing - local conversationId:", conversationId, "error conversation_id:", errorResponse.conversation_id, "target:", targetConversationId);

                // For throttling errors, include original request data for retry
                if (errorResponse.error === 'throttling_error' || errorResponse.error === 'throttling_error_exhausted') {
                    errorResponse.originalRequestData = {
                        messages, question, checkedItems, conversationId
                    };

                    // Dispatch custom event for throttling errors
                    document.dispatchEvent(new CustomEvent('throttlingError', {
                        detail: errorResponse
                    }));
                }

                // Check if the error data contains preserved content and dispatch it
                try {
                    const errorData = JSON.parse(data);

                    // CRITICAL: Extract and store successful tool results for retry
                    if (errorData.successful_tool_results && Array.isArray(errorData.successful_tool_results)) {
                        console.log('📦 THROTTLE_RECOVERY: Captured', errorData.successful_tool_results.length, 'successful tool results');

                        // Store in recovery data ref if provided
                        if (throttlingRecoveryDataRef) {
                            throttlingRecoveryDataRef.toolResults = errorData.successful_tool_results;
                            throttlingRecoveryDataRef.partialContent = currentContent;
                        }

                        // Also dispatch for other components that might need it
                        document.dispatchEvent(new CustomEvent('throttlingRecoveryData', {
                            detail: { conversationId, toolResults: errorData.successful_tool_results, partialContent: currentContent }
                        }));
                    }

                    // Include the current streamed content in the preserved data
                    if (currentContent && currentContent.trim()) {
                        errorData.existing_streamed_content = currentContent;
                        console.log('Including existing streamed content in preserved data:', currentContent.length, 'characters');
                    }

                    if (errorData.pre_streaming_work || errorData.preserved_content || errorData.successful_tool_results) {
                        console.log('Dispatching preserved content event from error data:', {
                            hasPreStreamingWork: !!errorData.pre_streaming_work,
                            hasPreservedContent: !!errorData.preserved_content,
                            hasSuccessfulTools: !!errorData.successful_tool_results
                        });

                        // Dispatch the preserved content event
                        document.dispatchEvent(new CustomEvent('preservedContent', {
                            // Bind the event to the originating request's conversation so
                            // the handler cannot route preserved content into whichever
                            // conversation happens to be displayed when the error lands.
                            detail: { ...errorData, conversation_id: conversationId }
                        }));
                    }
                } catch (e) {
                    console.debug('Could not parse error data for preserved content:', e);
                }

                // Show different message for partial responses vs complete failures
                const errorMessage = currentContent.length > 0
                    ? `${errorResponse.detail} (Partial response preserved - ${currentContent.length} characters)`
                    : errorResponse.detail || 'An error occurred';

                // For auth errors, preserve any partial content accumulated this
                // turn (streamed text + tool call transcript) as its own message
                // BEFORE the banner, so the turn's history isn't discarded when
                // credentials expire mid-tool-chain.  The marker comment lets the
                // retry handler strip this message before regenerating the turn.
                if (errorResponse.error === 'authentication_error' && currentContent && currentContent.trim()) {
                    const authPartialMessage: Message = {
                        role: 'assistant',
                        content: '<!-- ziya-auth-interrupted -->\n' + currentContent + '\n\n*[Interrupted by authentication error]*',
                        turnStatus: 'error',
                        _timestamp: Date.now()
                    };
                    addMessageToConversation(authPartialMessage, targetConversationId, targetConversationId !== conversationId);
                    console.log('Preserved partial turn content before auth banner:', currentContent.length, 'characters');
                }

                // A refusal: what streamed before the stop is kept ahead of the
                // card, as its own message (muted when it is the refused
                // response's own partial answer).  Reasoning markers alone are
                // not a partial response; the card shows the reasoning.
                const isRefusal = errorResponse.error === 'refusal' && hasRefusal(targetConversationId);
                if (isRefusal) {
                    const partial = refusalPartial(targetConversationId, currentContent);
                    if (partial) addMessageToConversation(partial, targetConversationId, targetConversationId !== conversationId);
                }

                showError(errorMessage, targetConversationId, addMessageToConversation, currentContent.length > 0 ? 'warning' : 'error', errorResponse.error);
                errorOccurred = true;

                // For auth errors, skip the generic "[Response interrupted]"
                // message below — the partial content was already preserved
                // above (with a strippable marker), and the auth banner is
                // self-contained with a retry button.
                if (errorResponse.error === 'authentication_error') {
                    setStreamedContentMap((prev: Map<string, string>) => {
                        const next = new Map(prev);
                        next.delete(targetConversationId);
                        return next;
                    });
                    return;
                }
                // Don't return here - let the stream finish naturally but prevent further content processing

                // If we have accumulated content, add it to the conversation before removing the stream
                if (!isRefusal && currentContent && currentContent.trim()) {
                    const partialMessage: Message = {
                        role: 'assistant',
                        content: currentContent + '\n\n[Response interrupted: ' + (errorResponse.detail || 'An error occurred') + ']',
                        turnStatus: 'error',
                        _timestamp: Date.now()
                    };
                    addMessageToConversation(partialMessage, targetConversationId, targetConversationId !== conversationId);
                    console.log('Preserved partial content as message:', currentContent.length, 'characters');
                }

                // Clean up streaming state
                setStreamedContentMap((prev: Map<string, string>) => {
                    const next = new Map(prev);
                    next.delete(targetConversationId);
                    return next;
                });
                return;  // Exit processSingleDataMessage, stream will continue to done marker
            }

            // Skip [DONE] marker
            if (data.trim() === '[DONE]') {
                return;
            }

            try {
                // Process the JSON object
                if (unwrappedData.heartbeat) {
                    return;
                }

                // Handle processing events (model is thinking/computing)
                if (unwrappedData.type === 'processing') {
                    const phase = unwrappedData.phase || 'processing';
                    const elapsed = unwrappedData.elapsed_seconds || 0;
                    if (typeof setProcessingState === 'function') {
                        setProcessingState('model_thinking');
                    }
                    // Don't treat as content — this is a keep-alive signal
                    return;
                }

                // Handle explicit processing state updates from backend
                if (unwrappedData.type === 'processing_state') {
                    const state = unwrappedData.state || 'idle';
                    if (typeof setProcessingState === 'function') {
                        setProcessingState(state);
                    }
                    return;
                }

                // Handle structured hallucination-recovery notice from backend.
                // Server-side detector emits this when it strips a fabricated
                // tool block from the stream and triggers a retry.  We render
                // it as a transient console warning + window event (so a future
                // banner component can subscribe) but DO NOT append it to
                // currentContent — the whole point of the structured event is
                // to keep the warning out of the persisted message and out of
                // conversation history fed back to the model.
                if (unwrappedData.type === 'hallucination_recovery') {
                    console.warn('🔄 HALLUCINATION_RECOVERY:', {
                        reason: unwrappedData.reason,
                        pattern: unwrappedData.pattern,
                        message: unwrappedData.message,
                    });
                    window.dispatchEvent(new CustomEvent('hallucinationRecovery', {
                        detail: {
                            conversationId,
                            reason: unwrappedData.reason,
                            message: unwrappedData.message,
                        }
                    }));
                    return;
                }

                // Reasoning arrives as its own chunk type and is kept OUT of
                // currentContent: only a positional marker enters the text,
                // with the content held in an ephemeral per-turn sidecar.
                // That preserves where the reasoning occurred relative to
                // tool calls -- a single per-conversation blob would hoist it
                // all above the answer -- while guaranteeing it can never be
                // resubmitted as context, because it never enters
                // message.content at all.
                if (unwrappedData.type === 'thinking') {
                    const reduction = applyThinkingEvent(thinkingLocal, {
                        content: unwrappedData.content,
                        done: unwrappedData.done,
                    });
                    thinkingLocal = reduction.blocks;
                    if (reduction.openedIndex !== null) {
                        // Marker emitted at the point the reasoning began.
                        currentContent +=
                            `\n\n${thinkingMarker(thinkingTurnId, reduction.openedIndex)}\n\n`;
                    }
                    if (setReasoningContentMap) {
                        const snapshot = thinkingLocal;
                        setReasoningContentMap(prev => {
                            const next = new Map(prev);
                            next.set(thinkingTurnId, snapshot);
                            return evictOldThinkingTurns(next);
                        });
                    }
                    // Flush so an in-progress block renders live rather than
                    // appearing only once its closing chunk arrives.
                    flushStreamedContent();
                    return;
                }

                // Handle done marker
                if (unwrappedData.done) {

                    console.log("Received done marker in JSON data");

                    // If error was already displayed, just end cleanly
                    if (errorAlreadyDisplayed) {
                        return;
                    }

                    // CRITICAL FIX: Check if there's an unhandled error in this chunk
                    // This handles edge cases where error and done arrive together
                    if ((jsonData.error || jsonData.error_type) && !errorAlreadyDisplayed) {
                        console.log('🚨 CRITICAL: Done marker received with error data in same chunk!', {
                            hasError: !!jsonData.error,
                            hasErrorType: !!jsonData.error_type,
                            errorType: jsonData.error_type,
                            errorPreview: jsonData.error?.substring(0, 100)
                        });

                        // Process the error before handling done
                        const combinedErrorResponse = {
                            error: jsonData.error_type || 'unknown_error',
                            detail: jsonData.error || jsonData.detail || 'An error occurred',
                            status_code: jsonData.status_code || 500
                        };

                        console.log('🚨 EMERGENCY_ERROR_DISPLAY: Showing error from done-marker chunk');
                        showError(combinedErrorResponse.detail, conversationId, addMessageToConversation, 'error');
                        errorOccurred = true;
                        errorAlreadyDisplayed = true;

                        // Clean up and stop processing
                        removeStreamingConversation(conversationId);
                        return;
                    }

                    // No error, just a normal done marker
                    return;
                }

                // Refusal-recovery ladder notices: the backend is retrying a
                // provider refusal with a reduced payload. Warning-level, not
                // content — must never enter the stored transcript.
                if (unwrappedData.type === 'refusal_recovery') {
                    showError(unwrappedData.message, conversationId,
                        addMessageToConversation, 'warning', unwrappedData.type);
                    return;
                }

                // A refused turn held for the recovery card
                // (design/context-overflow-recovery.md); never content.
                if (unwrappedData.type === 'context_recovery') {
                    applyRecoveryHoldEvent(conversationId, unwrappedData);
                    return;
                }

                // Turn held until its diffs are applied (design/await-diff-apply.md).
                // Out-of-band state for the awaiting-apply chip; never content.
                if (unwrappedData.type === 'diff_wait') {
                    applyDiffWaitEvent(conversationId, unwrappedData);
                    // The start of a hold is a message boundary: the response
                    // so far becomes a stored message and the live buffer is
                    // emptied, so the record reads as an ended turn while the
                    // connection stays open.
                    const boundary = holdBoundaryMessage(
                        unwrappedData, currentContent, committedHoldSegments, serverMessageId);
                    serverMessageId = serverMessageIdAfterHold(unwrappedData, boundary, serverMessageId);
                    if (boundary) {
                        // A finished message, as the server saves it
                        // (ServerTurnWriter._hold_boundary).
                        addMessageToConversation({ ...boundary, turnStatus: 'complete' }, conversationId, !isStreamingToCurrentConversation);
                        currentContent = '';
                        if (_streamFallbackId !== null) {
                            clearTimeout(_streamFallbackId);
                            _streamFallbackId = null;
                        }
                        setStreamedContentMap(prev => {
                            const next = new Map(prev);
                            next.set(conversationId, '');
                            return next;
                        });
                    }
                    return;
                }

                // Feedback delivery acknowledgment. MUST sit with the other type
                // dispatches, NOT inside the contentToAdd block below: this chunk
                // carries only a message field, so contentToAdd is empty and the
                // gate skipped the dispatch entirely — feedbackDelivered never
                // fired, so the composer never pruned its retained copy and
                // re-sent every delivered feedback as a fresh turn at turn end.
                if (unwrappedData.type === 'feedback_delivered') {
                    console.log('📝 FEEDBACK_DELIVERED:', unwrappedData.message);
                    document.dispatchEvent(new CustomEvent('feedbackDelivered', {
                        detail: {
                            message: unwrappedData.message,
                            conversationId,
                            // Absent from an older backend: the store then
                            // falls back to matching the text preview.
                            feedbackIds: unwrappedData.feedback_ids,
                            timestamp: Date.now()
                        }
                    }));
                    return;
                }

                // ✦ pickup (design/capabilities-hub.md, slice 5): the model
                // loaded an on-demand skill.  Out-of-band like
                // feedbackDelivered — the frame carries no content.
                if (unwrappedData.type === 'capability_used') {
                    if (typeof unwrappedData.key === 'string') {
                        markPickedUp(conversationId, unwrappedData.key);
                    }
                    return;
                }

                // 📎 references (design/conversation-references.md): the
                // server recorded this turn's pickups/citations on the chat
                // record; the context-bar line re-fetches on this event.
                if (unwrappedData.type === 'references_updated') {
                    announceReferencesChanged(unwrappedData.conversation_id || conversationId);
                    return;
                }

                // Consent runtime (design/consent-runtime.md step 3): a tool
                // call is parked on human approval.  Same out-of-band pattern
                // as feedbackDelivered — these frames carry no content, so
                // they must be dispatched here, not in the contentToAdd block.
                // ConsentPanel (mounted in StreamedContent) listens and answers
                // via POST /api/consent/{request_id}.
                if (unwrappedData.type === 'consent_opened' || unwrappedData.type === 'consent_answered') {
                    const evName = unwrappedData.type === 'consent_opened'
                        ? 'ziyaConsentOpened' : 'ziyaConsentAnswered';
                    document.dispatchEvent(new CustomEvent(evName, {
                        detail: { ...unwrappedData, conversation_id: unwrappedData.conversation_id ?? conversationId },
                    }));
                    return;
                }

                // Handle throttling status messages
                if (unwrappedData.type === 'throttling_status') {
                    showError(unwrappedData.message, conversationId, addMessageToConversation, 'warning', unwrappedData.type);
                    return;
                }

                // Handle throttling failure
                if (unwrappedData.type === 'throttling_failed') {
                    console.log('Throttling failed:', unwrappedData.message);
                    showError(unwrappedData.message + ' Please retry your request.', conversationId, addMessageToConversation, 'error', unwrappedData.type);
                    errorOccurred = true;
                    return;
                }

                // Handle throttling errors that occur between tool calls
                if (unwrappedData.type === 'throttling_error') {
                    console.log('🔄 THROTTLING_ERROR: Received throttling error chunk:', unwrappedData);

                    const safeRetryMessage = escapeHtml(unwrappedData.retry_message || unwrappedData.detail || '');
                    // Create an inline throttling notification after the last tool
                    const throttlingNotification = `\n\n---\n\n` +
                        `⚠️ **Rate Limit Reached**\n` +
                        `${safeRetryMessage}\n\n` +
                        `**Tools executed before throttling:** ${unwrappedData.tools_executed || 0}\n\n` +
                        `<div style="margin-top: 12px; padding: 12px; background-color: rgba(250, 173, 20, 0.1); border-left: 3px solid #faad14; border-radius: 4px;">` +
                        `<button class="throttle-retry-button" data-conversation-id="${conversationId}" data-throttle-wait="${unwrappedData.suggested_wait || 60}" style="padding: 8px 16px; background-color: #1890ff; color: white; border: none; border-radius: 4px; cursor: pointer; font-size: 14px; font-weight: 500; margin-right: 8px;">🔄 Retry Now</button>` +
                        `<span style="color: #666; font-size: 13px;">Recommended wait: ${unwrappedData.suggested_wait || 60}s</span>` +
                        `</div>`;

                    // Add the notification to the streamed content
                    currentContent += throttlingNotification;
                    flushStreamedContent();

                    // Mark that streaming has ended due to throttling
                    errorOccurred = false; // Not a fatal error - user can retry

                    // Don't return - let the stream complete naturally to save content

                    // Dispatch event to notify MarkdownRenderer to attach handlers
                    setTimeout(() => {
                        document.dispatchEvent(new CustomEvent('throttleButtonRendered', {
                            detail: { conversationId }
                        }));
                    }, 150);
                }

                // SIMPLIFIED CONTENT PROCESSING - Single path for all content
                let contentToAdd = '';

                // Check for rewind markers in accumulated content first
                // CRITICAL: Check if backend sent a specific marker ID to target
                if (jsonData.type === 'rewind' && jsonData.to_marker) {
                    const marker = `<!-- REWIND_MARKER: ${jsonData.to_marker}`;
                    console.log(`🔄 REWIND: Searching for specific marker: ${marker}`);

                    const markerIndex = currentContent.indexOf(marker);
                    if (markerIndex === -1) {
                        console.warn(`⚠️ REWIND: Marker not found: ${marker}`);
                        return;
                    }

                    const rewindMatch = currentContent.substring(markerIndex).match(/<!-- REWIND_MARKER: ([^\s]+)(?:\|FENCE:([`~])(\w*))? -->(?:<\/span>)?/);
                    if (rewindMatch) {
                        const markerLabel = rewindMatch[1]; // Could be line number or other ID
                        const fenceType = rewindMatch[2]; // '`' or '~' or undefined
                        const fenceLanguage = rewindMatch[3]; // language tag or undefined

                        console.log(`🔄 REWIND: Marker detected - ${markerLabel}, fence: ${fenceType ? fenceType.repeat(3) + fenceLanguage : 'none'}`);

                        /**
                         * Parse markdown structure to detect unclosed blocks
                         * This is more robust than counting fences because it:
                         * 1. Only counts fences at line start (not in code/strings)
                         * 2. Matches fence types (``` with ```, ~~~ with ~~~)
                         * 3. Respects fence length (`````` opens/closes with ``````, not ```)
                         */
                        const parseMarkdownState = (content: string): {
                            inCodeBlock: boolean;
                            codeFenceType?: string;
                            codeFenceLanguage?: string;
                        } => {
                            const lines = content.split('\n');
                            const codeBlockStack: Array<{ type: string; language: string }> = [];

                            for (const line of lines) {
                                const trimmed = line.trimStart();

                                // Only match fences at line start (after optional whitespace)
                                const fenceMatch = trimmed.match(/^(`{3,}|~{3,})(\w*)/);
                                if (fenceMatch) {
                                    const fenceChars = fenceMatch[1];
                                    const language = fenceMatch[2] || '';
                                    const fenceType = fenceChars[0]; // '`' or '~'

                                    // Check if this closes the current block
                                    if (codeBlockStack.length > 0 &&
                                        codeBlockStack[codeBlockStack.length - 1].type === fenceType &&
                                        fenceChars.length >= 3) {
                                        // Closing fence - must be same type and at least 3 chars
                                        codeBlockStack.pop();
                                    } else if (fenceChars.length >= 3) {
                                        // Opening fence
                                        codeBlockStack.push({ type: fenceType, language });
                                    }
                                }
                            }

                            return {
                                inCodeBlock: codeBlockStack.length > 0,
                                codeFenceType: codeBlockStack.length > 0 ? codeBlockStack[codeBlockStack.length - 1].type : undefined,
                                codeFenceLanguage: codeBlockStack.length > 0 ? codeBlockStack[codeBlockStack.length - 1].language : undefined
                            };
                        };

                        // Remove everything from the rewind marker onwards
                        const lines = currentContent.split('\n');
                        const lineIndex = lines.findIndex(line => line.includes(marker));
                        if (lineIndex >= 0) {
                            const beforeRewind = lines.slice(0, lineIndex).join('\n');

                            // Parse markdown state at the rewind point
                            const markdownState = parseMarkdownState(beforeRewind);

                            // If backend told us we're in a code block, trust that
                            // Otherwise, use our own analysis
                            const inCodeBlock = fenceType ? true : markdownState.inCodeBlock;
                            const needsFenceClosure = inCodeBlock && !fenceType; // We detected it but backend didn't tell us

                            if (inCodeBlock) {
                                console.log(`🔄 REWIND: At rewind point, we're inside a code block`, {
                                    backendFence: fenceType ? fenceType.repeat(3) + (fenceLanguage || '') : 'not specified',
                                    detectedFence: markdownState.codeFenceType?.repeat(3) + (markdownState.codeFenceLanguage || ''),
                                    willCloseFence: needsFenceClosure || !!fenceType
                                });

                                // Close the code block so the accumulated content is valid markdown
                                const fenceToUse = fenceType || markdownState.codeFenceType || '`';
                                currentContent = beforeRewind + '\n' + fenceToUse.repeat(3) + '\n';

                                // The continuation should re-open the fence
                                // If backend sent fence info, we know continuation will have raw code
                                // If we detected it ourselves, continuation might be malformed
                            } else {
                                currentContent = beforeRewind;
                            }
                            console.log(`🔄 REWIND: Reset content to before marker, length: ${currentContent.length}`);
                            flushStreamedContent();
                        }
                    }
                }

                // Check for rewind markers that indicate continuation splicing
                if (jsonData.content && jsonData.content.includes('<!-- REWIND_MARKER:')) {
                    const rewindMatch = jsonData.content.match(/<!-- REWIND_MARKER: (\d+)(?:\|FENCE:([`~])(\w*))? -->(?:<\/span>)?/);
                    if (rewindMatch) {
                        const rewindLine = parseInt(rewindMatch[1], 10);
                        const fenceType = rewindMatch[2];
                        const fenceLanguage = rewindMatch[3];

                        console.log(`🔄 REWIND: Detected marker at line ${rewindLine}`);

                        // Rewind to the specified line number
                        const lines = currentContent.split('\n');
                        currentContent = lines.slice(0, rewindLine).join('\n');

                        // If backend told us we're in a code block, close it
                        if (fenceType) {
                            console.log(`🔄 REWIND: Backend indicates we're in a code block, closing it`);
                            currentContent += '\n' + fenceType.repeat(3) + '\n';
                        }

                        // Strip the marker and "Block continues" text from this chunk's content
                        // but keep any actual content that comes after
                        jsonData.content = jsonData.content
                            .replace(/<span class="rewind-marker"[^>]*><!-- REWIND_MARKER: \d+ --><\/span>\n?/g, '')
                            .replace(/<span class="rewind-marker"[^>]*><!-- REWIND_MARKER: \d+\|FENCE:[`~]\w* --><\/span>\n?/g, '')
                            .replace(/<!-- REWIND_MARKER: \d+ -->(?:<\/span>)?\n?/g, '')
                            .replace(/\*\*🔄 Block continues\.\.\.\*\*\n?/, '');

                        // If backend told us we're continuing a code block, 
                        // prepend the opening fence to the continuation content
                        if (fenceType && jsonData.content && jsonData.content.trim()) {
                            const fence = fenceType.repeat(3) + (fenceLanguage || '');
                            console.log(`🔄 REWIND: Prepending fence to continuation: ${fence}`);

                            // Only add fence if the continuation doesn't already start with one
                            const startsWithFence = jsonData.content.trimStart().match(/^(`{3,}|~{3,})/);
                            if (!startsWithFence) {
                                jsonData.content = fence + '\n' + jsonData.content;
                            }
                        }

                        console.log(`🔄 REWIND: Rewound to line ${rewindLine}, stripped marker text`);
                        flushStreamedContent();

                        // Continue processing this chunk in case there's actual content after the marker
                    }

                    // Always strip any remaining REWIND_MARKER patterns from content
                    // regardless of whether the regex matched above (handles all formats)
                    if (jsonData.content && jsonData.content.includes('REWIND_MARKER')) {
                        jsonData.content = jsonData.content
                            .replace(/<!-- REWIND_MARKER:[\s\S]*?-->\n*/g, '')
                            .replace(/\*\*🔄 Response continues\.\.\.\*\*\n*/g, '')
                            .replace(/\*\*🔄 Block continues\.\.\.\*\*\n*/g, '');
                        console.log('🔄 REWIND: Stripped unrecognized REWIND_MARKER from content');
                    }
                }

                // Rewind to the explicit line boundary chosen by the backend.
                if (jsonData.type === 'continuation_rewind') {
                    const rewound = applyContinuationRewind(currentContent, jsonData);
                    if (rewound.applied) {
                        currentContent = rewound.content;
                        flushStreamedContent();
                    } else {
                        console.warn('⚠️ REWIND: Invalid continuation offset:', jsonData.rewind_line);
                    }
                    return;
                }
                // Handle continuation failure
                if (jsonData.type === 'continuation_failed') {
                    console.log('🔄 CONTINUATION_FAILED:', jsonData);
                    if (jsonData.incomplete && !currentContent.includes('<!-- ZIYA_CONTINUATION_INCOMPLETE -->')) {
                        currentContent += '\n<!-- ZIYA_CONTINUATION_INCOMPLETE -->';
                        flushStreamedContent();
                    }
                    const failureMessage = jsonData.can_retry
                        ? '⚠️ Response continuation was interrupted due to rate limiting. Click "Retry" to continue.'
                        : '❌ Response continuation failed. The response may be incomplete.';

                    showError(failureMessage, conversationId, addMessageToConversation, 'warning', jsonData.type);

                    // Add retry button or indicator if applicable
                    if (jsonData.can_retry) {
                        // Could add a retry mechanism here
                    }
                    return;
                }

                // Handle explicit hallucination signal from backend
                if (jsonData.type === 'hallucination_detected') {
                    console.warn('⚠️ HALLUCINATION_BACKEND: Server detected fake tool output:', jsonData.pattern);
                    // Backend handles retry — just strip contaminated content locally
                    const lastBreak = currentContent.lastIndexOf('\n\n');
                    if (lastBreak > 0) {
                        const tail = currentContent.substring(lastBreak);
                        if (/(\$ |ERROR:|SECURITY BLOCK|Allowed commands:|📋)/.test(tail)) {
                            currentContent = currentContent.substring(0, lastBreak).trimEnd();
                            flushStreamedContent();
                        }
                    }
                    return; // Backend will retry; stream continues
                }

                if (jsonData.content) {
                    // Handle any content field - this covers most cases
                    contentToAdd = jsonData.content;
                } else if (jsonData.text) {
                    // Handle legacy text field
                    contentToAdd = jsonData.text;
                }

                // ============================================================
                // HALLUCINATION FAILSAFE
                // Real tool results arrive as tool_result events, not as
                // streamed content chunks. If the model is generating text
                // that looks like tool output through the content stream,
                // it's hallucinating. Detect and abort immediately.
                // ============================================================
                if (contentToAdd) {
                    // Only check the new chunk, not the full accumulation.
                    // A match inside an open code fence is not acted on: an odd
                    // count of triple-backtick fences in the accumulated content
                    // means the model is writing code/diff content and may
                    // legitimately quote error strings.  The count reads the whole
                    // text, so it runs only once a pattern has matched the chunk.
                    // Run on every chunk, it copied the whole turn each time (V8
                    // flattens the appended string for the regex): with 30 turns
                    // streaming, hundreds of MB/s of garbage and a renderer death
                    // (flight report of 2026-12-06).
                    const insideCodeFence = (): boolean =>
                        (currentContent.match(/^`{3,4}/gm)?.length ?? 0) % 2 === 1;

                    {
                        // currentContent already contains <!-- TOOL_BLOCK_START: -->
                        // markers from our own tool_display handler; checking the
                        // full string false-positives after every tool execution.
                        // Strip inline code and fenced code blocks so the model can
                        // *discuss* sentinel formats without triggering the detector.
                        const candidateContent = contentToAdd
                            .replace(/```[\s\S]*?```/g, '')
                            .replace(/`[^`]+`/g, '');

                        // Patterns that should NEVER appear in the content stream.
                        // These formats are only produced by the frontend when
                        // processing real tool_result/tool_start SSE events.
                        const HALLUCINATION_PATTERNS = [
                            /`{3,4}tool:mcp_/,                 // Tool fence format (3 or 4 backtick)
                            /<TOOL_SENTINEL>/,                 // Sentinel markers
                            /<\/TOOL_SENTINEL>/,
                            /<!-- TOOL_BLOCK_START:/,           // Tool block HTML comments
                            /<!-- TOOL_MARKER:/,
                            /<!-- TOOL_BLOCK_END:/,
                            /<name>mcp_[a-zA-Z]/,              // XML tool call format
                            /<n>mcp_[a-zA-Z]/,
                            /<arguments>\s*\{/,                 // Argument blocks
                            /SECURITY BLOCK:[\s\S]{0,200}not allowed/,  // Hallucinated shell security output
                        ];

                        // Marker pattern sources whose presence (even orphaned)
                        // corrupts markdown rendering — these MUST be excised
                        // regardless of trailing content.  Identified by a
                        // substring of the pattern source; avoids constructing
                        // a regex over matchedPattern.source which trips the
                        // JS/TS validator on angle-bracketed content.
                        const MARKER_SOURCES = [
                            'TOOL_BLOCK_START', 'TOOL_BLOCK_END', 'TOOL_MARKER',
                            'TOOL_SENTINEL', 'tool:mcp_', 'mcp_[a-zA-Z]',
                            'arguments',
                        ];
                        // Overlap window: carry the last 60 chars of the
                        // accumulated stream into the candidate so a marker
                        // split across two chunks (e.g. "<!-- TOOL_BL" then
                        // "OCK_START:") is still detected.  Fences in the
                        // overlap are stripped the same way as the chunk.
                        const overlapRaw = streamTail.of(currentContent);
                        const overlap = overlapRaw
                            .replace(/```[\s\S]*?```/g, '')
                            .replace(/`[^`]+`/g, '');
                        // The overlap holds OUR OWN markers, emitted by the
                        // tool_display handler below -- so a naive scan of it
                        // reports the frontend's legitimate output as a model
                        // fabrication, then trims from `currentContent.search()`
                        // (the FIRST such marker in the whole message) and drops
                        // the chunk.  The result is a silently vanished tool
                        // block welded to the following sentence with no space
                        // and no trace, because HTML comments render invisibly.
                        // It fires only on the hierarchicalResults path (search
                        // -style tools): the plain path emits a ```` fence whose
                        // markers the fence-strip above removes first.
                        //
                        // Concatenating candidate + overlap was also backwards
                        // for the split-marker case it exists to catch: the tail
                        // of the stream precedes the new chunk, so "<!-- TOOL_BL"
                        // + "OCK_START:" only reassembles in overlap-first order.
                        //
                        // Scan overlap-then-candidate and accept a match only
                        // when it EXTENDS INTO the new chunk.  A complete marker
                        // already in currentContent lies wholly inside the
                        // overlap and is ignored; a split marker, or one the
                        // model fabricated in this chunk, still matches.
                        const scanText = overlap + candidateContent;
                        const matchedPattern = HALLUCINATION_PATTERNS.find(p => {
                            const m = scanText.match(p);
                            return m != null
                                && m.index !== undefined
                                && m.index + m[0].length > overlap.length;
                        });

                        if (matchedPattern && !insideCodeFence()) {
                            if (!hallucinationDetected) {
                                console.warn('⚠️ HALLUCINATION FAILSAFE: Detected fake tool output in content stream', {
                                    pattern: matchedPattern.toString(),
                                    chunkPreview: contentToAdd.substring(0, 200),
                                });
                            }
                            // Log once per message; clean up on EVERY occurrence.
                            // Gating the cleanup on this flag meant a second
                            // fabrication in the same response was dropped from
                            // the stream but its committed remnant was left in
                            // place, which is the orphan-comment state the
                            // cleanup exists to prevent.
                            hallucinationDetected = true;
                            {
                                // Strip contaminated content but DON'T abort —
                                // backend handles retry.  Two trim strategies:
                                //
                                //   1. Marker patterns (TOOL_BLOCK_START/END,
                                //      TOOL_MARKER, TOOL_SENTINEL, tool:mcp_,
                                //      <name>mcp_, <n>mcp_, <arguments>) —
                                //      remove only the part of the marker that
                                //      STRADDLES the chunk boundary (see below).
                                //
                                //   2. Shell-output fabrications ($ ..., ERROR:,
                                //      SECURITY BLOCK, Allowed commands:, 📋)
                                //      — trim back to the last paragraph break
                                //      iff the tail matches those cues.  Kept
                                //      as-is: such a fabrication can be committed
                                //      across several chunks before its pattern
                                //      completes, so the paragraph-break trim is
                                //      the only thing that removes the earlier
                                //      lines (e.g. a preceding "$ rm -rf ...").
                                const patSrc = matchedPattern.source;
                                const isMarkerPattern = MARKER_SOURCES.some(
                                    m => patSrc.indexOf(m) >= 0
                                );
                                if (isMarkerPattern) {
                                    // The contaminated chunk is dropped below and
                                    // never appended, so the ONLY contamination in
                                    // currentContent is a partial marker straddling
                                    // the boundary.  ``search(matchedPattern)`` was
                                    // wrong in both directions: for a fabrication
                                    // contained wholly in this chunk it found the
                                    // FIRST *legitimate* marker in the message and
                                    // deleted from there, destroying every real tool
                                    // block and all prose after it; for a split
                                    // marker it returned -1 and no-opped, leaving the
                                    // dangling "<!-- TOOL_BL" fragment that turns
                                    // marked.js into "everything after this is an
                                    // HTML comment".
                                    //
                                    // ``endsWith`` is load-bearing: the overlap is
                                    // fence-stripped, so its indices can be shifted
                                    // relative to currentContent.  If it fails we
                                    // leave content alone — dropping the chunk is
                                    // already the primary defence, and deleting the
                                    // wrong prose is worse than leaving a fragment.
                                    const scanMatch = scanText.match(matchedPattern);
                                    if (scanMatch && scanMatch.index !== undefined
                                            && scanMatch.index < overlap.length) {
                                        const straddled = scanMatch[0].slice(
                                            0, overlap.length - scanMatch.index,
                                        );
                                        if (straddled && currentContent.endsWith(straddled)) {
                                            currentContent = currentContent.substring(
                                                0, currentContent.length - straddled.length,
                                            );
                                        }
                                    }
                                } else {
                                    const lastBreak = currentContent.lastIndexOf('\n\n');
                                    if (lastBreak > 0) {
                                        const tail = currentContent.substring(lastBreak);
                                        if (/(\$ |ERROR:|SECURITY BLOCK|Allowed commands:|📋)/.test(tail)) {
                                            currentContent = currentContent.substring(0, lastBreak).trimEnd();
                                        }
                                    }
                                }
                            }

                            // Silently drop contaminated chunks (first and subsequent)
                            flushStreamedContent();
                            return; // Backend will handle retry
                        }
                    } // end of the failsafe scan

                    // No hallucination detected — safe to add content
                    // (the tail is brought up to date first, then advanced by
                    // the chunk alone).
                    streamTail.of(currentContent);
                    currentContent += contentToAdd;
                    streamTail.appended(currentContent, contentToAdd);

                    // Reset processing state when actual text content arrives.
                    // This clears 'awaiting_model_response', 'processing_tools',
                    // and 'model_thinking' so the LoadingIndicator hides once
                    // the model is actively streaming text to the user.
                    if (typeof setProcessingState === 'function') {
                        setProcessingState('idle');
                    }

                    flushStreamedContent();
                }

                // Handle feedback readiness - consolidated handling
                if (unwrappedData.type === 'feedback_ready' || jsonData.type === 'feedback_ready') {
                    const feedbackData = unwrappedData.type === 'feedback_ready' ? unwrappedData : jsonData;
                    console.log('🔄 FEEDBACK: Tool ready for feedback:', feedbackData.tool_name, 'ID:', feedbackData.tool_id);

                    // Dispatch event to enable feedback UI
                    document.dispatchEvent(new CustomEvent('feedbackReady', {
                        detail: {
                            toolId: feedbackData.tool_id,
                            toolName: feedbackData.tool_name,
                            conversationId
                        }
                    }));
                    console.log('🔄 FEEDBACK: Dispatched feedbackReady event');
                }

                // Handle MCP tool display events
                if (unwrappedData.type === 'tool_display') {


                    // Check for MCP tool errors in the result.
                    // 'Content truncated' is NOT an error — it's the fetch/read
                    // pagination sentinel ("call again with start_index"). Only a
                    // genuine non-zero exit status is a recoverable error worth
                    // surfacing as a warning; truncation is normal paging and logs
                    // at debug level so it doesn't appear as an error in the console.
                    if (unwrappedData.result && typeof unwrappedData.result === 'string') {
                        if (unwrappedData.result.includes('returned non-zero exit status')) {
                            // Handle as recoverable tool error
                            console.warn('🔧 MCP tool error detected:', unwrappedData.result);
                            // Could show a warning or suggest retry
                        } else if (unwrappedData.result.includes('Content truncated')) {
                            console.debug('📄 Tool result truncated (normal pagination)');
                        }
                    }

                    // Check for specialized tool handlers first
                    const contentRef = { value: currentContent };
                    const context: ToolEventContext = {
                        conversationId,
                        currentContent: contentRef,
                        setStreamedContentMap,
                        toolInputsMap
                    };

                    if (handleToolDisplay(unwrappedData.tool_name, unwrappedData, context)) {
                        currentContent = contentRef.value;
                        return; // Handler processed the event, return from function
                    }

                    // The tool block is built by the same function the saved-message
                    // renderer uses (utils/renderToolPart.ts), so a turn renders identically
                    // live and after reload.  Only the placeholder splice below is live-only.
                    const rendered = renderToolPart(
                        toolPartFromEvent(unwrappedData, toolInputsMap), currentContent);
                    const toolName = rendered.toolName;
                    const displayHeader = rendered.displayHeader;
                    const isShellCommandTool = rendered.isShellCommandTool;
                    const storedHeader = toolInputsMap.get(`${unwrappedData.tool_id}_header`);
                    const toolResultDisplay = rendered.display;

                    // STRATEGY 1: Use tool_id marker (most reliable)
                    const toolMarker = `<!-- TOOL_MARKER:${unwrappedData.tool_id} -->`;
                    let markerIndex = currentContent.indexOf(toolMarker);
                    if (markerIndex === -1) {
                        console.error('MARKER NOT FOUND', {
                            toolId: unwrappedData.tool_id,
                            toolName: unwrappedData.tool_name,
                            contentIncludes: currentContent.includes('TOOL_MARKER')
                        });
                    }

                    if (markerIndex !== -1) {
                        // Found the marker! Now find the end of the tool block

                        if (isShellCommandTool) {
                            // For shell commands using tool: lang format, find the closing fence
                            // Pattern: TOOL_MARKER\nMarker = currentContent.substring(markerIndex);
                            const afterMarker = currentContent.substring(markerIndex);

                            // Find the closing fence (4 backticks followed by newline or end)
                            const closingFenceMatch = afterMarker.match(/\n````\n/);

                            if (closingFenceMatch && closingFenceMatch.index !== undefined) {
                                const blockEndIndex = markerIndex + closingFenceMatch.index + closingFenceMatch[0].length;

                                // Calculate end position (after the end marker and any trailing newlines)
                                let endIndex = blockEndIndex;
                                // Skip trailing newlines
                                while (endIndex < currentContent.length && currentContent[endIndex] === '\n') {
                                    endIndex++;
                                }

                                // Replace from marker through closing fence (inclusive)
                                currentContent = currentContent.substring(0, markerIndex) +
                                    toolResultDisplay +
                                    currentContent.substring(endIndex);
                            } else {
                                // Couldn't find closing fence, append instead
                                currentContent += toolResultDisplay;
                            }
                        } else {
                            // For other tools, look for TOOL_BLOCK_END
                            const afterMarker = currentContent.substring(markerIndex);

                            // Find the closing fence (4 backticks followed by newline or end)
                            const closingFenceMatch = afterMarker.match(/\n````\n/);

                            if (closingFenceMatch && closingFenceMatch.index !== undefined) {
                                const blockEndIndex = markerIndex + closingFenceMatch.index + closingFenceMatch[0].length;

                                let endIndex = blockEndIndex;
                                while (endIndex < currentContent.length && currentContent[endIndex] === '\n') {
                                    endIndex++;
                                }

                                currentContent = currentContent.substring(0, markerIndex) +
                                    toolResultDisplay +
                                    currentContent.substring(endIndex);
                            } else {
                                currentContent += toolResultDisplay;
                            }
                        }
                    } else {
                        // FALLBACK: Try pattern matching strategies (for backward compatibility)

                        let lastStartIndex = -1;

                        // Strategy 2: Try exact match with current displayHeader (flexible backticks)
                        if (isShellCommandTool) {
                            // Use regex to match 3 or 4 backticks
                            const escapedToolName = toolName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
                            const escapedHeader = displayHeader.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
                            const pattern = new RegExp(`\`{3,4}tool:${escapedToolName}\\|${escapedHeader}`, 'g');
                            const matches = [...currentContent.matchAll(pattern)];
                            if (matches.length > 0) {
                                lastStartIndex = matches[matches.length - 1].index!;
                            }
                        } else {
                            const exactPattern = `<!-- TOOL_BLOCK_START:${toolName}|${displayHeader} -->`;
                            lastStartIndex = currentContent.lastIndexOf(exactPattern);
                        }

                        // Strategy 3: Try stored header
                        if (lastStartIndex === -1 && storedHeader && storedHeader !== displayHeader) {
                            if (isShellCommandTool) {
                                const escapedToolName = toolName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
                                const escapedStoredHeader = storedHeader.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
                                const pattern = new RegExp(`\`{3,4}tool:${escapedToolName}\\|${escapedStoredHeader}`, 'g');
                                const matches = [...currentContent.matchAll(pattern)];
                                if (matches.length > 0) {
                                    lastStartIndex = matches[matches.length - 1].index!;
                                }
                            } else {
                                const storedHeaderPattern = `<!-- TOOL_BLOCK_START:${toolName}|${storedHeader} -->`;
                                lastStartIndex = currentContent.lastIndexOf(storedHeaderPattern);
                            }
                        }

                        // Strategy 4: Last resort - match just tool name
                        if (lastStartIndex === -1) {
                            if (isShellCommandTool) {
                                const escapedToolName = toolName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
                                const pattern = new RegExp(`\`{3,4}tool:${escapedToolName}\\|`, 'g');
                                const matches = [...currentContent.matchAll(pattern)];
                                if (matches.length > 0) {
                                    lastStartIndex = matches[matches.length - 1].index!;
                                }
                            } else {
                                const toolNameOnlyPattern = `<!-- TOOL_BLOCK_START:${toolName}|`;
                                lastStartIndex = currentContent.lastIndexOf(toolNameOnlyPattern);
                            }
                        }

                        if (lastStartIndex !== -1) {
                            // Find block end with flexible backtick matching for shell commands
                            let blockEndMarker: string;
                            let endOffset: number;

                            if (isShellCommandTool) {
                                // Search for 3 or 4 backticks after the start
                                const afterStart = currentContent.substring(lastStartIndex);
                                const backtickMatch = afterStart.match(/\n(`{3,4})\n/);
                                if (backtickMatch) {
                                    blockEndMarker = backtickMatch[0];
                                    endOffset = backtickMatch[0].length;
                                    const blockEndIndex = lastStartIndex + afterStart.indexOf(backtickMatch[0]);
                                    const replaceStart = lastStartIndex > 0 && currentContent[lastStartIndex - 1] === '\n' ? lastStartIndex - 1 : lastStartIndex;
                                    currentContent = currentContent.substring(0, replaceStart) + toolResultDisplay + currentContent.substring(blockEndIndex + endOffset);
                                } else {
                                    currentContent += toolResultDisplay;
                                }
                            } else {
                                // Block end marker includes tool_id, so we need to search for it with tool_id
                                blockEndMarker = `<!-- TOOL_BLOCK_END:${toolName}|${unwrappedData.tool_id} -->`;
                                const blockEndIndex = currentContent.indexOf(blockEndMarker, lastStartIndex);
                                if (blockEndIndex !== -1) {
                                    endOffset = blockEndMarker.length + 2;
                                    const replaceStart = lastStartIndex > 0 && currentContent[lastStartIndex - 1] === '\n' ? lastStartIndex - 1 : lastStartIndex;
                                    currentContent = currentContent.substring(0, replaceStart) + toolResultDisplay + currentContent.substring(blockEndIndex + endOffset);
                                } else {
                                    currentContent += toolResultDisplay;
                                }
                            }
                        } else {
                            currentContent += toolResultDisplay;
                        }
                    }

                    flushStreamedContent();
                } else if (unwrappedData.type === 'tool_group_end') {
                    // A parallel group finished: close its container with the
                    // wall-vs-serial timing (utils/toolGroupDisplay.ts).  Every
                    // member's result has already been written above this point.
                    currentContent = appendGroupEnd(currentContent, unwrappedData);
                    flushStreamedContent();
                } else if (unwrappedData.type === 'tool_start') {
                    // The first member of a parallel group to arrive opens its
                    // container -- before the specialized handlers below, which
                    // return early, so their blocks land inside it too.  Members
                    // run concurrently, so this is not necessarily index 0.
                    const batchTag = unwrappedData.batch_group;
                    if (opensGroup(batchTag, openedToolGroups)) {
                        currentContent += groupStartDisplay(batchTag);
                    }

                    if (typeof setProcessingState === 'function') {
                        setProcessingState('processing_tools');
                    }

                    // Check for specialized tool handlers first
                    const contentRef = { value: currentContent };
                    const context: ToolEventContext = {
                        conversationId,
                        currentContent: contentRef,
                        setStreamedContentMap,
                        toolInputsMap
                    };

                    if (handleToolStart(unwrappedData.tool_name, unwrappedData, context)) {
                        currentContent = contentRef.value;

                        // CRITICAL: Update the streamed content map so UI reflects the change
                        flushStreamedContent();

                        // Store tool input for later use in tool_display
                        if (unwrappedData.args && unwrappedData.tool_id) {
                            toolInputsMap.set(unwrappedData.tool_id, unwrappedData.args);
                        }
                        if (unwrappedData.input && unwrappedData.tool_id) {
                            toolInputsMap.set(unwrappedData.tool_id, unwrappedData.input);
                        }
                        return; // Handler processed the event, return from function
                    }

                    // Store tool input for later use in tool_display
                    if (unwrappedData.args && unwrappedData.tool_id) {
                        toolInputsMap.set(unwrappedData.tool_id, unwrappedData.args);
                    }
                    if (unwrappedData.input && unwrappedData.tool_id) {
                        toolInputsMap.set(unwrappedData.tool_id, unwrappedData.input);
                    }

                    // Store display_header for matching in tool_result
                    if (unwrappedData.display_header && unwrappedData.tool_id) {
                        toolInputsMap.set(`${unwrappedData.tool_id}_header`, unwrappedData.display_header);
                    }

                    let toolName = unwrappedData.tool_name;
                    if (!toolName.startsWith('mcp_')) {
                        toolName = `mcp_${toolName}`;
                    }
                    toolName = toolName.replace(/^mcp_mcp_/, 'mcp_');

                    const actualToolName = toolName.replace('mcp_', '');

                    // Enhance display header with search parameters using generic utility
                    const baseHeader = unwrappedData.display_header || toolName.replace('mcp_', '').replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase());
                    const inputArgs = unwrappedData.args || unwrappedData.input || {};
                    let displayHeader = enhanceToolDisplayHeader(toolName, baseHeader, inputArgs);

                    // Sanitize displayHeader to ensure it never contains newlines (breaks HTML comments)
                    // This is critical for commands with \n in their arguments
                    displayHeader = displayHeader
                        .replace(/\n/g, ' ') // Replace newlines with spaces
                        .replace(/\s+/g, ' ') // Collapse multiple spaces
                        // Backticks break the ````tool:…|<header>|syntax fence info string
                        // (CommonMark forbids a backtick in an info string), inverting fence
                        // state so trailing prose is absorbed into the tool block.
                        .replace(/`/g, "'")
                        .trim();

                    // Parallel-batch member (utils/toolGroupDisplay.ts): the ⫽
                    // mark; its container was opened at the top of this branch.
                    displayHeader = memberHeader(displayHeader, batchTag);

                    // Store the enhanced header for later matching in tool_display
                    if (unwrappedData.tool_id) {
                        toolInputsMap.set(`${unwrappedData.tool_id}_header`, displayHeader);
                    }

                    // Generate tool start display
                    let toolStartDisplay: string;

                    const fence = '`'.repeat(4);
                    // Backend sends 'syntax' hint for Prism highlighting
                    const syntax = unwrappedData.syntax || 'text';

                    if (actualToolName === 'run_shell_command' && inputArgs.command) {
                        // Shell commands: include the command line in the loading display
                        inputArgs.command = stripRedundantCdForDisplay(inputArgs.command);
                        toolStartDisplay = `\n\n<!-- TOOL_MARKER:${unwrappedData.tool_id} -->\n${fence}tool:${toolName}|${displayHeader}|${syntax}\n$ ${inputArgs.command}\n⏳ Running...\n${fence}\n\n`;
                    } else {
                        // Add TOOL_MARKER for all tools so tool_display can find and replace reliably
                        toolStartDisplay = `\n\n<!-- TOOL_MARKER:${unwrappedData.tool_id} -->\n${fence}tool:${toolName}|${displayHeader}|${syntax}\n⏳ Running...\n${fence}\n\n`;
                    }

                    // job_wait / shadow_wait: the placeholder also says when the
                    // call began, for the header's elapsed timer
                    // (utils/toolWaitTimer.ts).  started_at is the server's clock.
                    if (isWaitTool(toolName)) {
                        toolStartDisplay = toolStartDisplay.replace(
                            RUNNING_SENTINEL, runningBody(toolName, unwrappedData.started_at));
                    }
                    currentContent += toolStartDisplay;
                    flushStreamedContent();
                }

                // Process operations if present
                const ops = jsonData.ops || [];
                for (const op of ops) {
                    if (op.op === 'add' && op.path === '/processing_state' && typeof setProcessingState === 'function') {
                        // Handle processing state updates
                        const stateValue = op.value;
                        if (stateValue === 'awaiting_model_response') {
                            setProcessingState('processing_tools');
                        }
                        // Note: State will auto-reset to 'idle' when removeStreamingConversation is called
                        // No return needed here, continue to next op
                    }
                    // A '/reasoning_content/-' op handler lived here.  Removed as
                    // dead code: no backend ever emitted that op (grepped the whole
                    // of app/ for it), so this branch never ran and the sidecar it
                    // fed was never populated.  Reasoning now arrives as a discrete
                    // 'thinking' chunk handled far earlier in this function.
                    if (op.op === 'add' && op.path.endsWith('/streamed_output_str/-')) {
                        let newContent = op.value || '';
                        if (!newContent) return;

                        // Handle new Bedrock format with content= wrapper
                        if (typeof newContent === 'string' && newContent.includes('content=')) {
                            let extractedContent = '';

                            // Find where content= starts and determine quote type
                            const contentMatch = newContent.match(/content=(['"])/);
                            if (contentMatch) {
                                const quoteChar = contentMatch[1];
                                const startPos = newContent.indexOf('content=') + 8 + 1; // +8 for 'content=', +1 for opening quote
                                const restOfString = newContent.substring(startPos);

                                // Find the closing quote by looking for: quote + whitespace + (additional_kwargs | response_metadata | end)
                                // Use a more careful approach that handles nested quotes
                                const escapedQuote = quoteChar === '"' ? '\\"' : "\\'";
                                const endPattern = new RegExp(`${quoteChar}\\s*(?:additional_kwargs=|response_metadata=|$)`);
                                const endMatch = restOfString.search(endPattern);

                                if (endMatch !== -1) {
                                    extractedContent = restOfString.substring(0, endMatch);
                                } else {
                                    // Fallback: find last occurrence of quote char
                                    const lastQuotePos = restOfString.lastIndexOf(quoteChar);
                                    extractedContent = lastQuotePos > 0
                                        ? restOfString.substring(0, lastQuotePos)
                                        : restOfString;
                                }
                            } else {
                                // No content= wrapper found, use as-is
                                extractedContent = newContent;
                            }

                            // Unescape common escape sequences
                            // Don't unescape backslashes inside math blocks as \\ is meaningful in LaTeX
                            // CRITICAL: Don't unescape \n inside mermaid/code blocks
                            const isMermaidBlock = extractedContent.includes('```mermaid') ||
                                extractedContent.includes('graph ') ||
                                extractedContent.includes('flowchart ');

                            const mathBlockRegex = /(\$\$[\s\S]*?\$\$|\$[^$\n]+?\$)/g;
                            const parts = extractedContent.split(mathBlockRegex);

                            newContent = parts.map((part, index) => {
                                // Odd indices are math blocks (captured by regex), even indices are regular text
                                const isMathBlock = index % 2 === 1;

                                if (isMathBlock) {
                                    // In math blocks, only unescape quotes, not backslashes
                                    return part
                                        .replace(/\\'/g, "'")
                                        .replace(/\\"/g, '"');
                                } else {
                                    // In regular text, unescape everything EXCEPT \n in mermaid blocks
                                    let processed = part
                                        .replace(/\\'/g, "'")
                                        .replace(/\\"/g, '"')
                                        .replace(/\\t/g, '\t')
                                        .replace(/\\r/g, '\r')
                                        .replace(/\\\\/g, '\\');

                                    // Only unescape \n if NOT in a mermaid block
                                    if (!isMermaidBlock) {
                                        processed = processed.replace(/\\n/g, '\n');
                                    }

                                    return processed;
                                }
                            }).join('');
                        }

                        currentContent += newContent;
                        const contentSnapshot = currentContent;
                        flushStreamedContent();
                    } else if (op.op === 'add' && op.path.includes('/streamed_output/-')) {
                        // Check for error in messages array - but be careful not to match code examples
                        if (op.value && op.value.messages && Array.isArray(op.value.messages)) {
                            for (const msg of op.value.messages) {
                                if (msg.content && typeof msg.content === 'string') {
                                    // Check if this message contains diff syntax and set the flag
                                    if (!containsDiff && (
                                        msg.content.includes('```diff') || msg.content.includes('diff --git') ||
                                        msg.content.match(/^@@ /m) || msg.content.match(/^\+\+\+ /m) || msg.content.match(/^--- /m))) {
                                        containsDiff = true;
                                    }

                                    // Skip error checking if the message contains tool execution results
                                    const containsCodeBlock = msg.content.includes('```');
                                    const containsToolExecution = msg.content.includes('tool_execution') || msg.content.includes('⟩') || msg.content.includes('⟨');
                                    const errorResponse = (containsCodeBlock || containsDiff || containsToolExecution) ? null : extractErrorFromSSE(msg.content);

                                    if (errorResponse) {
                                        console.log("Error detected in message content:", errorResponse);
                                        const isPartialResponse = currentContent.length > 0;
                                        const errorMessage = isPartialResponse
                                            ? `${errorResponse.detail || 'An error occurred'} (Partial response preserved - ${currentContent.length} characters)`
                                            : errorResponse.detail || 'An error occurred';

                                        showError(errorMessage, conversationId, addMessageToConversation, isPartialResponse ? 'warning' : 'error', errorResponse.error);
                                        errorOccurred = true;

                                        // Preserve partial content before removing stream
                                        if (currentContent && currentContent.trim()) {
                                            const partialMessage: Message = {
                                                role: 'assistant',
                                                content: currentContent + '\n\n[Response interrupted: ' + (errorResponse.detail || 'An error occurred') + ']',
                                                turnStatus: 'error',
                                                _timestamp: Date.now()
                                            };
                                            addMessageToConversation(partialMessage, conversationId, !isStreamingToCurrentConversation);
                                        }

                                        // Clean up
                                        setIsStreaming(false);
                                        setStreamedContentMap((prev: Map<string, string>) => {
                                            const next = new Map(prev);
                                            next.delete(conversationId);
                                            return next;
                                        });
                                        break;
                                    }
                                }
                            }
                        }
                    }
                }
            } catch (error) {
                const e = error as Error;
                console.error('Error parsing JSON chunk:', { error: e, rawData: data });
                console.error('Error parsing JSON:', e);

                // FALLBACK: Try simple JSON.parse for basic content chunks
                try {
                    const simpleJson = JSON.parse(data);
                    console.log('Fallback JSON parse succeeded:', simpleJson);

                    // Handle simple content objects
                    if (simpleJson.content) {
                        console.log('Processing fallback content:', simpleJson.content);
                        currentContent += simpleJson.content;
                        flushStreamedContent();
                    }
                } catch (fallbackError) {
                    console.warn('Fallback JSON parse also failed:', fallbackError);
                    console.warn('Lost content chunk:', data);
                }
            }
        };

        const readStream = async () => {
            // Metrics collection for debugging
            const metrics = {
                chunks_received: 0,
                bytes_received: 0,
                chunk_sizes: [] as number[],
                start_time: Date.now()
            };

            // Create a one-shot abort promise that rejects when the signal fires.
            // Racing every reader.read() against this guarantees immediate exit
            // regardless of browser ReadableStream abort-propagation timing.
            const abortPromise = new Promise<never>((_, reject) => {
                if (signal.aborted) return reject(new DOMException('Aborted', 'AbortError'));
                signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
            });

            try {
                while (true) {
                    let chunk = '';
                    try {
                        if (signal.aborted) {
                            console.log("Stream aborted by user");
                            errorOccurred = true;
                            removeStreamingConversation(conversationId);
                            return 'Response generation stopped by user.';
                        }
                        // Race the read against the abort signal so we exit
                        // immediately on Stop — even if the browser's stream
                        // abort propagation is delayed (common during deep
                        // thinking when no data is flowing).
                        const { done, value } = await Promise.race([
                            reader.read(),
                            abortPromise
                        ]);
                        if (done) {
                            console.log("Stream read complete (done=true)");
                            // If the stream was aborted, don't process the final content
                            if (isAborted) {
                                console.log("Stream was aborted, discarding final content");
                                removeStreamingConversation(conversationId);
                                return 'Response generation stopped by user.';
                            }
                            break;
                        }
                        if (errorOccurred) {
                            console.log("Stream read aborted due to error");
                            break;
                        }
                        chunk = decoder.decode(value, { stream: true });

                        // Track metrics
                        metrics.chunks_received++;
                        metrics.bytes_received += chunk.length;
                        metrics.chunk_sizes.push(chunk.length);

                        if (!chunk) {
                            // Check if the stream was aborted during processing
                            if (isAborted) {
                                removeStreamingConversation(conversationId);
                                return 'Response generation stopped by user.';
                            }
                            continue;
                        }

                        // Check if this chunk contains diff syntax and set the flag
                        if (!containsDiff && (
                            chunk.includes('```diff') || chunk.includes('diff --git') ||
                            chunk.match(/^@@ /m) || chunk.match(/^\+\+\+ /m) || chunk.match(/^--- /m))) {
                            containsDiff = true;
                        }

                        // Check for errors using our new function - but be careful with code blocks
                        try {
                            // Skip error checking if the chunk contains code blocks or diffs
                            const containsCodeBlock = chunk.includes('```');

                            // Don't pre-emptively check for nested errors here in the chunk reader
                            // Let processChunk() → processSingleDataMessage() → extractErrorFromSSE() handle all errors
                            // This ensures authentication errors go through the existing error handling pipeline
                        } catch (error) {
                            console.warn("Error checking for nested errors:", error);
                        }

                        processChunk(chunk);
                    } catch (error) {
                        // The abort-event listener is the only abort() on this
                        // controller, so an AbortError is a deliberate stop, not a
                        // read failure: no error logs, no "Stream reading error" toast.
                        if (isAborted || (error as any)?.name === 'AbortError') {
                            removeStreamingConversation(conversationId);
                            return isAborted ? 'Response generation stopped by user.' : '';
                        }
                        console.error('❌ Error reading stream:', error);
                        console.error('Error type:', (error as any)?.constructor?.name);
                        // document.hidden is unreliable for ERR_NETWORK_IO_SUSPENDED:
                        // the machine has already woken up by the time this handler runs.
                        console.error('Error message:', (error as any)?.message);
                        console.error('Error stack:', (error as any)?.stack);
                        console.error('Last chunk before error:', chunk?.substring(0, 200));

                        // The turn is a server-side task and this connection was
                        // one subscriber to it, so nothing is saved or re-sent
                        // here.  ChatTurnReattachWatcher rejoins the turn (the
                        // replay starts from its first frame) and saves this
                        // partial only if the server no longer has the turn
                        // (utils/streamBreakRecovery.ts).
                        announceStreamBroken({
                            conversationId,
                            partialContent: currentContent,
                            serverMessageId,
                        });

                        errorOccurred = true;
                        removeStreamingConversation(conversationId);
                        break;
                    }
                }
            } catch (error) {
                console.error('🔥 Outer catch - error type:', (error as any)?.constructor?.name, 'message:', (error as any)?.message);
                if (error instanceof DOMException && error.name === 'AbortError') return '';
                console.error('Unhandled Stream error in readStream:', { error });
                removeStreamingConversation(conversationId);
                throw error;
            } finally {
                // Flush any remaining bytes in the decoder
                try {
                    // The final call also emits a complete trailing SSE event
                    // when the server closes without a terminal blank line.
                    const finalChunk = decoder.decode();
                    processChunk(finalChunk, true);

                    // SAFETY NET: If no content was streamed and no error was shown, check for missed errors
                    if (!currentContent && !errorOccurred && !errorAlreadyDisplayed) {
                        console.log('🚨 SAFETY_NET: No content and no error shown, checking for missed errors');

                        // Check if there's an error in the buffer that was never processed
                        if (buffer.includes('"error"')) {
                            console.log('🚨 RECOVERED_ERROR: Found error in unprocessed buffer');
                            // Try to extract meaningful error text from buffer
                            let missedError: ErrorResponse | null = null;
                            try {
                                const bufferJson = JSON.parse(buffer);
                                missedError = {
                                    error: bufferJson.error_type || 'unknown_error',
                                    detail: bufferJson.error || bufferJson.content || bufferJson.detail || 'An error occurred',
                                    status_code: bufferJson.status_code || 500
                                };
                            } catch (e) {
                                missedError = extractErrorFromSSE('data: ' + buffer);
                            }
                            if (missedError) {
                                console.log('🚨 DISPLAYING_RECOVERED_ERROR:', missedError);
                                showError(missedError.detail || 'An error occurred', conversationId, addMessageToConversation, 'error');
                                errorOccurred = true;
                            }
                        }
                        if (isSilentEmptyStream({
                            dataFrames: dataFramesSeen,
                            content: currentContent,
                            errorShown: errorOccurred || errorAlreadyDisplayed,
                            aborted: isAborted || signal.aborted,
                            reattach,
                        })) {
                            console.error('🚨 EMPTY_STREAM: response ended with no data frames');
                            showError(SILENT_EMPTY_STREAM_MESSAGE, conversationId, addMessageToConversation, 'error', 'empty_stream');
                            errorOccurred = true;
                        }
                    }
                } catch (error) {
                    console.warn("Error flushing decoder:", error);
                }

                // Log final streaming metrics
                if (metrics.chunks_received > 0) {
                    console.log('📊 Final streaming metrics:', {
                        total_chunks: metrics.chunks_received,
                        total_bytes: metrics.bytes_received,
                        avg_chunk_size: (metrics.bytes_received / metrics.chunks_received).toFixed(2),
                        min_chunk: Math.min(...metrics.chunk_sizes),
                        max_chunk: Math.max(...metrics.chunk_sizes),
                        chunks_under_10: metrics.chunk_sizes.filter(s => s < 10).length,
                        duration_ms: Date.now() - metrics.start_time,
                        content_length: currentContent.length,
                        content_vs_bytes_ratio: (currentContent.length / metrics.bytes_received * 100).toFixed(1) + '%'
                    });
                }

                return !errorOccurred && currentContent ? currentContent : '';
            }
        }

        try {
            console.log("Starting stream read...");
            // Acquire a Web Lock during streaming to prevent the browser from
            // freezing this tab when it's backgrounded (screen saver, lid close,
            // switching desktops).  The lock is held until readStream() finishes.
            let result: string;
            if (navigator.locks) {
                result = await navigator.locks.request(
                    `ziya-stream-${conversationId}`,
                    { mode: 'exclusive' },
                    async (lock) => {
                        console.log('🔒 Acquired Web Lock for streaming:', lock?.name);
                        return readStream();
                    }
                );
            } else {
                // Fallback for browsers without Web Locks API
                result = await readStream();
            }

            // The relay ended this turn itself (a restart, nobody attached).
            // The watcher asks the server why and sends the question again
            // when it was nobody's decision (utils/turnAutoResume.ts).
            if (streamEndReason && !isAborted && !errorOccurred) {
                announceTurnFailed({ conversationId, cause: 'stream_end', reason: streamEndReason });
            }

            // After successful streaming, update with final content
            if (currentContent && !errorOccurred) {
                console.log("Stream completed successfully");

                // Check if the stream was aborted before adding the message
                if (isAborted) {
                    console.log("Stream was aborted, not adding final message");
                    removeStreamingConversation(conversationId);
                    return 'Response generation stopped by user.';
                }
                // Check if the content is an error message using our new function
                // Skip error checking if the content contains tool execution results
                const containsCodeBlock = currentContent.includes('```');
                const containsToolExecution = currentContent.includes('tool_execution') || currentContent.includes('⟩') || currentContent.includes('⟨');
                const errorResponse = (containsCodeBlock || containsDiff || containsToolExecution) ? null : extractErrorFromSSE(currentContent);

                if (errorResponse) {
                    // Handle recoverable errors after substantial content
                    const hasSubstantialContent = currentContent.length > 1000;
                    const isRecoverableError = (
                        errorResponse.error === 'timeout' ||
                        errorResponse.detail?.includes('timeout') ||
                        errorResponse.detail?.includes('ReadTimeoutError') ||
                        errorResponse.detail?.includes('Read timeout')
                    );

                    if (hasSubstantialContent && isRecoverableError) {
                        console.log('Final content check - recoverable error after substantial content, preserving');
                        // Don't treat this as an error, just complete normally
                        // The content will be added to conversation below
                    } else {
                        console.log("Error detected in final content:", errorResponse);

                        const isPartialResponse = currentContent.length > 0;

                        // Dispatch preserved content event before showing error and removing stream
                        if (isPartialResponse) {
                            document.dispatchEvent(new CustomEvent('preservedContent', {
                                detail: {
                                    conversation_id: conversationId,
                                    existing_streamed_content: currentContent,
                                    error_detail: errorResponse.detail || 'An error occurred during processing'
                                }
                            }));
                        }

                        const errorMessage = isPartialResponse
                            ? 'Partial response preserved. ' + (errorResponse.detail || 'An error occurred')
                            : errorResponse.detail || 'An error occurred';
                        showError(errorMessage, conversationId, addMessageToConversation, isPartialResponse ? 'warning' : 'error');
                        errorOccurred = true;
                        removeStreamingConversation(conversationId);

                        // Still return the partial content so it can be used
                        return currentContent || '';
                    }
                }

                // Even if we detect an error in the final content, save what we have
                if (errorOccurred && currentContent && currentContent.trim()) {
                    _streamFinalized = true;
                    if (_streamFallbackId !== null) { clearTimeout(_streamFallbackId); _streamFallbackId = null; }

                    const partialMessage: Message = {
                        role: 'assistant',
                        content: currentContent,
                        turnStatus: 'error',
                        _timestamp: Date.now()
                    };

                    const isNonCurrentConversation = !isStreamingToCurrentConversation;
                    addMessageToConversation(partialMessage, conversationId, isNonCurrentConversation);
                    removeStreamingConversation(conversationId);
                    console.log('Saved partial content on error:', currentContent.length, 'characters');
                    return currentContent;
                }

                // Repair any unclosed code fences before persisting
                const repairedContent = repairUnbalancedFences(currentContent);
                if (repairedContent !== currentContent) {
                    currentContent = repairedContent;
                    flushStreamedContent();
                }

                // Cancel any pending flush timer and mark stream as finalized
                // BEFORE adding the committed message. Without this, a stale
                // setTimeout can re-insert content into streamedContentMap
                // after removeStreamingConversation already cleared it,
                // causing the response to appear twice in the UI.
                _streamFinalized = true;
                if (_streamFallbackId !== null) {
                    clearTimeout(_streamFallbackId);
                    _streamFallbackId = null;
                }

                const aiMessage: Message = {
                    role: 'assistant',
                    content: currentContent,
                    // Complete only when the server said so.  A replayed
                    // turn that a restart cut off ends with
                    // stream_end/interrupted and no done frame.
                    turnStatus: finalTurnStatus(sawDone, streamEndReason),
                    _timestamp: Date.now()
                };

                // Add to conversation history and remove from streaming
                const isNonCurrentConversation = !isStreamingToCurrentConversation;
                addMessageToConversation(aiMessage, conversationId, isNonCurrentConversation);
                // Final flush: broadcast the complete content so other tabs have it
                // before streaming-ended clears their streaming state
                projectSync.post('streaming-chunk', { conversationId, content: currentContent });

                removeStreamingConversation(conversationId);

            }
            return result;

        } catch (error) {
            // Type guard for DOMException
            if (error instanceof DOMException && error.name === 'AbortError') {
                console.log('Request was aborted');
                return 'Response generation stopped by user.';
            }

            console.error('Stream processing error in readStream catch block:', { error });
            removeStreamingConversation(conversationId);
            throw error;
        } finally {
            // Release the ReadableStream reader so the underlying TCP connection
            // returns to the browser's connection pool.  Without this, the
            // connection stays open until the server or TCP keepalive closes it,
            // which can exhaust the browser's 6-connection-per-origin limit and
            // cause subsequent fetch() calls to silently queue for minutes.
            try { readerRef?.cancel().catch(() => { }); } catch (_) { }
            readerRef = null;
        }
    } catch (error) {
        console.error('Error in sendPayload:', error);
        // Check for abort error
        if (error instanceof DOMException && error.name === 'AbortError') {
            return 'Response generation stopped by user.';
        }
        // Type guard for Error objects
        if (error instanceof Error) {
            console.error('Error details:', {
                name: error.name,
                message: error.message,
                stack: error.stack
            });
            message.error(`Error: ${error.message}`);
        }
        if (eventSource && typeof eventSource.close === 'function') eventSource.close();
        // Clear streaming state
        setIsStreaming(false);
        throw error;
    } finally {
        untrackLiveTurn();
        if (eventSource && typeof eventSource.close === 'function') eventSource.close();
        document.removeEventListener('abortStream', abortListener as unknown as EventListener);
        // Also drop the window-level reference set when the listener was
        // registered; without this, each sendPayload call leaks a closure
        // that pins streamedContentMap and message arrays for the session.
        // Only if the slot still points at THIS call's listener: a later
        // sendPayload for the same conversation may own it by now, and
        // deleting its entry would orphan that stream's abort handling.
        try {
            if ((window as any)[`abortListener_${conversationId}`] === abortListener) {
                delete (window as any)[`abortListener_${conversationId}`];
            }
        } catch (_) { }
        // Release Screen Wake Lock and stop listening for visibility changes
        document.removeEventListener('visibilitychange', _onVisibilityChangeForWakeLock);
        if (_wakeLock) {
            try { await _wakeLock.release(); } catch (_) { /* may already be released */ }
            _wakeLock = null;
        }
        // Flush any pending content so the final snapshot reaches React
        // before the streaming map entry is deleted by removeStreamingConversation.
        if (_streamFallbackId !== null) {
            clearTimeout(_streamFallbackId);
            _streamFallbackId = null;
            _doFlush();
        }
        setIsStreaming(false);
        removeStreamingConversation(conversationId);

        // Only disconnect WebSocket if we're truly done and not just switching conversations
        // The WebSocket should persist across multiple requests in the same conversation
    }
};

/**
 * Extract and clean diff content for application
 * Handles markdown code blocks, multi-file diffs, etc.
 */
function extractAndCleanDiff(diff: string, filePath: string): string {
    console.log('Pre-fetch diff content for file:', filePath);
    console.debug('Raw diff content:', {
        length: diff.length,
        firstLine: diff.split('\n')[0],
        totalLines: diff.split('\n').length
    });

    // Decode only the backtick entity that marked.js emits when it
    // mis-tokenizes a fence inside a code block. Other HTML entities
    // (&lt; &gt; &amp; &#43; etc.) can appear legitimately in source
    // code (JSX, template literals, comments) and must not be decoded.
    diff = diff
        .replace(/&#96;/g, '`')
        .replace(/&#x60;/g, '`');


    // If it's already a raw diff, extract only the relevant file's diff if multipart
    if (diff.startsWith('diff --git')) {
        const singleFileDiff = extractSingleFileDiff(diff, filePath);
        console.debug('Extracted single file diff:', {
            filePath,
            diffLength: singleFileDiff.length
        });
        return singleFileDiff.trim();
    }

    // Otherwise extract diff from markdown code block
    const diffMatch = diff.match(/```diff\n([\s\S]*?)\n```(?:\s|$)/);
    console.log('Diff match result:', {
        found: Boolean(diffMatch),
        groups: diffMatch ? diffMatch.length : 0
    });

    if (diffMatch) {
        const diffContent = diffMatch[1] as string;
        // If we extracted a diff from markdown and it's a multi-file diff,
        // extract only the relevant file's diff
        if (diffContent.includes('diff --git') &&
            diffContent.indexOf('diff --git') !== diffContent.lastIndexOf('diff --git')) {
            return extractSingleFileDiff(diffContent.trim(), filePath);
        }
        return diffContent.trim();
    }

    // Fallback to original content
    return diff.trim();
}

export interface ApplyDiffResult {
    success: boolean;
    status: 'success' | 'partial' | 'error';
    data?: any;
    error?: string;
    requestId?: string;
    reversible?: boolean;
}

/**
 * Apply a diff to a file
 * 
 * @param diff - Raw diff content (may be in markdown code block)
 * @param filePath - Target file path
 * @param requestId - Unique request identifier
 * @param elementId - UI element identifier for tracking
 * @param buttonInstanceId - Button instance identifier
 * @param currentProject - Current project with path information
 * @returns Result object with status and data
 */
export async function applyDiff(
    diff: string,
    filePath: string,
    requestId: string,
    elementId: string,
    buttonInstanceId: string,
    currentProject: Project | null,
    conversationId?: string | null
): Promise<ApplyDiffResult> {
    try {
        // Extract and clean the diff content
        const cleanDiff = extractAndCleanDiff(diff, filePath);

        console.log(`Processed diff content for ${elementId}:`, {
            length: cleanDiff.length,
            lines: cleanDiff.split('\n').length,
            firstLine: cleanDiff.split('\n')[0],
            lastLine: cleanDiff.split('\n').slice(-1)[0]
        });

        // fetch(), plus a report of where the time went when it takes
        // seconds (utils/applyTiming.ts).
        const response = await fetchApplyTimed('/api/apply-changes', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                ...((currentProject?.path) ? { 'X-Project-Root': currentProject.path } : {}),
            },
            body: JSON.stringify({
                diff: cleanDiff,
                filePath: filePath.trim(),
                requestId,
                elementId,
                buttonInstanceId,
                projectRoot: currentProject?.path,
                // Lets the server add the written file to this conversation's
                // context, or track it if it is too large (auto_context.py).
                conversation_id: conversationId || undefined
            }),
        }, filePath.trim());

        console.log('Apply changes response:', {
            status: response.status,
            statusText: response.statusText,
            ok: response.ok
        });

        if (response.ok || response.status === 207) {
            const data = await response.json();
            console.log('Apply changes response data:', data);
            if (data?.auto_context?.tier === 'included' && data.auto_context.path) {
                window.dispatchEvent(new CustomEvent('syncContextFromBackend', {
                    detail: { addedFiles: [data.auto_context.path], removedFiles: [], reason: 'auto_context_write' },
                }));
            }

            return {
                success: response.ok,
                status: data.status,
                data,
                requestId: data.request_id,
                reversible: data.reversible
            };
        } else {
            const errorData = await response.json().catch(() => ({}));
            console.log('Apply changes error response:', errorData);

            return {
                success: false,
                status: 'error',
                error: errorData.detail?.message || errorData.message || errorData.detail || 'Failed to apply changes',
                data: errorData
            };
        }
    } catch (error) {
        console.error('Error applying changes:', error);
        return {
            success: false,
            status: 'error',
            error: error instanceof Error ? error.message : String(error)
        };
    }
}

export interface UndoDiffResult {
    success: boolean;
    message?: string;
    error?: string;
}

/**
 * Unapply/undo a previously applied diff
 * 
 * @param diff - The diff to reverse
 * @param filePath - Target file path
 * @param currentProject - Current project with path information
 * @returns Result object with success status
 */
export async function undoDiff(
    diff: string,
    filePath: string,
    currentProject: Project | null
): Promise<UndoDiffResult> {
    try {
        const response = await fetch('/api/unapply-changes', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                ...((currentProject?.path) ? { 'X-Project-Root': currentProject.path } : {}),
            },
            body: JSON.stringify({
                diff,
                filePath: filePath.trim(),
                requestId: `undo-${Date.now()}`,
                projectRoot: currentProject?.path
            }),
        });

        const data = await response.json();

        if (data.status === 'success') {
            return {
                success: true,
                message: data.message || 'Changes successfully reversed'
            };
        } else {
            return {
                success: false,
                error: data.message || 'Failed to undo changes'
            };
        }
    } catch (error) {
        console.error('Error undoing changes:', error);
        return {
            success: false,
            error: error instanceof Error ? error.message : String(error)
        };
    }
}

/**
 * Parse and format hunk statuses from API response
 * Converts API format to UI format
 */
export function parseHunkStatuses(
    hunkStatuses: Record<string, any>,
    fileIndex: number = 0
): Map<string, { applied: boolean; alreadyApplied?: boolean; reason: string }> {
    const statusMap = new Map();

    Object.entries(hunkStatuses).forEach(([hunkId, status]) => {
        const hunkIndex = parseInt(hunkId, 10) - 1; // Convert 1-based to 0-based
        const hunkKey = `${fileIndex}-${hunkIndex}`;

        statusMap.set(hunkKey, {
            applied: (status as any).status === 'succeeded' || (status as any).status === 'already_applied',
            alreadyApplied: (status as any).status === 'already_applied',
            reason: (status as any).status === 'failed'
                ? 'Failed in ' + ((status as any).stage || 'unknown') + ' stage'
                : (status as any).status === 'already_applied'
                    ? 'Already applied'
                    : 'Successfully applied'
        });
    });

    return statusMap;
}

export async function fetchConfig(): Promise<AppConfig> {
    try {
        const response = await fetch('/api/config');
        if (!response.ok) {
            throw new Error('Failed to fetch config');
        }
        const config = await response.json();
        return { ...DEFAULT_CONFIG, ...config };
    } catch (error) {
        console.warn('Failed to fetch config, using defaults:', error);
        return DEFAULT_CONFIG;
    }
};

/* Unused helper functions - kept for future use
// Helper functions for sequential thinking tool
function handleSequentialThinkingStart(
    jsonData: any,
    currentContent: string,
    conversationId: string,
    setStreamedContentMap: React.Dispatch<React.SetStateAction<Map<string, string>>>
): void {
    // Extract the actual thinking content from the args
    const toolStart = jsonData.tool_start || jsonData;
    const thinkingContent = toolStart.args?.thought || '';
    const thoughtNumber = toolStart.args?.thoughtNumber || 1;
    const totalThoughts = toolStart.args?.totalThoughts || 1;
 
    if (thinkingContent) {
        // Escape any code fences in the thinking content to prevent breaking the outer fence
        const escapedContent = thinkingContent.replace(/```/g, '\\`\\`\\`');
        
        // Create a thinking block display
        const thinkingDisplay = `\n\`\`\`thinking:step-${thoughtNumber}\n🤔 **Thought ${thoughtNumber}/${totalThoughts}**\n\n${escapedContent}\n\`\`\`\n\n`;
 
        currentContent += thinkingDisplay;
 
        // Update the streamed content map
        setStreamedContentMap((prev: Map<string, string>) => {
            const next = new Map(prev);
            next.set(conversationId, currentContent);
            return next;
        });
 
        console.log('🤔 THINKING_START: Added thinking content for step', thoughtNumber);
    }
}
 
function handleSequentialThinkingDisplay(
    jsonData: any,
    currentContent: string,
    toolInputsMap: Map<string, any>,
    conversationId: string,
    setStreamedContentMap: React.Dispatch<React.SetStateAction<Map<string, string>>>
): void {
    try {
        // Get the stored input from tool_start to access the actual thought content
        const toolId = jsonData.tool_id;
        const storedInput = toolInputsMap.get(toolId);
        const thinkingContent = storedInput?.thought || '';
        const thoughtNumber = storedInput?.thoughtNumber || 1;
        const totalThoughts = storedInput?.totalThoughts || 1;
        const nextThoughtNeeded = storedInput?.nextThoughtNeeded;
 
        // Parse the result to get completion status
        const toolResult = jsonData.tool_result || jsonData;
        const result = typeof toolResult.result === 'string' ?
            JSON.parse(toolResult.result) : toolResult.result;
        const isComplete = result.nextThoughtNeeded === false;
 
        if (thinkingContent) {
            // Escape any code fences in the thinking content to prevent breaking the outer fence
            const escapedContent = thinkingContent.replace(/```/g, '\\`\\`\\`');
            
            // Replace the "Running" indicator with the actual thinking content
            const toolStartPrefix = `\\cp_sequentialthinking\n⏳ Running:`;
            const toolStartSuffix = `\n\`\`\`\n\n`;
            const lastStartIndex = currentContent.lastIndexOf(toolStartPrefix);
 
            const thinkingDisplay = `\n\`\`\`thinking:step-${thoughtNumber}\n🤔 **Thought ${thoughtNumber}/${totalThoughts}**\n\n${escapedContent}\n\n${nextThoughtNeeded ? '_Continuing to next thought..._' : '_Thinking complete._'}\n\`\`\`\n\n`;
 
            if (lastStartIndex !== -1) {
                const blockEndIndex = currentContent.indexOf(toolStartSuffix, lastStartIndex);
                if (blockEndIndex !== -1) {
                    currentContent = currentContent.substring(0, lastStartIndex) + thinkingDisplay + currentContent.substring(blockEndIndex + toolStartSuffix.length);
                } else {
                    currentContent += thinkingDisplay;
                }
            } else {
                currentContent += thinkingDisplay;
            }
 
            // Update the streamed content map
            setStreamedContentMap((prev: Map<string, string>) => {
                const next = new Map(prev);
                next.set(conversationId, currentContent);
                return next;
            });
 
            console.log('🤔 THINKING_DISPLAY: Updated thinking content for step', thoughtNumber, 'content length:', thinkingContent.length);
        } else {
            console.warn('🤔 THINKING_DISPLAY: No thinking content found for tool ID:', toolId);
        }
 
    } catch (e) {
        console.error('Error handling sequential thinking display:', e);
    }
}
*/

/**
 * Run one NON-PERSISTED turn against a conversation's full context and drain
 * the stream without surfacing it (design/conversation-handoff.md, "who
 * drafts").  Same payload as a normal send — history, checked files, skills,
 * model pin — so the model sees exactly what it would see in the
 * conversation; but nothing is appended to the transcript and no streaming
 * state is touched.  The turn's only durable effect is whatever tools the
 * model calls server-side (for the handoff draft: handoff_write onto the
 * chat record).  Resolves when the stream ends; rejects on a stream error.
 */
export async function runBackgroundTurn(
    messages: any[],
    question: string,
    checkedItems: string[],
    conversationId: string,
    opts: {
        currentProject?: { id: string; name: string; path: string } | null;
        activeSkillPrompts?: string;
        resolvedModelPin?: ResolvedModelPin | null;
        signal?: AbortSignal;
        /** Response headers arrived: the browser has dispatched the request. */
        onResponse?: () => void;
        /** Every parsed data frame, for progress (utils/handoffDraftStore.ts). */
        onFrame?: (evt: any) => void;
    } = {},
): Promise<{ text: string; endReason: string | null; toolResults: { name: string; result: string }[] }> {
    const response = await getApiResponse(
        messages, question, checkedItems, conversationId, opts.signal,
        opts.currentProject, opts.activeSkillPrompts, undefined, undefined, opts.resolvedModelPin, true,
    );
    opts.onResponse?.();
    if (!response.ok || !response.body) {
        let detail = '';
        try { detail = (await response.json())?.error || ''; } catch { /* ignore */ }
        const err = new Error(detail || `Background turn failed: ${response.status}`);
        (err as any).code = `http_${response.status}`;
        throw err;
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    const outcome = { text: '', endReason: null as string | null,
        toolResults: [] as { name: string; result: string }[] };
    for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() ?? '';
        for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            const raw = line.slice(6).trim();
            if (!raw || raw === '[DONE]') continue;
            let evt: any;
            try { evt = JSON.parse(raw); } catch { continue; }
            opts.onFrame?.(evt);
            // Tool-execution errors arrive as ordinary content; only a
            // stream-level error means the turn itself failed.  The relayed
            // error_type rides on the Error as `code` so the caller can
            // classify it (isContextOverflowError) without matching text.
            if (evt && typeof evt === 'object' && 'error' in evt && evt.error_type !== 'tool_error') {
                const err = new Error(typeof evt.error === 'string' ? evt.error : 'Background turn failed');
                (err as any).code = typeof evt.error_type === 'string' && evt.error_type !== 'unknown' ? evt.error_type : undefined;
                throw err;
            }
            // Kept so a turn that ends without its durable effect can be
            // explained (utils/handoffDrafter.ts describeNoDraft).
            if (evt && typeof evt === 'object') {
                if (typeof evt.content === 'string') outcome.text += evt.content;
                if (evt.type === 'stream_end' && evt.reason) outcome.endReason = String(evt.reason);
                const tr = evt.tool_result;
                if (tr && typeof tr === 'object') {
                    outcome.toolResults.push({ name: String(tr.tool_name ?? ''), result: String(tr.result ?? '') });
                }
            }
        }
    }
    return outcome;
}

async function getApiResponse(messages: any[], question: string, checkedItems: string[], conversationId: string, signal?: AbortSignal, currentProject?: { id: string; name: string; path: string } | null, activeSkillPrompts?: string, modelOverrides?: Record<string, any>, preferredToolIds?: string[], resolvedModelPin?: ResolvedModelPin | null, background?: boolean, researchMode?: Record<string, string> | null) {
    const messageTuples: string[][] = [];

    // Messages are already filtered in SendChatContainer, no need to filter again
    const humansAfter = humansAfterEach(messages);
    for (let mi = 0; mi < messages.length; mi++) {
        const message = messages[mi];
        // Attachments are not part of message.content (the bubble draws them
        // as chips), so they are added here.  A recent one goes in full; an
        // older one, or one too large to send, goes as a one-line handle to
        // its file (design/attachment-handles.md).  The composer has already
        // added them to the message being sent; contentWithDocuments does
        // not add a block or handle the content already carries.
        let content = message.content;
        if (message.documents && message.documents.length > 0) {
            content = contentWithDocuments(message, humansAfter[mi]);
        }
        // Rendered-image <img> tags are display-only; the server drops them
        // from replayed history, so do not upload them (413 at 20 MB).
        if (message.role === 'assistant' && typeof content === 'string') {
            content = elideInlineImages(content);
        }
        // Include images if present
        // Per-message timestamp (epoch ms) is appended as the final tuple
        // element so the backend can expose it to the model. It is never
        // rendered to the user. The images slot is always present (empty
        // string when absent) to keep the timestamp at a stable position.
        const tsStr = (message._timestamp != null) ? String(message._timestamp) : '';
        if (message.images && message.images.length > 0) {
            messageTuples.push([
                message.role,
                content,
                JSON.stringify(message.images),
                tsStr
            ]);
        } else {
            messageTuples.push([message.role, content, '', tsStr]);
        }
    }

    // Debug log the conversation ID being sent
    console.log('🔍 API: Sending conversation_id to server:', conversationId);
    console.log('🖼️ API: Messages with images:', messages.filter(m => m.images?.length > 0).length);

    // Include active skill prompts from caller
    const systemPromptAddition = activeSkillPrompts ? `\n\n${activeSkillPrompts}` : '';

    // Per-conversation / -folder / -project model pin.  The effective
    // model is resolved upstream in useSendPayload (which has the loaded
    // records needed to read SAVED prefs) and passed in as
    // resolvedModelPin; fall back to a tab-only resolve here for callers
    // that don't provide it.
    const modelPin = resolvedModelPin
      ?? resolveModelPin({ conversationId, projectId: currentProject?.id });

    // What this window's file tree has checked for the conversation, and
    // what was unchecked (utils/conversationSelection.ts).  Null when the
    // tree is not showing this conversation: the server then uses the
    // conversation's own stored selection.
    const selection = background ? null : requestSelection(conversationId, checkedItems);
    // The mode the last answer ran at.  Sent even at the defaults, so the
    // server can say which restriction a change of mode ended
    // (app/utils/research_mode.py transition_notice).
    const previousTurnMode = background ? null : lastTurnStamp(messages, messages.length);
    const payload = {
        question,
        messages: messageTuples,
        systemPromptAddition,
        modelOverrides: modelOverrides || {},
        preferredToolIds: preferredToolIds || [],
        conversation_id: conversationId,
        // The tree's checked files, unless it is showing a folder's or the
        // project's list: then the conversation's own.
        files: turnFiles(conversationId, checkedItems),
        project_root: currentProject?.path,
        ...(selection ? { selection } : {}),
        ...(modelPin ? { modelSelection: { model: modelPin.model } } : {}),
        // Rigor / evidence / posture / output (design/research-modes.md).
        // Absent at the defaults.
        ...(researchMode ? { researchMode } : {}),
        ...(previousTurnMode ? { previousTurnMode } : {}),
        // A turn beside the conversation's own: the server does not replace
        // the running turn with it (app/utils/background_turn.py).
        ...(background ? { background: true } : {})
    };

    return fetch('/api/chat', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            ...((currentProject?.path) ? { 'X-Project-Root': currentProject.path } : {}),
        },
        body: JSON.stringify(payload),
        signal
    });
}

/**
 * Restart stream with enhanced context by adding missing files
 */
export const restartStreamWithEnhancedContext = async (
    conversationId: string,
    addedFiles: string[],
    currentFiles: string[] = [],
    projectPath?: string | null
): Promise<void> => {
    console.log('🔄 CONTEXT_ENHANCEMENT: Restarting stream with enhanced context:', { conversationId, addedFiles, currentFiles });

    try {
        // Send restart request to backend which will handle the streaming
        const response = await fetch('/api/restart-stream-with-context', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                ...((projectPath) ? { 'X-Project-Root': projectPath } : {}),
            },
            body: JSON.stringify({
                conversation_id: conversationId,
                added_files: addedFiles,
                current_files: currentFiles
            })
        });

        if (!response.ok) {
            throw new Error(`Failed to restart stream: ${response.status} ${response.statusText}`);
        }

        console.log('🔄 CONTEXT_ENHANCEMENT: Stream restart request sent successfully');

        // The response will be a new stream that the existing handlers will pick up
        // No need to handle the stream here - the existing chatApi will handle it

    } catch (error) {
        console.error('Error restarting stream with enhanced context:', error);
        throw error;
    }
};
