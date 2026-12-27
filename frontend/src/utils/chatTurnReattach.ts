/**
 * Decide whether a conversation should reattach to a server-side chat turn.
 *
 * A chat turn is a server-owned task (app/agents/chat_turn_relay.py); the
 * HTTP response is only a subscriber.  After a tab reload, or when a second
 * browser opens a conversation another browser is driving, this tab has no
 * stream for a turn the server may still be running — or may have finished
 * while nobody was watching, in which case the relay's retained buffer is
 * the ONLY copy of the answer (the frontend persists assistant messages
 * from a live stream, not from the server).
 *
 * Pure: no fetch, no React.  The watcher supplies the status it fetched
 * and the local facts; this decides.  Kept separate so the four "do not
 * reattach" cases below are testable — each one, wrong, is a duplicated
 * or resurrected answer, which is worse than a missing one.
 */
import type { Message } from './types';
import { timedFetchJson } from '../api/timedFetch';

/** Shape of GET /api/chat/turn/{conversation_id}. */
export interface ChatTurnStatus {
  conversation_id: string;
  turn_id: string;
  active: boolean;
  held: boolean;
  /** Why the turn is held: `tool:<id>` around a tool call, `consent:<id>`
   *  while a tool call waits for approval (utils/consentWaitStore.ts). */
  hold_reasons?: string[];
  cancelled: boolean;
  error: string | null;
  /** Epoch SECONDS (server-side time.time()). */
  started_at: number;
  finished_at: number | null;
  subscribers: number;
  buffered_frames: number;
  dropped_frames: number;
  /** The server saves this turn's answer itself (app/utils/server_turn.py);
   *  a browser must not reattach and save a second copy. */
  server_authored?: boolean;
  /** Why the relay ended the turn: 'completed', 'stopped', 'superseded',
   *  'unwatched', 'server_shutdown', 'server_restart', 'error'. */
  end_reason?: string | null;
}

export type ReattachDecision =
  | { reattach: true; question: string; turnId: string }
  | { reattach: false; reason: string };

// A user message sent this much BEFORE the turn started is still "the
// question this turn answers" — covers clock skew and the client-side
// timestamp being stamped before the POST leaves.
const START_SLACK_MS = 60_000;

function lastMessage(messages: Message[]): Message | undefined {
  for (let i = messages.length - 1; i >= 0; i--) {
    if (!messages[i].muted) return messages[i];
  }
  return undefined;
}

export function decideReattach(
  status: ChatTurnStatus | null,
  messages: Message[],
  streamingLocally: boolean,
  alreadyReattachedTurnIds: ReadonlySet<string>,
): ReattachDecision {
  if (!status) return { reattach: false, reason: 'no turn on server' };
  if (status.server_authored && !status.active) {
    // Finished: the server has written the answer to the record and the
    // browser gets it through sync.  A RUNNING one is attached to like any
    // turn; the message the pipeline saves carries the server's id
    // (stampServerMessageId), so the record still ends with one message.
    return { reattach: false, reason: 'turn is saved by the server' };
  }
  if (streamingLocally) {
    // Either this tab owns the turn or another tab in this browser is
    // mirroring it over BroadcastChannel.  Reattaching would render it twice.
    return { reattach: false, reason: 'already streaming in this browser' };
  }
  if (alreadyReattachedTurnIds.has(status.turn_id)) {
    return { reattach: false, reason: 'already reattached to this turn' };
  }

  const last = lastMessage(messages);
  if (!last) return { reattach: false, reason: 'conversation has no messages' };

  if (!status.active) {
    // Finished while unwatched.  Only worth replaying if the answer never
    // landed: the last visible message is still the human's.  If an
    // assistant message is already there, some tab persisted it and a
    // replay would append a duplicate.
    if (last.role !== 'human') {
      return { reattach: false, reason: 'answer already persisted' };
    }
  }

  // A turn that started before the latest human message was sent answered
  // an EARLIER question (e.g. the user stopped it, then asked something
  // else while offline).  Replaying it under the new question would be a
  // resurrected answer.  Only checkable when the message carries a time.
  if (typeof last._timestamp === 'number' && last.role === 'human') {
    const startedMs = status.started_at * 1000;
    if (startedMs + START_SLACK_MS < last._timestamp) {
      return { reattach: false, reason: 'turn predates the latest question' };
    }
  }

  const question = last.role === 'human' ? last.content : '';
  return { reattach: true, question, turnId: status.turn_id };
}

/** Fetch the relay's view of a conversation; null when the relay has no turn
 *  for it (200 with ``turn_id: null`` -- the routine answer on a switch, no
 *  longer a 404 the browser logs as an error) or on network error. */
export async function fetchChatTurnStatus(conversationId: string): Promise<ChatTurnStatus | null> {
  try {
    const res = await fetch(`/api/chat/turn/${encodeURIComponent(conversationId)}`);
    if (!res.ok) return null;
    const body = (await res.json()) as Partial<ChatTurnStatus> | null;
    if (!body || !body.turn_id) return null;
    return body as ChatTurnStatus;
  } catch {
    return null;
  }
}

/** Every turn the relay holds (GET /api/chat/turns); [] on any failure. */
export async function fetchChatTurnStatuses(): Promise<ChatTurnStatus[]> {
  try {
    const res = await fetch('/api/chat/turns');
    if (!res.ok) return [];
    const body = (await res.json()) as { turns?: unknown } | null;
    return Array.isArray(body?.turns) ? (body!.turns as ChatTurnStatus[]) : [];
  } catch {
    return [];
  }
}

/** Response header naming the message a server-started turn is saving
 *  (app/utils/server_turn.py SERVER_MESSAGE_ID_HEADER). */
export const SERVER_MESSAGE_ID_HEADER = 'X-Ziya-Server-Message-Id';

/** Response header naming the id the saved message's thinking markers carry
 *  (app/utils/server_turn.py THINKING_TURN_ID_HEADER). */
export const THINKING_TURN_ID_HEADER = 'X-Ziya-Thinking-Turn-Id';

/** That header's value, or null when it is absent or would not make a
 *  marker THINKING_MARKER_RE resolves. */
export function serverThinkingTurnId(value: string | null): string | null {
  return value && /^[a-z0-9]+$/.test(value) ? value : null;
}

/** How often a visible tab asks for running server-started turns. */
export const SERVER_TURN_POLL_MS = 4000;

/** Window event carrying each result of that poll (`detail.statuses`), so
 *  other code that needs the running-turn list does not poll for it too. */
export const ACTIVE_CHAT_TURNS_EVENT = 'ziya:active-chat-turns';

/** How long one running-turn poll may stay unanswered. */
export const ACTIVE_TURNS_TIMEOUT_MS = 10_000;

/** Turns running on the server now (GET /api/chat/turns/active); [] on
 *  failure.  A request that is never answered counts as a failure after
 *  ACTIVE_TURNS_TIMEOUT_MS: the watcher polls one request at a time, so one
 *  left pending stopped the poll for as long as its socket stayed open. */
export async function fetchActiveChatTurns(): Promise<ChatTurnStatus[]> {
  try {
    const body = await timedFetchJson<{ turns?: unknown } | null>(
      '/api/chat/turns/active', {}, ACTIVE_TURNS_TIMEOUT_MS, 'Running turns');
    return Array.isArray(body?.turns) ? (body!.turns as ChatTurnStatus[]) : [];
  } catch {
    return [];
  }
}

/**
 * Running server-started turns this tab can attach to: those of
 * conversations it knows, the viewed one included (a turn can start in the
 * open conversation).  Each still has to pass decideReattach.
 */
export function serverTurnCandidates(
  statuses: ReadonlyArray<ChatTurnStatus>,
  conversations: ReadonlyArray<{ id: string; messages: Message[] }>,
): Array<{ status: ChatTurnStatus; messages: Message[] }> {
  const byId = new Map(conversations.map(c => [c.id, c]));
  const out: Array<{ status: ChatTurnStatus; messages: Message[] }> = [];
  for (const s of statuses) {
    if (!s || !s.turn_id || !s.conversation_id) continue;
    if (!s.server_authored || !s.active) continue;
    const conv = byId.get(s.conversation_id);
    if (!conv) continue;
    out.push({ status: s, messages: conv.messages || [] });
  }
  return out;
}

/** Most ids one watch request carries (the relay reads no more). */
export const TURN_WATCH_MAX_IDS = 2000;

/** How often a hidden tab runs the running-turn poll, to keep its watch.
 *  Shorter than the relay's WATCH_TTL_SECONDS (150 s) with room for the
 *  once-a-minute timers of a throttled background tab. */
export const HIDDEN_TURN_POLL_MS = 30_000;

/**
 * Of the running server-started turns this tab knows (serverTurnCandidates),
 * the conversations it follows without attaching: not on screen and not
 * streaming here.  Attaching replays a turn from its first frame and keeps
 * its text while it runs; a tab that attached to 93 of them died at 3.6 GB
 * of heap (death report of 2026-12-26).
 */
export function unattachedServerTurnIds(
  known: ReadonlyArray<{ status: ChatTurnStatus }>,
  viewedConversationId: string | null | undefined,
  streamingHere: (conversationId: string) => boolean,
): string[] {
  const out: string[] = [];
  for (const c of known) {
    const id = c.status.conversation_id;
    if (id === viewedConversationId || streamingHere(id) || out.includes(id)) continue;
    out.push(id);
  }
  return out;
}

/** Tell the server this tab follows these turns (POST /api/chat/turns/watch),
 *  so each still counts as viewed.  Fire and forget: the next poll repeats it. */
export function postTurnWatch(conversationIds: ReadonlyArray<string>): void {
  if (conversationIds.length === 0) return;
  try {
    void fetch('/api/chat/turns/watch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ conversation_ids: conversationIds.slice(0, TURN_WATCH_MAX_IDS) }),
    }).catch(() => undefined);
  } catch {
    // The next poll repeats it.
  }
}

/** The assistant message the pipeline saves, under the server's id. */
export function stampServerMessageId(message: Message, serverMessageId: string | null): Message {
  if (!serverMessageId || message.role !== 'assistant' || message.id) return message;
  return { ...message, id: serverMessageId };
}

/** The server's partial save of a turn that is streaming in this tab; the
 *  live stream shows the same text, so the transcript skips it. */
export function isLiveServerCheckpoint(message: Message, streamingHere: boolean): boolean {
  return streamingHere && message.role === 'assistant' && message.turnStatus === 'streaming';
}

export interface ReattachCandidate {
  status: ChatTurnStatus;
  messages: Message[];
}

/**
 * Turns the reload sweep should consider: those for conversations this tab
 * knows about, other than the one it is showing (the per-conversation path
 * owns that one).  Each candidate still has to pass decideReattach.
 * A running server-started turn is left out: the server saves its answer,
 * and the running-turn poll watches it (unattachedServerTurnIds) instead of
 * replaying it into this tab.
 *
 * A background conversation is usually a shell (first + last message), and
 * the last message is all decideReattach reads.
 */
export function backgroundReattachCandidates(
  statuses: ReadonlyArray<ChatTurnStatus>,
  currentConversationId: string | null | undefined,
  conversations: ReadonlyArray<{ id: string; messages: Message[] }>,
): ReattachCandidate[] {
  const byId = new Map(conversations.map(c => [c.id, c]));
  const out: ReattachCandidate[] = [];
  for (const s of statuses) {
    if (!s || !s.turn_id || !s.conversation_id) continue;
    if (s.conversation_id === currentConversationId) continue;
    if (s.server_authored && s.active) continue;
    const conv = byId.get(s.conversation_id);
    if (!conv) continue;
    out.push({ status: s, messages: conv.messages || [] });
  }
  return out;
}

/**
 * Ask the other tabs in this browser whether one of them owns the turn.
 * Resolves after ``waitMs``; the caller re-reads its streaming set, which
 * the owner's 'streaming-state' reply will have populated via ChatContext.
 */
export function probeOtherTabs(
  post: (type: 'streaming-probe', payload: { conversationId: string }) => void,
  conversationId: string,
  waitMs = 250,
): Promise<void> {
  post('streaming-probe', { conversationId });
  return new Promise(resolve => setTimeout(resolve, waitMs));
}

/**
 * Window event ChatContext raises when a tab this one was mirroring went
 * away mid-turn ('streaming-orphaned').  ChatTurnReattachWatcher listens
 * and takes the turn over if the server is still running it.
 */
export const CHAT_TURN_ORPHANED_EVENT = 'chatTurnOrphaned';

// Delay before a mirror tries to take over an orphaned turn.  The jitter
// spreads several mirrors out so the first to claim it (its
// 'streaming-state' reaches the others) is the only one that reattaches.
export const ORPHAN_RECLAIM_DELAY_MS = 300;
export const ORPHAN_RECLAIM_JITTER_MS = 1500;

// A mirror at or above this share of its JS heap limit leaves an orphaned
// turn alone.  Taking a turn over replays it from its first frame, and an
// owner that goes away orphans all of its turns at once: a hidden tab at
// 89% took over 52 turns (17 MB of text) inside three minutes and died
// (death report of 2026-12-23).  In earlier reports 40 to 52 turns attached
// together cost 0.5 to 0.75 GB.  The turn stays with the server; the tab
// that reloaded reattaches to it, and a tab with room may claim it.
export const ORPHAN_TAKEOVER_MAX_HEAP_PCT = 70;

/** Whether a mirror whose heap is at `heapPct` percent of its limit may take
 *  over an orphaned turn.  null (the browser reports no heap figure) is yes,
 *  as before. */
export function orphanTakeoverAllowed(heapPct: number | null): boolean {
  return heapPct === null || heapPct < ORPHAN_TAKEOVER_MAX_HEAP_PCT;
}

/** Streams this tab drives itself, as opposed to mirroring another tab's. */
export function ownedStreamIds(
  streaming: ReadonlySet<string>,
  remote: ReadonlySet<string>,
): string[] {
  return Array.from(streaming).filter(id => !remote.has(id));
}
