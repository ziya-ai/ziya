/**
 * Seams between a server-started turn and the ordinary send pipeline.
 * The helpers are unit-tested in utils/__tests__/chatTurnReattachServerAuthored
 * .test.ts; each hop below is a place where a correct helper could be left
 * uncalled.  Static, like the other wiring tests: the watcher, sendPayload
 * and ChatProvider need the full context stack to render.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = path.resolve(__dirname, '..', '..');
const read = (f: string) => fs.readFileSync(path.join(SRC, f), 'utf8');

/** Text from the first occurrence of `start` to the next `end`. */
function slice(src: string, start: string, end: string): string {
  const s = src.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = src.indexOf(end, s + start.length);
  expect(e).toBeGreaterThan(s);
  return src.slice(s, e);
}

describe('watcher: running server turns are found and attached', () => {
  const watcher = read('components/ChatTurnReattachWatcher.tsx');
  const poll = slice(watcher, 'fetchActiveChatTurns()', 'CHAT_TURN_ORPHANED_EVENT');

  it('polls the active list on an interval and stops on unmount', () => {
    expect(watcher).toMatch(/setInterval\([^)]*SERVER_TURN_POLL_MS\)/);
    expect(poll).toContain('clearInterval(');
  });

  it('each candidate goes through decideReattach and the send pipeline', () => {
    expect(poll).toContain('serverTurnCandidates(');
    expect(poll).toContain('decideReattach(');
    expect(poll).toMatch(/send\(\{[\s\S]*?reattach: true/);
  });

  it('carries the streaming mark, which is what the sidebar spinner reads', () => {
    expect(poll).toContain('markRef.current.add(id)');
    expect(poll).toContain('markRef.current.remove(id)');
  });

  it('asks the other tabs first, so one tab owns the stream', () => {
    expect(poll).toContain("'streaming-probe'");
  });
});

describe('sendPayload: the saved message takes the server\'s id', () => {
  const api = read('apis/chatApi.ts');

  it('reads the header from the response it streams', () => {
    expect(api).toContain('response.headers.get(SERVER_MESSAGE_ID_HEADER)');
  });

  it('stamps every message it adds after that, not one call site', () => {
    const block = slice(api, 'response.headers.get(SERVER_MESSAGE_ID_HEADER)', 'const reader = response.body.getReader()');
    expect(block).toMatch(/addMessageToConversation = \(/);
    expect(block).toContain('stampServerMessageId(');
  });
});

describe('ChatContext: the stamped message replaces the server checkpoint', () => {
  const ctx = read('context/ChatContext.tsx');
  const add = slice(ctx, 'serverCheckpointIndex(', 'DUPLICATE GUARD');

  it('is checked before the duplicate guard, which would drop it', () => {
    expect(ctx.indexOf('serverCheckpointIndex(')).toBeLessThan(ctx.indexOf('isDuplicateMessage(message, msgs, mintedId)'));
  });

  it('replaces the content and saves', () => {
    expect(add).toContain('content: message.content');
    expect(add).toContain('queueSave(');
  });
});

describe('Conversation: the checkpoint is not drawn under the live stream', () => {
  it('skips it in the message map', () => {
    const conv = read('components/Conversation.tsx');
    expect(conv).toMatch(/if \(isLiveServerCheckpoint\(msg, [^)]*\)\)\) return null;/);
  });
});

describe('spawned children reach the sidebar during the spawning turn', () => {
  it('chat_spawn is one of the tools whose result triggers the summary pull', () => {
    const api = read('apis/chatApi.ts');
    const at = api.indexOf("'conversationOrganizedFromBackend'");
    expect(at).toBeGreaterThan(-1);
    const gate = api.slice(api.lastIndexOf("unwrappedData.type === 'tool_display'", at), at);
    const names = /chat_\(([a-z|]+)\)/.exec(gate)?.[1].split('|') ?? [];
    expect(names).toContain('spawn');
    expect(names).toContain('fork');
  });

  // The event's handler used to call only syncWithServer, which returns at
  // once while a conversation in this tab is streaming -- and the one that
  // called the tool is.  The children showed up when every stream ended.
  const ctx = read('context/ChatContext.tsx');
  const handler = slice(ctx, 'const pullBackendCreated = async',
    "window.addEventListener('conversationOrganizedFromBackend'");

  it('the premise holds: the full sync runs at most every 30 s', () => {
    // The sync no longer stops while this tab streams
    // (context/__tests__/syncRunsWhileStreaming.test.ts), but it is a 30 s
    // poll; the targeted pull below is what puts the children on screen at
    // the moment the tool returns.
    const tail = ctx.slice(ctx.indexOf('syncWithServerRef.current = syncWithServer;'));
    expect(tail).toMatch(/setInterval\(syncWithServer, 30_000\)/);
  });

  it('the handler passes the tool result to a pull of the created conversations', () => {
    expect(handler).toMatch(/const handleOrganizedFromBackend = \(e: Event\)/);
    expect(handler).toMatch(/pullBackendCreated\(detail\?\.result\)/);
  });

  it('the pull fetches the named conversations and only adds to the list', () => {
    const pull = slice(handler, 'const pullBackendCreated = async', 'const handleOrganizedFromBackend');
    expect(pull).toContain('createdConversationIds(');
    expect(pull).toContain('syncApi.bulkGetChats(');
    expect(pull).toContain('conversationFromServerChat(');
    expect(pull).toMatch(/setConversations\(prev => addMissingConversations\(prev, /);
    // Not through the gated sync, and not gated on streaming itself.
    expect(pull).not.toContain('syncWithServerRef');
    expect(pull).not.toContain('streamingConversationsRef');
  });

  it('the pull saves them and tells the other tabs', () => {
    const pull = slice(handler, 'const pullBackendCreated = async', 'const handleOrganizedFromBackend');
    expect(pull).toContain('db.saveConversations(');
    expect(pull).toMatch(/projectSync\.post\('conversations-changed', \{ ids/);
  });

  it('the attach poll that gives a child its spinner does not wait for other streams', () => {
    const watcher = read('components/ChatTurnReattachWatcher.tsx');
    const run = slice(watcher, 'const run = async () => {', 'fetchActiveChatTurns()');
    expect(run).not.toMatch(/streamingRef\.current\.size/);
  });
});

describe('mid-turn rename and move of a conversation the tab has', () => {
  const ctx = read('context/ChatContext.tsx');
  const handler = slice(ctx, 'const handleOrganizedFromBackend = (e: Event)',
    "window.addEventListener('conversationOrganizedFromBackend'");

  it('the handler applies the tool result to the list, outside the gated sync', () => {
    expect(handler).toMatch(
      /setConversations\(prev => applyOrganizedMetadata\(prev, detail\?\.tool, detail\?\.result\)\)/);
    expect(handler.indexOf('applyOrganizedMetadata(')).toBeLessThan(handler.indexOf('syncWithServerRef'));
  });
});

describe('a spawned child that finishes unattached gets its answer', () => {
  const ctx = read('context/ChatContext.tsx');
  const settle = slice(ctx, 'const settleCreated = async', 'const pullBackendCreated = async');
  const pull = slice(ctx, 'const pullBackendCreated = async', 'const handleOrganizedFromBackend');

  it('the pull hands the started children to the settle loop', () => {
    expect(pull).toMatch(/startedChildIds\(result\)[\s\S]*?unsettled\.set\(id, \{ owner, tries: 0 \}\)/);
  });

  it('it adds no poll: it runs on the result of the watcher\'s existing one', () => {
    const watcher = read('components/ChatTurnReattachWatcher.tsx');
    // The candidates are computed first now (the off-screen ones are
    // watched before the event goes out), so the slice ends at the attach.
    const publish = slice(watcher, 'const statuses = await fetchActiveChatTurns()', 'decideReattach(');
    expect(publish).toMatch(/new CustomEvent\(ACTIVE_CHAT_TURNS_EVENT, \{ detail: \{ statuses \} \}\)/);
    expect(ctx).toMatch(/window\.addEventListener\(ACTIVE_CHAT_TURNS_EVENT, onActiveTurns\)/);
    expect(ctx).toMatch(/window\.removeEventListener\(ACTIVE_CHAT_TURNS_EVENT, onActiveTurns\)/);
    expect(settle).not.toContain('setInterval');
    expect(settle).not.toContain('fetchActiveChatTurns');
  });

  it('it skips conversations streaming here', () => {
    expect(settle).toMatch(/settledCreatedIds\([\s\S]*?streamingConversationsRef\.current\)/);
  });

  it('a fetch that failed does not count against a child', () => {
    expect(settle).toMatch(/if \(!fetched\) continue;/);
  });

  it('a record is applied only once its answer has landed, through the guarded refresh', () => {
    expect(settle).toContain('answerLanded(full)');
    expect(settle).toMatch(/setConversations\(prev => refreshSettledConversation\(prev, full, /);
    // The guard reads the streaming set when the update runs, not earlier.
    expect(settle).toMatch(/streamingHere: streamingConversationsRef\.current\.has\(id\)/);
    expect(settle).not.toContain('syncWithServerRef');
  });

  it('the loop is bounded and stops with the effect', () => {
    expect(settle).toContain('SETTLE_MAX_TRIES');
    const cleanup = slice(ctx, "window.addEventListener('conversationOrganizedFromBackend'",
      "window.removeEventListener('conversationOrganizedFromBackend'");
    expect(cleanup).toContain('unsettled.clear()');
  });
});

// 2026-11-22: six spawned children on disk with running turns, none in the
// sidebar, and their ziya:// links opened an empty conversation.  The pull
// above is one attempt in one tab; these are the two paths that no longer
// depend on it.  Red until the ChatContext.tsx changes are applied.
describe('a running server turn in a conversation the tab does not hold', () => {
  const ctx = read('context/ChatContext.tsx');
  const pull = slice(ctx, 'const pullUnknownServerTurns = async',
    "window.addEventListener('conversationOrganizedFromBackend'");

  it('every result of the running-turn poll is checked', () => {
    const onTurns = slice(ctx, 'const onActiveTurns = (e: Event)', 'window.addEventListener(ACTIVE_CHAT_TURNS_EVENT');
    expect(onTurns).toMatch(/pullUnknownServerTurns\(statuses\)/);
    // Positive control: the settle loop it sits beside is still called.
    expect(onTurns).toMatch(/settleCreated\(statuses\)/);
  });

  it('fetches the unknown ones, keeps this project\'s, and only adds to the list', () => {
    expect(pull).toContain('unknownServerTurnIds(');
    expect(pull).toContain('syncApi.bulkGetChats(');
    expect(pull).toContain('listedInProject(');
    expect(pull).toMatch(/setConversations\(prev => addMissingConversations\(prev, /);
    expect(pull).not.toContain('syncWithServerRef');
    expect(pull).not.toContain('streamingConversationsRef');
  });

  it('a fetch that failed is retried and not counted', () => {
    const failed = pull.indexOf('if (!fetched');
    const counted = pull.indexOf('unknownTurnTries.set(');
    expect(failed).toBeGreaterThan(-1);
    expect(counted).toBeGreaterThan(failed);
  });

  it('is bounded and cleared with the effect', () => {
    expect(pull).toContain('UNKNOWN_TURN_MAX_TRIES');
    const cleanup = slice(ctx, "window.addEventListener('conversationOrganizedFromBackend'",
      "window.removeEventListener('conversationOrganizedFromBackend'");
    expect(cleanup).toContain('unknownTurnTries.clear()');
  });
});

describe('opening a conversation the tab does not hold (a ziya:// link)', () => {
  const ctx = read('context/ChatContext.tsx');
  const load = slice(ctx, 'const loadConversation = useCallback(', 'const needsLazyLoad');

  it('fetches the record and adds it, instead of showing an empty conversation', () => {
    const at = load.indexOf('if (!convEntry');
    expect(at).toBeGreaterThan(-1);
    const branch = load.slice(at);
    expect(branch).toContain('syncApi.bulkGetChats(');
    expect(branch).toContain('conversationFromServerChat(');
    expect(branch).toMatch(/setConversations\(prev => addMissingConversations\(prev, /);
  });

  it('the selection still happens first, without waiting on the fetch', () => {
    expect(load.indexOf('setCurrentConversationId(conversationId)')).toBeLessThan(load.indexOf('if (!convEntry'));
  });
});

describe('background attaches share one connection (chat turn mux)', () => {
  // A browser allows six connections per origin.  Each attached turn held
  // one, so six running turns queued every other request in the browser.
  const api = read('apis/chatApi.ts');
  const branch = slice(api, 'let response = reattach', 'console.log("Initial API response:"');

  it('a reattach to a conversation not on screen goes through the mux', () => {
    expect(api).toMatch(/import \{[^}]*\battachViaMux\b[^}]*\} from '\.\.\/utils\/chatTurnMux';/);
    expect(branch).toMatch(/:\s*attachViaMux\(conversationId, signal\)/);
  });

  it('the conversation on screen keeps its dedicated stream', () => {
    const viewed = slice(branch, 'isStreamingToCurrentConversation', 'attachViaMux(');
    expect(viewed).toContain('fetch(`/api/chat/turn/${encodeURIComponent(conversationId)}/stream`');
  });

  it('a fresh send is not routed through the mux', () => {
    const fresh = branch.slice(branch.indexOf('attachViaMux('));
    expect(fresh).toContain('await getApiResponse(');
    expect(api.match(/attachViaMux\(/g)?.length).toBe(1);
  });

  it('client and server agree on the paths and the header', () => {
    const py = fs.readFileSync(path.resolve(SRC, '..', '..', 'app', 'agents', 'chat_turn_mux.py'), 'utf8');
    const ts = read('utils/chatTurnMux.ts');
    const header = /MUX_ID_HEADER = "([^"]+)"/.exec(py)?.[1];
    expect(header).toBeTruthy();
    expect(ts).toContain(`MUX_ID_HEADER = '${header}'`);
    expect(py).toContain('@router.get("/api/chat/turns/mux")');
    expect(ts).toContain("fetch('/api/chat/turns/mux'");
    for (const op of ['attach', 'detach']) {
      expect(py).toContain(`@router.post("/api/chat/turns/mux/{mux_id}/${op}")`);
      expect(ts).toContain('`/api/chat/turns/mux/${mux.id}/' + op + '`');
    }
    // The envelope keys the server writes are the ones the client reads.
    expect(py).toContain('{"a": attach_id, "f": frame}');
    expect(py).toContain('{"a": attach_id, "end": True}');
    expect(ts).toMatch(/env\.a\b[\s\S]*env\.end\b[\s\S]*env\.f\b/);
  });
});

describe('a dedicated stream is handed off when its conversation leaves the screen', () => {
  // Stage 2 of the mux.  A turn sent from the tab, or attached while on
  // screen, kept a connection of its own after the user moved on; six of
  // them starve the browser (2026-11-22: listChats / getChat / bulkSync
  // timeouts on a busy host whose server answered curl at once).
  const api = read('apis/chatApi.ts');
  const watcher = read('components/ChatTurnReattachWatcher.tsx');
  const client = read('utils/chatTurnMux.ts');

  it('sendPayload wraps the response it is about to read', () => {
    expect(api).toMatch(/import \{[^}]*\battachViaMux\b[^}]*\btrackDedicatedStream\b[^}]*\} from '\.\.\/utils\/chatTurnMux';/);
    const at = api.indexOf('response = trackDedicatedStream(conversationId, response, signal);');
    expect(at).toBeGreaterThan(-1);
    // After the error handling that may replace the response, before the read.
    expect(at).toBeGreaterThan(api.indexOf("throw new Error('No body in response')"));
    expect(at).toBeLessThan(api.indexOf('response.body.getReader()'));
    expect(api.match(/trackDedicatedStream\(/g)?.length).toBe(1);
  });

  it('the app tells the mux client which conversation is on screen', () => {
    expect(watcher).toMatch(/import \{ setViewedConversation \} from '\.\.\/utils\/chatTurnMux';/);
    expect(watcher).toMatch(
      /useEffect\(\(\) => \{\s*setViewedConversation\(currentConversationId \|\| null\);\s*\}, \[currentConversationId\]\);/);
  });

  it('client and server agree on the marker, the header and the attach field', () => {
    const app = path.resolve(SRC, '..', '..', 'app', 'agents');
    const relayPy = fs.readFileSync(path.join(app, 'chat_turn_relay.py'), 'utf8');
    const muxPy = fs.readFileSync(path.join(app, 'chat_turn_mux.py'), 'utf8');
    expect(relayPy).toContain('return f": ziya-handoff {token}\\n\\n"');
    expect(client).toContain('encoder.encode(`: ziya-handoff ${token}\\n\\n`)');
    const header = /MUX_HANDOFF_HEADER = "([^"]+)"/.exec(muxPy)?.[1];
    expect(header).toBeTruthy();
    expect(client).toContain(`MUX_HANDOFF_HEADER = '${header}'`);
    expect(muxPy).toMatch(/handoff: Optional\[str\] = Field\(default=None, pattern=r"\^\[a-z0-9\]\{1,32\}\$"\)/);
    expect(client).toContain('...(handoff ? { handoff } : {}),');
    // The token the client mints fits the pattern the server accepts.
    expect(client).toContain('Math.random().toString(36).slice(2, 10) + (++nextHandoff).toString(36)');
  });
});

describe('a server-started turn keeps its reasoning blocks', () => {
  // The server saves the turn's text with thinking markers under an id of
  // its own, and that text replaces what the tab streamed.  The tab must key
  // its reasoning blocks by the same id or they stop resolving at the next
  // sync.
  const api = read('apis/chatApi.ts');

  it('sendPayload takes the id from the response it streams', () => {
    expect(api).toMatch(/let thinkingTurnId = newThinkingTurnId\(\);/);
    const adopt = slice(api, 'response.headers.get(SERVER_MESSAGE_ID_HEADER)', 'response.body.getReader()');
    expect(adopt).toMatch(
      /thinkingTurnId = serverThinkingTurnId\(response\.headers\.get\(THINKING_TURN_ID_HEADER\)\) \?\? thinkingTurnId;/);
  });

  it('the header name matches app/utils/server_turn.py', () => {
    const py = fs.readFileSync(path.resolve(SRC, '..', '..', 'app', 'utils', 'server_turn.py'), 'utf8');
    const name = /THINKING_TURN_ID_HEADER = "([^"]+)"/.exec(py)?.[1];
    expect(name).toBeTruthy();
    expect(read('utils/chatTurnReattach.ts')).toContain(`THINKING_TURN_ID_HEADER = '${name}'`);
    // The mux copies x-ziya- headers to the Response it builds.
    expect(name!.toLowerCase().startsWith('x-ziya-')).toBe(true);
  });

  it('an id is used only if a marker made from it would resolve', () => {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const { serverThinkingTurnId } = require('../../utils/chatTurnReattach');
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const { thinkingMarker, THINKING_MARKER_RE } = require('../../utils/thinkingBlocks');
    expect(serverThinkingTurnId('s0a1b2c3d4e5')).toBe('s0a1b2c3d4e5');
    expect(THINKING_MARKER_RE.exec(thinkingMarker('s0a1b2c3d4e5', 3))?.slice(1)).toEqual(['s0a1b2c3d4e5', '3']);
    for (const bad of [null, '', 'has-hyphen', 'UPPER', 'a b', 'a:1']) {
      expect(serverThinkingTurnId(bad)).toBeNull();
    }
  });
});

describe('the header name is the one the server sends', () => {
  it('matches app/utils/server_turn.py', () => {
    const py = fs.readFileSync(path.resolve(SRC, '..', '..', 'app', 'utils', 'server_turn.py'), 'utf8');
    const name = /SERVER_MESSAGE_ID_HEADER = "([^"]+)"/.exec(py)?.[1];
    expect(name).toBeTruthy();
    expect(read('utils/chatTurnReattach.ts')).toContain(`SERVER_MESSAGE_ID_HEADER = '${name}'`);
  });
});
