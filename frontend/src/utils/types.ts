import { Key } from 'react';
import type { DelegateMeta, TaskPlan } from '../types/delegate';
import type { MessagePart, TurnStatus } from './renderToolPart';

export interface Folders {
    [key: string]: {
        token_count: number;
        children?: Folders;
        // [external] folder whose listing is missing or incomplete
        _lazy?: boolean;
    };
}

export type MessageRole = 'human' | 'assistant' | 'system' | 'peer';

export interface ImageAttachment {
    id?: string;
    data: string;  // base64 encoded image data (without data URI prefix)
    mediaType: 'image/png' | 'image/jpeg' | 'image/gif' | 'image/webp';
    filename?: string;
    size?: number;  // bytes
    width?: number;
    height?: number;
}

export interface DocumentAttachment {
    id?: string;
    filename: string;
    text: string;          // extracted text content; '' once it is sent only as a handle
    type: string;          // file extension: 'pdf', 'docx', etc.
    chars: number;
    // Set when the message is sent (design/attachment-handles.md): where the
    // tools can read it, project-relative.  'project' is the user's own file,
    // 'copy' is under .ziya/attachments/.
    path?: string;
    sha256?: string;
    source?: 'project' | 'copy';
    // For scanned PDFs rendered as page images
    pageImages?: ImageAttachment[];
}

export interface ModelChange {
    from: string;
    to: string;
    changeKey?: string;
}

/** A project as named in a projectChange note. */
export interface ProjectChangeRef {
    id?: string | null;
    name?: string | null;
    path?: string | null;
}

// Updated Message type to include 'system' role and modelChange property
export type Message = {
    id?: string;
    content: string;
    muted?: boolean;
    _edited?: boolean;
    _truncatedAfter?: boolean;
    role: MessageRole;
    modelChange?: {
        _edited?: boolean;      // Flag to indicate this message was edited
        _truncatedAfter?: boolean; // Flag to indicate conversation was truncated after this message
        from: string;
        to: string;
        changeKey?: string;
    };
    // Local-only handoff notice ("the model drafted a handoff document").
    // Always authored with role 'system' AND muted: true, so every send path
    // (which filters muted) excludes it — it is for the user, never the
    // model.  See design/conversation-handoff.md.
    //   drafted     the model wrote/updated the draft (Review handoff link)
    //   handed_off  a continuation was created; targetId is its conversation
    //               id, so the transcript's last item links forward even
    //               before the record's handedOffTo has synced.
    //   forked      a fork was taken here; targetId is the fork's id.  Left
    //               on the SOURCE at the fork point, so later messages in
    //               the source follow it and the point stays visible.
    handoffNotice?: {
        kind: 'drafted' | 'updated' | 'handed_off' | 'forked';
        targetId?: string;
    };
    // Local-only seam: a packaged agent was turned on or off here
    // (design/agent-overlay.md).  Authored with role 'system' AND muted:
    // true, like handoffNotice, so no send path includes it.
    agentNotice?: { kind: 'started' | 'ended'; name: string };
    // A prompt refused as larger than the context window that could not be
    // recovered: the recovery record (utils/contextRecovery.ts), rendered
    // as ContextRecoveryCard in place of `content`.
    contextRecovery?: Record<string, any>;
    // The provider's safety classifier declined or stopped the turn: the
    // refusal record (utils/refusalRecord.ts), rendered as RefusalCard in
    // place of `content`, which holds the record's plain summary.
    refusal?: Record<string, any>;
    // Server-authored: the conversation was moved to another project, or its
    // global flag flipped, here (app/utils/project_change_note.py).  NOT
    // muted: `content` tells the model the working directory changed.  The
    // transcript renders this field and never shows `content`.
    projectChange?: {
        kind: 'moved' | 'global_on' | 'global_off';
        from: ProjectChangeRef;
        to: ProjectChangeRef;
    };
    // Server-authored, role 'peer': a message another conversation posted
    // here (app/utils/chat_post.py).  `content` carries a provenance header
    // for the model; the transcript renders this field.  Not muted by
    // default; the user can mute it like any message.
    peerPost?: {
        fromChatId: string;
        fromTitle: string;
        fromProjectId?: string | null;
        fromMessageIndex?: number | null;
        link: string;
        mode: 'context' | 'submit';
        text: string;
        // Something the reader can do about a server-authored notice
        // (`_write_notice` in app/utils/spawn_join.py); shown as a button.
        action?: { kind: 'resume_outage'; rootId: string };
    };
    _timestamp?: number;
    _version?: number;
    isComplete?: boolean;
    _isToolResult?: boolean;
    _isFeedback?: boolean;          // Flag to indicate this is tool feedback
    _feedbackStatus?: 'pending' | 'acknowledged';  // Status of feedback message
    _feedbackId?: string;           // Unique ID for tracking feedback acknowledgment
    images?: ImageAttachment[];  // Optional array of attached images
    documents?: DocumentAttachment[];  // Optional array of attached documents
    // Server-saved facts of an assistant turn, in emission order, and how it
    // ended (design/conversation-single-writer.md, "save facts, render at
    // display time").  Absent on human messages and on older assistant
    // messages, which render from `content` as before.
    parts?: MessagePart[];
    turnStatus?: TurnStatus;
    // The research mode the turn ran at (utils/researchMode.ts,
    // TurnModeStamp).  Absent on answers saved before it was recorded.
    turnMode?: Record<string, unknown>;
    // Saved when its turn started waiting for diffs to be applied; an
    // assistant message that follows continues the same turn (holdBoundary.ts).
    heldForApply?: boolean;
};

export interface Conversation {
    id: string;
    projectId?: string;  // Scope conversations to projects
    title: string;
    isGlobal?: boolean;  // When true, visible in all projects
    // When true, this conversation is held in React state only and is
    // never persisted to IndexedDB or synced to the server. Lost on
    // project switch or page reload. Use promoteEphemeralToRetained()
    // to convert to a normal persisted conversation.
    isEphemeral?: boolean;
    messages: Message[];
    lastAccessedAt: number | null;
    // When the conversation was started.  Server-authored (Chat.createdAt)
    // and carried here by the sync merge; absent until the first sync.
    // Read by the sidebar's custom recency range.
    createdAt?: number;
    hasUnreadResponse?: boolean;
    // How the turn behind hasUnreadResponse ended (utils/unreadOutcome.ts);
    // absent on records marked before this field existed.
    unreadOutcome?: 'complete' | 'interrupted' | 'error' | 'posted';
    _version?: number;
    isNew?: boolean;
    isActive: boolean;
    folderId?: string | null;
    displayMode?: 'raw' | 'pretty';
    delegateMeta?: DelegateMeta | null;
    // Saved per-conversation model pin (alias string, e.g. "opus4.5").
    // The durable layer of model pinning: syncs to the server, survives
    // restarts, shared across tabs on this conversation.  A tab-ephemeral
    // pin (frontend/src/utils/modelPins.ts) overrides it when present.
    // Absent/undefined = follow folder → project → server default.
    modelPreference?: string | null;
    // Saved research selectors (any of rigor, evidence, posture, output);
    // a selector left out inherits folder → project → default.
    researchPreference?: Record<string, string> | null;
    // Cheap derived counts for the sidebar open-work indicators.  Populated
    // by the server summary path (ChatSummary) and carried through the sync
    // merge; never authored on the frontend.  openWorkItemCount is currently
    // always 0 — the work-item queue is unbuilt (design/work-primitives-taxonomy.md).
    openBeadCount?: number;
    openWorkItemCount?: number;
    // ── Branch lineage (bead-branching, see design/bead-branching.md) ──
    // Present only on conversations created by splitting from a bead.
    // A parked bead is an un-taken branch point; forkFromBead truncates at
    // the bead's message_index seam and stamps these so the conversation
    // can render its lineage (breadcrumb bar) and the eventual graph panel
    // can reconstruct the branch tree.  All three are authored together at
    // fork time; absent (undefined) on trunk/unbranched conversations.
    branchedFrom?: string;            // parent conversation id
    branchedAtMessageIndex?: number;  // the seam — parent's message index at split
    branchedFromLabel?: string;       // bead content, for display ("microburst drops")
    // Fork-lineage root for shared bead trees (design/bead-branching.md "b2").
    // A plain fork inherits its source's lineageRootId (or, if the source is
    // itself a root, the source's id), so the whole lineage shares one
    // bead tree resolved on the backend.  Absent on root/trunk conversations.
    lineageRootId?: string;
    // How this conversation relates to branchedFrom.  'fork' = full copy,
    // 'branch' = cut at a bead seam, 'handoff' = empty transcript carrying a
    // handoff document.  Absent on trunk conversations and on forks made
    // before the discriminator existed.  See design/conversation-handoff.md.
    lineageKind?: 'fork' | 'branch' | 'handoff';
    // Handoff document — present only when lineageKind === 'handoff'.
    handoff?: {
        document: string;
        generatedAt: number;
        editedAt?: number;
        sourceMessageCount?: number;
        tokenEstimate?: number;
    };
    // Set on the SOURCE once a continuation exists (banner + dimming).
    handedOffTo?: string;
    // Parent id when the model's chat_spawn created this conversation.
    // Server-owned.  The sidebar marks such a row with SpawnGlyph whether
    // its lineageKind is 'fork' or 'handoff'.
    spawnedBy?: string;
    // The living handoff draft on a SOURCE conversation (same shape as
    // `handoff`), maintained by the model via handoff_write and editable in
    // the drawer.  Read via the handoff API today, not off this object.
    handoffDraft?: Conversation['handoff'];
    // On a helper conversation drafting ANOTHER conversation's handoff: that
    // conversation's id.  Server-owned (app/utils/handoff_drafter.py).
    handoffDraftFor?: string;
    // ── Conversation flags (triage) ──────────────────────────────────────
    // Multi-select label attribute ids from conversationFlags.CONVERSATION_FLAG_LABELS
    // (e.g. "priority", "awaiting-verification"). Purely client-side triage —
    // filtering/dedicated display land in a later slice.
    flags?: string[];
    // Single-select color flag id from conversationFlags.CONVERSATION_FLAG_COLORS,
    // or null/undefined for "no color".
    flagColor?: string | null;
    // "Pin to Top" in the sidebar.  Versioned and synced like flags
    // (mutateConversationMeta); absent means not pinned.
    pinned?: boolean;
    // Lazy-load bookkeeping: a "shell" holds only recent messages (or none)
    // while the full history is hydrated from IndexedDB/server on demand.
    // See ChatContext.tsx's shell-hydration and dual-write-filter logic.
    _isShell?: boolean;
    _fullMessageCount?: number;
}

export interface ConversationFolder {
    id: string;
    name: string;
    projectId?: string;
    isGlobal?: boolean;  // When true, folder visible in all projects
    parentId?: string | null;
    useGlobalContext?: boolean;
    useGlobalModel?: boolean;
    systemInstructions?: string;
    createdAt: number;
    updatedAt: number;
    taskPlan?: TaskPlan | null;
    // Saved per-folder model pin (alias string).  Conversations in this
    // folder with no conversation-level pin inherit it.  Distinct from the
    // legacy ``useGlobalModel`` boolean (never wired; slated for removal) —
    // this is a real model alias, not a toggle.
    modelPreference?: string | null;
    // Saved per-folder research selectors (see Conversation.researchPreference).
    researchPreference?: Record<string, string> | null;
    // "Pin to Top" in the sidebar.  Stored on the server group
    // (ChatGroup.pinned), which the model's folder_update tool also sets.
    pinned?: boolean;
}

// Add _edited and _truncatedAfter to Message type

export interface DiffNormalizerOptions {
    preserveWhitespace: boolean;
    debug: boolean;
}

export interface NormalizationRule {
    name: string;
    test: (diff: string) => boolean;
    normalize: (diff: string) => string;
    priority?: number;
}

export type DiffType = 'create' | 'delete' | 'modify' | 'invalid';

export interface DiffValidationResult {
    normalizedDiff?: string;
}

export const convertKeysToStrings = (keys: Key[]): string[] => {
    return keys.map(key => String(key));
}

// Search Types
export interface MessageMatch {
    messageIndex: number;
    messageRole: MessageRole;
    snippet: string; // Context around match with search term
    fullContent: string;
    timestamp: number;
    // The first few occurrences only (WIRE_HIGHLIGHTS in chat_search.py).
    highlightPositions: Array<{ start: number; length: number }>;
    // Occurrences in the message, counted up to MAX_OCCURRENCES_PER_MESSAGE.
    // The relevance score reads this; absent on results from an older server.
    occurrences?: number;
}

export interface SearchResult {
    conversationId: string;
    conversationTitle: string;
    folderId?: string | null;
    projectId?: string;
    projectName?: string;
    matches: MessageMatch[];
    totalMatches: number;
    // Weighted score used for relevance ordering (see
    // app/storage/chat_search._relevance_score).  Optional so a result from
    // an older server, or a hand-built fixture, still type-checks; consumers
    // fall back to totalMatches.
    relevanceScore?: number;
    // When the conversation was last *written to*.  Distinct from
    // lastAccessedAt, which moves when a chat is merely opened.
    lastActivityAt?: number;
    lastAccessedAt: number;
}

export interface SearchOptions {
    caseSensitive?: boolean;
    maxSnippetLength?: number;
    projectId?: string;  // When set, only return results from this project
    // Result ordering.  'relevance' = weighted match score; 'newest'/'oldest'
    // = by the conversation's last activity.  Defaults to 'relevance'.
    sort?: 'relevance' | 'newest' | 'oldest';
    // Aborting it cancels the search; searchConversations then rejects with
    // an AbortError and does not fall back to the local scan.
    signal?: AbortSignal;
}

// D3 Visualization Types
interface BaseChartOptions {
    width?: number;
    height?: number;
    margin?: {
        top?: number;
        right?: number;
        bottom?: number;
        left?: number;
    };
    theme?: 'light' | 'dark';
}

export interface NetworkChartOptions extends BaseChartOptions {
    nodeSize?: number;
    linkStrength?: number;
    chargeStrength?: number;
    nodeColor?: string;
    linkColor?: string;
    directed?: boolean;
}

export interface TreeChartOptions extends BaseChartOptions {
    nodeSize?: number;
    nodeColor?: string;
    linkColor?: string;
    orientation?: 'vertical' | 'horizontal';
}

export interface ForceChartOptions extends BaseChartOptions {
    nodeSize?: number;
    linkDistance?: number;
    charge?: number;
    nodeColor?: string;
    linkColor?: string;
}

export type ChartOptions = NetworkChartOptions | TreeChartOptions | ForceChartOptions;

export interface D3CustomSpec {
    type: 'custom';
    renderer: 'd3';
    render: (
        container: SVGSVGElement,
        width: number,
        height: number,
        isDarkMode: boolean,
        d3: typeof import('d3')
    ) => void;
    options?: BaseChartOptions;
}

export interface D3ChartSpec {
    type: 'chart';
    renderer: 'd3';
    chartType: 'network' | 'tree' | 'force' | 'custom';
    data: any;
    options?: ChartOptions;
}

export type D3Spec = D3CustomSpec | D3ChartSpec;

// Vega-Lite Types
export interface VegaLiteSpec {
    $schema?: string;
    data?: {
        values?: any[];
        url?: string;
        name?: string;
    };
    mark?: string | {
        type: string;
        [key: string]: any;
    };
    encoding?: {
        [key: string]: {
            field?: string;
            type?: string;
            scale?: any;
            axis?: any;
            title?: string;
            [key: string]: any;
        };
    };
    width?: number | 'container';
    height?: number;
    title?: string;
    transform?: Array<{
        filter?: any;
        calculate?: string;
        aggregate?: any;
        [key: string]: any;
    }>;
    config?: any;
    layer?: VegaLiteSpec[];
    [key: string]: any;
}

declare global {
    interface Window {
        enableCodeApply?: string;
        diffDisplayMode?: 'raw' | 'pretty';
        diffViewType?: 'unified' | 'split';
    }
}
