import React, { useEffect, useRef, memo, useCallback, useMemo, useState, Suspense } from "react";
import { createPortal } from 'react-dom';
import { useActiveChat } from '../context/ActiveChatContext';
import { useStreamedContentPresence } from '../context/StreamedContentContext';
import { useConversationList } from '../context/ConversationListContext';
import { useScrollContext } from '../context/ScrollContext';
import { EditSection } from "./EditSection";
import { Spin, Button, Tooltip, Image as AntImage } from 'antd';
import { RedoOutlined, SoundOutlined, MutedOutlined, PictureOutlined, CodeOutlined, EyeOutlined, CloseOutlined, DeleteOutlined } from "@ant-design/icons";

import { DocumentChip, ImageChip } from './FileChip';
import ModelChangeNotification from './ModelChangeNotification';
import ProjectChangeNotification from './ProjectChangeNotification';
import PeerPostNotice from './PeerPostNotice';
import { PeerPostGroupHeader, PeerPostRow } from './PeerPostFold';
import { peerPostRuns, messageTime } from '../utils/peerPostRuns';
import LineageBar from './LineageBar';
import HandoffBanner from './HandoffBanner';
import HandoffNotice, { isSupersededHandoffNotice } from './HandoffNotice';
import ContextRecoveryCard from './ContextRecoveryCard';
import RefusalCard from './RefusalCard';
import { AgentSeam } from './AgentSeam';
import SeamRibbon from './SeamRibbon';
import { getSeamHighlight, SEAM_HIGHLIGHT_EVENT, SeamHighlight } from '../utils/seamHighlight';
import { useSetQuestion } from '../context/QuestionContext';
import { useFolderContext } from '../context/FolderContext';
import { isDebugLoggingEnabled, debugLog } from '../utils/logUtils';
import { useProject } from '../context/ProjectContext';
import { useChatContext } from '../context/ChatContext';
import { useSendPayload } from '../hooks/useSendPayload';
import { messageLocator, ownerProjectId, rewindMessages, deleteMessage } from '../api/conversationSyncApi';
import { MessageReferencesIcon } from './MessageReferencesIcon';
import { turnOfMessage } from '../utils/references';

import { useTaskBindings } from '../hooks/useTaskBindings';
// The ONE definition of "this run is over".  Imported rather than
// re-derived because the local copy this replaces omitted 'partial' and
// 'held' — see the reconciler effect below.
import { isRunOver } from './TaskCard/runControls';
import { placeUnanchoredBindings } from '../utils/taskBindingPlacement';
import { TILE_SLOT_ATTR } from './TaskCard/taskSurfacing';
import { placeRevisionMarkers } from '../utils/taskBindingRevisions';
import { RevisedTileMarker } from './TaskCard/RevisedTileMarker';
import TaskRail from './TaskCard/TaskRail';
import TaskUpdateFeed from './TaskCard/TaskUpdateFeed';
import { useConversationJobs } from '../hooks/useConversationJobs';
import { scrollToMessage, turnIndexForTime } from './TaskCard/jobRail';
import JobExitFeed from './TaskCard/JobExitFeed';
import { MessageIdContext } from '../context/MessageIdContext';
import { useCopyCleanup } from '../hooks/useCopyCleanup';
import { getSharedScrollVelocityTracker } from '../utils/scrollVelocity';

// Lazy load the MarkdownRenderer
import { MarkdownRenderer } from "./MarkdownRenderer";
import { RawMarkdownView } from "./RawMarkdownView";
import { lazyWithRetry } from '../utils/lazyWithRetry';
import { isLiveServerCheckpoint } from '../utils/chatTurnReattach';
import { continuesHeldTurn, heldTurnSeam } from '../utils/holdBoundary';
import { turnMarkFor } from '../utils/researchMode';
import { TurnModeMark } from './TurnModeMark';
import { hasRenderableBody, contentWithDocuments } from '../utils/messageBody';
import { isAwaitingBody } from '../utils/switchHydration';
import { messageRenderKeys, duplicateMessageIds } from '../utils/messageKeys';
const TaskCardInlineTile = lazyWithRetry(() => import('./TaskCard/TaskCardInlineTile'));
// --- Deferred markdown rendering ---------------------------------------------
// Rendering MarkdownRenderer for a single large message (heavy diffs, syntax
// highlighting, tool-blocks) can cost 1-2 seconds.  Mounting 8 of them in a
// single React render pass blocks the main thread for 15+ seconds.  We defer
// each MarkdownRenderer mount via a shared idle-time queue, with
// IntersectionObserver prioritising messages that are actually on screen.
// Off-screen messages render during idle time.  Streaming is unaffected
// because live streaming goes through StreamedContent.tsx, not this path —
// every message passed here is already settled.

// scheduledAt/label support MSG_QUEUE tracing below, which can be
// correlated against FolderContext.tsx's TREE_IDLE tracing to diagnose
// main-thread idle-time contention (see the runbook comment above
// __folderTreeIdle in FolderContext.tsx for the full diagnostic steps).
type QueueEntry = { priority: number; task: () => void; scheduledAt: number; label: string };
let __messageQueueSeq = 0;
const __messageRenderQueue: QueueEntry[] = [];
let __messageQueueProcessing = false;
const __rIC: (cb: (deadline?: IdleDeadline) => void, opts?: { timeout: number }) => number =
    (window as any).requestIdleCallback
        ? (window as any).requestIdleCallback.bind(window)
        : ((cb: (deadline?: IdleDeadline) => void) => window.setTimeout(cb, 16) as unknown as number);
// Diagnostic tracing. Every exit path below used to be silent, so a queue that
// never ran was indistinguishable from a queue that ran cleanly: the only
// MSG_QUEUE log was gated behind `processed > 0 && sliceMs > 16`, which is
// unreachable when processed stays 0. Disable with
// `window.__MSG_QUEUE_DEBUG = false` before load.
const __mqDebug = () => typeof window !== 'undefined' && (window as any).__MSG_QUEUE_DEBUG !== false;
const __mq = (msg: string) => { if (__mqDebug()) console.log(`📝 MSG_QUEUE: ${msg}`); };
let __messageQueueScheduledAt = 0;
const __processMessageQueue = () => {
    // A stuck `processing` latch is a permanent deadlock: the flag is set here
    // but only cleared INSIDE the rIC callback, so if that callback never
    // fires, every later call returns here and nothing ever drains. Report how
    // long it has been latched so the stall is visible rather than silent.
    if (__messageQueueProcessing) {
        __mq(`skip: already processing (latched ${(performance.now() - __messageQueueScheduledAt).toFixed(0)}ms ago, queue=${__messageRenderQueue.length})`);
        return;
    }
    // Traced so that "no MSG_QUEUE output at all" is unambiguous: it then means
    // nothing was ever enqueued (an upstream message-loading problem) rather
    // than the queue silently short-circuiting here.
    if (__messageRenderQueue.length === 0) {
        __mq('skip: queue empty');
        return;
    }
    // Pause idle mounting while the tab is backgrounded. Everything in this
    // queue is a SETTLED message (live streaming renders through
    // StreamedContent.tsx, not this path), so these mounts are pure idle work
    // the user cannot see. Running them while hidden burns CPU and allocates
    // renderer memory for offscreen content, and — because requestIdleCallback
    // is paused while hidden — is what produces the "barrage on refocus" drain.
    // We resume on the visibilitychange listener below. Streaming is
    // unaffected: it never enters this queue.
    if (typeof document !== 'undefined' && document.hidden) {
        __mq(`skip: document.hidden (queue=${__messageRenderQueue.length}); waiting for visibilitychange`);
        return;
    }
    __messageQueueProcessing = true;
    __messageQueueScheduledAt = performance.now();
    __mq(`scheduling rIC (queue=${__messageRenderQueue.length}, timeout=500)`);
    __rIC((deadline?: IdleDeadline) => {
        __mq(`rIC fired after wait=${(performance.now() - __messageQueueScheduledAt).toFixed(0)}ms (queue=${__messageRenderQueue.length})`);
        // Hold the queue while the user is flinging through the conversation.
        // Every mount here swaps an estimated-height shell for real content,
        // and doing that above/below a fast-moving viewport shifts the
        // document under the user (and steals main-thread time from the
        // gesture).  Nothing in this queue is visible — visible shells mount
        // via the observer path below — so waiting costs the user nothing.
        // The rIC timeout means we re-check within ~100ms regardless.
        const tracker = getSharedScrollVelocityTracker();
        if (tracker?.isFlinging()) {
            __messageQueueProcessing = false;
            __mq(`hold: user is flinging (v=${tracker.velocity().toFixed(1)}px/ms, queue=${__messageRenderQueue.length})`);
            setTimeout(__processMessageQueue, 100);
            return;
        }
        __messageRenderQueue.sort((a, b) => b.priority - a.priority);
        __messageQueueProcessing = false;

        // Drain a batch, not a single entry. When the tab is backgrounded,
        // requestIdleCallback is paused, so entries pile up unmounted; on
        // refocus a one-per-callback drain trickles hundreds of mounts out
        // over tens of seconds AND emits one console line each — the
        // "barrage on return" symptom. Draining within the idle deadline
        // clears the backlog in a few frames; a single summary line per
        // batch keeps the diagnostic without flooding the console.
        const hasDeadline = !!deadline && typeof deadline.timeRemaining === 'function';
        let processed = 0;
        let slowCount = 0;
        let maxWaitMs = 0;
        const sliceStart = performance.now();
        // Hard cap on mounts flipped per batch. Each task() only calls
        // setMounted(true) — a cheap state flip — while the expensive
        // MarkdownRenderer render happens later in React's commit phase,
        // AFTER this loop. So timeRemaining() stays high (we're timing the
        // wrong phase) and the idle-budget break below never trips: without
        // this cap the entire queue drains in one pass and React commits N
        // heavy mounts in a SINGLE synchronous commit — the multi-second
        // 'message' handler with zero paints (rAF ticks: 0). Capping the
        // batch forces the flips into separate, setTimeout(50)-separated
        // commits so the compositor paints between groups.
        const MAX_MOUNTS_PER_BATCH = 4;
        while (__messageRenderQueue.length > 0) {
            if (processed >= MAX_MOUNTS_PER_BATCH) break;
            // Always do at least one; then stop when out of idle budget so a
            // heavy mount can't overrun the frame. Fallback path (no rIC)
            // caps the batch so setTimeout can't hog the main thread.
            if (processed > 0 && hasDeadline && deadline!.timeRemaining() < 4) break;
            if (processed > 0 && !hasDeadline && processed >= 5) break;
            const entry = __messageRenderQueue.shift()!;
            const waitMs = performance.now() - entry.scheduledAt;
            if (waitMs > 500) { slowCount++; if (waitMs > maxWaitMs) maxWaitMs = waitMs; }
            try { entry.task(); } catch (e) { console.warn('deferred markdown render threw:', e); }
            processed++;
        }

        // A large slowCount/maxWait with FolderContext TREE_IDLE entries in
        // the same window means a folder-tree rebuild is winning the
        // idle-time race — the "conversation text frozen during scan" class.
        // A large backlog right after a refocus is expected (queue built up
        // while the tab was hidden).
        // Warn on slice DURATION, not queue WAIT. The MAX_MOUNTS_PER_BATCH cap
        // deliberately paces mounts across many setTimeout(50) slices to keep
        // frames alive, so back-of-queue messages routinely wait seconds —
        // that's the fix working, not contention, and warning on it cried wolf
        // on every large conversation. A slice that itself runs >16ms (one
        // frame) is the thing that actually janks; that's what we flag now.
        const sliceMs = performance.now() - sliceStart;
        __mq(`slice drained ${processed} (queue=${__messageRenderQueue.length} remaining, ${sliceMs.toFixed(0)}ms)`);
        if (processed > 0 && sliceMs > 16) {
            console.warn(`📝 MSG_QUEUE: slice mounted ${processed} message(s) in ${sliceMs.toFixed(0)}ms (>1 frame — possible jank); ${slowCount} waited >500ms (max ${maxWaitMs.toFixed(0)}ms, expected under paced drain)`);
        }

        // Yield a macrotask between batches so queued scroll/input events run
        // before the next idle slot.
        // Don't self-reschedule while hidden — the visibilitychange listener
        // resumes the drain on refocus, so we don't spin throttled timers or
        // mount offscreen content the user can't see.
        if (__messageRenderQueue.length > 0 &&
            !(typeof document !== 'undefined' && document.hidden)) {
            setTimeout(__processMessageQueue, 50);
        }
    }, { timeout: 500 });
};

// Resume draining the moment the tab becomes visible again. Combined with the
// batch-drain above, a backlog accumulated while hidden clears in a few frames
// on refocus instead of trickling out one-per-idle-callback.
if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) __processMessageQueue();
    });
}

// Small messages aren't worth the observer + queue overhead — render them
// directly.  Threshold picked empirically; below this size the MarkdownRenderer
// cost is negligible compared with observer machinery.
const INLINE_THRESHOLD_CHARS = 400;

// Must match the observer's rootMargin below: used to re-check whether a
// deferred shell is still near the viewport once a fling settles.
const PRELOAD_MARGIN_PX = 500;

const LazyMarkdownRenderer: React.FC<React.ComponentProps<typeof MarkdownRenderer>> = (props) => {
    const { markdown } = props;
    const isSmall = (markdown?.length || 0) < INLINE_THRESHOLD_CHARS;
    const [mounted, setMounted] = useState<boolean>(isSmall);
    const placeholderRef = useRef<HTMLDivElement>(null);
    const mountedRef = useRef<boolean>(isSmall);

    // Estimate final height so the placeholder doesn't cause scroll-jump
    // when the real content mounts.  Rough proxy: ~80 chars/line, ~21px/line.
    const estimatedHeight = useMemo(() => {
        if (!markdown) return 40;
        return Math.max(40, Math.min(4000, Math.round((markdown.length / 80) * 21)));
    }, [markdown?.length]);

    useEffect(() => {
        if (mountedRef.current) return;

        const entry: QueueEntry = {
            priority: 0,
            task: () => {
                if (mountedRef.current) return;
                mountedRef.current = true;
                setMounted(true);
            },
            scheduledAt: performance.now(),
            label: `markdown-mount-${++__messageQueueSeq}`,
        };
        __mq(`enqueued ${entry.label} (queue=${__messageRenderQueue.length + 1})`);
        __messageRenderQueue.push(entry);
        __processMessageQueue();

        let observer: IntersectionObserver | null = null;
        let unsubscribeSettle: (() => void) | null = null;

        // Bypass the queue: mount visible items immediately instead of
        // waiting for an rIC slot.  Going through the queue serializes
        // mounts one-per-idle-callback, which causes observable scroll
        // freezes — each rIC can fire mid-scroll and block for 100-300ms
        // while a heavy MarkdownRenderer mounts.  Direct setMounted lets
        // React batch concurrent mounts that arrive in the same frame.
        const mountNow = (via: string) => {
            if (mountedRef.current) return;
            const idx = __messageRenderQueue.indexOf(entry);
            // Traced because this path bypasses the queue entirely: on-screen
            // messages mount here and never wait for an rIC slot, so a queue
            // stall cannot explain blank text for a message that is visible.
            __mq(`${via} -> immediate mount ${entry.label} (was queued at idx ${idx})`);
            if (idx >= 0) __messageRenderQueue.splice(idx, 1);
            mountedRef.current = true;
            setMounted(true);
            observer?.disconnect();
            if (unsubscribeSettle) { unsubscribeSettle(); unsubscribeSettle = null; }
        };

        // Is the placeholder still within the preload band?  Checked when a
        // fling settles, because the observer only reports *transitions*: if
        // the shell entered and then left the band during the fling, the
        // observer has already told us it left, and we must not mount it.
        const isNearViewport = () => {
            const el = placeholderRef.current;
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const vh = window.innerHeight || document.documentElement.clientHeight;
            return r.bottom >= -PRELOAD_MARGIN_PX && r.top <= vh + PRELOAD_MARGIN_PX;
        };

        if (placeholderRef.current && typeof IntersectionObserver !== 'undefined') {
            observer = new IntersectionObserver((entries) => {
                for (const e of entries) {
                    if (!e.isIntersecting) continue;

                    // Fling gate.  If the user is scrolling fast, this shell
                    // is just passing through: mounting it now would stall
                    // the gesture for 100-300ms and swap its estimated
                    // height for the real one under a moving viewport.  Leave
                    // it as a shell and re-check once scrolling settles.  A
                    // slow, reading-speed scroll is unaffected — it still
                    // mounts immediately with the 500px preload.
                    const tracker = getSharedScrollVelocityTracker();
                    if (tracker?.isFlinging()) {
                        if (!unsubscribeSettle) {
                            __mq(`fling: deferring ${entry.label} until scroll settles`);
                            unsubscribeSettle = tracker.onSettle(() => {
                                unsubscribeSettle = null;
                                if (!mountedRef.current && isNearViewport()) mountNow('settle');
                            });
                        }
                        break;
                    }

                    mountNow('observer bypass');
                    break;
                }
            }, { rootMargin: `${PRELOAD_MARGIN_PX}px 0px` }); // preload band
            observer.observe(placeholderRef.current);
        }

        return () => {
            observer?.disconnect();
            if (unsubscribeSettle) unsubscribeSettle();
            const idx = __messageRenderQueue.indexOf(entry);
            if (idx >= 0) __messageRenderQueue.splice(idx, 1);
        };
    }, []);

    if (!mounted) {
        return (
            <div
                ref={placeholderRef}
                style={{
                    minHeight: estimatedHeight,
                    opacity: 0.3,
                    padding: '0.5em 0',
                    fontSize: '0.9em',
                    color: 'var(--text-muted, #888)',
                }}
            >…</div>
        );
    }
    return <MarkdownRenderer {...props} />;
};
// --- end deferred markdown rendering ----------------------------------------

/**
 * MessageActions — memoized per-message action buttons (retry, resubmit, mute).
 *
 * Extracted from Conversation so that button callbacks don't inflate
 * Conversation's useCallback dependency arrays. Each MessageActions instance
 * subscribes to context independently and only re-renders when its own
 * props or the specific values it reads change.
 */
interface MessageActionsProps {
    message: any;
    actualIndex: number;
    isEditing: boolean;
    needsResponse: boolean;
    enableCodeApply?: boolean;
    onOpenShellConfig?: () => void;
}

const MessageActions = memo<MessageActionsProps>(({
    message, actualIndex, isEditing, needsResponse, enableCodeApply, onOpenShellConfig
}) => {
    const {
        currentConversationId,
        addStreamingConversation,
        streamingConversations,
        toggleMessageMute,
        removeMessage,
        replaceMessages,
        editingMessageIndex,
    } = useActiveChat();
    const { setConversations } = useConversationList();
    const { isTopToBottom, recordManualScroll } = useScrollContext();
    const setQuestion = useSetQuestion();
    const { send } = useSendPayload();
    const activeChat = useActiveChat();
    const convList = useConversationList();

    // Refs for callback-only values — read at invocation time, not render time.
    // This avoids re-renders when currentMessages changes on every streaming chunk.
    const activeChatRef = useRef(activeChat);
    const convListRef = useRef(convList);
    activeChatRef.current = activeChat;
    convListRef.current = convList;

    const isCurrentlyStreaming = streamingConversations.has(currentConversationId);
    // Retry button — shown when a human message has no following assistant response
    const showRetry = message.role === 'human' && needsResponse;

    const handleRetry = useCallback(async () => {
        const chatContainer = document.querySelector('.chat-container');
        if (chatContainer) {
            const isAtEnd = isTopToBottom
                ? (chatContainer.scrollHeight - chatContainer.scrollTop - chatContainer.clientHeight) < 50
                : chatContainer.scrollTop < 50;
            if (!isAtEnd) recordManualScroll();
        }
        addStreamingConversation(currentConversationId);
        try {
            await send({ question: contentWithDocuments(message), images: message.images });
        } catch (error) {
            console.error('Error retrying message:', error);
        }
    }, [currentConversationId, message.content, message.images, addStreamingConversation, isTopToBottom, recordManualScroll, send]);

    const handleResubmit = useCallback(() => {
        if (isCurrentlyStreaming) return;
        const msgs = activeChatRef.current.currentMessages;
        const truncatedMessages = msgs.slice(0, actualIndex + 1);
        const messagesToSend = truncatedMessages.filter(msg => !msg.muted);
        // Locate the message in the list as it was BEFORE truncating locally.
        const locator = messageLocator(msgs, actualIndex);
        // Owner project read at call time; no project-context subscription here
        // (see MessageActions.test: it would re-render every message row).
        const pid = ownerProjectId(
            convListRef.current.conversations.find(c => c.id === currentConversationId));
        // Persisted to IndexedDB too: a state-only truncation let IDB restore
        // the old tail if the send failed before its own save.
        replaceMessages(currentConversationId, () => truncatedMessages);
        addStreamingConversation(currentConversationId);
        (async () => {
            try {
                // The server drops the old tail first.  bulk-sync merges by id
                // and never removes messages, so without this the truncation
                // would never reach disk; and it must land before the new
                // answer syncs, or it would remove the answer too.  A 404 means
                // the chat has not synced yet, so there is nothing to rewind.
                const rw = await rewindMessages(pid, currentConversationId, locator);
                if (!rw.ok && rw.status !== 404) {
                    console.warn('Resubmit: server rewind failed; the old tail stays on the server record', rw.status);
                }
                await send({
                    messages: messagesToSend,
                    question: contentWithDocuments(message),
                    images: message.images,
                });
            } catch (error) {
                console.error('Error resubmitting message:', error);
            }
        })();
        setQuestion('');
    }, [currentConversationId, actualIndex, message.content, message.images, isCurrentlyStreaming, addStreamingConversation, send, setQuestion, replaceMessages]);

    const handleDiscard = useCallback(() => {
        if (isCurrentlyStreaming) return;
        const conv = convListRef.current.conversations.find(c => c.id === currentConversationId);
        const locator = messageLocator(conv?.messages || activeChatRef.current.currentMessages, actualIndex);
        const pid = ownerProjectId(conv);
        // Explicit delete: bulk-sync cannot remove a message.  A 404 (chat not
        // synced yet) is fine, the next push creates it without.  Any other
        // failure leaves the message on the server, and the next pull
        // brings it back.
        void deleteMessage(pid, currentConversationId, locator).then(r => {
            if (!r.ok && r.status !== 404) {
                console.warn('Delete: server delete failed; the message stays on the server record', r.status);
            }
        });
        // removeMessage persists to IndexedDB as well as React state; a
        // state-only update let IDB restore the deleted message.
        removeMessage(currentConversationId, actualIndex);
    }, [currentConversationId, actualIndex, isCurrentlyStreaming, removeMessage]);

    if (isEditing) return null;

    return (
        <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
            {/* Mute button */}
            {!showRetry && message.role !== 'system' && (
                <Tooltip title={`${message.muted ? "Unmute (re-include in context)" : "Mute (exclude from context)"} · ~${Math.ceil((message.content?.length || 0) / 4).toLocaleString()} tokens`}>
                    <Button icon={message.muted ? <MutedOutlined /> : <SoundOutlined />}
                        type="default" size="small"
                        style={{ padding: '0 8px', minWidth: '32px', height: '32px' }}
                        onClick={() => toggleMessageMute(currentConversationId, actualIndex)} />
                </Tooltip>
            )}
            {/* 📎 what this turn read / cited / picked up (design/
                conversation-references.md).  Fetched on hover only; the
                project and turn are read from the refs at that moment. */}
            {!showRetry && message.role === 'assistant' && (
                <MessageReferencesIcon locate={() => {
                    const conv = convListRef.current.conversations.find(c => c.id === currentConversationId);
                    return {
                        projectId: ownerProjectId(conv),
                        conversationId: currentConversationId,
                        turn: turnOfMessage(activeChatRef.current.currentMessages, actualIndex),
                    };
                }} />
            )}
            {/* Delete button — only visible when the message is muted */}
            {!showRetry && message.role !== 'system' && message.muted && !isCurrentlyStreaming && (
                <Tooltip title="Delete this message">
                    <Button icon={<DeleteOutlined />} type="default" size="small" danger
                        style={{ padding: '0 8px', minWidth: '32px', height: '32px' }}
                        onClick={handleDiscard} />
                </Tooltip>
            )}
            {/* Resubmit button */}
            {!showRetry && message.role === 'human' && !isCurrentlyStreaming && (
                <Tooltip title="Resubmit this question">
                    <Button icon={<RedoOutlined />} type="default" size="small"
                        style={{ padding: '0 8px', minWidth: '32px', height: '32px' }}
                        onClick={handleResubmit} />
                </Tooltip>
            )}
            {/* Retry button */}
            {showRetry && (
                <Tooltip title="This question got no response. Send it again.">
                    <Button icon={<RedoOutlined />} type="primary" size="small" onClick={handleRetry}>
                        Try again
                    </Button>
                </Tooltip>
            )}
            {/* Discard button — paired with Retry; lets user drop a failed/unanswered question */}
            {showRetry && (
                <Tooltip title="Discard this question">
                    <Button icon={<CloseOutlined />} onClick={handleDiscard} />
                </Tooltip>
            )}
        </div>
    );
});
MessageActions.displayName = 'MessageActions';

interface ConversationProps {
    enableCodeApply: boolean;
    onOpenShellConfig?: () => void;
}

const Conversation: React.FC<ConversationProps> = memo(({ enableCodeApply, onOpenShellConfig }) => {
    const {
        currentMessages,
        streamingConversations,
        currentConversationId,
        currentDisplayMode,
        editingMessageIndex,
    } = useActiveChat();
    // Which conversations have streamed content.  Changes only when content
    // appears or is cleared, so Conversation does not re-render per flush.
    const streamedPresence = useStreamedContentPresence();
    const {
        isLoadingConversation,
        isProjectSwitching,
        conversations,
    } = useConversationList();
    const {
        isTopToBottom,
        recordManualScroll,
    } = useScrollContext();

    // Refs for callback-only values — avoids re-renders when these change.
    // Callbacks read .current at invocation time, not at render time.
    const activeChatRef = useRef(useActiveChat());
    const convListRef = useRef(useConversationList());
    const scrollRef = useRef(useScrollContext());
    const projectRef = useRef(useProject());

    // Keep refs current on every render (cheap assignment, no state change)
    const activeChat = useActiveChat();
    const convList = useConversationList();
    const scrollCtx = useScrollContext();
    // Deliberately NOT subscribed to FolderContext. The only consumer here was
    // a folderRef that nothing ever read, so the subscription's sole effect was
    // to re-render this whole component on every FolderContext value change —
    // including scanProgress, which the progress poller writes once per second
    // for a scan's entire duration. That starved the idle-time queue that mounts
    // MarkdownRenderer, so message text stayed blank until the scan finished.
    // Any future need for folder state here must use a narrow selector, not the
    // whole context value.
    const projectCtx = useProject();
    activeChatRef.current = activeChat;
    convListRef.current = convList;

    // Task card bindings for the current chat
    const { bindings, bindingsByAnchor } = useTaskBindings(currentConversationId);

    // Reconciler for the "running task" gear in the conversation
    // list.  Launch handlers eagerly add the conversation to
    // runningTaskConversations the moment a binding is created, but
    // only this hook sees authoritative run statuses from the
    // backend.  Whenever bindings reload we compare and add/remove
    // so opening a conversation whose task finished while we were
    // elsewhere clears the gear, and opening one with a
    // still-running task we never saw before adds it.
    //
    // Trade-off: a task that
    // finishes while the user is in a *different* conversation
    // leaves the gear stale until that conversation is reopened.
    // Full reactivity across all chats was deferred.
    const {
        runningTaskConversations,
        addRunningTaskConversation,
        removeRunningTaskConversation,
        setConversationTaskBindings,
    } = useChatContext();

    // Publish this conversation's bindings so the sidebar can render a
    // gear per run status with a count.  Replaces deriving a single
    // boolean here: every terminal status — done, failed, cancelled,
    // partial, held — collapsed to "not running" and rendered as nothing,
    // so a conversation whose overnight study died looked identical to
    // one that had never run a task.  The list needs the statuses
    // themselves, and only this component holds them.
    useEffect(() => {
        if (!currentConversationId) return;
        setConversationTaskBindings(currentConversationId, bindings);
    }, [currentConversationId, bindings, setConversationTaskBindings]);

    useEffect(() => {
        if (!currentConversationId) return;
        let hasRunning = false;
        for (const arr of bindingsByAnchor.values()) {
            for (const b of arr) {
                // isRunOver, not a local status list.  This effect carried
                // its own ['done','failed','cancelled'] — precisely the
                // duplication runControls.ts warns about — so 'partial' and
                // 'held' read as still-running and the sidebar kept
                // spinning "Task running…" on a run that had already
                // stopped, with no task in flight.  Both statuses are
                // recent additions AND describe the case a user is most
                // likely to be looking at (a run that ended without
                // finishing), so the omission hit the common path.
                //
                // This flag now only drives the optimistic pre-binding
                // window; every terminal status is reported by the gear
                // cluster from the published bindings above.
                if (b.run_status && !isRunOver(b.run_status)) {
                    hasRunning = true;
                    break;
                }
            }
            if (hasRunning) break;
        }
        const isMarked = runningTaskConversations.has(currentConversationId);
        if (hasRunning && !isMarked) addRunningTaskConversation(currentConversationId);
        else if (!hasRunning && isMarked) removeRunningTaskConversation(currentConversationId);
    }, [
        bindingsByAnchor, currentConversationId, runningTaskConversations,
        addRunningTaskConversation, removeRunningTaskConversation,
    ]);

    // Chronological placement for unanchored bindings.
    //
    // Bindings whose anchor_message_id is null (created by the model's
    // task_card_stage / task_card_launch mid-turn) are spliced by
    // created_at — at the END of the turn that built them.  The rule
    // and its reasoning live in utils/taskBindingPlacement.ts; the
    // previous inline version anchored to the prompt, so the tile sat
    // ABOVE the reply that staged it.
    const unanchoredBindings = bindingsByAnchor.get('__no_anchor__') ?? [];
    const splicedUnanchored = useMemo(
        () => placeUnanchoredBindings(unanchoredBindings, (currentMessages || []) as any[]),
        [unanchoredBindings, currentMessages],
    );

    // Every rendered (non-superseded) binding of this chat, for the rail
    // and the update feed.  Both consume the flat list; grouping by
    // anchor is a render concern of the thread itself.
    const visibleBindings = useMemo(
        () => Array.from(bindingsByAnchor.values()).flat(), [bindingsByAnchor]);
    // Where tiles the model has since revised (and moved down) used to sit;
    // one "revised later" line each.  See utils/taskBindingRevisions.ts.
    const revisionMarkers = useMemo(
        () => placeRevisionMarkers(visibleBindings, (currentMessages || []) as any[]),
        [visibleBindings, currentMessages]);
    // Managed jobs (job_start) of this chat, for the rail's job chips.
    // Polls fast only while one runs or the turn is streaming.  The rail
    // shows current-turn jobs once they have run a few seconds; the exit
    // feed reads the settled list so a job inside one turn posts no card.
    const { jobs: conversationJobs, settledJobs: settledConversationJobs, refresh: refreshJobs } = useConversationJobs(
        projectCtx.currentProject?.id, currentConversationId,
        streamingConversations.has(currentConversationId));
    // "Jump to the turn that started it": the job's started_at resolved
    // against message timestamps, the rule task tiles are placed by.
    const jumpToJobStart = useCallback((startedAtS: number) => {
        const idx = turnIndexForTime((currentMessages || []) as any[], startedAtS);
        if (idx == null) return;
        scrollToMessage(idx);
    }, [currentMessages]);
    // Bindings whose tile already sits at the thread's bottom need no
    // update card beneath themselves.
    const bottomBindingIds = useMemo(() => new Set(
        [...splicedUnanchored.tail, ...splicedUnanchored.inFlight].map(b => b.id)),
        [splicedUnanchored]);

    // In-flight tiles (the turn's reply is still streaming) render AFTER
    // the live stream, which StreamedContent mounts as a sibling below
    // this component.  It exposes an empty slot; we portal into it when
    // present and fall back to the thread's end when not.
    const [inFlightSlot, setInFlightSlot] = useState<HTMLElement | null>(null);
    useEffect(() => {
        if (splicedUnanchored.inFlight.length === 0) {
            setInFlightSlot(null);
            return;
        }
        setInFlightSlot(document.querySelector<HTMLElement>('.tc-inflight-slot'));
    }, [splicedUnanchored.inFlight.length]);
    const tileSlot = (binding: { id: string }, node: React.ReactNode) => (
        <div key={binding.id} className="tc-tile-slot" {...{ [TILE_SLOT_ATTR]: binding.id }}>
            {node}
        </div>
    );

    // Earliest possible signal that a project switch is happening
    const isSwitchingProject = projectCtx.isLoadingProject || isProjectSwitching;
    scrollRef.current = scrollCtx;
    projectRef.current = projectCtx;

    const setQuestion = useSetQuestion();

    const messagesContainerRef = useRef<HTMLDivElement>(null);
    useCopyCleanup(messagesContainerRef);

    // Two-layer streaming derivation: the raw values (Map/Set) change on every
    // chunk, but the booleans only flip at stream start/end. Derive booleans
    // first, then memo on the booleans so downstream code doesn't re-render
    // 60 times/second during streaming.
    const rawIsStreaming = streamingConversations.has(currentConversationId);
    const rawHasContent = streamedPresence.has(currentConversationId);
    const prevStreamingRef = useRef(false);
    const prevHasContentRef = useRef(false);

    const isCurrentlyStreaming = useMemo(() => {
        prevStreamingRef.current = rawIsStreaming;
        return rawIsStreaming;
    }, [rawIsStreaming]);

    const hasStreamedContent = useMemo(() => {
        prevHasContentRef.current = rawHasContent;
        return rawHasContent;
    }, [rawHasContent]);

    // Raw markdown display mode — toggled via Ctrl+Shift+U
    // Sourced from ActiveChatContext (computed in ChatContext) to avoid subscribing
    // to the full conversations[] array, which changes on every incoming message.
    const isRawMode = currentDisplayMode === 'raw';
    const isRawModeRef = useRef(isRawMode);
    isRawModeRef.current = isRawMode;

    // Progressive rendering: on conversation switch, render only the last
    // INITIAL_WINDOW messages immediately.  Once the browser paints, expand
    // in steps so the browser can paint between batches and stay responsive.
    const INITIAL_WINDOW = 8;
    const [messageWindow, setMessageWindow] = useState<number>(INITIAL_WINDOW);
    // Muted turns auto-collapse (see .message.muted-collapsed in index.css); a
    // message id lands here only when the user clicks its caret to re-expand it.
    const [expandedMutedIds, setExpandedMutedIds] = useState<Set<string>>(new Set());
    const toggleMutedExpanded = useCallback((id: string) => {
        setExpandedMutedIds(prev => {
            const next = new Set(prev);
            if (next.has(id)) next.delete(id); else next.add(id);
            return next;
        });
    }, []);
    // Runs of posts from other conversations render folded to one line
    // (PeerPostFold); a run's key lands here when the user opens it.
    const [expandedPeerRuns, setExpandedPeerRuns] = useState<Set<string>>(new Set());
    const togglePeerRun = useCallback((key: string) => {
        setExpandedPeerRuns(prev => {
            const next = new Set(prev);
            if (next.has(key)) next.delete(key); else next.add(key);
            return next;
        });
    }, []);
    const scrollToMessageIndexRef = useRef<number | null>(null);
    const windowConvRef = useRef(currentConversationId);
    const expandTimerRef = useRef<number | null>(null);

    useEffect(() => {
        if (windowConvRef.current !== currentConversationId) {
            windowConvRef.current = currentConversationId;
            setMessageWindow(INITIAL_WINDOW);
            if (expandTimerRef.current) cancelAnimationFrame(expandTimerRef.current);

            // Expand progressively: 8 → 20 → 50 → all
            // Each step waits for a paint so the UI stays responsive.
            const steps = [20, 50, Infinity];
            let step = 0;
            const expand = () => {
                if (step >= steps.length) return;
                expandTimerRef.current = requestAnimationFrame(() => {
                    setMessageWindow(steps[step]);
                    step++;
                    if (step < steps.length) {
                        expandTimerRef.current = requestAnimationFrame(expand);
                    }
                });
            };
            expandTimerRef.current = requestAnimationFrame(expand);
        }
        return () => {
            if (expandTimerRef.current) cancelAnimationFrame(expandTimerRef.current);
        };
    }, [currentConversationId]);

    // Refs for conversation switch overlay (direct DOM manipulation)
    const switchOverlayRef = useRef<HTMLDivElement>(null);
    const prevConversationRef = useRef(currentConversationId);

    // Keyboard shortcut: Ctrl+Shift+U toggles raw markdown view
    useEffect(() => {
        const handleRawToggle = (e: KeyboardEvent) => {
            if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === 'u') {
                e.preventDefault();
                activeChatRef.current.setDisplayMode(currentConversationId, isRawModeRef.current ? 'pretty' : 'raw');
            }
        };
        window.addEventListener('keydown', handleRawToggle);
        return () => window.removeEventListener('keydown', handleRawToggle);
    }, [currentConversationId]);

    // Conversation switch overlay: show a spinner immediately when the user
    // switches conversations.  The heavy MarkdownRenderer work blocks the
    // main thread so the browser never gets a chance to paint a spinner set
    // via React state.  We use direct DOM manipulation to guarantee the
    // overlay is visible before React starts its synchronous render pass.
    // Show overlay synchronously via DOM when conversation changes
    useEffect(() => {
        if (prevConversationRef.current !== currentConversationId) {
            prevConversationRef.current = currentConversationId;
            // Show overlay immediately via DOM (bypasses React render batching).
            // Skip for global conversations during project switch — they remain
            // visible across projects and don't need a loading transition.
            const skipOverlay = isSwitchingProject && currentConvIsGlobalRef.current;
            if (switchOverlayRef.current && !skipOverlay) {
                switchOverlayRef.current.style.display = 'flex';
            }
        }
    }, [currentConversationId, isSwitchingProject]);

    // Show overlay immediately when project switch starts (even before conversation changes)
    // but only if the current conversation is NOT global-scoped
    useEffect(() => {
        if (isSwitchingProject && !currentConvIsGlobalRef.current && switchOverlayRef.current) {
            switchOverlayRef.current.style.display = 'flex';
        }
    }, [isSwitchingProject]);

    // Hide overlay when project switch completes
    useEffect(() => {
        if (!isSwitchingProject && switchOverlayRef.current &&
            switchOverlayRef.current.style.display !== 'none') {
            requestAnimationFrame(() => {
                requestAnimationFrame(() => {
                    if (switchOverlayRef.current) {
                        switchOverlayRef.current.style.display = 'none';
                    }
                });
            });
        }
    }, [isSwitchingProject]);

    // Hide overlay after messages have rendered
    useEffect(() => {
        if (switchOverlayRef.current) {
            // Use rAF to ensure at least one paint occurred with the new content
            requestAnimationFrame(() => {
                requestAnimationFrame(() => {
                    if (switchOverlayRef.current) {
                        switchOverlayRef.current.style.display = 'none';
                    }
                });
            });
        }
    }, [currentMessages]);

    // Fallback: always hide the overlay after conversation switch completes,
    // even if currentMessages didn't change (e.g. both old and new have 0 messages).
    useEffect(() => {
        const timer = setTimeout(() => {
            if (switchOverlayRef.current) {
                switchOverlayRef.current.style.display = 'none';
            }
        }, 500);
        return () => clearTimeout(timer);
    }, [currentConversationId]);

    // Seam-ribbon marker — set by the Backlog Browser's Jump/Resume actions
    // (utils/seamHighlight).  Snapshot + event subscription; renders inline
    // below the seam message when it belongs to this conversation.
    const [seamHighlight, setSeamHighlightState] = useState<SeamHighlight | null>(getSeamHighlight());
    useEffect(() => {
        const onSeamChange = () => setSeamHighlightState(getSeamHighlight());
        window.addEventListener(SEAM_HIGHLIGHT_EVENT, onSeamChange);
        return () => window.removeEventListener(SEAM_HIGHLIGHT_EVENT, onSeamChange);
    }, []);
    const activeSeam = seamHighlight?.conversationId === currentConversationId
        ? seamHighlight : null;

    const previousStreamingStateRef = useRef<Set<string>>(new Set());

    // Apply progressive window: show only the tail during initial render,
    // then the full list once the transition completes.
    // Conversation-switch detection happens during render (not in effect) so
    // the clamp applies on the very first render after switch — otherwise the
    // old messageWindow (usually Infinity after prior expansion) would render
    // all N messages synchronously before the effect has a chance to clamp,
    // producing a multi-second blocked main thread.
    const effectiveWindow = windowConvRef.current !== currentConversationId
        ? INITIAL_WINDOW
        : messageWindow;
    const windowedMessages = useMemo(() => {
        if (effectiveWindow >= currentMessages.length) return currentMessages;
        // Keep the last N messages so the user sees the most recent content first
        return currentMessages.slice(-effectiveWindow);
    }, [currentMessages, effectiveWindow]);

    // A shell's messages are stripped placeholders, not the transcript:
    // rendering them showed an empty conversation until the body arrived.
    // A loading placeholder (below) stands in instead.  Not while streaming:
    // a live turn's messages are real.
    const awaitingBody = isAwaitingBody(conversations.find(c => c.id === currentConversationId) as any)
        && !streamingConversations.has(currentConversationId);
    const displayMessages = awaitingBody ? []
        : isTopToBottom ? windowedMessages : [...windowedMessages].reverse();
    // Keys unique within the list even when two messages carry one id:
    // siblings sharing a key leave orphaned DOM behind on the next re-order
    // (utils/messageKeys.ts).
    const messageKeys = useMemo(() => messageRenderKeys(currentMessages), [currentMessages]);
    useEffect(() => {
        const dups = duplicateMessageIds(currentMessages);
        if (dups.length > 0) {
            console.warn('🧬 DUPLICATE_MESSAGE_ID: conversation holds one message id more than once', {
                conversationId: currentConversationId, ids: dups,
                indices: dups.map(id => currentMessages.flatMap((m, i) => m.id === id ? [i] : [])),
            });
        }
    }, [currentMessages, currentConversationId]);
    const peerRuns = useMemo(() => {
        const byId = new Map(conversations.map(c => [c.id, c]));
        const spawner = (id: string): string | undefined => (byId.get(id) as any)?.spawnedBy;
        const parentId = spawner(currentConversationId);
        return peerPostRuns(currentMessages, currentConversationId, (id) =>
            id === parentId ? 'parent' : spawner(id) ? 'child' : 'peer');
    }, [currentMessages, currentConversationId, conversations]);

    // Diagnostic: log whenever the last human message is missing during streaming
    if (process.env.NODE_ENV === 'development' && streamingConversations.has(currentConversationId)) {
        const hasHumanMsg = currentMessages.some(m => m.role === 'human');
        const lastMsg = currentMessages[currentMessages.length - 1];
        if (!hasHumanMsg || lastMsg?.role !== 'human') {
            console.warn('🔍 DIAG: streaming but no terminal human message in currentMessages', {
                msgCount: currentMessages.length,
                roles: currentMessages.map(m => m.role),
                convId: currentConversationId?.slice(0, 8),
            });
        }
    }

    // Keep track of rendered messages for performance monitoring  
    const renderedCountRef = useRef(0);
    const renderedSystemMessagesRef = useRef<Set<string>>(new Set());

    // Track which conversations have received streaming content
    const conversationHasStreamedContent = useCallback((conversationId: string) => {
        return streamedPresence.has(conversationId);
    }, [streamedPresence]);

    useEffect(() => {
        // Only log when message count changes significantly, not on every render
        if (Math.abs(currentMessages.length - renderedCountRef.current) > 2) {
            if (isDebugLoggingEnabled()) {
                debugLog('Conversation messages updated:', {
                    messageCount: currentMessages.length,
                    previousCount: renderedCountRef.current,
                    displayOrder: isTopToBottom ? 'top-down' : 'bottom-up'
                });
            }
            renderedCountRef.current = currentMessages.length;
        }
    }, [isTopToBottom, currentMessages.length]);

    // Detect when OTHER conversations complete streaming
    useEffect(() => {
        const previousSet = previousStreamingStateRef.current;
        const wasCurrentStreaming = previousSet.has(currentConversationId);

        // Snapshot the current set for next render
        previousStreamingStateRef.current = new Set(streamingConversations);

        // Resolve any feedback placeholders left in 'pending' for conversations
        // that just finished streaming. The normal clear path is the
        // 'feedbackDelivered' SSE event, but if a stream ends WITHOUT ever
        // delivering the feedback, the placeholder would otherwise stay
        // 'pending' forever. We do NOT delete it (that would lose the user's
        // text since it was never injected into the model stream); instead we
        // strip the feedback flags so it becomes a normal human message.
        const finishedIds = [...previousSet].filter(id => !streamingConversations.has(id));
        if (finishedIds.length > 0) {
            convListRef.current?.setConversations((prev: any[]) =>
                prev.map(conv => {
                    if (!finishedIds.includes(conv.id)) return conv;
                    let changed = false;
                    const messages = conv.messages.map((msg: any) => {
                        if (msg._isFeedback && msg._feedbackStatus === 'pending') {
                            changed = true;
                            const { _isFeedback, _feedbackStatus, ...rest } = msg;
                            return rest;
                        }
                        return msg;
                    });
                    return changed ? { ...conv, messages } : conv;
                })
            );
        }

        if (wasCurrentStreaming && !isCurrentlyStreaming) {
            console.log('✅ Current conversation finished streaming');
            // Scroll behavior handled by scrollToBottom in ChatContext
        } else if (previousSet.size > streamingConversations.size) {
            // A background conversation finished
            console.log('📌 Background conversation finished - locking scroll position');
            recordManualScroll();
        }
    }, [isCurrentlyStreaming, streamingConversations, currentConversationId, recordManualScroll]);

    // Global conversations survive project switches — don't blank them
    const currentConvIsGlobal = conversations.find(c => c.id === currentConversationId)?.isGlobal === true;
    const currentConvIsGlobalRef = useRef(currentConvIsGlobal);
    currentConvIsGlobalRef.current = currentConvIsGlobal;


    // Listen for feedback delivery confirmation and remove the placeholder
    // feedback message from the conversation.  The model echoes feedback
    // inline in its response, so keeping the original would show it twice.
    useEffect(() => {
        const handleFeedbackDelivered = (event: CustomEvent) => {
            const { conversationId: fbConvId } = event.detail || {};
            if (!fbConvId) return;
            convListRef.current.setConversations((prev: any[]) =>
                prev.map(conv => {
                    if (conv.id !== fbConvId) return conv;
                    const filtered = conv.messages.filter(
                        (msg: any) => !(msg._isFeedback && msg._feedbackStatus === 'pending')
                    );
                    if (filtered.length === conv.messages.length) return conv;
                    return { ...conv, messages: filtered };
                })
            );
        };
        document.addEventListener('feedbackDelivered', handleFeedbackDelivered as unknown as EventListener);
        return () => document.removeEventListener('feedbackDelivered', handleFeedbackDelivered as unknown as EventListener);
    }, []);

    return (
        <div style={{ position: 'relative' }}>
            {/* Always-mounted overlay — shown/hidden via direct DOM manipulation
                to guarantee visibility before React's synchronous render blocks the thread */}
            <div
                ref={switchOverlayRef}
                style={{
                    position: 'absolute',
                    top: 0,
                    left: 0,
                    right: 0,
                    bottom: 0,
                    backgroundColor: 'rgba(0, 0, 0, 0.5)',
                    display: 'none',
                    justifyContent: 'center',
                    alignItems: 'center',
                    zIndex: 1000
                }}>
                <Spin size="large" tip="Loading conversation..." />
            </div>
            <div
                style={{
                    opacity: isLoadingConversation ? 0.5 : 1,
                    minHeight: '50px' // Ensure visibility detection
                }}
                className="conversation-messages-container"
                ref={messagesContainerRef}
            >
                {/* Branch lineage bar — renders only on branched conversations */}
                <LineageBar
                    conversationId={currentConversationId}
                    conversations={conversations}
                    onNavigate={(id) => activeChat.loadConversation(id)}
                />
                {/* Handoff trail: source notice ("continued in …") or the
                    continuation's inherited-document card.  Renders nothing
                    on an ordinary conversation.  See design/conversation-handoff.md */}
                <HandoffBanner
                    conversation={conversations.find(c => c.id === currentConversationId) as any}
                    conversations={conversations as any}
                    onNavigate={(id) => activeChat.loadConversation(id)}
                    onDocumentSaved={(id, handoff) => convList.setConversations(prev =>
                        prev.map(c => (c.id === id ? ({ ...c, handoff } as any) : c)))}
                />
                {/* Raw mode indicator banner */}
                {isRawMode && (
                    <div className="raw-mode-banner">
                        <CodeOutlined style={{ marginRight: 6 }} />
                        Raw Markdown View — <kbd>Ctrl+Shift+U</kbd> to return to rendered view
                        <Button
                            type="link" size="small"
                            icon={<EyeOutlined />}
                            onClick={() => activeChatRef.current.setDisplayMode(currentConversationId, 'pretty')}
                            style={{ marginLeft: 8, color: 'inherit' }}
                        >Rendered</Button>
                    </div>
                )}
                {/* Sticky rail: live / waiting-on-you tasks of this chat,
                    one chip each, click to scroll to the tile.  Renders
                    nothing when no task is in flight. */}
                <TaskRail bindings={visibleBindings} projectId={projectCtx.currentProject?.id ?? ''}
                    jobs={conversationJobs} onJobsChanged={refreshJobs} onJumpToJobStart={jumpToJobStart} />
                {/* Unanchored task tiles whose created_at predates the
                    earliest message in the chat (or the chat has no
                    messages at all).  Rendered at the head so the tile
                    sits above subsequent conversational turns. */}
                {splicedUnanchored.head.map(binding => tileSlot(binding,
                    <Suspense key={binding.id} fallback={null}>
                        <TaskCardInlineTile binding={binding} />
                    </Suspense>
                ))}
                {revisionMarkers.head.map(m => (
                    <RevisedTileMarker key={m.id} bindingId={m.bindingId} />
                ))}
                {displayMessages?.map((msg, index) => {
                    // A 'drafted' handoff notice is redundant once the
                    // 'handed_off' notice exists: both link to the same place.
                    if (isSupersededHandoffNotice(msg, currentMessages)) return null;
                    // The server's partial save of a turn streaming here: the
                    // live stream below shows the same text.
                    if (isLiveServerCheckpoint(msg, streamingConversations.has(currentConversationId))) return null;
                    // Convert display index to actual index for bottom-up mode
                    const windowOffset = currentMessages.length - windowedMessages.length;
                    const rawIndex = windowOffset + (isTopToBottom ? index : windowedMessages.length - 1 - index);
                    const actualIndex = rawIndex;
                    const nextActualIndex = actualIndex + 1;
                    const hasNextMessage = nextActualIndex < currentMessages.length;
                    const nextMessage = hasNextMessage ? currentMessages[nextActualIndex] : null;
                    const needsRetry = msg.role === 'human' &&
                        !isCurrentlyStreaming && !hasStreamedContent &&
                        (!hasNextMessage || nextMessage?.role !== 'assistant');
                    const needsResponse = msg.role === 'human' &&
                        !isCurrentlyStreaming &&
                        !hasStreamedContent &&
                        (actualIndex === currentMessages.length - 1 ||
                            (hasNextMessage && nextMessage?.role !== 'assistant'));

                    // Create a unique key for system messages to prevent duplicate logging
                    const systemMessageKey = msg.role === 'system' && msg.modelChange ?
                        `${msg.modelChange.from}->${msg.modelChange.to}` :
                        msg.content;

                    // Only log system messages once and only in development mode
                    if (process.env.NODE_ENV === 'development' &&
                        msg.role === 'system' &&
                        !renderedSystemMessagesRef.current.has(systemMessageKey)) {
                        renderedSystemMessagesRef.current.add(systemMessageKey);
                    }

                    // Bindings rendered just below this message:
                    //   - anchored (binding.anchor_message_id === msg.id)
                    //   - chronologically placed unanchored bindings whose
                    //     created_at falls between this message's timestamp
                    //     and the next message's timestamp
                    const explicitAnchored = msg.id ? bindingsByAnchor.get(msg.id) : undefined;
                    const unanchoredHere = splicedUnanchored.byMessageIdx.get(actualIndex);
                    const anchorBindings = (explicitAnchored || unanchoredHere)
                        ? [...(explicitAnchored ?? []), ...(unanchoredHere ?? [])]
                        : undefined;
                    // A post from another conversation: folded with its run.
                    // The run's line goes above whichever member is displayed first.
                    const peerRun = peerRuns.runAt[actualIndex];
                    const peerGrouped = !!peerRun && peerRun.indices.length > 1;
                    const prevShown = index > 0 ? actualIndex + (isTopToBottom ? -1 : 1) : -1;
                    const peerLeader = peerGrouped && (prevShown < 0 || peerRuns.runAt[prevShown] !== peerRun);
                    const peerFolded = peerGrouped && !expandedPeerRuns.has(peerRun!.key);
                    // Muted messages render collapsed until the user expands them.
                    const mutedCollapsed = !peerRun && !!msg.muted && !!msg.id && !expandedMutedIds.has(msg.id);
                    return <React.Fragment key={`msg-frag-${messageKeys[actualIndex] ?? (msg.id || actualIndex)}`}>{peerLeader && peerRun && (
                        <PeerPostGroupHeader run={peerRun} open={!peerFolded}
                            onToggle={() => togglePeerRun(peerRun.key)} />
                    )}<div
                        // Use message ID as key instead of index
                        data-message-index={actualIndex}
                        style={peerFolded ? { display: 'none' }
                            : continuesHeldTurn(currentMessages, actualIndex) ? heldTurnSeam(isTopToBottom) : undefined}
                        className={`message ${msg.role || ''}${msg.muted ? ' muted' : ''}${mutedCollapsed ? ' muted-collapsed' : ''}${needsResponse
                            ? ' needs-response' : ''
                            }`}
                    >
                        {/* Handle system messages with model changes first */}
                        {msg.role === 'system' && msg.modelChange ? (
                            <ModelChangeNotification
                                previousModel={msg.modelChange.from}
                                changeKey={msg.modelChange.changeKey}
                                newModel={msg.modelChange.to}
                            />
                        ) : msg.role === 'system' && msg.projectChange ? (
                            // Server-authored: the conversation changed project or
                            // global scope here.  Its content is for the model.
                            <ProjectChangeNotification change={msg.projectChange} />
                        ) : msg.role === 'peer' && msg.peerPost && peerRun ? (
                            // Server-authored: another conversation posted this.
                            // One line until opened; nothing while its run is folded.
                            peerFolded ? null : (
                                <PeerPostRow
                                    post={msg.peerPost}
                                    kind={peerRuns.kindAt[actualIndex] || 'post'}
                                    muted={!!msg.muted}
                                    at={messageTime(msg)}
                                    grouped={peerGrouped}
                                    onNavigate={(id) => activeChat.loadConversation(id)}
                                    actions={<MessageActions message={msg} actualIndex={actualIndex}
                                        isEditing={false} needsResponse={false} />}
                                    renderBody={(text) => isRawMode ? <RawMarkdownView content={text} /> : (
                                        <MessageIdContext.Provider value={msg.id}>
                                            <LazyMarkdownRenderer markdown={text} enableCodeApply={enableCodeApply}
                                                onOpenShellConfig={onOpenShellConfig} isStreaming={false} role="assistant" />
                                        </MessageIdContext.Provider>
                                    )}
                                />
                            )
                        ) : msg.role === 'peer' && msg.peerPost ? (
                            // A notice with an action: never folded, its button stays in view.
                            <PeerPostNotice
                                post={msg.peerPost}
                                muted={!!msg.muted}
                                onNavigate={(id) => activeChat.loadConversation(id)}
                                actions={<MessageActions message={msg} actualIndex={actualIndex}
                                    isEditing={false} needsResponse={false} />}
                            />
                        ) : msg.role === 'system' && msg.handoffNotice ? (
                            // Local-only notice: muted, never sent to the model.
                            // Links forward to the continuation once one exists.
                            <HandoffNotice
                                message={msg}
                                conversationId={currentConversationId}
                                conversations={conversations as any}
                                onNavigate={(id) => activeChat.loadConversation(id)}
                            />
                        ) : msg.role === 'system' && msg.agentNotice ? (
                            // Local-only seam: an agent was turned on or off here.
                            <AgentSeam notice={msg.agentNotice} />
                        ) : msg.refusal ? (
                            // The provider's safety classifier declined or stopped
                            // this turn: the refusal card, from the record.
                            <RefusalCard record={msg.refusal as any} muted={!!msg.muted}
                                conversationId={currentConversationId} messages={currentMessages}
                                index={actualIndex} />
                        ) : msg.contextRecovery ? (
                            // A refused prompt that could not be recovered:
                            // the recovery card, in place of the error text.
                            <ContextRecoveryCard record={msg.contextRecovery as any}
                                conversationId={currentConversationId} messages={currentMessages} />
                        ) : (
                            // Skip rendering empty messages entirely
                            hasRenderableBody(msg) ? (
                                // Regular message rendering for messages with content
                                <>
                                    {msg.role === 'human' && (
                                        <div className="message-header" style={{ display: editingMessageIndex === actualIndex ? 'none' : 'flex', justifyContent: 'space-between', paddingRight: '8px' }}>
                                            <div className="message-sender">
                                                You{msg._isFeedback && msg._feedbackStatus === 'pending' && (
                                                    <span style={{
                                                        color: '#faad14',
                                                        fontSize: '12px',
                                                        marginLeft: '4px',
                                                        fontStyle: 'italic'
                                                    }}>(pending feedback)</span>
                                                )}{msg.muted && (
                                                    <span
                                                        onClick={() => msg.id && toggleMutedExpanded(msg.id)}
                                                        title={mutedCollapsed ? 'Show muted message' : 'Hide muted message'}
                                                        style={{
                                                        fontSize: '12px',
                                                        marginLeft: '4px',
                                                        fontStyle: 'italic',
                                                        fontWeight: 'normal',
                                                        cursor: 'pointer'
                                                    }}>{mutedCollapsed ? '▸' : '▾'} (muted · ~{Math.ceil((msg.content?.length || 0) / 4).toLocaleString()} tokens)</span>
                                                )}:
                                            </div>
                                            <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
                                                <MessageActions
                                                    message={msg}
                                                    actualIndex={actualIndex}
                                                    isEditing={editingMessageIndex === actualIndex}
                                                    needsResponse={needsRetry}
                                                    enableCodeApply={enableCodeApply}
                                                    onOpenShellConfig={onOpenShellConfig}
                                                />
                                                <EditSection index={actualIndex} isInline={true} />
                                            </div>
                                        </div>
                                    )}

                                    {/* Only show edit section when editing, otherwise show message content */}
                                    {msg.role === 'human' && editingMessageIndex === actualIndex ? (
                                        <EditSection index={actualIndex} isInline={false} />
                                    ) : msg.role === 'human' && (msg.content || (msg.images && msg.images.length > 0) || (msg.documents && msg.documents.length > 0)) ? (
                                        <>
                                            {/* Display attached documents as chips */}
                                            {msg.documents && msg.documents.length > 0 && (
                                                <div style={{
                                                    marginBottom: '8px',
                                                    display: 'flex',
                                                    gap: '6px',
                                                    flexWrap: 'wrap'
                                                }}>
                                                    {msg.documents.map((doc, docIdx) => (
                                                        <DocumentChip key={docIdx} doc={doc} inline />
                                                    ))}
                                                </div>
                                            )}
                                            {/* Display attached images if present */}
                                            {msg.images && msg.images.length > 0 && (
                                                <div style={{
                                                    marginBottom: '12px',
                                                    display: 'flex',
                                                    gap: '8px',
                                                    flexWrap: 'wrap'
                                                }}>
                                                    {msg.images.map((img, imgIndex) => (
                                                        <div key={imgIndex} style={{
                                                            position: 'relative',
                                                            display: 'inline-block'
                                                        }}>
                                                            <AntImage
                                                                src={`data:${img.mediaType};base64,${img.data}`}
                                                                alt={img.filename || 'Attached image'}
                                                                width={120}
                                                                height={120}
                                                                style={{ objectFit: 'cover', borderRadius: '4px', border: '1px solid #d9d9d9' }}
                                                                preview={{ mask: <PictureOutlined /> }}
                                                            />
                                                            {img.filename && <div style={{ fontSize: '11px', textAlign: 'center', marginTop: '4px', maxWidth: '120px', overflow: 'hidden', textOverflow: 'ellipsis' }}>{img.filename}</div>}
                                                        </div>
                                                    ))}
                                                </div>
                                            )}
                                            {/* Only render message content if there's actual text content */}
                                            {msg.content && <div className="message-content">
                                                {isRawMode ? (
                                                    <RawMarkdownView content={msg.content} />
                                                ) : (
                                                    <MessageIdContext.Provider value={msg.id}>
                                                        <LazyMarkdownRenderer
                                                            markdown={msg.content}
                                                            enableCodeApply={enableCodeApply}
                                                            onOpenShellConfig={onOpenShellConfig}
                                                            isStreaming={false}
                                                            role={msg.role as 'human' | 'assistant' | 'system'}
                                                        />
                                                    </MessageIdContext.Provider>
                                                )}
                                            </div>}
                                        </>
                                    ) : msg.role === 'assistant' && msg.content ? (
                                        <>
                                            <div className="message-header" style={{ display: 'flex', justifyContent: 'space-between', paddingRight: '8px' }}>
                                                <div className="message-sender">AI<TurnModeMark mark={turnMarkFor(currentMessages, actualIndex)} />{msg.muted && (
                                                    <span style={{
                                                        fontSize: '12px',
                                                        marginLeft: '4px',
                                                        fontStyle: 'italic',
                                                        fontWeight: 'normal'
                                                    }}>(muted · ~{Math.ceil((msg.content?.length || 0) / 4).toLocaleString()} tokens)</span>
                                                )}:</div>
                                                <MessageActions
                                                    message={msg}
                                                    actualIndex={actualIndex}
                                                    isEditing={false}
                                                    needsResponse={needsRetry}
                                                    enableCodeApply={enableCodeApply}
                                                    onOpenShellConfig={onOpenShellConfig}
                                                />
                                            </div>
                                            <div className="message-content">
                                                {isRawMode ? (
                                                    <RawMarkdownView content={msg.content} />
                                                ) : (
                                                    <MessageIdContext.Provider value={msg.id}>
                                                        <LazyMarkdownRenderer
                                                            markdown={msg.content}
                                                            enableCodeApply={enableCodeApply}
                                                            onOpenShellConfig={onOpenShellConfig}
                                                            isStreaming={false}
                                                            role={msg.role as 'human' | 'assistant' | 'system'}
                                                        />
                                                    </MessageIdContext.Provider>
                                                )}
                                            </div>
                                        </>
                                    ) : null}
                                </>
                            ) : null
                        )}
                    </div>
                    {/* Seam ribbon — persistent marker below the message where
                        the highlighted bead thread was parked. */}
                    {activeSeam && activeSeam.seamIndex === actualIndex && (
                        <SeamRibbon seam={activeSeam} />
                    )}
                    {anchorBindings?.map(binding => tileSlot(binding,
                        <Suspense key={binding.id} fallback={null}>
                            <TaskCardInlineTile binding={binding} />
                        </Suspense>
                    ))}
                    {revisionMarkers.byMessageIdx.get(actualIndex)?.map(m => (
                        <RevisedTileMarker key={m.id} bindingId={m.bindingId} />
                    ))}
                    </React.Fragment>;
                })}

                {/* Unanchored tiles belonging after the last persisted
                    message.  Earlier ones are spliced inline above (see
                    splicedUnanchored.byMessageIdx in the render loop).
                    Tiles stay visible after completion (collapsing to a
                    receipt 8 s after terminal) so the result is seen. */}
                {revisionMarkers.tail.map(m => (
                    <RevisedTileMarker key={m.id} bindingId={m.bindingId} />
                ))}
                {splicedUnanchored.tail.map(binding => tileSlot(binding,
                    <Suspense key={binding.id} fallback={null}>
                        <TaskCardInlineTile binding={binding} />
                    </Suspense>
                ))}
                {/* Tiles of the turn still streaming: after the live reply
                    (portal into StreamedContent's slot) when it is mounted,
                    else here. */}
                {splicedUnanchored.inFlight.length > 0 && (() => {
                    const tiles = splicedUnanchored.inFlight.map(binding => tileSlot(binding,
                        <Suspense key={binding.id} fallback={null}>
                            <TaskCardInlineTile binding={binding} />
                        </Suspense>
                    ));
                    return inFlightSlot ? createPortal(tiles, inFlightSlot) : tiles;
                })()}
                {/* Task state changes observed while here, posted next to
                    the composer with a link back to the tile. */}
                <TaskUpdateFeed
                    conversationId={currentConversationId}
                    projectId={projectCtx.currentProject?.id ?? ''}
                    bindings={visibleBindings}
                    atBottomIds={bottomBindingIds}
                />
                {/* A managed job the rail was showing has finished: one
                    card with the outcome.  Reads the SETTLED list, so a
                    job that came and went inside a turn posts nothing. */}
                <JobExitFeed
                    conversationId={currentConversationId}
                    projectId={projectCtx.currentProject?.id ?? ''}
                    jobs={settledConversationJobs}
                    onJumpToJobStart={jumpToJobStart}
                />

                {/* Fallback for when no messages to display */}
                {(!displayMessages || displayMessages.length === 0) && (awaitingBody ? (
                    <div className="conversation-awaiting-body" style={{
                        display: 'flex',
                        justifyContent: 'center',
                        alignItems: 'center',
                        gap: 8,
                        padding: '2rem',
                        color: '#999'
                    }}>
                        {isLoadingConversation && <Spin size="small" />}
                        {isLoadingConversation ? 'Loading conversation…' : "This conversation's messages have not loaded yet."}
                    </div>
                ) : (
                    <div style={{
                        textAlign: 'center',
                        padding: '2rem',
                        color: '#999'
                    }}>
                        No messages in this conversation yet.
                    </div>
                ))}
            </div>
        </div>
    );
});

// Set display name for debugging
Conversation.displayName = 'Conversation';

export default Conversation;
