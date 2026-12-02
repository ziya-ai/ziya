/**
 * @jest-environment node
 *
 * Client of the chat turn mux: turns in conversations the tab is not
 * showing share one connection instead of holding one each.
 *
 * The defect (2026-11-20, ~16 turns running): a browser allows six
 * connections per origin; with six turns attached every other request
 * queued in the browser, and `bulkSync timed out after 60000ms` while the
 * server answered curl at once.
 *
 * Node environment for web streams (node:stream/web).  Jest 27's sandbox
 * has no Response / Headers / DOMException in either environment, so the
 * small shims below stand in for them; they implement only what the module
 * and these tests use.
 *
 * What must hold:
 *  - the body attachViaMux returns is the turn's frames, byte for byte,
 *    with the turn's headers -- sendPayload reads it as it reads a fetch;
 *  - any number of attaches use one long-lived connection;
 *  - leaving (cancel, abort) detaches that turn only;
 *  - every failure of the mux degrades to the dedicated stream or to the
 *    error a dropped dedicated stream gives, never to a silent hang.
 */
import {
  MUX_ID_HEADER, MUX_IDLE_CLOSE_MS, MUX_RETRY_MS, MUX_HANDOFF_HEADER, HANDOFF_TIMEOUT_MS,
  attachViaMux, muxAttachedCount, _resetChatTurnMuxForTests,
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
const settle = async (n = 5) => { for (let i = 0; i < n; i++) await tick(); };

const envelope = (a: string, f: string) => `data: ${JSON.stringify({ a, f })}\n\n`;
const end = (a: string, error?: string) =>
  `data: ${JSON.stringify(error ? { a, end: true, error } : { a, end: true })}\n\n`;

interface Call { method: string; url: string; body?: any }

class FakeServer {
  calls: Call[] = [];
  muxes: Array<{ id: string; controller: ReadableStreamDefaultController<Uint8Array>; aborted: boolean }> = [];
  muxStatus = 200;
  handoffSupported = true;
  attachStatus: number | ((body: any) => number) = 200;
  /** Runs inside the attach request, before it answers. */
  onAttach: ((body: any) => void) | null = null;
  turnHeaders: Record<string, string> = { 'X-Ziya-Model': 'model-1', 'X-Ziya-Server-Message-Id': 'msg-7' };

  install() {
    (global as any).fetch = jest.fn(async (url: string, init: any = {}) => {
      const method = init.method || 'GET';
      const body = init.body ? JSON.parse(init.body) : undefined;
      this.calls.push({ method, url, body });
      if (init.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
      if (url === '/api/chat/turns/mux') {
        if (this.muxStatus !== 200) return new Response('{"detail":"Not Found"}', { status: this.muxStatus });
        const id = `mux-${this.muxes.length + 1}`;
        let controller!: ReadableStreamDefaultController<Uint8Array>;
        const stream = new ReadableStream<Uint8Array>({ start(c) { controller = c; } });
        const entry = { id, controller, aborted: false };
        this.muxes.push(entry);
        init.signal?.addEventListener('abort', () => {
          entry.aborted = true;
          try { controller.error(new DOMException('Aborted', 'AbortError')); } catch { /* closed */ }
        });
        return new Response(stream, { status: 200, headers: {
          [MUX_ID_HEADER]: id, ...(this.handoffSupported ? { [MUX_HANDOFF_HEADER]: '1' } : {}),
        } });
      }
      if (/\/attach$/.test(url)) {
        if (this.onAttach) {
          this.onAttach(body);
          await settle();          // the mux reader runs before this request answers
        }
        const status = typeof this.attachStatus === 'function' ? this.attachStatus(body) : this.attachStatus;
        if (status !== 200) return new Response(JSON.stringify({ error: `status ${status}` }), { status });
        return new Response(JSON.stringify({ attach_id: body.attach_id }), {
          status: 200, headers: { 'Content-Type': 'application/json', ...this.turnHeaders },
        });
      }
      if (/\/detach$/.test(url)) return new Response('{"detached":true}', { status: 200 });
      if (/^\/api\/chat\/turn\/[^/]+\/stream$/.test(url)) {
        return new Response('data: {"dedicated":true}\n\n', { status: 200, headers: { 'X-Dedicated': '1' } });
      }
      throw new Error(`unexpected fetch ${method} ${url}`);
    });
  }

  push(text: string, mux = this.muxes.length - 1) { this.muxes[mux].controller.enqueue(enc.encode(text)); }
  drop(mux = this.muxes.length - 1) { this.muxes[mux].controller.error(new TypeError('network error')); }
  count(method: string, re: RegExp) { return this.calls.filter(c => c.method === method && re.test(c.url)).length; }
  attaches() { return this.calls.filter(c => /\/attach$/.test(c.url)).map(c => c.body); }
  /** URL of the attach being answered (the call is recorded before attachStatus runs). */
  lastAttachUrl() { const a = this.calls.filter(c => /\/attach$/.test(c.url)); return a.length ? a[a.length - 1].url : ''; }
  detaches() { return this.calls.filter(c => /\/detach$/.test(c.url)).map(c => c.body.attach_id); }
}

async function readAll(response: Response): Promise<string> {
  return new TextDecoder().decode(await response.arrayBuffer());
}

let server: FakeServer;
beforeEach(() => {
  _resetChatTurnMuxForTests();
  server = new FakeServer();
  server.install();
});
afterEach(() => { jest.restoreAllMocks(); _resetChatTurnMuxForTests(); });

/** Capture timers instead of running them (Jest 27's fake timers also fake
 *  setImmediate, which the streams here need). */
function captureTimers() {
  const timers: Array<{ fn: () => void; ms: number; cleared: boolean }> = [];
  jest.spyOn(global, 'setTimeout').mockImplementation(((fn: () => void, ms: number) => {
    const t = { fn, ms, cleared: false };
    timers.push(t);
    return t as any;
  }) as any);
  jest.spyOn(global, 'clearTimeout').mockImplementation(((t: any) => { if (t) t.cleared = true; }) as any);
  return timers;
}

describe('routing', () => {
  it('each attach gets its own turn, byte for byte, over one connection', async () => {
    const a = await attachViaMux('conv-a');
    const b = await attachViaMux('conv-b');
    const c = await attachViaMux('conv-c');
    const [ia, ib, ic] = server.attaches().map(x => x.attach_id);
    expect(server.attaches().map(x => x.conversation_id)).toEqual(['conv-a', 'conv-b', 'conv-c']);
    expect(new Set([ia, ib, ic]).size).toBe(3);

    const fa = ['data: {"content": "a1 \\"q\\" \\n"}\n\n', 'data: first\ndata: second\n\n', 'data: {"t":"日本語 ⏱️"}\n\n'];
    const fb = ['data: {"content": "b1"}\n\n', 'data: {"type":"stream_end"}\n\n'];
    server.push(envelope(ia, fa[0]) + envelope(ib, fb[0]));
    server.push(envelope(ia, fa[1]) + envelope(ia, fa[2]) + envelope(ib, fb[1]));
    server.push(end(ia) + end(ib) + end(ic));

    expect(await readAll(a)).toBe(fa.join(''));
    expect(await readAll(b)).toBe(fb.join(''));
    expect(await readAll(c)).toBe('');
    // One long-lived connection for three turns; no dedicated stream.
    expect(server.count('GET', /^\/api\/chat\/turns\/mux$/)).toBe(1);
    expect(server.count('GET', /\/stream$/)).toBe(0);
    // A turn that ended on its own is not detached.
    expect(server.detaches()).toEqual([]);
  });

  it('the Response looks like the dedicated stream: 200 and the turn headers', async () => {
    const r = await attachViaMux('conv-a');
    expect(r.ok).toBe(true);
    expect(r.status).toBe(200);
    expect(r.headers.get('X-Ziya-Model')).toBe('model-1');
    expect(r.headers.get('X-Ziya-Server-Message-Id')).toBe('msg-7');
    expect(r.body).toBeTruthy();
    server.push(end(server.attaches()[0].attach_id));
    await readAll(r);
  });

  it('frames sent while the attach request is still in flight are not lost', async () => {
    server.onAttach = body => server.push(envelope(body.attach_id, 'data: early\n\n'));
    const r = await attachViaMux('conv-a');
    server.push(end(server.attaches()[0].attach_id));
    expect(await readAll(r)).toBe('data: early\n\n');
  });

  it('an envelope split across network chunks is reassembled', async () => {
    const r = await attachViaMux('conv-a');
    const id = server.attaches()[0].attach_id;
    const text = envelope(id, 'data: {"content": "split"}\n\n') + end(id);
    server.push(text.slice(0, 17));
    await settle();
    server.push(text.slice(17, 40));
    server.push(text.slice(40));
    expect(await readAll(r)).toBe('data: {"content": "split"}\n\n');
  });

  it('a mux keepalive reaches every attached turn', async () => {
    const a = await attachViaMux('conv-a');
    const b = await attachViaMux('conv-b');
    const [ia, ib] = server.attaches().map(x => x.attach_id);
    server.push(': mux mux-1\n\n: keepalive\n\n');
    server.push(end(ia) + end(ib));
    expect(await readAll(a)).toBe(': keepalive\n\n');
    expect(await readAll(b)).toBe(': keepalive\n\n');
  });

  it('frames for an attach nobody holds are dropped without disturbing others', async () => {
    const a = await attachViaMux('conv-a');
    const id = server.attaches()[0].attach_id;
    server.push(envelope('nobody', 'data: x\n\n') + 'data: not json\n\n' + envelope(id, 'data: ok\n\n') + end(id));
    expect(await readAll(a)).toBe('data: ok\n\n');
  });
});

describe('leaving', () => {
  it('cancelling one reader detaches that turn only', async () => {
    const a = await attachViaMux('conv-a');
    const b = await attachViaMux('conv-b');
    const [ia, ib] = server.attaches().map(x => x.attach_id);
    const reader = a.body!.getReader();
    server.push(envelope(ia, 'data: 1\n\n'));
    expect(new TextDecoder().decode((await reader.read()).value)).toBe('data: 1\n\n');
    await reader.cancel();
    await settle();
    expect(server.detaches()).toEqual([ia]);
    expect(await muxAttachedCount()).toBe(1);
    server.push(envelope(ia, 'data: late\n\n') + envelope(ib, 'data: b\n\n') + end(ib));
    expect(await readAll(b)).toBe('data: b\n\n');
    expect(server.muxes[0].aborted).toBe(false);
  });

  it('an abort signal rejects the read with AbortError and detaches', async () => {
    const ac = new AbortController();
    const a = await attachViaMux('conv-a', ac.signal);
    const id = server.attaches()[0].attach_id;
    const reader = a.body!.getReader();
    const pending = reader.read();
    ac.abort();
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
    await settle();
    expect(server.detaches()).toEqual([id]);
    expect(await muxAttachedCount()).toBe(0);
  });

  it('an already-aborted signal throws before anything is sent', async () => {
    const ac = new AbortController();
    ac.abort();
    await expect(attachViaMux('conv-a', ac.signal)).rejects.toMatchObject({ name: 'AbortError' });
    expect(server.calls).toEqual([]);
  });

  it('the connection is closed once idle, and reopened for the next attach', async () => {
    const timers = captureTimers();
    const a = await attachViaMux('conv-a');
    expect(timers).toEqual([]);                      // attached: no idle timer
    server.push(end(server.attaches()[0].attach_id));
    await readAll(a);
    await settle();
    expect(timers.map(t => t.ms)).toEqual([MUX_IDLE_CLOSE_MS]);
    expect(server.muxes[0].aborted).toBe(false);
    timers[0].fn();
    expect(server.muxes[0].aborted).toBe(true);
    await settle();
    const b = await attachViaMux('conv-b');
    expect(server.muxes.length).toBe(2);
    expect(server.attaches()[1].conversation_id).toBe('conv-b');
    server.push(end(server.attaches()[1].attach_id));
    await readAll(b);
  });

  it('an attach during the idle window keeps the connection', async () => {
    const timers = captureTimers();
    const a = await attachViaMux('conv-a');
    server.push(end(server.attaches()[0].attach_id));
    await readAll(a);
    await settle();
    expect(timers.length).toBe(1);
    const b = await attachViaMux('conv-b');
    expect(timers[0].cleared).toBe(true);
    expect(server.muxes.length).toBe(1);
    expect(server.muxes[0].aborted).toBe(false);
    server.push(envelope(server.attaches()[1].attach_id, 'data: b\n\n') + end(server.attaches()[1].attach_id));
    expect(await readAll(b)).toBe('data: b\n\n');
  });

  it('a reader cancelled mid-turn also starts the idle timer', async () => {
    const timers = captureTimers();
    const a = await attachViaMux('conv-a');
    await a.body!.getReader().cancel();
    await settle();
    expect(timers.map(t => t.ms)).toEqual([MUX_IDLE_CLOSE_MS]);
  });
});

describe('failure degrades, never hangs', () => {
  it('a dropped mux connection fails every reader like a dropped stream', async () => {
    const a = await attachViaMux('conv-a');
    const b = await attachViaMux('conv-b');
    const ra = a.body!.getReader().read();
    const rb = b.body!.getReader().read();
    server.drop();
    await expect(ra).rejects.toBeInstanceOf(TypeError);
    await expect(rb).rejects.toBeInstanceOf(TypeError);
    // The next attach opens a new connection.
    const c = await attachViaMux('conv-c');
    expect(server.muxes.length).toBe(2);
    server.push(end(server.attaches()[2].attach_id));
    expect(await readAll(c)).toBe('');
  });

  it('a turn that ends with an error envelope fails its reader only', async () => {
    const a = await attachViaMux('conv-a');
    const b = await attachViaMux('conv-b');
    const [ia, ib] = server.attaches().map(x => x.attach_id);
    const ra = a.body!.getReader().read();
    server.push(end(ia, 'kaput') + envelope(ib, 'data: b\n\n') + end(ib));
    await expect(ra).rejects.toBeInstanceOf(TypeError);
    expect(await readAll(b)).toBe('data: b\n\n');
  });

  it('a server without the endpoint gets the dedicated stream, and is not re-probed', async () => {
    server.muxStatus = 404;
    const a = await attachViaMux('conv a/1');
    expect(a.headers.get('X-Dedicated')).toBe('1');
    expect(server.calls[1].url).toBe('/api/chat/turn/conv%20a%2F1/stream');
    await attachViaMux('conv-b');
    expect(server.count('GET', /^\/api\/chat\/turns\/mux$/)).toBe(1);
    expect(server.count('GET', /\/stream$/)).toBe(2);
    // After the retry window it is tried again.
    const now = Date.now();
    jest.spyOn(Date, 'now').mockReturnValue(now + MUX_RETRY_MS + 1);
    server.muxStatus = 200;
    const c = await attachViaMux('conv-c');
    (Date.now as jest.Mock).mockRestore();
    expect(server.count('GET', /^\/api\/chat\/turns\/mux$/)).toBe(2);
    expect(c.headers.get('X-Dedicated')).toBeNull();
    server.push(end(server.attaches()[0].attach_id));
    await readAll(c);
  });

  it('no turn: the 404 is returned as the dedicated endpoint would return it', async () => {
    server.attachStatus = 404;
    const r = await attachViaMux('conv-a');
    expect(r.ok).toBe(false);
    expect(r.status).toBe(404);
    expect(await muxAttachedCount()).toBe(0);
    expect(server.count('GET', /\/stream$/)).toBe(0);
  });

  it('a mux the server no longer has: dedicated stream now, a new mux next time', async () => {
    server.attachStatus = 410;
    const r = await attachViaMux('conv-a');
    expect(r.headers.get('X-Dedicated')).toBe('1');
    server.attachStatus = 200;
    const b = await attachViaMux('conv-b');
    expect(server.muxes.length).toBe(2);
    expect(b.headers.get('X-Dedicated')).toBeNull();
    server.push(end(server.attaches()[1].attach_id));
    await readAll(b);
  });

  // 2026-12-01: a full mux (MAX_ATTACHES = 64) used to give the turn a
  // DEDICATED stream.  A tree with more running children than one mux holds
  // then took one connection per extra child, out of the browser's six per
  // origin, and once six were held every other request -- the handoff
  // drawer's draft POST among them -- queued in the browser for ever.  A
  // second mux costs one connection for 64 more turns.
  it('a full mux (429) opens a second mux for that turn; the first keeps its turns', async () => {
    const a = await attachViaMux('conv-a');
    // The first mux refuses conv-b once; a fresh mux accepts it.
    server.attachStatus = body => (body.conversation_id === 'conv-b' && /mux-1\//.test(server.lastAttachUrl()) ? 429 : 200);
    const b = await attachViaMux('conv-b');
    expect(server.muxes.length).toBe(2);
    expect(b.headers.get('X-Dedicated')).toBeNull();
    expect(server.count('GET', /\/stream$/)).toBe(0);
    // Both turns stream, each on its own mux.
    const [attachA, , attachB] = server.attaches();
    server.push(envelope(attachA.attach_id, 'data: a\n\n') + end(attachA.attach_id), 0);
    server.push(envelope(attachB.attach_id, 'data: b\n\n') + end(attachB.attach_id), 1);
    expect(await readAll(a)).toBe('data: a\n\n');
    expect(await readAll(b)).toBe('data: b\n\n');
  });

  it('a turn refused by the fresh mux too takes a dedicated stream', async () => {
    const a = await attachViaMux('conv-a');
    server.attachStatus = body => (body.conversation_id === 'conv-b' ? 429 : 200);
    const b = await attachViaMux('conv-b');
    expect(b.headers.get('X-Dedicated')).toBe('1');
    expect(server.muxes.length).toBe(2);
    const id = server.attaches()[0].attach_id;
    server.push(envelope(id, 'data: a\n\n') + end(id), 0);
    expect(await readAll(a)).toBe('data: a\n\n');
  });
});


// ── stage 2: a dedicated stream is handed off to the mux ──────────────────
//
// 2026-11-22: with the first-layer mux deployed, a host with many running
// threads still showed listChats / getChat / bulkSync timeouts and a static
// chunk that would not load, while its server answered curl at once.  A
// turn sent from the tab, or attached while on screen, kept a connection
// of its own after the user moved on; six of them starve the browser.

/** A dedicated stream the test feeds, as fetch would return it. */
function dedicatedStream(headers: Record<string, string> = { 'X-Ziya-Model': 'model-9' }) {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const state = { cancelled: false };
  const stream = new ReadableStream<Uint8Array>({
    start(c) { controller = c; },
    cancel() { state.cancelled = true; },
  });
  return {
    response: new Response(stream as any, { status: 200, headers }),
    push: (t: string) => controller.enqueue(enc.encode(t)),
    end: () => controller.close(),
    fail: () => controller.error(new TypeError('network error')),
    state,
  };
}

const handoffOf = (body: any) => `: ziya-handoff ${body.handoff}\n\n`;

describe('handoff of a dedicated stream', () => {
  it('while its conversation is on screen the stream is passed through untouched', async () => {
    setViewedConversation('conv-a');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    expect(r.status).toBe(200);
    expect(r.headers.get('X-Ziya-Model')).toBe('model-9');
    d.push('data: 1\n\n'); d.push('data: 2\n\n'); d.end();
    expect(await readAll(r)).toBe('data: 1\n\ndata: 2\n\n');
    expect(server.calls).toEqual([]);
  });

  it('leaving the conversation moves it: every byte once, old connection released', async () => {
    setViewedConversation('conv-a');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    const reader = r.body!.getReader();
    const got: string[] = [];
    const drain = (async () => {
      for (;;) { const { done, value } = await reader.read(); if (done) break; got.push(new TextDecoder().decode(value)); }
    })();
    d.push('data: before\n\n');
    await settle();
    setViewedConversation('conv-b');
    await settle();
    const [att] = server.attaches();
    expect(att.conversation_id).toBe('conv-a');
    expect(att.handoff).toMatch(/^[a-z0-9]{1,32}$/);
    // The server marks the old stream, then both carry what follows.
    const marker = handoffOf(att);
    d.push('data: still old\n\n' + marker.slice(0, 9));        // marker split across chunks
    d.push(marker.slice(9) + 'data: also on mux\n\n');
    server.push(envelope(att.attach_id, 'data: also on mux\n\n'));
    await settle();
    expect(d.state.cancelled).toBe(true);
    server.push(envelope(att.attach_id, 'data: later\n\n') + end(att.attach_id));
    await drain;
    expect(got.join('')).toBe('data: before\n\ndata: still old\n\ndata: also on mux\n\ndata: later\n\n');
    expect(server.count('GET', /^\/api\/chat\/turns\/mux$/)).toBe(1);
  });

  it('a stream tracked for a conversation already off screen moves at once', async () => {
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    const [att] = server.attaches();
    expect(att.handoff).toBeTruthy();
    d.push(handoffOf(att));
    server.push(envelope(att.attach_id, 'data: x\n\n') + end(att.attach_id));
    expect(await readAll(r)).toBe('data: x\n\n');
    expect(d.state.cancelled).toBe(true);
  });

  it('a view update that names the same conversation moves nothing', async () => {
    setViewedConversation('conv-a');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    setViewedConversation('conv-a');
    await settle();
    expect(server.calls).toEqual([]);
    setViewedConversation('conv-b');             // control: leaving does
    await settle();
    expect(server.attaches().length).toBe(1);
    d.end();
    await readAll(r);
  });

  it('nothing moves before the module is told what is on screen', async () => {
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    d.push('data: 1\n\n'); d.end();
    expect(await readAll(r)).toBe('data: 1\n\n');
    expect(server.calls).toEqual([]);
  });

  it('the marker arriving before the attach request answers still switches', async () => {
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    server.onAttach = body => {
      d.push('data: old\n\n' + handoffOf(body));
      server.push(envelope(body.attach_id, 'data: new\n\n') + end(body.attach_id));
    };
    const r = trackDedicatedStream('conv-a', d.response);
    expect(await readAll(r)).toBe('data: old\n\ndata: new\n\n');
  });

  it('a server that would replay is never handed a stream', async () => {
    server.handoffSupported = false;
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    expect(server.attaches()).toEqual([]);
    d.push('data: 1\n\n'); d.end();
    expect(await readAll(r)).toBe('data: 1\n\n');
    expect(d.state.cancelled).toBe(false);
  });

  it('no mux endpoint: the stream stays where it is', async () => {
    server.muxStatus = 404;
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    d.push('data: 1\n\n'); d.end();
    expect(await readAll(r)).toBe('data: 1\n\n');
    expect(server.count('GET', /\/stream$/)).toBe(0);
  });

  it('a refused attach leaves the stream whole, including what was held back', async () => {
    server.attachStatus = 429;
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    const reader = r.body!.getReader();
    let got = '';
    const drain = (async () => {
      for (;;) { const { done, value } = await reader.read(); if (done) break; got += new TextDecoder().decode(value); }
    })();
    d.push('data: 1\n\n: ziya-hand');          // looks like the start of a marker
    await settle(10);
    // Released as soon as the attach is refused, not when the stream ends.
    expect(got).toBe('data: 1\n\n: ziya-hand');
    d.push('data: 2\n\n'); d.end();
    await drain;
    expect(got).toBe('data: 1\n\n: ziya-handdata: 2\n\n');
    expect(d.state.cancelled).toBe(false);
    expect(await muxAttachedCount()).toBe(0);
  });

  it('a marker that never comes: the handoff is given up and the mux attach dropped', async () => {
    const timers = captureTimers();
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    const [att] = server.attaches();
    d.push('data: 1\n\n');
    server.push(envelope(att.attach_id, 'data: dup\n\n'));
    await settle();
    const t = timers.find(x => x.ms === HANDOFF_TIMEOUT_MS && !x.cleared);
    expect(t).toBeTruthy();
    t!.fn();
    await settle();
    expect(server.detaches()).toEqual([att.attach_id]);
    // A marker that turns up late is only a comment; nothing is switched.
    d.push(handoffOf(att) + 'data: 2\n\n'); d.end();
    expect(await readAll(r)).toBe('data: 1\n\n' + handoffOf(att) + 'data: 2\n\n');
    expect(d.state.cancelled).toBe(false);
  });

  it('the old stream ending before the marker ends the body and drops the attach', async () => {
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    const [att] = server.attaches();
    d.push('data: last\n\n'); d.end();
    expect(await readAll(r)).toBe('data: last\n\n');
    await settle();
    expect(server.detaches()).toEqual([att.attach_id]);
  });

  it('cancelling the reader mid-handoff cancels the old stream and the attach', async () => {
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    const [att] = server.attaches();
    await r.body!.getReader().cancel();
    await settle();
    expect(d.state.cancelled).toBe(true);
    expect(server.detaches()).toEqual([att.attach_id]);
  });

  it('after the move, cancelling the reader detaches from the mux', async () => {
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    const [att] = server.attaches();
    d.push(handoffOf(att));
    const reader = r.body!.getReader();
    server.push(envelope(att.attach_id, 'data: x\n\n'));
    expect(new TextDecoder().decode((await reader.read()).value)).toBe('data: x\n\n');
    await reader.cancel();
    await settle();
    expect(server.detaches()).toEqual([att.attach_id]);
  });

  it('a failure of the old stream reaches the reader', async () => {
    setViewedConversation('conv-a');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    const read = r.body!.getReader().read();
    d.fail();
    await expect(read).rejects.toBeInstanceOf(TypeError);
  });

  it('a stream already on the mux, and an error response, are returned as they are', async () => {
    setViewedConversation('conv-b');
    const muxed = await attachViaMux('conv-a');
    expect(trackDedicatedStream('conv-a', muxed)).toBe(muxed);
    const bad = new Response('{"error":"x"}', { status: 500 });
    expect(trackDedicatedStream('conv-a', bad)).toBe(bad);
    expect(server.attaches().length).toBe(1);
    server.push(end(server.attaches()[0].attach_id));
    await readAll(muxed);
  });

  it('coming back to a moved conversation and leaving again does not move it twice', async () => {
    setViewedConversation('conv-b');
    const d = dedicatedStream();
    const r = trackDedicatedStream('conv-a', d.response);
    await settle();
    const [att] = server.attaches();
    d.push(handoffOf(att));
    await settle();
    setViewedConversation('conv-a');
    setViewedConversation('conv-c');
    await settle();
    expect(server.attaches().length).toBe(1);
    server.push(end(att.attach_id));
    await readAll(r);
  });
});
