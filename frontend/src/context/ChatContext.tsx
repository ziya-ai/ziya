import React, { createContext, ReactNode, useContext, useState, useEffect, useLayoutEffect, Dispatch, SetStateAction, useRef, useCallback, useMemo } from 'react';
import { StreamingProvider } from './StreamingContext';
import { ScrollProvider } from './ScrollContext';
import { ConversationListProvider } from './ConversationListContext';
import { ActiveChatProvider } from './ActiveChatContext';
import { StreamedContentProvider } from './StreamedContentContext';
import { Conversation, Message, ConversationFolder } from "../utils/types";
import type { TaskBinding } from '../types/task_binding';
import { v4 as uuidv4 } from "uuid";
import { isDuplicateMessage, serverCheckpointIndex } from '../utils/messageDedup';
import { db } from '../utils/db';
import { buildSearchPattern } from '../utils/searchPattern';
import * as syncMerge from '../utils/syncMerge';
import { readConversationsByIds } from '../utils/idbTargetedRead';
import { SWITCH_HYDRATE_BUDGET_MS, BUDGET_EXPIRED, withinBudget, usableLocalBody } from '../utils/switchHydration';
import { getChatWithRetry } from '../utils/serverLoadRetry';
import { detectProjectSwitch } from '../utils/projectSwitchDetect';
import {
    addMissingConversations, conversationFromServerChat,
    createdConversationIds, createdConversationsProject,
    answerLanded, applyOrganizedMetadata, refreshSettledConversation,
    settledCreatedIds, startedChildIds,
    listedInProject, unknownServerTurnIds, unattachedServerTurnOwners,
} from '../utils/backendCreatedConversations';
import { forkLineageFields } from '../utils/lineage';
import { heldResponseMessage } from '../utils/heldResponse';
import { detectIncompleteResponse } from '../utils/responseUtils';
import { outcomeOfTurnStatus } from '../utils/unreadOutcome';
import { importWithRetry } from '../utils/lazyWithRetry';
// `uiMessage` alias for scopes where a local `message` parameter shadows the
// antd export (addMessageToConversation takes a Message argument named
// `message`).  One import statement, to satisfy no-duplicate-imports.
import { message, message as uiMessage } from 'antd';
import { recoverShellMessages, isKnownCompleteShell, heldBodyCount, partitionHeldMessages, composerTextFromHeld, applyQueuedToRecovered } from '../utils/shellRecovery';
import { loadHeldMessages, saveHeldMessages, clearHeldMessages, heldMessagesKey } from '../utils/heldMessageStore';
import { dispatchComposerInject } from '../utils/composerInject';
import { foreignHomeProject, appendToHomeProject } from '../utils/foreignConversation';
import { useTheme } from './ThemeContext';
import { useConfig } from './ConfigContext';
import { useProject, readLastProjectId } from './ProjectContext';
import { projectSync } from '../utils/projectSync';
import { isInstanceHalted, onInstanceHalt } from '../utils/instanceIdentity';
import { selectDirtyConversations, flushPendingDirtyOnPagehide } from '../utils/pagehideFlush';
import { registerFlightGauge, bumpSetTransitions, bumpFlightCounter } from '../utils/flightRecorder';
import { chatGaugeValues } from '../utils/chatFlightGauge';
import { stripToShell } from '../utils/conversationShell';
import { reuseEqualMessages } from '../utils/messageReuse';
import {
    ACTIVE_CHAT_TURNS_EVENT, CHAT_TURN_ORPHANED_EVENT, ownedStreamIds,
} from '../utils/chatTurnReattach';
import { getTabState, setTabState } from '../utils/tabState';
import * as syncApi from '../api/conversationSyncApi';
import { useServerStatus } from './ServerStatusContext';
import * as folderSyncApi from '../api/folderSyncApi';
import { useDelegatePolling } from '../hooks/useDelegatePolling';
import { gcEmptyConversations, purgeExpiredConversations } from '../utils/retentionPurge';
import { useDelegateStreaming } from '../hooks/useDelegateStreaming';
import { folderIsEffectivelyGlobal, conversationIsEffectivelyGlobal } from '../utils/folderUtil';
import type { ThinkingBlockData } from '../utils/thinkingBlocks';
import { PLACEHOLDER_TITLES, shouldDeriveTitleFromMessage, deriveTitleFromMessage } from '../utils/conversationTitle';
const TERMINAL_PLAN_STATUSES = new Set(['completed', 'completed_partial', 'cancelled']);

/** Return true when the server folder should replace the local copy. */
function serverFolderWins(local: ConversationFolder | undefined, server: ConversationFolder): boolean {
    if (!local) return true;
    if ((server.updatedAt || 0) > (local.updatedAt || 0)) return true;
    // Server says terminal but local still says active → server wins (status can't regress)
    if (server.taskPlan && TERMINAL_PLAN_STATUSES.has(server.taskPlan.status)
        && local.taskPlan && !TERMINAL_PLAN_STATUSES.has(local.taskPlan.status)) return true;
    return false;
}

export type ProcessingState = 'idle' | 'sending' | 'awaiting_model_response' | 'held_for_priority' | 'processing_tools' | 'awaiting_tool_response' | 'tool_throttling' | 'tool_limit_reached' | 'model_thinking' | 'error';

interface ConversationProcessingState {
    state: ProcessingState;
    toolExecutionCount?: number;
    throttlingDelay?: number;
    lastToolName?: string;
    lastUpdated: number;
}

interface ChatContext {
    // streamedContentMap / reasoningContentMap are deliberately NOT in this
    // value: they change on every streaming flush, and every consumer of
    // this context re-rendered with them.  Read them through
    // StreamedContentContext.  reasoningContentMap is keyed by TURN id,
    // never persisted, and retained across stream end for the session.
    lastResponseIncomplete: boolean;
    setStreamedContentMap: Dispatch<SetStateAction<Map<string, string>>>;
    setReasoningContentMap: Dispatch<SetStateAction<Map<string, ThinkingBlockData[]>>>;
    isStreaming: boolean;
    getProcessingState: (conversationId: string) => ProcessingState;
    // Epoch ms of the last processing-state activity for a conversation
    // (state transition, or a ≥30s-stale refresh while content streams).
    // The sidebar shows this while a row is streaming, since lastAccessedAt
    // only moves when a message is appended.
    getProcessingActivityAt: (conversationId: string) => number | undefined;
    updateProcessingState: (conversationId: string, state: ProcessingState) => void;
    isStreamingAny: boolean;
    setIsStreaming: Dispatch<SetStateAction<boolean>>;
    setConversations: Dispatch<SetStateAction<Conversation[]>>;
    conversations: Conversation[];
    // False until the conversation list has been populated at least once for
    // the current project (from IndexedDB preload OR the server sync).
    // Distinguishes "still loading" from "genuinely zero conversations" —
    // without it, a cold start into a large project is indistinguishable
    // from an empty project, and the sidebar renders blank with no feedback.
    hasLoadedConversations: boolean;
    isLoadingConversation: boolean;
    isProjectSwitching: boolean;
    currentConversationId: string;
    streamingConversations: Set<string>;
    addStreamingConversation: (id: string) => void;
    removeStreamingConversation: (id: string) => void;
    // Conversations whose bound task card has a run in flight.
    // Distinct from streamingConversations so the conversation list
    // can render a different affordance (gear) for "task running"
    // vs the dots-spinner used for chat streaming.
    runningTaskConversations: Set<string>;
    addRunningTaskConversation: (id: string) => void;
    removeRunningTaskConversation: (id: string) => void;
    /**
     * Task bindings per conversation, for the sidebar's per-status gear
     * cluster.  A MAP OF BINDINGS rather than more boolean Sets: the
     * previous design carried one Set for "running", and generalizing it
     * to eight statuses — several of them terminal-but-interesting, with
     * a count each — would mean eight Sets to keep mutually consistent,
     * where the underlying data is one list per conversation and every
     * status is a projection of it.  Sets also cannot carry a count.
     *
     * Keeps ``runningTaskConversations`` untouched above: that Set is set
     * optimistically at launch (before any run record exists) to make the
     * gear appear immediately, which this map cannot do because it is
     * populated from server state.  The two answer different questions.
     */
    conversationTaskBindings: Map<string, TaskBinding[]>;
    setConversationTaskBindings: (id: string, bindings: TaskBinding[]) => void;
    setCurrentConversationId: (id: string) => void;
    addMessageToConversation: (message: Message, targetConversationId: string, isNonCurrentConversation?: boolean) => void;
    currentMessages: Message[];
    loadConversation: (id: string) => void;
    // initialTitle: seed the conversation title instead of the 'New
    // Conversation' placeholder (used by "launch card in new conversation"
    // to name the chat after the card).  Returns the new conversation id so
    // callers can immediately bind/navigate to it.
    startNewChat: (specificFolderId?: string | null, initialTitle?: string) => Promise<string | undefined>;
    // Create a new conversation that lives only in React state for the
    // current UX session. Never written to IndexedDB or pushed to the
    // server. See promoteEphemeralToRetained for converting later.
    startNewEphemeralChat: (specificFolderId?: string | null) => Promise<void>;
    promoteEphemeralToRetained: (conversationId: string) => Promise<void>;
    loadConversationAndScrollToMessage: (conversationId: string, messageIndex: number) => Promise<void>;
    isTopToBottom: boolean;
    dbError: string | null;
    setIsTopToBottom: Dispatch<SetStateAction<boolean>>;
    scrollToBottom: () => void;
    userHasScrolled: boolean;
    setUserHasScrolled: Dispatch<SetStateAction<boolean>>;
    recordManualScroll: () => void;
    folders: ConversationFolder[];
    setFolders: Dispatch<SetStateAction<ConversationFolder[]>>;
    currentFolderId: string | null;
    setCurrentFolderId: (id: string | null) => void;
    createFolder: (name: string, parentId?: string | null) => Promise<string>;
    moveConversationToFolder: (conversationId: string, folderId: string | null) => Promise<void>;
    updateFolder: (folder: ConversationFolder) => Promise<void>;
    folderFileSelections: Map<string, string[]>;
    setFolderFileSelections: Dispatch<SetStateAction<Map<string, string[]>>>;
    deleteFolder: (id: string) => Promise<void>;
    setDisplayMode: (conversationId: string, mode: 'raw' | 'pretty') => void;
    // Saved per-conversation model pin (alias, or null to clear).  Persists.
    setConversationModelPreference: (conversationId: string, model: string | null) => void;
    // Saved per-conversation research selectors (or null to clear).  Persists.
    setConversationResearchPreference: (conversationId: string, preference: Record<string, string> | null) => void;
    toggleMessageMute: (conversationId: string, messageIndex: number) => void;
    removeMessage: (conversationId: string, messageIndex: number) => void;
    replaceMessages: (conversationId: string, update: (messages: Message[]) => Message[], extra?: Partial<Conversation>) => void;
    editingMessageIndex: number | null;
    setEditingMessageIndex: (index: number | null) => void;
    throttlingRecoveryData: Map<string, { toolResults?: any[]; partialContent?: string }>;
    setThrottlingRecoveryData: (data: Map<string, any>) => void;
    moveChatToGroup: (chatId: string, groupId: string | null) => Promise<void>;
    toggleConversationGlobal: (conversationId: string) => Promise<void>;
    moveConversationToProject: (conversationId: string, targetProjectId: string) => Promise<void>;
    copyConversationToProject: (conversationId: string, targetProjectId: string) => Promise<void>;
    moveFolderToProject: (folderId: string, targetProjectId: string) => Promise<void>;
    toggleFolderGlobal: (folderId: string) => Promise<void>;
    forkConversation: (conversationId: string) => Promise<string | null>;
    setChatContexts: (chatId: string, contextIds: string[], skillIds: string[], additionalFiles: string[], additionalPrompt: string | null) => Promise<void>;
}

const chatContext = createContext<ChatContext | undefined>(undefined);

interface ChatProviderProps {
    children: ReactNode;
}

export function ChatProvider({ children }: ChatProviderProps) {
    const renderStart = useRef(performance.now());
    const { isDarkMode } = useTheme();
    const { isEphemeralMode } = useConfig();
    const { currentProject, switchProject } = useProject();
    const { isServerReachable } = useServerStatus();
    const renderCount = useRef(0);
    const [streamedContentMap, setStreamedContentMap] = useState(() => new Map<string, string>());
    const [reasoningContentMap, setReasoningContentMap] = useState(() => new Map<string, ThinkingBlockData[]>());
    // Read by the flight-recorder gauge below.
    const reasoningContentMapRef = useRef(reasoningContentMap);
    reasoningContentMapRef.current = reasoningContentMap;
    const [isTopToBottom, setIsTopToBottom] = useState<boolean>(() => {
        try { return JSON.parse(localStorage.getItem('ZIYA_TOP_DOWN_MODE') || 'true'); } catch { return true; }
    });
    const [processingStates, setProcessingStates] = useState(() => new Map<string, ConversationProcessingState>());
    const [conversations, setConversations] = useState<Conversation[]>([]);
    const [streamingConversations, setStreamingConversations] = useState<Set<string>>(() => new Set());
    // isStreaming / isStreamingAny are DERIVED from streamingConversations, the
    // single source of truth. Previously they were independent useState booleans
    // written directly by external callers (chatApi, StreamedContent, etc.); a
    // missed setIsStreaming(false) left the boolean stuck true while the Set was
    // empty, permanently greying the diff Apply button across turns. Deriving
    // them removes that desync class entirely. setIsStreaming is kept as a no-op
    // shim so the external call sites still compile — their real effect is the
    // add/removeStreamingConversation Set mutation they already perform.
    const isStreaming = streamingConversations.size > 0;
    const isStreamingAny = streamingConversations.size > 0;
    const setIsStreaming: Dispatch<SetStateAction<boolean>> = useCallback(() => {}, []);
    const [runningTaskConversations, setRunningTaskConversations] = useState<Set<string>>(() => new Set());
    const [conversationTaskBindings, setConversationTaskBindingsState] = useState<Map<string, TaskBinding[]>>(() => new Map());
    const [isLoadingConversation, setIsLoadingConversation] = useState(false);
    // Gates the sidebar's "loading" vs "empty" distinction.  Set true by the
    // first commit of a conversation list for a project — whichever of the
    // IDB preload or the server sync gets there first — and reset to false
    // when the project changes so the next project shows its own spinner
    // rather than inheriting the previous project's "loaded" state.
    // Never gates data flow; purely a UI affordance.
    const [hasLoadedConversations, setHasLoadedConversations] = useState(false);
    const [isProjectSwitching, setIsProjectSwitching] = useState(false);
    const [isInitialized, setIsInitialized] = useState(false);
    const [userHasScrolled, setUserHasScrolled] = useState(false);
    const [currentConversationId, setCurrentConversationId] = useState<string>('');
    // The conversation a click is moving to while its messages are read
    // (loadConversation reads before it switches).  The sidebar highlights
    // this one at once, so the row the user clicked lights on the click
    // instead of when the view switches.  null when no load is in flight.
    const [selectingConversationId, setSelectingConversationId] = useState<string | null>(null);
    const currentMessagesRef = useRef<Message[]>([]);
    // Which conversation currentMessagesRef's contents belong to.  The
    // stale-ref stability branches in the currentMessages memo may only
    // return the ref while it still describes the conversation named by
    // currentConversationId — presenting another conversation's messages
    // under a new id is how a send packages one conversation's context
    // under another conversation's target (the cross-project content leak).
    const currentMessagesOwnerRef = useRef<string>('');
    const currentConversationRef = useRef<string>('');
    // The conversation the user EXPLICITLY navigated to (loadConversation),
    // as opposed to one the project-switch preload selected passively. Reset
    // when a switch begins; consulted when the switch's server sync commits
    // so a click made while the sync was still running is never undone by
    // the sync's own relocation logic.
    const userSelectedConversationRef = useRef<string | null>(null);
    // Set when the user moves the conversation they are viewing to another
    // project.  The move switches to that project; PROJECT_CLEAR and the
    // switch preload read this to keep the conversation in state and
    // selected instead of blanking the pane and selecting the target's
    // saved or most recent conversation.  The preload clears it.
    const followMoveRef = useRef<{ conversationId: string; projectId: string; conv: Conversation } | null>(null);
    const conversationIdRestored = useRef(false);
    // The id the empty-list effect sets before anything has loaded.  Not a
    // selection: the restore effect may replace it until the user uses it.
    const placeholderConversationIdRef = useRef<string | null>(null);

    // ── Per-project conversation ID persistence ─────────────────────
    // Store the last-active conversation per project so switching back
    // to a project restores the user's previous position.
    const _projectConvKey = (pid: string) => `ZIYA_PROJECT_CONV_${pid}`;

    const saveProjectConversationId = useCallback((projectId: string, conversationId: string) => {
        if (!projectId || !conversationId) return;
        try { localStorage.setItem(_projectConvKey(projectId), conversationId); }
        catch { /* quota exceeded — non-fatal */ }
    }, []);

    const loadProjectConversationId = useCallback((projectId: string): string | null => {
        if (!projectId) return null;
        try { return localStorage.getItem(_projectConvKey(projectId)); }
        catch { return null; }
    }, []);

    // Restore conversation ID from localStorage ONLY if not in ephemeral mode
    // This must run AFTER config is loaded AND after conversations are initialized
    // CRITICAL: Only run ONCE to prevent overwriting user's current conversation
    useEffect(() => {
        // A placeholder id does not count as a selection.  With no IndexedDB
        // shells, init ends with an empty list, the empty-list effect sets a
        // placeholder, and the server sync fills the list only afterwards;
        // requiring an empty id skipped this restore for good and left the
        // tab on a conversation that does not exist.  Once the user has used
        // the placeholder (it is in the list) it is real and is kept.
        const holdsPlaceholder = !!currentConversationId
            && currentConversationId === placeholderConversationIdRef.current
            && !conversationsRef.current.some(c => c.id === currentConversationId);
        if (!isEphemeralMode && isInitialized && conversationsRef.current.length > 0 && !conversationIdRestored.current && (!currentConversationId || holdsPlaceholder)) {
            conversationIdRestored.current = true; // Mark as restored to prevent re-running
            // loadConversation, not a bare setCurrentConversationId: the
            // restored entry is often a shell the first sync deferred, and
            // shells hydrate "on open" -- which never comes for the
            // conversation already on screen.
            try {
                const savedCurrentId = getTabState('ZIYA_CURRENT_CONVERSATION_ID');
                if (savedCurrentId) {
                    // CRITICAL: Only restore if the conversation actually exists
                    const conversationExists = conversationsRef.current.some(c => c.id === savedCurrentId);
                    if (conversationExists) {
                        console.log('🔄 RESTORED: Last active conversation ID:', savedCurrentId);
                        void loadConversation(savedCurrentId);
                    } else {
                        console.warn('⚠️ Saved conversation ID not found in loaded conversations:', savedCurrentId);
                        // Use the most recent conversation instead
                        const mostRecent = conversationsRef.current.reduce((a, b) =>
                            (b.lastAccessedAt || 0) > (a.lastAccessedAt || 0) ? b : a
                        );
                        void loadConversation(mostRecent.id);
                    }
                } else if (conversationsRef.current.length > 0) {
                    // No saved ID, use most recent
                    const mostRecent = conversationsRef.current.reduce((a, b) =>
                        (b.lastAccessedAt || 0) > (a.lastAccessedAt || 0) ? b : a
                    );
                    void loadConversation(mostRecent.id);
                }
            } catch (e) {
                console.warn('Failed to restore current conversation ID:', e);
            }
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [isEphemeralMode, isInitialized, conversations.length]);

    // Persist top-down mode preference
    useEffect(() => {
        localStorage.setItem('ZIYA_TOP_DOWN_MODE', JSON.stringify(isTopToBottom));
    }, [isTopToBottom]);
    const initializationStarted = useRef(false);
    const [folders, setFolders] = useState<ConversationFolder[]>([]);
    const [dbError, setDbError] = useState<string | null>(null);
    const [currentFolderId, setCurrentFolderId] = useState<string | null>(null);
    const folderRef = useRef<string | null>(null);
    const [folderFileSelections, setFolderFileSelections] = useState<Map<string, string[]>>(new Map());
    // Retired: titles are no longer sliced to the sidebar width
    // (design/visual-refresh.md, stage 4).  Kept as a stable value so the
    // context shape and MUIChatHistory's props stay unchanged.
    const dynamicTitleLength = 50;
    const setDynamicTitleLength = useCallback((_length: number) => {}, []);
    const processedModelChanges = useRef<Set<string>>(new Set());
    const saveQueue = useRef<Promise<void>>(Promise.resolve());
    const saveDebounceTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
    const pendingSaveConversations = useRef<Conversation[] | null>(null);
    const pendingSaveChangedIds = useRef<Set<string>>(new Set());
    const dualWriteTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const pendingDirtyIdsRef = useRef<Set<string>>(new Set());

    const KNOWN_SERVER_IDS_MAX = 5000; // Cap to prevent unbounded growth during idle polling

    const [lastResponseIncomplete, setLastResponseIncomplete] = useState<boolean>(false);
    const isRecovering = useRef<boolean>(false);
    const lastRecoveryAttempt = useRef<number>(0);
    const RECOVERY_COOLDOWN = 5000; // 5 seconds between recovery attempts
    const recoveryInProgress = useRef<boolean>(false);
    const consecutiveRecoveries = useRef<number>(0);
    const MAX_CONSECUTIVE_RECOVERIES = 3;
    const messageUpdateCount = useRef(0);
    // Assigned during render.  Nothing nested in this component may read
    // `conversations` (or `currentMessages`) directly: memoised callbacks
    // keep older renders' closure scopes alive, and a scope that holds the
    // list pins that render's copy of every conversation.  Read the refs.
    // Enforced by context/__tests__/renderScopeCapture.test.ts.
    const conversationsRef = useRef(conversations);
    conversationsRef.current = conversations;
    const streamingConversationsRef = useRef(streamingConversations);
    // Home project of every conversation that has been open or streaming,
    // kept across project switches (PROJECT_CLEAR empties `conversations`),
    // so a message arriving for one after a switch goes home
    // (utils/foreignConversation.ts).
    const conversationHomeRef = useRef<Map<string, string>>(new Map());
    const routedToHomeRef = useRef<Set<string>>(new Set());
    // The viewed project, read by addMessageToConversation (foreign routing)
    // and the pagehide flush, neither of which re-binds on a switch.
    const currentProjectIdRef = useRef<string | null>(currentProject?.id ?? null);
    currentProjectIdRef.current = currentProject?.id ?? null;
    // Read by the streaming-probe reply, which lives in an effect that must
    // not re-subscribe on every flush.
    const streamedContentMapRef = useRef(streamedContentMap);
    streamedContentMapRef.current = streamedContentMap;
    // Latest syncWithServer closure, published by the sync effect below so
    // the stream-end effect can trigger an immediate poll.  Null while no
    // sync effect is mounted (pre-init, ephemeral mode, between projects).
    const syncWithServerRef = useRef<(() => Promise<void>) | null>(null);
    // Edge detector for streaming → idle; sized so a plain size compare
    // works without retaining the previous Set.
    const prevStreamingCountRef = useRef<number>(0);

    // Conversation ids whose streaming state was learned from ANOTHER tab's
    // BroadcastChannel messages (streaming-chunk / streaming-state) rather
    // than from this tab's own sendPayload.  Kept separate because:
    //  1. syncWithServer skips polling while this tab is streaming, on the
    //     grounds that its own state is authoritative mid-turn.  That does
    //     not hold for a stream another tab owns — we write nothing for it —
    //     so remote ids must not gate the poll.
    //  2. Their `streaming-ended` arrives only on the channel we learned
    //     them on.  Leaving that channel (project switch) means it can never
    //     arrive, so they must be dropped on leave or they pin the set forever.
    const remoteStreamingIdsRef = useRef<Set<string>>(new Set());
    // Epoch counter — bumped on every project-switch effect firing.  Stale
    // syncs (from a previously-mounted effect, or from an in-flight periodic
    // poll that started before the user switched) detect the mismatch at
    // every commit/write site and bail without overwriting state.
    const syncEpochRef = useRef<number>(0);
    // Re-entrancy guard for periodic polling.  Project-switch syncs use
    // syncEpochRef to displace stale syncs at write time, but periodic
    // ticks on a stable project don't bump the epoch — so without this
    // flag, multiple 30 s ticks can run concurrently when one is slow
    // (large hydration sets, slow IDB, slow server).  Concurrent ticks
    // race on shared refs and on setConversations, which has been
    // observed to drop just-created conversations from React state.
    const periodicSyncInFlightRef = useRef<boolean>(false);
    // Track which project has been server-synced to avoid duplicate syncs
    const serverSyncedForProject = useRef<string | null>(null);
    // The project the project-switch effect last ran for.  Unlike
    // serverSyncedForProject it changes on every switch, including one whose
    // server sync was skipped (streaming, hidden tab, unreachable server), so
    // returning to the last-synced project is still seen as a switch.
    const listLoadedForProject = useRef<string | null>(null);
    // Conversations confirmed present on the server (used to distinguish imports from server-deletions)
    const knownServerConversationIds = useRef<Set<string>>(new Set());
    // Tab-scoped record of IDs we've already issued a server-side
    // empty-shell delete for.  Without this, overlapping sync cycles
    // re-stage the same IDs and produce a flurry of 404 deletes after
    // the first successful one.
    const serverGcAttemptedIds = useRef<Set<string>>(new Set());
    const dirtyConversationIds = useRef<Set<string>>(new Set());
    const recentlyFetchedFullIds = useRef<Set<string>>(new Set());
    // Throttle for user-visible persistence-failure toasts.  Without this, a
    // sustained IDB or server-push outage during streaming would show a toast
    // per SSE chunk — unusable.
    const lastSaveErrorNotifyRef = useRef<number>(0);
    const [editingMessageIndex, setEditingMessageIndex] = useState<number | null>(null);
    const lastManualScrollTime = useRef<number>(0);
    const manualScrollCooldownActive = useRef<boolean>(false);
    const [throttlingRecoveryData, setThrottlingRecoveryData] = useState<Map<string, { toolResults?: any[]; partialContent?: string }>>(new Map());

    // CRITICAL: Track scroll state per conversation to prevent cross-conversation interference

    const conversationScrollStates = useRef<Map<string, {
        userScrolledAway: boolean;
        lastManualScrollTime: number;
        isAtEnd: boolean;
    }>>(new Map());

    // Improved scrollToBottom function with better user scroll respect
    const scrollToBottom = useCallback(() => {
        const chatContainer = document.querySelector('.chat-container');
        if (!chatContainer) return;

        // Get or create scroll state for current conversation
        if (!conversationScrollStates.current.has(currentConversationId)) {
            conversationScrollStates.current.set(currentConversationId, {
                userScrolledAway: false,
                lastManualScrollTime: 0,
                isAtEnd: true
            });
        }

        const scrollState = conversationScrollStates.current.get(currentConversationId)!;

        // STEP 1: Only proceed if the current conversation is the one that's streaming
        const currentConversationStreaming = streamingConversations.has(currentConversationId);

        if (!currentConversationStreaming) {
            return; // Absolutely no scroll changes if not streaming current conversation
        }

        // STEP 2: Check for actual content (not just spinner)
        // Through the ref: naming streamedContentMap here puts it in every
        // render's scope, and chained old scopes then each pin one
        // generation of every streaming conversation's text.
        const streamedContent = streamedContentMapRef.current.get(currentConversationId) || '';
        const hasContent = streamedContent.trim().length > 0;

        if (!hasContent) {
            console.log('📜 Autoscroll blocked - no actual content yet (spinner phase)');
            return;
        }

        // STEP 3: Respect if user has scrolled away from end
        const now = Date.now();
        if (scrollState.userScrolledAway) {
            const timeSinceScroll = now - scrollState.lastManualScrollTime;
            const COOLDOWN = 5000;

            if (timeSinceScroll < COOLDOWN) {
                return; // User scrolled away, respect their choice
            }

            // Cooldown expired - check if user returned to end
            const scrollTop = chatContainer.scrollTop;
            const scrollHeight = chatContainer.scrollHeight;
            const clientHeight = chatContainer.clientHeight;

            const isAtEnd = isTopToBottom ?
                (scrollHeight - scrollTop - clientHeight) < 50 :
                scrollTop < 50;

            if (!isAtEnd) {
                return; // User still away from end
            }

            // User returned to end
            scrollState.userScrolledAway = false;
            scrollState.isAtEnd = true;
        }

        // STEP 4: Check if user is currently at the end
        const scrollTop = chatContainer.scrollTop;
        const scrollHeight = chatContainer.scrollHeight;
        const clientHeight = chatContainer.clientHeight;

        const isCurrentlyAtEnd = isTopToBottom ?
            (scrollHeight - scrollTop - clientHeight) < 50 :
            scrollTop < 50;

        if (!isCurrentlyAtEnd) {
            return; // User not at end, don't scroll
        }

        // STEP 5: Maintain position at end
        const targetScroll = isTopToBottom ?
            scrollHeight - clientHeight :
            0;

        chatContainer.scrollTop = targetScroll;
        scrollState.isAtEnd = true;
    }, [streamingConversations, currentConversationId, isTopToBottom]);
    // Function to record manual scroll events
    const recordManualScroll = useCallback(() => {
        // Update scroll state for CURRENT conversation only
        if (!conversationScrollStates.current.has(currentConversationId)) {
            conversationScrollStates.current.set(currentConversationId, {
                userScrolledAway: true,
                lastManualScrollTime: Date.now(),
                isAtEnd: false
            });
        } else {
            const scrollState = conversationScrollStates.current.get(currentConversationId)!;
            scrollState.userScrolledAway = true;
            scrollState.lastManualScrollTime = Date.now();
            scrollState.isAtEnd = false;
        }

        // Keep global state for backward compatibility
        lastManualScrollTime.current = Date.now();
        manualScrollCooldownActive.current = true;
        setUserHasScrolled(true);
    }, [currentConversationId]);

    // Clean up scroll state when conversations are deleted
    useEffect(() => {
        const activeIds = new Set(conversationsRef.current.map(c => c.id));
        conversationScrollStates.current.forEach((_, id) => {
            if (!activeIds.has(id)) {
                conversationScrollStates.current.delete(id);
            }
        });
    }, [conversations]);

    useEffect(() => {
        streamingConversationsRef.current = streamingConversations;
    }, [conversations, streamingConversations]);

    useEffect(() => {
        const ids = new Set<string>(streamingConversations);
        if (currentConversationId) ids.add(currentConversationId);
        ids.forEach(id => {
            const c = conversationsRef.current.find(x => x.id === id);
            if (c?.projectId) conversationHomeRef.current.set(id, c.projectId);
        });
    }, [conversations, streamingConversations, currentConversationId]);

    const updateProcessingState = useCallback((conversationId: string, state: ProcessingState) => {
        setProcessingStates(prev => {
            // Mostly a no-op when unchanged.  chatApi resets to 'idle' on
            // every content chunk; a fresh Map each time gave
            // getProcessingState a new identity, which changed the
            // ActiveChatContext and ChatContext values and re-rendered every
            // consumer (the sidebar, header and closed modals) per chunk.
            // lastUpdated feeds the sidebar's "time since last activity"
            // while streaming, so refresh it at most once per 30s during a
            // long uninterrupted text stream -- one re-render per half
            // minute per streaming conversation, not one per chunk.
            const cur = prev.get(conversationId);
            if (cur?.state === state && Date.now() - cur.lastUpdated < 30_000) return prev;
            const next = new Map(prev);
            next.set(conversationId, {
                state,
                lastUpdated: Date.now()
            });
            return next;
        });
    }, []);

    const addStreamingConversation = useCallback((id: string) => {
        // Mirror into the sync ref now rather than at the next commit, so a
        // removeStreamingConversation issued in the same tick (feedback
        // recovery, a cross-tab message) sees this add.
        const eager = new Set(streamingConversationsRef.current);
        eager.add(id);
        streamingConversationsRef.current = eager;
        setStreamingConversations(prev => {
            const next = new Set(prev);
            // Update local streaming state
            console.log('Adding to streaming set:', { id, currentSet: Array.from(prev) });
            next.add(id);
            setStreamedContentMap(prev => new Map(prev).set(id, ''));
            return next;
        });
        updateProcessingState(id, 'sending');
        // Relay to other same-project tabs so they can show streaming UI
        projectSync.post('streaming-state', { conversationId: id, state: 'sending' });
    }, [updateProcessingState]);

    const removeStreamingConversation = useCallback((id: string, opts?: { broadcast?: boolean }) => {
        // CRITICAL: Check if this is the CURRENT conversation
        const isCurrentConv = id === currentConversationId;
        // false when reacting to another tab's streaming-ended: re-posting
        // it would echo back to the owner (see handleStreamingEnded).
        const broadcast = opts?.broadcast !== false;

        // Streamed content is cleared regardless of the set guard below. A
        // turn whose streaming mark was removed mid-flight otherwise keeps
        // its full text in the map after completion, which the next
        // sendPayload reads as a live stream and aborts against.
        setStreamedContentMap(prev => {
            if (!prev.has(id)) return prev;
            const next = new Map(prev);
            next.delete(id);
            return next;
        });

        // Idempotency: skip if not currently streaming.  This is the ONLY
        // guard — there used to be a 2s time-based dedup ref ahead of it, a
        // leftover from before projectSync filtered a tab's own broadcasts by
        // sender.  It checked a sync ref while addStreamingConversation wrote
        // async state, so any remove → add → remove of the same id inside 2s
        // (stop, resend, stop; error, retry, fast failure) swallowed the
        // second remove and left the conversation streaming for the life of
        // the page.  Duplicate same-tick removes cost at most a redundant
        // streaming-ended broadcast, which receivers no-op here.
        const wasStreaming = streamingConversationsRef.current.has(id);
        if (!wasStreaming) {
            return;  // Already removed or never was streaming - skip
        }
        // Same-tick duplicates (the cross-tab echo bursts) must see this
        // removal before React commits it.
        const eagerNext = new Set(streamingConversationsRef.current);
        eagerNext.delete(id);
        streamingConversationsRef.current = eagerNext;

        setStreamingConversations(prev => {
            const next = new Set(prev);
            // Preserve scroll for non-current conversations
            if (!isCurrentConv) {
                console.log('📌 Background conversation finished - NO scroll changes:', id.substring(0, 8));
            }

            next.delete(id);

            return next;
        });

        // Thinking blocks are deliberately NOT cleared here.  They are keyed
        // by turn id, not by ``id`` (a conversation id), so this delete was
        // already a no-op -- but the intent it encoded was wrong: the marker
        // is committed to message.content while the content lived only until
        // stream end, so reasoning vanished the moment a response finished.
        // Retention is bounded by evictOldThinkingTurns instead.

        // Auto-reset processing state when streaming ends
        setProcessingStates(prev => {
            if (!prev.has(id)) return prev;
            const next = new Map(prev);
            next.delete(id);
            return next;
        });
        // Relay to other same-project tabs so they can stop showing streaming UI
        if (broadcast) projectSync.post('streaming-ended', { conversationId: id });
    }, [currentConversationId]);

    // Conversation has a task run in flight.  Drives a distinct
    // gear affordance in the conversation list — chat streaming uses
    // the dots-spinner; this uses a different icon so the user can
    // tell at a glance whether they're waiting on the model directly
    // or on a task card.  Both states can be true at once (rare:
    // user types in the chat while a task is also running) and the
    // list should show both indicators.
    const addRunningTaskConversation = useCallback((id: string) => {
        if (!id) return;
        setRunningTaskConversations(prev => {
            if (prev.has(id)) return prev;
            const next = new Set(prev);
            next.add(id);
            return next;
        });
    }, []);

    const removeRunningTaskConversation = useCallback((id: string) => {
        if (!id) return;
        setRunningTaskConversations(prev => {
            if (!prev.has(id)) return prev;
            const next = new Set(prev);
            next.delete(id);
            return next;
        });
    }, []);

    /**
     * Record a conversation's bindings for the sidebar's gear cluster.
     *
     * Bails out when the run statuses are unchanged.  Without that check
     * this fires on every bindings refresh — including the polling one —
     * and each call replaces the Map identity, re-rendering the entire
     * conversation list several times a minute for no visible change.
     * Only ``run_status`` per binding id is compared, because that is the
     * only field the gear cluster reads; a binding whose anchor or
     * attempt moved changes nothing on this surface.
     */
    const setConversationTaskBindings = useCallback(
        (id: string, bindings: TaskBinding[]) => {
            if (!id) return;
            setConversationTaskBindingsState(prev => {
                const before = prev.get(id);
                if (before && before.length === bindings.length) {
                    const sig = (arr: TaskBinding[]) => arr
                        .map(b => `${b.id}:${b.run_status ?? ''}`)
                        .sort().join('|');
                    if (sig(before) === sig(bindings)) return prev;
                }
                if (!before && bindings.length === 0) return prev;
                const next = new Map(prev);
                if (bindings.length === 0) next.delete(id);
                else next.set(id, bindings);
                return next;
            });
        }, []);

    const getProcessingState = useCallback((conversationId: string): ProcessingState => {
        return processingStates.get(conversationId)?.state || 'idle';
    }, [processingStates]);
    const getProcessingActivityAt = useCallback((conversationId: string): number | undefined => {
        return processingStates.get(conversationId)?.lastUpdated;
    }, [processingStates]);

    // Surface sustained persistence failures to the user without spamming.
    // queueSave's slow path and the server dual-write both swallow errors by
    // design (so the save queue doesn't break on transient issues), but that
    // hides real quota-exceeded / IDB-unavailable conditions from the user
    // until they refresh and discover data loss.  Throttled to one toast per
    // 30 seconds so streaming-chunk-sized bursts don't flood the UI.
    const SAVE_ERROR_NOTIFY_THROTTLE_MS = 30_000;
    const notifyPersistenceFailure = useCallback((context: string, err: unknown) => {
        console.error(`❌ ${context}:`, err);
        const now = Date.now();
        if (now - lastSaveErrorNotifyRef.current > SAVE_ERROR_NOTIFY_THROTTLE_MS) {
            lastSaveErrorNotifyRef.current = now;
            message.warning('Some changes may not be saved — storage may be full or unavailable.');
        }
    }, []);

    // Queue-based save system to prevent race conditions
    const queueSave = useCallback(async (conversations: Conversation[], options: {
        skipValidation?: boolean;
        retryCount?: number;
        isRecoveryAttempt?: boolean;
        changedIds?: string[];
        _bypassDebounce?: boolean;
    } = {}) => {
        // Skip all persistence in ephemeral mode
        if (isEphemeralMode) {
            console.debug('📝 EPHEMERAL: Skipping save (ephemeral mode)');
            return Promise.resolve();
        }

        // GUARD: Never persist shell data — shells have only first+last messages
        // and would destroy full conversation history if written to IndexedDB.
        const hasShellData = conversations.some(c => (c as any)._isShell);
        if (hasShellData && (!options.changedIds || options.changedIds.length === 0)) {
            console.warn('📝 SHELL_GUARD: Blocking save — React state contains shell conversations (messages stripped). Waiting for full data to load.');
            return Promise.resolve();
        }

        // EPHEMERAL GUARD: Strip ephemeral conversations from the input
        // and the changedIds set. Ephemerals exist only in React state for
        // the current UX session — they must never reach IndexedDB or the
        // server's bulkSync endpoint. Done here (single chokepoint) rather
        // than at every call site so future code paths can't accidentally
        // leak them.
        const ephemeralIds = new Set(
            conversations.filter(c => (c as any).isEphemeral).map(c => c.id)
        );
        if (ephemeralIds.size > 0) {
            conversations = conversations.filter(c => !ephemeralIds.has(c.id));
            if (options.changedIds) {
                options.changedIds = options.changedIds.filter(id => !ephemeralIds.has(id));
                if (options.changedIds.length === 0) {
                    return Promise.resolve();
                }
            }
        }

        // Skip saves during the first 5 seconds after init to let all data settle.
        // Shells → server sync → lazy-load → folders all trigger setConversations
        // in rapid succession; saving each intermediate state is wasted I/O.
        const initTime = (window as any).__ziyaInitTime || 0;
        if (initTime > 0 && Date.now() - initTime < 5000) {
            console.debug('📝 INIT_GUARD: Skipping save during startup settle window');
            return Promise.resolve();
        }

        // DEBOUNCE: Coalesce rapid-fire saves when specific conversations changed.
        // During streaming, addMessageToConversation fires queueSave on every SSE
        // chunk. Without debouncing, each save reads ALL conversations from IndexedDB
        // (due to shell guard), merges, and writes them all back — potentially
        // hundreds of full IDB write cycles per second. This coalesces into one
        // save per 300ms window, accumulating changedIds across calls.
        const SAVE_DEBOUNCE_MS = 300;
        if (options.changedIds && options.changedIds.length > 0
            && !options._bypassDebounce
            && !options.isRecoveryAttempt) {
            // Accumulate changed IDs and keep the latest conversations snapshot
            options.changedIds.forEach(id => pendingSaveChangedIds.current.add(id));
            pendingSaveConversations.current = conversations;

            if (saveDebounceTimer.current) {
                clearTimeout(saveDebounceTimer.current);
            }

            return new Promise<void>((resolve) => {
                saveDebounceTimer.current = setTimeout(() => {
                    saveDebounceTimer.current = null;
                    const pendingConvs = pendingSaveConversations.current;
                    const pendingIds = Array.from(pendingSaveChangedIds.current);
                    pendingSaveConversations.current = null;
                    pendingSaveChangedIds.current = new Set();

                    if (pendingConvs) {
                        queueSave(pendingConvs, { ...options, changedIds: pendingIds, _bypassDebounce: true })
                            .then(resolve, resolve);
                    } else {
                        resolve();
                    }
                }, SAVE_DEBOUNCE_MS);
            });
        }

        // CRITICAL FIX: Filter out corrupted conversations before any processing
        const validConversations = conversations.filter(conv => {
            const isValid = conv &&
                conv.id &&
                typeof conv.id === 'string' &&
                conv.title != null && conv.title !== '' &&
                Array.isArray(conv.messages);

            if (!isValid) {
                console.warn('🧹 FILTERED CORRUPTED CONVERSATION:', { id: conv?.id, title: conv?.title, hasMessages: Array.isArray(conv?.messages) });
            }

            return isValid;
        });

        // VALIDATION: Ensure all conversations have explicit isActive values
        let validatedConversations = validConversations.map(conv => ({
            ...conv,
            isActive: conv.isActive !== false ? true : false, // Normalize to explicit boolean
            _version: conv._version || Date.now() // Ensure version is set
        }));

        // Track which conversations are dirty for server sync
        if (options.changedIds) {
            options.changedIds.forEach(id => dirtyConversationIds.current.add(id));
        }
        // Declare here so the fast path below can reference them without TDZ.
        const changedIdSet = new Set(options.changedIds || []);
        const { skipValidation = false, isRecoveryAttempt = false } = options;

        // FAST PATH: bypass saveQueue entirely for per-message saves.
        // Chaining onto saveQueue even with an early return still adds
        // a .then() callback that must resolve — with 940 rapid calls
        // this creates a Promise chain that pegs the CPU for minutes.
        const _fastPathIds = new Set(options.changedIds || []);
        if (_fastPathIds.size > 0 && !options.isRecoveryAttempt && !options.skipValidation) {
            const toWrite = validatedConversations.filter(c => _fastPathIds.has(c.id));
            if (toWrite.length > 0) {
                const nonShells = toWrite.filter(c => !(c as any)._isShell);
                // Dual-write to server.  Without this, FAST_PATH-routed saves
                // (every per-message save during a chat, plus folder moves,
                // mute/display toggles, etc.) only ever reach IndexedDB and
                // same-browser BroadcastChannel listeners.  Cross-browser /
                // cross-machine instances never see those writes — even after
                // a reload — because the server never received them.  The
                // slow path further down has equivalent logic; we mirror it
                // here with the same 2s debounce so streaming bursts coalesce
                // into a single bulkSync call.
                if (currentProject?.id && options.changedIds && options.changedIds.length > 0) {
                    options.changedIds.forEach(id => {
                        pendingDirtyIdsRef.current.add(id);
                    });
                    if (dualWriteTimerRef.current) clearTimeout(dualWriteTimerRef.current);
                    const capturedProjectId = currentProject.id;
                    dualWriteTimerRef.current = setTimeout(async () => {
                        dualWriteTimerRef.current = null;
                        const batchIds = new Set(pendingDirtyIdsRef.current);
                        pendingDirtyIdsRef.current.clear();
                        // Read live state at fire time, not the snapshot
                        // captured when the timer was set — important because
                        // additional messages may have appended during the 2s.
                        // Filter shared with the pagehide flush (see
                        // pagehideFlush.ts for the shell/empty rationale).
                        const dirtyConvs = selectDirtyConversations(
                            conversationsRef.current as any[], batchIds) as Conversation[];
                        if (dirtyConvs.length === 0) {
                            console.debug('📡 DUAL_WRITE(fast): no dirty convs to push (all filtered out)');
                            return;
                        }
                        try {
                            const byProject = new Map<string, any[]>();
                            dirtyConvs.forEach(c => {
                                const pid = c.projectId || capturedProjectId;
                                if (!byProject.has(pid)) byProject.set(pid, []);
                                byProject.get(pid)!.push(c);
                            });
                            for (const [pid, convs] of byProject) {
                                const chatsToSync = convs.map(c =>
                                    syncApi.conversationToServerChat(c, pid)
                                );
                                const result = await syncApi.bulkSync(pid, chatsToSync);
                                console.debug(
                                    `📡 DUAL_WRITE(fast): pushed ${chatsToSync.length} conversation(s) to project ${pid.substring(0, 8)} ` +
                                    `→ created=${result.created} updated=${result.updated} skipped=${result.skipped}` +
                                    (result.errors?.length ? ` errors=${result.errors.length}` : '')
                                );
                            }
                        } catch (e) {
                            notifyPersistenceFailure('Server sync failed (fast path)', e);
                        }
                    }, 2000);
                }
                // IndexedDB last.  The server push above used to be scheduled
                // only after this await, so a cache write that never settled
                // (a held write lock) meant nothing in this tab reached the
                // server and the pagehide flush had an empty set.  The
                // broadcast stays after the write: other tabs read IndexedDB
                // for the ids it names.
                if (nonShells.length > 0) await db.saveConversations(nonShells);
                if (options.changedIds && options.changedIds.length > 0) {
                    projectSync.post('conversations-changed', { ids: options.changedIds });
                }
            }
            return Promise.resolve();
        }


        saveQueue.current = saveQueue.current.then(async () => {
            const { retryCount = 0 } = options;
            const maxRetries = 3;

            // Pre-save validation
            const activeCount = validatedConversations.filter(c => c.isActive).length;
            console.debug(`Saving ${validatedConversations.length} conversations (${activeCount} active)`);

            // changedIdSet, skipValidation, isRecoveryAttempt already declared above

            // The base the merge starts from.  With changedIds, only those
            // records can reach the write below (step 2 overlays them, the
            // active guard touches only the active one, and the save filters
            // to changedIdSet), so reading just them yields the same records.
            // Reading the whole store here -- every project, every message
            // body -- ran on effectively every save, because React state
            // almost always holds deferred shells.  React state is still never
            // the base, so shells are never written over full IDB records.
            let allDbConversations: Conversation[];
            if (changedIdSet.size > 0) {
                allDbConversations = await readConversationsByIds(db, changedIdSet);
            } else {
                // Legacy call without changedIds: every record is a candidate
                // to write, so the base must be the whole store.
                allDbConversations = await db.getConversations();
            }

            // Build merged list: start with DB as base, overlay our changes
            const mergedMap = new Map<string, Conversation>();

            // 1. Load everything from DB (preserves other tabs' writes).
            //    Skip other-project entries with stripped messages
            //    (messages: []) — writing them back to IDB would destroy their
            //    full message history.  (Defensive: the base is now read from
            //    IDB, which never holds stripped records.)
            allDbConversations.forEach(c => {
                // Cache-sourced entries have messages: [] and belong to other
                // projects.  Never let them overwrite IDB's full data.
                const isCacheStripped = Array.isArray(c.messages) && c.messages.length === 0
                    && c.projectId && c.projectId !== currentProject?.id && !c.isGlobal;
                if (isCacheStripped) return; // Skip — IDB already has full data
                mergedMap.set(c.id, c);
            });

            // 2. Overlay ONLY the conversations this tab actually changed
            //    (identified by changedIds). For these, our version wins.
            if (changedIdSet.size > 0) {
                validatedConversations
                    .filter(c => changedIdSet.has(c.id))
                    .forEach(c => mergedMap.set(c.id, c));
            } else {
                // No changedIds specified — legacy call, overlay all from this tab's memory.
                // Use _version to pick the newer copy of each conversation.
                validatedConversations.forEach(c => {
                    const existing = mergedMap.get(c.id);
                    if (!existing || (c._version || 0) >= (existing._version || 0)) {
                        mergedMap.set(c.id, c);
                    }
                });
            }

            const finalConversations = Array.from(mergedMap.values());

            // Guard: never regress the active conversation's message count.
            // The active conversation is authoritative in React state; if the
            // merged version has fewer messages (e.g. from a stale dual-write
            // round-trip), preserve the React state version.
            const liveActiveId = currentConversationRef?.current;
            if (liveActiveId) {
                const liveConv = conversationsRef.current.find((c: any) => c.id === liveActiveId);
                const mergedIdx = finalConversations.findIndex(c => c.id === liveActiveId);
                if (liveConv && mergedIdx >= 0) {
                    const liveMsgCount = liveConv.messages?.length || 0;
                    const mergedMsgCount = finalConversations[mergedIdx].messages?.length || 0;
                    const liveVerIsNewer = (liveConv._version || 0) > (finalConversations[mergedIdx]._version || 0);
                    if (liveMsgCount > mergedMsgCount || (liveVerIsNewer && liveMsgCount > 0)) {
                        // Spread liveConv to keep its (authoritative) messages,
                        // but don't let a placeholder title in React state
                        // overwrite a real title the merge already resolved.
                        // _version bumps on every message append, so liveConv
                        // can be "newer" while still holding "New Conversation".
                        const mergedTitle = finalConversations[mergedIdx].title;
                        const liveTitleIsPlaceholder = !liveConv.title || PLACEHOLDER_TITLES.has(liveConv.title);
                        const keepTitle = (liveTitleIsPlaceholder && mergedTitle && !PLACEHOLDER_TITLES.has(mergedTitle))
                            ? mergedTitle : liveConv.title;
                        finalConversations[mergedIdx] = { ...liveConv, title: keepTitle, _version: Date.now() };
                    }
                }
            }

            // Save all conversations - but don't throw if it fails
            try {
                // Only write the conversations that actually changed to avoid
                // cloning all 674 conversations (with full message arrays) on
                // every save — the old behaviour caused OOM with large histories.
                if (changedIdSet.size > 0) {
                    const changedOnly = finalConversations.filter(c => changedIdSet.has(c.id));
                    await db.saveConversations(changedOnly);
                } else {
                    await db.saveConversations(finalConversations);
                }
                // Notify other same-project tabs about the change
                if (options.changedIds && options.changedIds.length > 0) {
                    projectSync.post('conversations-changed', { ids: options.changedIds });
                }
            } catch (saveError) {
                // Log but don't throw - let the app continue functioning
                // Surface to user (throttled) so they aren't blindsided by
                // data loss after a sustained quota/IDB failure.
                notifyPersistenceFailure('Database save failed', saveError);
                return; // Exit early, skip validation
            }

            // DUAL-WRITE: Also sync changed conversations to server (non-blocking)
            if (currentProject?.id) {
                const dirty = dirtyConversationIds.current;
                if (dirty.size > 0) {
                    // Accumulate dirty IDs and debounce the server push.
                    // During streaming, queueSave fires on every chunk — batching
                    // prevents dozens of redundant bulk-sync requests per second.
                    dirty.forEach(id => pendingDirtyIdsRef.current.add(id));
                    dirtyConversationIds.current = new Set();

                    if (dualWriteTimerRef.current) clearTimeout(dualWriteTimerRef.current);
                    const capturedProjectId = currentProject.id;
                    dualWriteTimerRef.current = setTimeout(async () => {
                        dualWriteTimerRef.current = null;
                        const batchIds = new Set(pendingDirtyIdsRef.current);
                        pendingDirtyIdsRef.current.clear();
                        // Read the CURRENT React state at fire time, not the
                        // stale snapshot from when the timer was set.  The old
                        // code captured `finalConversations` at set-time, which
                        // could be many messages behind by the time the 2s
                        // debounce expires — causing the server to receive a
                        // conversation with only the first message.
                        // Same filter as the FAST_PATH and the pagehide flush.
                        const dirtyConvs = selectDirtyConversations(
                            conversationsRef.current as any[], batchIds) as Conversation[];
                        if (dirtyConvs.length === 0) return;
                        try {
                            const byProject = new Map<string, any[]>();
                            dirtyConvs.forEach(c => {
                                const pid = c.projectId || capturedProjectId;
                                if (!byProject.has(pid)) byProject.set(pid, []);
                                byProject.get(pid)!.push(c);
                            });

                            for (const [pid, convs] of byProject) {
                                const chatsToSync = convs.map(c =>
                                    syncApi.conversationToServerChat(c, pid)
                                );
                                await syncApi.bulkSync(pid, chatsToSync);
                                console.debug(`📡 DUAL_WRITE: Synced ${chatsToSync.length} conversations to project ${pid}`);
                            }
                        } catch (e) {
                            // Non-fatal: IDB is still authoritative and next sync
                            // cycle will retry.  But surface to user (throttled) so
                            // persistent server outages don't go unnoticed.
                            notifyPersistenceFailure('Server sync failed', e);
                        }
                    }, 2000); // 2-second debounce batches streaming writes
                }
            }
        });
        return saveQueue.current;
    }, [isEphemeralMode, currentProject?.id]); // conversationsRef and currentConversationRef are refs — stable identity, no dep needed

    // Helper function to merge conversations during healing
    const mergeConversationsForHealing = useCallback((expected: Conversation[], actual: Conversation[]) => {
        const merged = new Map<string, Conversation>();

        // Start with actual conversations from database
        actual.forEach(conv => merged.set(conv.id, conv));

        // Add or update with expected conversations, preserving database versions when possible
        expected.forEach(expectedConv => {
            const actualConv = merged.get(expectedConv.id);

            // Validate conversation has essential data before adding
            const isValidConversation = (
                expectedConv.id &&
                expectedConv.messages &&
                Array.isArray(expectedConv.messages) &&
                expectedConv.title
            );

            if (!isValidConversation) {
                console.warn(`🚫 HEALING: Skipping invalid conversation ${expectedConv.id?.substring(0, 8)}`);
                return;
            }

            if (!actualConv) {
                // New conversation - add it
                // CRITICAL: Additional validation - don't add if it's a duplicate of an existing conversation
                const isDuplicate = Array.from(merged.values()).some(existingConv =>
                    existingConv.title === expectedConv.title &&
                    existingConv.messages.length === expectedConv.messages.length &&
                    Math.abs((existingConv.lastAccessedAt || 0) - (expectedConv.lastAccessedAt || 0)) < 5000
                );

                if (!isDuplicate) {
                    merged.set(expectedConv.id, expectedConv);
                    console.log(`🔄 HEALING: Adding validated conversation ${expectedConv.id.substring(0, 8)}`);
                } else {
                    console.log(`🚫 HEALING: Skipping duplicate conversation ${expectedConv.id.substring(0, 8)}`);
                }
            } else {
                // Existing conversation - merge with preference for newer version
                const expectedVersion = expectedConv._version || 0;
                const actualVersion = actualConv._version || 0;

                // Only merge if expected version is actually newer
                if (expectedVersion <= actualVersion) {
                    return; // Skip merge if database version is newer or equal
                }

                const mergedConv = {
                    ...actualConv,
                    ...expectedConv,
                    _version: Math.max(actualConv._version || 0, expectedConv._version || 0),
                    // Preserve important state from actual (database) version
                    isActive: expectedConv.isActive !== undefined ? expectedConv.isActive : actualConv.isActive
                };
                merged.set(expectedConv.id, mergedConv);
            }
        });

        return Array.from(merged.values());
    }, []);

    // Buffer messages that arrive while a shell conversation is loading its full history.
    const pendingShellMessages = useRef<Map<string, Message[]>>(new Map());
    // Conversations with a shell recovery in flight.  Tracked separately from
    // pendingShellMessages because a failed recovery now HOLDS its queued
    // messages: deriving "already loading" from a non-empty queue would let
    // held messages permanently block the retry that would deliver them.
    const shellRecoveryInFlight = useRef<Set<string>>(new Set());

    const addMessageToConversation = useCallback((message: Message, targetConversationId: string, isNonCurrentConversation?: boolean) => {
        // CRITICAL: Always use targetConversationId - never fall back to currentConversationId
        // This prevents responses from being routed to the wrong conversation when user switches mid-stream
        const conversationId = targetConversationId;
        if (!conversationId) {
            console.error('❌ addMessageToConversation called without targetConversationId');
            return;
        }

        // Stable ID assignment: every message gets a uuid on the way in.
        // This is what lets task-card bindings and any future
        // message-anchored features reference specific messages.  Existing
        // messages that already carry an id (e.g. model-change system
        // messages constructed earlier in this file) keep theirs.
        let mintedId: string | undefined;
        if (!message.id) {
            mintedId = uuidv4();
            message = { ...message, id: mintedId };
        }

        // If adding message to non-current conversation, don't trigger any scroll
        if (conversationId !== currentConversationId) {
            console.debug('📝 Adding message to non-current conversation - scroll preservation mode');
        }

        // Check if this is an assistant message and if it appears incomplete
        if (message.role === 'assistant' && message.content) {
            setLastResponseIncomplete(detectIncompleteResponse(message.content));
        }

        messageUpdateCount.current += 1;
        const routeToHomeProject = (homePid: string) => {
            // The updater can run twice (StrictMode); route each message once.
            if (routedToHomeRef.current.has(message.id!)) return;
            routedToHomeRef.current.add(message.id!);
            console.warn(`📦 FOREIGN_CONVERSATION: ${conversationId.substring(0, 8)} lives in project ` +
                `${homePid.substring(0, 8)}, not ${currentProjectIdRef.current?.substring(0, 8)}; ` +
                `writing the ${message.role} message there instead of creating a copy here`);
            appendToHomeProject(conversationId, homePid, message, {
                readLocal: (id) => db.getConversation(id) as Promise<any>,
                readServer: (p, id) => syncApi.getChat(p, id),
                saveLocal: async (c) => {
                    await db.saveConversations([c]);
                    projectSync.post('conversations-changed', { ids: [conversationId] });
                },
                push: async (p, c) => {
                    await syncApi.bulkSync(p, [syncApi.conversationToServerChat(c, p)]);
                },
                hold: (id, m) => saveHeldMessages(id, [...loadHeldMessages(id), m]),
            }, mintedId).then(outcome => {
                if (outcome === 'appended' && message.role === 'human') {
                    uiMessage.info('This conversation belongs to another project. Your message was added '
                        + 'there; switch back to that project to continue it.', 8);
                } else if (outcome === 'held') {
                    uiMessage.error('A message for a conversation in another project could not be saved '
                        + `there; it is kept in this browser (localStorage "${heldMessagesKey(conversationId)}").`);
                }
            }).catch(e => console.error('FOREIGN_CONVERSATION: routing to home project failed:', e));
        };
        setConversations(prevConversations => {
            const existingConversation = prevConversations.find(c => c.id === conversationId);

            // Absent from this project's list but known to live in another:
            // never create a copy here (utils/foreignConversation.ts).
            if (!existingConversation) {
                const home = foreignHomeProject(conversationId, conversationHomeRef.current,
                    currentProjectIdRef.current, false);
                if (home) {
                    routeToHomeProject(home);
                    return prevConversations;
                }
            }

            // SHELL_GUARD: If the conversation is still a shell (only first+last
            // messages loaded), appending a new message would destroy all
            // intermediate history.  Recover the full body before appending.
            //
            // Arms unless the record carries POSITIVE proof of completeness.
            // The old condition (`_fullMessageCount || 0` > length) read both
            // "count unknown" and "count 0" as complete, so a truncated shell
            // fell through to a blind append AND kept its shell markers — and a
            // marker-bearing record is dropped by every nonShells IDB write
            // filter, so it never persisted.  The next sync then found no local
            // record, took shouldFetchFull's `!local` branch, saw the id in
            // recentlyFetchedFullIds, and never pulled again: the open
            // conversation stayed pinned to a stale message list all session.
            if (existingConversation && (existingConversation as any)._isShell
                && !isKnownCompleteShell(existingConversation as any)) {
                const fullCount = (existingConversation as any)._fullMessageCount;
                console.error(
                    `🚨 SHELL_GUARD: addMessage called on shell conversation ${conversationId.substring(0, 8)} ` +
                    `(has ${existingConversation.messages.length} messages, full count ${fullCount ?? 'unknown'}). ` +
                    `Queueing recovery before message append.`
                );
                // Queue this message so it isn't lost during the async recovery.
                const queue = pendingShellMessages.current;
                // An earlier session may have left held messages in
                // localStorage; seed from them when memory has none.
                const pending = queue.get(conversationId) ?? loadHeldMessages<Message>(conversationId);
                queue.set(conversationId, [...pending, message]);
                // Persist BEFORE awaiting recovery: a stalled cache read
                // never reaches the hold branch below. Keep the in-memory
                // queue too if storage is unavailable or over its limit.
                saveHeldMessages(conversationId, queue.get(conversationId)!);

                // One recovery per conversation at a time.
                const inFlight = shellRecoveryInFlight.current;
                if (!inFlight.has(conversationId)) {
                    inFlight.add(conversationId);
                    // Blank placeholders are not held messages: a stored
                    // copy of the same length must still be adopted.
                    const localCount = heldBodyCount(existingConversation.messages);
                    const pid = (existingConversation as any).projectId || currentProject?.id;
                    recoverShellMessages(conversationId, pid, localCount, {
                        getIdbRecord: (id) => db.getConversation(id),
                        // getChat collapses 404 and 5xx to null, which recovery
                        // would read as proven absence.  getChatResult keeps
                        // them apart: null ONLY for an authoritative 404, throw
                        // for anything the server failed to answer.
                        getServerChat: async (p, id) => {
                            const r = await syncApi.getChatResult(p, id);
                            if (r.ok) return r.chat;
                            if (r.kind === 'absent') return null;
                            throw new Error(`getChat failed with status ${r.status}`);
                        },
                    }).then(outcome => {
                        if (outcome.action === 'hold') {
                            // These messages exist NOWHERE else — not in IDB,
                            // not on the server.  Appending them onto a
                            // possibly-truncated array is not a safe fallback:
                            // the push filter treats a fresher local _version as
                            // authoritative, so a 3-message local record would
                            // overwrite a 37-message server record.
                            //
                            // Holding alone still costs the user their text:
                            // handleSend cleared the composer before this
                            // promise resolved.  Hand human text BACK to the
                            // composer and release it from the queue, so the
                            // text has exactly one owner and cannot be sent
                            // twice; keep everything else queued, since a
                            // streamed assistant turn has no composer to
                            // return to and exists nowhere else.
                            const held = queue.get(conversationId) ?? [];
                            const { returnToComposer, keepQueued } = partitionHeldMessages(held);
                            if (keepQueued.length > 0) queue.set(conversationId, keepQueued);
                            else queue.delete(conversationId);
                            // Persist what stays queued: the queue is
                            // in-memory only, so a reload used to discard a
                            // held assistant turn that exists nowhere else.
                            saveHeldMessages(conversationId, keepQueued);
                            const returnedText = composerTextFromHeld(returnToComposer);
                            if (returnedText) {
                                dispatchComposerInject(conversationId, returnedText,
                                    { preserveExisting: true });
                            }
                            console.error(
                                `🚨 SHELL_GUARD: recovery unavailable for ${conversationId.substring(0, 8)} ` +
                                `(${outcome.reason}) — returned ${returnToComposer.length} to composer, ` +
                                `${keepQueued.length} still queued`
                            );
                            // A terminal 'gone' must not ask for a retry that
                            // cannot succeed; the text has to offer a move that
                            // actually works — and when the text was handed
                            // back, say where it went rather than "not saved".
                            const where = returnedText
                                ? 'Your message was not sent and has been put back in the composer.'
                                : 'The reply could not be added to this conversation; it is kept in this browser '
                                  + `(localStorage "${heldMessagesKey(conversationId)}") so a reload does not lose it.`;
                            uiMessage.error(outcome.reason === 'gone'
                                ? `This conversation's full history is no longer on the server. ${where} ${returnedText ? 'Copy it into' : 'Start'} a new conversation.`
                                : `Could not load the full conversation history. ${where} ${returnedText ? 'Try sending again.' : 'Reopen the conversation and try again.'}`);
                            return;
                        }
                        const toApply = queue.get(conversationId) ?? [];
                        queue.delete(conversationId);
                        clearHeldMessages(conversationId);
                        const applyQueued = (c: Conversation) => {
                            if (c.id !== conversationId) return c;
                            const base = outcome.action === 'adopt' ? outcome.messages : c.messages;
                            // The recovered body can already contain a queued
                            // message, by id (a rejoined turn replays its
                            // messages) or by role+content (another window
                            // pushed it): utils/shellRecovery.ts.
                            const { messages: applied, fresh } = applyQueuedToRecovered(base, toApply);
                            // This path bypasses the derivation below, so a
                            // first message that lands on a shell has to
                            // derive the title here or it stays a placeholder.
                            const firstHuman = fresh.find(m => shouldDeriveTitleFromMessage(
                                m, base, c.title));
                            return {
                                ...c, messages: applied,
                                _isShell: false, _fullMessageCount: undefined,
                                _version: Date.now(),
                                title: firstHuman
                                    ? deriveTitleFromMessage(firstHuman)
                                    : c.title,
                            };
                        };
                        setConversations(prev => {
                            const next = prev.map(applyQueued) as Conversation[];
                            // Saved like any other append.  State alone left
                            // these messages out of IndexedDB and out of the
                            // server push until the next message was added.
                            queueSave(next, { changedIds: [conversationId] }).catch(console.error);
                            return next;
                        });
                    }).catch(e => console.error('Shell recovery failed:', e))
                      .finally(() => { inFlight.delete(conversationId); });
                }
                // Return unchanged — the recovery applies all queued messages.
                return prevConversations;
            }

            // Derive the title from the first *human* message.  Utility
            // actions (e.g. a model change) can insert system messages into a
            // fresh conversation before the user's first query, so an
            // empty-messages check would leave the title stuck at
            // "New Conversation".
            const deriveTitle = shouldDeriveTitleFromMessage(
                message, existingConversation?.messages, existingConversation?.title);

            // Final message of a server-started turn this tab was attached
            // to: it carries the server's message id, and the record may
            // already hold the server's partial save under that id.
            const checkpointAt = existingConversation
                ? serverCheckpointIndex(existingConversation.messages, message, mintedId)
                : -1;
            if (checkpointAt >= 0) {
                const replaced = prevConversations.map(conv => conv.id !== conversationId ? conv : {
                    ...conv,
                    messages: conv.messages.map((m, i) => i === checkpointAt
                        ? {
                            ...m, content: message.content, turnStatus: message.turnStatus,
                            ...(message.heldForApply ? { heldForApply: true } : {}),
                        }
                        : m),
                    hasUnreadResponse: conversationId !== currentConversationRef.current,
                    ...(conversationId !== currentConversationRef.current
                        ? { unreadOutcome: outcomeOfTurnStatus(message.turnStatus) } : {}),
                    lastActiveAt: Date.now(),
                    _version: Date.now(),
                });
                queueSave(replaced, { changedIds: [conversationId] }).catch(console.error);
                return replaced;
            }

            // DUPLICATE GUARD: breaks feedback loops that replay the message
            // history through addMessageToConversation.  Decision lives in
            // utils/messageDedup.ts: match on the id a message ARRIVED with,
            // else same role+content only when it is plausibly the same event.
            // A bare role+content match dropped a user's legitimately
            // repeated "applied" and left the record assistant→assistant.
            if (existingConversation && existingConversation.messages.length > 0) {
                const msgs = existingConversation.messages;
                const isDuplicate = isDuplicateMessage(message, msgs, mintedId);
                if (isDuplicate) {
                    // Trace only once to avoid flooding the console further
                    if (!(window as any).__dupGuardTraced) {
                        (window as any).__dupGuardTraced = true;
                        console.warn('🛑 DUPLICATE_GUARD: Blocked duplicate message:', {
                            role: message.role,
                            convId: conversationId.substring(0, 8),
                            existingMsgCount: msgs.length,
                        });
                        console.trace('🛑 DUPLICATE_GUARD: Call stack (logged once)');
                    }
                    return prevConversations;
                }
            }

            // CRITICAL FIX: Determine if this is a non-current conversation dynamically
            // Don't trust the caller's isNonCurrentConversation - compute it from current state
            // This handles concurrent conversations and user switching mid-stream
            // Use the REF (not closed-over state) so we always get the live value,
            // even when this callback was captured before the user switched conversations.
            const actuallyNonCurrent = conversationId !== currentConversationRef.current;

            const shouldMarkUnread = message.role === 'assistant' && actuallyNonCurrent;
            const updatedConversations = existingConversation
                ? prevConversations.map(conv => {
                    if (conv.id === conversationId) {
                        return {
                            ...conv,
                            messages: [...conv.messages, message],
                            hasUnreadResponse: shouldMarkUnread,
                            ...(shouldMarkUnread
                                ? { unreadOutcome: outcomeOfTurnStatus(message.turnStatus) } : {}),
                            lastAccessedAt: Date.now(),
                            // A write is activity; the sidebar recency filter
                            // reads lastActiveAt before lastAccessedAt.
                            lastActiveAt: Date.now(),
                            _version: Date.now(),
                            // Reaching here means the SHELL_GUARD above did not
                            // arm: this record is either not a shell, or is a
                            // shell with positive proof of completeness.  Its
                            // messages are therefore full, and keeping the shell
                            // markers would exclude it from every nonShells IDB
                            // write — never persisting, and leaving the next sync
                            // with no local record to compare the server against.
                            _isShell: false,
                            _fullMessageCount: undefined,
                            // Preserve existing folderId — never overwrite on message add.
                            // (Fixes bug where viewing a swarm delegate re-rooted new conversations.)
                            title: deriveTitle ? deriveTitleFromMessage(message) : conv.title
                        };
                    }
                    // BUGFIX: Return same reference for unchanged conversations to prevent unnecessary re-renders
                    return conv;
                })
                : [...prevConversations, {
                    id: conversationId,
                    title: message.role === 'human'
                        ? deriveTitleFromMessage(message)
                        : 'New Conversation',
                    projectId: currentProject?.id,
                    messages: [message],
                    // Use currentFolderId for brand-new inline conversations, but
                    // never auto-place inside TaskPlan (swarm) folders.
                    folderId: (currentFolderId && folders.find(f => f.id === currentFolderId)?.taskPlan) ? null : currentFolderId,
                    createdAt: Date.now(),
                    lastAccessedAt: Date.now(),
                    lastActiveAt: Date.now(),
                    isActive: true, // Explicitly set to true
                    _version: Date.now(),
                    hasUnreadResponse: false
                }];

            queueSave(updatedConversations, { changedIds: [conversationId] }).catch(console.error);

            return updatedConversations;
        });
    }, [currentConversationId, currentFolderId, queueSave, currentProject?.id, folders]);

    // T28: Poll for delegate status changes when TaskPlan folders are active
    useDelegatePolling(currentProject?.id, folders, setConversations, setFolders);

    // T28b: Live WebSocket streaming for delegate conversations
    useDelegateStreaming({
        conversationId: currentConversationId,
        conversations,
        streamingConversations,
        addStreamingConversation,
        removeStreamingConversation,
        setStreamedContentMap,
        addMessageToConversation,
    });

    // Add a function to handle model change notifications
    const handleModelChange = useCallback((event: CustomEvent) => {
        const { previousModel, newModel, modelId, previousModelId } = event.detail;
        if (!previousModel || !newModel) return; // Skip invalid model changes

        console.log('ChatContext received modelChanged event:', {
            previousModel,
            newModel,
            modelId,
            currentConversationId
        });

        // Create a unique key for this model change to prevent duplicates
        const changeKey = `${previousModel}->${newModel}`;

        // Skip if we've already processed this exact change
        if (processedModelChanges.current.has(changeKey)) {
            console.log('Skipping duplicate model change:', changeKey);
            return;
        }

        // Only add model change message if we have a valid conversation
        if (currentConversationId) {
            // Explicitly type the modelChangeMessage as Message
            const modelChangeMessage: Message = {
                id: uuidv4(),
                role: 'system' as const,
                content: `Model changed from ${previousModel} to ${newModel}`,
                _timestamp: Date.now(),
                modelChange: {
                    from: previousModel,
                    to: newModel,
                    changeKey: changeKey
                }
            };

            console.log('Adding model change system message:', modelChangeMessage);

            // Add the message to the conversation
            const existingConversation = conversationsRef.current.find(c => c.id === currentConversationId);
            console.log('Current conversation state:', {
                conversationId: currentConversationId,
                hasConversation: !!existingConversation,
                messageCount: existingConversation?.messages.length || 0
            });

            setConversations((prevConversations) => {
                const updatedConversations = prevConversations.map(conv => {
                    if (conv.id === currentConversationId) {
                        return { ...conv, messages: [...conv.messages, modelChangeMessage] };
                    }
                    return conv;
                });

                // Log the updated conversation
                const updatedConv = updatedConversations.find(c => c.id === currentConversationId);
                console.log('Updated conversation with model change message:', {
                    messageCount: updatedConv?.messages.length || 0
                });
                return updatedConversations;
            });

            // Mark this change as processed
            processedModelChanges.current.add(changeKey);
        }
    }, [currentConversationId]);

    // Refs to break forward-reference TDZ: startNewChat calls attemptDatabaseRecovery
    // and initializeWithRecovery, which are declared later in the file. Accessing a
    // const before its declaration crashes with "Cannot access before initialization".
    const attemptDatabaseRecoveryRef = useRef<() => Promise<void>>(() => Promise.resolve());
    const initializeWithRecoveryRef = useRef<() => Promise<void>>(() => Promise.resolve());

    const startNewChat = useCallback(async (specificFolderId?: string | null, initialTitle?: string) => {
        // Only attempt recovery if not in cooldown period
        const now = Date.now();
        const timeSinceLastRecovery = now - lastRecoveryAttempt.current;

        // Skip recovery if:
        // 1. Already recovering
        // 2. Within cooldown period
        // 3. Conversations exist and appear healthy
        const shouldSkipRecovery = (
            recoveryInProgress.current ||
            timeSinceLastRecovery < RECOVERY_COOLDOWN ||
            conversationsRef.current.length > 0
        );

        try {
            if (!shouldSkipRecovery) {
                await Promise.race([
                    attemptDatabaseRecoveryRef.current(),
                    new Promise((_, rej) => setTimeout(() => rej(new Error('Recovery timeout')), 5000))
                ]);
            }
        } catch (recoveryError) {
            console.warn('Database recovery attempt failed or timed out, continuing anyway:', recoveryError);
        }

        if (!isInitialized) {
            console.warn('⚠️ NEW CHAT: Context not initialized, attempting initialization...');
            try {
                await Promise.race([
                    initializeWithRecoveryRef.current(),
                    new Promise((_, rej) => setTimeout(() => rej(new Error('Init timeout')), 5000))
                ]);
                // Give initialization a moment to complete
                await new Promise(resolve => setTimeout(resolve, 200));

                if (!isInitialized) {
                    console.warn('⚠️ NEW CHAT: Proceeding with degraded mode (no IndexedDB persistence)');
                    setIsInitialized(true);
                }
            } catch (initError) {
                console.error('❌ NEW CHAT: Initialization failed, proceeding in localStorage-only mode:', initError);
                setIsInitialized(true);
            }
        }
        try {
            const newId = uuidv4();

            // Use the provided folder ID if available, otherwise use the current folder ID
            let targetFolderId = specificFolderId !== undefined ? specificFolderId : currentFolderId;

            // Prevent creating regular conversations inside TaskPlan folders —
            // those folders are managed exclusively by the delegate system.
            if (targetFolderId) {
                const folder = folders.find(f => f.id === targetFolderId);
                if (folder?.taskPlan) targetFolderId = null;
            }

            const newConversation: Conversation = {
                id: newId,
                title: initialTitle || 'New Conversation',
                projectId: currentProject?.id,
                messages: [],
                folderId: targetFolderId,
                // Set here: a record without one is pushed with its
                // last-accessed time as its creation time.
                createdAt: Date.now(),
                lastAccessedAt: Date.now(),
                isActive: true,
                _version: Date.now(),
                hasUnreadResponse: false
            };

            // Clear unread flag from current conversation before creating new one
            const updatedConversations = conversationsRef.current.map(conv =>
                conv.id === currentConversationId
                    ? { ...conv, hasUnreadResponse: false }
                    : conv
            );

            try {
                setConversations([...updatedConversations, newConversation]);
                setCurrentConversationId(newId);

                try {
                    setTabState('ZIYA_CURRENT_CONVERSATION_ID', newId);
                } catch (e) {
                    console.warn('Failed to persist conversation ID:', e);
                }

                // Persist after showing it.  Awaiting the cache write first
                // meant a stalled IndexedDB write kept the new conversation
                // from ever appearing.
                queueSave([...updatedConversations, newConversation], { changedIds: [newConversation.id] })
                    .catch(saveError => console.warn('⚠️ NEW CHAT: Save failed, continuing anyway:', saveError));

            } catch (saveError) {
                console.error('Failed to save new conversation, creating in memory:', saveError);
                setConversations([...updatedConversations, newConversation]);
                setCurrentConversationId(newId);
                try {
                    setTabState('ZIYA_CURRENT_CONVERSATION_ID', newId);
                } catch (e) { /* ignore */ }

                setTimeout(async () => {
                    try {
                        // Use live state, not the snapshot from 2s ago.
                        // Any messages added or edits made during the
                        // retry window would otherwise be rolled back
                        // when this save lands.
                        await queueSave(conversationsRef.current, {
                            skipValidation: true,
                            changedIds: [newConversation.id],
                        });
                    } catch (e) {
                        console.warn('Background save retry failed:', e);
                    }
                }, 2000);
            }
            return newId;
        } catch (error) {
            console.error('Failed to create new conversation:', error);
        }
    }, [isInitialized, currentConversationId, currentFolderId, conversations, folders, queueSave, currentProject?.id]);

    // Create a session-only conversation. Lives in React state, never
    // persisted to IndexedDB and never pushed to the server. Lost on
    // page reload or project switch (project switches reload conversations
    // from IDB). Use promoteEphemeralToRetained to convert later.
    const startNewEphemeralChat = useCallback(async (specificFolderId?: string | null) => {
        try {
            const newId = uuidv4();
            let targetFolderId = specificFolderId !== undefined ? specificFolderId : currentFolderId;
            if (targetFolderId) {
                const folder = folders.find(f => f.id === targetFolderId);
                if (folder?.taskPlan) targetFolderId = null;
            }

            const newConversation: Conversation = {
                id: newId,
                title: 'New Ephemeral Chat',
                projectId: currentProject?.id,
                messages: [],
                folderId: targetFolderId,
                lastAccessedAt: Date.now(),
                isActive: true,
                isEphemeral: true,
                _version: Date.now(),
                hasUnreadResponse: false,
            };

            // Clear unread flag on the previously active conversation,
            // mirroring startNewChat — but route through state only,
            // never queueSave (the ephemeral guard would strip it anyway,
            // but skipping the call avoids the debounce timer churn).
            setConversations(prev => [
                ...prev.map(conv =>
                    conv.id === currentConversationId
                        ? { ...conv, hasUnreadResponse: false }
                        : conv,
                ),
                newConversation,
            ]);
            setCurrentConversationId(newId);
            try { setTabState('ZIYA_CURRENT_CONVERSATION_ID', newId); } catch { /* ignore */ }
        } catch (error) {
            console.error('Failed to create ephemeral conversation:', error);
        }
    }, [currentConversationId, currentFolderId, folders, currentProject?.id]);

    // Convert an ephemeral conversation into a normally-persisted one.
    // Clears isEphemeral, bumps _version, and routes through queueSave
    // so it lands in IndexedDB and on the next dual-write cycle.
    const promoteEphemeralToRetained = useCallback(async (conversationId: string) => {
        // Strip MUIChatHistory's "conv-" tree-node prefix if a caller
        // forgot to (matches forkConversation's tolerance).
        if (conversationId.startsWith('conv-')) {
            conversationId = conversationId.substring(5);
        }
        let promoted = false;
        setConversations(prev => prev.map(conv => {
            if (conv.id !== conversationId || !conv.isEphemeral) return conv;
            promoted = true;
            const { isEphemeral, ...rest } = conv;
            return { ...rest, _version: Date.now(), lastAccessedAt: Date.now() };
        }));
        if (!promoted) return;
        // Read live state at fire time so we capture any messages added
        // between the setConversations call and this save.
        try {
            await queueSave(conversationsRef.current, { changedIds: [conversationId] });
            message.success('Conversation retained — it will now persist and sync.');
        } catch (e) {
            console.warn('promoteEphemeralToRetained: queueSave failed:', e);
        }
    }, [queueSave]);

    // Recovery function to fix database sync issues
    const attemptDatabaseRecovery = useCallback(async () => {
        // Circuit breaker: Stop recovery if too many consecutive attempts
        if (consecutiveRecoveries.current >= MAX_CONSECUTIVE_RECOVERIES) {
            console.warn('🚨 RECOVERY: Circuit breaker activated - too many consecutive recovery attempts');
            console.warn('🔧 RECOVERY: Manual intervention required - clear IndexedDB or localStorage');
            consecutiveRecoveries.current = 0; // Reset for future attempts
            return;
        }

        // Prevent concurrent recovery attempts
        if (recoveryInProgress.current) {
            console.log('🔄 RECOVERY: Already in progress, skipping');
            return;
        }

        recoveryInProgress.current = true;
        lastRecoveryAttempt.current = Date.now();

        try {
            console.log('🔄 RECOVERY: Attempting database recovery');

            // CRITICAL FIX: Get ALL conversations from database, not just current project's filtered state
            // The 'conversations' state is filtered by project, but the database has ALL projects
            const dbConversations = await db.getConversations();

            // For recovery purposes, we should compare the FULL database with itself
            // Memory state is project-filtered and should NOT be used for recovery
            // If we used the filtered state, we'd delete other projects' conversations!
            console.log('🔄 RECOVERY: Using database as source of truth, not filtered memory state');
            console.log(`📊 RECOVERY: Current project has ${conversationsRef.current.length} conversations (filtered view)`);
            console.log(`📊 RECOVERY: Database has ${dbConversations.length} total conversations (all projects)`);

            // Recovery should not use filtered memory state - skip recovery during project view
            const memoryActive = conversationsRef.current.filter(c => c.isActive !== false).length;
            const dbActive = dbConversations.filter(c => c.isActive !== false).length;

            // Only recover if there's a significant difference AND we can identify the cause
            // Don't recover for minor differences (1-2 conversations) as they may be transient
            const difference = Math.abs(memoryActive - dbActive);

            if (difference === 0) {
                console.log('✅ RECOVERY: States are in sync, no recovery needed');
                return;
            }

            // Don't blindly trust memory when it has significantly more conversations
            // This can happen due to phantom conversations from failed saves
            if (memoryActive > dbActive) {
                // If the difference is HUGE (>50%), memory is likely corrupted
                const percentDifference = ((memoryActive - dbActive) / dbActive) * 100;

                if (percentDifference > 50 && dbActive > 0) {
                    console.warn(`⚠️ RECOVERY: Memory has ${percentDifference.toFixed(0)}% more conversations than DB`);

                    // CRITICAL FIX: Check if current conversation is in DB before nuking memory
                    const currentConvInDB = dbConversations.find(c => c.id === currentConversationId);
                    const currentConvInMemory = conversationsRef.current.find(c => c.id === currentConversationId);

                    if (!currentConvInDB && currentConvInMemory && currentConvInMemory.messages.length > 0) {
                        console.error(`🚨 RECOVERY BLOCKED: Current conversation ${currentConversationId.substring(0, 8)} not in DB but has ${currentConvInMemory.messages.length} messages!`);
                        console.log('🔄 RECOVERY: Saving current conversation to DB instead of deleting it');

                        // Save the current conversation to DB instead of deleting it
                        await db.saveConversations([...dbConversations, currentConvInMemory]);
                        console.log('✅ RECOVERY: Protected current conversation from deletion');
                        return;
                    }

                    console.log(`🔄 RECOVERY: Trusting database (${dbActive}) over memory (${memoryActive})`);

                    // Reload memory from database
                    setConversations(dbConversations);

                    // CRITICAL FIX: Never delete backups - they're the last line of defense!
                    // The backup will be naturally refreshed on next save cycle

                    console.log('✅ RECOVERY: Memory synced from database');
                } else {
                    // CRITICAL FIX: Never trust filtered memory state for saving
                    // Memory state is filtered by current project, saving it would delete other projects!
                    console.warn(`⚠️ RECOVERY BLOCKED: Memory state is project-filtered (${memoryActive} conversations)`);
                    console.warn(`⚠️ RECOVERY BLOCKED: Saving would delete ${dbActive - memoryActive} conversations from other projects`);
                    console.log('🔄 RECOVERY: Reloading memory from database instead');

                    // Reload current project's conversations from database
                    const projectConversations = dbConversations.filter(c => c.projectId === currentProject?.id);
                    setConversations(projectConversations);
                    console.log('✅ RECOVERY: Memory reloaded from database (project-filtered)');
                }
                return;
            }

            // If DB has MORE conversations, merge carefully
            if (dbActive > memoryActive && difference > 2) {
                console.log(`🔄 RECOVERY: Syncing conversation states (memory: ${memoryActive}, db: ${dbActive})`);

                // CRITICAL: Only merge conversations for the CURRENT project
                // Never use filtered memory state to overwrite the entire database
                console.log('🔄 RECOVERY: Trusting database, reloading filtered view');
                const projectConversations = dbConversations.filter(c => c.projectId === currentProject?.id);
                setConversations(projectConversations);
                console.log('✅ RECOVERY: Database sync completed');
                consecutiveRecoveries.current = 0; // Reset on successful recovery
            } else {
                consecutiveRecoveries.current++;
            }
        } catch (error) {
            console.warn('Database recovery failed:', error);
            consecutiveRecoveries.current++;
        } finally {
            recoveryInProgress.current = false;
        }
    }, [conversations, mergeConversationsForHealing]);

    // Sync ref after attemptDatabaseRecovery is initialized (avoids TDZ in startNewChat)
    attemptDatabaseRecoveryRef.current = attemptDatabaseRecovery;

    const loadConversation = useCallback(async (conversationId: string) => {
        setIsLoadingConversation(true);

        // Every caller of loadConversation is an explicit user action, so this
        // is where "the user chose this one" is recorded.
        userSelectedConversationRef.current = conversationId;
        setSelectingConversationId(conversationId);

        const convEntry = conversationsRef.current.find(c => c.id === conversationId);

        const isDelegate = conversationsRef.current.find(c => c.id === conversationId)?.delegateMeta;
        // Only scroll if we're actually switching conversations
        const isActualSwitch = conversationId !== currentConversationId;
        // Another click arrived while this one read IndexedDB: that one owns
        // the view, so this call switches nothing and leaves its state alone.
        let superseded = false;
        // The IndexedDB read started before the switch, reused by the lazy-load.
        let localRead: Promise<Conversation | null> | null = null;
        let preHydrated = false;

        try {
            console.log('🔄 Loading conversation:', conversationId);
            // A shell's body is read from IndexedDB BEFORE the view switches,
            // so the body and the switch commit in one render.  Switching
            // first showed the shell (stripped or no messages, an empty
            // conversation) until the read landed, which took longest for the
            // longest conversations (utils/switchHydration.ts).  The read is
            // local and bounded; past the budget the view switches anyway and
            // Conversation shows a loading placeholder.  Selection still never
            // waits on the network: server fetches all come after the switch.
            if (convEntry && (convEntry as any)._isShell && (convEntry as any).isEphemeral !== true
                && typeof db.getConversation === 'function') {
                localRead = db.getConversation(conversationId).catch(err => {
                    console.warn('⚠️ IDB lazy-load failed:', err);
                    return null;
                });
                const early = await withinBudget(localRead, SWITCH_HYDRATE_BUDGET_MS);
                if (userSelectedConversationRef.current !== conversationId) {
                    superseded = true;
                    return;
                }
                const body = early === BUDGET_EXPIRED ? null : usableLocalBody(convEntry, early);
                if (body) {
                    setConversations(prev => prev.map(c =>
                        c.id === conversationId
                            ? { ...c, messages: body, _isShell: false, _fullMessageCount: undefined }
                            : c
                    ));
                    preHydrated = true;
                    console.log(`✅ Hydrated ${body.length} messages from IDB before switching`);
                }
            }
            // Batched with the setConversations above: one commit, no blank.
            setCurrentConversationId(conversationId);
            try {
                setTabState('ZIYA_CURRENT_CONVERSATION_ID', conversationId);
                if (currentProject?.id) {
                    saveProjectConversationId(currentProject.id, conversationId);
                }
            } catch (e) {
                console.error('Failed to persist conversation ID during switch:', e);
            }

            // A conversation this tab does not hold: a ziya:// link to one
            // the server created (a spawned child) before any sync listed
            // it.  Every branch below starts from the list entry, so
            // without this the view stays empty and the running turn is
            // never attached.  bulk-get resolves the id across projects.
            if (!convEntry && currentProject?.id) {
                try {
                    const fetched = await syncApi.bulkGetChats(currentProject.id, [conversationId]);
                    const full = fetched?.chats.find(c => c.id === conversationId);
                    if (full) {
                        const record = conversationFromServerChat(full, currentProject.id);
                        setConversations(prev => addMissingConversations(prev, [record]));
                        knownServerConversationIds.current.add(record.id);
                        db.saveConversations([record]).catch(err =>
                            console.warn('📡 BACKEND_CREATED: IndexedDB save failed (non-fatal):', err));
                        console.log(`📡 BACKEND_CREATED: loaded ${conversationId.substring(0, 8)} from the server on open`);
                    }
                } catch (err) {
                    console.warn('📡 BACKEND_CREATED: fetch on open failed:', err);
                }
            }

            // Lazy-load messages for conversations that only have summary
            // metadata (e.g. after SERVER_SYNC with empty/corrupt IDB) or
            // shell data (first+last messages only from startup fast-path),
            // or zombie records where a shell was persisted as a complete
            // conversation (2 messages, _isShell: false, no _fullMessageCount).
            // Ephemeral conversations live only in React state — they're
            // never in IDB or on the server, so any lazy-load attempt is a
            // wasted round-trip that 404s.
            const isEphemeralConv = (convEntry as any)?.isEphemeral === true;
            const isZombieRecord = !!convEntry && (convEntry.messages?.length ?? 0) <= 2
                && !(convEntry as any)._isShell
                && convEntry.title !== 'New Conversation'
                && convEntry.title !== '';
            const needsLazyLoad = !isEphemeralConv && convEntry && (
                (!convEntry.messages || convEntry.messages.length === 0) ||
                (convEntry as any)._isShell ||
                isZombieRecord
            );

            if (needsLazyLoad) {
                // Try IDB first for shell conversations (IDB has full data)
                let loaded = preHydrated;
                if (!loaded && (convEntry._isShell || isZombieRecord)) {
                    try {
                        // Use single-record read if available, fall back to
                        // full read only as last resort.  The full read
                        // deserializes the entire conversations blob which
                        // causes OOM with 200+ conversations.
                        const fullConv = localRead ? await localRead : typeof db.getConversation === 'function'
                            ? await db.getConversation(conversationId)
                            : (await db.getConversations()).find(c => c.id === conversationId);
                        // Accept IDB data when it has real content.  The shell
                        // in state has content: ''; the IDB record has real
                        // text.  Count-based comparison can't distinguish a
                        // shell-pair (2 empty msgs) from a real short chat
                        // (2 real msgs), so we compare total content length.
                        const localContentLen = (convEntry.messages || []).reduce(
                            (n: number, m: any) => n + (typeof m?.content === 'string' ? m.content.length : 0), 0);
                        const idbContentLen = (fullConv?.messages || []).reduce(
                            (n: number, m: any) => n + (typeof m?.content === 'string' ? m.content.length : 0), 0);
                        const idbMsgs = fullConv?.messages ?? [];
                        const idbUsable = !!fullConv && idbMsgs.length > 0
                            && !(fullConv as any)._isShell
                            && (
                                idbMsgs.length > (convEntry.messages?.length || 0)
                                || idbContentLen > localContentLen
                            );
                        if (idbUsable && fullConv) {
                            setConversations(prev => prev.map(c =>
                                c.id === conversationId
                                    ? { ...c, messages: fullConv!.messages, _isShell: false, _fullMessageCount: undefined }
                                    : c
                            ));
                            loaded = true;
                            console.log(`✅ Lazy-loaded ${fullConv.messages.length} messages from IDB`);
                        }
                        if (!loaded) console.log(`⚠️ IDB has ${fullConv?.messages?.length ?? 0} messages — trying server`);
                    } catch (err) {
                        console.warn('⚠️ IDB lazy-load failed:', err);
                    }
                }
                // Fall back to server fetch for summary-only conversations
                if (!loaded) {
                    const pid = convEntry.projectId || currentProject?.id;
                    if (pid) {
                        try {
                            // Retried at once on a timeout or 5xx while this conversation
                            // is still the one selected, instead of waiting for the next
                            // 30 s sync (utils/serverLoadRetry.ts).
                            const serverChat = await getChatWithRetry(pid, conversationId,
                                () => userSelectedConversationRef.current === conversationId);
                            // Accept server payload when it carries more total
                            // content than what we have in state — covers real
                            // short (2-message) conversations that the previous
                            // `length > 2` gate rejected, while still preventing
                            // a thinner server payload from overwriting a fuller
                            // local record.
                            const localLen = (convEntry.messages || []).reduce(
                                (n: number, m: any) => n + (typeof m?.content === 'string' ? m.content.length : 0), 0);
                            const srvLen = (serverChat?.messages || []).reduce(
                                (n: number, m: any) => n + (typeof m?.content === 'string' ? m.content.length : 0), 0);
                            const srvMsgs = serverChat?.messages ?? [];
                            if (serverChat
                                && srvMsgs.length >= (convEntry.messages?.length || 0)
                                && srvLen > localLen) {
                                setConversations(prev => prev.map(c =>
                                    c.id === conversationId
                                        ? { ...c, messages: srvMsgs, _isShell: false, _fullMessageCount: undefined, _version: Date.now() }
                                        : c
                                ));
                                console.log(`✅ Lazy-loaded ${srvMsgs.length} messages from server`);
                            }
                        } catch (err) {
                            console.warn('⚠️ Server lazy-load failed:', err);
                        }
                    }
                }
            }

            // Mark current conversation as read — cosmetic flag only.
            // Do NOT trigger queueSave here; persisting 456 conversations
            // to IndexedDB just to flip hasUnreadResponse was the main
            // source of 35-second freezes on conversation switch.
            setConversations(prev =>
                prev.map(conv =>
                    conv.id === conversationId
                        ? { ...conv, hasUnreadResponse: false }
                        : conv)
            );

            // Persist the cleared flag for this one record.  queueSave writes
            // only the ids it is given, so leaving it to "the next save" meant
            // a conversation read without replying stayed unread in IDB and
            // the checkmark came back on reload.  markConversationRead leaves
            // the version stamp and access time alone, so sidebar order is
            // unchanged.
            if (convEntry?.hasUnreadResponse) {
                db.markConversationRead(conversationId).catch(err =>
                    console.warn('Failed to persist read state:', err));
            }

            // (conversation ID was already set at the top of this function)

            // Delegate conversations are created server-side. Their messages
            // may not be in IndexedDB yet. Fetch fresh data on demand.
            const conv = conversationsRef.current.find(c => c.id === conversationId);
            const delegateStatus = (conv?.delegateMeta as any)?.status;
            const isTerminalDelegate = delegateStatus === 'crystal'
                || delegateStatus === 'failed'
                || delegateStatus === 'interrupted';
            // Skip server fetch for RUNNING delegates entirely — the
            // WebSocket stream (useDelegateStreaming) provides live content
            // and delegate polling handles status updates.  Fetching
            // getChat here returns a potentially huge message array that
            // triggers an expensive synchronous re-render cascade (the
            // original cause of multi-minute UI freezes when clicking
            // active swarm members).
            //
            // For QUEUED delegates (not yet terminal, not yet running),
            // still fetch since they have no WebSocket stream yet.
            const isActivelyStreaming = delegateStatus === 'running'
                || delegateStatus === 'compacting';
            if (conv?.delegateMeta && !isTerminalDelegate && !isActivelyStreaming) {
                const pid = conv.projectId || currentProject?.id;
                if (pid) {
                    // Fire-and-forget: don't block conversation load
                    syncApi.getChat(pid, conversationId).then(serverChat => {
                        const srvMsgs = serverChat?.messages ?? [];
                        if (!serverChat || srvMsgs.length === 0) return;
                        React.startTransition(() => {
                            setConversations(prev => prev.map(c => {
                                if (c.id !== conversationId) return c;
                                // Never replace with fewer messages — prevents
                                // partial server data from destroying local history
                                const localCount = c.messages?.length || 0;
                                const serverCount = srvMsgs.length;
                                if (serverCount < localCount && localCount > 2) {
                                    console.warn(`🛡️ FETCH_GUARD: Keeping ${localCount} local messages (server had ${serverCount})`);
                                    return { ...c, delegateMeta: serverChat.delegateMeta ?? c.delegateMeta };
                                }
                                return { ...c, messages: srvMsgs, delegateMeta: serverChat.delegateMeta ?? c.delegateMeta };
                            }));
                        });
                    }).catch(err => {
                        console.warn('Background delegate fetch failed:', err);
                    });
                }
            }

            // Set the current folder ID based on the conversation's folder
            // This should not block conversation loading
            const conversation = conversationsRef.current.find(c => c.id === conversationId);
            if (conversation) {
                // Set folder ID asynchronously to not block message loading
                setTimeout(() => {
                    setCurrentFolderId(conversation.folderId ?? null);
                }, 0);
            }

            console.log('Current conversation changed:', {
                from: currentConversationId,
                to: conversationId,
                streamingConversations: Array.from(streamingConversations)
            });
        } finally {
            // Always clear loading state, even if folder operations are pending

            // Reset scroll state for newly loaded conversation
            conversationScrollStates.current.set(conversationId, {
                userScrolledAway: false,
                lastManualScrollTime: 0,
                isAtEnd: true
            });

            // A superseded call leaves loading and scroll to the newer one.
            if (!superseded) {
                setIsLoadingConversation(false);
                setSelectingConversationId(null);
            }

            // Only scroll if we actually switched conversations
            if (isActualSwitch && !superseded) {
                // Scroll to the appropriate edge after conversation loads.
                // A single scrollTop assignment lands wrong when the
                // conversation ends with one or more TaskCardInlineTile
                // bindings: those mount lazily (Suspense) and fetch their
                // run state over REST/WS (see TaskCardInlineTile.tsx), so
                // chatContainer.scrollHeight keeps growing for a beat after
                // this callback runs. With several completed/failed cards
                // preceding the active one, the one-shot scroll captures an
                // early, incomplete scrollHeight and settles at whatever
                // partial height existed then — visually "the top of the
                // first card" — instead of the true bottom.
                //
                // Mirror the settle-loop used elsewhere in this file for
                // message-index jumps (loadConversationAndScrollToMessage):
                // pin to the edge immediately, then keep re-pinning while
                // scrollHeight is still changing, until it stabilizes (or a
                // timeout elapses) so late-mounting task cards don't leave
                // the view short of the real end.
                const scrollToPosition = () => {
                    const chatContainer = document.querySelector('.chat-container') as HTMLElement;
                    if (!chatContainer) return;
                    const pin = () => {
                        chatContainer.scrollTop = isTopToBottom
                            ? chatContainer.scrollHeight
                            : 0;
                    };
                    pin();
                    const settleStart = performance.now();
                    let lastHeight = chatContainer.scrollHeight;
                    let stableChecks = 0;
                    const settle = () => {
                        const height = chatContainer.scrollHeight;
                        stableChecks = height === lastHeight ? stableChecks + 1 : 0;
                        lastHeight = height;
                        pin();
                        if (stableChecks < 3 && (performance.now() - settleStart) < 3000) {
                            setTimeout(settle, 150);
                        }
                    };
                    setTimeout(settle, 150);
                };

                // Execute scroll positioning
                scrollToPosition();
            } else {
                console.log('📌 Not switching - preserving scroll position');
            }

            // Only clear streamed content for conversations that are NOT actively streaming
            setStreamedContentMap(prev => {
                const streaming = streamingConversationsRef.current;
                let anyRemoved = false;
                for (const [id, content] of prev) {
                    if (!streaming.has(id)) { anyRemoved = true; break; }
                }
                if (!anyRemoved) return prev;
                const next = new Map(prev);
                for (const [id] of prev) {
                    if (!streaming.has(id)) next.delete(id);
                }
                return next;
            });
        }
    }, [currentConversationId, streamingConversations, isTopToBottom, currentProject?.id]);

    // Load conversation and scroll to specific message
    const loadConversationAndScrollToMessage = useCallback(async (conversationId: string, messageIndex: number) => {
        try {
            // Load the conversation first
            await loadConversation(conversationId);

            // Retry scrolling with backoff — lazy-load may still be in progress
            const tryScroll = (attempt: number) => {
                const chatContainer = document.querySelector('.chat-container') as HTMLElement;
                const allIndexed = chatContainer?.querySelectorAll('[data-message-index]');
                console.log('🔍 tryScroll attempt', attempt, 'container:', !!chatContainer, 'indexed msgs:', allIndexed?.length, 'looking for index:', messageIndex, 'searchTerm:', (window as any).__ziyaSearchHighlight);
                if (!chatContainer) {
                    if (attempt < 10) setTimeout(() => tryScroll(attempt + 1), 150 * (attempt + 1));
                    return;
                }
                const targetMessage = chatContainer.querySelector(
                    `[data-message-index="${messageIndex}"]`
                ) as HTMLElement | null;
                if (targetMessage) {
                    targetMessage.scrollIntoView({ behavior: 'smooth', block: 'center' });
                    // The target exists now, but layout ABOVE it keeps changing
                    // for a second or more after a cross-conversation jump:
                    //   1. Conversation.tsx expands its render window in steps
                    //      (8 → 20 → 50 → all) over successive rAFs, prepending
                    //      messages above the target.
                    //   2. LazyMarkdownRenderer mounts each settled message's
                    //      real content off an idle queue, replacing rough
                    //      estimatedHeight placeholders with real heights.
                    // A single scrollIntoView therefore drifts off the seam and
                    // lands at a "random" spot. Re-center until the target's
                    // position stabilizes (or the settle window elapses) so the
                    // final resting position is the actual seam.
                    const settleStart = performance.now();
                    let lastTop: number | null = null;
                    let stableChecks = 0;
                    const settle = () => {
                        const el = chatContainer.querySelector(
                            `[data-message-index="${messageIndex}"]`
                        ) as HTMLElement | null;
                        if (!el) return;
                        // Measure drift since the previous re-center BEFORE
                        // scrolling again; near-zero drift twice in a row means
                        // layout above the seam has settled.
                        const top = el.getBoundingClientRect().top;
                        stableChecks = (lastTop !== null && Math.abs(top - lastTop) < 4)
                            ? stableChecks + 1 : 0;
                        lastTop = top;
                        el.scrollIntoView({ behavior: 'auto', block: 'center' });
                        if (stableChecks < 3 && (performance.now() - settleStart) < 3000) {
                            setTimeout(settle, 150);
                        }
                    };
                    // Start after the initial smooth scroll begins to settle.
                    setTimeout(settle, 400);
                    targetMessage.style.transition = 'background-color 0.5s ease';
                    targetMessage.style.backgroundColor = isDarkMode ? 'rgba(24, 144, 255, 0.2)' : 'rgba(24, 144, 255, 0.1)';
                    setTimeout(() => { targetMessage.style.backgroundColor = ''; }, 2000);
                    // Highlight search term within the target message
                    const searchTerm = (window as any).__ziyaSearchHighlight;
                    if (searchTerm) {
                        // textContent extraction is safe, but when the captured
                        // match is spliced into a <mark>$1</mark> replacement
                        // and assigned via innerHTML, any literal HTML chars in
                        // the message (e.g. <img src=x onerror=…>) become live
                        // markup and execute. Escape both the haystack and the
                        // search term before matching, so the regex operates on
                        // HTML-safe text and the reinsert stays literal.
                        const escapeHtml = (s: string) => s
                            .replace(/&/g, '&amp;')
                            .replace(/</g, '&lt;')
                            .replace(/>/g, '&gt;')
                            .replace(/"/g, '&quot;');
                        // Whitespace-tolerant, same as the search that found
                        // this message; built over the HTML-escaped term so it
                        // matches the escaped haystack below.
                        const termPattern = buildSearchPattern(escapeHtml(searchTerm));
                        const probe = buildSearchPattern(searchTerm, { global: false });
                        const walk = (node: Node) => {
                            if (node.nodeType === Node.TEXT_NODE) {
                                const text = node.textContent || '';
                                if (termPattern && probe && probe.test(text)) {
                                    const span = document.createElement('span');
                                    span.innerHTML = escapeHtml(text).replace(
                                        termPattern,
                                        (m) => `<mark style="background:${isDarkMode ? '#b8860b' : '#fff176'};color:${isDarkMode ? '#fff' : '#000'};border-radius:2px;padding:0 1px">${m}</mark>`);
                                    node.parentNode?.replaceChild(span, node);
                                }
                            } else if (node.nodeType === Node.ELEMENT_NODE && !['SCRIPT', 'STYLE', 'CODE', 'PRE'].includes((node as Element).tagName)) {
                                Array.from(node.childNodes).forEach(walk);
                            }
                        };
                        Array.from(targetMessage.childNodes).forEach(walk);
                        setTimeout(() => { (window as any).__ziyaSearchHighlight = null; }, 10000);
                    }
                } else if (attempt < 20) {
                    setTimeout(() => tryScroll(attempt + 1), 200);
                }
            };
            setTimeout(() => tryScroll(0), 100);
        } catch (error) {
            console.error('Error loading conversation and scrolling to message:', error);
            throw error;
        }
    }, [loadConversation, isDarkMode]);

    // frontend/src/context/ChatContext.tsx
    // Folder management functions
    const createFolder = useCallback(async (name: string, parentId?: string | null): Promise<string> => {
        const newFolder: ConversationFolder = {
            id: uuidv4(),
            name,
            projectId: currentProject?.id,
            parentId: parentId || null,
            useGlobalContext: true,
            useGlobalModel: true,
            createdAt: Date.now(),
            updatedAt: Date.now()
        };

        try {
            await db.saveFolder(newFolder);
            setFolders(prev => [...prev, newFolder]);
            projectSync.post('folders-changed');
            if (newFolder.projectId || currentProject?.id) {
                folderSyncApi.bulkSyncFolders(newFolder.projectId || currentProject!.id, [newFolder]).catch(e =>
                    console.warn('📡 Folder server sync failed:', e));
            }
            return newFolder.id;
        } catch (error) {
            console.error('Error creating folder:', error);
            throw error;
        }
    }, [currentProject?.id]);

    const updateFolder = useCallback(async (folder: ConversationFolder): Promise<void> => {
        try {
            folder.updatedAt = Date.now();
            await db.saveFolder(folder);
            setFolders(prev => prev.map(f => f.id === folder.id ? folder : f));
            projectSync.post('folders-changed');
            // Push to the folder's own project (which may differ from currentProject
            // if the folder was just moved to another project)
            const targetProjectId = folder.projectId || currentProject?.id;
            if (targetProjectId) {
                folderSyncApi.bulkSyncFolders(targetProjectId, [folder]).catch(e =>
                    console.warn('📡 Folder server sync failed:', e));
                // If moved away from current project, also delete from source
                if (currentProject?.id && targetProjectId !== currentProject.id) {
                    folderSyncApi.deleteServerFolder(currentProject.id, folder.id).catch(e =>
                        console.warn('📡 Folder source delete failed:', e));
                }
            }
        } catch (error) {
            console.error('Error updating folder:', error);
            throw error;
        }
    }, [currentProject?.id]);

    const deleteFolder = useCallback(async (id: string): Promise<void> => {
        try {
            // Get the most up-to-date list of conversations from the DB or state.
            // To be safest, especially if other operations might be happening,
            // it's better to work with the data that will be persisted.
            const currentConversationsFromDB = await db.getConversations();
            const updatedConversationsForDB = currentConversationsFromDB.map(conv =>
                conv.folderId === id ? { ...conv, isActive: false, _version: Date.now() } : conv
            );

            // Save the entire updated list to the database once
            const affectedIds = updatedConversationsForDB.filter(c => c.folderId === id).map(c => c.id);
            await queueSave(updatedConversationsForDB, { changedIds: affectedIds });

            // Now update the React state based on the successfully persisted changes
            setConversations(prevConvs => prevConvs.map(conv =>
                conv.folderId === id ? { ...conv, isActive: false, _version: Date.now() } : conv
            ));

            // Delete the folder metadata from the database
            await db.deleteFolder(id);

            // Update folders state in React
            setFolders(prevFolders => prevFolders.filter(f => f.id !== id));
            projectSync.post('folders-changed');
            // Delete from the folder's own project on server
            const folderToDelete = folders.find(f => f.id === id);
            const deleteFromProject = folderToDelete?.projectId || currentProject?.id;
            if (deleteFromProject) {
                folderSyncApi.deleteServerFolder(deleteFromProject, id).catch(e =>
                    console.warn('📡 Folder server delete failed:', e));
                // Also delete the contained conversations from the server.
                // queueSave above marked them isActive: false locally, but its
                // dual-write filter excludes inactive conversations from the
                // bulkSync push — so without an explicit deleteChat call here,
                // other browsers / machines never learn about the deletion and
                // the conversations resurface on those clients (and on a
                // server-sourced reload of any tab).  Best-effort: 404s are
                // benign (already deleted by another instance).
                affectedIds.forEach(convId => {
                    syncApi.deleteChat(deleteFromProject, convId).then(ok => {
                        if (!ok) {
                            console.debug(`📡 Folder delete: server delete returned non-ok for ${convId.substring(0, 8)}`);
                        }
                    }).catch(e =>
                        console.warn(`📡 Folder delete: server delete failed for ${convId.substring(0, 8)}:`, e)
                    );
                });
            }

            // If the currently active folder is the one being deleted, reset it
            if (currentFolderId === id) {
                setCurrentFolderId(null);
            }

            const numAffectedConversations = updatedConversationsForDB.filter(c => c.folderId === id && !currentConversationsFromDB.find(oc => oc.id === c.id)?.isActive).length;
            console.log(`Folder deleted and ${numAffectedConversations} conversations marked inactive.`);

        } catch (error) {
            console.error('Error deleting folder:', error);
            message.error('Failed to delete folder. Please try again.');
            // Potentially re-fetch state from DB to ensure consistency if partial failure
            const freshConversations = await db.getConversations();
            setConversations(freshConversations);
            const freshFolders = await db.getFolders();
            setFolders(freshFolders);
        }
    }, [currentFolderId, setConversations, setFolders, setCurrentFolderId, queueSave]);

    const moveConversationToFolder = useCallback(async (conversationId: string, folderId: string | null): Promise<void> => {
        try {
            const newVersion = Date.now();
            console.log('🔧 CHATCONTEXT: moveConversationToFolder called:', {
                conversationId,
                folderId,
                newVersion
            });

            // Immediate state update so drag-drop feels instant.  Sidebar
            // entries may be shells — overlay metadata only.
            setConversations(prev => prev.map(conv =>
                conv.id === conversationId
                    ? { ...conv, folderId, _version: newVersion, lastAccessedAt: newVersion }
                    : conv
            ));

            if (isEphemeralMode) return;

            // Unified mutation path: hydrate the full record from IDB,
            // patch, persist, broadcast cross-tab, and push to the server
            // immediately.  The legacy queueSave route relied on the 2s
            // dual-write debounce AND filtered out shells — sidebar entries
            // for non-active conversations are shells, so folder moves on
            // them never reached the server until the next periodic sync's
            // push side, leaving a window where a server-side _version bump
            // would revert the move (same mechanism as the rename bug).
            const { mutateConversationMeta } = await importWithRetry(() => import('../utils/conversationMutations'));
            const result = await mutateConversationMeta(
                conversationId,
                { folderId, lastAccessedAt: newVersion },
                { projectId: currentProject?.id }
            );
            if (!result.ok) {
                // Not in IDB yet (brand-new conversation) — fall back to
                // the legacy save pipeline so the move still persists.
                queueSave(conversationsRef.current, { changedIds: [conversationId] }).catch(console.error);
            }
        } catch (error) {
            console.error('Error moving conversation to folder:', error);
            throw error;
        }
    }, [queueSave, isEphemeralMode, currentProject?.id]);

    // Derive currentMessages synchronously — no useState/useEffect needed.
    // The previous useEffect called setCurrentMessages on every render,
    // which scheduled a new React commit even when returning prev,
    // creating a 33 commits/sec render loop.
    const currentMessages = useMemo(() => {
        // The stale ref may be returned for stability ONLY while it still
        // belongs to the conversation being asked about.  During a project
        // switch, PROJECT_CLEAR empties `conversations` while the preload
        // re-points currentConversationId; returning the old ref in that
        // window keeps the PREVIOUS conversation's transcript on screen
        // under the NEW id, and a send fired there packages the previous
        // conversation's messages under the new target — the cross-project
        // conversation leak.
        const refIsForeign = currentMessagesOwnerRef.current !== '' &&
            currentMessagesOwnerRef.current !== currentConversationId;
        if (!currentConversationId || conversationsRef.current.length === 0) {
            if (refIsForeign) {
                currentMessagesRef.current = [];
                currentMessagesOwnerRef.current = '';
            }
            return currentMessagesRef.current;
        }
        const conv = conversationsRef.current.find(c => c.id === currentConversationId);
        if (!conv) {
            // Conversation is not present in state — filtered/purged by sync,
            // a lazy-load race, or stranded after a server-side empty-shell
            // cleanup. Returning the stale ref would leak the previously-loaded
            // conversation's messages, and a subsequent send would package them
            // under the orphaned conversation id (wrong context, wrong target).
            if (currentMessagesRef.current.length !== 0) currentMessagesRef.current = [];
            currentMessagesOwnerRef.current = '';
            return currentMessagesRef.current;
        }
        if (!conv.messages) {
            if (refIsForeign) {
                currentMessagesRef.current = [];
                currentMessagesOwnerRef.current = '';
            }
            return currentMessagesRef.current;
        }
        currentMessagesOwnerRef.current = currentConversationId;
        const messages = conv.messages;
        const prev = currentMessagesRef.current;
        // Fast path: identical array reference
        if (messages === prev) return prev;
        // Length change is definitive
        if (messages.length !== prev.length) { currentMessagesRef.current = messages; return messages; }
        if (messages.length === 0) return prev;
        // Compare by id (preferred) or content+role (fallback for legacy messages)
        const lastNew = messages[messages.length - 1];
        const lastOld = prev[prev.length - 1];
        const lastSame = (lastNew.id && lastOld.id) ? lastNew.id === lastOld.id
            : lastNew.content === lastOld.content && lastNew.role === lastOld.role;
        const firstSame = (messages[0].id && prev[0].id) ? messages[0].id === prev[0].id
            : messages[0].content === prev[0].content && messages[0].role === prev[0].role;
        if (lastSame && firstSame) {
            // Length, first id, and last id all match.  The id-equality
            // sampling above is too weak for in-place edits: when the user
            // edits a message, EditSection.handleSubmit rebuilds the
            // message object via spread (preserving id but replacing
            // content).  Editing the LAST message also keeps length
            // unchanged (slice(0, last+1) is a no-op on length), so all
            // three sampled values match while the content is genuinely
            // different.  Returning prev here leaves the UI showing the
            // unedited text until something else forces an update —
            // typically when the assistant response arrives and appends a
            // new message, increasing length.
            //
            // EditSection, mute toggles, and any other in-place message
            // update all create new message objects (spread), so reference
            // inequality at any index reliably indicates a real change.
            // This scan only runs when length+endpoints match, so it's
            // bypassed entirely on the streaming hot path where conv.messages
            // reference is unchanged and the \`messages === prev\` fast path
            // returns above.
            let changed = false;
            for (let i = 0; i < messages.length; i++) {
                if (messages[i] !== prev[i]) { changed = true; break; }
            }
            if (!changed) return prev;
        }
        currentMessagesRef.current = messages;
        return messages;
    }, [conversations, currentConversationId]);
    const currentMessagesValueRef = useRef(currentMessages);
    currentMessagesValueRef.current = currentMessages;

    // Enhanced initialization with corruption detection and recovery
    const initializeWithRecovery = useCallback(async () => {
        if (isRecovering.current || initializationStarted.current) return;

        // CRITICAL: Check ephemeral mode before any database operations
        if (isEphemeralMode) {
            console.log('🔒 EPHEMERAL MODE: Starting fresh, no persistence');
            initializationStarted.current = true;
            const newId = uuidv4();
            setCurrentConversationId(newId);
            setConversations([{
                id: newId,
                title: 'New Conversation',
                messages: [],
                lastAccessedAt: Date.now(),
                isActive: true,
                _version: Date.now(),
                hasUnreadResponse: false
            }]);

            // Set the new conversation as current if we don't have one yet
            if (!currentConversationId) {
                setCurrentConversationId(newId);
                console.log('✅ EPHEMERAL MODE: Set initial conversation');
            }

            // Ephemeral mode has no persistence to wait on — the list above
            // is final, so the sidebar must not sit on a spinner.
            setHasLoadedConversations(true);
            setIsInitialized(true);
            isRecovering.current = false;
            return;
        }

        initializationStarted.current = true;
        isRecovering.current = true;

        // Track if database is fully functional
        let isDatabaseHealthy = true;

        try {
            await db.init();
            // Fast path: load shells (metadata only, no message bodies)
            // GC pass runs below after shells are loaded.
            // Messages for the active conversation are loaded below.
            const savedConversations = await db.getConversationShells();
            // Load folders too: the startup visibility filter below must honor
            // global-by-inheritance (a conversation in a global folder keeps its
            // own isGlobal=false but is still shared cross-project). Without the
            // folder set, conversationIsEffectivelyGlobal can't resolve ancestry
            // and such conversations get dropped from the sidebar on reloads
            // where their own project isn't active.
            const startupFolders = await db.getFolders();
            // Scope the initial shell load to the current project. IndexedDB
            // holds shells for every project the user has ever opened in this
            // browser; dumping all of them into state on refresh produced a
            // thousands-long sidebar for unrooted projects (and a brief flash
            // for rooted ones) until the project-scoped server sync ran and
            // replaced them. We still include conversations with no projectId
            // — legacy/untagged entries that the migration step will assign.
            // ProjectContext restores its state asynchronously, so currentProject
            // is typically still undefined when this init effect fires. Read the
            // persisted project id through ProjectContext's instance-scoped key
            // so the filter engages on the very first render after refresh.
            // (The unscoped key read here before is never written.)
            const startupPid = currentProject?.id || readLastProjectId();
            const scopedShells = startupPid
                ? savedConversations.filter(c => !c.projectId || c.projectId === startupPid || conversationIsEffectivelyGlobal(c, startupFolders))
                : savedConversations;
            console.log('✅ Setting conversation shells immediately:', scopedShells.length, `(of ${savedConversations.length} total across all projects)`);
            setConversations(scopedShells);

            // Detect corrupt IDB: if shells returned very few valid
            // conversations, check the server to see if we're missing data.
            // This handles the case where the IDB conversations store has a
            // corrupt record (e.g. a single entry with id: undefined) while
            // the server still has the full history.
            const validShells = savedConversations.filter(c => c.id && c.title);
            if (validShells.length <= 1 && startupPid && isServerReachable) {
                try {
                    const serverSummaries = await syncApi.listChats(startupPid, false);
                    if (serverSummaries.length > 10 && validShells.length <= 1) {
                        console.warn(`🔧 IDB_REPAIR: IDB has ${validShells.length} valid conversations but server has ${serverSummaries.length}. Clearing corrupt IDB store.`);
                        // Clear the corrupt store so SERVER_SYNC can repopulate cleanly
                        try {
                            const health = await db.checkDatabaseHealth();
                            if (!health.isHealthy || health.errors.length > 0) {
                                console.warn('🔧 IDB_REPAIR: Health check failed:', health.errors);
                                await db.repairDatabase();
                                console.log('🔧 IDB_REPAIR: Database repaired. SERVER_SYNC will repopulate.');
                            } else {
                                // Store is structurally OK but data is corrupt/empty
                                // Force a save of empty array to clear the corrupt record
                                await db.saveConversations([]);
                                console.log('🔧 IDB_REPAIR: Cleared corrupt conversations record.');
                            }
                            // Immediately populate from server rather than waiting for the
                            // next syncWithServer cycle — which depends on currentProject being
                            // set, a condition that may not hold yet at this point in startup.
                            const recovered: Conversation[] = serverSummaries.map(s => {
                                const displayMode = s.displayMode === 'raw' || s.displayMode === 'pretty' ? s.displayMode : undefined;
                                // A summary carries no isActive (the server lists
                                // only live chats) and no messages: it is a shell,
                                // and is marked as one so opening it loads the body.
                                // An empty conversation takes no marker (conversationShell.ts).
                                const count = typeof (s as any).messageCount === 'number' ? (s as any).messageCount : 0;
                                const shellMarkers = count > 0 ? { _isShell: true, _fullMessageCount: count } : {};
                                return {
                                    ...s,
                                    projectId: startupPid,
                                    lastAccessedAt: s.lastAccessedAt ?? null,
                                    isActive: s.isActive !== false,
                                    messages: [],
                                    displayMode,
                                    ...shellMarkers,
                                };
                            });
                            setConversations(recovered);
                            console.log(`🔧 IDB_REPAIR: Set ${recovered.length} conversations directly from server.`);
                        } catch (repairErr) {
                            console.warn('🔧 IDB_REPAIR: Repair failed (non-fatal):', repairErr);
                        }
                    }
                } catch (e) {
                    console.debug('🔧 IDB_REPAIR: Server check failed (non-fatal):', e);
                }
            }

            if (savedConversations.length > 0 && conversationsRef.current.length === 0) {
                console.log('🔄 FORCE LOAD: shells loaded, state was empty');
                setConversations(scopedShells);
            }

            // Immediate startup GC: purge stale empty "New Conversation" entries
            // that accumulated from previous sessions.  Uses a shorter threshold
            // (5 min) than the periodic GC (1 hour) because at startup we know
            // no human is mid-thought in an empty conversation from a prior run.
            const STARTUP_GC_MAX_AGE_MS = 5 * 60 * 1000; // 5 minutes
            const protectedAtStartup = new Set<string>();
            // Protect whichever conversation we're about to restore
            const savedCurrentId = getTabState('ZIYA_CURRENT_CONVERSATION_ID');
            if (savedCurrentId) protectedAtStartup.add(savedCurrentId);

            // GC must operate on the scoped shells — GCing the unfiltered 852
            // and then setConversations(gcKept) would undo the project filter
            // above and dump every project's chats back into state.
            const { kept: gcKept, purgedIds: gcPurged } = gcEmptyConversations(
                scopedShells, protectedAtStartup, STARTUP_GC_MAX_AGE_MS
            );
            if (gcPurged.length > 0) {
                console.log(`🗑️ Startup GC: removing ${gcPurged.length} stale empty conversation(s)`);
                setConversations(gcKept);
                queueSave(gcKept, { changedIds: gcPurged }).catch(e => console.warn('Startup GC save failed:', e));
            }

            // CRITICAL: Verify the restored currentConversationId exists in loaded conversations
            if (savedCurrentId && !savedConversations.some(conv => conv.id === savedCurrentId)) {
                // Saved conversation ID not found in IndexedDB.
                // INIT_SYNC will merge from server shortly; for now use most recent local.
                if (savedConversations.length > 0) {
                    console.warn(`⚠️ ORPHANED CONVERSATION: ${savedCurrentId} not found anywhere`);
                    const mostRecent = savedConversations.reduce((a, b) =>
                        (b.lastAccessedAt || 0) > (a.lastAccessedAt || 0) ? b : a
                    );
                    setCurrentConversationId(mostRecent.id);
                    setTabState('ZIYA_CURRENT_CONVERSATION_ID', mostRecent.id);
                }
            }

            // Always mark as initialized to allow app to function
            setIsInitialized(true);
            (window as any).__ziyaInitTime = Date.now();

            // Lazy-load full messages for the active conversation
            const activeId = getTabState('ZIYA_CURRENT_CONVERSATION_ID') || savedConversations[0]?.id;
            if (activeId) {
                let idbLoaded = false;
                try {
                    const fullConv = typeof db.getConversation === 'function'
                        ? await db.getConversation(activeId)
                        : (await db.getConversations()).find(c => c.id === activeId);
                    const fcMsgs = fullConv?.messages ?? [];
                    const idbIsShell = !!fullConv && (
                        (fullConv as any)._isShell ||
                        ((fullConv as any)._fullMessageCount && fcMsgs.length < (fullConv as any)._fullMessageCount)
                    );
                    if (fullConv && fcMsgs.length > 0 && !idbIsShell) {
                        setConversations(prev => prev.map(c =>
                            c.id === activeId ? { ...c, messages: fcMsgs, _isShell: false, _fullMessageCount: undefined } : c
                        ));
                        console.log(`✅ Lazy-loaded ${fcMsgs.length} messages for active conversation`);
                        idbLoaded = true;
                    }
                } catch (err) {
                    console.warn('⚠️ Failed to lazy-load active conversation messages:', err);
                }
                // Fall back to server when IDB has no usable messages (corrupted shell record)
                if (!idbLoaded && startupPid && isServerReachable) {
                    try {
                        const serverChat = await syncApi.getChat(startupPid, activeId);
                        const srvMsgs = serverChat?.messages ?? [];
                        if (srvMsgs.length > 0) {
                            setConversations(prev => prev.map(c =>
                                c.id === activeId
                                    ? { ...c, messages: srvMsgs, _isShell: false, _fullMessageCount: undefined, _version: Date.now() }
                                    : c
                            ));
                            console.log(`✅ Lazy-loaded ${srvMsgs.length} messages for active conversation (server fallback)`);
                        }
                    } catch (err) {
                        console.warn('⚠️ Server fallback for active conversation failed:', err);
                    }
                }
            }

        } catch (error) {
            console.error('❌ INIT: Database initialization failed:', error);
            console.warn('⚠️ INIT: IndexedDB failed. Loading conversations directly from server.');

            // Don't wait for the 30s sync cycle — fetch immediately so the
            // conversation list isn't blank for users with a corrupted IDB.
            try {
                const startupPid = currentProject?.id || readLastProjectId();
                if (startupPid && isServerReachable) {
                    const serverChats = await syncApi.listChats(startupPid, false);
                    if (serverChats.length > 0) {
                        console.log(`✅ INIT: Loaded ${serverChats.length} conversations from server (IDB unavailable)`);
                        // Stamp projectId so project-switch filtering works correctly.
                        setConversations(serverChats.map((c: any) => ({ ...c, projectId: c.projectId || startupPid })));
                    }
                }
            } catch (serverFallbackErr) {
                console.warn('⚠️ INIT: Server fallback also failed, starting fresh:', serverFallbackErr);
            }

            // Set initialized AFTER the server fetch so conversations.length > 0
            // when the effect fires, preventing a blank placeholder from being created.
            setIsInitialized(true);
        } finally {
            isRecovering.current = false;
            // Schedule retention purge AFTER initialization, off the critical
            // path.  Previously this ran inside db.init() and its getConversations()
            // call held the ziya-db-read Web Lock, starving getConversationShells()
            // and producing multi-minute startup hangs on large DBs.
            const schedulePurge = () => {
                purgeExpiredConversations(db).catch(err => {
                    console.warn('Retention purge failed (non-fatal):', err);
                });
            };
            if (typeof (window as any).requestIdleCallback === 'function') {
                (window as any).requestIdleCallback(schedulePurge, { timeout: 10000 });
            } else {
                setTimeout(schedulePurge, 5000);
            }
        }
    }, [currentConversationId, isEphemeralMode]);

    // Sync ref after initializeWithRecovery is initialized (avoids TDZ in startNewChat)
    initializeWithRecoveryRef.current = initializeWithRecovery;

    // No beforeunload guard while streaming: each turn runs as a server-owned
    // relay (ChatTurnReattachWatcher resumes it after a reload), so leaving
    // mid-stream loses nothing.  The old guard produced the browser's "Leave
    // site?" dialog, which also blocked lazyWithRetry's stale-chunk hard
    // reload — the user (correctly) declined it and the page crashed instead.

    // Flush the dual-write debounce when the page goes away.  A tab closed
    // inside the 2s window otherwise leaves the last writes in IndexedDB
    // only.  pagehide (not beforeunload) because it also fires on mobile
    // backgrounding and bfcache entry, and cannot be cancelled.  Reads the
    // same refs the timers read, so nothing here can push a record the
    // debounce would not have pushed two seconds later.
    useEffect(() => {
        const onPageHide = () => {
            if (dualWriteTimerRef.current) { clearTimeout(dualWriteTimerRef.current); dualWriteTimerRef.current = null; }
            flushPendingDirtyOnPagehide({
                conversations: conversationsRef.current as any[],
                pendingIds: pendingDirtyIdsRef.current,
                fallbackProjectId: currentProjectIdRef.current,
                toServerChat: syncApi.conversationToServerChat,
            });
            // Tabs mirroring a stream this tab owns learn it is over only
            // from this tab.  The turn itself keeps running on the server,
            // so say "orphaned", not "ended": a mirror releases its mark and
            // may take the turn over.
            for (const id of ownedStreamIds(streamingConversationsRef.current, remoteStreamingIdsRef.current)) {
                projectSync.post('streaming-orphaned', { conversationId: id });
            }
        };
        window.addEventListener('pagehide', onPageHide);
        return () => window.removeEventListener('pagehide', onPageHide);
    }, []);

    // The only user-visible surface of the instance latch.  Persistent on
    // purpose: the tab is deliberately unusable for writes until the port
    // conflict is fixed, and a toast that fades would leave silent refusals.
    useEffect(() => {
        return onInstanceHalt(h => {
            message.error({
                key: 'ziya-instance-mismatch',
                duration: 0,
                content: `This address (${window.location.host}) is being served by two different Ziya instances ` +
                    `(${h.expected ?? 'none'} and ${h.got}). Saving is paused in this tab. ` +
                    `Check for a port conflict (e.g. an ssh -L tunnel on the same port), then reload.`,
            });
        });
    }, []);

    useEffect(() => {
        // Only initialize once
        if (isInitialized) {
            return;
        }

        initializeWithRecovery();

        // Surface IDB-level failures via the db module's own init promise
        // instead of a raw indexedDB.open('ZiyaDB') probe.  The raw probe
        // hardcoded the root DB name (wrong after a recovery promotion to
        // ZiyaDB_r1…), its unversioned open CREATED an empty zero-store
        // database when none existed — exactly the store-less DB that makes
        // a later transaction('conversations') throw NotFoundError — and it
        // never closed the connection, which can block deleteDatabase() and
        // version upgrades in the recovery paths.
        if (!isEphemeralMode) {
            db.init().catch(err => {
                setDbError(err?.message || 'Unknown IndexedDB error');
            });
        }
    }, [initializeWithRecovery, isEphemeralMode]);

    // Fix 3: Synchronous clear on project switch.
    //
    // When currentProject.id changes, drop the previous project's folders
    // and conversations from React state IMMEDIATELY — before any async
    // loader has a chance to commit new data, before any memoized tree
    // builder runs, before the next paint.
    //
    // Previously the pattern was "keep showing the old project's data
    // until the new project's data finishes loading, then swap."  In
    // practice the new project's load takes long enough (multi-second
    // hydration loop, server round-trips, IDB scans) that the user sees
    // a fully-populated sidebar belonging to the wrong project for tens
    // of seconds.  Worse, every memo/cache layer that runs during that
    // window (tree builder, sort hash) snapshots the wrong project's
    // data and may reuse it on subsequent renders.  Root cause of the
    // "open new project shows hundreds of stale folders and swarm
    // containers" symptom.
    //
    // useLayoutEffect (rather than useEffect) so the clear is applied
    // in the same synchronous render pass that observes the new project
    // id — no commit-then-paint window where the previous project's
    // data is on screen with the new project active.
    const lastProjectIdRef = useRef<string | undefined>(undefined);
    useLayoutEffect(() => {
        const newPid = currentProject?.id;
        const prevPid = lastProjectIdRef.current;
        if (prevPid === undefined) {
            lastProjectIdRef.current = newPid;
            return;
        }
        if (prevPid === newPid) return;
        console.log(`🧹 PROJECT_CLEAR: switching ${prevPid?.substring(0, 8) ?? 'none'} → ${newPid?.substring(0, 8) ?? 'none'}, clearing folders/conversations`);
        setFolders([]);
        // A conversation moved into this project while being viewed stays
        // on screen; everything else is cleared as before.
        const follow = followMoveRef.current;
        if (follow && follow.projectId === newPid) {
            setConversations(prev => [
                prev.find(c => c.id === follow.conversationId) ?? follow.conv,
            ]);
        } else {
            setConversations([]);
        }
        lastProjectIdRef.current = newPid;
    }, [currentProject?.id]);

    // Load folders independently of initialization state
    // This ensures folder loading doesn't block conversation loading
    useEffect(() => {
        if (!isInitialized) return;

        const projectId = currentProject?.id;
        if (!projectId) return;

        const loadFoldersIndependently = async () => {
            try {
                console.log("Loading folders from database...");
                await new Promise(resolve => setTimeout(resolve, 100));

                // Load from IDB first (may be unavailable — that's OK, we fall back to server)
                let folders: ConversationFolder[] = [];
                try {
                    folders = await db.getFolders();

                    // Migrate folders without projectId
                    const folderNeedsMigration = folders.some(f => !f.projectId);
                    if (folderNeedsMigration && projectId) {
                        console.log('🔄 MIGRATION: Assigning folders without projectId to current project');
                        const migrated: ConversationFolder[] = [];
                        folders = folders.map(f => {
                            if (f.projectId) return f;
                            const next = { ...f, projectId, updatedAt: Date.now() };
                            migrated.push(next);
                            return next;
                        });
                        await Promise.all(migrated.map(f => db.saveFolder(f)));
                        console.log('✅ MIGRATION: All folders now have projectId');
                    }
                } catch (idbErr) {
                    // IDB unavailable — continue with empty local set; server merge below recovers folders.
                    console.warn('📡 INIT_FOLDERS: IDB unavailable, loading folders from server only');
                }

                // Render IDB folders immediately — do NOT await the server fetch.
                // The server call can be blocked behind a long-running hydration
                // request (~23s observed), and previously the entire folder render
                // waited on it.  Filter, repair, and commit IDB folders now;
                // background-merge server data after.
                const renderFolders = (src: ConversationFolder[], label: string) => {
                    const projectFolders = projectId
                        ? src.filter(f => f.projectId === projectId || folderIsEffectivelyGlobal(f, src))
                        : src;
                    // Repair circular parentId references — clear the parentId of
                    // any folder whose ancestor chain forms a cycle.  Without this,
                    // treeDataRaw re-detects the same cycles on every render, which
                    // floods the console and wastes CPU.
                    for (const f of projectFolders) {
                        if (!f.parentId) continue;
                        const visited = new Set<string>([f.id]);
                        let cur: string | null | undefined = f.parentId;
                        while (cur) {
                            if (visited.has(cur)) {
                                console.warn(`🔧 CYCLE_REPAIR: Clearing parentId of "${f.name}" (${f.id}) to break cycle`);
                                f.parentId = null;
                                db.saveFolder(f).catch(e => console.warn('Cycle repair persist failed:', e));
                                break;
                            }
                            visited.add(cur);
                            cur = projectFolders.find(pf => pf.id === cur)?.parentId;
                        }
                    }
                    setFolders(projectFolders);
                    console.log(`✅ Folders loaded for project ${projectId} (${label}): ${projectFolders.length} of ${src.length} total`);
                };

                // First commit: IDB-only folders.
                renderFolders(folders, 'idb');

                // Background server merge — does not block the render above.
                (async () => {
                    try {
                        const { listServerFolders } = await import('../api/folderSyncApi');
                        const serverFolders = await listServerFolders(projectId);
                        // Bail if the user has switched projects since we started.
                        if (currentProject?.id !== projectId) return;
                        const localMap = new Map(folders.map(f => [f.id, f]));
                        let changed = false;
                        for (const sf of serverFolders) {
                            const local = localMap.get(sf.id);
                            if (serverFolderWins(local, sf)) {
                                localMap.set(sf.id, { ...sf, projectId: sf.projectId || projectId });
                                changed = true;
                            }
                        }
                        if (changed) {
                            const merged = Array.from(localMap.values());
                            Promise.all(merged.map(f => db.saveFolder(f))).catch(e =>
                                console.warn('📡 INIT_FOLDERS: Failed to persist server folders:', e)
                            );
                            // Re-render with server enrichment (e.g. TaskPlan folders that
                            // exist on the server but haven't reached IDB yet, plus globals).
                            if (currentProject?.id === projectId) renderFolders(merged, 'idb+server');
                        }
                    } catch (e) {
                        console.warn('📡 INIT_FOLDERS: Server folder fetch failed:', e);
                    }
                })();
            } catch (error) {
                console.error('Error loading folders:', error);
                // Don't let folder errors block the app
                setFolders([]);
            }
        };
        loadFoldersIndependently();
    }, [isInitialized, currentProject?.id]); // Reload when project changes

    // Sync conversations with server on initial load (and when project becomes available)
    // This complements the projectSwitched handler which only fires on user-initiated switches.
    // Also runs periodically to pick up changes from other browser instances (different ports).
    useEffect(() => {
        if (!isInitialized || !currentProject?.id) return;
        if (isEphemeralMode) return;
        const projectId = currentProject.id;
        const tEffect = performance.now();
        console.log(`⏱️ SWITCH[${projectId.substring(0, 8)}]: project-switch effect fired`);
        const logSwitchTotal = (label: string) => { console.log(`⏱️ SWITCH[${projectId.substring(0, 8)}]: ${label} at +${(performance.now() - tEffect).toFixed(0)}ms`); };

        // Bump the epoch as the very first thing this effect does.  Every
        // sync invocation captures it locally; if a later project switch
        // bumps it again, in-flight syncs see the mismatch and bail.
        // This replaces the old "drop new sync if previous in-flight" guard
        // which made the new project's sync wait up to 30s for the next
        // interval tick — a long stall on large projects.
        const myEpoch = ++syncEpochRef.current;
        const isStale = () => syncEpochRef.current !== myEpoch;

        // Detect whether this is an actual project switch (vs a periodic poll
        // or a dependency re-fire).  We need this flag below to decide whether
        // to relocate the active conversation.
        const switchState = detectProjectSwitch(
            listLoadedForProject.current, serverSyncedForProject.current, projectId);
        listLoadedForProject.current = projectId;
        const isActualProjectSwitch = switchState.isActualProjectSwitch;

        // Only show the switching spinner when the PROJECT actually changes,
        // not when isServerReachable or other deps change.
        if (switchState.needsListReset) {
            // Save the outgoing project's active conversation so we can
            // restore it if the user switches back later.
            if (switchState.outgoingProjectId && currentConversationRef.current) {
                saveProjectConversationId(switchState.outgoingProjectId, currentConversationRef.current);
            }

            if (isActualProjectSwitch) {
                setIsProjectSwitching(true);
                // A selection made in the outgoing project must not pin the
                // incoming project's sync to a conversation that isn't there.
                // Anything the user clicks from here on belongs to this switch.
                userSelectedConversationRef.current = null;
                console.log('🔄 PROJECT_SWITCH: Set isProjectSwitching = true for', projectId);
            }

            // Reset the loaded flag for the incoming project.  Without this,
            // switching from a populated project to one that is still loading
            // would show the previous project's "loaded" state and render an
            // "empty" message over a list that is merely in flight.
            // Deliberately inside the `serverSyncedForProject !== projectId`
            // guard so periodic 30s ticks (which re-run this effect body via
            // dependency changes) never flip the sidebar back to a spinner.
            setHasLoadedConversations(false);
        }

        recentlyFetchedFullIds.current.clear();

        // On an actual project switch, immediately load the new project's
        // conversations from local IndexedDB and show them in the sidebar before
        // the server sync completes.  Also run on initial browser session load
        // (serverSyncedForProject === null) so the sidebar is never blank while
        // waiting for the first server round-trip — the same guarantee we already
        // give for explicit project switches.
        // The server sync still runs in the background and will merge any
        // newer data from the server once it finishes.
        const isInitialLoad = switchState.isInitialLoad;
        if (isActualProjectSwitch || isInitialLoad) {
            const preloadForSwitch = async () => {
                try {
                    let shells: Conversation[];
                    try {
                        shells = await db.getConversationShells();
                    } catch {
                        shells = [];
                    }
                    // Effective-global resolution must use the FULL folder set
                    // from IndexedDB, not the folders React state: the
                    // PROJECT_CLEAR layout effect empties that state before
                    // this effect runs, so a conversation that is global only
                    // by folder inheritance read as non-global here, was
                    // dropped from the switch preload, and then lost selection
                    // to an unrelated project-local conversation below.
                    let idbFolders: ConversationFolder[];
                    try {
                        idbFolders = await db.getFolders();
                    } catch {
                        idbFolders = [];
                    }
                    const projectShells = shells.filter(
                        (c: any) => (c.projectId === projectId || conversationIsEffectivelyGlobal(c, idbFolders)) && c.isActive !== false
                    );

                    // If the user has switched to yet another project while
                    // db.getConversationShells() was running, bail — committing
                    // this project's shells now would clobber the newer
                    // project's preload.
                    if (isStale()) return;
                    logSwitchTotal(`preload commit (${projectShells.length} shells)`);

                    // Conversation the user moved here while viewing it: keep
                    // the record already on screen (full messages) instead of
                    // its IDB shell, and keep it selected.  Only if it is
                    // still the one in view.
                    const pendingFollow = followMoveRef.current;
                    const follow = pendingFollow && pendingFollow.projectId === projectId
                        && currentConversationRef.current === pendingFollow.conversationId
                        ? pendingFollow : null;
                    if (pendingFollow && pendingFollow.projectId === projectId) followMoveRef.current = null;

                    // Replace stale conversations with the new project's local data.
                    // Use startTransition so the paint isn't blocked.
                    React.startTransition(() => {
                        if (follow) {
                            setConversations(prev => [
                                prev.find(c => c.id === follow.conversationId) ?? follow.conv,
                                ...projectShells.filter(c => c.id !== follow.conversationId),
                            ]);
                        } else {
                            setConversations(projectShells);
                        }
                    });

                    // Select the appropriate conversation for the new project.
                    const savedId = loadProjectConversationId(projectId);
                    const savedExists = savedId && projectShells.some(c => c.id === savedId);
                    let activeId: string | null = null;
                    // If the user is currently viewing a global conversation,
                    // it survives the project switch unchanged — it's already
                    // present in projectShells (the filter includes effectively-
                    // global chats), so keep it selected and don't relocate.
                    // Without this, the preload yanked focus to a project-local
                    // conversation before section 7's belongsToNewProject check
                    // could spare it.
                    const curId = currentConversationRef.current;
                    const curShell = curId ? projectShells.find(c => c.id === curId) : undefined;
                    const curIsGlobal = !!curShell &&
                        (curShell.isGlobal || conversationIsEffectivelyGlobal(curShell, idbFolders));
                    if (follow) {
                        // Already selected.  Marking it user-selected stops the
                        // server sync (section 7) from moving the selection off it.
                        activeId = follow.conversationId;
                        userSelectedConversationRef.current = follow.conversationId;
                    } else if (curIsGlobal) {
                        activeId = curId;
                    } else if (savedExists) {
                        setCurrentConversationId(savedId!);
                        setTabState('ZIYA_CURRENT_CONVERSATION_ID', savedId!);
                        activeId = savedId!;
                    } else if (projectShells.length > 0) {
                        const mostRecent = projectShells.reduce((a, b) =>
                            (b.lastAccessedAt || 0) > (a.lastAccessedAt || 0) ? b : a
                        );
                        setCurrentConversationId(mostRecent.id);
                        setTabState('ZIYA_CURRENT_CONVERSATION_ID', mostRecent.id);
                        activeId = mostRecent.id;
                    } else {
                        // Nothing here to select (a project just created
                        // from a folder, or one with no conversations yet).
                        // The id still names the conversation of the project
                        // being left, and with an empty list currentMessages
                        // keeps its previous array until the id changes, so
                        // that transcript stayed on screen with no sidebar
                        // entry.  Point at an unused placeholder, as the
                        // empty-list effect does at startup; no record is
                        // created until the user sends something.
                        const placeholderId = uuidv4();
                        placeholderConversationIdRef.current = placeholderId;
                        setCurrentConversationId(placeholderId);
                    }

                    // Hydrate the active conversation's body from IDB right away.
                    // Without this, the chat pane shows empty until either the
                    // user clicks the conversation again (forcing loadConversation)
                    // or the periodic sync's finally-block rehydration runs —
                    // a 30-second window of "I see the title selected but the
                    // body is blank" after every switch into a large project.
                    // Single-record IDB read is cheap (~1–5ms) and cross-project
                    // safe: db.getConversation reads only the requested record.
                    // A followed move already has its full record in state;
                    // re-hydrating it would only re-render the open conversation.
                    if (activeId && !follow) {
                        try {
                            const fullConv = typeof db.getConversation === 'function'
                                ? await db.getConversation(activeId)
                                : null;
                            const fcMsgs = fullConv?.messages ?? [];
                            const idbIsShell = !!fullConv && (
                                (fullConv as any)._isShell ||
                                ((fullConv as any)._fullMessageCount && fcMsgs.length < (fullConv as any)._fullMessageCount)
                            );
                            if (fullConv && fcMsgs.length > 0 && !idbIsShell && !isStale()) {
                                React.startTransition(() => {
                                    setConversations(prev => prev.map(c =>
                                        c.id === activeId ? { ...c, messages: fcMsgs, _isShell: false, _fullMessageCount: undefined } : c
                                    ));
                                });
                            }
                        } catch (err) {
                            console.warn('⚠️ PRELOAD: Active conversation hydration failed:', err);
                        }
                    }
                } finally {
                    // Unblock the sidebar tree immediately — the server sync
                    // will continue in the background and refine the data.
                    // Only clear if we're still the current epoch; a stale
                    // preload should not flip the spinner off underneath the
                    // active project's switch.
                    if (!isStale()) {
                        setIsProjectSwitching(false);
                        // The IDB preload is the FIRST list the user can see,
                        // so it ends the loading state even though the server
                        // sync is still running.  A project with local history
                        // therefore never waits on the network to render, and
                        // one with genuinely no history correctly falls through
                        // to the empty message instead of spinning forever.
                        setHasLoadedConversations(true);
                    }
                }
            };
            preloadForSwitch();
        }

        // Migrate conversations without a projectId to the current project
        const migrateUntaggedConversations = async (conversations: Conversation[], projectId: string): Promise<Conversation[]> => {
            const untagged = conversations.filter(c => !c.projectId && c.isActive !== false);
            if (untagged.length === 0) return conversations;

            console.log(`🔄 MIGRATION: Tagging ${untagged.length} conversations with project ${projectId}`);
            const migrated = conversations.map(c => {
                if (!c.projectId && c.isActive !== false) {
                    return { ...c, projectId, _version: Date.now() };
                }
                return c;
            });

            // Only save the migrated conversations (not shells) to avoid clobbering full data
            const migratedNonShells = migrated.filter(c => !(c as any)._isShell);
            if (migratedNonShells.length > 0) await db.saveConversations(migratedNonShells);
            console.log('✅ MIGRATION: Conversations tagged with projectId');
            return migrated;
        };

        const syncWithServer = async () => {
            // The origin is being served by a different Ziya instance than
            // the one this tab latched (port reuse, or a half-bound tunnel
            // flipping per connection).  Nothing this loop could do with a
            // mixed list is safe: a shrunken list would run the deletion
            // pass, a foreign list would be pushed.  Writes are already
            // refused by the fetch latch; stop the reads here too.
            if (isInstanceHalted()) {
                console.warn('📡 SERVER_SYNC: skipped — server instance changed underneath this tab');
                return;
            }
            // Recompute switch-vs-poll PER INVOCATION.  The effect-body
            // \`isActualProjectSwitch\` is captured once at effect-mount and
            // reused by setInterval — so after a genuine project switch,
            // every 30s tick would still see it as true and re-run the
            // reselection block below, restoring the per-project saved
            // conversation over a just-created one (the "switches back to
            // the last conversation every 30s" bug).  serverSyncedForProject
            // is set to projectId by the first sync (below), so the immediate
            // call sees a switch and all interval ticks correctly see a poll.
            const thisIsSwitch = serverSyncedForProject.current !== null
                && serverSyncedForProject.current !== projectId;
            // Re-entrancy guard for periodic polling.  An actual project
            // switch always proceeds (the epoch counter handles staleness
            // at write sites); periodic ticks bail when a previous tick
            // is still in flight.  This eliminates the multi-sync race
            // that drops just-created conversations during long hydration
            // cycles on large projects.
            if (!thisIsSwitch && periodicSyncInFlightRef.current) {
                console.debug('📡 SERVER_SYNC: skipping periodic tick — previous sync still in flight');
                return;
            }
            const isPeriodicTick = !thisIsSwitch;
            if (isPeriodicTick) periodicSyncInFlightRef.current = true;
            // No "drop if another sync in flight" guard here: a project switch
            // mid-sync used to wait up to 30s for the next interval tick.  We
            // now let concurrent syncs run and use the epoch check to discard
            // stale results at every commit site.  setIsProjectSwitching(false)
            // still runs unconditionally in the finally so the UI unblocks.
            try {
                // Skip sync entirely when server is known to be unreachable.
                if (!isServerReachable) {
                    return;
                }
                // Conversations THIS TAB is streaming pass through the sync
                // untouched.  Its own state is authoritative for them; a
                // server or IndexedDB copy merged in mid-turn would race with
                // addMessageToConversation / queueSave and clobber the turn.
                // Every other conversation is synced as usual.  The whole
                // cycle used to be skipped while any local stream ran, so a
                // tab that always had one (spawned children, several turns in
                // flight) never synced: one had not read the conversation
                // list for 23 hours.  Streams owned by another tab (learned
                // via BroadcastChannel) are not protected: we hold no
                // in-flight writes for them.
                const localStreaming = Array.from(streamingConversationsRef.current)
                    .filter(id => !remoteStreamingIdsRef.current.has(id));
                const syncProtectedIds = new Set<string>(localStreaming);
                if (localStreaming.length > 0) {
                    console.debug(`📡 SERVER_SYNC: ${localStreaming.length} local conversation(s) streaming — left untouched by this sync`);
                }
                // Skip polling when tab is not visible
                if (document.hidden) {
                    return;
                }

                try {
                    // 1. Fetch from server
                    // Use summaries (no messages) for polling — only fetch full data on version mismatch
                    const tFetch = performance.now();
                    const serverChats = await syncApi.listChats(projectId, false);
                    console.log(`⏱️ SYNC[${projectId.substring(0, 8)}]: listChats(${serverChats.length}) took ${(performance.now() - tFetch).toFixed(0)}ms`);

                    // 2. Load current IndexedDB state
                    let allConversations: Conversation[];
                    const tShells = performance.now();
                    try {
                        // Use shells (metadata only) for sync — we only need versions/ids
                        // Loading full message arrays for all 695 conversations causes OOM
                        allConversations = await db.getConversationShells();
                    } catch (dbErr) {
                        console.warn('📡 SERVER_SYNC: IndexedDB unavailable, using server as sole source:', dbErr);
                        allConversations = [];
                    }
                    console.log(`⏱️ SYNC[${projectId.substring(0, 8)}]: getConversationShells(${allConversations.length}) took ${(performance.now() - tShells).toFixed(0)}ms`);

                    // A sync that was still waiting on the two reads above
                    // when the user left this project stops here.  Recording
                    // it below would overwrite the record the current
                    // project's sync made, and every later poll would then be
                    // treated as a project switch until it corrected it.
                    if (isStale()) return;

                    // 2a. Migrate untagged conversations (only on first sync)
                    if (serverSyncedForProject.current !== projectId) {
                        allConversations = await migrateUntaggedConversations(allConversations, projectId);
                    }
                    serverSyncedForProject.current = projectId;

                    // Effective-global resolution needs the FULL folder set
                    // from IndexedDB.  The folders React state is emptied by
                    // the PROJECT_CLEAR layout effect before this effect runs,
                    // so a conversation that is global only by folder
                    // inheritance would be filtered out of the very project
                    // switch that is supposed to carry it along.
                    let idbFolders: ConversationFolder[];
                    try {
                        idbFolders = await db.getFolders();
                    } catch {
                        idbFolders = [];
                    }

                    const localProjectConvs = allConversations.filter((c: any) => c.projectId === projectId || conversationIsEffectivelyGlobal(c, idbFolders));

                    // 2b. Detect conversations that need full fetch:
                    //     - Server-only (new from another instance)
                    //     - Server version newer than local (updated from another instance)
                    const localMap = new Map(localProjectConvs.map((c: any) => [c.id, c]));
                    const needFullFetch: string[] = [];

                    // The conversation the user is actively viewing/editing is
                    // authoritative in React state.  Full-fetching it from the
                    // server during periodic polling overwrites IDB with stale
                    // data, creating a window where a crash loses unsaved messages.
                    // Only skip during polling — initial project switches
                    // (thisIsSwitch) need to fetch everything.
                    const activeConvId = thisIsSwitch ? null : currentConversationRef.current;

                    for (const sc of serverChats) {
                        // Streaming here: never pulled mid-turn.
                        if (syncProtectedIds.has(sc.id)) continue;
                        const local = localMap.get(sc.id);
                        // Fetch-decision core extracted to utils/syncMerge.ts
                        // (pure + unit-testable).  Behavior unchanged: see
                        // shouldFetchFull for the version/count comparison
                        // rules and their rationale comments.
                        if (syncMerge.shouldFetchFull(sc as any, local as any, {
                            isActiveConv: sc.id === activeConvId,
                            alreadyFetchedThisSession: recentlyFetchedFullIds.current.has(sc.id),
                        })) {
                            needFullFetch.push(sc.id);
                        }
                    }

                    // DEFERRED HYDRATION: Don't block the project-switch commit on
                    // full-fetches.  Build mergedMap from local + summary data now
                    // (marking server-only entries as shells), commit immediately
                    // so the sidebar populates within ~1s, then hydrate in the
                    // background as fetches complete.  needFullFetch IDs are
                    // recorded in pendingHydration; the actual fetches kick off
                    // after the first commit lands.
                    const pendingHydration = needFullFetch.slice();
                    // Server-side empty-shell IDs we'll DELETE after the commit.
                    // These are stale "New Conversation" entries the server still
                    // has on disk that no client wants — they accumulate when an
                    // empty chat is created and never receives a message before
                    // the user navigates away.  We only delete entries older than
                    // STALE_SHELL_AGE_MS to avoid racing with other tabs that may
                    // have just created a chat.
                    const staleEmptyShellIds: string[] = [];
                    const STALE_SHELL_AGE_MS = 60 * 60 * 1000;  // 1 hour
                    const STALE_SHELL_DELETE_CAP = 25;           // per sync cycle

                    // 3. Three-way merge: use _version to determine winner, keep all unique
                    const mergedMap = new Map<string, any>();
                    // Start with local conversations
                    localProjectConvs.forEach((conv: any) => {
                        mergedMap.set(conv.id, conv);
                    });

                    // Merge server conversations
                    // Merge-decision core extracted to utils/syncMerge.ts
                    // (pure + unit-testable).  See
                    // mergeServerChat for the empty-shell /
                    // shell-placeholder / summary-overlay rules and their
                    // rationale comments.  Orchestration policies stay
                    // here: the per-cycle GC staging cap and the tab-scoped
                    // attempted-id dedup (both involve refs/limits that
                    // belong to this sync cycle, not the decision).
                    serverChats.forEach((sc: any) => {
                        // Streaming here: the server's summary is not merged
                        // over it (step 6 puts the live object back).
                        if (syncProtectedIds.has(sc.id)) return;
                        const decision = syncMerge.mergeServerChat(
                            sc,
                            mergedMap.get(sc.id),
                            {
                                projectId,
                                isActiveConv: sc.id === currentConversationRef.current,
                                now: Date.now(),
                                staleShellAgeMs: STALE_SHELL_AGE_MS,
                            }
                        );
                        if (decision.action === 'skip-empty-shell') {
                            console.debug(`📡 SERVER_SYNC: skipping empty-shell ${sc.id?.substring(0, 8)} title="${sc.title}"`);
                            if (decision.staleDeleteEligible
                                && !serverGcAttemptedIds.current.has(sc.id)
                                && staleEmptyShellIds.length < STALE_SHELL_DELETE_CAP) {
                                staleEmptyShellIds.push(sc.id);
                                serverGcAttemptedIds.current.add(sc.id);
                            }
                        } else if (decision.action === 'set') {
                            mergedMap.set(sc.id, decision.record);
                        }
                    });

                    const mergedProjectConvs = Array.from(mergedMap.values());

                    // Record all IDs the server currently knows about.
                    serverChats.forEach((sc: any) => knownServerConversationIds.current.add(sc.id));

                    // Prune to prevent unbounded growth during idle polling.
                    // Keep the most recent IDs (those the server just told us about)
                    // and drop the oldest accumulated entries.
                    if (knownServerConversationIds.current.size > KNOWN_SERVER_IDS_MAX) {
                        const currentServerIds = new Set(serverChats.map((sc: any) => sc.id));
                        knownServerConversationIds.current = currentServerIds;
                        console.debug(`🧹 Pruned knownServerConversationIds: was > ${KNOWN_SERVER_IDS_MAX}, reset to ${currentServerIds.size}`);
                    }

                    // Prune recentlyFetchedFullIds to prevent unbounded growth during idle polling
                    if (recentlyFetchedFullIds.current.size > KNOWN_SERVER_IDS_MAX) {
                        // Delete oldest half instead of clearing entirely to avoid re-fetching everything
                        const ids = Array.from(recentlyFetchedFullIds.current);
                        ids.slice(0, Math.floor(ids.length / 2)).forEach(id => recentlyFetchedFullIds.current.delete(id));
                    }

                    // 3b. Detect locally-present conversations that the server no longer has.
                    // This means another instance deleted them — mark inactive locally.
                    // CRITICAL: Only consider conversations that are old enough to have been
                    // synced. Recently-created or recently-modified conversations may simply
                    // not have reached the server yet (bulk-sync is async/non-blocking).
                    const SYNC_GRACE_PERIOD_MS = 60_000; // 60 seconds
                    const now = Date.now();
                    const serverIdSet = new Set(serverChats.map((sc: any) => sc.id));
                    // An empty server list makes EVERY previously-seen
                    // conversation look deleted at once.  listChats returns []
                    // on a non-2xx, so a single 500 would empty the sidebar
                    // (transient — IDB is untouched — but indistinguishable
                    // from data loss from where the user sits).  Gate the pass
                    // on the list being credible; the per-conversation guards
                    // below are unchanged and still apply.
                    const runDeletionPass = syncMerge.shouldRunDeletionPass(
                        serverChats.length, knownServerConversationIds.current.size);
                    if (!runDeletionPass) {
                        console.warn('📡 SERVER_SYNC: server returned 0 chats but '
                            + `${knownServerConversationIds.current.size} were previously known — `
                            + 'treating the list as unreliable and skipping the deletion pass');
                    }
                    const deletedIds: string[] = [];
                    for (let i = mergedProjectConvs.length - 1; i >= 0; i--) {
                        const conv = mergedProjectConvs[i];
                        if (runDeletionPass && conv.isActive !== false && !serverIdSet.has(conv.id)) {
                            // Never splice the conversation the user is actively
                            // viewing — even if it aged out of the grace period
                            // (e.g. composing a long message for >60s).  Removing
                            // it strands currentConversationId on a ghost id and
                            // forces the RECOVERY effect to switch chats underneath
                            // the user mid-compose.  A genuine cross-instance delete
                            // of the active chat is rare and self-heals on the next
                            // sync once the user navigates away.
                            if (conv.id === currentConversationRef.current) {
                                continue;
                            }
                            // Nor one this tab is streaming.
                            if (syncProtectedIds.has(conv.id)) {
                                continue;
                            }
                            // Honor the grace period documented above: a conversation
                            // touched within the last 60s may simply not have
                            // round-tripped to the server yet (dual-write is debounced
                            // 2s and async; empty "New Conversation" shells are never
                            // pushed at all).  Splicing it here drops it from
                            // mergedResult and trips the RECOVERY effect.
                            const lastTouch = conv.lastAccessedAt || conv._version || 0;
                            if (lastTouch && now - lastTouch < SYNC_GRACE_PERIOD_MS) {
                                continue;
                            }
                            // Only remove if previously seen on server — never remove freshly imported conversations.
                            if (knownServerConversationIds.current.has(conv.id)) {
                                console.log(`📡 SERVER_SYNC: "${conv.title}" (${conv.id.substring(0, 8)}) removed from server — removing locally`);
                                deletedIds.push(conv.id);
                                mergedProjectConvs.splice(i, 1);
                            }
                        }
                    }

                    // 4. Push local-only / newer-local conversations to server (non-blocking)
                    // Phase 1: Identify candidates that need pushing.
                    // mergedProjectConvs are shells (messages stripped), so use
                    // _fullMessageCount for the message-count comparison and
                    // hydrate from IDB before actually sending.
                    const pushCandidateIds = mergedProjectConvs
                        .filter(c => {
                            // Don't push conversations we just marked as deleted
                            if (deletedIds.includes(c.id)) return false;
                            // Don't push inactive (deleted) conversations back to server
                            if (c.isActive === false) return false;
                            // Streaming here: the IDB copy is mid-turn, and the
                            // dual-write carries the turn up when it lands.
                            if (syncProtectedIds.has(c.id)) return false;
                            // A conversation owned by ANOTHER project (a global
                            // one listed here) is not this project's to push:
                            // bulk_sync_chats skips foreign chats by design, so
                            // the server copy never moves, the count rule below
                            // re-fires every cycle, and a same-id shadow here is
                            // read as the server's copy ("local=60 server=0 —
                            // pushing" every 30 s).  The dual-write fast path
                            // groups by projectId and carries its edits to its
                            // own project.
                            const ownerPid = (c as any).projectId;
                            if (ownerPid && ownerPid !== projectId) return false;
                            // Use _fullMessageCount (real IDB count) when available,
                            // since merged entries are shells with stripped messages.
                            const localMsgCount = (c as any)._fullMessageCount
                                || (Array.isArray(c.messages) ? c.messages.length : 0);
                            const sc = serverChats.find(sc => sc.id === c.id);
                            if (!sc) {
                                // Local-only conversation — only push if it has
                                // actual content.  Empty local-only records
                                // (e.g. task-card scratch shells, conversations
                                // created but never used) would otherwise be
                                // flagged every sync cycle, hydrated, found
                                // empty, and warned about indefinitely.
                                return localMsgCount > 0;
                            }
                            // Message-count divergence check.  If local has strictly
                            // more messages than server, push regardless of _version.
                            // Without this, a once-synced conversation whose _version
                            // matched the server can accumulate local messages via
                            // code paths that don't bump _version (or via stale
                            // server state from an earlier shell-push incident), and
                            // the version-only filter will block the correction
                            // indefinitely — producing permanent local/server drift.
                            // The April-2026 Rahul-Patil conversation hit this:
                            // server stuck at 2 messages, local at 46, same _version.
                            // Shell guards above still prevent pushing truncated
                            // shells, so widening here is safe.
                            //
                            // Except when the server is NEWER and shorter: a server
                            // record only shrinks through an explicit rewind/delete,
                            // which bumps its _version, so local's extra messages
                            // were removed there and local is stale.  Pushing would
                            // re-send tombstoned messages, the server would drop
                            // them and bump _version again, and this rule would
                            // re-fire every cycle.  shouldFetchFull's serverShrank
                            // branch pulls the shorter record instead.
                            const serverMsgCount = typeof (sc as any).messageCount === 'number'
                                ? (sc as any).messageCount
                                : Array.isArray((sc as any).messages) ? (sc as any).messages.length : 0;
                            // If server has no _version (old data), compare lastActiveAt instead.
                            const serverVer = (sc as any)._version || sc.lastActiveAt || 0;
                            const localVer = (c as any)._version || c.lastAccessedAt || 0;
                            if (localMsgCount > serverMsgCount) {
                                if (syncMerge.serverShrankPastLocal({ localMsgCount, serverMsgCount, localVer, serverVer })) {
                                    console.log(`📡 SERVER_SYNC: server shrank ${c.id.substring(0, 8)} (local=${localMsgCount} server=${serverMsgCount}, server newer) — not pushing, pull will reconcile`);
                                    return false;
                                }
                                console.log(`📡 SERVER_SYNC: msg-count divergence for ${c.id.substring(0, 8)} (local=${localMsgCount} server=${serverMsgCount}) — pushing`);
                                return true;
                            }
                            // No-op push guard: if both sides are empty there is
                            // nothing meaningful to send.  This commonly fires on
                            // freshly-created delegate chats (DelegateLaunchButton
                            // stamps lastAccessedAt=Date.now() at insert time, which
                            // outruns the server's lastActiveAt; the version-only
                            // check below would then flag every empty delegate chat
                            // for push every sync cycle, hydrate it with 0 messages
                            // and warn).  Server already has the empty record, so a
                            // metadata-only push would just churn _version and
                            // produce another round-trip.
                            if (localMsgCount === 0 && serverMsgCount === 0) {
                                return false;
                            }
                            // Only push if local's version is strictly greater than server's.
                            return localVer > serverVer;
                        })
                        .map(c => c.id);

                    // Phase 2: Hydrate candidates from IDB (full message arrays).
                    // Shells must never be sent to the server — they'd overwrite
                    // real data with empty content.  Load full records and guard
                    // against any that come back truncated or missing.
                    if (pushCandidateIds.length > 0) {
                        const fullConvResults = await Promise.allSettled(
                            pushCandidateIds.map(id => db.getConversation(id))
                        );
                        const chatsToSync: any[] = [];
                        fullConvResults.forEach((result, i) => {
                            if (result.status !== 'fulfilled' || !result.value) return;
                            const full = result.value;
                            const fullMsgCount = Array.isArray(full.messages) ? full.messages.length : 0;
                            // Guard: if the hydrated record is itself truncated
                            // (e.g. IDB was corrupted), don't push garbage.
                            if (fullMsgCount === 0) {
                                console.warn(`📡 SERVER_SYNC: Skipping push for ${full.id.substring(0, 8)} — hydrated with 0 messages`);
                                return;
                            }
                            if ((full as any)._isShell) {
                                console.warn(`📡 SERVER_SYNC: Skipping push for ${full.id.substring(0, 8)} — still marked as shell after hydration`);
                                return;
                            }
                            chatsToSync.push(syncApi.conversationToServerChat(full, projectId));
                        });
                        if (chatsToSync.length > 0) {
                            syncApi.bulkSync(projectId, chatsToSync).then(result => {
                                if (result.errors && result.errors.length > 0) {
                                    console.error('📡 SERVER_SYNC: Push partial failure —', result.errors.length, 'errors:', result.errors);
                                }
                                if (result.created > 0 || result.updated > 0) {
                                    console.log(`📡 SERVER_SYNC: Push complete — created=${result.created} updated=${result.updated} skipped=${result.skipped}`);
                                }
                            }).catch(e =>
                                console.error('📡 SERVER_SYNC: Push to server failed:', e)
                            );
                        }
                    }

                    // 5. Update IndexedDB with merged data
                    // Only write if something actually changed to avoid churning IndexedDB on idle polls
                    const localVersionMap = new Map(localProjectConvs.map((l: any) => [l.id, l._version || 0]));
                    const changedConvs = mergedProjectConvs.filter(mc => {
                        if (syncProtectedIds.has(mc.id)) return false;
                        const localVer = localVersionMap.get(mc.id);
                        // New conversation (not in local) or version bumped
                        return localVer === undefined || (mc._version || 0) > localVer;
                    });
                    const conversationsChanged = changedConvs.length > 0;

                    if (conversationsChanged) {
                        // Protect the active conversation's messages in the IDB write.
                        // React state is authoritative for the conversation the user is
                        // actively editing.  Without this, the IDB write (built from
                        // stale IDB + stale server data) regresses the active
                        // conversation's message history, and a subsequent crash loses
                        // all messages that existed only in React state.
                        const liveActiveId = currentConversationRef.current;
                        if (liveActiveId) {
                            const liveConv = conversationsRef.current.find(c => c.id === liveActiveId);
                            const mergedConv = mergedProjectConvs.find(c => c.id === liveActiveId);
                            if (liveConv && mergedConv) {
                                const liveMsgCount = liveConv.messages?.length || 0;
                                const mergedMsgCount = mergedConv.messages?.length || 0;
                                const liveVersionIsNewer = (liveConv._version || 0) > (mergedConv._version || 0);
                                if (liveMsgCount > mergedMsgCount || (liveVersionIsNewer && liveMsgCount > 0)) {
                                    mergedConv.messages = liveConv.messages;
                                    mergedConv._version = Math.max(liveConv._version || 0, mergedConv._version || 0);
                                }
                            }
                        }
                        // Only write current-project conversations — other-project records
                        // already exist in IDB with full message data.  Only write the
                        // conversations that actually changed — writing all 674 every 30s
                        // causes OOM from cloning every message array.
                        const nonShells = changedConvs.filter(c => !(c as any)._isShell);
                        if (nonShells.length > 0) {
                            // Bail before touching IDB if the user has already
                            // moved on — a stale write for a different project
                            // would persist its own merged-but-now-irrelevant
                            // state onto disk and confuse the next session.
                            if (isStale()) return;
                            const tWrite = performance.now();
                            try {
                                await db.saveConversations(nonShells);
                                console.log(`⏱️ SYNC[${projectId.substring(0, 8)}]: saveConversations=${(performance.now() - tWrite).toFixed(0)}ms (${nonShells.length} records)`);
                            } catch (saveErr) {
                                // IDB may be permanently unavailable (e.g. corrupt backing store).
                                // Log and continue so the state update below still runs.
                                console.warn('📡 SERVER_SYNC: IDB write failed (non-fatal):', saveErr);
                            }
                        }
                    }

                    // 6. Update React state — only if something actually changed
                    // Wrap in startTransition so this potentially large state
                    // update (hundreds of conversations) doesn't block user
                    // interaction or paint frames during project switches.
                    // PERF: Build a lookup map from prev to preserve object
                    // references for unchanged conversations (avoids re-render cascade).
                    // PERF: Compute the merged result outside setConversations and
                    // call it with a plain value.  Functional updaters capture
                    // mergedProjectConvs/serverIdSet in their closure; those closures
                    // get retained by React's pending Update queue when the reducer
                    // bails out, leaking ~2MB per 30s sync cycle on long histories.
                    let mergedResult: Conversation[] | null = null;
                    try {
                        const prev = conversationsRef.current;
                        const prevMap = new Map<string, Conversation>(prev.map(c => [c.id, c] as [string, Conversation]));
                        // Don't let a stale sync cycle resurrect a conversation that
                        // was deleted in this tab between when this sync started and now.
                        const prevIds = new Set(prev.map((p: any) => p.id));
                        const mergedIds = new Set(mergedProjectConvs.map((mc: any) => mc.id));
                        // The conversation the user is actively viewing must never be
                        // dropped from state by a sync.  Capture once for the filter.
                        const activeConvId = currentConversationRef.current;
                        let safeConvs: any[] = mergedProjectConvs.filter((mc: any) =>
                            mc.id === activeConvId ||
                            prevIds.has(mc.id) ||
                            serverIdSet.has(mc.id) ||
                            // Preserve IDB-resident conversations that belong to this project
                            // but have never been pushed to the server (e.g. empty new chats).
                            // Without this third condition, once they fall out of React state
                            // they can never re-enter — safeConvs drops them and the
                            // preservation loop skips them because mergedIds already has them.
                            (mc.isActive !== false &&
                                mc.projectId === projectId &&
                                !knownServerConversationIds.current.has(mc.id))
                        );

                        // Preserve in-memory-only conversations that haven't been
                        // persisted to IDB yet and aren't on the server — e.g. a
                        // just-forked conversation whose background db.saveConversation
                        // hasn't completed before this sync cycle loaded IDB shells.
                        // Without this, the next sync after a fork drops the fork
                        // from React state.
                        // Guard: only keep active, in-this-project entries, and skip
                        // any id the server previously knew about (those are real
                        // deletions handled by the block above).
                        //
                        // Also cap by lastAccessedAt: prev-only entries by construction
                        // come from code paths that haven't yet round-tripped IDB.  In
                        // practice that means the entry was created/touched very
                        // recently.  An old prev-only entry is an anomaly (e.g.
                        // knownServerConversationIds was pruned above 5000 entries
                        // between a sibling-tab delete and now) and resurrecting it
                        // would fight the delete.  The 5-minute window is much larger
                        // than any legitimate IDB write latency and comfortably covers
                        // the 2s dual-write debounce + sync cycle.
                        const PRESERVATION_MAX_AGE_MS = 5 * 60 * 1000;
                        const nowTs = Date.now();
                        for (const p of prev) {
                            if (mergedIds.has((p as any).id)) continue;
                            if ((p as any).isActive === false) continue;
                            if (knownServerConversationIds.current.has((p as any).id)) continue;
                            const pid = (p as any).projectId;
                            if (pid && pid !== projectId && !(p as any).isGlobal) continue;
                            // Ephemerals are prev-only BY DESIGN, permanently: they
                            // are never written to IDB and never pushed to the
                            // server, so this loop is the ONLY thing keeping them
                            // in state.  The age cap below assumes a prev-only
                            // entry is a race IDB will shortly resolve, which is
                            // exactly wrong for an ephemeral: an idle one silently
                            // vanished on the first sync 5 minutes after its last
                            // touch, while the focused one survived via the
                            // active-conversation rescue below.  That asymmetry is
                            // why the loss looked intermittent rather than total.
                            if ((p as any).isEphemeral) {
                                safeConvs.push(p);
                                continue;
                            }
                            const lastActivity = (p as any).lastAccessedAt || (p as any)._version || 0;
                            if (lastActivity === 0 || nowTs - lastActivity > PRESERVATION_MAX_AGE_MS) continue;
                            safeConvs.push(p);
                        }

                        // Conversations this tab is streaming: the object in
                        // state, not the shell built above.
                        safeConvs = syncMerge.keepLiveConversations(
                            safeConvs, prev as any[], syncProtectedIds,
                            (p: any) => !p.projectId || p.projectId === projectId
                                || conversationIsEffectivelyGlobal(p, idbFolders));

                        // Preserve in-memory messages that were lazy-loaded during
                        // this session but not yet persisted to IDB.
                        for (const mc of safeConvs) {
                            // Already the state object; nothing to restore.
                            if (syncProtectedIds.has(mc.id)) continue;
                            // For shell records, messages are stripped to
                            // first+last (≤2) — compare against the real
                            // on-disk count instead.  Comparing the stripped
                            // count let ANY hydrated React copy (however
                            // stale) out-count the shell and pin itself,
                            // clearing the shell marker and adopting the
                            // fresh _version — permanently masking updates
                            // written to shared IDB by a sibling tab.
                            const mcMsgCount = (mc as any)._isShell
                                ? ((mc as any)._fullMessageCount ?? (mc.messages?.length || 0))
                                : (mc.messages?.length || 0);
                            const inMemory = prevMap.get(mc.id);
                            const inMemoryCount = inMemory?.messages?.length || 0;
                            const isActive = mc.id === currentConversationRef.current;
                            const inMemoryIsNewer = (inMemory?._version || 0) > (mc._version || 0);
                            // A shell in state holds two blank messages, not a
                            // body: adopting them and clearing the marker made a
                            // record every !_isShell write filter lets through.
                            if (inMemory && !(inMemory as any)._isShell && (inMemoryCount > mcMsgCount
                                || (isActive && inMemoryCount > 0 && inMemoryCount >= mcMsgCount)
                                || (inMemoryIsNewer && inMemoryCount > 0))) {
                                mc.messages = inMemory.messages;
                                // We just restored REAL messages from React state.
                                // mc came from db.getConversationShells() and carries
                                // _isShell: true. Leaving the shell marker on means
                                // the FAST_PATH dual-write filter (!c._isShell) will
                                // drop every subsequent push, silently stranding all
                                // local edits on this browser.  Clear shell flags
                                // since we now have full data.
                                delete (mc as any)._isShell;
                                delete (mc as any)._fullMessageCount;
                                if (inMemoryIsNewer) mc._version = inMemory._version;
                            }
                            // Preserve locally-mutated fields when the in-memory
                            // _version is newer than what the server returned.
                            // A higher local _version means we made a change that
                            // hasn't round-tripped through the server yet (e.g.
                            // a drag-drop folder move whose 2s debounced push is
                            // still in flight, a rename, or a global toggle).
                            // Without this, the next sync tick overwrites those
                            // fields with the stale server values and the change
                            // visibly reverts a few seconds after the user acts.
                            if (inMemory && inMemoryIsNewer) {
                                mc.folderId = inMemory.folderId;
                                mc.isGlobal = inMemory.isGlobal;
                                // Title preservation must NOT downgrade a real
                                // (auto- or user-set) merged title back to a
                                // placeholder.  addMessageToConversation bumps
                                // _version on every append while the in-memory
                                // title may still be the "New Conversation"
                                // placeholder, so inMemoryIsNewer alone would
                                // clobber a title the sync just resolved.  Only
                                // adopt the in-memory title when it is itself a
                                // meaningful value (a genuine in-flight rename).
                                if (inMemory.title && !PLACEHOLDER_TITLES.has(inMemory.title)) {
                                    mc.title = inMemory.title;
                                }
                            }
                            // Preserve user-read state across syncs.
                            // hasUnreadResponse is cleared on conversation view
                            // without a _version bump (loadConversation avoids
                            // the 35s-freeze cost of touching every record),
                            // so version-based merging can't keep it cleared
                            // when a full fetch returns the stale value.
                            // Guard on message count so a genuinely-new unread
                            // signal from a sibling tab isn't suppressed.
                            if (inMemory && inMemory.hasUnreadResponse === false
                                && mc.hasUnreadResponse
                                && mcMsgCount <= inMemoryCount) {
                                mc.hasUnreadResponse = false;
                            }
                        }

                        // PERF: Reuse prev object references for conversations whose
                        // _version and message count haven't changed.  This prevents
                        // downstream useMemo/useEffect from detecting spurious changes.
                        // Bodies that stay loaded: on screen, streaming here
                        // or in another tab, and the most recently touched.
                        const pinnedBodies = new Set<string>(syncProtectedIds);
                        streamingConversationsRef.current.forEach(id => pinnedBodies.add(id));
                        if (activeConvId) pinnedBodies.add(activeConvId);
                        const keepBodies = syncMerge.bodiesToKeep(prev as any[], pinnedBodies);
                        let anyReferenceChanged = prev.length !== safeConvs.length;
                        const result = safeConvs.map((mc: any) => {
                            const existing = prevMap.get(mc.id);
                            if (syncMerge.canReusePrevConversation(mc, existing)) {
                                // Any other body IndexedDB holds in full goes
                                // back to the shell just read from it.
                                if (keepBodies.has(mc.id) || !syncMerge.canReleaseBody(mc, existing)) {
                                    return existing;
                                }
                            }
                            anyReferenceChanged = true;
                            return mc;
                        });
                        if (anyReferenceChanged) mergedResult = result;
                    } catch (mergeErr) {
                        console.error('📡 SERVER_SYNC: Merge failed, state unchanged:', mergeErr);
                        mergedResult = null;
                    }

                    if (mergedResult !== null) {
                        // The headline guard for the stale-sync clobber bug:
                        // mergedResult was built from `projectId` captured in
                        // closure.  If the user has since switched away,
                        // committing it now would replace the new project's
                        // sidebar with the old project's conversations — the
                        // exact "wrong project's chats visible" symptom.
                        if (isStale()) return;
                        logSwitchTotal(`server-sync commit (${mergedResult.length} conversations)`);
                        const localCount = mergedResult.filter((c: any) => c.projectId === projectId && !c.isGlobal).length;
                        const globalCount = mergedResult.filter((c: any) => c.isGlobal).length;
                        const otherCount = mergedResult.length - localCount - globalCount;
                        console.log(`📡 SERVER_SYNC: commit breakdown for ${projectId.substring(0, 8)}: ${localCount} local, ${globalCount} global, ${otherCount} other`);
                        // Folder snapshot for effective-global resolution in the
                        // late-preservation filter below. A conversation that is
                        // global-by-inheritance (own isGlobal:false, inside a global
                        // folder) must not be dropped by sync — same class of bug as
                        // the startup filter previously had (raw isGlobal vs effective).
                        const syncFolders = await db.getFolders();
                        React.startTransition(() => {
                            setConversations(prev => {
                                // A conversation this tab is streaming, or was
                                // when this sync began, keeps the object state
                                // holds NOW: the turn may have added messages
                                // since mergedResult was built.
                                const liveIds = new Set<string>(syncProtectedIds);
                                streamingConversationsRef.current.forEach(id => {
                                    if (!remoteStreamingIdsRef.current.has(id)) liveIds.add(id);
                                });
                                const merged = syncMerge.keepLiveConversations(
                                    mergedResult!, prev, liveIds,
                                    (p: any) => !p.projectId || p.projectId === projectId
                                        || conversationIsEffectivelyGlobal(p, syncFolders));
                                // Late preservation: catch in-memory conversations created
                                // between when this sync built its merged data (against a
                                // possibly-stale conversationsRef.current snapshot) and now.
                                // Without this, a brand-new conversation created via
                                // startNewChat is briefly dropped on the next sync commit
                                // when its IDB write hadn't landed before the sync read
                                // local shells AND the sync's prev-only preservation read
                                // ran before React committed startNewChat's setConversations.
                                const mergedIdSet = new Set(merged.map((c: any) => c.id));
                                const PRESERVATION_MAX_AGE_MS = 5 * 60 * 1000;
                                const nowTs = Date.now();
                                const missed = prev.filter((p: any) =>
                                    !mergedIdSet.has(p.id)
                                    && p.isActive !== false
                                    && (!p.projectId || p.projectId === projectId || conversationIsEffectivelyGlobal(p, syncFolders))
                                    && !knownServerConversationIds.current.has(p.id)
                                    // Same permanent-prev-only exemption as the main
                                    // preservation loop above: an ephemeral has no IDB
                                    // or server copy to age toward, so the staleness
                                    // cap can only ever delete it.
                                    && (p.isEphemeral
                                        || (nowTs - (p.lastAccessedAt || p._version || 0)) < PRESERVATION_MAX_AGE_MS)
                                );
                                // Active-conversation safety net: if the user's currently
                                // viewed conversation is in prev but didn't make it into
                                // mergedResult, rescue it unconditionally — bypassing the
                                // knownServerConversationIds and age guards above.  The
                                // active conversation is the one the user is interacting
                                // with right now; dropping it from state strands
                                // currentConversationId pointing at a ghost id and forces
                                // the recovery effect to switch the user to a different
                                // chat (the symptom: typed text and the new-chat banner
                                // vanish ~30s after creation).  We log enough state to
                                // diagnose the underlying drop cause when this fires.
                                const activeId = currentConversationRef.current;
                                if (activeId && !mergedIdSet.has(activeId)) {
                                    const fromPrev = prev.find((p: any) => p.id === activeId);
                                    if (fromPrev && !missed.some((m: any) => m.id === activeId)) {
                                        console.warn(
                                            `🛟 ACTIVE_CONV_RESCUE: ${activeId.substring(0, 8)} `
                                            + `dropped by sync — restoring. `
                                            + `inPrev=true, inServerIds=${knownServerConversationIds.current.has(activeId)}, `
                                            + `lastAccessedAt=${(fromPrev as any).lastAccessedAt}, `
                                            + `isActive=${(fromPrev as any).isActive}, `
                                            + `projectId=${(fromPrev as any).projectId}`
                                        );
                                        missed.push(fromPrev);
                                    }
                                }
                                if (missed.length === 0) return merged;
                                console.debug(`📡 SERVER_SYNC: late preservation rescued ${missed.length} prev-only conversation(s)`);
                                return [...merged, ...missed];
                            });
                        });
                    }

                    // DEFERRED HYDRATION: now that the sidebar is rendered, fetch
                    // full message bodies for shell entries in the background and
                    // fold each one in as it lands.  Each fetch is independent —
                    // a slow chat (cross-project getChat fallback) doesn't block
                    // the rest from arriving.  recentlyFetchedFullIds is updated
                    // for both success and "server returns 0 messages" outcomes,
                    // so we never retry IDs that fundamentally have no body.
                    // Network errors leave the entry unmarked for next-cycle retry.
                    //
                    // Filter against mergedMap: IDs skipped during the merge
                    // (empty-shell "New Conversation" stubs) won't be in the
                    // merged set, so hydrating them is pointless and burns
                    // server time.  Without this filter they retried forever
                    // because each retry returned 0 messages → nFailed++ →
                    // never added to recentlyFetchedFullIds → next sync
                    // re-fetches.
                    const eligibleHydration = pendingHydration.filter(id => mergedMap.has(id));
                    // Cap eager hydration.  On a cold project switch every server
                    // chat needs a full fetch, so a project with ~1000 chats pulled
                    // ~200MB across 22 parallel bulk-gets.  The chat routes are
                    // sync `def`, so serializing that volume is GIL-bound work that
                    // starves the event loop: index latency measured 6ms idle ->
                    // 1.1s with one tab -> ~8.4s with three.  Bodies aren't needed
                    // here (the sidebar renders shells, and search is server-side
                    // via /chats/search); anything left a shell hydrates on open.
                    const EAGER_HYDRATION_CAP = 25;
                    // Cap/ordering/active-exemption rules extracted to
                    // syncMerge.selectHydrationTargets so they are unit-testable.
                    const hydrationSelection = syncMerge.selectHydrationTargets(
                        eligibleHydration,
                        EAGER_HYDRATION_CAP,
                        currentConversationRef.current,
                        (id) => (mergedMap.get(id) as any)?.lastAccessedAt || 0,
                    );
                    const hydrationTargets = hydrationSelection.targets;
                    if (hydrationSelection.deferred.length > 0) {
                        // Mark the deferred IDs as fetched-this-session.  Shells are
                        // filtered out of the IDB write (see the !_isShell filters), so
                        // on the next poll localMap has no entry and shouldFetchFull's
                        // `if (!local)` branch would re-queue them every 30s -- and
                        // because the ordering key (lastAccessedAt) doesn't change, it
                        // would re-request the same 25 forever while the rest never
                        // hydrate.  Marking them keeps the deferral stable; they
                        // hydrate on open (the _isShell paths in selectConversation)
                        // -- except the ACTIVE conversation, force-included above
                        // precisely because "on open" never comes for the chat that
                        // is already open.
                        for (const id of hydrationSelection.deferred) {
                            recentlyFetchedFullIds.current.add(id);
                        }
                        console.log(`⏱️ SYNC[${projectId.substring(0, 8)}]: deferring ${eligibleHydration.length - hydrationTargets.length} of ${eligibleHydration.length} shells to on-open hydration`);
                    }
                    if (hydrationTargets.length > 0) {
                        const tHydrateStart = performance.now();
                        // Use the bulk endpoint to avoid the lock-contention storm
                        // that made 56 parallel /chats/{id} requests take 23s.
                        // Chunk at 50 to stay under the server's 200-id limit
                        // and keep payloads reasonable for proxies / browsers.
                        const BULK_CHUNK = 50;
                        const chunks: string[][] = [];
                        for (let i = 0; i < hydrationTargets.length; i += BULK_CHUNK) {
                            chunks.push(hydrationTargets.slice(i, i + BULK_CHUNK));
                        }
                        console.log(`⏱️ SYNC[${projectId.substring(0, 8)}]: bulk-hydrating ${hydrationTargets.length} shells in ${chunks.length} chunk(s)${pendingHydration.length !== hydrationTargets.length ? ` (skipped ${pendingHydration.length - hydrationTargets.length} empty-shells)` : ''}`);
                        let nDone = 0;
                        let nFailed = 0;
                        let nEmpty = 0;
                        // Surface progress for large hydration batches. On a cold
                        // load with hundreds of shells this loop can run for
                        // 10s+ while the sidebar is partially populated; without
                        // any indicator the UI looks frozen. Keyed so repeated
                        // sync cycles update the same toast rather than stacking.
                        const HYDRATION_TOAST_THRESHOLD = 100;
                        const showHydrationToast = hydrationTargets.length >= HYDRATION_TOAST_THRESHOLD;
                        const HYDRATION_TOAST_KEY = 'sync-hydration';
                        if (showHydrationToast) {
                            message.loading({ content: `Loading ${hydrationTargets.length} conversations…`, key: HYDRATION_TOAST_KEY, duration: 0 });
                        }
                        const processBulk = async () => {
                            // Run chunks in parallel — each chunk is one HTTP
                            // request so the lock-contention issue doesn't apply
                            // (server pays decryption setup once per chunk).
                            await Promise.all(chunks.map(async (chunk) => {
                                if (isStale()) return;
                                const result = await syncApi.bulkGetChats(projectId, chunk);
                                if (isStale()) return;
                                if (!result) {
                                    // Whole chunk failed — count all as failed,
                                    // don't mark as fetched so next sync retries.
                                    nFailed += chunk.length;
                                    return;
                                }
                                // Confirmed-missing IDs (server returned them in
                                // the missing list rather than as null/error).
                                for (const id of result.missing) {
                                    recentlyFetchedFullIds.current.add(id);
                                    nEmpty++;
                                }
                                // Apply each returned chat.
                                React.startTransition(() => {
                                    const byId = new Map(result.chats.map(c => [c.id, c]));
                                    setConversations(prev => prev.map(c => {
                                        const full = byId.get(c.id);
                                        if (!full) return c;
                                        // Version check, metadata adoption and the
                                        // message-shrink guard live in
                                        // syncMerge.applyHydratedChat (unit-tested).
                                        const next = syncMerge.applyHydratedChat(c, full, projectId);
                                        if (next !== c && next.messages === c.messages
                                            && next.messages !== (full as any).messages) {
                                            console.warn(`📡 SYNC_GUARD: hydration kept ${c.messages?.length ?? 0} local messages for ${c.id.substring(0, 8)} over the server's ${(full as any).messages?.length ?? 0} (no tombstones explain the shrink)`);
                                        }
                                        return next;
                                    }));
                                });
                                // Mark each returned chat as fetched.
                                for (const c of result.chats) {
                                    recentlyFetchedFullIds.current.add(c.id);
                                    nDone++;
                                }
                            }));
                            console.log(`⏱️ SYNC[${projectId.substring(0, 8)}]: bulk hydration complete in ${(performance.now() - tHydrateStart).toFixed(0)}ms (${nDone} ok, ${nEmpty} empty, ${nFailed} failed)`);
                            if (showHydrationToast) {
                                if (isStale()) {
                                    message.destroy(HYDRATION_TOAST_KEY);
                                } else {
                                    message.success({ content: `Loaded ${nDone} conversations`, key: HYDRATION_TOAST_KEY, duration: 2 });
                                }
                            }
                        };
                        processBulk().catch(err => {
                            console.warn('Bulk hydration failed:', err);
                            if (showHydrationToast) message.destroy(HYDRATION_TOAST_KEY);
                        });
                    }

                    // Server-side garbage collection of stale empty-shell chats.
                    // The merge loop staged staleEmptyShellIds; issue DELETEs in
                    // the background.  Capped at STALE_SHELL_DELETE_CAP per cycle
                    // to avoid storming the server on first sync of a project
                    // with a large backlog of accumulated empties.  Subsequent
                    // cycles will pick up the rest.  Errors are non-fatal: the
                    // chat will be re-skipped next cycle and we'll retry the
                    // delete then.  Stale guard prevents racing with another
                    // tab that just created a conversation.
                    if (staleEmptyShellIds.length > 0) {
                        console.log(`🗑️ SERVER_GC[${projectId.substring(0, 8)}]: deleting ${staleEmptyShellIds.length} stale server-side empty-shells`);
                        staleEmptyShellIds.forEach(id => {
                            syncApi.deleteChat(projectId, id).then(ok => {
                                if (!ok) {
                                    console.debug(`🗑️ SERVER_GC: delete returned non-ok for ${id.substring(0, 8)}`);
                                }
                            }).catch(err => {
                                console.debug(`🗑️ SERVER_GC: delete failed for ${id.substring(0, 8)}:`, err);
                            });
                        });
                    }

                    // 7. Update current conversation if it doesn't exist in merged set
                    // For periodic polls: NEVER change currentConversationId — it's
                    // a per-tab view concern that only changes on explicit user actions.
                    //
                    // For actual project switches: relocate to a conversation that
                    // belongs to the new project.  The old conversation from the
                    // previous project is irrelevant and confusing if left visible.
                    if (thisIsSwitch) {
                        // Stale syncs must not change the active conversation
                        // — that would yank the user from a chat the user
                        // actually clicked into for the current project.
                        if (isStale()) return;
                        const currentId = currentConversationRef.current;
                        // The user clicked a conversation after this switch began
                        // (the list becomes interactive at the IDB preload, well
                        // before the server sync lands). Honour that click
                        // unconditionally — do not re-derive "belongs to project"
                        // from the merged record, whose projectId may be missing
                        // on legacy data or absent if the server did not return it.
                        const userPinned = !!currentId && userSelectedConversationRef.current === currentId;
                        if (userPinned) {
                            console.log(`🔄 PROJECT_SWITCH: Keeping user-selected conversation ${currentId.substring(0, 8)}`);
                        }
                        const currentConv = mergedProjectConvs.find(c => c.id === currentId);
                        // Effective-global: own flag OR inherited from a global
                        // folder.  The raw isGlobal test relocated away from a
                        // conversation that is shared via its parent folder.
                        const belongsToNewProject = currentConv &&
                            (conversationIsEffectivelyGlobal(currentConv, idbFolders)
                                || currentConv.projectId === projectId);

                        // The preload already selected a conversation for this project.
                        // Only override if what's currently selected still doesn't belong
                        // to the new project (can happen if the preload found no shells).
                        if (!userPinned && (!belongsToNewProject || !currentId)) {
                            // Try to restore the saved conversation for this project
                            const savedId = loadProjectConversationId(projectId);
                            const savedExists = savedId && mergedProjectConvs.some(c => c.id === savedId);

                            if (savedExists) {
                                console.log(`🔄 PROJECT_SWITCH: Restoring saved conversation ${savedId} for project ${projectId}`);
                                setCurrentConversationId(savedId!);
                                setTabState('ZIYA_CURRENT_CONVERSATION_ID', savedId!);
                            } else if (mergedProjectConvs.length > 0) {
                                // Fall back to most recently accessed conversation in the new project
                                const mostRecent = mergedProjectConvs.reduce((a, b) =>
                                    (b.lastAccessedAt || 0) > (a.lastAccessedAt || 0) ? b : a
                                );
                                console.log(`🔄 PROJECT_SWITCH: Selecting most recent conversation "${mostRecent.title}" for project ${projectId}`);
                                setCurrentConversationId(mostRecent.id);
                                setTabState('ZIYA_CURRENT_CONVERSATION_ID', mostRecent.id);
                            }
                            // else: no conversations in this project — user will create one
                        }
                    }

                    // 8. Sync folders with server (same merge pattern)
                    try {
                        const serverFolders = await folderSyncApi.listServerFolders(projectId);
                        const localFolders = await db.getFolders();
                        const localProjectFolders = localFolders.filter(
                            f => f.projectId === projectId || folderIsEffectivelyGlobal(f, localFolders)
                        );

                        const folderMap = new Map<string, ConversationFolder>();
                        localProjectFolders.forEach(f => folderMap.set(f.id, f));
                        serverFolders.forEach(sf => {
                            const effectiveProjectId = sf.projectId || projectId;

                            // Skip server folders that were moved to another project.
                            // Check the full (unfiltered) local set — if IndexedDB already
                            // has this folder under a different project, the server copy is stale.
                            const fullLocalEntry = localFolders.find(f => f.id === sf.id);
                            if (fullLocalEntry && fullLocalEntry.projectId && fullLocalEntry.projectId !== projectId && !fullLocalEntry.isGlobal) {
                                return; // stale server entry for a moved folder — skip
                            }
                            const local = folderMap.get(sf.id);
                            if (serverFolderWins(local, sf)) {
                                folderMap.set(sf.id, { ...sf, projectId: effectiveProjectId });
                            }
                        });
                        const allMergedFolders = Array.from(folderMap.values());
                        const mergedFolders = allMergedFolders.filter(f => f.projectId === projectId || folderIsEffectivelyGlobal(f, allMergedFolders));

                        const localOnly = mergedFolders.filter(
                            f => !serverFolders.some(sf => sf.id === f.id)
                        );
                        if (localOnly.length > 0) {
                            folderSyncApi.bulkSyncFolders(projectId, localOnly).catch(e =>
                                console.warn('📡 SERVER_SYNC: Folder push failed:', e)
                            );
                        }

                        // Only write if something actually changed
                        const foldersChanged = mergedFolders.length !== localProjectFolders.length ||
                            mergedFolders.some(mf => {
                                const local = localProjectFolders.find(l => l.id === mf.id);
                                return !local || (mf.updatedAt || 0) > (local.updatedAt || 0);
                            });
                        if (foldersChanged) {
                            if (isStale()) return;
                            await Promise.all(mergedFolders.map(f => db.saveFolder(f)));
                        }

                        // Skip setFolders entirely when state matches — the previous
                        // functional update form enqueued `mergedFolders` in a closure
                        // every sync cycle, which React's hook queue retained even on
                        // bailout.  With a 30s sync that leaked ~100 folder objects per
                        // tick.  Reuse the foldersChanged flag computed just above.
                        if (foldersChanged) {
                            // Same epoch guard as the conversations commit:
                            // stale folder data must not overwrite the new
                            // project's hierarchy.
                            if (isStale()) return;
                            setFolders(mergedFolders);
                        }
                    } catch (e) {
                        console.warn('📡 SERVER_SYNC: Folder sync failed:', e);
                    }

                } catch (syncError) {
                    console.error('📡 SERVER_SYNC: Error syncing with server:', syncError);
                }
            } finally {
                // Re-hydrate the active conversation if it's still a shell after
                // sync.  This catches the race where initializeWithRecovery's
                // lazy-load was clobbered by the sync's setConversations.
                const activeId = currentConversationRef.current;
                // Stale syncs skip rehydration: their `activeId` is the
                // previous project's active conversation; rehydrating it now
                // would push messages into a chat the user can't see anyway.
                if (activeId && !isStale()) {
                    const activeConv = conversationsRef.current.find(c => c.id === activeId);
                    if (activeConv && ((activeConv as any)._isShell || (activeConv.messages?.length || 0) <= 2)) {
                        try {
                            const fullConv = typeof db.getConversation === 'function'
                                ? await db.getConversation(activeId)
                                : null;
                            const fcMsgs = fullConv?.messages ?? [];
                            // A longer copy is not automatically the right one.
                            // An edit-and-resubmit near the top truncates the
                            // active conversation to <= 2 messages ON PURPOSE,
                            // and this finally also runs on the early streaming
                            // return, so a bare length check restored the
                            // removed tail under the new answer.  See
                            // syncMerge.shouldRehydrateActiveFromFuller.
                            const rehydrateCtx = { isStreaming: streamingConversationsRef.current.has(activeId) };
                            // No `return` anywhere in this `finally`.  A return here
                            // skips the statements below it in the same block —
                            // including the cleanup at the bottom, and specifically
                            // `periodicSyncInFlightRef.current = false`, which is
                            // armed before the `try` and cleared ONLY there.  Left
                            // armed, every later 30s tick bails at the in-flight
                            // guard and cross-instance sync silently stops for the
                            // life of the page.  Fold the check into the condition.
                            if (!isStale()
                                && syncMerge.shouldRehydrateActiveFromFuller(activeConv, fullConv, rehydrateCtx)) {
                                React.startTransition(() => {
                                    setConversations(prev => prev.map(c =>
                                        c.id === activeId
                                            ? { ...c, messages: fcMsgs, _isShell: false, _fullMessageCount: undefined }
                                            : c
                                    ));
                                });
                                console.log(`✅ POST_SYNC: Re-hydrated active conversation with ${fcMsgs.length} messages`);
                            }
                            // IDB had nothing usable.  "No local record" is merely
                            // slow for an arbitrary shell but fatal for the active
                            // one: it is the record on screen, and (unlike every
                            // other shell) it is never re-opened, so the on-open
                            // hydration path never runs.  A missing or silently
                            // failed IDB write would otherwise pin the view to a
                            // stale message list for the life of the session.
                            const localMsgCount = activeConv.messages?.length || 0;
                            const idbUnusable = !fullConv || fcMsgs.length <= localMsgCount;
                            const activePid = (activeConv as any).projectId || projectId;
                            // Only ask for a conversation the server has listed.  A new
                            // one whose first push has not landed 404s here on every
                            // tick, and getChat maps the 404 to null anyway.
                            if (idbUnusable && activePid && !isStale() && !rehydrateCtx.isStreaming
                                && knownServerConversationIds.current.has(activeId)) {
                                const srv = await syncApi.getChat(activePid, activeId);
                                const srvMsgs = srv?.messages ?? [];
                                if (!isStale()
                                    && syncMerge.shouldRehydrateActiveFromFuller(activeConv, srv, rehydrateCtx)) {
                                    React.startTransition(() => {
                                        setConversations(prev => prev.map(c =>
                                            c.id === activeId
                                                ? {
                                                    ...c, messages: srvMsgs,
                                                    _isShell: false,
                                                    _fullMessageCount: undefined,
                                                    _version: (srv as any)?._version || Date.now(),
                                                }
                                                : c
                                        ));
                                    });
                                    console.warn('⚠️ POST_SYNC: active conversation had no usable IDB record — '
                                        + 'rehydrated ' + srvMsgs.length + ' messages from server');
                                }
                            }
                        } catch (e) {
                            console.warn('⚠️ POST_SYNC: Active conversation re-hydration failed:', e);
                        }
                    }
                }
                // Always clear the switching spinner.  Even a stale sync
                // exit should release the UI — by the time we get here, a
                // newer epoch has its own setIsProjectSwitching flow.
                setIsProjectSwitching(false);
                // Backstop for the loading affordance: this `finally` runs on
                // success, on sync error, and on early return (unreachable
                // server, hidden tab, streaming in progress), so the sidebar
                // can never be left spinning indefinitely — including the case
                // where IndexedDB is unavailable and the preload above never
                // committed a list.
                setHasLoadedConversations(true);
                if (isPeriodicTick) periodicSyncInFlightRef.current = false;
            }
        };
        syncWithServer();
        syncWithServerRef.current = syncWithServer;

        // Poll every 30 seconds to pick up changes from other browser instances
        const intervalId = setInterval(syncWithServer, 30_000);

        return () => {
            clearInterval(intervalId);
            syncWithServerRef.current = null;
        };
    }, [isInitialized, currentProject?.id, isEphemeralMode]);

    // Release idle conversation bodies while the tab is hidden.  The sync
    // above does this as part of its merge, but returns early in a hidden
    // tab, which then kept every body it had ever loaded.  A visible tab is
    // left to the sync.  IndexedDB is read only when there is something to
    // release, so a tab already at its cap costs one array pass per tick.
    useEffect(() => {
        if (!isInitialized || isEphemeralMode) return;
        const HIDDEN_BODY_RELEASE_MS = 60_000;
        let running = false;
        const pinnedBodies = () => {
            const pinned = new Set<string>(streamingConversationsRef.current);
            if (currentConversationRef.current) pinned.add(currentConversationRef.current);
            return pinned;
        };
        const releaseHiddenBodies = async () => {
            if (!document.hidden || running) return;
            if (syncMerge.idleBodyIds(conversationsRef.current as any[], pinnedBodies()).length === 0) return;
            running = true;
            try {
                const shells = await db.getConversationShells();
                const stored = new Map<string, any>(shells.map(s => [s.id, s]));
                // Decided against the state at commit time, not the snapshot
                // above: a turn may have started or a body grown meanwhile.
                const before = conversationsRef.current;
                if (syncMerge.releaseIdleBodies(before, stored, pinnedBodies()) !== before) {
                    bumpFlightCounter('hiddenBodyRelease');
                }
                setConversations(prev =>
                    syncMerge.releaseIdleBodies(prev, stored, pinnedBodies()) as Conversation[]);
            } catch (e) {
                console.debug('hidden-tab body release failed (non-fatal):', e);
            } finally {
                running = false;
            }
        };
        const intervalId = setInterval(releaseHiddenBodies, HIDDEN_BODY_RELEASE_MS);
        return () => clearInterval(intervalId);
    }, [isInitialized, isEphemeralMode]);

    // Re-sync the moment streaming ends.  syncWithServer bails out while any
    // conversation in this tab is streaming (this tab's state is authoritative
    // mid-turn), so server-derived sidebar signals — the bead count above all,
    // which the MODEL changes mid-turn via bead_create/bead_complete — went
    // stale for up to a full 30s interval after every turn.  Declared after
    // the effect that mirrors streamingConversations into its ref: effects
    // run in declaration order, so by the time this fires the sync's own
    // "still streaming" guard sees size 0.
    useEffect(() => {
        const wasStreaming = prevStreamingCountRef.current > 0;
        prevStreamingCountRef.current = streamingConversations.size;
        if (wasStreaming && streamingConversations.size === 0) {
            syncWithServerRef.current?.()?.catch(err => {
                console.debug('📡 SERVER_SYNC: stream-end sync failed (non-fatal):', err);
            });
        }
    }, [streamingConversations]);

    // GC empty "New Conversation" nodes older than 1 hour
    useEffect(() => {
        if (!isInitialized || isEphemeralMode) return;

        const GC_INTERVAL_MS = 5 * 60 * 1000; // every 5 minutes

        const runGc = () => {
            // Skip GC when tab is hidden to avoid IndexedDB I/O and state updates in background
            if (document.hidden) return;

            const protectedIds = new Set<string>(streamingConversationsRef.current);
            if (currentConversationRef.current) protectedIds.add(currentConversationRef.current);
            const { kept, purgedIds } = gcEmptyConversations(
                conversationsRef.current,
                protectedIds,
            );

            if (purgedIds.length > 0) {
                console.log(`🗑️ GC: removing ${purgedIds.length} empty conversation(s):`, purgedIds);
                setConversations(kept);
                queueSave(kept, { changedIds: purgedIds });
            }
        };

        // Run first GC cycle immediately (catches anything the startup GC
        // missed, e.g. conversations created during the init settle window).
        runGc();
        const intervalId = setInterval(runGc, GC_INTERVAL_MS);
        return () => clearInterval(intervalId);
    }, [isInitialized, isEphemeralMode, queueSave]);

    // Listen for model change events
    useEffect(() => {
        window.addEventListener('modelChanged', handleModelChange as unknown as EventListener);

        return () => {
            window.removeEventListener('modelChanged', handleModelChange as unknown as EventListener);
        };
    }, [handleModelChange]);

    useEffect(() => {
        currentConversationRef.current = currentConversationId;
        folderRef.current = currentFolderId;
    }, [currentConversationId, conversations, currentFolderId]);

    // Timestamp when the active conversation was last SET — read by the
    // RECOVERY effect's 60s grace period.  Keyed on the id alone: this used
    // to live in the ref-mirror effect above, whose deps include
    // \`conversations\`, so every list commit (each sync cycle) refreshed the
    // stamp and a stranded id could sit under a grace that never expired
    // ("RECOVERY_GRACE: ... set 0s ago" logged immediately after a sync
    // commit, with the id absent from the list).
    useEffect(() => {
        if (currentConversationId) {
            (window as any).__ziyaLastConvSetAt = Date.now();
        }
    }, [currentConversationId]);

    // Cross-tab merge.  Reads streamingConversationsRef (not the state
    // value) so the callback identity stays stable — it is a dependency of
    // the BroadcastChannel effect below, and re-running that effect on every
    // streaming transition would tear down and rebuild the channel
    // subscription mid-stream.
    const mergeConversations = useCallback((local: Conversation[], remote: Conversation[]) => {
        const merged = new Map<string, Conversation>();

        // Add all local conversations first
        local.forEach(conv => {
            if (!conv?.id) return; // Skip null/undefined/corrupt entries
            merged.set(conv.id, {
                ...conv,
                title: conv.title || 'Untitled',
                messages: conv.messages || [],
            });
        });

        // Merge remote conversations only if newer
        remote.forEach(remoteConv => {
            if (!remoteConv?.id) return; // Skip null/undefined/corrupt entries
            const localConv = merged.get(remoteConv.id);
            // Version + message-count decision extracted to
            // utils/syncMerge.ts (pure + unit-testable).  The streaming case
            // is the load-bearing part: a metadata mutation in another tab
            // (flag toggle → mutateConversationMeta → _version bump →
            // broadcast) must not bring a message-stale IndexedDB record
            // into live state and drop the in-flight turn.
            const decision = syncMerge.decideCrossTabMerge(
                localConv, remoteConv,
                { isStreaming: streamingConversationsRef.current.has(remoteConv.id) },
            );
            if (decision.action === 'keep-local') return;
            if (decision.action === 'adopt-metadata-only') {
                merged.set(remoteConv.id,
                    syncMerge.adoptMetadataOnly(localConv, remoteConv));
                return;
            }
            // A conversation this tab is not showing and holds no body for
            // is taken as a shell: its body stays in IndexedDB until it is
            // opened here.
            if (syncMerge.adoptCrossTabAsShell(localConv, remoteConv.id, currentConversationRef.current)) {
                const shell = stripToShell(remoteConv);
                if (shell) {
                    merged.set(remoteConv.id, { ...shell, isActive: localConv?.isActive ?? true });
                    return;
                }
            }
            merged.set(remoteConv.id, {
                ...remoteConv,
                // The record was re-read from IndexedDB, so every message in
                // it is a new object with new strings.  Keep the ones this
                // tab already holds wherever they are equal.
                messages: reuseEqualMessages(localConv?.messages, remoteConv.messages),
                isActive: localConv?.isActive ?? true // Preserve active status
            });
        });

        return Array.from(merged.values());
    }, []);

    // Cross-tab sync via BroadcastChannel (replaces localStorage 'storage' event).
    // Same-project tabs see each other's conversation/folder changes.
    // Different-project tabs are on different channels — fully isolated.
    useEffect(() => {
        if (!currentProject?.id) return;
        projectSync.join(currentProject.id);

        // Batch cross-tab streaming updates with requestAnimationFrame.
        // Multiple BroadcastChannel messages can arrive faster than React
        // can re-render; coalescing into one setState per frame avoids
        // creating intermediate Map objects and re-rendering 10+ consumers.
        let pendingChunk: { conversationId: string; content: string; reasoning?: string } | null = null;
        let chunkRafId: number | null = null;

        const handleConversationsChanged = async (msg: any) => {
            if (!isInitialized) return;
            try {
                // Cold path (cross-tab broadcast): fetch fresh folders so
                // folder-inherited globalness resolves correctly — the closure
                // `folders` here is mount-stale (not in this effect's deps).
                const allDbFolders = await db.getFolders();
                // Every sender names the conversations it changed.  Read only
                // those: a full getAll here ran in EVERY other tab on EVERY
                // save.  A message without ids (none today) falls back.
                const ids: string[] = Array.isArray(msg?.ids) ? msg.ids : [];
                const changed = ids.length > 0
                    ? await readConversationsByIds(db, ids)
                    : await db.getConversations();
                const projectConvs = changed
                    .filter(c => c.projectId === currentProject?.id || conversationIsEffectivelyGlobal(c, allDbFolders));
                setConversations(prev => {
                    try { return mergeConversations(prev, projectConvs); }
                    catch (e) { console.error('📡 Cross-tab merge failed:', e); return prev; }
                });
            } catch (err) {
                console.error('📡 Sync: Failed to reload conversations:', err);
            }
        };

        const handleFoldersChanged = async () => {
            if (!isInitialized) return;
            try {
                const allFolders = await db.getFolders();
                const folderMap = new Map<string, ConversationFolder>(allFolders.map(f => [f.id, f] as [string, ConversationFolder]));
                // Merge server folders so TaskPlan folders that haven't
                // been persisted to IndexedDB yet aren't lost, and
                // stale IndexedDB entries get updated with server status.
                try {
                    const serverFolders = await folderSyncApi.listServerFolders(currentProject?.id);
                    let changed = false;
                    for (const sf of serverFolders) {
                        const local = folderMap.get(sf.id);
                        if (serverFolderWins(local, sf)) {
                            folderMap.set(sf.id, { ...sf, projectId: sf.projectId || currentProject?.id });
                            changed = true;
                        }
                    }
                    if (changed) {
                        const merged = Array.from(folderMap.values());
                        Promise.all(merged.map(f => db.saveFolder(f))).catch(
                            e => console.warn('📡 handleFoldersChanged: Failed to persist folders:', e));
                    }
                } catch (e) {
                    // Server unavailable — use IndexedDB only
                }
                const allMergedFolders = Array.from(folderMap.values());
                const projectFolders = allMergedFolders.filter(
                    f => f.projectId === currentProject?.id || folderIsEffectivelyGlobal(f, allMergedFolders)
                );
                setFolders(projectFolders);
            } catch (err) {
                console.error('📡 Sync: Failed to reload folders:', err);
            }
        };

        // A turn this tab drives is not reclassified as a mirror because
        // another tab also claims it (two tabs reattaching at once after a
        // session restore).  Recorded as remote, this tab would stop
        // answering probes and the other tab's streaming-ended would drop
        // its mark mid-turn.
        const ownsStream = (id: string) =>
            streamingConversationsRef.current.has(id) && !remoteStreamingIdsRef.current.has(id);

        const handleStreamingChunk = (msg: any) => {
            const { conversationId, content, reasoning } = msg;
            if (!content && !reasoning) return;
            if (ownsStream(conversationId)) return;

            // Ensure this conversation is marked as streaming in case we missed
            // the initial streaming-state event (e.g., tab opened mid-stream).
            // Set.has is O(1); new Set is created only when actually needed.
            remoteStreamingIdsRef.current.add(conversationId);
            streamingConversationsRef.current = new Set(streamingConversationsRef.current).add(conversationId);
            setStreamingConversations(prev =>
                prev.has(conversationId) ? prev : new Set(prev).add(conversationId));

            // Stash the latest payload; the rAF callback will pick it up.
            // If another message arrives before the frame fires, we overwrite —
            // chatApi sends the full accumulated string, not deltas.
            // Thinking blocks are deliberately NOT relayed across tabs: they
            // are ephemeral per-window session state keyed by a turn id minted
            // in that window's sendPayload, so another tab has no matching
            // marker to resolve them against.
            pendingChunk = { conversationId, content };

            if (chunkRafId === null) {
                chunkRafId = requestAnimationFrame(() => {
                    chunkRafId = null;
                    if (!pendingChunk) return;
                    const { conversationId: cid, content: c } = pendingChunk;
                    pendingChunk = null;
                    // The owner posts its last chunk and then 'streaming-ended',
                    // so the end is usually handled before this frame.  Writing
                    // after the release put the turn's whole text back into
                    // streamedContentMap, where nothing removed it: one copy per
                    // turn this tab mirrored, for the life of the page.
                    if (!remoteStreamingIdsRef.current.has(cid)) return;

                    if (c) {
                        setStreamedContentMap(prev => {
                            if (prev.get(cid) === c) return prev; // no-op: same content
                            const next = new Map(prev);
                            next.set(cid, c);
                            return next;
                        });
                    }
                });
            }
        };

        const handleStreamingState = (msg: any) => {
            const { conversationId, state } = msg;
            if (ownsStream(conversationId)) return;
            updateProcessingState(conversationId, state);
            if (state !== 'idle') {
                remoteStreamingIdsRef.current.add(conversationId);
                streamingConversationsRef.current = new Set(streamingConversationsRef.current).add(conversationId);
                setStreamingConversations(prev => new Set(prev).add(conversationId));
            }
        };

        const handleStreamingEnded = (msg: any) => {
            const id = msg.conversationId;
            // Only a turn this tab is MIRRORING is released here. A turn this
            // tab owns is ended by its own stream reader; honouring another
            // tab's streaming-ended for it dropped the owner's streaming mark
            // mid-turn (no Stop button, needs-response bar on an answered
            // question, content left in streamedContentMap). The release is
            // local-only: re-broadcasting echoed the owner's end-of-turn back
            // to it and ping-ponged between tabs until one of them rendered.
            if (!remoteStreamingIdsRef.current.has(id)) return;
            remoteStreamingIdsRef.current.delete(id);
            removeStreamingConversation(id, { broadcast: false });
        };

        // Answer "who is streaming X?" only when THIS tab owns the turn
        // (streaming it, and not merely mirroring another tab's stream).
        // The one-shot 'streaming-state' at turn start is missed by a tab
        // that opens later; without this reply that tab would reattach to
        // the server relay and render the same turn twice.
        const handleStreamingProbe = (msg: any) => {
            const id = msg.conversationId;
            if (!id) return;
            if (!streamingConversationsRef.current.has(id)) return;
            if (remoteStreamingIdsRef.current.has(id)) return;
            projectSync.post('streaming-state', { conversationId: id, state: 'sending' });
            // The mark alone leaves the asking tab showing a live turn with
            // no text until the next relayed chunk, which during a long tool
            // call may be an hour away.
            const content = streamedContentMapRef.current.get(id);
            if (content) projectSync.post('streaming-chunk', { conversationId: id, content });
        };

        // The tab that owned a mirrored stream is going away.  Release the
        // mark locally (no re-broadcast), then let ChatTurnReattachWatcher
        // decide whether this tab takes the turn over.
        const handleStreamingOrphaned = (msg: any) => {
            const id = msg.conversationId;
            if (!id || !remoteStreamingIdsRef.current.has(id)) return;
            remoteStreamingIdsRef.current.delete(id);
            removeStreamingConversation(id, { broadcast: false });
            window.dispatchEvent(new CustomEvent(CHAT_TURN_ORPHANED_EVENT, { detail: { conversationId: id } }));
        };

        projectSync.on('conversations-changed', handleConversationsChanged);
        projectSync.on('conversation-created', handleConversationsChanged);
        projectSync.on('conversation-deleted', handleConversationsChanged);

        // T28: When another tab detects delegate status changes, update our
        // conversation state directly from the broadcast payload.
        // The polling tab includes { planId, delegates: { did: status } }
        // so receiving tabs can merge without a server/IndexedDB round-trip.
        const handleDelegateStatusChanged = async (msg: any) => {
            if (!isInitialized) return;
            const { planId, delegates } = msg;
            if (!planId || !delegates) return;
            setConversations(prev => prev.map(c => {
                if (!c.delegateMeta || c.delegateMeta.plan_id !== planId) return c;
                const did = c.delegateMeta.delegate_id;
                if (!did || !delegates[did]) return c;
                const newStatus = delegates[did];
                if (c.delegateMeta.status === newStatus) return c;
                return { ...c, delegateMeta: { ...c.delegateMeta, status: newStatus } };
            }));
        };
        projectSync.on('delegate-status-changed', handleDelegateStatusChanged);

        projectSync.on('folders-changed', handleFoldersChanged);
        projectSync.on('streaming-chunk', handleStreamingChunk);
        projectSync.on('streaming-state', handleStreamingState);
        projectSync.on('streaming-ended', handleStreamingEnded);
        projectSync.on('streaming-probe', handleStreamingProbe);
        projectSync.on('streaming-orphaned', handleStreamingOrphaned);

        // Children this tab added whose first turn it may never attach to
        // (a turn shorter than the attach poll).  ChatTurnReattachWatcher
        // publishes each result of its running-turn poll; once a child is
        // neither running on the server nor streaming here, its saved
        // record is fetched and applied.  refreshSettledConversation
        // refuses unless the answer has landed and the local copy is
        // neither newer nor longer, so this cannot regress a conversation.
        const SETTLE_MAX_TRIES = 5;
        const unsettled = new Map<string, { owner: string; tries: number }>();
        let settling = false;
        const settleCreated = async (statuses: Array<{ conversation_id?: string }>) => {
            if (settling || unsettled.size === 0) return;
            settling = true;
            try {
                const active = new Set(statuses.map(s => s?.conversation_id || ''));
                const due = settledCreatedIds(
                    Array.from(unsettled.keys()), active, streamingConversationsRef.current);
                const byOwner = new Map<string, string[]>();
                for (const id of due) {
                    const owner = unsettled.get(id)?.owner;
                    if (owner) byOwner.set(owner, [...(byOwner.get(owner) || []), id]);
                }
                for (const [owner, ids] of Array.from(byOwner.entries())) {
                    const fetched = await syncApi.bulkGetChats(owner, ids);
                    if (!fetched) continue;
                    for (const id of ids) {
                        const entry = unsettled.get(id);
                        if (!entry) continue;   // the effect was torn down meanwhile
                        entry.tries += 1;
                        const full = fetched.chats.find(c => c.id === id);
                        if (full && answerLanded(full)) {
                            unsettled.delete(id);
                            setConversations(prev => refreshSettledConversation(prev, full, owner, {
                                streamingHere: streamingConversationsRef.current.has(id),
                                viewed: currentConversationRef.current === id,
                            }));
                        } else if (entry.tries >= SETTLE_MAX_TRIES) {
                            unsettled.delete(id);
                        }
                    }
                }
            } finally {
                settling = false;
            }
        };
        const onActiveTurns = (e: Event) => {
            const statuses = (e as CustomEvent).detail?.statuses;
            if (!Array.isArray(statuses)) return;
            // Turns this tab watches without attaching: their saved answer
            // is fetched by the settle loop when they leave the poll.
            unattachedServerTurnOwners(statuses, conversationsRef.current,
                id => unsettled.has(id) || streamingConversationsRef.current.has(id),
                currentProjectIdRef.current || '')
                .forEach((owner, id) => { if (owner) unsettled.set(id, { owner, tries: 0 }); });
            settleCreated(statuses).catch(err => console.warn('📡 BACKEND_CREATED: settle failed:', err));
            pullUnknownServerTurns(statuses).catch(err =>
                console.warn('📡 BACKEND_CREATED: unknown-turn pull failed:', err));
        };
        window.addEventListener(ACTIVE_CHAT_TURNS_EVENT, onActiveTurns);

        // Conversations the tool created (chat_spawn, chat_fork) are fetched
        // by id and added here.  The full sync below cannot do it: it
        // returns at once while a conversation in this tab is streaming, and
        // the one that called the tool is.  This only adds conversations the
        // list does not hold, so it is safe mid-stream.
        const pullBackendCreated = async (result: any) => {
            const pid = currentProject?.id;
            if (!isInitialized || !pid) return;
            const known = new Set(conversationsRef.current.map(c => c.id));
            const ids = createdConversationIds(result, known);
            if (ids.length === 0) return;
            const owner = createdConversationsProject(result, pid);
            const fetched = await syncApi.bulkGetChats(owner, ids);
            if (!fetched || fetched.chats.length === 0) return;
            if (currentProjectIdRef.current !== pid) return;
            const records = fetched.chats.map(c => conversationFromServerChat(c, owner));
            setConversations(prev => addMissingConversations(prev, records));
            records.forEach(r => knownServerConversationIds.current.add(r.id));
            startedChildIds(result).filter(id => records.some(r => r.id === id))
                .forEach(id => unsettled.set(id, { owner, tries: 0 }));
            console.log(`📡 BACKEND_CREATED: added ${records.length} conversation(s) to the sidebar`);
            try {
                await db.saveConversations(records);
                projectSync.post('conversations-changed', { ids: records.map(r => r.id) });
            } catch (err) {
                console.warn('📡 BACKEND_CREATED: IndexedDB save failed (non-fatal):', err);
            }
        };

        // A conversation_organize tool changed folders or chat metadata on
        // the server mid-turn (chatApi.ts raises this from tool_display).
        // Folders, newly created conversations, and a rename or move of a
        // conversation already in the list are applied now.  The full sync
        // is requested as well, but while this tab is streaming it is
        // skipped and runs when streaming ends.
        const handleOrganizedFromBackend = (e: Event) => {
            const detail = (e as CustomEvent).detail;
            handleFoldersChanged();
            setConversations(prev => applyOrganizedMetadata(prev, detail?.tool, detail?.result));
            pullBackendCreated(detail?.result).catch(err =>
                console.warn('📡 BACKEND_CREATED: pull failed:', err));
            syncWithServerRef.current?.()?.catch(err =>
                console.warn('📡 SERVER_SYNC: organize-triggered sync failed:', err));
        };

        // A running server-started turn in a conversation this tab does not
        // hold.  pullBackendCreated is one attempt, made only in the tab
        // that streamed the tool result: a fetch that failed or timed out,
        // a second tab, or another browser left the conversation off the
        // list until the full sync, which does not run while anything
        // streams here.  The watcher's poll names every running turn, so
        // each result is checked and the missing conversations fetched.
        const UNKNOWN_TURN_MAX_TRIES = 5;
        const unknownTurnTries = new Map<string, number>();
        let pullingUnknown = false;
        const pullUnknownServerTurns = async (statuses: any[]) => {
            const pid = currentProject?.id;
            if (pullingUnknown || !isInitialized || !pid) return;
            const known = new Set(conversationsRef.current.map(c => c.id));
            const givenUp = new Set<string>();
            unknownTurnTries.forEach((n, id) => { if (n >= UNKNOWN_TURN_MAX_TRIES) givenUp.add(id); });
            const ids = unknownServerTurnIds(statuses, known, givenUp);
            if (ids.length === 0) return;
            pullingUnknown = true;
            try {
                const fetched = await syncApi.bulkGetChats(pid, ids);
                // A failed fetch is retried on the next poll and not counted.
                if (!fetched || currentProjectIdRef.current !== pid) return;
                const mine = fetched.chats.filter(c => listedInProject(c, pid));
                const mineIds = new Set(mine.map(c => c.id));
                const answered = new Set(fetched.chats.map(c => c.id));
                for (const id of ids) {
                    if (mineIds.has(id)) continue;
                    // Another project's: not asked again.  Not found: the
                    // record may not be indexed yet, so a few more tries.
                    unknownTurnTries.set(id, answered.has(id)
                        ? UNKNOWN_TURN_MAX_TRIES
                        : (unknownTurnTries.get(id) || 0) + 1);
                }
                if (mine.length === 0) return;
                const records = mine.map(c => conversationFromServerChat(c, pid));
                setConversations(prev => addMissingConversations(prev, records));
                records.forEach(r => {
                    knownServerConversationIds.current.add(r.id);
                    unsettled.set(r.id, { owner: pid, tries: 0 });
                });
                console.log(`📡 BACKEND_CREATED: added ${records.length} conversation(s) with a running server turn`);
                try {
                    await db.saveConversations(records);
                    projectSync.post('conversations-changed', { ids: records.map(r => r.id) });
                } catch (err) {
                    console.warn('📡 BACKEND_CREATED: IndexedDB save failed (non-fatal):', err);
                }
            } finally {
                pullingUnknown = false;
            }
        };

        window.addEventListener('conversationOrganizedFromBackend', handleOrganizedFromBackend);

        return () => {
            unsettled.clear();
            unknownTurnTries.clear();
            window.removeEventListener(ACTIVE_CHAT_TURNS_EVENT, onActiveTurns);
            // Cancel any pending rAF to prevent setState after unmount
            if (chunkRafId !== null) {
                cancelAnimationFrame(chunkRafId);
                chunkRafId = null;
            }
            pendingChunk = null;
            // Leaving this channel: any stream we learned about from another
            // tab can no longer send us its streaming-ended, so drop it now.
            // Direct state edits, NOT removeStreamingConversation — that path
            // re-broadcasts streaming-ended on the channel we are leaving,
            // which would tell the owning tab its own stream has finished.
            const remote = remoteStreamingIdsRef.current;
            if (remote.size > 0) {
                const dropped = new Set(remote);
                remote.clear();
                setStreamingConversations(prev => {
                    const next = new Set(prev);
                    dropped.forEach(id => next.delete(id));
                    return next.size === prev.size ? prev : next;
                });
                setStreamedContentMap(prev => {
                    const next = new Map(prev);
                    dropped.forEach(id => next.delete(id));
                    return next.size === prev.size ? prev : next;
                });
                setProcessingStates(prev => {
                    const next = new Map(prev);
                    dropped.forEach(id => next.delete(id));
                    return next.size === prev.size ? prev : next;
                });
            }
            projectSync.off('conversations-changed', handleConversationsChanged);
            projectSync.off('conversation-created', handleConversationsChanged);
            projectSync.off('conversation-deleted', handleConversationsChanged);
            projectSync.off('delegate-status-changed', handleDelegateStatusChanged);
            projectSync.off('folders-changed', handleFoldersChanged);
            projectSync.off('streaming-chunk', handleStreamingChunk);
            projectSync.off('streaming-state', handleStreamingState);
            projectSync.off('streaming-ended', handleStreamingEnded);
            projectSync.off('streaming-probe', handleStreamingProbe);
            projectSync.off('streaming-orphaned', handleStreamingOrphaned);
            window.removeEventListener('conversationOrganizedFromBackend', handleOrganizedFromBackend);
        };
    }, [currentProject?.id, isInitialized, mergeConversations, updateProcessingState, removeStreamingConversation]);


    useEffect(() => {
        // Only set a placeholder ID if we're initialized and still don't have one.
        // No conversation record is created; the restore effect replaces the
        // placeholder if a saved conversation turns up in the list later.
        if (!currentConversationId && isInitialized && conversationsRef.current.length === 0) {
            console.log('📝 No conversations loaded, creating initial conversation');
            const placeholderId = uuidv4();
            placeholderConversationIdRef.current = placeholderId;
            setCurrentConversationId(placeholderId);
        }
        // REMOVED: The else-if branch that auto-selected mostRecent whenever
        // conversations.length changed.  This was triggered by sync adding
        // conversations from other windows, causing forced focus switches.
        // The initial conversation is set by initializeWithRecovery or
        // handleProjectSwitch; ongoing selection is user-driven only.
    }, [currentConversationId, isInitialized]);

    // Recovery: if currentConversationId points at a conversation that no
    // longer exists in state (purged by a stale sync, deleted in another
    // tab, or stranded by an empty-shell server cleanup), switch to the
    // most-recently-accessed conversation in the current project rather
    // than letting the user keep typing into a ghost id.  Without this,
    // the next send routes to an orphan and the response lands in a
    // brand-new conversation with no visible history.
    //
    // Guarded against transient states where the conversation is
    // legitimately not in state yet:
    //   - isProjectSwitching: server sync hasn't committed yet
    //   - isLoadingConversation: lazy-load in flight
    //   - streaming: currentMessages must stay stable
    //   - empty list: handled by the effect above
    useEffect(() => {
        if (!isInitialized || !currentConversationId) return;
        if (isProjectSwitching || isLoadingConversation) return;
        if (conversationsRef.current.length === 0) return;
        if (streamingConversationsRef.current.has(currentConversationId)) return;
        if (conversationsRef.current.some(c => c.id === currentConversationId)) return;

        // Grace period: don't switch away from a conversation that was set as
        // active very recently (within 60s).  This covers the race where a
        // sync cycle's setConversations briefly drops a just-created
        // conversation before the ACTIVE_CONV_RESCUE (inside the updater)
        // re-adds it — React.startTransition can defer the commit, and the
        // RECOVERY effect fires on the intermediate state where the
        // conversation is absent.  The 60s window is generous enough to
        // cover any IDB write + server round-trip + sync-cycle timing.
        const convSetAt = (window as any).__ziyaLastConvSetAt;
        if (convSetAt && Date.now() - convSetAt < 60_000) {
            console.debug(`🛡️ RECOVERY_GRACE: Suppressing switch — conversation ${currentConversationId.substring(0, 8)} set ${((Date.now() - convSetAt) / 1000).toFixed(0)}s ago`);
            return;
        }

        // Active conversation has gone missing.  Pick a replacement from
        // the current project (or globals), preferring most-recently-accessed.
        const pid = currentProject?.id;
        const candidates = conversationsRef.current.filter(c =>
            c.isActive !== false &&
            (!pid || c.projectId === pid || conversationIsEffectivelyGlobal(c, folders))
        );
        if (candidates.length === 0) {
            // Nothing to fall back to; the empty-list effect above will
            // create a fresh conversation on the next render.
            return;
        }
        const mostRecent = candidates.reduce((a, b) =>
            (b.lastAccessedAt || 0) > (a.lastAccessedAt || 0) ? b : a
        );
        console.warn(
            `🛟 RECOVERY: currentConversationId ${currentConversationId.substring(0, 8)} ` +
            `not in state — switching to "${mostRecent.title}" (${mostRecent.id.substring(0, 8)})`
        );
        setCurrentConversationId(mostRecent.id);
        try { setTabState('ZIYA_CURRENT_CONVERSATION_ID', mostRecent.id); } catch { /* ignore */ }
    }, [conversations, currentConversationId, isInitialized, isProjectSwitching, isLoadingConversation, currentProject?.id, folders]);

    const setDisplayMode = useCallback((conversationId: string, mode: 'raw' | 'pretty') => {
        setConversations(prev => {
            const updated = prev.map(conv => {
                if (conv.id === conversationId) {
                    return {
                        ...conv,
                        displayMode: mode,
                        _version: Date.now()
                    };
                }
                return conv;
            });
            queueSave(updated, { changedIds: [conversationId] }).catch(console.error);
            return updated;
        });
    }, [queueSave]);

    // Saved per-conversation model pin.  Mirrors setDisplayMode: mutate the
    // record + queueSave so it syncs to the server and survives restarts.
    // model=null clears the saved pref (falls back to folder → project →
    // server default).  The tab-ephemeral layer is handled separately in
    // modelPins.ts; this is the durable layer.
    const setConversationModelPreference = useCallback((conversationId: string, model: string | null) => {
        setConversations(prev => {
            const updated = prev.map(conv => {
                if (conv.id === conversationId) {
                    return {
                        ...conv,
                        modelPreference: model,
                        _version: Date.now(),
                    };
                }
                return conv;
            });
            queueSave(updated, { changedIds: [conversationId] }).catch(console.error);
            return updated;
        });
    }, [queueSave]);

    // Saved per-conversation research selectors (design/research-modes.md).
    // Same shape as setConversationModelPreference: mutate the record and
    // queueSave, so it syncs to the server and a server-started turn reads it.
    const setConversationResearchPreference = useCallback((conversationId: string, preference: Record<string, string> | null) => {
        setConversations(prev => {
            const updated = prev.map(conv => {
                if (conv.id === conversationId) {
                    return {
                        ...conv,
                        researchPreference: preference,
                        _version: Date.now(),
                    };
                }
                return conv;
            });
            queueSave(updated, { changedIds: [conversationId] }).catch(console.error);
            return updated;
        });
    }, [queueSave]);

    const toggleMessageMute = useCallback((conversationId: string, messageIndex: number) => {
        setConversations(prev => {
            const updated = prev.map(conv => {
                if (conv.id === conversationId) {
                    const updatedMessages = [...conv.messages];
                    if (updatedMessages[messageIndex]) {
                        updatedMessages[messageIndex] = {
                            ...updatedMessages[messageIndex],
                            muted: !updatedMessages[messageIndex].muted
                        };
                    }
                    // Stamp _version like every other mutation.  Without it the
                    // mute is a change nobody can tell is newer: the server's
                    // bulk-sync "older push" branch keeps its on-disk (unmuted)
                    // copy of matched messages, and the sync reconcile lets a
                    // fetched copy replace this one on a version tie.  Either
                    // way the muted message silently re-enters the request.
                    return { ...conv, messages: updatedMessages, _version: Date.now() };
                }
                return conv;
            });
            queueSave(updated, { changedIds: [conversationId] }).catch(console.error);

            // Dispatch event to notify token counter of mute state change
            window.dispatchEvent(new CustomEvent('messagesMutedChanged', {
                detail: { conversationId, messageIndex }
            }));
            return updated;
        });

    }, [queueSave]);

    // Delete one message locally AND in IndexedDB.  The server half is the
    // explicit DELETE the caller sends (bulk-sync cannot remove a message).
    // Updating React state alone left IDB holding the deleted message under
    // its old _version, and every path that reads IDB back (sync shells,
    // hydration, cross-tab reload, reopening the chat) restored it.
    const removeMessage = useCallback((conversationId: string, messageIndex: number) => {
        setConversations(prev => {
            const updated = prev.map(conv =>
                conv.id === conversationId
                    ? {
                        ...conv,
                        messages: conv.messages.filter((_, i) => i !== messageIndex),
                        // Lets other tabs adopt the shorter list instead of
                        // treating it as a stale copy (syncMerge).
                        [syncMerge.TOMBSTONE_FIELD]: syncMerge.addTombstones(conv, conv.messages.filter((_, i) => i === messageIndex)),
                        _version: Date.now(),
                    }
                    : conv
            );
            queueSave(updated, { changedIds: [conversationId] }).catch(console.error);
            return updated;
        });
    }, [queueSave]);

    // Rewrite a conversation's message list (resubmit truncation, edit in
    // place, edit-and-resubmit) in React state AND IndexedDB.  The server
    // half is the caller's explicit rewind/PATCH.  Messages dropped by the
    // rewrite are tombstoned locally, as in removeMessage — by id when
    // they have one, by content fingerprint otherwise, so a conversation
    // whose early messages predate id minting can still shrink past the
    // IDB guards instead of having its pre-edit tail restored forever.
    const replaceMessages = useCallback((
        conversationId: string,
        update: (messages: Message[]) => Message[],
        extra?: Partial<Conversation>,
    ) => {
        setConversations(prev => {
            const updated = prev.map(conv => {
                if (conv.id !== conversationId) return conv;
                const next = update(conv.messages);
                const dropped = syncMerge.droppedMessages(conv.messages, next);
                return {
                    ...conv,
                    ...extra,
                    messages: next,
                    [syncMerge.TOMBSTONE_FIELD]: syncMerge.addTombstones(conv, dropped),
                    _version: Date.now(),
                };
            });
            queueSave(updated, { changedIds: [conversationId] }).catch(console.error);
            return updated;
        });
    }, [queueSave]);

    // New functions for session management integration
    const moveChatToGroup = useCallback(async (chatId: string, groupId: string | null) => {
        // TODO: Get project context here when needed
        // For now, just update local state

        // Update locally first
        setConversations(prev => prev.map(conv =>
            conv.id === chatId ? { ...conv, folderId: groupId, _version: Date.now() } : conv
        ));

        // TODO: When Phase 4 is implemented, sync to server
        // For now, just update local state
    }, []);

    const setChatContexts = useCallback(async (
        chatId: string,
        contextIds: string[],
        skillIds: string[],
        additionalFiles: string[],
        additionalPrompt: string | null
    ) => {
        // TODO: Get project context here when needed
        // For now, just log

        // Update chat with new context configuration
        // This will be used when we persist to server in Phase 3
        console.log('Setting chat contexts:', { chatId, contextIds, skillIds, additionalFiles });

        // TODO: When Phase 3 is implemented, persist to server
    }, []);

    const toggleFolderGlobal = useCallback(async (folderId: string) => {
        // Capture the prior folder state so we can roll back if the
        // server rejects the toggle.  Optimistic update first, then
        // server confirm; on failure restore the original.
        const prevState = folders.find(f => f.id === folderId);
        if (!prevState) return;
        const wasGlobal = prevState.isGlobal === true;
        const newIsGlobal = !wasGlobal;
        const ownerProjectId = prevState.projectId || currentProject?.id;
        if (!ownerProjectId) {
            console.warn('toggleFolderGlobal: no owner project id available');
            return;
        }

        // Optimistic local update.
        const optimistic: ConversationFolder = {
            ...prevState,
            isGlobal: newIsGlobal,
            projectId: wasGlobal ? currentProject?.id : prevState.projectId,
            updatedAt: Date.now()
        };
        setFolders(prev => prev.map(f => f.id === folderId ? optimistic : f));

        // Server is authoritative for the isGlobal flag.  Hit the dedicated
        // endpoint with the folder's owner project, not the currently-viewed
        // project (which may differ for globals surfaced from other projects).
        const result = await folderSyncApi.setFolderGlobal(ownerProjectId, folderId, newIsGlobal);
        if (!result) {
            console.error('toggleFolderGlobal: server rejected, rolling back');
            setFolders(prev => prev.map(f => f.id === folderId ? prevState : f));
            message.error('Failed to update global flag — server unavailable');
            return;
        }
        // Persist confirmed state to IDB so it survives reloads.  Use the
        // server's response (authoritative) rather than our optimistic copy.
        await db.saveFolder(result);
        projectSync.post('folders-changed');
        console.log(`📁 Folder "${prevState.name}" is now ${result.isGlobal ? 'global' : 'project-scoped'}`);
    }, [folders, currentProject?.id]);

    // Fork a conversation: create a copy with a new id, select it, and persist.
    // Goes through the same architecture as other mutations (optimistic state
    // update + IDB write + projectSync broadcast + dirty-tracking for server
    // dual-write) so siblings tabs see the fork and the server receives it.
    // Returns the new conversation id on success, or null on failure.
    // On persistence failure, rolls back the optimistic state change and
    // surfaces an error to the user — fork is never silently lost.
    const forkConversation = useCallback(async (conversationId: string): Promise<string | null> => {
        if (conversationId.startsWith('conv-')) {
            conversationId = conversationId.substring(5);
        }

        let source = conversationsRef.current.find(c => c.id === conversationId);
        if (!source) {
            message.error('Cannot fork: conversation not found');
            return null;
        }

        // A turn held for its diffs to be applied has a finished response
        // that is not a stored message until the turn ends.  Taken before
        // the first await: if the hold ends meanwhile, `source` (captured
        // above) still lacks the message and this copy stands in for it.
        const held = heldResponseMessage(conversationId, streamedContentMapRef.current);

        // Resolve the source's FULL message history (local → IDB → server) via
        // the shared hydration helper.  Sidebar rows are shells (bodies
        // stripped), and a never-opened conversation lives only on the server.
        // Unlike the export/info modals — which degrade to an empty view — a
        // fork that persisted empty history would be silent DATA LOSS, so we
        // HARD-FAIL here and abort the fork rather than create a truncated copy.
        {
            const { hydrateConversationMessages } = await import('../utils/conversationHydration');
            const res = await hydrateConversationMessages(conversationId, {
                local: source,
                projectId: source.projectId || currentProject?.id,
            });
            // A source that genuinely has messages must resolve to content.
            // Empty-with-error = server unreachable; empty-without-error for a
            // source the sidebar shows as non-trivial = something is wrong.
            const sourceLooksNonEmpty =
                ((source as any)._fullMessageCount ?? source.messages?.length ?? 0) > 0;
            if (res.messages.length === 0 && sourceLooksNonEmpty) {
                console.error('Fork: failed to hydrate source history', {
                    id: conversationId, source: res.source, error: res.error,
                });
                message.error(
                    res.error
                        ? 'Cannot fork: could not load conversation history from the server. Open the conversation first, then retry.'
                        : 'Cannot fork: conversation history is unavailable.'
                );
                return null;
            }
            source = { ...source, messages: res.messages } as typeof source;
            if (held) {
                source = { ...source, messages: [...source.messages, { ...held, id: uuidv4() }] } as typeof source;
            }
        }

        const newId = uuidv4();
        const forked: Conversation & { _isShell?: boolean; _fullMessageCount?: number; lastActiveAt?: number } = {
            ...source,
            id: newId,
            title: `Fork: ${source.title}`,
            // The spread copies the source's createdAt; the fork is made now.
            createdAt: Date.now(),
            lastAccessedAt: Date.now(),
            // The spread copies the source's lastActiveAt, which the sidebar
            // prefers over lastAccessedAt; a new fork is active now.
            lastActiveAt: Date.now(),
            // branchedFrom + lineageKind='fork' (sidebar nesting, LineageBar)
            // and the shared-root bead lineage (b2).  A fork of a branch must
            // not inherit the branch's seam fields — the helper clears them.
            // See forkLineageFields for the full set of invariants.
            ...forkLineageFields(source as any),
            _version: Date.now(),
            hasUnreadResponse: false,
            isActive: true,
        };
        // Strip transient shell metadata — the fork is a full conversation.
        delete forked._isShell;
        delete forked._fullMessageCount;

        // Optimistic state update + navigation. Don't await anything on the
        // click path — the Dropdown overlay is torn down during streaming
        // re-renders if we yield here.
        setConversations(prev => [...prev, forked]);
        setCurrentConversationId(newId);

        // Persist and broadcast.  Direct db.saveConversation gives us a
        // reliable per-operation success signal; queueSave debounces and
        // swallows its internal errors, which we don't want for a
        // user-initiated action that needs rollback-on-failure semantics.
        try {
            await db.saveConversation(forked);
            dirtyConversationIds.current.add(newId);
            projectSync.post('conversations-changed', { ids: [newId] });
            // Push the fork to the server immediately.  Without this, the
            // fork lives only in IDB until the user types into it (the next
            // FAST_PATH dual-write picks it up).  Until then, other browsers
            // and machines never see it — same class as the message-sync
            // bug, just one level up.  Best-effort: failures don't roll back
            // the local fork.
            if (currentProject?.id) {
                try {
                    const serverChat = syncApi.conversationToServerChat(forked, currentProject.id);
                    await syncApi.bulkSync(currentProject.id, [serverChat]);
                } catch (e) {
                    console.warn('Fork: server push failed (non-fatal — will retry next sync):', e);
                }
            }
            // Leave a forward link on the SOURCE at the fork point, the way
            // a handoff leaves one: a local notice (system + muted, never sent
            // to the model) that opens the fork.  Appended now, so anything
            // the source says afterwards follows it and the point where the
            // fork was taken stays visible.  The fork's copy was taken above,
            // so it does not carry this notice.  Routed through
            // addMessageToConversation (not setConversations) so a shell
            // source is recovered before the append rather than truncated.
            addMessageToConversation({
                id: uuidv4(),
                role: 'system',
                muted: true,
                content: `Forked here into “${forked.title}”.`,
                _timestamp: Date.now(),
                handoffNotice: { kind: 'forked', targetId: newId },
            }, conversationId, true);
            message.success('Conversation forked successfully');
            return newId;
        } catch (err) {
            console.error('Fork: failed to persist forked conversation:', err);
            // Roll back optimistic state so React, IDB, and the server
            // all agree the fork never happened.
            setConversations(prev => prev.filter(c => c.id !== newId));
            setCurrentConversationId(conversationId);
            message.error('Failed to fork conversation — storage unavailable');
            return null;
        }
    }, [setCurrentConversationId, currentProject?.id, addMessageToConversation]);

    const toggleConversationGlobal = useCallback(async (conversationId: string) => {
        // Capture the current state before any mutation so we can roll back
        // on server failure.  The optimistic update gives the user immediate
        // visual feedback; the server call confirms it durably.  If the
        // server rejects, we restore the original state and surface an error.
        const prevState = conversationsRef.current.find(c => c.id === conversationId);
        if (!prevState) {
            console.warn(`toggleConversationGlobal: ${conversationId.substring(0, 8)} not in state`);
            return;
        }
        const wasGlobal = prevState.isGlobal === true;
        const newIsGlobal = !wasGlobal;

        // Optimistic local update.
        setConversations(prev => {
            const updated = prev.map(conv => {
                if (conv.id === conversationId) {
                    return {
                        ...conv,
                        lastAccessedAt: Date.now(),
                        isGlobal: newIsGlobal,
                        // When un-globaling, pin to current project
                        projectId: wasGlobal ? currentProject?.id : conv.projectId,
                        _version: Date.now()
                    };
                }
                return conv;
            });
            return updated;
        });

        // Server is authoritative for the isGlobal flag.  Hit the dedicated
        // endpoint with the chat's owner project — that's the project whose
        // on-disk file holds this chat — rather than the currently-viewed
        // project, which may differ for global chats surfaced from other
        // projects.
        const ownerProjectId = prevState.projectId || currentProject?.id;
        if (!ownerProjectId) {
            console.warn('toggleConversationGlobal: no owner project id available');
            return;
        }
        const result = await syncApi.setChatGlobal(ownerProjectId, conversationId, newIsGlobal);
        if (!result) {
            // Server failure — roll back the optimistic update so React,
            // IDB, and the server all agree the toggle never happened.
            console.error('toggleConversationGlobal: server rejected, rolling back');
            setConversations(prev => prev.map(c =>
                c.id === conversationId ? prevState : c
            ));
            message.error('Failed to update global flag — server unavailable');
            return;
        }
        // Persist the confirmed state to IDB (server already has it).
        // queueSave is debounced, so this won't fight the next periodic sync.
        queueSave(conversationsRef.current, { changedIds: [conversationId] }).catch(console.error);
    }, [currentProject?.id, queueSave]);
    const moveConversationToProject = useCallback(async (conversationId: string, targetProjectId: string) => {
        const sourceProjectId = currentProject?.id;
        const isCrossProject = !!sourceProjectId && targetProjectId !== sourceProjectId;
        // Moving the conversation in view: the view goes with it.
        const follow = isCrossProject && currentConversationRef.current === conversationId;
        const moved = (conv: Conversation): Conversation => ({
            ...conv,
            projectId: targetProjectId,
            lastAccessedAt: Date.now(),
            isGlobal: false,
            folderId: null,
            _version: Date.now()
        });

        let capturedConv: Conversation | undefined;
        if (follow) {
            // Read from the ref (not an updater) so the record is in hand
            // before the awaited save below.
            capturedConv = conversationsRef.current.find(c => c.id === conversationId);
            if (capturedConv) {
                const updated = conversationsRef.current.map(c => c.id === conversationId ? moved(c) : c);
                setConversations(prev => prev.map(c => c.id === conversationId ? moved(c) : c));
                // Awaited: the target project's preload and server sync
                // rebuild the list from IndexedDB, so the new projectId must
                // be there before the switch.
                await queueSave(updated, { changedIds: [conversationId] }).catch(console.error);
            }
        } else {
            // Capture the conversation data from the updater's `prev` (guaranteed
            // fresh) instead of the stale `conversations` closure.
            setConversations(prev => {
                capturedConv = prev.find(c => c.id === conversationId);
                const updated = prev.map(conv => conv.id === conversationId ? moved(conv) : conv);
                queueSave(updated, { changedIds: [conversationId] }).catch(console.error);
                // Remove from the visible list when moved to a different project
                return isCrossProject ? updated.filter(c => c.id !== conversationId) : updated;
            });
        }

        // Server-side move in one step (POST .../move).  The previous
        // bulk-sync-to-target + DELETE-from-source pair could delete the only
        // copy: bulkSync silently drops shell conversations and returned
        // success with created: 0, after which the source delete ran anyway.
        // The server also keeps its chat index current on this path.  For a
        // followed move this completes before the switch, so the target's
        // server sync already finds the chat there.
        let noteMsg: Message | undefined;
        if (isCrossProject && capturedConv) {
            try {
                const result = await syncApi.moveChat(sourceProjectId!, targetProjectId, conversationId);
                if (result.status === 'moved') {
                    console.log(`📡 Move: server moved conversation ${sourceProjectId} → ${targetProjectId}`);
                    // The server appended a note recording the move.  Kept
                    // locally only for the conversation in view, which is
                    // fully loaded; any other reaches it through sync.
                    if (follow && result.note) {
                        noteMsg = { ...result.note, _timestamp: result.note.timestamp };
                    }
                    // A moved chat is scoped to its new project.  The move
                    // endpoint copies the record as-is, so clear a global flag
                    // on the server too (locally it is already false).
                    if (capturedConv.isGlobal) {
                        await syncApi.setChatGlobal(targetProjectId, conversationId, false);
                    }
                } else {
                    // Never synced from the source project: nothing to move, so
                    // push the local copy to the target instead.  No source
                    // delete — there is nothing there to delete.
                    const serverChat = syncApi.conversationToServerChat(
                        { ...capturedConv, projectId: targetProjectId, folderId: null, lastAccessedAt: Date.now(), isGlobal: false, _version: Date.now() },
                        targetProjectId
                    );
                    await syncApi.bulkSync(targetProjectId, [serverChat]);
                    console.log(`📡 Move: conversation was not on the server; pushed local copy to ${targetProjectId}`);
                }
            } catch (e) {
                console.warn('📡 Move: server-side move failed:', e);
                message.error('Conversation moved locally, but the server move failed — it may reappear in the source project after a reload.');
            }
        } else if (isCrossProject && !capturedConv) {
            console.error(`📡 Move: conversation ${conversationId} not found in state — server-side move skipped!`);
        }

        // Follow the conversation into its new project.  PROJECT_CLEAR and
        // the switch preload read followMoveRef to keep it on screen and
        // selected while the rest of the project loads.
        if (follow && capturedConv) {
            let followed: Conversation = moved(capturedConv);
            const base = conversationsRef.current.find(c => c.id === conversationId) ?? followed;
            if (noteMsg && !base.messages.some(m => m.id === noteMsg!.id)) {
                followed = { ...moved(base), messages: [...base.messages, noteMsg] };
                const withNote = conversationsRef.current.map(c => c.id === conversationId ? followed : c);
                setConversations(prev => prev.map(c => c.id === conversationId ? followed : c));
                // Awaited for the same reason as the save above.
                await queueSave(withNote, { changedIds: [conversationId] }).catch(console.error);
            }
            followMoveRef.current = { conversationId, projectId: targetProjectId, conv: followed };
            saveProjectConversationId(targetProjectId, conversationId);
            try {
                await switchProject(targetProjectId);
            } catch (e) {
                followMoveRef.current = null;
                console.error('📡 Move: switching to the target project failed:', e);
                message.error('Conversation moved, but switching to its new project failed.');
            }
        }
    }, [currentProject?.id, queueSave, saveProjectConversationId, switchProject]);

    const copyConversationToProject = useCallback(async (conversationId: string, targetProjectId: string) => {
        const sourceProjectId = currentProject?.id;

        // Read fresh state via updater to avoid stale closure
        let capturedConv: Conversation | undefined;
        setConversations(prev => {
            capturedConv = prev.find(c => c.id === conversationId);
            return prev; // No mutation — just reading
        });

        if (!capturedConv) {
            console.error(`📡 Copy: conversation ${conversationId} not found in state`);
            return;
        }

        // Create a duplicate with a new ID for the target project
        const newId = uuidv4();
        const copiedConversation: Conversation = {
            ...capturedConv,
            id: newId,
            projectId: targetProjectId,
            isGlobal: false,
            folderId: null, // Don't carry folder assignment across projects
            _version: Date.now(),
            lastAccessedAt: Date.now(),
        };

        // Persist the copy to IndexedDB (it belongs to another project so
        // it won't appear in the current filtered list, but needs to be in IDB
        // so it shows up when the user switches to the target project).
        await db.saveConversation(copiedConversation);
        console.log(`📡 Copy: saved copy ${newId.substring(0, 8)} to IndexedDB`);

        // Push the copy to the target project on the server
        if (targetProjectId) {
            try {
                const serverChat = syncApi.conversationToServerChat(copiedConversation, targetProjectId);
                await syncApi.bulkSync(targetProjectId, [serverChat]);
                console.log(`📡 Copy: pushed conversation copy to project ${targetProjectId}`);
            } catch (e) {
                console.warn('📡 Copy: server sync failed (non-fatal):', e);
            }
        }
    }, [currentProject?.id]);

    const moveFolderToProject = useCallback(async (folderId: string, targetProjectId: string) => {
        const sourceProjectId = currentProject?.id;
        const folder = folders.find(f => f.id === folderId);
        if (!folder) {
            console.warn('📁 moveFolderToProject: folder not found:', folderId);
            return;
        }

        console.log(`📁 Moving folder "${folder.name}" from project ${sourceProjectId} to ${targetProjectId}`);

        // 1. Update the folder's projectId
        const updatedFolder: ConversationFolder = {
            ...folder,
            projectId: targetProjectId,
            isGlobal: false,
            updatedAt: Date.now()
        };
        await updateFolder(updatedFolder);

        // 2. Move all conversations in this folder to the target project
        const conversationsInFolder = conversationsRef.current.filter(c => c.folderId === folderId);
        console.log(`📁 Moving ${conversationsInFolder.length} conversations with folder`);

        const movedIds: string[] = [];
        setConversations(prev => {
            const updated = prev.map(conv => {
                if (conv.folderId === folderId) {
                    movedIds.push(conv.id);
                    return { ...conv, projectId: targetProjectId, _version: Date.now() };
                }
                return conv;
            });
            queueSave(updated, { changedIds: movedIds }).catch(console.error);

            // Remove moved items from visible list
            if (targetProjectId !== sourceProjectId) {
                return updated.filter(c =>
                    !movedIds.includes(c.id) || c.projectId === sourceProjectId || c.isGlobal
                );
            }
            return updated;
        });

        // 3. Remove folder from visible list if moved away
        if (targetProjectId !== sourceProjectId) {
            setFolders(prev => prev.filter(f => f.id !== folderId));
        }

        // 4. Server sync: push conversations to target, then clean up source
        if (sourceProjectId && sourceProjectId !== targetProjectId) {
            try {
                const chatsToSync = conversationsInFolder.map(c =>
                    syncApi.conversationToServerChat(
                        { ...c, projectId: targetProjectId, _version: Date.now() },
                        targetProjectId
                    )
                );
                if (chatsToSync.length > 0) {
                    await syncApi.bulkSync(targetProjectId, chatsToSync);
                    console.log(`📡 FolderMove: pushed ${chatsToSync.length} conversations to target`);
                }
                // Best-effort delete from source
                const headers: Record<string, string> = {};
                const projectPath = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
                if (projectPath) headers['X-Project-Root'] = projectPath;
                for (const conv of conversationsInFolder) {
                    fetch(`/api/v1/projects/${sourceProjectId}/chats/${conv.id}`, {
                        method: 'DELETE', headers
                    }).catch(() => { });
                }
                folderSyncApi.deleteServerFolder(sourceProjectId, folderId).catch(() => { });
            } catch (e) {
                console.warn('📡 FolderMove: server sync failed (non-fatal):', e);
            }
        }
    }, [currentProject?.id, folders, conversations, updateFolder, queueSave]);

    const value = useMemo(() => ({
        lastResponseIncomplete,
        setStreamedContentMap,
        setReasoningContentMap,
        getProcessingState,
        getProcessingActivityAt,
        updateProcessingState,
        isStreaming,
        isStreamingAny,
        streamingConversations,
        addStreamingConversation,
        removeStreamingConversation,
        runningTaskConversations,
        addRunningTaskConversation,
        removeRunningTaskConversation,
        conversationTaskBindings,
        setConversationTaskBindings,
        setConversations,
        setIsStreaming,
        conversations: conversationsRef.current,
        currentConversationId,
        currentMessages: currentMessagesValueRef.current,
        setCurrentConversationId,
        addMessageToConversation,
        loadConversationAndScrollToMessage,
        loadConversation,
        startNewChat,
        startNewEphemeralChat,
        promoteEphemeralToRetained,
        isTopToBottom,
        setIsTopToBottom,
        scrollToBottom,
        userHasScrolled,
        setUserHasScrolled,
        recordManualScroll,
        folders,
        setFolders,
        currentFolderId,
        setCurrentFolderId,
        folderFileSelections,
        setFolderFileSelections,
        createFolder,
        updateFolder,
        deleteFolder,
        setDisplayMode,
        setConversationModelPreference,
        setConversationResearchPreference,
        moveConversationToFolder,
        dbError,
        hasLoadedConversations,
        isLoadingConversation,
        isProjectSwitching,
        toggleMessageMute,
        removeMessage,
        replaceMessages,
        editingMessageIndex,
        setEditingMessageIndex,
        throttlingRecoveryData,
        setThrottlingRecoveryData,
        moveChatToGroup,
        toggleConversationGlobal,
        moveConversationToProject,
        copyConversationToProject,
        moveFolderToProject,
        toggleFolderGlobal,
        forkConversation,
        setChatContexts,
    }), [
        // NOTE: every field returned in the value object above must appear
        // here.  An omitted field makes the memo return a stale object for
        // that field until an unrelated listed dep happens to change --
        // consumers (and the derived ActiveChat/ConversationList memos that
        // key off these references) then never see the update.
        currentMessages,
        editingMessageIndex,
        lastResponseIncomplete,
        setStreamedContentMap,
        getProcessingState,
        getProcessingActivityAt,
        updateProcessingState,
        isStreaming,
        isStreamingAny,
        streamingConversations,
        addStreamingConversation,
        removeStreamingConversation,
        runningTaskConversations,
        addRunningTaskConversation,
        removeRunningTaskConversation,
        setConversations,
        setIsStreaming,
        conversations,
        currentConversationId,
        setCurrentConversationId,
        addMessageToConversation,
        loadConversationAndScrollToMessage,
        loadConversation,
        startNewChat,
        startNewEphemeralChat,
        promoteEphemeralToRetained,
        isTopToBottom,
        setIsTopToBottom,
        scrollToBottom,
        userHasScrolled,
        setUserHasScrolled,
        recordManualScroll,
        folders,
        setFolders,
        currentFolderId,
        setCurrentFolderId,
        folderFileSelections,
        setFolderFileSelections,
        createFolder,
        updateFolder,
        deleteFolder,
        setDisplayMode,
        setConversationModelPreference,
        setConversationResearchPreference,
        moveConversationToFolder,
        dbError,
        isLoadingConversation,
        isProjectSwitching,
        toggleMessageMute,
        removeMessage,
        replaceMessages,
        setEditingMessageIndex,
        throttlingRecoveryData,
        setThrottlingRecoveryData,
        moveChatToGroup,
        toggleConversationGlobal,
        moveConversationToProject,
        copyConversationToProject,
        moveFolderToProject,
        toggleFolderGlobal,
        forkConversation,
        setChatContexts,
    ]);

    // Flight-recorder gauge (utils/flightRecorder.ts): what the chat store
    // holds, sampled once a minute, so a page death can be attributed.
    // The text of turns in flight is counted separately (streamKB): it is
    // in streamedContentMap, not in any message, until the turn ends.
    useEffect(() => registerFlightGauge('chat', () => chatGaugeValues(
        conversationsRef.current,
        (streamingConversationsRef.current as any)?.size ?? 0,
        streamedContentMapRef.current,
        reasoningContentMapRef.current,
    )), []);

    // Flight-recorder counters: streams starting and ending in this tab.
    // Heap that is never returned has been seen to arrive at these moments
    // while every gauge above stayed flat (death reports of 2026-12-02).
    const flightStreamIdsRef = useRef<Set<string>>(new Set());
    useEffect(() => {
        bumpSetTransitions('stream', flightStreamIdsRef.current, streamingConversations);
        flightStreamIdsRef.current = new Set(streamingConversations);
    }, [streamingConversations]);

    // Temporary debug command
    useEffect(() => {
        // Enhanced debug helper to diagnose history corruption.  These print
        // through console.info: production builds strip console.log
        // (craco.config.js), and these helpers exist to be called there.
        (window as any).debugChatContext = () => {
            console.info('=== CHAT CONTEXT DEBUG ===');
            console.info('Current Conversation ID:', currentConversationId);
            console.info('Total conversations in memory:', conversationsRef.current.length);
            console.info('Active conversations in memory:', conversationsRef.current.filter(c => c.isActive !== false).length);
            console.info('Inactive conversations in memory:', conversationsRef.current.filter(c => c.isActive === false).length);

            const currentConv = conversationsRef.current.find(c => c.id === currentConversationId);
            console.info('Current conversation in memory:', currentConv ? {
                id: currentConv.id,
                title: currentConv.title,
                isActive: currentConv.isActive,
                folderId: currentConv.folderId,
                messageCount: currentConv.messages.length
            } : 'NOT FOUND IN MEMORY');

            console.info('\n=== CONVERSATION LIST ===');
            conversationsRef.current.forEach((conv, idx) => {
                console.info(`${idx + 1}. ${conv.id.substring(0, 8)} - "${conv.title.substring(0, 30)}" - isActive: ${conv.isActive}, messages: ${conv.messages.length}`);
            });

            return { conversations: conversationsRef.current, currentConversationId, currentConv };
        };

        // Debug helper to check IndexedDB directly
        (window as any).debugIndexedDB = async () => {
            console.info('=== INDEXEDDB DEBUG ===');
            try {
                const dbConversations = await db.getConversations();
                console.info('Total conversations in IndexedDB:', dbConversations.length);
                console.info('Active in IndexedDB:', dbConversations.filter(c => c.isActive !== false).length);
                console.info('Inactive in IndexedDB:', dbConversations.filter(c => c.isActive === false).length);

                const currentInDB = dbConversations.find(c => c.id === currentConversationId);
                console.info('Current conversation in IndexedDB:', currentInDB ? {
                    id: currentInDB.id,
                    title: currentInDB.title,
                    isActive: currentInDB.isActive,
                    folderId: currentInDB.folderId,
                    messageCount: currentInDB.messages.length
                } : 'NOT FOUND IN INDEXEDDB');

                console.info('\n=== INDEXEDDB CONVERSATION LIST ===');
                dbConversations.forEach((conv, idx) => {
                    console.info(`${idx + 1}. ${conv.id.substring(0, 8)} - "${conv.title.substring(0, 30)}" - isActive: ${conv.isActive}, messages: ${conv.messages.length}`);
                });

                return { dbConversations, currentInDB };
            } catch (error) {
                console.error('Error reading IndexedDB:', error);
            }
        };
    }, [conversations, currentConversationId]);

    return (
        <chatContext.Provider value={value}>
            <ScrollProvider
                scrollToBottom={scrollToBottom}
                userHasScrolled={userHasScrolled}
                setUserHasScrolled={setUserHasScrolled}
                recordManualScroll={recordManualScroll}
                isTopToBottom={isTopToBottom}
                setIsTopToBottom={setIsTopToBottom}
            >
                <ConversationListProvider
                    conversations={conversations}
                    setConversations={setConversations}
                    folders={folders}
                    setFolders={setFolders}
                    currentFolderId={currentFolderId}
                    setCurrentFolderId={setCurrentFolderId}
                    folderFileSelections={folderFileSelections}
                    setFolderFileSelections={setFolderFileSelections}
                    createFolder={createFolder}
                    updateFolder={updateFolder}
                    deleteFolder={deleteFolder}
                    moveConversationToFolder={moveConversationToFolder}
                    moveChatToGroup={moveChatToGroup}
                    toggleConversationGlobal={toggleConversationGlobal}
                    moveConversationToProject={moveConversationToProject}
                    copyConversationToProject={copyConversationToProject}
                    moveFolderToProject={moveFolderToProject}
                    forkConversation={forkConversation}
                    toggleFolderGlobal={toggleFolderGlobal}
                    dbError={dbError}
                    isProjectSwitching={isProjectSwitching}
                    hasLoadedConversations={hasLoadedConversations}
                    isLoadingConversation={isLoadingConversation}
                >
                    <ActiveChatProvider
                        currentConversationId={currentConversationId}
                        selectingConversationId={selectingConversationId}
                        currentMessages={currentMessages}
                        currentDisplayMode={conversations.find(c => c.id === currentConversationId)?.displayMode ?? 'pretty'}
                        setCurrentConversationId={setCurrentConversationId}
                        addMessageToConversation={addMessageToConversation}
                        loadConversation={loadConversation}
                        loadConversationAndScrollToMessage={loadConversationAndScrollToMessage}
                        startNewChat={startNewChat}
                        startNewEphemeralChat={startNewEphemeralChat}
                        promoteEphemeralToRetained={promoteEphemeralToRetained}
                        editingMessageIndex={editingMessageIndex}
                        setEditingMessageIndex={setEditingMessageIndex}
                        isStreaming={isStreaming}
                        setIsStreaming={setIsStreaming}
                        streamingConversations={streamingConversations}
                        runningTaskConversations={runningTaskConversations}
                        conversationTaskBindings={conversationTaskBindings}
                        addStreamingConversation={addStreamingConversation}
                        removeStreamingConversation={removeStreamingConversation}
                        setStreamedContentMap={setStreamedContentMap}
                        setReasoningContentMap={setReasoningContentMap}
                        getProcessingState={getProcessingState}
                        getProcessingActivityAt={getProcessingActivityAt}
                        updateProcessingState={updateProcessingState}
                        lastResponseIncomplete={lastResponseIncomplete}
                        setDisplayMode={setDisplayMode}
                        toggleMessageMute={toggleMessageMute}
                        removeMessage={removeMessage}
                        replaceMessages={replaceMessages}
                        setChatContexts={setChatContexts}
                        throttlingRecoveryData={throttlingRecoveryData}
                        setThrottlingRecoveryData={setThrottlingRecoveryData}
                    >
                        <StreamedContentProvider
                            streamedContentMap={streamedContentMap}
                            reasoningContentMap={reasoningContentMap}
                        >
                            <StreamingProvider
                                isStreaming={isStreaming}
                                isStreamingAny={isStreamingAny}
                                currentConversationId={currentConversationId}
                                streamingConversations={streamingConversations}
                            >
                                {children}
                            </StreamingProvider>
                        </StreamedContentProvider>
                    </ActiveChatProvider>
                </ConversationListProvider>
            </ScrollProvider>
        </chatContext.Provider>
    );
}

export function useChatContext(): ChatContext {
    const context = useContext(chatContext);
    if (!context) {
        throw new Error('useChatContext must be used within a ChatProvider');
    }
    return context;
}
