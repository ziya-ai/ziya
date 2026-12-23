/**
 * @jest-environment node
 *
 * The chat turn mux on a WebSocket (utils/chatTurnMux.ts, MUX_WS_PATH).
 *
 * The defect (2026-12-18): with many long-running turns the page never
 * loaded from `localhost` and loaded from `127.0.0.1`.  The server was
 * answering; the browser's six HTTP connections per origin were all held
 * by streams.  The SSE mux is one of the six per tab and the conversation
 * on screen held another, so three tabs used all of them for as long as
 * their turns ran.  A WebSocket is not one of the six.
 *
 * What must hold:
 *  - with a socket, attaching turns makes no HTTP request at all, and the
 *    body is still the turn's frames byte for byte with its headers;
 *  - the conversation on screen goes through the socket too (a stream this
 *    tab sent is handed off as soon as it starts);
 *  - leaving detaches on the socket;
 *  - a socket that cannot open degrades to the SSE mux, and one that drops
 *    gives each reader the error a dropped stream gives.
 *
 * Shims as in chatTurnMux.test.ts (Jest 27 has no Response / Headers).
 */
import {
  MUX_ID_HEADER, MUX_HANDOFF_HEADER, MUX_RETRY_MS, MUX_WS_PATH, MUX_WS_OPEN_TIMEOUT_MS,
  attachViaMux, muxAttachedCount, muxCarriesViewedTurn, _resetChatTurnMuxForTests,
  trackDedicatedStream, setViewedConversation,
} from '../chatTurnMux';

// eslint-disable-next-line @typescript-eslint/no-var-requires
const web = require('node:stream/web');
const g = globalThis as any;
if (typeof g.ReadableStream === 'undefined') g.ReadableStream = web.ReadableStream;
if (typeof g.DOMException === 'undefined') {
  g.DOMException = class extends Error {
    constructor(message: string, name: string) { super(message); this.name = name; }
  };
}
class ShimHeaders {
  private m = new Map<string, [string, string]>();
  constructor(init?: any) {
    if (init instanceof ShimHeaders) init.forEach((v: string, k: string) => this.set(k, v));
    else if (init) Object.keys(init).forEach(k => this.set(k, String(init[k])));
  }
  set(name: string, value: string) { this.m.set(name.toLowerCase(), [name, value]); }
  get(name: string) { return this.m.get(name.toLowerCase())?.[1] ?? null; }
  forEach(fn: (value: string, name: string) => void) { this.m.forEach(([, v], k) => fn(v, k)); }
}
class ShimResponse {
  status: number; statusText: string; ok: boolean; headers: ShimHeaders; body: ReadableStream<Uint8Array>;
  constructor(body: any, init: any = {}) {
    this.status = init.status ?? 200;
    this.statusText = init.statusText ?? '';
    this.ok = this.status >= 200 && this.status < 300;
    this.headers = new ShimHeaders(init.headers);
    this.body = typeof body === 'string'
      ? new g.ReadableStream({ start(c: any) { c.enqueue(new TextEncoder().encode(body)); c.close(); } })
      : body;
  }
  async arrayBuffer() {
    const reader = this.body.getReader();
    const parts: Uint8Array[] = [];
    for (;;) { const { done, value } = await reader.read(); if (done) break; parts.push(value as Uint8Array); }
    const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
    let at = 0; for (const p of parts) { out.set(p, at); at += p.length; }
    return out.buffer;
  }
  async text() { return new TextDecoder().decode(await this.arrayBuffer()); }
}
if (typeof g.Headers === 'undefined') g.Headers = ShimHeaders;
if (typeof g.Response === 'undefined') g.Response = ShimResponse;

const enc = new TextEncoder();
const tick = () => new Promise<void>(r => setImmediate(r));
const settle = async (n = 6) => { for (let i = 0; i < n; i++) await tick(); };
const envelope = (a: string, f: string) => `data: ${JSON.stringify({ a, f })}\n\n`;
const end = (a: string) => `data: ${JSON.stringify({ a, end: true })}\n\n`;
const reply = (re: string, status = 200, headers?: Record<string, string>) =>
  `data: ${JSON.stringify({ re, status, ...(headers ? { headers } : {}), ...(status === 200 ? {} : { error: 'refused' }) })}\n\n`;
const readAll = async (r: Response) => new TextDecoder().decode(await r.arrayBuffer());

const TURN_HEADERS = { 'X-Ziya-Model': 'model-1', 'X-Ziya-Server-Message-Id': 'msg-7' };

class FakeSocket {
  static all: FakeSocket[] = [];
  static mode: 'open' | 'refuse' | 'hang' = 'open';
  /** What the server answers an attach with; null leaves it unanswered. */
  static status: ((m: any) => number | null) = () => 200;
  /** Runs when an attach arrives, before it is answered. */
  static onAttach: ((s: FakeSocket, m: any) => void) | null = null;

  sent: any[] = [];
  closed = false;
  onopen: any; onmessage: any; onerror: any; onclose: any;

  constructor(public url: string) {
    FakeSocket.all.push(this);
    if (FakeSocket.mode === 'open') setImmediate(() => this.onopen?.({}));
    if (FakeSocket.mode === 'refuse') setImmediate(() => { this.onerror?.({}); this.onclose?.({}); });
  }
  send(text: string) {
    if (this.closed) throw new Error('socket is closed');
    const m = JSON.parse(text);
    this.sent.push(m);
    if (m.op !== 'attach') return;
    FakeSocket.onAttach?.(this, m);
    const status = FakeSocket.status(m);
    if (status !== null) setImmediate(() => this.deliver(reply(m.attach_id, status, status === 200 ? TURN_HEADERS : undefined)));
  }
  close() {
    if (this.closed) return;
    this.closed = true;
    setImmediate(() => this.onclose?.({}));
  }
  // the server's side
  deliver(text: string) { if (!this.closed) this.onmessage?.({ data: text }); }
  drop() { this.closed = true; this.onclose?.({}); }
  attaches() { return this.sent.filter(m => m.op === 'attach'); }
  detaches() { return this.sent.filter(m => m.op === 'detach').map(m => m.attach_id); }
}

/** The HTTP side: only the SSE mux fallback and the dedicated stream. */
function installFetch() {
  const calls: Array<{ method: string; url: string; body?: any }> = [];
  const sse: Array<ReadableStreamDefaultController<Uint8Array>> = [];
  g.fetch = jest.fn(async (url: string, init: any = {}) => {
    calls.push({ method: init.method || 'GET', url, body: init.body ? JSON.parse(init.body) : undefined });
    if (url === '/api/chat/turns/mux') {
      let controller!: ReadableStreamDefaultController<Uint8Array>;
      const stream = new ReadableStream<Uint8Array>({ start(c) { controller = c; } });
      sse.push(controller);
      return new Response(stream, { status: 200, headers: { [MUX_ID_HEADER]: 'sse-1', [MUX_HANDOFF_HEADER]: '1' } });
    }
    if (/\/attach$/.test(url)) return new Response('{}', { status: 200, headers: TURN_HEADERS });
    if (/\/detach$/.test(url)) return new Response('{}', { status: 200 });
    if (/\/stream$/.test(url)) return new Response('data: {"dedicated":true}\n\n', { status: 200 });
    throw new Error(`unexpected fetch ${url}`);
  });
  return { calls, sse };
}

function dedicatedStream() {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const state = { cancelled: false };
  const stream = new ReadableStream<Uint8Array>({
    start(c) { controller = c; },
    cancel() { state.cancelled = true; },
  });
  return {
    state,
    response: new Response(stream, { status: 200, headers: { 'X-Ziya-Model': 'model-9' } }),
    push: (text: string) => controller.enqueue(enc.encode(text)),
    end: () => controller.close(),
  };
}

let http: ReturnType<typeof installFetch>;
beforeEach(() => {
  _resetChatTurnMuxForTests();
  FakeSocket.all = [];
  FakeSocket.mode = 'open';
  FakeSocket.status = () => 200;
  FakeSocket.onAttach = null;
  g.WebSocket = FakeSocket;
  g.location = { protocol: 'http:', host: 'localhost:9112' };
  http = installFetch();
});
afterEach(() => {
  jest.restoreAllMocks();
  _resetChatTurnMuxForTests();
  delete g.WebSocket;
  delete g.location;
  delete g.fetch;
});

describe('turns over the socket', () => {
  it('three turns use one socket and no HTTP connection, byte for byte', async () => {
    const a = await attachViaMux('conv-a');
    const b = await attachViaMux('conv-b');
    const c = await attachViaMux('conv-c');
    expect(FakeSocket.all.map(s => s.url)).toEqual([`ws://localhost:9112${MUX_WS_PATH}`]);
    const ws = FakeSocket.all[0];
    expect(ws.attaches().map(m => m.conversation_id)).toEqual(['conv-a', 'conv-b', 'conv-c']);
    const [ia, ib, ic] = ws.attaches().map(m => m.attach_id);

    const fa = ['data: {"content": "a1 \\"q\\" \\n"}\n\n', 'data: first\ndata: second\n\n', 'data: {"t":"日本語 ⏱️"}\n\n'];
    ws.deliver(envelope(ia, fa[0]) + envelope(ib, 'data: b\n\n'));
    ws.deliver(envelope(ia, fa[1]) + envelope(ia, fa[2]));
    ws.deliver(end(ia) + end(ib) + end(ic));
    expect(await readAll(a)).toBe(fa.join(''));
    expect(await readAll(b)).toBe('data: b\n\n');
    expect(await readAll(c)).toBe('');
    // The point of the change: nothing here touched the six connections.
    expect(http.calls).toEqual([]);
    expect(ws.detaches()).toEqual([]);
  });

  it('the Response carries the status and the turn headers from the answer', async () => {
    const r = await attachViaMux('conv-a');
    expect(r.ok).toBe(true);
    expect(r.status).toBe(200);
    expect(r.headers.get('X-Ziya-Model')).toBe('model-1');
    expect(r.headers.get('X-Ziya-Server-Message-Id')).toBe('msg-7');
  });

  it('frames that arrive before the attach is answered are not lost', async () => {
    FakeSocket.onAttach = (s, m) => s.deliver(envelope(m.attach_id, 'data: early\n\n'));
    const r = await attachViaMux('conv-a');
    const ws = FakeSocket.all[0];
    ws.deliver(end(ws.attaches()[0].attach_id));
    expect(await readAll(r)).toBe('data: early\n\n');
  });

  it('a keepalive reaches every attached turn', async () => {
    const a = await attachViaMux('conv-a');
    const b = await attachViaMux('conv-b');
    const ws = FakeSocket.all[0];
    const [ia, ib] = ws.attaches().map(m => m.attach_id);
    ws.deliver(': mux abc\n\n');
    ws.deliver(': keepalive\n\n');
    ws.deliver(end(ia) + end(ib));
    expect(await readAll(a)).toBe(': keepalive\n\n');
    expect(await readAll(b)).toBe(': keepalive\n\n');
  });

  it('wss is used for a page served over https', async () => {
    g.location = { protocol: 'https:', host: 'ziya.example:8443' };
    await attachViaMux('conv-a');
    expect(FakeSocket.all[0].url).toBe(`wss://ziya.example:8443${MUX_WS_PATH}`);
  });
});

describe('refusals', () => {
  it('no turn: the 404 is returned, as the dedicated endpoint answers', async () => {
    FakeSocket.status = () => 404;
    const r = await attachViaMux('conv-a');
    expect(r.status).toBe(404);
    expect(await muxAttachedCount()).toBe(0);
    expect(http.calls).toEqual([]);
  });

  it('a full socket: a second socket is opened, not a dedicated stream', async () => {
    FakeSocket.status = m => (FakeSocket.all[0].sent.includes(m) ? 429 : 200);
    const r = await attachViaMux('conv-a');
    expect(FakeSocket.all.length).toBe(2);
    expect(r.status).toBe(200);
    expect(FakeSocket.all[1].attaches().map(m => m.conversation_id)).toEqual(['conv-a']);
    expect(http.calls).toEqual([]);
  });
});

describe('leaving', () => {
  it('cancelling one reader detaches that turn on the socket, and only that turn', async () => {
    const a = await attachViaMux('conv-a');
    const b = await attachViaMux('conv-b');
    const ws = FakeSocket.all[0];
    const [ia, ib] = ws.attaches().map(m => m.attach_id);
    await a.body!.getReader().cancel();
    await settle();
    expect(ws.detaches()).toEqual([ia]);
    expect(await muxAttachedCount()).toBe(1);
    ws.deliver(envelope(ia, 'data: late\n\n') + envelope(ib, 'data: b\n\n') + end(ib));
    expect(await readAll(b)).toBe('data: b\n\n');
    expect(ws.closed).toBe(false);
    expect(http.calls).toEqual([]);
  });

  it('an abort while the attach is unanswered rejects and detaches', async () => {
    FakeSocket.status = () => null;
    const ac = new AbortController();
    const pending = attachViaMux('conv-a', ac.signal);
    await settle();
    const ws = FakeSocket.all[0];
    expect(ws.attaches().length).toBe(1);          // the attach was sent
    ac.abort();
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
    expect(ws.detaches()).toEqual([ws.attaches()[0].attach_id]);
    expect(await muxAttachedCount()).toBe(0);
  });

  it('an abort after the attach rejects the read and detaches', async () => {
    const ac = new AbortController();
    const a = await attachViaMux('conv-a', ac.signal);
    const ws = FakeSocket.all[0];
    const read = a.body!.getReader().read();
    ac.abort();
    await expect(read).rejects.toMatchObject({ name: 'AbortError' });
    expect(ws.detaches()).toEqual([ws.attaches()[0].attach_id]);
  });
});

describe('failure degrades, never hangs', () => {
  it('a socket that cannot open falls back to the SSE mux and is left alone for a minute', async () => {
    let now = 1_000_000;
    jest.spyOn(Date, 'now').mockImplementation(() => now);
    FakeSocket.mode = 'refuse';
    const a = await attachViaMux('conv-a');
    expect(a.status).toBe(200);
    expect(FakeSocket.all.length).toBe(1);
    expect(http.calls.map(c => `${c.method} ${c.url}`)).toEqual([
      'GET /api/chat/turns/mux', 'POST /api/chat/turns/mux/sse-1/attach']);
    expect(muxCarriesViewedTurn()).toBe(false);     // so the viewed turn keeps its own stream
    await attachViaMux('conv-b');
    expect(FakeSocket.all.length).toBe(1);          // not tried again
    http.sse[0].enqueue(enc.encode(end('1') + end('2')));
    await readAll(a);
    now += MUX_RETRY_MS + 1;
    expect(muxCarriesViewedTurn()).toBe(true);
  });

  it('a socket that never opens is given up after the timeout', async () => {
    const timers: Array<{ fn: () => void; ms: number }> = [];
    jest.spyOn(global, 'setTimeout').mockImplementation(((fn: () => void, ms: number) => {
      const t = { fn, ms }; timers.push(t); return t as any;
    }) as any);
    jest.spyOn(global, 'clearTimeout').mockImplementation((() => { }) as any);
    FakeSocket.mode = 'hang';
    const pending = attachViaMux('conv-a');
    await settle();
    expect(http.calls).toEqual([]);                 // still waiting on the socket
    const open = timers.find(t => t.ms === MUX_WS_OPEN_TIMEOUT_MS)!;
    open.fn();
    const r = await pending;
    expect(r.status).toBe(200);
    expect(FakeSocket.all[0].closed).toBe(true);
    expect(http.calls[0].url).toBe('/api/chat/turns/mux');
  });

  it('a dropped socket gives each reader a network error and the next attach a new socket', async () => {
    const a = await attachViaMux('conv-a');
    FakeSocket.status = () => null;
    const unanswered = attachViaMux('conv-b');
    await settle();
    const read = a.body!.getReader().read();
    FakeSocket.all[0].drop();
    await expect(read).rejects.toBeInstanceOf(TypeError);
    await expect(unanswered).rejects.toBeInstanceOf(TypeError);
    FakeSocket.status = () => 200;
    const c = await attachViaMux('conv-c');
    expect(c.status).toBe(200);
    expect(FakeSocket.all.length).toBe(2);
    expect(http.calls).toEqual([]);
  });

  it('without WebSocket in the environment nothing changes: the SSE mux is used', async () => {
    delete g.WebSocket;
    expect(muxCarriesViewedTurn()).toBe(false);
    const a = await attachViaMux('conv-a');
    expect(a.status).toBe(200);
    expect(http.calls[0].url).toBe('/api/chat/turns/mux');
  });
});

describe('telling the server what is on screen', () => {
  // app/utils/work_class.py gives the turn on screen the reserved workers.
  const views = (ws: FakeSocket) => ws.sent.filter(m => m.op === 'view').map(m => m.conversation_id);

  it('the view is sent when the socket opens, before any attach, and on every change', async () => {
    setViewedConversation('conv-a');
    expect(FakeSocket.all).toEqual([]);              // a view alone opens no socket
    await attachViaMux('conv-b');
    const ws = FakeSocket.all[0];
    expect(ws.sent[0]).toEqual({ op: 'view', conversation_id: 'conv-a' });
    expect(ws.sent[1].op).toBe('attach');
    setViewedConversation('conv-b');
    setViewedConversation(null);
    expect(views(ws)).toEqual(['conv-a', 'conv-b', null]);
  });

  it('nothing is said before the module knows', async () => {
    await attachViaMux('conv-b');
    expect(views(FakeSocket.all[0])).toEqual([]);
    expect(FakeSocket.all[0].attaches().length).toBe(1);        // the socket was in use
  });
});

describe('the conversation on screen', () => {
  it('is carried by the socket, so the caller need not open a stream for it', () => {
    expect(muxCarriesViewedTurn()).toBe(true);
  });

  it('sendPayload asks before opening a dedicated stream for a reattach', () => {
    // The hop from this module to its one caller: without it a reattach on
    // screen still takes one of the six connections for the whole turn.
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const src: string = require('fs').readFileSync(
      require('path').join(__dirname, '..', '..', 'apis', 'chatApi.ts'), 'utf8');
    const at = src.indexOf('/api/chat/turn/${encodeURIComponent(conversationId)}/stream');
    expect(at).toBeGreaterThan(0);
    const choice = src.slice(src.lastIndexOf('let response = reattach', at), at);
    expect(choice).toContain('isStreamingToCurrentConversation && !muxCarriesViewedTurn()');
    expect(src).toMatch(/import \{[^}]*\bmuxCarriesViewedTurn\b[^}]*\} from '\.\.\/utils\/chatTurnMux'/);
  });

  it('a stream this tab sent is handed off at once, though it is on screen', async () => {
    setViewedConversation('conv-a');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    expect(r.headers.get('X-Ziya-Model')).toBe('model-9');
    const reader = r.body!.getReader();
    const got: string[] = [];
    const drain = (async () => {
      for (;;) { const { done, value } = await reader.read(); if (done) break; got.push(new TextDecoder().decode(value)); }
    })();
    d.push('data: before\n\n');
    await settle();
    const ws = FakeSocket.all[0];
    const [att] = ws.attaches();
    expect(att.conversation_id).toBe('conv-a');
    expect(att.handoff).toMatch(/^[a-z0-9]{1,32}$/);
    const marker = `: ziya-handoff ${att.handoff}\n\n`;
    d.push('data: still old\n\n' + marker.slice(0, 9));
    d.push(marker.slice(9) + 'data: on both\n\n');
    ws.deliver(envelope(att.attach_id, 'data: on both\n\n'));
    await settle();
    expect(d.state.cancelled).toBe(true);           // the HTTP connection is released
    ws.deliver(envelope(att.attach_id, 'data: later\n\n') + end(att.attach_id));
    await drain;
    expect(got.join('')).toBe('data: before\n\ndata: still old\n\ndata: on both\n\ndata: later\n\n');
    expect(http.calls).toEqual([]);
  });

  it('with only the SSE mux, a stream on screen stays on its own connection', async () => {
    FakeSocket.mode = 'refuse';
    await attachViaMux('conv-x');                   // the socket fails; SSE mux from here
    http.calls.length = 0;
    setViewedConversation('conv-a');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    expect(http.calls.filter(c => /\/attach$/.test(c.url))).toEqual([]);
    d.push('data: 1\n\n'); d.end();
    expect(await readAll(r)).toBe('data: 1\n\n');
    expect(d.state.cancelled).toBe(false);
  });

  it('a stream whose turn the server no longer has stays where it is', async () => {
    FakeSocket.status = () => 404;
    setViewedConversation('conv-a');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    expect(FakeSocket.all[0].attaches().length).toBe(1);   // the handoff was tried
    d.push('data: 1\n\n'); d.end();
    expect(await readAll(r)).toBe('data: 1\n\n');
    expect(d.state.cancelled).toBe(false);
  });
});
