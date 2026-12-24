/**
 * Pure decision core of the periodic server-sync pull merge.
 *
 * Extracted from ChatContext so the version/count comparison logic — where
 * every sync bug so far has lived — is unit-testable in isolation.  These
 * functions are PURE: no refs, no React, no I/O.  ChatContext remains the
 * orchestrator (fetching, refs, commit, hydration); it feeds plain values
 * in and applies the returned decisions.
 *
 * Behavior is copied verbatim from the inline implementation; comments are
 * preserved because they document hard-won invariants.
 */

import { isPushMintedId, messageFingerprint } from './messageFingerprint';
import { mergeTitle } from './conversationTitle';
import { reuseEqualMessages } from './messageReuse';
import { stripToShell } from './conversationShell';

/** Server chat summary as returned by syncApi.listChats(projectId, false). */
export interface ServerChatSummary {
    id: string;
    title?: string;
    projectId?: string;
    groupId?: string | null;
    folderId?: string | null;
    delegateMeta?: any;
    isGlobal?: boolean;
    lastActiveAt?: number;
    createdAt?: number;
    messageCount?: number;
    branchedFrom?: string;
    branchedAtMessageIndex?: number;
    branchedFromLabel?: string;
    lineageKind?: 'fork' | 'branch' | 'handoff';
    handedOffTo?: string;
    hasHandoff?: boolean;
    spawnedBy?: string;
    // Triage flags. Unlike the open-work counts below, these are VERSIONED:
    // a flag change goes through mutateConversationMeta, which stamps a new
    // _version. That is why they are adopted only on the server-newer
    // branches and never overlaid onto a keep-local decision.
    flags?: string[];
    flagColor?: string | null;
    // Sidebar pin.  Versioned the same way as flags.
    pinned?: boolean;
    // Saved research selectors.  Versioned the same way; null is a clear.
    researchPreference?: Record<string, string> | null;
    openBeadCount?: number;
    openWorkItemCount?: number;
    _version?: number;
}

/** Local conversation shell (from db.getConversationShells). */
export interface LocalShell {
    id: string;
    title?: string;
    messages?: any[];
    folderId?: string | null;
    projectId?: string;
    delegateMeta?: any;
    isGlobal?: boolean;
    lastAccessedAt?: number;
    lastActiveAt?: number;
    createdAt?: number;
    branchedFrom?: string;
    branchedAtMessageIndex?: number;
    branchedFromLabel?: string;
    lineageKind?: 'fork' | 'branch' | 'handoff';
    handedOffTo?: string;
    spawnedBy?: string;
    flags?: string[];
    flagColor?: string | null;
    pinned?: boolean;
    _isShell?: boolean;
    _fullMessageCount?: number;
    openBeadCount?: number;
    openWorkItemCount?: number;
    _version?: number;
}

/**
 * createdAt to put on a merged record, as a spreadable patch: the earliest
 * known value, or nothing when neither side has one.  Earliest, because
 * conversationToServerChat pushes lastAccessedAt in place of a missing
 * createdAt, so the later of two values is the suspect one.  Zero means
 * unknown.
 */
export function createdAtPatch(server?: number, local?: number): { createdAt?: number } {
    const s = server && server > 0 ? server : 0;
    const l = local && local > 0 ? local : 0;
    const earliest = s && l ? Math.min(s, l) : (s || l);
    return earliest ? { createdAt: earliest } : {};
}

// ---------------------------------------------------------------------------
// Fetch decision: does this server chat need a full-body fetch?
// ---------------------------------------------------------------------------

// How long after a local edit an active conversation is still considered
// "possibly mid-edit" and therefore exempt from the periodic full-fetch.
// Comfortably above the 2s dual-write debounce; well below the 30s poll
// interval, so a genuinely idle-but-open tab still catches up promptly.
const ACTIVE_CONV_IDLE_GRACE_MS = 15_000;

export interface FetchDecisionCtx {
    /** sc.id === the conversation the user is actively viewing (polling only). */
    isActiveConv: boolean;
    /** sc.id is in recentlyFetchedFullIds (already fetched this session). */
    alreadyFetchedThisSession: boolean;
    /** Date.now() at decision time (injected for testability). */
    now?: number;
}

/**
 * Decide whether a server chat needs its full body fetched.
 * Mirrors the per-chat body of the needFullFetch loop.
 */
export function shouldFetchFull(
    sc: ServerChatSummary,
    local: LocalShell | undefined,
    ctx: FetchDecisionCtx
): boolean {
    if (!local) {
        // Server-only conversation (new from another instance).
        // Skip if we already fetched full data this session
        // (React.startTransition may not have committed yet).
        return !ctx.alreadyFetchedThisSession;
    }
    if (ctx.isActiveConv) {
        // The active conversation is authoritative in React state only
        // while an edit could plausibly still be in flight (recent local
        // write, dual-write debounce, etc.) — fetching stale server data
        // during that window just creates merge risk. Metadata
        // (delegateMeta, title) is updated via summary regardless.
        //
        // If the tab has simply had this conversation open and IDLE for a
        // while, there's no in-flight edit to protect: refusing to ever
        // pull lets this tab's local copy silently rot arbitrarily far
        // behind the server (a second tab could have appended dozens of
        // messages), and the next local edit here would overwrite that
        // server state outright. So only suppress the fetch inside the
        // grace window; fall through to the normal comparison otherwise.
        const lastTouch = local.lastAccessedAt || local._version || 0;
        const now = ctx.now ?? Date.now();
        if (!lastTouch || now - lastTouch < ACTIVE_CONV_IDLE_GRACE_MS) {
            return false;
        }
    }
    // Always fetch full data if server has delegate metadata
    // or folder assignment that local is missing.
    const serverHasDelegateMeta = sc.delegateMeta && !local.delegateMeta;
    const serverHasFolder = (sc.groupId || sc.folderId) && !local.folderId;
    // Deliberately "server HAS what local LACKS", not a symmetric
    // divergence check. A symmetric comparison would fire on the far more
    // common case of the LOCAL user having just set a flag (local ahead,
    // push still in flight), re-fetching on every cycle until the push
    // lands — and the merge would discard the result anyway, since local
    // wins on version. This direction only fires when the server genuinely
    // knows something we do not, and self-clears once the merge adopts it.
    //
    // Reachable despite flags being versioned: a coincident _version (two
    // browsers writing in the same millisecond) leaves the flag change with
    // no version signal at all, which is precisely the hole the
    // count-divergence rule below exists to plug for messages.
    const serverHasFlags = (sc.flags?.length ?? 0) > 0
        && (local.flags?.length ?? 0) === 0;
    const serverHasFlagColor = !!sc.flagColor && !local.flagColor;
    if (serverHasDelegateMeta || serverHasFolder
        || serverHasFlags || serverHasFlagColor) {
        return !ctx.alreadyFetchedThisSession;
    }
    const serverVer = sc._version || sc.lastActiveAt || 0;
    // Shell conversations have _version: undefined, making them appear
    // stale on every sync cycle.  Treat them as current to prevent
    // repeated full fetches before lazy-load completes.
    //
    // Exception: if the shell reports _fullMessageCount === 0 but the
    // server's summary says messageCount > 0, the local IDB record is
    // genuinely empty and the server has the real data.  Pin localVer
    // to 0 so the comparison below forces a pull.  Without this, a
    // wiped-local/populated-server state is a permanent trap:
    // localVer=Infinity blocks the pull forever.
    //
    // Shells produced by getConversationShells() spread the full IDB
    // record, so they carry the record's REAL _version and the true
    // on-disk message count in _fullMessageCount.  Pinning every shell
    // to Infinity discarded both signals and created a second permanent
    // trap: a browser whose IDB fell behind (closed while another
    // instance advanced the conversation) could never detect the
    // divergence and never pulled.  Only fall back to Infinity when the
    // shell genuinely lacks a version (placeholder awaiting hydration).
    const localFullCount = local._fullMessageCount;
    const serverSummaryMsgs = typeof sc.messageCount === 'number' ? sc.messageCount : 0;
    const emptyLocalPopulatedServer = local._isShell && localFullCount === 0 && serverSummaryMsgs > 0;
    const localVer = emptyLocalPopulatedServer
        ? 0
        : (local._isShell
            ? (local._version || local.lastAccessedAt || Infinity)
            : (local._version || local.lastAccessedAt || 0));
    // Symmetric message-count divergence check (mirror of the push-side
    // filter).  If server reports strictly more messages than we have
    // locally, fetch — even if versions match.  Without this, a local
    // copy that fell behind the server with coincident _version stays
    // permanently behind.  Shells compare via _fullMessageCount (the
    // true on-disk count) — their messages array is intentionally
    // reduced and must not be compared directly.
    const localMsgCount = local._isShell
        ? (typeof localFullCount === 'number' ? localFullCount : Infinity)
        : (Array.isArray(local.messages) ? local.messages.length : 0);
    const countDiverged = serverSummaryMsgs > localMsgCount;
    // Server holds FEWER messages than local with a newer version: a delete
    // or rewind landed on the server (bulk-sync never removes messages, so
    // nothing else shrinks a record).  Pull even if already fetched this
    // session; otherwise local keeps the removed message forever and the
    // push side re-sends it every cycle, where the server's tombstone drops
    // it again (the "msg-count divergence ... pushing" loop).
    const serverShrank = typeof sc.messageCount === 'number'
        && Number.isFinite(localMsgCount) && sc.messageCount < localMsgCount;
    const versionDiverged = serverVer > localVer;
    if (countDiverged || versionDiverged) {
        // For version divergence, skip if already fetched this session.
        // For count divergence, always fetch — local state is behind
        // right now regardless of what was fetched earlier this session.
        if (versionDiverged && !countDiverged && !serverShrank && ctx.alreadyFetchedThisSession) {
            return false;
        }
        return true;
    }
    return false;
}

/**
 * Push-side twin of shouldFetchFull's `serverShrank` branch.
 *
 * The push filter sends a local conversation with MORE messages than the
 * server reports regardless of version, so a local copy that ran ahead with a
 * coincident _version still corrects the server.  A server record, however,
 * only shrinks through an explicit rewind/delete, and every such op bumps the
 * server _version; bulk-sync never removes a message.  So a server that is
 * NEWER and SHORTER than local means local's extras were removed there and
 * local is stale, not ahead.  Pushing in that state can only re-send
 * tombstoned messages: bulk_sync_chats drops them and, since the merge then
 * differs from what was sent, bumps _version again, re-arming the count rule
 * on the next cycle ("msg-count divergence (local=18 server=13) — pushing"
 * every 30 s).  Return true to leave the record to the pull side instead.
 */
export function serverShrankPastLocal(p: {
    localMsgCount: number;
    serverMsgCount: number;
    localVer: number;
    serverVer: number;
}): boolean {
    return p.serverMsgCount < p.localMsgCount && p.serverVer > p.localVer;
}

// ---------------------------------------------------------------------------
// Message tombstones
// ---------------------------------------------------------------------------

/** Record field listing ids of messages removed by an explicit delete or
 *  rewind.  Same name and shape as the server's (TOMBSTONE_FIELD in
 *  app/utils/chat_message_ops.py).  The browser writes it when the user
 *  deletes or rewinds, so other tabs can tell a deliberate shrink from a
 *  stale copy; the server never adopts a client's copy of it. */
export const TOMBSTONE_FIELD = '_deletedMessages';
const TOMBSTONE_CAP = 1000;

export function tombstonedIds(record: any): Set<string> {
    const ids = record?.[TOMBSTONE_FIELD]?.ids;
    return new Set(Array.isArray(ids) ? ids.filter((x: any) => typeof x === 'string' && x) : []);
}

/** Content fingerprints tombstoned on the record: the server's `fps`, and
 *  the browser's since addTombstones started writing them. */
export function tombstonedFps(record: any): Set<string> {
    const fps = record?.[TOMBSTONE_FIELD]?.fps;
    return new Set(Array.isArray(fps) ? fps.filter((x: any) => typeof x === 'string' && x) : []);
}

/** The record's tombstone field with the removed messages added: by id for
 *  those that have one, and by content fingerprint for every one of them
 *  (same sha1(role\0content) the server writes).  The fingerprint is what
 *  lets a message that predates per-message ids — or carries only a
 *  push-minted `msg-…` placeholder — be recognised as deliberately removed
 *  rather than merely missing from a stale copy.  Before this, id-less
 *  messages dropped by an edit-and-resubmit were never tombstoned, so the
 *  IDB guards kept the pre-edit tail forever and every later reply written
 *  from state was discarded in favour of it (observed for conv e04a626a). */
export function addTombstones(record: any, removed: any[]): any {
    const prev = record?.[TOMBSTONE_FIELD];
    const present = removed.filter(m => m && typeof m === 'object');
    if (present.length === 0) return prev;
    const ids = present.map(m => m.id).filter((x: any) => typeof x === 'string' && x);
    const fps = present.map(messageFingerprint);
    const prevIds = Array.isArray(prev?.ids) ? prev.ids : [];
    const prevFps = Array.isArray(prev?.fps) ? prev.fps : [];
    return {
        ids: [...prevIds, ...ids].slice(-TOMBSTONE_CAP),
        fps: [...prevFps, ...fps].slice(-TOMBSTONE_CAP),
    };
}

/** Messages in `before` that `after` no longer carries, by id for messages
 *  with a real id and by content fingerprint otherwise.  An id-less message
 *  edited in place is therefore reported (its old content is gone), which
 *  is what lets the guards accept the edited copy over the stale one. */
export function droppedMessages(before: any[], after: any[]): any[] {
    const keptIds = new Set(after.map(m => m?.id).filter((id: any) => !isPushMintedId(id)));
    let keptFps: Set<string> | null = null;
    return before.filter(m => {
        if (!m) return false;
        if (!isPushMintedId(m.id)) return !keptIds.has(m.id);
        if (keptFps === null) keptFps = new Set(after.map(messageFingerprint));
        return !keptFps.has(messageFingerprint(m));
    });
}

/** True when every message in `fuller` that `shorterRecord` lacks is
 *  tombstoned on `shorterRecord`, and at least one is.  A message is
 *  identified by its id when it has a real one, otherwise (no id, or a
 *  push-minted `msg-…` placeholder) by content fingerprint, as the server
 *  does.  Any message that is neither present nor tombstoned means the
 *  shorter record may be stale or partial, so the caller must keep `fuller`.
 *  Fingerprinting is lazy: most conversations have ids throughout. */
function extraExplainedByTombstones(fuller: any[] | undefined, shorterRecord: any): boolean {
    if (!Array.isArray(fuller)) return false;
    const tombIds = tombstonedIds(shorterRecord);
    const tombFps = tombstonedFps(shorterRecord);
    if (tombIds.size === 0 && tombFps.size === 0) return false;
    const shorterMsgs: any[] = Array.isArray(shorterRecord?.messages) ? shorterRecord.messages : [];
    const presentIds = new Set(shorterMsgs.map((m: any) => m?.id).filter(Boolean));
    let presentFps: Set<string> | null = null;
    let removedAny = false;
    for (const m of fuller) {
        const id = m?.id;
        if (!isPushMintedId(id)) {
            if (presentIds.has(id)) continue;
            if (tombIds.has(id)) { removedAny = true; continue; }
            return false;
        }
        const fp = messageFingerprint(m);
        if (presentFps === null) presentFps = new Set(shorterMsgs.map(messageFingerprint));
        if (presentFps.has(fp)) continue;
        if (tombFps.has(fp)) { removedAny = true; continue; }
        return false;
    }
    return removedAny;
}

/** True when the remote's shorter message list is an explicit delete or
 *  rewind: every local message the remote lacks is tombstoned on the
 *  remote record (by id, or by content fingerprint for id-less messages),
 *  and at least one is.  A local message the remote neither has nor
 *  tombstoned means the remote may be stale or partial, so the count
 *  guards must keep local. */
export function shrinkExplainedByTombstones(localMsgs: any[] | undefined, remote: any): boolean {
    return extraExplainedByTombstones(localMsgs, remote);
}

/**
 * Whether an IndexedDB write may replace a longer EXISTING message list
 * with the caller's shorter one — the decision behind db.ts's three
 * message-count guards (FAST_PATH_TOMBSTONE, IDB_WRITE_GUARD, SAVE_GUARD).
 *
 * Those guards predate explicit delete/rewind, when a shorter caller list
 * could only mean a stale or partial copy, so they kept the existing
 * messages and stamped the incoming `_version`.  After an edit-and-resubmit
 * that left IDB holding the whole old history under the truncation's
 * version — longer than state and no older — and every IDB reader adopted
 * it, restoring the removed tail on screen a second after it vanished.
 *
 * Returns true to KEEP the existing messages.  Same thresholds as before
 * (caller shorter, existing > 2), except that a shrink is let through when
 * every existing message the caller lacks is tombstoned on the caller's
 * record.
 */
export function shouldPreserveExistingMessages(existingMsgs: any[] | undefined, incoming: any): boolean {
    const existingLen = Array.isArray(existingMsgs) ? existingMsgs.length : 0;
    const callerLen = Array.isArray(incoming?.messages) ? incoming.messages.length : 0;
    if (!(existingLen > callerLen && existingLen > 2)) return false;
    return !shrinkExplainedByTombstones(existingMsgs, incoming);
}

// ---------------------------------------------------------------------------
// Merge decision: which record wins for one server chat?
// ---------------------------------------------------------------------------

export interface MergeDecisionCtx {
    projectId: string;
    /** sc.id === currentConversationRef.current */
    isActiveConv: boolean;
    /** Date.now() at sync time (injected for testability). */
    now: number;
    /** Age threshold for staging stale empty shells for server-side GC. */
    staleShellAgeMs: number;
}

export type MergeDecision =
    /** Empty "New Conversation" shell from the server — drop it.
     *  staleDeleteEligible: caller may stage a server-side delete
     *  (subject to its per-cycle cap and attempted-id dedup). */
    | { action: 'skip-empty-shell'; staleDeleteEligible: boolean }
    /** Use this record in the merged map. */
    | { action: 'set'; record: any }
    /** Local copy wins — leave the merged map entry as-is. */
    | { action: 'keep-local' };

/**
 * Decide the merge outcome for one server chat against the local copy.
 * Mirrors the per-chat body of the three-way-merge forEach.
 *
 * Works from the summary alone.  Full bodies arrive afterwards through bulk
 * hydration, which adopts the server copy.  (A 'full' parameter used to
 * exist here; the one call site always passed undefined, so its branches,
 * including a message-count SYNC_GUARD, never ran.)
 */
export function mergeServerChat(
    sc: ServerChatSummary,
    local: LocalShell | undefined,
    ctx: MergeDecisionCtx
): MergeDecision {
    const serverVersion = sc._version || 0;
    const localVersion = local?._version || 0;

    if (!local) {
        // Skip empty "New Conversation" shells from the server.  These are
        // stale empties that the GC purged locally; re-importing them
        // defeats the cleanup.
        // Exception: if the shell IS the user's active conversation,
        // dropping it strands currentConversationId pointing at a
        // conversation that's not in state.
        //
        // Emptiness comes from the summary's messageCount.  It used to come
        // from the full body, which was never supplied, so every server-only
        // chat still titled "New Conversation" counted as empty whatever it
        // held, and once stale it was DELETED from the server.  An unknown
        // count is not empty: nothing is deleted on a guess.
        const isEmptyShell = sc.title === 'New Conversation'
            && sc.messageCount === 0;
        if (isEmptyShell && !ctx.isActiveConv) {
            // Stage for server-side delete if this empty shell belongs to
            // the current project (don't delete cross-project globals) and
            // is stale enough that no live tab is mid-creation.
            const shellProjectId = sc.projectId || ctx.projectId;
            const shellAge = ctx.now - (sc.lastActiveAt || 0);
            return {
                action: 'skip-empty-shell',
                staleDeleteEligible: shellProjectId === ctx.projectId
                    && shellAge > ctx.staleShellAgeMs,
            };
        }
        // Server-only conversation; its body arrives through bulk hydration.
        // Add as a SHELL with the server's _version so the sidebar
        // populates immediately.  Marking _isShell prevents the IDB write
        // step from saving a zero-message record (FAST_PATH_TOMBSTONE)
        // and prevents the push step from sending it back to the server.
        if (!isEmptyShell) {
            return {
                action: 'set',
                record: {
                    id: sc.id,
                    title: sc.title || 'Loading...',
                    branchedFrom: sc.branchedFrom,
                    branchedAtMessageIndex: sc.branchedAtMessageIndex,
                    branchedFromLabel: sc.branchedFromLabel,
                    lineageKind: sc.lineageKind,
                    handedOffTo: sc.handedOffTo,
                    spawnedBy: sc.spawnedBy,
                    // This branch enumerates fields rather than spreading, so
                    // an unlisted field is silently dropped — the shell then
                    // renders unflagged until a full fetch happens to land.
                    flags: sc.flags ?? [],
                    flagColor: sc.flagColor ?? null,
                    pinned: sc.pinned === true,
                    researchPreference: sc.researchPreference ?? null,
                    messages: [],
                    _isShell: true,
                    _fullMessageCount: typeof sc.messageCount === 'number' ? sc.messageCount : 0,
                    projectId: sc.projectId || ctx.projectId,
                    folderId: sc.groupId || sc.folderId || null,
                    lastAccessedAt: sc.lastActiveAt || 0,
                    ...createdAtPatch(sc.createdAt, undefined),
                    isActive: true,
                    isGlobal: sc.isGlobal ?? false,
                    // Mirror of the summary branch's contentBehind guard: this
                    // record carries NO messages while the server reports some,
                    // so serverVersion would mark empty content as current.
                    //
                    // The load-bearing consumer is ChatContext's preservation
                    // loop, which restores a fuller in-memory body only when
                    // `inMemory._version > mc._version` — a STRICT compare, so
                    // an equal version starves it: _isShell is never cleared,
                    // the record is dropped by every nonShells IDB write, the
                    // next poll therefore finds no local row, and
                    // shouldFetchFull's `!local` branch (gated solely on
                    // recentlyFetchedFullIds) never pulls again — the observed
                    // wedge.  At 0 the loop fires, the markers clear, the
                    // record persists, and the following poll sees count
                    // divergence and self-heals.  Sidebar metadata does not
                    // depend on _version.
                    _version: (typeof sc.messageCount === 'number' && sc.messageCount > 0)
                        ? 0
                        : serverVersion,
                    openBeadCount: sc.openBeadCount ?? 0,
                    openWorkItemCount: sc.openWorkItemCount ?? 0,
                },
            };
        }
        // Empty shell that IS the active conversation: keep-local, since
        // dropping it would strand currentConversationId.
        return { action: 'keep-local' };
    }

    if (serverVersion > localVersion) {
        // Server is newer: overlay its metadata from the summary.  Bodies
        // arrive separately through bulk hydration.
        // 'local' came from getConversationShells() which strips
        // 'messages', so we must preserve '_isShell' on the merged entry —
        // otherwise the saveConversations step will write it as a real
        // (empty-messages) record and trigger FAST_PATH_TOMBSTONE on every
        // sync cycle.  'isGlobal' is authoritative on the server: a chat
        // marked global on disk must render with the global label in every
        // project regardless of whether IDB has caught up.
        //
        // Version stamping is conditional on content currency.  Stamping
        // serverVersion unconditionally onto a record whose content is
        // BEHIND the server (fetch skipped by the active-conv guard or
        // alreadyFetchedThisSession) marks stale content as current:
        // the record then wins version comparisons everywhere — the
        // preservation loop can pin its stale messages, clear the shell
        // markers, and regress IDB — while the missing messages are
        // never pulled.  Keep the local version in that case so the
        // divergence stays visible to shouldFetchFull on later cycles
        // and the pull fires as soon as the guards lift.
        const localContentCount = local._isShell
            ? (local._fullMessageCount
                ?? (Array.isArray(local.messages) ? local.messages.length : 0))
            : (Array.isArray(local.messages) ? local.messages.length : 0);
        const contentBehind = typeof sc.messageCount === 'number'
            && sc.messageCount > localContentCount;
        return {
            action: 'set',
            record: {
                ...local,
                title: mergeTitle(sc.title, local.title),
                projectId: sc.projectId || local.projectId || ctx.projectId,
                // Absent-vs-null is load-bearing here (mirror of
                // conversationToServerChat).  The server summary always
                // serializes groupId, so groupId === null is the server
                // EXPLICITLY saying root.  The old falsy || chain fell
                // through a null groupId to the stale local.folderId, and
                // the next push echoed that old folder back to the server
                // — undoing a move-to-root performed in another browser
                // (and re-inheriting global visibility if the old folder
                // was global).  This is the server-newer branch: adopt the
                // server's folder when it said anything at all, and only
                // fall back to local when both fields are genuinely absent.
                folderId: sc.groupId !== undefined ? sc.groupId
                    : sc.folderId !== undefined ? sc.folderId
                    : (local.folderId ?? null),
                lastActiveAt: sc.lastActiveAt || local.lastActiveAt,
                ...createdAtPatch(sc.createdAt, local.createdAt),
                isGlobal: sc.isGlobal ?? local.isGlobal,
                branchedFrom: sc.branchedFrom ?? local.branchedFrom,
                branchedAtMessageIndex: sc.branchedAtMessageIndex ?? local.branchedAtMessageIndex,
                branchedFromLabel: sc.branchedFromLabel ?? local.branchedFromLabel,
                lineageKind: sc.lineageKind ?? local.lineageKind,
                handedOffTo: sc.handedOffTo ?? local.handedOffTo,
                spawnedBy: sc.spawnedBy ?? local.spawnedBy,
                // The server is newer, so its flags win — including an
                // explicit CLEAR. \`??\` and not \`||\`: an empty array (all
                // flags removed) and a null flagColor (color cleared) are
                // real values the server is asserting, and a falsy-fallback
                // chain would restore the stale local value and undo the
                // clear on the very sync meant to propagate it.
                flags: sc.flags ?? local.flags ?? [],
                flagColor: sc.flagColor !== undefined
                    ? sc.flagColor : (local.flagColor ?? null),
                // Same rule as flags: a reported false is an unpin to
                // propagate; only an absent field falls back to local.
                pinned: sc.pinned !== undefined
                    ? sc.pinned === true : local.pinned === true,
                // Same rule.  A null is the mode turned off in another
                // browser; kept local, this tab's stale Quick went back to
                // the server with its next save.
                researchPreference: sc.researchPreference !== undefined
                    ? sc.researchPreference
                    : ((local as any).researchPreference ?? null),
                _version: contentBehind ? local._version : serverVersion,
                _isShell: local._isShell,
                openBeadCount: sc.openBeadCount ?? local.openBeadCount ?? 0,
                openWorkItemCount: sc.openWorkItemCount ?? local.openWorkItemCount ?? 0,
            },
        };
    }

    // Versions tie or local is newer → local wins for CONTENT.  But the
    // open-work counts are server-derived signals recomputed fresh in the
    // summary path (from _beads / the fallback store) and are NOT versioned:
    // parking a bead writes the fallback store without bumping the chat
    // record's _version, so serverVersion never exceeds localVersion and the
    // version-newer branch above never fires.  Without this overlay the
    // correct count is discarded on every cycle and the sidebar indicator
    // never appears.  Overlay the counts onto the otherwise-untouched local
    // record when they diverge; otherwise keep-local to avoid per-cycle
    // state churn (once corrected, the counts match and this is a no-op).
    const scBead = sc.openBeadCount ?? 0;
    const scWork = sc.openWorkItemCount ?? 0;
    // Lineage the local record never had but the server knows.  A window
    // that minted a fresh record for a continuation (first send before the
    // sync landed) carries no branchedFrom / lineageKind, and because it is
    // newer it wins here every cycle — the sidebar then can neither nest
    // the segment nor mark it ⛓.  Filling only ABSENT fields never
    // overrides a deliberate local value.
    const lineageFill: Partial<typeof local> = {};
    for (const k of ['branchedFrom', 'branchedAtMessageIndex', 'branchedFromLabel',
                     'lineageKind', 'handedOffTo', 'spawnedBy'] as const) {
        if ((local as any)[k] == null && (sc as any)[k] != null) (lineageFill as any)[k] = (sc as any)[k];
    }
    const needsLineage = Object.keys(lineageFill).length > 0;
    // lastActiveAt is likewise not a content field: local writes win on
    // _version, so without this the server's activity time was discarded
    // every cycle and the sidebar recency filter judged the row by a stale
    // local value (a fork kept its source's time).  Forward-only.
    const scActive = sc.lastActiveAt || 0;
    const activeAhead = scActive > (local.lastActiveAt || 0);
    // createdAt is server-stamped and unversioned too.  Earliest wins, so
    // this only ever fills a missing value or moves it earlier.
    const createdFill = createdAtPatch(sc.createdAt, local.createdAt);
    const createdChanged = createdFill.createdAt !== undefined
        && createdFill.createdAt !== local.createdAt;
    if (needsLineage
        || activeAhead
        || createdChanged
        || scBead !== (local.openBeadCount ?? 0)
        || scWork !== (local.openWorkItemCount ?? 0)) {
        return {
            action: 'set',
            record: {
                ...local,
                ...lineageFill,
                ...(activeAhead ? { lastActiveAt: scActive } : {}),
                ...(createdChanged ? createdFill : {}),
                openBeadCount: scBead,
                openWorkItemCount: scWork,
            },
        };
    }

    return { action: 'keep-local' };
}

// ---------------------------------------------------------------------------
// Reference-reuse predicate for the post-merge React-state commit.
// ---------------------------------------------------------------------------

/**
 * Decide whether the previous React-state object for a conversation can be
 * reused (reference-preserved) instead of adopting the freshly merged record.
 *
 * This is a render-perf optimization: reusing the prev reference when nothing
 * user-visible changed prevents a re-render cascade through the sidebar's
 * memoized tree.  But it must compare EVERY field the sidebar renders —
 * including the open-work counts, which are server-derived signals that change
 * WITHOUT a _version bump (parking a bead writes the fallback bead store, not
 * the chat record, so _version is unchanged).  A version-gated comparison
 * therefore can't see a count change; omitting the explicit count check here
 * reused the stale prev object and the corrected count from the merge was
 * silently discarded — the sidebar bead/work indicator never updated.
 *
 * Returns true when `existing` is safe to reuse (no observable change).
 */
export function canReusePrevConversation(mc: any, existing: any): boolean {
    return Boolean(existing)
        && (mc._version || 0) <= (existing._version || 0)
        && (mc.messages?.length || 0) <= (existing.messages?.length || 0)
        && mc.title === existing.title
        && mc.folderId === existing.folderId
        && mc.isGlobal === existing.isGlobal
        && mc.delegateMeta?.status === existing.delegateMeta?.status
        && mc.hasUnreadResponse === existing.hasUnreadResponse
        && mc.unreadOutcome === existing.unreadOutcome
        // Both drive a rendered row badge (see chatTreeHash.ts, which hashes
        // the same two fields for the sidebar's tree memo). Omitting them
        // here reuses the stale object and discards the flags the merge just
        // adopted — the same starved-render path as the counts below.
        && (mc.flags || []).join(',') === (existing.flags || []).join(',')
        && (mc.flagColor || '') === (existing.flagColor || '')
        && !!mc.pinned === !!existing.pinned
        // Selects the row's leading glyph (SpawnGlyph).
        && (mc.spawnedBy || '') === (existing.spawnedBy || '')
        && (mc.openBeadCount || 0) === (existing.openBeadCount || 0)
        && (mc.openWorkItemCount || 0) === (existing.openWorkItemCount || 0);
}

// ---------------------------------------------------------------------------
// Message bodies held in memory
// ---------------------------------------------------------------------------
//
// A tab's heap follows the conversation text it holds: 412 MB + 2.8 MB per
// MB of text over 450 samples of one tab (death reports of 2026-12-19 to
// 2026-12-21), and that text only grew.  Every body a tab ever loaded
// stayed loaded, and every save in another tab loaded one more.  IndexedDB
// holds every body; a shell is hydrated from it when it is opened.

/** Loaded bodies kept besides the conversation on screen and those streaming. */
export const LOADED_BODY_KEEP = 32;

const touchedAt = (c: any): number => Math.max(c?.lastAccessedAt || 0, c?._version || 0);

/**
 * Ids of the conversations whose message bodies stay in memory: every id in
 * `pinned` (on screen, streaming) and the `cap` most recently touched of
 * the other loaded ones.
 */
export function bodiesToKeep(
    convs: readonly any[], pinned: ReadonlySet<string>, cap: number = LOADED_BODY_KEEP,
): Set<string> {
    const keep = new Set<string>(pinned);
    const loaded = convs.filter(c => c?.id && !c._isShell && !keep.has(c.id)
        && Array.isArray(c.messages) && c.messages.length > 0);
    loaded.sort((a, b) => touchedAt(b) - touchedAt(a));
    for (const c of loaded.slice(0, Math.max(0, cap))) keep.add(c.id);
    return keep;
}

/**
 * Whether the body `existing` holds in memory can be replaced by `mc`, the
 * shell of the same conversation just read from IndexedDB.  Only when
 * IndexedDB provably holds the same record: no older, and with at least as
 * many messages.  A conversation that was never saved (ephemeral) and one
 * of two messages or fewer are left as they are.
 */
export function canReleaseBody(mc: any, existing: any): boolean {
    if (!mc || !existing || mc._isShell !== true) return false;
    if (existing._isShell || existing.isEphemeral) return false;
    const held = Array.isArray(existing.messages) ? existing.messages.length : 0;
    if (held <= 2) return false;
    if (typeof mc._fullMessageCount !== 'number' || mc._fullMessageCount < held) return false;
    return (mc._version || 0) >= (existing._version || 0);
}

/**
 * Ids of the loaded conversations whose bodies are not kept by
 * `bodiesToKeep` and are large enough to be worth releasing.  Empty means a
 * release pass has nothing to do, and need not read IndexedDB.
 */
export function idleBodyIds(
    convs: readonly any[], pinned: ReadonlySet<string>, cap: number = LOADED_BODY_KEEP,
): string[] {
    const keep = bodiesToKeep(convs, pinned, cap);
    return convs
        .filter(c => c?.id && !keep.has(c.id) && !c._isShell && !c.isEphemeral
            && Array.isArray(c.messages) && c.messages.length > 2)
        .map(c => c.id);
}

/**
 * The release step on its own, for a tab the sync does not run in (a hidden
 * tab: the sync returns before its merge, and one hidden for 3.4 days held
 * 716 bodies, 347 MB of text; death report of 2026-12-23).
 *
 * Each idle body that `stored` (the shells read from IndexedDB, by id)
 * proves is held there is replaced by its own shell: the metadata this tab
 * holds, with the messages stripped.  Returns `convs` itself when nothing
 * was released.
 */
export function releaseIdleBodies<T extends { id: string }>(
    convs: readonly T[], stored: ReadonlyMap<string, any>,
    pinned: ReadonlySet<string>, cap: number = LOADED_BODY_KEEP,
): readonly T[] {
    const idle = new Set(idleBodyIds(convs, pinned, cap));
    if (idle.size === 0) return convs;
    let released = false;
    const next = convs.map(c => {
        if (!idle.has(c.id) || !canReleaseBody(stored.get(c.id), c)) return c;
        const shell = stripToShell(c) as any;
        if (!shell || shell._isShell !== true) return c;
        released = true;
        return shell as T;
    });
    return released ? next : convs;
}

/**
 * Cross-tab: whether a conversation another tab saved is taken as a shell.
 * Yes unless this tab shows it or already holds its body.  The broadcast
 * used to load the full body of every conversation saved anywhere into
 * every tab, including hidden tabs that had never opened it.
 */
export function adoptCrossTabAsShell(
    local: any | undefined, id: string, viewedId: string | null | undefined,
): boolean {
    if (id === viewedId) return false;
    return !local || local._isShell === true;
}

// ---------------------------------------------------------------------------
// Eager-hydration target selection
// ---------------------------------------------------------------------------

export interface HydrationSelection {
    /** Ids whose bodies to fetch now. */
    targets: string[];
    /** Ids left for on-open hydration; the caller marks these as fetched. */
    deferred: string[];
}

/**
 * Choose which eligible shell ids to hydrate eagerly.
 *
 * Over the cap, ids are ranked by recency and the remainder is deferred — the
 * caller marks deferred ids as fetched-this-session so they are not re-queued
 * every 30s, on the rationale that they hydrate when opened.
 *
 * That rationale is false for exactly one id: the conversation that is ALREADY
 * open never re-opens, so "on open" never comes.  Combined with an absent local
 * IDB record (shells are excluded from the IDB write), shouldFetchFull's
 * `!local` branch is then gated solely on that mark and the fetch never fires
 * again this session — pinning the visible conversation to a stale message list
 * while the server holds newer turns.  The active id is therefore exempt from
 * the cap and never deferred.
 */
export function selectHydrationTargets(
    eligible: string[],
    cap: number,
    activeId: string | null | undefined,
    recencyOf: (id: string) => number,
): HydrationSelection {
    if (eligible.length <= cap) return { targets: eligible.slice(), deferred: [] };
    const targets = eligible
        .slice()
        .sort((a, b) => recencyOf(b) - recencyOf(a))
        .slice(0, cap);
    if (activeId && eligible.includes(activeId) && !targets.includes(activeId)) {
        targets.unshift(activeId);
    }
    const chosen = new Set(targets);
    return { targets, deferred: eligible.filter(id => !chosen.has(id)) };
}

// ---------------------------------------------------------------------------
// Deletion-pass trust gate
// ---------------------------------------------------------------------------

/**
 * Whether the server's chat list is trustworthy enough to delete against.
 *
 * syncWithServer treats any local conversation absent from the server list as
 * deleted elsewhere.  Its per-conversation guards (active chat, 60s grace,
 * previously-seen-on-server) all presume the LIST is sound — and `listChats`
 * returns [] on a non-2xx response, which makes every previously-seen
 * conversation look deleted at once.  One 500 empties the sidebar.
 *
 * An empty list is credible only when we never knew the server to hold
 * anything: that is a genuinely empty project, where the pass is a no-op
 * anyway.  A shrunken-but-non-empty list is NOT suppressed — a real
 * cross-instance delete must still propagate.
 *
 * Known limit: this catches the empty case, which is the one an error path
 * actually produces (listChats either parses the full list or throws). A
 * server that returned a genuine subset would still over-delete.
 */
export function shouldRunDeletionPass(
    serverChatCount: number,
    locallyKnownServerIdCount: number,
): boolean {
    // A non-finite or negative count is a mis-shaped response, not evidence
    // that the server has chats; fall through to the suspicion branch.
    if (Number.isFinite(serverChatCount) && serverChatCount > 0) return true;
    // Cannot tell how many ids we have seen -> assume we have seen some, so
    // an empty list stays suspect.
    if (!Number.isFinite(locallyKnownServerIdCount)) return false;
    return locallyKnownServerIdCount === 0;
}

export interface CrossTabMergeCtx {
    /**
     * True when THIS tab is actively streaming into the conversation.
     * During streaming this tab's React state is the ONLY place the
     * in-flight turn exists — queueSave is debounced, so IndexedDB lags
     * behind by design.
     */
    isStreaming: boolean;
}

export type CrossTabMergeDecision =
    /** Local copy wins outright; leave the merged entry untouched. */
    | { action: 'keep-local' }
    /** Remote is newer and safe to adopt wholesale. */
    | { action: 'adopt-remote' }
    /**
     * Adopt remote's metadata but KEEP local's messages.  Used when the
     * remote record is genuinely newer (someone changed a flag, title,
     * folder…) but is message-stale relative to a stream in flight here.
     */
    | { action: 'adopt-metadata-only' };

/**
 * Decide how to merge one remote conversation into the local copy during a
 * CROSS-TAB broadcast (`conversations-changed`).
 *
 * The periodic server sync refuses to run at all while any conversation is
 * streaming (see ChatContext: "the server poll would race with
 * addMessageToConversation / queueSave and clobber in-progress conversation
 * data").  The broadcast receiver had no equivalent protection, so a
 * metadata mutation in another tab — a conversation flag toggle, which
 * calls mutateConversationMeta and stamps `_version: Date.now()` — would
 * re-enter the merge mid-stream and do exactly what that guard exists to
 * prevent.
 *
 * The escape hatch that made it destructive is `localMsgCount <= 2`.  It
 * exists so an authoritative remote record can replace a local stub, and is
 * correct at rest.  But a conversation early in its life is *legitimately*
 * at 1–2 messages while streaming, so a fresher-but-message-stale IDB
 * record satisfied both halves of the condition and replaced live state,
 * dropping the human turn the response was answering.
 *
 * Rather than skip the merge outright (which would make cross-tab flags
 * invisible until the stream ended — the feature the broadcast is for), a
 * streaming conversation adopts remote METADATA and keeps local messages.
 */
export function decideCrossTabMerge(
    local: any | undefined,
    remote: any,
    ctx: CrossTabMergeCtx
): CrossTabMergeDecision {
    if (!local) return { action: 'adopt-remote' };

    // Version gate is unchanged: an older remote is never adopted.
    if ((remote._version || 0) <= (local._version || 0)) {
        return { action: 'keep-local' };
    }

    const localMsgCount = local.messages?.length || 0;
    const remoteMsgCount = remote.messages?.length || 0;

    // Streaming: messages are never taken from remote, at any count.  Even
    // an EQUAL count can differ in content — the committed human turn may
    // be newer than the one IndexedDB holds.
    if (ctx.isStreaming) return { action: 'adopt-metadata-only' };

    if (remoteMsgCount >= localMsgCount || localMsgCount <= 2) {
        return { action: 'adopt-remote' };
    }
    // Fewer messages remotely because another tab deleted or rewound them:
    // adopt, or this tab keeps the removed messages and writes them back.
    if (shrinkExplainedByTombstones(local.messages, remote)) {
        return { action: 'adopt-remote' };
    }
    return { action: 'keep-local' };
}

/**
 * Apply a decision of `adopt-metadata-only`: every remote field EXCEPT the
 * message list.  Written as an exclusion rather than a field allowlist so a
 * newly-added metadata field (the next `flags`) propagates cross-tab
 * without needing to be remembered here.
 */
export function adoptMetadataOnly(local: any, remote: any): any {
    return { ...remote, messages: local.messages || [], isActive: local.isActive ?? true };
}

// ---------------------------------------------------------------------------
// Post-sync active-conversation rehydration
// ---------------------------------------------------------------------------

/** True when every message in `fullerMsgs` that the local record lacks is
 *  tombstoned on the local record, and at least one is: the local list is
 *  shorter because the user deleted or rewound, not because it is partial.
 *  Mirror of shrinkExplainedByTombstones with the roles swapped; id-less
 *  messages are matched by content fingerprint there too. */
export function growthExplainedByTombstones(local: any, fullerMsgs: any[] | undefined): boolean {
    return extraExplainedByTombstones(fullerMsgs, local);
}

/**
 * Whether syncWithServer's post-sync step may replace the ACTIVE
 * conversation's messages with a longer copy from IndexedDB or the server.
 *
 * That step exists for a genuine hydration gap (a shell, or a lazy-load
 * clobbered by the sync commit) and used to fire on bare length: any active
 * conversation holding <= 2 messages adopted any longer copy it found.  An
 * edit-and-resubmit near the top of a long conversation produces exactly
 * that shape on purpose — replaceMessages truncates to the edited message
 * — while the debounced IDB save and the server rewind are still landing,
 * so a sync tick (or the stream-end sync) restored the removed tail and the
 * new answer was appended after it.  The request itself was correct; only
 * the display regressed.
 *
 * A longer copy is adopted only when the local record is a shell, or is no
 * newer than the copy and does not tombstone the copy's extra messages.
 * Nothing is adopted while the conversation is streaming: mid-turn the
 * local state is authoritative (same rule as decideCrossTabMerge).
 */
export function shouldRehydrateActiveFromFuller(
    local: any,
    candidate: any,
    ctx: { isStreaming: boolean },
): boolean {
    if (!local || !candidate) return false;
    const localMsgs = Array.isArray(local.messages) ? local.messages : [];
    const candMsgs = Array.isArray(candidate.messages) ? candidate.messages : [];
    if (candMsgs.length <= localMsgs.length) return false;
    if (ctx.isStreaming) return false;
    if (local._isShell) return true;
    // A local record newer than the copy shrank deliberately; the copy is stale.
    if ((local._version || 0) > (candidate._version || 0)) return false;
    if (growthExplainedByTombstones(local, candMsgs)) return false;
    return true;
}

// ---------------------------------------------------------------------------
// Bulk hydration
// ---------------------------------------------------------------------------

/**
 * Whether adopting `full` (a server record from bulk hydration) would drop
 * messages the in-memory record holds, with nothing on the server saying
 * they were deleted.
 *
 * A newer, shorter server record is not proof of a deliberate shrink.
 * Backend writers (handoff_write, bead tools, context auto-vivify) re-stamp
 * _version on whatever messages are on disk, which may not yet include an
 * assistant reply that only streamed to the browser.  Adopting that record
 * removed the reply from screen, the post-sync rehydration put it back from
 * IndexedDB, and the cycle repeated every sync tick.  Only tombstones on the
 * server record (written by rewind and message delete) justify the shrink.
 */
export function hydrationWouldDropMessages(local: any, full: any): boolean {
    if (!local || local._isShell) return false;
    const localMsgs: any[] = Array.isArray(local.messages) ? local.messages : [];
    if (localMsgs.length === 0) return false;
    const fullMsgs: any[] = Array.isArray(full?.messages) ? full.messages : [];
    if (droppedMessages(localMsgs, fullMsgs).length === 0) return false;
    return !shrinkExplainedByTombstones(localMsgs, full);
}

/**
 * Put the conversations this tab is streaming back as live state holds them.
 *
 * The server sync builds its result from IndexedDB shells and the server's
 * list.  For a conversation this tab is streaming, neither is current: the
 * turn's messages are in React state first.  Each `merged` entry whose id is
 * in `protectedIds` is replaced by the object in `live`, and a protected
 * conversation that `live` holds and `merged` lacks is appended when
 * `belongs` accepts it (it may be in another project's list).  `merged` is
 * returned itself when nothing changes, so an idle cycle makes no new array.
 */
export function keepLiveConversations<T extends { id: string }>(
    merged: T[],
    live: readonly T[],
    protectedIds: ReadonlySet<string>,
    belongs: (c: T) => boolean,
): T[] {
    if (protectedIds.size === 0) return merged;
    const liveById = new Map<string, T>();
    for (const c of live) {
        if (c && protectedIds.has(c.id)) liveById.set(c.id, c);
    }
    if (liveById.size === 0) return merged;
    let changed = false;
    const seen = new Set<string>();
    const out = merged.map(c => {
        const held = liveById.get(c.id);
        if (!held) return c;
        seen.add(c.id);
        if (held !== c) changed = true;
        return held;
    });
    liveById.forEach((held, id) => {
        if (seen.has(id) || !belongs(held)) return;
        out.push(held);
        changed = true;
    });
    return changed ? out : merged;
}

/**
 * Fold a full server record from bulk hydration into the in-memory one.
 * Returns `local` unchanged when it is newer.  Otherwise the server's
 * metadata and _version are adopted; its messages are adopted unless that
 * would drop local messages (hydrationWouldDropMessages).  Taking the
 * server's _version while keeping the longer list leaves the push filter
 * seeing equal versions and more local messages, so the next sync pushes
 * them instead of treating the server as having shrunk past local.
 */
export function applyHydratedChat(local: any, full: any, projectId: string): any {
    if ((local?._version || 0) > (full?._version || 0)) return local;
    const fullDisplayMode = full.displayMode;
    const displayMode = fullDisplayMode === 'raw' || fullDisplayMode === 'pretty'
        ? fullDisplayMode : local.displayMode;
    // An adopted list keeps the message objects this tab already holds
    // wherever they are equal (utils/messageReuse.ts), so the old list and
    // the new one share their text instead of each holding a copy.
    const messages = hydrationWouldDropMessages(local, full)
        ? local.messages
        : reuseEqualMessages(local.messages, full.messages ?? local.messages);
    return {
        ...local,
        ...full,
        messages,
        title: mergeTitle(full.title, local.title) ?? local.title,
        displayMode,
        _isShell: false,
        _fullMessageCount: undefined,
        projectId: full.projectId || projectId,
        folderId: full.groupId || full.folderId || local.folderId || null,
        delegateMeta: full.delegateMeta || local.delegateMeta || null,
        isActive: full.isActive !== false,
        _version: full._version || Date.now(),
    };
}
