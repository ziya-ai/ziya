/**
 * Conversation Sync API - bridges frontend conversations to server-side storage.
 * 
 * Server stores chats at /api/v1/projects/{projectId}/chats.
 * Frontend stores conversations in IndexedDB.
 * This module syncs between the two.
 */

import {
  timedFetchJson,
  timedFetchOk,
  SyncHttpError,
  LIST_TIMEOUT_MS,
  SINGLE_TIMEOUT_MS,
  BULK_TIMEOUT_MS,
  MUTATE_TIMEOUT_MS,
} from './timedFetch';
import { SEARCH_RESULT_LIMIT } from '../utils/titleSearch';

export interface ServerChat {
  id: string;
  title: string;
  groupId?: string | null;
  contextIds?: string[];
  skillIds?: string[];
  additionalFiles?: string[];
  additionalPrompt?: string | null;
  messages: any[];
  createdAt: number;
  isGlobal?: boolean;
  lastActiveAt: number;
  // Frontend-preserved fields
  projectId?: string;
  isActive?: boolean;
  folderId?: string | null;
  hasUnreadResponse?: boolean;
  displayMode?: string;
  lastAccessedAt?: number | null;
  // Derived open-work counts from the server summary path (always present, 0+).
  openBeadCount?: number;
  openWorkItemCount?: number;
  [key: string]: any;  // Extra fields preserved by server
}

export interface BulkSyncResult {
  created: number;
  updated: number;
  skipped: number;
  errors: Array<{ id: string; error: string }>;
}

const BASE = '/api/v1/projects';

/**
 * Get project-scoping header for server-side request isolation.
 */
function projectHeaders(): Record<string, string> {
  const path = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
  return path ? { 'X-Project-Root': path } : {};
}

export interface SearchChatsOpts {
  allProjects?: boolean;
  caseSensitive?: boolean;
  maxSnippetLength?: number;
  sort?: 'relevance' | 'newest' | 'oldest';
  /** Most conversations to return (default SEARCH_RESULT_LIMIT). */
  limit?: number;
  /** Aborting it cancels the request; searchChats then rejects. */
  signal?: AbortSignal;
}

// Names this page to the server, which ends a page's earlier search when
// a newer one arrives from it.
const SEARCH_CLIENT_ID =
  `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

/**
 * Server-side conversation search. Scans chat files on the server one at a
 * time and returns SearchResult-shaped objects, avoiding loading every
 * conversation's full message bodies into the browser just to substring-scan.
 * allProjects=false searches strictly the given project.
 * sort selects ordering: weighted relevance score, or last activity asc/desc.
 * Returns null on transport failure so callers can fall back to a local scan.
 * A search that was cancelled (opts.signal aborted, or the server ended it
 * for a newer one from this page) rejects with an AbortError instead: there
 * is nothing to fall back for.
 */
export async function searchChats(
  projectId: string,
  query: string,
  opts: SearchChatsOpts = {}
): Promise<any[] | null> {
  const params = new URLSearchParams({
    q: query,
    all_projects: String(!!opts.allProjects),
    case_sensitive: String(!!opts.caseSensitive),
    max_snippet_length: String(opts.maxSnippetLength ?? 150),
    sort: opts.sort ?? 'relevance',
    limit: String(opts.limit ?? SEARCH_RESULT_LIMIT),
    client: SEARCH_CLIENT_ID,
  });
  try {
    const url = `${BASE}/${projectId}/chats/search?${params.toString()}`;
    return await timedFetchJson<any[]>(url,
      { headers: projectHeaders(), signal: opts.signal },
      LIST_TIMEOUT_MS, 'searchChats');
  } catch (e) {
    if (opts.signal?.aborted) throw e;
    if (e instanceof SyncHttpError && e.status === 409) {
      throw new DOMException('Search superseded by a newer one', 'AbortError');
    }
    // Unchanged contract: every failure (status, transport, deadline)
    // degrades to the local scan.
    console.debug('Server search failed, will fall back to local:', e);
    return null;
  }
}

export async function listChats(projectId: string, includeMessages = false): Promise<ServerChat[]> {
  try {
    return await timedFetchJson<ServerChat[]>(
      `${BASE}/${projectId}/chats?include_messages=${includeMessages}`,
      { headers: projectHeaders() },
      LIST_TIMEOUT_MS,
      'listChats',
    );
  } catch (e) {
    if (e instanceof SyncHttpError) {
      console.debug('Failed to list chats from server:', e.status);
      return [];
    }
    // Transport failure or our own deadline: THROW rather than return [].
    // An empty array is not a safe stand-in for "we could not ask" — the
    // caller's deletion pass treats any previously-seen conversation absent
    // from this list as deleted elsewhere, so a silent [] would stage the
    // whole project for local removal.  Throwing routes to syncWithServer's
    // catch, which abandons the cycle and still runs its finally.
    throw e;
  }
}

/**
 * Discriminated outcome of a single-chat fetch.
 *
 * getChat() collapses every SyncHttpError to null, so a 404 ("this project
 * has no such chat") is indistinguishable from a 500 ("the server broke
 * while answering").  Shell recovery must tell them apart: a 404 is a
 * terminal fact that retrying cannot change, whereas a 5xx is transient.
 * Reporting a 404 as "unreachable" asked the user to reopen and retry a
 * conversation that would fail identically every time.
 *
 * Deadline and transport failures still THROW rather than surfacing here.
 * They are not answers about whether the chat exists, and a caller that
 * treated "we could not ask" as authoritative absence would act on a fact
 * the server never asserted.
 */
export type GetChatResult =
  /** The server returned the chat. */
  | { ok: true; chat: ServerChat }
  /** 404: the server authoritatively has no such chat.  Terminal. */
  | { ok: false; kind: 'absent' }
  /** Any other HTTP status: the server could not answer.  Retryable. */
  | { ok: false; kind: 'error'; status: number };

export async function getChatResult(projectId: string, chatId: string): Promise<GetChatResult> {
  try {
    const chat = await timedFetchJson<ServerChat>(
      `${BASE}/${projectId}/chats/${chatId}`,
      { headers: projectHeaders() },
      SINGLE_TIMEOUT_MS,
      'getChat',
    );
    return { ok: true, chat };
  } catch (e) {
    if (e instanceof SyncHttpError) {
      return e.status === 404
        ? { ok: false, kind: 'absent' }
        : { ok: false, kind: 'error', status: e.status };
    }
    // Deadline breach or transport failure: not an existence answer.
    throw e;
  }
}

/**
 * Back-compatible wrapper: null for BOTH "absent" and "server error".
 *
 * Eight call sites depend on this collapsing shape, so it is preserved
 * exactly rather than migrated.  Callers that must distinguish the two --
 * currently only shell recovery -- use getChatResult directly.
 */
export async function getChat(projectId: string, chatId: string): Promise<ServerChat | null> {
  const r = await getChatResult(projectId, chatId);
  return r.ok ? r.chat : null;
}

export async function bulkSync(projectId: string, chats: ServerChat[]): Promise<BulkSyncResult> {
  // Defense-in-depth: never push shells.  Shells have messages stripped
  // to first+last (or blanked content) for sidebar memory reasons.
  // Pushing them to the server truncates the authoritative record —
  // this caused the April-2026 chat-history loss.
  const _filtered: ServerChat[] = [];
  let _dropped = 0;
  for (const c of chats) {
    const anyC = c as any;
    if (anyC?._isShell) { _dropped++; continue; }
    if (typeof anyC?._fullMessageCount === 'number'
      && Array.isArray(anyC.messages)
      && anyC.messages.length < anyC._fullMessageCount) {
      _dropped++;
      continue;
    }
    _filtered.push(c);
  }
  if (_dropped > 0) {
    console.warn(`⚠️ bulkSync: dropped ${_dropped} shell/partial chats to protect server records`);
  }
  chats = _filtered;
  if (chats.length === 0) return { created: 0, updated: 0, skipped: 0, errors: [] };

  // Batch by serialized size as well as count.  The server refuses any body
  // over 20 MB before the handler runs (RequestSizeMiddleware, app/server.py).
  // With count-only chunking one large conversation failed its whole batch:
  // every chat in it -- including a just-created one, which then 404'd on
  // read -- stayed unsynced, and the next poll rebuilt the same batch.
  const aggregate: BulkSyncResult = { created: 0, updated: 0, skipped: 0, errors: [] };
  for (const batch of planBulkSyncBatches(chats)) {
    const r = await postBulkSyncBatch(projectId, batch);
    aggregate.created += r.created;
    aggregate.updated += r.updated;
    aggregate.skipped += r.skipped;
    aggregate.errors.push(...r.errors);
  }
  return aggregate;
}

/** Largest serialized batch sent in one POST; well under the server's 20 MB ceiling. */
export const BULK_SYNC_MAX_BYTES = 8 * 1024 * 1024;
export const BULK_SYNC_MAX_CHATS = 50;

export interface BulkSyncBatch {
  ids: string[];
  /** Each chat already JSON-serialized, so it is stringified once. */
  parts: string[];
  bytes: number;
}

/** UTF-8 byte length -- what Content-Length counts -- without allocating. */
export function utf8ByteLength(s: string): number {
  let n = 0;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (c < 0x80) n += 1;
    else if (c < 0x800) n += 2;
    else if (c >= 0xd800 && c <= 0xdbff && i + 1 < s.length) { n += 4; i++; }
    else n += 3;
  }
  return n;
}

/**
 * Group chats into batches of at most maxChats and at most maxBytes
 * serialized.  A chat larger than maxBytes on its own gets a batch to
 * itself, so if the server refuses it, it is the only chat that fails.
 */
export function planBulkSyncBatches(
  chats: ServerChat[],
  maxBytes: number = BULK_SYNC_MAX_BYTES,
  maxChats: number = BULK_SYNC_MAX_CHATS,
): BulkSyncBatch[] {
  const batches: BulkSyncBatch[] = [];
  let cur: BulkSyncBatch = { ids: [], parts: [], bytes: 0 };
  for (const c of chats) {
    const part = JSON.stringify(c);
    const bytes = utf8ByteLength(part) + 1; // + the ',' separator
    if (cur.ids.length > 0 && (cur.bytes + bytes > maxBytes || cur.ids.length >= maxChats)) {
      batches.push(cur);
      cur = { ids: [], parts: [], bytes: 0 };
    }
    cur.ids.push(String(c.id));
    cur.parts.push(part);
    cur.bytes += bytes;
  }
  if (cur.ids.length > 0) batches.push(cur);
  return batches;
}

function splitBatch(b: BulkSyncBatch, from: number, to: number): BulkSyncBatch {
  const parts = b.parts.slice(from, to);
  return {
    ids: b.ids.slice(from, to),
    parts,
    bytes: parts.reduce((n, p) => n + utf8ByteLength(p) + 1, 0),
  };
}

async function postBulkSyncBatch(projectId: string, batch: BulkSyncBatch): Promise<BulkSyncResult> {
  try {
    return await timedFetchJson<BulkSyncResult>(
      `${BASE}/${projectId}/chats/bulk-sync`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...projectHeaders() },
        // Byte-identical to JSON.stringify({ chats }).
        body: `{"chats":[${batch.parts.join(',')}]}`,
      },
      BULK_TIMEOUT_MS,
      'bulkSync',
    );
  } catch (e) {
    if (!(e instanceof SyncHttpError)) throw e;
    if (e.status === 413 && batch.ids.length > 1) {
      // The server limit is lower than the planner assumed; halve and retry
      // so the chats that fit still land.
      const mid = Math.ceil(batch.ids.length / 2);
      const agg: BulkSyncResult = { created: 0, updated: 0, skipped: 0, errors: [] };
      for (const half of [splitBatch(batch, 0, mid), splitBatch(batch, mid, batch.ids.length)]) {
        const r = await postBulkSyncBatch(projectId, half);
        agg.created += r.created;
        agg.updated += r.updated;
        agg.skipped += r.skipped;
        agg.errors.push(...r.errors);
      }
      return agg;
    }
    const mb = (batch.bytes / (1024 * 1024)).toFixed(1);
    const error = e.status === 413
      ? `HTTP 413: chat is ${mb} MB serialized, over the server's request size limit`
      : `HTTP ${e.status}`;
    console.error(
      `Bulk sync failed: ${error} (${batch.ids.length} chat(s): ` +
      `${batch.ids.map(id => id.slice(0, 8)).join(', ')})`,
    );
    return { created: 0, updated: 0, skipped: 0, errors: batch.ids.map(id => ({ id, error })) };
  }
}

/**
 * Delete a chat from server-side storage.
 * Returns true if deleted (or already gone), false on unexpected error.
 */
export async function deleteChat(projectId: string, chatId: string): Promise<boolean> {
  const res = await timedFetchOk(
    `${BASE}/${projectId}/chats/${chatId}`,
    { method: 'DELETE', headers: projectHeaders() },
    MUTATE_TIMEOUT_MS,
    'deleteChat',
  );
  // 404 is fine — already deleted by another instance
  return res.ok || res.status === 404;
}

/**
 * Move a chat to another project in ONE server-side step.
 * status is 'moved', or 'absent' when the source project has no such chat on
 * the server (it was never synced from there); throws on any other failure.
 * note is the system message the server appended to the record, naming both
 * projects and their root directories.
 */
export interface MoveChatResult {
  status: 'moved' | 'absent';
  note?: any;
}

export async function moveChat(
  sourceProjectId: string, targetProjectId: string, chatId: string,
): Promise<MoveChatResult> {
  try {
    const body = await timedFetchJson<{ note?: any } | null>(
      `${BASE}/${sourceProjectId}/chats/${chatId}/move`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...projectHeaders() },
        body: JSON.stringify({ targetProjectId }),
      },
      MUTATE_TIMEOUT_MS,
      'moveChat',
    );
    return { status: 'moved', note: body?.note };
  } catch (e) {
    if (e instanceof SyncHttpError && e.status === 404) return { status: 'absent' };
    throw e;
  }
}

// ── Message-level operations ────────────────────────────────────────
//
// bulk-sync merges messages by id and can never remove one or change its
// content (app/utils/chat_message_ops.py).  Every shrink or edit of the
// message list is therefore an explicit intent sent to its own endpoint.
// See design/conversation-single-writer.md, 2026-09-25 shrink-path audit.

/** How the server finds a message: by id, or — for a legacy message held
 *  locally without the server's id — by index verified against role and the
 *  leading content.  Lengths are in code points to match Python's len(). */
export interface MessageLocator {
  messageId?: string;
  index: number;
  role?: string;
  contentHead?: string;
  contentLength?: number;
}

const LOCATOR_HEAD_CHARS = 200;

export function messageLocator(
  messages: ReadonlyArray<{ id?: string; role?: string; content?: string }>,
  index: number,
): MessageLocator {
  const m = messages[index] || {};
  const points = Array.from(typeof m.content === 'string' ? m.content : '');
  const loc: MessageLocator = {
    index,
    role: m.role,
    contentHead: points.slice(0, LOCATOR_HEAD_CHARS).join(''),
    contentLength: points.length,
  };
  if (m.id) loc.messageId = m.id;
  return loc;
}

/** The project whose directory holds a conversation's record.  A global chat
 *  surfaced into this project lives in its home project; mirrors the owner
 *  rule in conversationToServerChat.  Falls back to the viewing project that
 *  ProjectContext publishes on window (as projectHeaders does for the path),
 *  so per-message components need not subscribe to useProject. */
export function ownerProjectId(
  conv: { projectId?: string } | undefined | null,
  viewingProjectId?: string | null,
): string | undefined {
  return (conv && conv.projectId) || viewingProjectId
    || (window as any).__ZIYA_CURRENT_PROJECT_ID__ || undefined;
}

export interface MessageOpResult {
  ok: boolean;
  /** HTTP status on failure; 404 means the chat is not on the server yet
   *  (a new conversation before its first sync), which callers may ignore. */
  status?: number;
  _version?: number;
  messageCount?: number;
}

async function messageOp(
  projectId: string | undefined,
  path: string,
  method: 'POST' | 'PATCH' | 'DELETE',
  body: Record<string, unknown>,
  label: string,
): Promise<MessageOpResult> {
  if (!projectId) return { ok: false, status: 0 };
  try {
    const out = await timedFetchJson<MessageOpResult>(
      `${BASE}/${projectId}/${path}`,
      {
        method,
        headers: { 'Content-Type': 'application/json', ...projectHeaders() },
        body: JSON.stringify(body),
      },
      MUTATE_TIMEOUT_MS,
      label,
    );
    return { ...out, ok: true };
  } catch (e) {
    if (e instanceof SyncHttpError) {
      if (e.status !== 404) console.warn(`${label}: HTTP ${e.status}`);
      return { ok: false, status: e.status };
    }
    console.warn(`${label} failed:`, e);
    return { ok: false, status: 0 };
  }
}

/** Drop every message after the located human message, optionally replacing
 *  its text/images (resubmit, edit-and-resubmit).  Must complete BEFORE the
 *  resubmitted turn's answer is synced: id-merge only adds, so a rewind that
 *  landed after the answer would remove the answer as well. */
export function rewindMessages(
  projectId: string | undefined, chatId: string, locator: MessageLocator,
  edit?: { text: string; images: unknown[] | null },
): Promise<MessageOpResult> {
  return messageOp(projectId, `chats/${chatId}/rewind`, 'POST', { ...locator, ...(edit || {}) }, 'rewindMessages');
}

export function deleteMessage(
  projectId: string | undefined, chatId: string, locator: MessageLocator,
): Promise<MessageOpResult> {
  const id = encodeURIComponent(locator.messageId || '_');
  return messageOp(projectId, `chats/${chatId}/messages/${id}`, 'DELETE', { ...locator }, 'deleteMessage');
}

export function patchMessage(
  projectId: string | undefined, chatId: string, locator: MessageLocator,
  patch: { content?: string; images?: unknown[] | null },
): Promise<MessageOpResult> {
  const id = encodeURIComponent(locator.messageId || '_');
  return messageOp(projectId, `chats/${chatId}/messages/${id}`, 'PATCH', { ...locator, ...patch }, 'patchMessage');
}

/**
 * Convert a frontend Conversation to a ServerChat for syncing.
 */
export function conversationToServerChat(conv: any, projectId: string): ServerChat {
  // folderId is the frontend's single source of truth for folder
  // membership; groupId is only the server's storage name for the same
  // concept.  A conversation object can carry a STALE groupId left over
  // from an earlier server read — folder moves patch folderId only and
  // never update groupId.  Spreading ...conv would then push the stale
  // groupId alongside the new folderId; the server prefers the explicit
  // incoming groupId (chats.py bulk-sync guard) and read-back resolves
  // `groupId || folderId`, so the conversation snaps back to its old
  // folder.  Force groupId to mirror folderId here so both sides stay
  // consistent and any pre-existing divergence self-heals on next push.
  //
  // The absent-vs-null distinction is load-bearing: an explicit move to
  // ROOT sets folderId===null (present), which must win over a stale
  // groupId — a `??` chain would wrongly fall through to groupId and
  // snap the conversation back.  Only fall back to groupId when folderId
  // is genuinely absent (undefined), e.g. a server-hydrated record that
  // carries only groupId and hasn't been mapped to folderId yet.
  const resolvedFolderId =
    conv.folderId !== undefined ? conv.folderId : (conv.groupId ?? null);
  // Preserve the TRUE owner of a chat rather than re-stamping it with the
  // project currently being viewed.  Global chats from other projects are
  // surfaced into this project's sidebar and hydrated into IndexedDB carrying
  // their real owner's projectId (see syncMerge).  Forcing `projectId` to the
  // viewing project here made the next bulk-sync clone the chat into the
  // viewed project's dir and re-stamp it as local — producing cross-project
  // duplicates with divergent groupId/isGlobal (a chat that "reappeared under
  // the wrong global group" / "went missing" in its home project).  Only fall
  // back to the viewing project for a genuinely new local chat that has no
  // owner yet.
  const ownerProjectId = conv.projectId || projectId;
  // Server-owned handoff state (design/conversation-handoff.md).  The
  // backend writes handoffDraft (handoff_write tool), handoff and
  // handedOffTo (commit endpoint); this object only MIRRORS them from the
  // last full fetch.  Pushing the mirror back would revert a draft the
  // model merged mid-turn on the very next sync — the same class of bug
  // _beads had, which is why the frontend never carries _beads at all.
  // User edits go through the handoff PATCH endpoints, not bulk-sync.
  // Destructure rather than delete so the rendered object is untouched.
  const { handoffDraft: _hd, handoff: _h, handedOffTo: _hto, handoffDraftFor: _hdf, ...pushable } = conv;
  return {
    ...pushable,
    projectId: ownerProjectId,
    folderId: resolvedFolderId,
    groupId: resolvedFolderId,
    lastActiveAt: conv.lastAccessedAt || conv.lastActiveAt || Date.now(),
    createdAt: conv.createdAt || conv.lastAccessedAt || Date.now(),
    messages: (conv.messages || []).map((m: any) => ({
      ...m,
      id: m.id || `msg-${Date.now()}-${Math.random().toString(36).slice(2)}`,
      timestamp: m._timestamp || m.timestamp || Date.now(),
    })),
  };
}

/**
 * Atomically set a chat's isGlobal flag on the server.
 *
 * Server is the single source of truth for the global flag.  Frontend
 * should call this rather than mutating the flag locally and waiting
 * for the bulk-sync debounce to round-trip — the dedicated endpoint
 * gives immediate, durable, race-free semantics.  The next periodic
 * sync mirrors the on-disk state into IDB.
 *
 * Returns the updated chat on success, null on failure.
 */
export async function setChatGlobal(
  projectId: string,
  chatId: string,
  isGlobal: boolean
): Promise<ServerChat | null> {
  try {
    const headers: Record<string, string> = { 'Content-Type': 'application/json', ...projectHeaders() };
    return await timedFetchJson<ServerChat>(
      `${BASE}/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(chatId)}/global`,
      { method: 'POST', headers, body: JSON.stringify({ isGlobal }) },
      MUTATE_TIMEOUT_MS,
      'setChatGlobal',
    );
  } catch (e) {
    console.warn('📡 setChatGlobal failed:', e);
    return null;
  }
}

/**
 * Fetch many chats in a single request.
 *
 * Per-request /chats/{id} fetches under high parallelism are an order
 * of magnitude slower than isolated fetches due to server-side lock
 * contention.  This endpoint bundles N reads into one call, paying
 * the per-request overhead once.
 *
 * Returns {chats, missing} on success, null on network failure.
 * Caller is responsible for chunking large id lists if needed.
 */
export async function bulkGetChats(
  projectId: string,
  ids: string[]
): Promise<{ chats: ServerChat[]; missing: string[] } | null> {
  if (ids.length === 0) return { chats: [], missing: [] };
  try {
    const headers: Record<string, string> = { 'Content-Type': 'application/json', ...projectHeaders() };
    return await timedFetchJson<{ chats: ServerChat[]; missing: string[] }>(
      `${BASE}/${encodeURIComponent(projectId)}/chats/bulk-get`,
      { method: 'POST', headers, body: JSON.stringify({ ids }) },
      BULK_TIMEOUT_MS,
      'bulkGetChats',
    );
  } catch (e) {
    console.warn('📡 bulkGetChats failed:', e);
    return null;
  }
}
