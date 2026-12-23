/**
 * SendChatContainer - Handles sending messages with context
 */
import React, { useState, useRef, useCallback, useEffect, KeyboardEvent, useMemo, useSyncExternalStore } from 'react';
import { useActiveChat } from '../context/ActiveChatContext';
import { useScrollContext } from '../context/ScrollContext';
import { useProject } from '../context/ProjectContext';
import { useFolderContext } from '../context/FolderContext';
import { useSendPayload } from '../hooks/useSendPayload';
import { useResolvedModelPin } from '../hooks/useResolvedModelPin';
import { useResearchMode } from '../hooks/useResearchMode';
import { ResearchComposerReminder, researchBorder, type ResearchResetKey } from './ResearchComposerReminder';
import ResearchModeButton from './ResearchModeButton';
import { TurnModeNote } from './TurnModeMark';
import { composerNote, sendLabel } from '../utils/researchMode';
import { Button, message, Tooltip } from 'antd';
import { AudioOutlined, LinkOutlined, SendOutlined, PictureOutlined, PaperClipOutlined } from '@ant-design/icons';
import { ImageAttachment, DocumentAttachment } from '../utils/types';
import { DocumentChip } from './FileChip';
import { persistAttachments } from '../utils/attachmentStore';
import { contentWithDocuments } from '../utils/messageBody';
import { readUnknownFileAsText } from '../utils/textSniff';
import ShadowSessionChip, { useAttachedShadowSessions } from './ShadowSessionChip';
import WriteGrantsChip from './WriteGrantsChip';
import { useTheme } from '../context/ThemeContext';
import StopStreamButton from './StopStreamButton';
import ChildWaitIndicator from './ChildWaitIndicator';
import PriorityHoldControl from './PriorityHoldControl';
import BeadTree from './BeadTree';
import { AddReferenceModal } from './AddReferenceModal';
import { addReference } from '../hooks/useConversationReferences';
import { bareReferenceFromPaste } from '../utils/references';
import { ThrottlingErrorDisplay } from './ThrottlingErrorDisplay';
import { detectIncompleteResponse } from '../utils/responseUtils';
import { parseSlashCommand, dispatchCommand } from '../services/commandApi';
import { parseAgentCommand, dispatchAgentCommand } from '../utils/agentCommand';
import { AgentBar } from './AgentBar';
import { useServerStatus } from '../context/ServerStatusContext';
import { v4 as uuidv4 } from 'uuid';
import { COMPOSER_INJECT_EVENT, ComposerInjectDetail, dispatchComposerInject } from '../utils/composerInject';
import {
  buildComposerHistory,
  stepComposerHistory,
  caretOnBoundaryLine,
  caretAtEnd,
  setEditorPlainText,
} from '../utils/composerHistory';
import { dispatchConversationJump } from '../utils/conversationJump';
import { requestComposerShow } from '../hooks/useComposerTuck';
import {
  captureEditorRange,
  chooseRecordingMimeType,
  formatByteSize,
  formatFileTranscript,
  insertTranscript,
  MAX_TRANSCRIPTION_BYTES,
  partitionAudioFiles,
  transcribableAudioType,
} from '../utils/voiceInput';
import { cancelTranscriptionJob, runTranscriptionJob } from '../utils/transcriptionJobs';
import {
  recordSentFeedback,
  retireDeliveredFeedback,
  newFeedbackId,
  hasRetainedFeedback,
  retainedFeedbackCount,
  subscribeFeedbackRetention,
  queuedChipLabel,
  FEEDBACK_RESUBMITTED_EVENT,
} from '../utils/feedbackRetention';

interface SendChatContainerProps {
  fixed?: boolean;
}

export const SendChatContainer: React.FC<SendChatContainerProps> = ({ fixed }) => {
  const [inputValue, setInputValue] = useState('');
  const [submittingConversationId, setSubmittingConversationId] = useState<string | null>(null);
  const [attachedImages, setAttachedImages] = useState<ImageAttachment[]>([]);
  const [attachedDocuments, setAttachedDocuments] = useState<DocumentAttachment[]>([]);
  const [supportsVision, setSupportsVision] = useState(false);
  const [isDraggingOver, setIsDraggingOver] = useState(false);
  // Paperclip → "Add reference" (design/conversation-references.md §Surface 3).
  const [addReferenceOpen, setAddReferenceOpen] = useState(false);
  const [isSendingFeedback, setIsSendingFeedback] = useState(false);
  const [currentToolId, setCurrentToolId] = useState<string | null>(null);
  const [feedbackStatus, setFeedbackStatus] = useState<'idle' | 'pending' | 'queued' | 'delivered' | 'resubmitting'>('idle');
  const [throttlingError, setThrottlingError] = useState<any>(null);
  const [showContinueButton, setShowContinueButton] = useState(false);
  // A tucked composer comes back when it has something to show.
  useEffect(() => {
    if (throttlingError || showContinueButton || feedbackStatus !== 'idle') requestComposerShow();
  }, [throttlingError, showContinueButton, feedbackStatus]);
  const [voiceStatus, setVoiceStatus] = useState<{
    available: boolean;
    install_hint?: string | null;
    max_bytes?: number;
  } | null>(null);
  const [voiceState, setVoiceState] = useState<'idle' | 'installing' | 'recording' | 'transcribing'>('idle');
  // Conversation the current recording / transcription belongs to.  A
  // 30-minute file takes minutes; only that conversation's Send waits on it.
  const [voiceConversationId, setVoiceConversationId] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const editorRef = useRef<HTMLDivElement>(null);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const microphoneStreamRef = useRef<MediaStream | null>(null);
  const recordingRangeRef = useRef<Range | null>(null);
  const recordingConversationRef = useRef<string | null>(null);
  // Stops polling an in-flight transcription job on unmount.
  const transcriptionAbortRef = useRef<AbortController | null>(null);
  const draftsRef = useRef<Map<string, string>>(new Map());
  // Pending composer injections keyed by conversation id — a resume/branch
  // pickup message targeting a conversation we haven't finished switching
  // to is stashed here and applied after the switch (post draft-restore).
  const pendingInjectRef = useRef<Map<string, { text: string; preserveExisting?: boolean }>>(new Map());
  // Conversation the current editor text was composed against. Set on the
  // first keystroke of a draft, re-pointed when the draft-swap effect loads
  // another conversation's draft, cleared when the editor empties. handleSend
  // refuses to submit text whose anchor doesn't match the live conversation.
  const composeAnchorRef = useRef<string | null>(null);
  // Initialize with undefined to avoid circular dependency during initial render
  const prevConversationIdRef = useRef<string | undefined>(undefined);
  // Conversation the status chip below the composer currently describes. The
  // chip is one shared slot, so a conversation switch must re-derive it.
  const feedbackChipConvRef = useRef<string | null>(null);
  // The pending return from 'delivered' to queued/idle. One at a time: a
  // second ack restarts it instead of being cut short by the first one's timer.
  const deliveredTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Up/Down input-history browsing. `recalled` is the serialized text the
  // editor held when the entry was recalled; once the editor text differs
  // (the user edited it), browsing ends and arrows behave normally.
  const historyNavRef = useRef<{ index: number | null; recalled: string }>({ index: null, recalled: '' });

  const {
    currentConversationId,
    currentMessages,
    setStreamedContentMap,
    setReasoningContentMap,
    setIsStreaming,
    removeStreamingConversation,
    addStreamingConversation,
    streamingConversations,
    updateProcessingState,
    addMessageToConversation,
  } = useActiveChat();

  // Live conversation id for async work that outlives a render (a long
  // transcription job); a closure only holds the id it was created with.
  const liveConversationIdRef = useRef(currentConversationId);
  liveConversationIdRef.current = currentConversationId;

  // The "Queued (N)" chip reads the retention store, which is not React
  // state. Subscribing re-renders the composer whenever this conversation's
  // queue changes, whatever changed it.
  useSyncExternalStore(
    subscribeFeedbackRetention,
    () => retainedFeedbackCount(currentConversationId));

  useEffect(() => {
    historyNavRef.current = { index: null, recalled: '' };
  }, [currentConversationId]);

  const { setUserHasScrolled } = useScrollContext();
  const { checkedKeys } = useFolderContext();
  const { activeSkillPrompts, currentProject } = useProject();
  // Agent overlay (design/agent-overlay.md): the chip shows when the
  // conversation's own pin wins over the agent's model, and turning an
  // agent on or off leaves a local, muted seam in the transcript.
  const { pin: activeModelPin } = useResolvedModelPin();
  // Research mode of this conversation: the chip, the border and the Send
  // label.  It is chosen with ResearchModeButton beside Send.
  const {
    mode: researchMode, sources: researchSources, arm: armResearch, turnOff: turnResearchOff,
  } = useResearchMode();
  // The chip's ×: the mode off wherever it comes from (useResearchMode);
  // on the Exhaustive strip, disarm.
  const resetResearch = (key: ResearchResetKey) => {
    if (key === 'armed') { armResearch(false); return; }
    void turnResearchOff();
  };
  const noteAgentChange = useCallback(
    (kind: 'started' | 'ended', name: string, conversationId: string | null) => {
      if (!conversationId) return;
      addMessageToConversation({
        id: uuidv4(),
        role: 'system' as const,
        muted: true,
        content: kind === 'started' ? `Agent ${name} turned on.` : `Agent ${name} turned off.`,
        _timestamp: Date.now(),
        agentNotice: { kind, name },
      }, conversationId, false);
    }, [addMessageToConversation]);
  const { isServerReachable } = useServerStatus();
  const { isDarkMode } = useTheme();
  const { send } = useSendPayload();

  const isCurrentlyStreaming = streamingConversations.has(currentConversationId);
  const attachedShadowSessions = useAttachedShadowSessions(currentConversationId);
  // isSubmitting is true only when the CURRENT conversation has a send in flight.
  // A send running for a different conversation (user switched tabs) must not block.
  const isSubmitting = submittingConversationId === currentConversationId;
  const shouldSendAsFeedback = isCurrentlyStreaming && inputValue.trim().length > 0;

  // Disabled when: no content, OR this conversation is streaming, OR server is unreachable
  const isDisabled = useMemo(() =>
    (!inputValue.trim() && attachedImages.length === 0 && attachedDocuments.length === 0)
      || isCurrentlyStreaming || !isServerReachable
      || (voiceState !== 'idle'
        && (voiceConversationId === null || voiceConversationId === currentConversationId)),
    [inputValue, attachedImages.length, attachedDocuments.length, isCurrentlyStreaming,
      isServerReachable, voiceState, voiceConversationId, currentConversationId]
  );

  // Memoized button title for accessibility
  const buttonTitle = useMemo(() =>
    !isServerReachable
      ? "Server is unreachable"
      : isCurrentlyStreaming
        ? "Waiting for AI response..."
        : currentMessages[currentMessages.length - 1]?.role === 'human'
          ? "AI response may have failed - click Send to retry"
          : "Send message",
    [isCurrentlyStreaming, currentMessages, isServerReachable]
  );

  // Check if current model supports vision
  useEffect(() => {
    const checkVisionSupport = async () => {
      try {
        const response = await fetch('/api/model-capabilities');
        const capabilities = await response.json();
        setSupportsVision(capabilities.supports_vision || false);
      } catch (error) {
        console.error('Failed to check vision support:', error);
        setSupportsVision(false);
      }
    };
    checkVisionSupport();

    // Re-check when the user switches models
    const onModelChanged = () => checkVisionSupport();
    window.addEventListener('modelChanged', onModelChanged);
    return () => window.removeEventListener('modelChanged', onModelChanged);
  }, [currentConversationId]);

  // Probe the local transcription backend. If its dependency is absent, the
  // microphone remains actionable and installs it into Ziya's own Python
  // environment on first use.
  useEffect(() => {
    let cancelled = false;
    fetch('/api/transcribe/status')
      .then(response => response.ok ? response.json() : Promise.reject())
      .then(status => {
        if (!cancelled) setVoiceStatus(status);
      })
      .catch(() => {
        if (!cancelled) setVoiceStatus({ available: false });
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Listen for tool feedback ready events
  useEffect(() => {
    const handleFeedbackReady = (event: CustomEvent) => {
      if (event.detail?.conversationId === currentConversationId) {
        setCurrentToolId(event.detail.toolId || null);
      }
    };

    document.addEventListener('feedbackReady', handleFeedbackReady as unknown as EventListener);
    return () => document.removeEventListener('feedbackReady', handleFeedbackReady as unknown as EventListener);
  }, [currentConversationId]);

  // Listen for feedback delivery confirmation (SSE event from backend)
  useEffect(() => {
    const handleDelivered = (event: CustomEvent) => {
      const ackConvId: string | undefined = event.detail?.conversationId;
      if (!ackConvId) return;
      console.log('📝 FEEDBACK: Delivery confirmed via SSE:', event.detail.message);
      // Retire the retained copy whenever the ack belongs to the conversation
      // holding it — NOT only when that conversation is the one on screen.
      // Gating the prune on the viewed conversation meant an ack arriving
      // while the user was looking elsewhere pruned nothing, so the turn-end
      // recovery re-sent feedback the model had already been given.
      // The ack names the delivered messages by id (feedbackIds), so exactly
      // those are retired. Its 80-character text preview is used only when an
      // older backend sends no ids.
      const ack: string = event.detail.message || '';
      retireDeliveredFeedback(ackConvId, ack, event.detail.feedbackIds);
      // The chip is a single shared slot — only the viewed conversation lights it.
      if (ackConvId === currentConversationId) {
        setFeedbackStatus('delivered');
        // After 4s, settle on what is still waiting rather than always idle:
        // an ack can retire only part of the queue, and feedback sent in the
        // meantime has already moved the chip off 'delivered'.
        if (deliveredTimerRef.current) clearTimeout(deliveredTimerRef.current);
        deliveredTimerRef.current = setTimeout(() => setFeedbackStatus(prev => (
          prev !== 'delivered' ? prev
            : hasRetainedFeedback(liveConversationIdRef.current) ? 'queued' : 'idle'
        )), 4000);
      }
    };
    document.addEventListener('feedbackDelivered', handleDelivered as unknown as EventListener);
    return () => document.removeEventListener('feedbackDelivered', handleDelivered as unknown as EventListener);
  }, [currentConversationId]);

  // Listen for WebSocket-level acknowledgment (feedback reached server queue)
  useEffect(() => {
    const feedbackWs = (window as any).feedbackWebSocket;
    if (!feedbackWs?.ws) return;

    const wsHandler = (event: MessageEvent) => {
      try {
        const data = JSON.parse(event.data);
        if (data.type === 'feedback_status') {
          console.log('📝 FEEDBACK: WebSocket ack received:', data.status, data.message);
          // The singleton socket follows whichever conversation streamed most
          // recently, so an ack can arrive for a conversation the user has
          // already left; the shared chip must not light for that one.
          if (data.conversation_id && data.conversation_id !== currentConversationId) return;
          if (data.status === 'queued') {
            // Monitor picked it up from the queue — awaiting model injection
            setFeedbackStatus('queued');
          }
          // 'delivered' is ONLY set by the SSE feedbackDelivered event,
          // which fires when feedback is actually in the conversation.
        }
      } catch { /* ignore non-JSON */ }
    };

    const ws = feedbackWs.ws as WebSocket;
    ws.addEventListener('message', wsHandler);
    return () => ws.removeEventListener('message', wsHandler);
  }, [isCurrentlyStreaming, currentConversationId]);

  // The watcher resubmitted feedback a turn never consumed. Presentation only:
  // FeedbackRecoveryWatcher owns the recovery and fires for conversations the
  // user is not looking at too, so the chip must ignore those.
  useEffect(() => {
    const handleResubmitted = (event: CustomEvent) => {
      if (event.detail?.conversationId !== currentConversationId) return;
      setFeedbackStatus('resubmitting');
    };
    document.addEventListener(FEEDBACK_RESUBMITTED_EVENT, handleResubmitted as unknown as EventListener);
    return () => document.removeEventListener(FEEDBACK_RESUBMITTED_EVENT, handleResubmitted as unknown as EventListener);
  }, [currentConversationId]);

  // Re-derive the status chip. PRESENTATION ONLY — recovery of feedback a turn
  // never consumed lives in FeedbackRecoveryWatcher, which watches every
  // conversation rather than the viewed one. A recovery here could only ever
  // fire for whatever is on screen, so a turn that stranded feedback while the
  // user was elsewhere was recovered on navigating BACK, firing an unexpected
  // turn on arrival.
  useEffect(() => {
    // Retention is per conversation, so this asks only about the one on screen.
    const retainedHere = hasRetainedFeedback(currentConversationId);
    const switched = feedbackChipConvRef.current !== currentConversationId;
    feedbackChipConvRef.current = currentConversationId;
    // A switch ALWAYS re-derives the chip. Previously the only reset required
    // !isCurrentlyStreaming, so switching into a streaming conversation left
    // the previous one's 'queued'/'resubmitting' text on screen with no path
    // back to idle for the rest of the session.
    if (switched || (!isCurrentlyStreaming && !retainedHere)) {
      setFeedbackStatus(retainedHere ? 'queued' : 'idle');
    }
  }, [isCurrentlyStreaming, currentConversationId]);

  // Listen for throttling errors from chatApi
  useEffect(() => {
    const handleThrottlingError = (event: CustomEvent) => {
      if (event.detail.conversation_id && event.detail.conversation_id !== currentConversationId) {
        return;
      }
      console.log('Throttling error received:', event.detail);
      setThrottlingError(event.detail);
    };

    document.addEventListener('throttlingError', handleThrottlingError as unknown as EventListener);
    return () => document.removeEventListener('throttlingError', handleThrottlingError as unknown as EventListener);
  }, [currentConversationId]);

  // Clear throttling error when streaming starts
  useEffect(() => {
    if (streamingConversations.has(currentConversationId)) {
      setThrottlingError(null);
    }
  }, [streamingConversations, currentConversationId]);

  // Check if the last message suggests continuation is needed
  useEffect(() => {
    const lastMessage = currentMessages[currentMessages.length - 1];
    if (lastMessage?.role === 'assistant' && lastMessage.content) {
      const isIncomplete = detectIncompleteResponse(lastMessage.content);
      setShowContinueButton(isIncomplete && !streamingConversations.has(currentConversationId));
    } else {
      setShowContinueButton(false);
    }
  }, [currentMessages, streamingConversations, currentConversationId]);

  // Save/restore draft text and clear images when conversation changes
  useEffect(() => {
    const prevId = prevConversationIdRef.current || currentConversationId;

    // Skip the first run where prevId is undefined
    if (prevConversationIdRef.current === undefined) {
      prevConversationIdRef.current = currentConversationId;
      return;
    }

    // Save the current editor content as a draft for the conversation we're leaving
    if (prevId && prevId !== currentConversationId && editorRef.current) {
      const currentContent = editorRef.current.innerHTML;
      if (currentContent && currentContent.trim()) {
        draftsRef.current.set(prevId, currentContent);
      } else {
        draftsRef.current.delete(prevId);
      }
    }

    // Clear images for the new conversation
    setAttachedImages([]);

    // Restore draft for the conversation we're switching to, or clear.
    // A pending composer injection (resume/branch pickup message) wins over
    // the saved draft — it was explicitly requested by a user action and
    // must survive the restore that would otherwise clobber it.
    if (editorRef.current) {
      const pendingInject = pendingInjectRef.current.get(currentConversationId);
      if (pendingInject != null) {
        pendingInjectRef.current.delete(currentConversationId);
        const savedDraft = draftsRef.current.get(currentConversationId);
        if (pendingInject.preserveExisting && savedDraft && savedDraft.trim()) {
          // Returned text (a held message handed back) must not delete the
          // draft the user left here.  Restore the draft first, then append.
          editorRef.current.innerHTML = savedDraft;
          const existing = editorRef.current.textContent || '';
          editorRef.current.textContent = existing
            ? `${existing}\n\n${pendingInject.text}`
            : pendingInject.text;
        } else {
          editorRef.current.textContent = pendingInject.text;
        }
        editorRef.current.focus();
        setInputValue(editorRef.current.textContent || '');
      } else {
        const savedDraft = draftsRef.current.get(currentConversationId);
        editorRef.current.innerHTML = savedDraft || '';
        // Sync inputValue state with restored content
        const { text } = serializeEditorContent();
        setInputValue(text);
      }
    }

    // The editor now holds the new conversation's draft (or nothing) —
    // re-point the compose anchor accordingly.
    composeAnchorRef.current =
      (editorRef.current?.textContent || '').trim() ? currentConversationId : null;

    prevConversationIdRef.current = currentConversationId;
  }, [currentConversationId]);

  // Composer injection — external surfaces (Backlog Browser resume, seam
  // ribbon, branch pickup) drop text into the composer, focused but never
  // auto-sent.  Applied immediately when the target conversation is already
  // current; otherwise stashed for the conversation-switch effect above.
  useEffect(() => {
    const handleInject = (event: CustomEvent<ComposerInjectDetail>) => {
      const detail = event.detail;
      if (!detail?.conversationId || typeof detail.text !== 'string') return;
      if (detail.conversationId === currentConversationId) {
        if (editorRef.current) {
          const existing = editorRef.current.textContent || '';
          editorRef.current.textContent = (detail.preserveExisting && existing.trim())
            ? `${existing}\n\n${detail.text}`
            : detail.text;
          editorRef.current.focus();
          setInputValue(editorRef.current.textContent || '');
        } else {
          setInputValue(detail.text);
        }
      } else {
        // Merge rather than overwrite: two holds for the same absent
        // conversation must not silently discard the first one's text.
        const prior = pendingInjectRef.current.get(detail.conversationId);
        const merged = (prior && detail.preserveExisting)
          ? `${prior.text}\n\n${detail.text}`
          : detail.text;
        pendingInjectRef.current.set(detail.conversationId, {
          text: merged, preserveExisting: detail.preserveExisting,
        });
      }
    };
    document.addEventListener(COMPOSER_INJECT_EVENT, handleInject as unknown as EventListener);
    return () => document.removeEventListener(COMPOSER_INJECT_EVENT, handleInject as unknown as EventListener);
  }, [currentConversationId]);

  // Process image files (from file input or drag-drop)
  const processImageFiles = useCallback(async (files: FileList | null) => {
    if (!files || files.length === 0) return;

    const maxSize = 5 * 1024 * 1024; // 5MB limit
    const maxImages = 5;

    if (attachedImages.length + files.length > maxImages) {
      message.warning(`Maximum ${maxImages} images allowed`);
      return;
    }

    const validImageTypes = ['image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/svg+xml'];
    const newImages: ImageAttachment[] = [];

    for (const file of Array.from(files)) {
      if (!validImageTypes.includes(file.type)) {
        message.error(`Unsupported image type: ${file.type}`);
        continue;
      }

      if (file.size > maxSize) {
        message.error(`Image ${file.name} exceeds 5MB limit`);
        continue;
      }

      try {
        const base64 = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(reader.result as string);
          reader.onerror = reject;
          reader.readAsDataURL(file);
        });

        const isSvg = file.type === 'image/svg+xml';

        // SVGs are always rasterized to PNG (LLM vision APIs only accept
        // raster formats).  Raster images are resized when the long edge
        // exceeds the model's processing limit (1568px).
        const { resized, finalWidth, finalHeight } = await new Promise<{
          resized: string; finalWidth: number; finalHeight: number;
        }>((resolve) => {
          const img = new Image();
          img.onload = () => {
            const MAX_EDGE = 1568;
            // SVGs may report 0×0 when they lack explicit dimensions
            const w = img.width || (isSvg ? 1024 : 0);
            const h = img.height || (isSvg ? 1024 : 0);
            if (!isSvg && w <= MAX_EDGE && h <= MAX_EDGE) {
              resolve({ resized: base64, finalWidth: w, finalHeight: h });
              return;
            }
            const scale = Math.max(w, h) > MAX_EDGE
              ? MAX_EDGE / Math.max(w, h)
              : 1;
            const canvas = document.createElement('canvas');
            canvas.width = Math.round(w * scale);
            canvas.height = Math.round(h * scale);
            const ctx = canvas.getContext('2d')!;
            ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
            // Use same media type; fall back to PNG for non-lossy formats
            const outputType = file.type === 'image/jpeg' ? 'image/jpeg' : 'image/png';
            const quality = file.type === 'image/jpeg' ? 0.85 : undefined;
            resolve({
              resized: canvas.toDataURL(outputType, quality),
              finalWidth: canvas.width,
              finalHeight: canvas.height,
            });
          };
          img.onerror = () => resolve({ resized: base64, finalWidth: 0, finalHeight: 0 });
          img.src = base64;
        });

        const imageAttachment: ImageAttachment = {
          id: uuidv4(),
          filename: file.name,
          data: resized.split(',')[1],
          mediaType: isSvg ? 'image/png' : file.type as 'image/png' | 'image/jpeg' | 'image/gif' | 'image/webp',
          size: file.size,
          width: finalWidth || undefined,
          height: finalHeight || undefined,
        };

        newImages.push(imageAttachment);
      } catch (error) {
        message.error(`Failed to process ${file.name}`);
      }
    }

    if (newImages.length > 0) {
      setAttachedImages(prev => [...prev, ...newImages]);

      // Insert images at cursor position in the editor
      if (editorRef.current) {
        const selection = window.getSelection();
        let range: Range;

        // Check if selection is within our editor
        if (selection && selection.rangeCount > 0) {
          const currentRange = selection.getRangeAt(0);
          if (editorRef.current.contains(currentRange.commonAncestorContainer)) {
            range = currentRange;
          } else {
            // Selection not in editor, append at end
            range = document.createRange();
            range.selectNodeContents(editorRef.current);
            range.collapse(false);
          }
        } else {
          // No selection, append at end
          range = document.createRange();
          range.selectNodeContents(editorRef.current);
          range.collapse(false);
        }

        // Insert each image
        for (const img of newImages) {
          const imgElement = document.createElement('img');
          imgElement.src = `data:${img.mediaType};base64,${img.data}`;
          imgElement.dataset.imageId = img.id;
          imgElement.style.cssText = 'max-height: 100px; max-width: 150px; border-radius: 6px; margin: 0 4px; vertical-align: middle; cursor: pointer;';
          imgElement.contentEditable = 'false';
          imgElement.draggable = false;

          range.insertNode(imgElement);
          range.setStartAfter(imgElement);
          range.setEndAfter(imgElement);
        }

        // Restore focus and cursor position
        selection?.removeAllRanges();
        selection?.addRange(range);
        editorRef.current.focus();
      }
    }
  }, [attachedImages.length, supportsVision]);

  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    if (e.dataTransfer.types.includes('Files')) {
      setIsDraggingOver(true);
    }
  }, []);

  // Map file extensions to language identifiers for code blocks
  const getLanguageFromFilename = useCallback((filename: string): string => {
    const ext = filename.split('.').pop()?.toLowerCase() || '';
    const langMap: Record<string, string> = {
      js: 'javascript', jsx: 'jsx', ts: 'typescript', tsx: 'tsx',
      py: 'python', rb: 'ruby', rs: 'rust', go: 'go', java: 'java',
      kt: 'kotlin', swift: 'swift', c: 'c', cpp: 'cpp', h: 'c', hpp: 'cpp',
      cs: 'csharp', php: 'php', scala: 'scala', sh: 'bash', bash: 'bash',
      zsh: 'bash', fish: 'fish', ps1: 'powershell', bat: 'batch',
      sql: 'sql', html: 'html', htm: 'html', css: 'css', scss: 'scss',
      less: 'less', xml: 'xml', json: 'json', yaml: 'yaml', yml: 'yaml',
      toml: 'toml', ini: 'ini', cfg: 'ini', conf: 'conf',
      md: 'markdown', mdx: 'mdx', txt: '', log: '',
      dockerfile: 'dockerfile', makefile: 'makefile',
      gradle: 'gradle', groovy: 'groovy', lua: 'lua', r: 'r',
      dart: 'dart', ex: 'elixir', exs: 'elixir', erl: 'erlang',
      hs: 'haskell', ml: 'ocaml', clj: 'clojure', vim: 'vim',
      tf: 'hcl', hcl: 'hcl', proto: 'protobuf', graphql: 'graphql',
      vue: 'vue', svelte: 'svelte',
    };
    return langMap[ext] ?? '';
  }, []);

  const isTextFile = useCallback((file: File): boolean => {
    if (file.type.startsWith('text/')) return true;
    if (file.type === 'application/json' || file.type === 'application/xml') return true;
    if (file.type === 'application/javascript' || file.type === 'application/typescript') return true;
    if (file.type === 'application/rtf' || file.type === 'text/rtf') return true;
    // Many code files have empty MIME type — check extension
    const ext = file.name.split('.').pop()?.toLowerCase() || '';
    const codeExts = new Set([
      'js', 'jsx', 'ts', 'tsx', 'py', 'rb', 'rs', 'go', 'java', 'kt', 'swift', 'c', 'cpp',
      'h', 'hpp', 'cs', 'php', 'scala', 'sh', 'bash', 'zsh', 'sql', 'html', 'htm', 'css',
      'scss', 'less', 'xml', 'json', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'conf', 'md',
      'mdx', 'txt', 'log', 'gradle', 'groovy', 'lua', 'r', 'dart', 'ex', 'exs', 'erl',
      'hs', 'ml', 'clj', 'vim', 'tf', 'hcl', 'proto', 'graphql', 'vue', 'svelte',
      'makefile', 'dockerfile', 'bat', 'ps1', 'fish', 'rtf',
      'ipynb', 'diff', 'patch', 'drawio', 'plist',
    ]);
    if (codeExts.has(ext)) return true;
    // Check for extensionless known filenames
    const knownFiles = new Set([
      'Makefile', 'Dockerfile', 'Gemfile', 'Rakefile',
      '.gitignore', '.gitattributes', '.dockerignore', '.editorconfig',
      '.env', '.npmrc', '.prettierrc', '.eslintrc',
    ]);
    return knownFiles.has(file.name);
  }, []);

  const [documentExtensions, setDocumentExtensions] = useState<Set<string>>(
    () => new Set(['pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'pcap', 'pcapng', 'cap', 'zip',
      'tar', 'tgz', 'tbz', 'tbz2', 'txz', 'gz', 'bz2', 'xz'])
  );

  useEffect(() => {
    fetch('/api/extract-document/supported-types')
      .then(r => r.ok ? r.json() : null)
      .then(data => {
        if (data?.extensions?.length) {
          setDocumentExtensions(new Set(data.extensions));
        }
      })
      .catch(() => { /* keep the hardcoded default */ });
  }, []);

  const DOCUMENT_EXTENSIONS = documentExtensions;

  const isDocumentFile = useCallback((file: File): boolean => {
    const ext = file.name.split('.').pop()?.toLowerCase() || '';
    return DOCUMENT_EXTENSIONS.has(ext);
  }, [DOCUMENT_EXTENSIONS]);

  // Upload a document to the backend for text extraction, then insert the
  // extracted text into the editor as a fenced block.
  const processDocumentFiles = useCallback(async (files: File[]) => {
    for (const file of files) {
      try {
        message.loading({ content: `Extracting text from ${file.name}…`, key: `doc-${file.name}`, duration: 0 });
        const formData = new FormData();
        formData.append('file', file);
        const resp = await fetch('/api/extract-document', { method: 'POST', body: formData });
        if (!resp.ok) {
          const err = await resp.json().catch(() => ({}));
          message.error(err.message || `Failed to extract text from ${file.name}`);
          message.destroy(`doc-${file.name}`);
          continue;
        }
        const result = await resp.json();
        const ext = file.name.split('.').pop()?.toLowerCase() || '';

        if (result.text) {
          const doc: DocumentAttachment = {
            id: uuidv4(),
            filename: result.filename,
            text: result.text,
            type: ext,
            chars: result.chars || result.text.length,
          };
          setAttachedDocuments(prev => [...prev, doc]);
          message.success({ content: `Extracted text from ${file.name}`, key: `doc-${file.name}` });
        } else if (result.images && result.images.length > 0) {
          if (!supportsVision) {
            message.warning({
              content: `${file.name} appears to be a scanned document. ` +
                `Switch to a vision-capable model to analyze its ${result.images.length} page(s).`,
              key: `doc-${file.name}`,
            });
            continue;
          }
          const pageImages: ImageAttachment[] = result.images.map((img: any) => ({
            data: img.data,
            mediaType: img.mediaType as ImageAttachment['mediaType'],
            filename: `${result.filename} p${img.page}`,
            width: img.width,
            height: img.height,
          }));
          const doc: DocumentAttachment = {
            id: uuidv4(),
            filename: result.filename,
            text: '',
            type: ext,
            chars: 0,
            pageImages,
          };
          setAttachedDocuments(prev => [...prev, doc]);
          message.success({ content: `Extracted ${pageImages.length} page image(s) from ${file.name}`, key: `doc-${file.name}` });
        } else {
          message.warning({ content: `No content could be extracted from ${file.name}`, key: `doc-${file.name}` });
        }
      } catch (err) {
        message.error({ content: `Failed to process ${file.name}`, key: `doc-${file.name}` });
      }
    }
  }, [supportsVision]);

  // Route a batch of files -- from the attach button or a drop -- to the
  // right attachment path: images into the editor, text/code files into
  // document chips, extractable documents to the backend.  One function so
  // the button cannot accept less than a drop does: the button path used to
  // route only images and extractable documents, so a .md or .json chosen
  // in the picker was discarded without a message.
  const ingestFiles = useCallback(async (files: FileList | File[]) => {
    if (!files.length) return;

    const imageFiles: File[] = [];
    const textFiles: File[] = [];
    const documentFiles: File[] = [];
    const unknownFiles: File[] = [];
    const unsupported: string[] = [];

    for (let i = 0; i < files.length; i++) {
      const file = files[i];

      // Folders appear as size-0 entries with no type or a generic type
      if (file.size === 0 && (!file.type || file.type === 'application/x-directory')) {
        message.warning('Folder drops are not supported — drop individual files instead');
        continue;
      }

      if (file.type.startsWith('image/')) {
        imageFiles.push(file);
      } else if (isTextFile(file)) {
        textFiles.push(file);
      } else if (isDocumentFile(file)) {
        documentFiles.push(file);
      } else {
        unknownFiles.push(file);
      }
    }

    // Handle image files through existing flow
    if (imageFiles.length > 0) {
      if (!supportsVision) {
        message.warning('Current model does not support image attachments');
      } else {
        const dt = new DataTransfer();
        imageFiles.forEach(f => dt.items.add(f));
        await processImageFiles(dt.files);
      }
    }

    const MAX_TEXT_SIZE = 5 * 1024 * 1024; // 5 MB
    const warnTooLarge = (file: File) =>
      message.warning(`${file.name} is too large (${(file.size / 1024 / 1024).toFixed(1)} MB, limit 5 MB)`);
    const attachText = (file: File, content: string) => {
      const ext = file.name.split('.').pop()?.toLowerCase() || '';
      const doc: DocumentAttachment = {
        id: uuidv4(),
        filename: file.name,
        text: content,
        type: ext || 'txt',
        chars: content.length,
      };
      // Skip duplicates (same filename and content length)
      const isDupe = attachedDocuments.some(d => d.filename === file.name && d.chars === content.length);
      if (isDupe) {
        message.info(`${file.name} is already attached`);
        return;
      }
      setAttachedDocuments(prev => [...prev, doc]);
    };

    // Handle text/code files as document chips
    for (const file of textFiles) {
      if (file.size > MAX_TEXT_SIZE) {
        warnTooLarge(file);
        continue;
      }
      try {
        attachText(file, await file.text());
      } catch (err) {
        message.error(`Failed to read ${file.name}`);
      }
    }

    // Last resort for a name no rule above recognised (no extension, or an
    // extension on no list): attach it when its content is text only.
    for (const file of unknownFiles) {
      try {
        const verdict = await readUnknownFileAsText(file, MAX_TEXT_SIZE);
        if (verdict.kind === 'text') attachText(file, verdict.text);
        else if (verdict.kind === 'too_large') warnTooLarge(file);
        else unsupported.push(file.name);
      } catch {
        // Unreadable: a folder that reports a size, a file that has gone.
        unsupported.push(file.name);
      }
    }

    // Handle document files — upload to backend for text extraction
    if (documentFiles.length > 0) {
      await processDocumentFiles(documentFiles);
    }

    if (unsupported.length > 0) {
      message.warning(`Unsupported file type${unsupported.length > 1 ? 's' : ''}: ${unsupported.join(', ')}`);
    }
  }, [supportsVision, processImageFiles, isTextFile, isDocumentFile, getLanguageFromFilename, processDocumentFiles]);

  // Serialize editor content to text with image markers and extract image order
  const serializeEditorContent = useCallback((): { text: string; orderedImages: ImageAttachment[]; } => {
    if (!editorRef.current) return { text: '', orderedImages: [] };

    const orderedImages: ImageAttachment[] = [];
    let text = '';

    const processNode = (node: Node) => {
      if (node.nodeType === Node.TEXT_NODE) {
        text += node.textContent || '';
      } else if (node.nodeType === Node.ELEMENT_NODE) {
        const element = node as HTMLElement;

        if (element.tagName === 'IMG') {
          const imageId = element.dataset.imageId;
          const image = attachedImages.find(img => img.id === imageId);
          if (image) {
            orderedImages.push(image);
            text += `<image${orderedImages.length}>`;
          }
        } else if (element.tagName === 'BR') {
          text += '\n';
        } else if (element.tagName === 'DIV' || element.tagName === 'P') {
          // Block elements add newlines
          if (text.length > 0 && !text.endsWith('\n')) {
            text += '\n';
          }
          element.childNodes.forEach(processNode);
          if (!text.endsWith('\n')) {
            text += '\n';
          }
        } else {
          element.childNodes.forEach(processNode);
        }
      }
    };

    editorRef.current.childNodes.forEach(processNode);

    // Trim trailing newlines
    text = text.replace(/\n+$/, '');

    return { text, orderedImages };
  }, [attachedImages]);

  // Update inputValue when editor content changes
  const handleInput = useCallback(() => {
    const { text } = serializeEditorContent();
    setInputValue(text);
    // Anchor the composition to the conversation it started in. If a
    // non-interactive switch (recovery fallback, project-switch restore)
    // moves currentConversationId before the user submits, handleSend
    // detects the mismatch and refuses to post into the wrong conversation.
    if (text.trim()) {
      if (!composeAnchorRef.current) composeAnchorRef.current = currentConversationId;
    } else {
      composeAnchorRef.current = null;
    }
  }, [serializeEditorContent, currentConversationId]);

  const transcribeRecording = useCallback(async (
    blob: Blob,
    targetConversationId: string,
    filename?: string,
  ) => {
    if (!blob.size) {
      setVoiceState('idle');
      return;
    }

    setVoiceState('transcribing');
    setVoiceConversationId(targetConversationId);
    const loadingKey = `voice-transcription-${targetConversationId}`;
    const label = filename ? `Transcribing ${filename} locally` : 'Transcribing locally';
    const controller = new AbortController();
    transcriptionAbortRef.current = controller;
    let jobId: string | null = null;
    // Before the upload returns there is no job to cancel; abort the request.
    const cancel = () => {
      if (jobId) void cancelTranscriptionJob(jobId);
      else controller.abort();
    };
    const showProgress = (detail: string) => message.loading({
      content: (
        <span>
          {label}{detail}
          <a onClick={cancel} style={{ marginLeft: 10 }}>Cancel</a>
        </span>
      ),
      key: loadingKey,
      duration: 0,
    });
    showProgress('…');

    const extension = blob.type.includes('ogg')
      ? 'ogg'
      : blob.type.includes('mp4')
        ? 'mp4'
        : 'webm';

    try {
      const job = await runTranscriptionJob(blob, filename || `recording.${extension}`, {
        signal: controller.signal,
        onProgress: snapshot => {
          jobId = snapshot.job_id;
          showProgress(
            snapshot.cancel_requested ? ' — cancelling…'
              : snapshot.state === 'queued' ? ' — preparing…'
                : ` — ${Math.round(snapshot.progress * 100)}%`,
          );
        },
      });

      if (job.state === 'cancelled') {
        message.info({ content: 'Transcription cancelled', key: loadingKey });
        return;
      }
      if (job.state === 'error') {
        throw new Error(job.error || 'Voice transcription failed');
      }

      const spoken = job.text || '';
      if (!spoken.trim()) {
        message.info({ content: 'No speech detected', key: loadingKey });
        return;
      }
      // A file's transcript carries a one-line header naming its source, so
      // several dropped files stay distinguishable.  Dictation goes in bare.
      const text = filename ? formatFileTranscript(filename, spoken) : spoken;

      // A long job can finish after the user has moved to another
      // conversation.  Keep the transcript for the conversation it was
      // started in: the composer-inject channel applies it on return.
      if (liveConversationIdRef.current !== targetConversationId) {
        dispatchComposerInject(targetConversationId, text, { preserveExisting: true });
        message.success({
          content: `${filename || 'Transcription'} finished; the text is waiting in the composer of the conversation it was started in.`,
          key: loadingKey,
          duration: 6,
        });
        return;
      }

      if (
        editorRef.current
        && insertTranscript(editorRef.current, text, recordingRangeRef.current, { block: Boolean(filename) })
      ) {
        handleInput();
        message.success({ content: 'Transcription added', key: loadingKey });
      } else {
        message.info({ content: 'No speech detected', key: loadingKey });
      }
    } catch (error) {
      // Cancelled during upload, or unmounted: polling stopped and the job
      // (if any) was cancelled.  Close the toast rather than leave it spinning.
      if (controller.signal.aborted) {
        message.destroy(loadingKey);
        return;
      }
      message.error({
        content: error instanceof Error ? error.message : 'Voice transcription failed',
        key: loadingKey,
      });
    } finally {
      if (transcriptionAbortRef.current === controller) transcriptionAbortRef.current = null;
      recordingRangeRef.current = null;
      recordingConversationRef.current = null;
      setVoiceState('idle');
      setVoiceConversationId(null);
    }
  }, [handleInput]);

  // Install the local transcription dependency on first use.  Shared by the
  // microphone and by dropped audio files.  On success voiceState is left at
  // 'installing' for the caller to move on; on failure it returns to 'idle'.
  const ensureTranscriptionBackend = useCallback(async (): Promise<boolean> => {
    setVoiceState('installing');
    const loadingKey = 'voice-backend-install';
    message.loading({
      content: 'Installing local transcription support…',
      key: loadingKey,
      duration: 0,
    });
    try {
      const response = await fetch('/api/transcribe/install', { method: 'POST' });
      if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        throw new Error(error.detail || 'Unable to install local transcription support');
      }
      const status = await response.json();
      setVoiceStatus(prev => ({ ...(prev || {}), available: true }));
      message.success({
        content: status.installed
          ? 'Local transcription installed'
          : 'Local transcription is ready',
        key: loadingKey,
      });
      return true;
    } catch (error) {
      setVoiceState('idle');
      message.error({
        content: error instanceof Error
          ? error.message
          : 'Unable to install local transcription support',
        key: loadingKey,
      });
      return false;
    }
  }, []);

  const startVoiceRecording = useCallback(async () => {
    if (voiceState !== 'idle' || voiceStatus === null) {
      return;
    }

    if (typeof MediaRecorder === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
      message.error('Microphone recording is not supported in this browser or context');
      return;
    }

    if (!voiceStatus.available && !(await ensureTranscriptionBackend())) {
      return;
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const mimeType = chooseRecordingMimeType();
      const recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
      const chunks: BlobPart[] = [];
      const targetConversationId = currentConversationId;

      microphoneStreamRef.current = stream;
      mediaRecorderRef.current = recorder;
      recordingConversationRef.current = targetConversationId;
      recordingRangeRef.current = editorRef.current
        ? captureEditorRange(editorRef.current)
        : null;

      recorder.ondataavailable = event => {
        if (event.data.size > 0) chunks.push(event.data);
      };
      recorder.onstop = () => {
        const recordingType = recorder.mimeType || mimeType || 'audio/webm';
        stream.getTracks().forEach(track => track.stop());
        microphoneStreamRef.current = null;
        mediaRecorderRef.current = null;
        void transcribeRecording(new Blob(chunks, { type: recordingType }), targetConversationId);
      };
      recorder.onerror = () => {
        stream.getTracks().forEach(track => track.stop());
        microphoneStreamRef.current = null;
        mediaRecorderRef.current = null;
        setVoiceState('idle');
        message.error('Microphone recording failed');
      };

      recorder.start();
      setVoiceState('recording');
      setVoiceConversationId(targetConversationId);
    } catch (error) {
      setVoiceState('idle');
      message.error(
        error instanceof DOMException && error.name === 'NotAllowedError'
          ? 'Microphone permission was denied'
          : 'Unable to access the microphone',
      );
    }
  }, [currentConversationId, ensureTranscriptionBackend, transcribeRecording, voiceState, voiceStatus]);

  const stopVoiceRecording = useCallback(() => {
    const recorder = mediaRecorderRef.current;
    if (recorder?.state === 'recording') {
      setVoiceState('transcribing');
      recorder.stop();
    }
  }, []);

  // Transcribe dropped or picked audio files (.m4a, .wav) through the same
  // local route the microphone uses, inserting each transcript at the
  // composer cursor in the order the files arrived.  No microphone or
  // MediaRecorder is involved, so this works where recording does not.
  const transcribeAudioFiles = useCallback(async (files: File[]) => {
    if (!files.length) return;
    if (voiceState !== 'idle') {
      message.warning('Local transcription is busy; add the audio again when it finishes');
      return;
    }

    const maxBytes = voiceStatus?.max_bytes || MAX_TRANSCRIPTION_BYTES;
    const accepted: File[] = [];
    for (const file of files) {
      if (file.size === 0) {
        message.warning(`${file.name} is empty`);
      } else if (file.size > maxBytes) {
        message.warning(
          `${file.name} is too large to transcribe (${formatByteSize(file.size)}, limit ${formatByteSize(maxBytes)})`,
        );
      } else {
        accepted.push(file);
      }
    }
    if (!accepted.length) return;

    // voiceStatus is null until the status probe answers; the install
    // endpoint reports an already-present backend without reinstalling.
    if (!voiceStatus?.available && !(await ensureTranscriptionBackend())) {
      return;
    }

    const targetConversationId = currentConversationId;
    for (const file of accepted) {
      recordingRangeRef.current = editorRef.current
        ? captureEditorRange(editorRef.current)
        : null;
      const uploadType = transcribableAudioType(file) || file.type;
      await transcribeRecording(
        new Blob([file], { type: uploadType }),
        targetConversationId,
        file.name,
      );
    }
  }, [currentConversationId, ensureTranscriptionBackend, transcribeRecording, voiceState, voiceStatus]);

  // Every file entry point -- the attach button and a drop -- routes
  // through here: audio to local transcription, everything else to
  // ingestFiles.  One router so the two entry points cannot diverge.
  const routeIncomingFiles = useCallback(async (files: FileList | File[]) => {
    const { audio, other } = partitionAudioFiles(files);
    if (other.length) await ingestFiles(other);
    if (audio.length) await transcribeAudioFiles(audio);
  }, [ingestFiles, transcribeAudioFiles]);

  const handleFileSelect = useCallback(async (event: React.ChangeEvent<HTMLInputElement>) => {
    const files = event.target.files;
    if (files && files.length > 0) await routeIncomingFiles(files);
    // Reset file input so same file can be selected again
    if (fileInputRef.current) fileInputRef.current.value = '';
  }, [routeIncomingFiles]);

  const handleDrop = useCallback(async (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDraggingOver(false);
    await routeIncomingFiles(e.dataTransfer.files);
  }, [routeIncomingFiles]);

  useEffect(() => () => {
    transcriptionAbortRef.current?.abort();
    const recorder = mediaRecorderRef.current;
    if (recorder) {
      recorder.onstop = null;
      if (recorder.state === 'recording') recorder.stop();
    }
    microphoneStreamRef.current?.getTracks().forEach(track => track.stop());
  }, []);

  // Remove an inline image element from the editor and clean up state
  const removeImageElement = useCallback((imgElement: HTMLElement) => {
    const imageId = imgElement.dataset.imageId;
    if (imageId) {
      setAttachedImages(prev => prev.filter(img => img.id !== imageId));
    }
    imgElement.remove();
    // Re-sync input value after DOM change
    requestAnimationFrame(() => {
      handleInput();
    });
  }, [handleInput]);

  // Send feedback to running tools
  const sendToolFeedback = useCallback(async () => {
    if (!inputValue.trim() || isSendingFeedback) return;

    const feedbackText = inputValue.trim();
    setIsSendingFeedback(true);

    try {
      // Deliberately NO placeholder message in the transcript. Inserting a
      // human message mid-stream lands it between the original question and
      // the assistant's (not-yet-committed) response — two consecutive
      // "You:" blocks, which flags the first as unanswered. The backend
      // renders "📝 Feedback received:" inline at the actual injection
      // point; the status chip above the input tracks queued/delivered.
      // Use the global WebSocket if available
      const feedbackWebSocket = (window as any).feedbackWebSocket;
      let sent = false;
      // One id for this message across both send attempts; the delivery ack
      // returns it and the retention store retires by it.
      const feedbackId = newFeedbackId();
      if (feedbackWebSocket) {
        const toolId = currentToolId || 'streaming_tool';
        // The singleton follows whichever conversation most recently started
        // streaming — rebind if it's pointed at a different conversation.
        if (feedbackWebSocket['conversationId'] !== currentConversationId) {
          try {
            await feedbackWebSocket.connect(currentConversationId);
            (window as any).feedbackWebSocketReady = true;
          } catch (e) {
            console.warn('🔄 FEEDBACK: Rebind to current conversation failed:', e);
          }
        }
        sent = feedbackWebSocket.sendFeedback(toolId, feedbackText, feedbackId) === true;
        if (!sent) {
          // The socket can die silently mid-stream (idle timeout, server
          // restart, reload race) — nothing tells the user until they try
          // to send. One reconnect attempt before reporting failure.
          try {
            await feedbackWebSocket.connect(currentConversationId);
            (window as any).feedbackWebSocketReady = true;
            sent = feedbackWebSocket.sendFeedback(toolId, feedbackText, feedbackId) === true;
          } catch (reconnectErr) {
            console.error('🔄 FEEDBACK: Reconnect attempt failed:', reconnectErr);
          }
        }
      }

      if (sent) {
        // Retained under this conversation's key so a turn that ends without
        // consuming the text can resubmit it. Keyed rather than a single slot:
        // the slot this replaces was overwritten whenever feedback was sent in
        // a different conversation, discarding the first one's only copy.
        recordSentFeedback(currentConversationId, feedbackText, feedbackId);
        setFeedbackStatus('queued');
        console.log('🔄 FEEDBACK:', feedbackText);

        // Clear the input
        if (editorRef.current) editorRef.current.innerHTML = '';
        setInputValue('');
        draftsRef.current.delete(currentConversationId);
        composeAnchorRef.current = null;

        message.info({
          content: (
            <span>📤 Feedback sent — waiting for delivery confirmation…</span>
          ),
          duration: 2,
          key: 'feedback-sent'
        });
      } else {
        console.error('🔄 FEEDBACK: WebSocket not ready and reconnect failed');
        message.warning({
          content: 'Feedback system unavailable — tools will continue without feedback. Your text is preserved in the input box; resend when a response is active.',
          duration: 3,
          key: 'feedback-unavailable'
        });
      }
    } catch (error) {
      console.error('🔄 FEEDBACK: Error sending feedback:', error);
      message.error('Failed to send feedback');
    } finally {
      setIsSendingFeedback(false);
    }
  }, [inputValue, isSendingFeedback, currentConversationId, currentToolId]);

  const handleSend = useCallback(async () => {
    // COMPOSE-ANCHOR GUARD: the editor text was typed against the
    // conversation recorded in composeAnchorRef. If currentConversationId
    // has moved since — a recovery fallback, a project-switch restore, or
    // any other non-interactive switch racing ahead of the draft-swap
    // effect — submitting now would post the question (and stream its
    // answer) into whichever conversation the switch landed on. Park the
    // text as a draft of the conversation it was composed in instead.
    const composedFor = composeAnchorRef.current;
    if (composedFor && composedFor !== currentConversationId) {
      console.error('🛑 COMPOSE_GUARD: editor text was composed for conversation',
        composedFor, 'but the active conversation is now', currentConversationId,
        '— send blocked, text parked as draft of the source conversation');
      if (editorRef.current) {
        const html = editorRef.current.innerHTML;
        if (html && html.trim()) draftsRef.current.set(composedFor, html);
        editorRef.current.innerHTML = '';
      }
      setInputValue('');
      composeAnchorRef.current = null;
      message.warning('The active conversation changed while you were typing. Your message was saved as a draft of the conversation you wrote it in — switch back to it to send.', 6);
      return;
    }

    // If streaming, send as feedback instead
    if (shouldSendAsFeedback) {
      await sendToolFeedback();
      return;
    }

    const { text, orderedImages } = serializeEditorContent();

    if (!text.trim() && attachedDocuments.length === 0) return;
    if (isSubmitting) return;

    // "/agent <name>" turns a packaged agent on for this conversation and
    // "/agent off" turns it off (design/agent-overlay.md).  AgentBar, below,
    // carries it out; nothing is sent to the model.
    const agentCmd = parseAgentCommand(text);
    if (agentCmd) {
      if (editorRef.current) editorRef.current.innerHTML = '';
      setInputValue('');
      composeAnchorRef.current = null;
      dispatchAgentCommand(currentConversationId, agentCmd);
      return;
    }

    // Check for slash commands before sending as chat
    const slashCmd = parseSlashCommand(text);
    if (slashCmd) {
      // Mint an id for the user's command message so we can anchor any
      // resulting task binding to it (the inline TaskCardInlineTile
      // renders directly under the anchor message).
      const userMessageId = uuidv4();
      const userMessage = {
        id: userMessageId,
        role: 'human' as const,
        content: text,
        _timestamp: Date.now(),
        _isCommandInvocation: true,
      };
      addMessageToConversation(userMessage, currentConversationId);

      // Clear editor after capturing the message
      if (editorRef.current) editorRef.current.innerHTML = '';
      setInputValue('');
      composeAnchorRef.current = null;

      try {
        const result = await dispatchCommand({
          ...slashCmd,
          conversation_id: currentConversationId,
          anchor_message_id: userMessageId,
        });
        // No assistant ack — the inline TaskCardInlineTile is the UI.
        // It renders under the anchor message with its own Run button.

        // If the command created a task binding, notify useTaskBindings
        // so the inline tile picks it up without a reload.
        if (result?.data?.binding_id) {
          window.dispatchEvent(new CustomEvent('task-binding-created'));
        }
      } catch (err: any) {
        message.error(err.message || 'Command failed');
      }
      return;
    }

    // Don't allow sending while streaming
    if (isCurrentlyStreaming) {
      return;
    }

    // CRITICAL: Capture conversation ID before any async operations
    // This ensures responses go to the correct conversation even if user switches
    const targetConversationId = currentConversationId;

    setSubmittingConversationId(targetConversationId);

    // Reset scroll state so auto-scroll works for new messages
    setUserHasScrolled(false);

    try {
      // Give each attached document a path first: the server references the
      // matching project file or writes a copy, and one too large to send
      // inline comes back without its text (design/attachment-handles.md).
      const documents = attachedDocuments.length > 0
        ? await persistAttachments(targetConversationId, attachedDocuments)
        : [];

      // Add user message
      const userMessage = {
        role: 'human' as const,
        content: text,
        _timestamp: Date.now(),
        images: orderedImages.length > 0 ? orderedImages : undefined,
        documents: documents.length > 0 ? documents : undefined,
      };
      addMessageToConversation(userMessage, targetConversationId);
      // What the model receives: the attachments (in full, or as a handle)
      // followed by the typed text.
      const fullContent = contentWithDocuments(userMessage);

      // Clear editor
      if (editorRef.current) editorRef.current.innerHTML = '';
      setInputValue('');
      composeAnchorRef.current = null;
      setAttachedImages([]);
      setAttachedDocuments([]);
      draftsRef.current.delete(targetConversationId);

      // Start streaming
      addStreamingConversation(targetConversationId);

      // Include the new user message in the messages sent to API
      // Use fullContent (with document text prepended) for the API copy
      const apiUserMessage = { ...userMessage, content: fullContent };
      const messagesToSend = [...currentMessages.filter(m => !m.muted), apiUserMessage];

      await send({
        messages: messagesToSend,
        question: fullContent,
        conversationId: targetConversationId,
        images: orderedImages,
        includeReasoning: true,
      });
    } catch (error) {
      console.error('Error sending message:', error);
      removeStreamingConversation(targetConversationId);
    } finally {
      setSubmittingConversationId(null);
    }
  }, [
    shouldSendAsFeedback, sendToolFeedback, serializeEditorContent, isSubmitting,
    isCurrentlyStreaming, currentConversationId, setUserHasScrolled, addMessageToConversation,
    addStreamingConversation, removeStreamingConversation, currentMessages, send, attachedDocuments
  ]);

  // Handle keyboard events - must be after sendToolFeedback and handleSend
  const handleKeyDown = useCallback((e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.metaKey) {
      e.preventDefault();
      if (shouldSendAsFeedback) {
        sendToolFeedback();
      } else {
        handleSend();
      }
      return;
    }

    // Input history (like the CLI): Up in an empty composer recalls the
    // previous message sent in this conversation; Up/Down keep cycling while
    // the recalled text is unedited and the caret is on the first/last line.
    if ((e.key === 'ArrowUp' || e.key === 'ArrowDown')
      && !e.shiftKey && !e.altKey && !e.ctrlKey && !e.metaKey
      && !(e.nativeEvent as any).isComposing) {
      const editor = editorRef.current;
      if (editor) {
        const nav = historyNavRef.current;
        const { text } = serializeEditorContent();
        const browsing = nav.index !== null && text === nav.recalled;
        if (!browsing) nav.index = null;
        const isUp = e.key === 'ArrowUp';
        const empty = text.trim() === '';
        if (empty || (browsing && caretOnBoundaryLine(editor, isUp ? 'first' : 'last'))) {
          const step = stepComposerHistory(
            buildComposerHistory(currentMessages), nav.index, isUp ? 'up' : 'down');
          if (step) {
            e.preventDefault();
            setEditorPlainText(editor, step.text);
            nav.index = step.index;
            nav.recalled = serializeEditorContent().text;
            handleInput();
            return;
          }
        }
      }
    }

    // Conversation jumps: Left in an empty composer goes to the first
    // message; Right in an empty composer, or with the caret at the end of
    // the input, goes to the latest.  Elsewhere the arrows move the caret.
    if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight')
      && !e.shiftKey && !e.altKey && !e.ctrlKey && !e.metaKey
      && !(e.nativeEvent as any).isComposing) {
      const editor = editorRef.current;
      if (editor) {
        const empty = serializeEditorContent().text.trim() === '';
        const isLeft = e.key === 'ArrowLeft';
        if (isLeft ? empty : (empty || caretAtEnd(editor))) {
          e.preventDefault();
          dispatchConversationJump(isLeft ? 'beginning' : 'end');
          return;
        }
      }
    }

    // Handle Backspace / Delete over inline images (contentEditable='false' elements
    // are not natively removable via keyboard in most browsers)
    if (e.key === 'Backspace' || e.key === 'Delete') {
      const sel = window.getSelection();
      if (!sel || sel.rangeCount === 0) return;

      // Case 1: Non-collapsed selection that contains (or is) an image
      if (!sel.isCollapsed) {
        const range = sel.getRangeAt(0);
        const fragment = range.cloneContents();
        const imgs = fragment.querySelectorAll('img[data-image-id]');
        if (imgs.length > 0) {
          // Let the browser delete the range, but also clean up our state
          // We need to find the actual DOM images (not the cloned ones)
          const editor = editorRef.current;
          if (editor) {
            const imageIds = new Set(Array.from(imgs).map(img => (img as HTMLElement).dataset.imageId));
            // After the browser processes the deletion, sync state
            requestAnimationFrame(() => {
              setAttachedImages(prev => prev.filter(img => !imageIds.has(img.id)));
              handleInput();
            });
          }
        }
        return; // let browser handle the range deletion
      }

      // Case 2: Collapsed cursor — check adjacent node
      const { anchorNode, anchorOffset } = sel;
      if (!anchorNode) return;

      let targetImg: HTMLElement | null = null;

      if (anchorNode.nodeType === Node.ELEMENT_NODE) {
        // Cursor is between child nodes of a container (e.g. the editor div itself)
        const children = anchorNode.childNodes;
        if (e.key === 'Backspace' && anchorOffset > 0) {
          const prev = children[anchorOffset - 1] as HTMLElement;
          if (prev?.tagName === 'IMG') targetImg = prev;
        } else if (e.key === 'Delete' && anchorOffset < children.length) {
          const next = children[anchorOffset] as HTMLElement;
          if (next?.tagName === 'IMG') targetImg = next;
        }
      } else if (anchorNode.nodeType === Node.TEXT_NODE) {
        // Cursor is inside a text node — check siblings
        if (e.key === 'Backspace' && anchorOffset === 0) {
          const prev = anchorNode.previousSibling as HTMLElement;
          if (prev?.tagName === 'IMG') targetImg = prev;
        } else if (e.key === 'Delete' && anchorOffset === (anchorNode.textContent?.length || 0)) {
          const next = anchorNode.nextSibling as HTMLElement;
          if (next?.tagName === 'IMG') targetImg = next;
        }
      }

      if (targetImg && targetImg.dataset?.imageId) {
        e.preventDefault();
        removeImageElement(targetImg);
      }
    }
  }, [shouldSendAsFeedback, sendToolFeedback, handleSend, removeImageElement, handleInput,
    serializeEditorContent, currentMessages]);

  return (
    <div
      style={{
        padding: '8px 20px 6px 20px',
        borderTop: isDarkMode ? '1px solid #333' : '1px solid #e0e0e0'
      }}
      onDragOver={handleDragOver}
      onDrop={handleDrop}
      onDragLeave={() => setIsDraggingOver(false)}
    >
      {/* Throttling error display */}
      {throttlingError && (
        <ThrottlingErrorDisplay
          error={throttlingError}
          onDismiss={() => setThrottlingError(null)}
        />
      )}

      {/* Continue button for truncated responses */}
      {showContinueButton && (
        <div style={{ marginBottom: '8px', textAlign: 'center' }}>
          <Button
            type="default"
            onClick={() => {
              const continuePrompt = "Please continue your previous response.";
              if (editorRef.current) {
                editorRef.current.textContent = continuePrompt;
                setInputValue(continuePrompt);
              }
              setShowContinueButton(false);
              handleSend();
            }}
            style={{ background: isDarkMode ? '#111d2c' : '#f0f8ff', borderColor: '#1890ff', color: '#1890ff' }}
            disabled={isCurrentlyStreaming}
          >
            ↗️ Continue Response
          </Button>
        </div>
      )}

      {/* The last answer (or the one streaming) ran at another mode than
          the next question will: said once, here (design/research-modes.md). */}
      <TurnModeNote note={composerNote(currentMessages, currentConversationId, researchMode)} />

      <div style={{
        background: isDraggingOver
          ? (isDarkMode ? 'rgba(24, 144, 255, 0.15)' : 'rgba(24, 144, 255, 0.1)')
          : (isDarkMode ? '#252525' : '#ffffff'),
        borderRadius: '12px',
        padding: '10px 12px',
        border: isDraggingOver
          ? '2px dashed #1890ff'
          : isCurrentlyStreaming
            ? (isDarkMode ? '1px solid #49aa19' : '1px solid #52c41a')
            : (researchBorder(researchMode.rigor)
                ?? (isDarkMode ? '1px solid #333' : '1px solid #e0e0e0')),
        position: 'relative',
        transition: 'all 0.2s'
      }}>
        {/* Non-default research mode: one chip, its × turns it off (design/research-modes.md) */}
        <ResearchComposerReminder mode={researchMode} sources={researchSources} onReset={resetResearch} />
        {/* Attached shadow terminals (design doc §9): what this chat can see / drive */}
        {attachedShadowSessions.length > 0 && (
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 8 }}>
            {attachedShadowSessions.map((s) => (
              <ShadowSessionChip key={s.session_id} session={s} />
            ))}
          </div>
        )}
        {/* The agent running in this chat, if any (design/agent-overlay.md) */}
        <AgentBar projectId={currentProject?.id} conversationId={currentConversationId}
                  pinnedModel={activeModelPin?.scope === 'conversation' ? activeModelPin.model : null}
                  onChange={noteAgentChange} />
        {/* Standing consent grants (design/scope-consent.md D4): what this chat may write without asking */}
        <WriteGrantsChip conversationId={currentConversationId} />
        {/* Document attachment chips */}
        {attachedDocuments.length > 0 && (
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 8 }}>
            {attachedDocuments.map((doc) => (
              <DocumentChip
                key={doc.id}
                doc={doc}
                onRemove={() => setAttachedDocuments(prev => prev.filter(d => d.id !== doc.id))}
              />
            ))}
          </div>
        )}
        {/* Rich text editor with inline images */}
        <div
          ref={editorRef}
          contentEditable
          onInput={handleInput}
          onKeyDown={handleKeyDown}
          onPaste={async (e) => {
            const items = e.clipboardData?.items;
            const imageFiles: File[] = [];
            if (items) {
              for (const item of Array.from(items)) {
                if (item.type.startsWith('image/')) {
                  const file = item.getAsFile();
                  if (file) imageFiles.push(file);
                }
              }
            }

            if (imageFiles.length > 0) {
              // Handle pasted images
              e.preventDefault();
              const dt = new DataTransfer();
              imageFiles.forEach(f => dt.items.add(f));
              await processImageFiles(dt.files);
            } else {
              // Force plain-text paste to strip rich HTML from web pages.
              // Without this, Chrome inserts styled HTML (spans, tables,
              // inline CSS) that bloats token counts and loses whitespace
              // from <pre> blocks (e.g. build logs).
              let plain = e.clipboardData?.getData('text/plain');
              if (plain) {
                // Normalize PDF-viewer paste artifacts before insertion,
                // mirroring backend normalize_paste_artifacts(): PDF viewers
                // emit font-specific Private Use Area glyphs (e.g. U+E12C
                // for list bullets) that have no standard meaning, inflate
                // token counts, and in one measured case contributed to a
                // provider refusal. Ordinary typography (smart quotes,
                // em dashes, real bullets) is deliberately preserved.
                plain = plain
                  // PUA (BMP + supplementary planes): glyph garbage -> space
                  .replace(/[\uE000-\uF8FF\u{F0000}-\u{FFFFD}\u{100000}-\u{10FFFD}]/gu, ' ')
                  // zero-width/format controls (Cf): remove entirely
                  .replace(/[\u00AD\u200B-\u200F\u202A-\u202E\u2060-\u2064\uFEFF]/g, '')
                  // exotic spaces (NBSP, thin space, ideographic): -> space
                  .replace(/[\u00A0\u1680\u2000-\u200A\u202F\u205F\u3000]/g, ' ');
                e.preventDefault();
                // A bare URL or ziya://chat link pasted on its own is going
                // to the model anyway; recording it as a reference costs
                // nothing and needs no menu (design/conversation-references.md
                // §Surface 3).  Silent: the 📎 line in the sidebar updates.
                const bareRef = bareReferenceFromPaste(plain);
                if (bareRef && currentProject?.id && currentConversationId) {
                  addReference(currentProject.id, currentConversationId, bareRef)
                    .catch(err => { console.debug('reference from paste not recorded', err); });
                }
                // Direct DOM insertion via Range API. execCommand('insertText')
                // fires O(n) input events for large text, each triggering a
                // full DOM serialization + React re-render. This inserts the
                // entire paste as a single DOM operation.
                const sel = window.getSelection();
                if (sel && sel.rangeCount > 0) {
                  const range = sel.getRangeAt(0);
                  range.deleteContents();
                  const escaped = plain
                    .replace(/&/g, '&amp;')
                    .replace(/</g, '&lt;')
                    .replace(/>/g, '&gt;')
                    .replace(/\n/g, '<br>');
                  const tpl = document.createElement('template');
                  tpl.innerHTML = escaped;
                  const frag = tpl.content;
                  const lastChild = frag.lastChild;
                  range.insertNode(frag);
                  if (lastChild) {
                    range.setStartAfter(lastChild);
                    range.collapse(true);
                  }
                  sel.removeAllRanges();
                  sel.addRange(range);
                  handleInput();
                }
              }
            }
          }}
          style={{
            minHeight: '50px',
            maxHeight: '50vh',
            overflowY: 'auto',
            outline: 'none',
            border: 'none',
            color: isDarkMode ? '#e0e0e0' : '#1f1f1f',
            fontSize: '14px',
            lineHeight: '1.5',
            wordBreak: 'break-word',
          }}
          data-placeholder={isCurrentlyStreaming ? "Provide feedback for running tools... (Enter to send)" : "Message..."}
          suppressContentEditableWarning
        />

        <ChildWaitIndicator conversationId={currentConversationId} />
        <PriorityHoldControl conversationId={currentConversationId} />

        {/* Hidden file input */}
        <input
          ref={fileInputRef}
          type="file"
          // No `accept`: the picker offers whatever a drop accepts (images,
          // text/code, extractable documents); ingestFiles warns on the rest.
          multiple
          style={{ display: 'none' }}
          onChange={handleFileSelect}
        />

        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: '8px' }}>
          <div style={{ display: 'flex', gap: '8px' }}>
            {/* Per-conversation bead (task-tree) indicator */}
            {currentConversationId && (
              <div style={{ display: 'flex', alignItems: 'center' }}>
                <BeadTree
                  conversationId={currentConversationId}
                  onResume={(suggestedMessage) => {
                    // Resume happens *inside* this conversation: drop the
                    // server-suggested "Let's go back to: …" message into the
                    // composer (focused, not auto-sent) so the model picks the
                    // thread back up on the user's next send.  Mirrors the
                    // continue-button pattern elsewhere in this component.
                    if (editorRef.current) {
                      editorRef.current.textContent = suggestedMessage;
                      editorRef.current.focus();
                    }
                    setInputValue(suggestedMessage);
                  }}
                />
              </div>
            )}
            {/* Attach: one click opens the file picker.  The file's contents
                go into this message (images need vision; documents always
                work). */}
            {!isCurrentlyStreaming && (
              <Tooltip title={supportsVision ? 'Attach image or document' : 'Attach document'}>
                <span style={{ display: 'inline-flex' }}>
                  <Button
                    icon={supportsVision ? <PictureOutlined /> : <PaperClipOutlined />}
                    onClick={() => fileInputRef.current?.click()}
                    disabled={attachedImages.length >= 5}
                    aria-label={supportsVision ? 'Attach image or document' : 'Attach document'}
                    data-testid="composer-attach"
                    style={{
                      backgroundColor: 'transparent',
                      borderColor: isDarkMode ? '#424242' : '#d9d9d9'
                    }}
                  />
                </span>
              </Tooltip>
            )}
            {/* Add reference: a URL / file / thread link that stays with the
                conversation, link-only (design/conversation-references.md
                §Surface 3). */}
            {!isCurrentlyStreaming && (
              <Tooltip title="Add reference: a URL, file or ziya:// link that stays with the conversation">
                <span style={{ display: 'inline-flex' }}>
                  <Button
                    icon={<LinkOutlined />}
                    onClick={() => setAddReferenceOpen(true)}
                    disabled={!currentConversationId || !currentProject}
                    aria-label="Add reference"
                    data-testid="composer-add-reference"
                    style={{
                      backgroundColor: 'transparent',
                      borderColor: isDarkMode ? '#424242' : '#d9d9d9'
                    }}
                  />
                </span>
              </Tooltip>
            )}
            <AddReferenceModal open={addReferenceOpen} onClose={() => setAddReferenceOpen(false)}
              projectId={currentProject?.id} conversationId={currentConversationId} />

            {!isCurrentlyStreaming && (
              <Tooltip
                title={
                  voiceState === 'recording'
                    ? 'Stop recording and transcribe'
                    : voiceStatus && !voiceStatus.available
                      ? 'Install local transcription and start recording'
                      : typeof MediaRecorder === 'undefined' || !navigator.mediaDevices?.getUserMedia
                        ? 'Microphone recording is not supported in this browser or context'
                        : 'Record voice input locally'
                }
              >
                <span style={{ display: 'inline-flex' }}>
                  <Button
                    icon={<AudioOutlined />}
                    onClick={voiceState === 'recording' ? stopVoiceRecording : startVoiceRecording}
                    loading={voiceState === 'installing' || voiceState === 'transcribing'}
                    danger={voiceState === 'recording'}
                    disabled={
                      voiceStatus === null
                      || voiceState === 'installing'
                      || voiceState === 'transcribing'
                      || typeof MediaRecorder === 'undefined'
                      || !navigator.mediaDevices?.getUserMedia
                    }
                    aria-label={voiceState === 'recording' ? 'Stop voice recording' : 'Start voice recording'}
                    style={{
                      backgroundColor: voiceState === 'recording'
                        ? (isDarkMode ? '#431418' : '#fff1f0')
                        : 'transparent',
                      borderColor: voiceState === 'recording'
                        ? '#ff4d4f'
                        : (isDarkMode ? '#424242' : '#d9d9d9'),
                    }}
                  />
                </span>
              </Tooltip>
            )}

            {/* Stop button when streaming */}
            {isCurrentlyStreaming && (
              <StopStreamButton
                conversationId={currentConversationId}
                size="middle"
              />
            )}
          </div>

          {/* Feedback delivery status indicator */}
          {feedbackStatus !== 'idle' && (
            <div style={{
              fontSize: '12px',
              display: 'flex',
              alignItems: 'center',
              gap: '6px',
              color: feedbackStatus === 'delivered'
                ? (isDarkMode ? '#95de64' : '#52c41a')
                : (isDarkMode ? '#faad14' : '#d48806'),
              transition: 'opacity 0.3s',
              opacity: 1,
            }}>
              <span style={{
                display: 'inline-block',
                animation: feedbackStatus !== 'delivered'
                  ? 'pulse 1.2s ease-in-out infinite' : 'none',
              }}>
                {feedbackStatus === 'pending' ? '⏳ Sending…'
                  : feedbackStatus === 'queued' ? queuedChipLabel(currentConversationId)
                  : feedbackStatus === 'resubmitting' ? '↩️ Turn ended — sending as a new message'
                  : '✅ Delivered to model'}
              </span>
            </div>
          )}

          {/* The research mode for the next question (design/research-modes.md) */}
          {/* Shown while typing feedback too: the choice is for the next
              question, and hiding the button closed its open menu. */}
          <ResearchModeButton />

          {/* Feedback button when streaming with input */}
          {shouldSendAsFeedback ? (
            <Button
              type="default"
              onClick={sendToolFeedback}
              disabled={!inputValue.trim() || isSendingFeedback}
              icon={<SendOutlined />}
              loading={isSendingFeedback}
              style={{
                backgroundColor: isDarkMode ? '#162312' : '#f6ffed',
                borderColor: isDarkMode ? '#49aa19' : '#52c41a',
                color: isDarkMode ? '#95de64' : '#52c41a'
              }}
            >
              Send Feedback
            </Button>
          ) : (
            <Button
              type="primary"
              icon={<SendOutlined />}
              onClick={handleSend}
              loading={isSubmitting}
              disabled={isDisabled}
              title={buttonTitle}
            >
              {sendLabel(researchMode.rigor)}
            </Button>
          )}
        </div>
      </div>
    </div>
  );
};
