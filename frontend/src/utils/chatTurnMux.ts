/**
 * Client of the chat turn mux (app/agents/chat_turn_mux.py): the streams of
 * turns in conversations this tab is not showing, over one connection.
 *
 * A browser allows six connections per origin across all tabs.  Each
 * attached turn used to hold one for its whole length, so with six attached
 * every other request (saves, loads, polls) waited in the browser's queue.
 *
 * attachViaMux() returns a Response whose body is that turn's frames, in the
 * same bytes the dedicated GET /api/chat/turn/{id}/stream sends and with the
 * same per-turn headers, so sendPayload reads it unchanged.  The conversation
 * on screen keeps its dedicated stream.  If the server has no mux endpoint,
 * or the mux cannot be opened, the dedicated stream is used.
 *
 * A dedicated stream (a turn this tab sent, or one attached while on screen)
 * is passed through trackDedicatedStream().  When its conversation leaves
 * the screen it is handed off to the mux: the mux attaches from "now", the
 * server marks that point in the old stream with a comment frame, and the
 * body the reader holds switches source at the marker.  The reader sees one
 * uninterrupted stream and the old connection is released.
 *
 * The mux is carried on a WebSocket (WS /ws/chat/turns/mux) when one can be
 * opened, with attach and detach sent on the socket.  A browser does not
 * count a WebSocket against the six connections, so with it a tab holds no
 * long-lived HTTP connection at all: the conversation on screen is attached
 * through the socket too, and a turn this tab sends is handed off to it as
 * soon as its response starts.  Over SSE the mux held one of the six per
 * tab and the conversation on screen another; three tabs with long-running
 * turns left none to load the page with (reported 2026-12-18).  When the
 * socket cannot be opened the SSE mux is used, as before.
 */
import { drainSseFrames } from '../apis/sseFramer';
import { bumpFlightCounter } from './flightRecorder';

export const MUX_ID_HEADER = 'X-Ziya-Mux-Id';
/** The mux connection is closed this long after its last turn detaches. */
export const MUX_IDLE_CLOSE_MS = 5000;
/** After a failed open, the dedicated stream is used for this long. */
export const MUX_RETRY_MS = 60000;
/** On the mux open response: the server takes `handoff` on attach. */
export const MUX_HANDOFF_HEADER = 'X-Ziya-Mux-Handoff';
/** A handoff whose marker has not arrived by then is given up; the
 *  dedicated stream carries on. */
export const HANDOFF_TIMEOUT_MS = 15000;
export const MUX_WS_PATH = '/ws/chat/turns/mux';
/** A socket that has not opened by then is given up for the SSE mux. */
export const MUX_WS_OPEN_TIMEOUT_MS = 5000;

const KEEPALIVE = ': keepalive\n\n';

interface Sink {
  controller: ReadableStreamDefaultController<Uint8Array>;
  open: boolean;
}

/** The server's answer to an attach sent on the socket. */
interface AttachReply { status?: number; headers?: Record<string, string>; error?: string }
interface Waiting { resolve: (reply: AttachReply) => void; reject: (error: unknown) => void }

interface Mux {
  id: string;
  sinks: Map<string, Sink>;
  abort: AbortController;
  idleTimer: ReturnType<typeof setTimeout> | null;
  dead: boolean;
  handoff: boolean;
  /** The socket, when this mux is carried on one; null for the SSE mux. */
  ws: WebSocket | null;
  /** Attaches sent on the socket and not answered yet, by attach id. */
  replies: Map<string, Waiting>;
}

/** Responses this module built on the mux; never handed off again. */
const muxResponses = new WeakSet<Response>();

let current: Promise<Mux> | null = null;
let opened: Mux | null = null;
// Every mux still open.  A mux that filled up is replaced as `current` but
// stays open for the turns it holds (idleCheck closes it when they end).
const live = new Set<Mux>();
let unavailableUntil = 0;
// After the socket failed to open, the SSE mux is used until this time.
let wsUnavailableUntil = 0;
let nextAttachId = 0;
// Built on first use: jsdom has no TextEncoder, and this module is imported
// (through chatApi) by suites that never attach a turn.
let encoderInstance: TextEncoder | null = null;
const encoder = {
  encode(text: string): Uint8Array {
    if (!encoderInstance) encoderInstance = new TextEncoder();
    return encoderInstance.encode(text);
  },
};

function dedicated(conversationId: string, signal?: AbortSignal): Promise<Response> {
  return fetch(`/api/chat/turn/${encodeURIComponent(conversationId)}/stream`, { method: 'GET', signal });
}

function failSink(sink: Sink, error: unknown): void {
  if (!sink.open) return;
  sink.open = false;
  try { sink.controller.error(error); } catch { /* already closed */ }
}

function killMux(mux: Mux, error: unknown): void {
  if (mux.dead) return;
  mux.dead = true;
  // Every turn still attached here sees a dropped stream.  Compare with
  // muxOpen and turnAttach in a report to see how often turns re-attach.
  bumpFlightCounter('muxClosed');
  live.delete(mux);
  if (mux.idleTimer) clearTimeout(mux.idleTimer);
  mux.idleTimer = null;
  mux.sinks.forEach(sink => failSink(sink, error));
  mux.sinks.clear();
  const waiting = Array.from(mux.replies.values());
  mux.replies.clear();
  waiting.forEach(w => w.reject(error));
  try { mux.abort.abort(); } catch { /* nothing to abort */ }
  if (mux.ws) { try { mux.ws.close(); } catch { /* already closed */ } }
}

function idleCheck(mux: Mux): void {
  if (mux.dead || mux.sinks.size > 0 || mux.idleTimer) return;
  mux.idleTimer = setTimeout(() => {
    mux.idleTimer = null;
    if (mux.sinks.size === 0) killMux(mux, new TypeError('network error'));
  }, MUX_IDLE_CLOSE_MS);
}

function route(mux: Mux, frame: string): void {
  if (frame.startsWith(':')) {
    // The dedicated stream carries a keepalive per turn; keep that true.
    if (frame.startsWith(': keepalive')) {
      const bytes = encoder.encode(KEEPALIVE);
      mux.sinks.forEach(sink => { if (sink.open) sink.controller.enqueue(bytes); });
    }
    return;
  }
  if (!frame.startsWith('data: ')) return;
  let env: { a?: string; f?: string; end?: boolean; error?: string; re?: string } & AttachReply;
  try { env = JSON.parse(frame.slice(6)); } catch { return; }
  if (env.re !== undefined) {
    // The answer to an attach sent on the socket.
    const waiting = mux.replies.get(env.re);
    if (waiting) { mux.replies.delete(env.re); waiting.resolve(env); }
    return;
  }
  const sink = env.a !== undefined ? mux.sinks.get(env.a) : undefined;
  if (!sink || !sink.open) return;
  if (env.end) {
    mux.sinks.delete(env.a as string);
    if (env.error) {
      failSink(sink, new TypeError('network error'));
    } else {
      sink.open = false;
      try { sink.controller.close(); } catch { /* already closed */ }
    }
    idleCheck(mux);
    return;
  }
  if (typeof env.f === 'string') sink.controller.enqueue(encoder.encode(env.f));
}

async function readLoop(mux: Mux, reader: ReadableStreamDefaultReader<Uint8Array>): Promise<void> {
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      const drained = drainSseFrames(buffer, decoder.decode(value, { stream: true }));
      buffer = drained.remainder;
      for (const frame of drained.frames) route(mux, frame);
    }
  } catch { /* handled below: the connection is gone either way */ }
  // The connection ended: each turn's reader sees what a dropped dedicated
  // stream gives it.
  killMux(mux, new TypeError('network error'));
}

/**
 * Tell the server, on a socket mux, which conversation this tab has on
 * screen.  Its turn is the one a person is waiting on, and the server
 * keeps worker capacity for it (app/utils/work_class.py).
 */
function sendView(mux: Mux): void {
  if (!mux.ws || mux.dead || viewedConversationId === undefined) return;
  try {
    mux.ws.send(JSON.stringify({ op: 'view', conversation_id: viewedConversationId }));
  } catch { /* closing */ }
}

/** Whether the mux can be carried on a WebSocket here and now. */
function wsUsable(): boolean {
  return typeof WebSocket !== 'undefined' && typeof globalThis.location !== 'undefined'
    && Date.now() >= wsUnavailableUntil;
}

/**
 * True when the conversation on screen is streamed through the mux as well
 * (the socket is in use, so nothing is gained by a dedicated connection).
 */
export function muxCarriesViewedTurn(): boolean {
  return wsUsable();
}

function openWsMux(): Promise<Mux> {
  return new Promise<Mux>((resolve, reject) => {
    const loc = globalThis.location;
    const scheme = loc.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${scheme}//${loc.host}${MUX_WS_PATH}`);
    const mux: Mux = {
      id: 'ws', sinks: new Map(), abort: new AbortController(), idleTimer: null, dead: false,
      handoff: true, ws, replies: new Map(),
    };
    let buffer = '';
    let settled = false;
    const timer: { id: ReturnType<typeof setTimeout> | null } = { id: null };
    const ended = () => {
      if (settled) {
        // Open and then dropped: each turn sees a dropped stream.
        killMux(mux, new TypeError('network error'));
        return;
      }
      settled = true;
      if (timer.id) clearTimeout(timer.id);
      mux.dead = true;
      try { ws.close(); } catch { /* never opened */ }
      reject(new Error('chat turn mux socket unavailable'));
    };
    timer.id = setTimeout(ended, MUX_WS_OPEN_TIMEOUT_MS);
    ws.onopen = () => {
      if (settled) return;
      settled = true;
      if (timer.id) clearTimeout(timer.id);
      opened = mux;
      live.add(mux);
      bumpFlightCounter('muxOpen');
      sendView(mux);
      resolve(mux);
    };
    ws.onmessage = (event: MessageEvent) => {
      if (mux.dead || typeof event.data !== 'string') return;
      const drained = drainSseFrames(buffer, event.data);
      buffer = drained.remainder;
      for (const frame of drained.frames) route(mux, frame);
    };
    ws.onerror = ended;
    ws.onclose = ended;
  });
}

async function openMux(): Promise<Mux> {
  if (wsUsable()) {
    try {
      return await openWsMux();
    } catch {
      wsUnavailableUntil = Date.now() + MUX_RETRY_MS;
    }
  }
  return openSseMux();
}

async function openSseMux(): Promise<Mux> {
  const abort = new AbortController();
  const response = await fetch('/api/chat/turns/mux', { method: 'GET', signal: abort.signal });
  const id = response.headers.get(MUX_ID_HEADER);
  if (!response.ok || !id || !response.body) {
    try { abort.abort(); } catch { /* nothing to abort */ }
    throw new Error(`chat turn mux unavailable (${response.status})`);
  }
  const mux: Mux = {
    id, sinks: new Map(), abort, idleTimer: null, dead: false,
    handoff: response.headers.get(MUX_HANDOFF_HEADER) === '1',
    ws: null, replies: new Map(),
  };
  opened = mux;
  live.add(mux);
  bumpFlightCounter('muxOpen');
  void readLoop(mux, response.body.getReader());
  return mux;
}

async function getMux(): Promise<Mux> {
  for (;;) {
    if (!current) {
      if (Date.now() < unavailableUntil) throw new Error('chat turn mux unavailable');
      const opening = openMux();
      current = opening;
      opening.catch(() => {
        if (current === opening) current = null;
        unavailableUntil = Date.now() + MUX_RETRY_MS;
      });
    }
    const pending = current;
    const mux = await pending;
    if (!mux.dead) return mux;
    if (current === pending) current = null;
  }
}

/**
 * A mux with room, when `full` refused an attach: the current one if it is
 * no longer `full`, else a new one.  A second mux costs one connection for
 * MAX_ATTACHES more turns; a dedicated stream costs one per turn, and six
 * of those (the browser's budget per origin) stall every other request.
 */
async function freshMux(full: Mux): Promise<Mux> {
  if (current) {
    const cur = await current.catch(() => null);
    if (cur === full) current = null;
  }
  return getMux();
}

function postDetach(mux: Mux, attachId: string): void {
  if (mux.dead) return;
  if (mux.ws) {
    try { mux.ws.send(JSON.stringify({ op: 'detach', attach_id: attachId })); } catch { /* closing */ }
    return;
  }
  fetch(`/api/chat/turns/mux/${mux.id}/detach`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ attach_id: attachId }),
  }).then(r => { void r.text().catch(() => { }); }).catch(() => { /* the mux closing detaches too */ });
}

/**
 * The attach request on a socket mux.  Resolves to what the HTTP attach
 * answers with: the status and the turn's headers.
 */
function wsAttach(
  mux: Mux, attachId: string, conversationId: string, signal?: AbortSignal, handoff?: string,
): Promise<Response> {
  return new Promise<Response>((resolve, reject) => {
    const onAbort = () => {
      if (!mux.replies.delete(attachId)) return;
      // The server handles messages in order, so this finds the attach.
      postDetach(mux, attachId);
      reject(new DOMException('Aborted', 'AbortError'));
    };
    mux.replies.set(attachId, {
      resolve: reply => {
        signal?.removeEventListener('abort', onAbort);
        resolve(new Response(JSON.stringify(reply.error ? { error: reply.error } : {}), {
          status: reply.status || 500, headers: reply.headers || {},
        }));
      },
      reject: error => {
        signal?.removeEventListener('abort', onAbort);
        reject(error);
      },
    });
    signal?.addEventListener('abort', onAbort, { once: true });
    try {
      (mux.ws as WebSocket).send(JSON.stringify({
        op: 'attach', attach_id: attachId, conversation_id: conversationId,
        ...(handoff ? { handoff } : {}),
      }));
    } catch (e) {
      mux.replies.delete(attachId);
      signal?.removeEventListener('abort', onAbort);
      reject(e);
    }
  });
}

/**
 * One attach on `mux`.  Resolves to the turn's stream as a 200 Response
 * (in `muxResponses`), or to the server's refusal.  With `handoff` the
 * server sends no replay (app/agents/chat_turn_relay.py subscribe).
 */
async function attachOn(
  mux: Mux, conversationId: string, signal?: AbortSignal, handoff?: string,
): Promise<Response> {
  if (mux.idleTimer) { clearTimeout(mux.idleTimer); mux.idleTimer = null; }

  const attachId = String(++nextAttachId);
  let sink!: Sink;
  // Leaving before the turn ended: tell the server, free the slot.
  const leave = () => {
    if (mux.sinks.get(attachId) !== sink) return;
    mux.sinks.delete(attachId);
    sink.open = false;
    postDetach(mux, attachId);
    idleCheck(mux);
  };
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      sink = { controller, open: true };
      // Registered before the attach request, so no frame arrives unrouted.
      mux.sinks.set(attachId, sink);
    },
    cancel() { leave(); },
  });

  let response: Response;
  try {
    response = mux.ws ? await wsAttach(mux, attachId, conversationId, signal, handoff)
      : await fetch(`/api/chat/turns/mux/${mux.id}/attach`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        attach_id: attachId, conversation_id: conversationId,
        ...(handoff ? { handoff } : {}),
      }),
      signal,
    });
  } catch (e) {
    mux.sinks.delete(attachId);
    sink.open = false;
    idleCheck(mux);
    throw e;
  }
  if (!response.ok) {
    mux.sinks.delete(attachId);
    sink.open = false;
    idleCheck(mux);
    if (response.status === 410) killMux(mux, new TypeError('network error'));
    return response;
  }
  void response.text().catch(() => { });

  if (signal) {
    signal.addEventListener('abort', () => {
      failSink(sink, new DOMException('Aborted', 'AbortError'));
      leave();
    }, { once: true });
  }

  const headers = new Headers({ 'Content-Type': 'text/event-stream' });
  response.headers.forEach((value, name) => {
    if (name.toLowerCase().startsWith('x-ziya-')) headers.set(name, value);
  });
  const out = new Response(body, { status: 200, headers });
  muxResponses.add(out);
  return out;
}

/**
 * Attach to the turn running for `conversationId`.  Resolves like
 * `fetch` of the dedicated stream: a 200 Response streaming the turn, or
 * the server's error Response (404 when there is no turn).
 */
export async function attachViaMux(conversationId: string, signal?: AbortSignal): Promise<Response> {
  if (signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  let mux: Mux;
  try {
    mux = await getMux();
  } catch {
    return dedicated(conversationId, signal);
  }
  let response = await attachOn(mux, conversationId, signal);
  // No turn: the dedicated endpoint says the same.
  if (muxResponses.has(response) || response.status === 404) return response;
  if (response.status === 429) {
    // This mux holds MAX_ATTACHES: open another rather than spend a whole
    // connection on this one turn.
    void response.text().catch(() => { });
    try {
      const next = await freshMux(mux);
      response = await attachOn(next, conversationId, signal);
      if (muxResponses.has(response) || response.status === 404) return response;
    } catch { /* fall through to a dedicated stream */ }
  }
  // The mux is gone, or the fresh one refused too: a dedicated stream.
  void response.text().catch(() => { });
  return dedicated(conversationId, signal);
}

// ── handing a dedicated stream off to the mux ─────────────────────────────

interface Tracked { conversationId: string; move: () => void }
interface Handoff {
  marker: Uint8Array;
  attach: Promise<Response | null>;
  timer: ReturnType<typeof setTimeout> | null;
}

const tracked = new Set<Tracked>();
let viewedConversationId: string | null | undefined;
let nextHandoff = 0;
const EMPTY = new Uint8Array(0);

function concatBytes(a: Uint8Array, b: Uint8Array): Uint8Array {
  if (a.length === 0) return b;
  const out = new Uint8Array(a.length + b.length);
  out.set(a, 0);
  out.set(b, a.length);
  return out;
}

function indexOfBytes(hay: Uint8Array, needle: Uint8Array): number {
  outer: for (let i = 0; i + needle.length <= hay.length; i++) {
    for (let j = 0; j < needle.length; j++) if (hay[i + j] !== needle[j]) continue outer;
    return i;
  }
  return -1;
}

/** Length of the longest tail of `hay` that is a proper head of `needle`. */
function partialTail(hay: Uint8Array, needle: Uint8Array): number {
  const max = Math.min(hay.length, needle.length - 1);
  outer: for (let n = max; n > 0; n--) {
    for (let j = 0; j < n; j++) if (hay[hay.length - n + j] !== needle[j]) continue outer;
    return n;
  }
  return 0;
}

/**
 * Tell the module which conversation is on screen.  Dedicated streams of
 * every other conversation are handed off to the mux; with the mux on a
 * socket, the one on screen is too.
 */
export function setViewedConversation(conversationId: string | null): void {
  viewedConversationId = conversationId;
  live.forEach(sendView);
  const all = muxCarriesViewedTurn();
  Array.from(tracked).forEach(t => { if (all || t.conversationId !== conversationId) t.move(); });
}

/**
 * Wrap a dedicated turn stream so it can be handed off.  Returns
 * `response` itself when there is nothing to wrap (an error, no body, or a
 * stream already on the mux); otherwise a Response with the same status
 * and headers whose body is the same bytes.
 */
export function trackDedicatedStream(
  conversationId: string, response: Response, signal?: AbortSignal,
): Response {
  if (muxResponses.has(response) || !response.ok || !response.body) return response;

  let reader = response.body.getReader();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  let cancelled = false;
  let onMux = false;
  let pending: Handoff | null = null;
  let held: Uint8Array = EMPTY;

  const discard = (h: Handoff) => {
    if (h.timer) clearTimeout(h.timer);
    h.timer = null;
    void h.attach.then(r => { if (r && r.body) void r.body.cancel().catch(() => { }); });
  };
  // Give the handoff up: what was held back goes out and the dedicated
  // stream carries on.  A marker that arrives later is a comment frame.
  const abandon = (h: Handoff) => {
    if (pending !== h) return;
    pending = null;
    discard(h);
    if (held.length) { controller.enqueue(held); held = EMPTY; }
  };

  const entry: Tracked = {
    conversationId,
    move() {
      if (pending || onMux || cancelled) return;
      const token = Math.random().toString(36).slice(2, 10) + (++nextHandoff).toString(36);
      const h: Handoff = {
        marker: encoder.encode(`: ziya-handoff ${token}\n\n`),
        timer: null,
        attach: (async () => {
          try {
            const mux = await getMux();
            if (!mux.handoff) return null;       // it would replay the turn
            // The conversation on screen moves only to a socket: an SSE
            // mux is a connection of the six, as its own stream is.
            if (!mux.ws && (viewedConversationId === undefined
              || conversationId === viewedConversationId)) return null;
            const r = await attachOn(mux, conversationId, signal, token);
            if (muxResponses.has(r)) return r;
            void r.text().catch(() => { });
            return null;
          } catch {
            return null;
          }
        })(),
      };
      // Set before the attach request can be sent: the marker cannot
      // arrive before this stream is looking for it.
      pending = h;
      h.timer = setTimeout(() => abandon(h), HANDOFF_TIMEOUT_MS);
      void h.attach.then(r => { if (!r) abandon(h); });
    },
  };

  const run = async () => {
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (cancelled) return;
        if (done) break;
        if (!value || value.length === 0) continue;
        const h: Handoff | null = pending;
        if (!h) { controller.enqueue(value); continue; }
        held = concatBytes(held, value);
        const at = indexOfBytes(held, h.marker);
        if (at < 0) {
          // Pass on all but a tail that may be the start of the marker.
          const keep = partialTail(held, h.marker);
          if (held.length > keep) controller.enqueue(held.slice(0, held.length - keep));
          held = keep ? held.slice(held.length - keep) : EMPTY;
          continue;
        }
        // Everything before the marker is this stream's; everything after
        // it is also on the mux.
        const before = held.slice(0, at);
        const after = held.slice(at + h.marker.length);
        held = EMPTY;
        pending = null;
        if (h.timer) clearTimeout(h.timer);
        h.timer = null;
        if (before.length) controller.enqueue(before);
        const muxed = await h.attach;
        if (cancelled) {
          if (muxed && muxed.body) void muxed.body.cancel().catch(() => { });
          return;
        }
        if (muxed && muxed.body) {
          const old = reader;
          reader = muxed.body.getReader();
          onMux = true;
          tracked.delete(entry);
          void old.cancel().catch(() => { });     // releases the connection
        } else if (after.length) {
          controller.enqueue(after);              // attach failed: stay here
        }
      }
      if (held.length) controller.enqueue(held);
      controller.close();
    } catch (e) {
      try { controller.error(e); } catch { /* already closed */ }
    } finally {
      tracked.delete(entry);
      if (pending) { discard(pending); pending = null; }
    }
  };

  const body = new ReadableStream<Uint8Array>({
    start(c) { controller = c; },
    cancel(reason) {
      cancelled = true;
      tracked.delete(entry);
      if (pending) { discard(pending); pending = null; }
      return reader.cancel(reason).catch(() => { });
    },
  });
  tracked.add(entry);
  void run();
  if (muxCarriesViewedTurn()
    || (viewedConversationId !== undefined && viewedConversationId !== conversationId)) entry.move();

  return new Response(body, {
    status: response.status, statusText: response.statusText, headers: response.headers,
  });
}

/** Turns attached through the mux now (0 when no mux is open). */
export async function muxAttachedCount(): Promise<number> {
  if (!current) return 0;
  try { return (await current).sinks.size; } catch { return 0; }
}

export function _resetChatTurnMuxForTests(): void {
  for (const mux of Array.from(live)) killMux(mux, new TypeError('network error'));
  opened = null;
  current = null;
  unavailableUntil = 0;
  wsUnavailableUntil = 0;
  nextAttachId = 0;
  tracked.clear();
  viewedConversationId = undefined;
  nextHandoff = 0;
}
