# Chat turn mux: background turns over one connection

Status: server and client built 2026-11-20. Stage 2 (handoff) built
2026-11-22. Stage 3 (the mux on a WebSocket, at the end of this document)
built 2026-12-18: server in the tree, client as diffs.

## Problem

The server speaks HTTP/1.1. A browser allows six connections per origin,
shared by every tab of a profile. Each turn a tab watches holds one for the
whole turn: the `POST /api/chat` response for a turn the tab sent, or
`GET /api/chat/turn/{id}/stream` for one it attached to. The attach poll in
`ChatTurnReattachWatcher` attaches to every running server-started turn the
tab knows, and `chat_spawn` starts up to 16.

With six streams open, every other request waits in the browser's queue.
Reported 2026-11-20 with about 16 turns running: `bulkSync timed out after
60000ms` (the timer starts when `fetch` is called, not when the request is
sent), and a handoff drawer that never finished loading, while the server
answered `curl` at once and its pools were idle.

## Design

Hybrid. The conversation on screen keeps a dedicated stream, so that
exchange is still one row in the network inspector with its own headers
and timing. Turns in other conversations are attached through one
long-lived response, the mux.

```
GET  /api/chat/turns/mux                   open; X-Ziya-Mux-Id names it
POST /api/chat/turns/mux/{mux_id}/attach   {attach_id, conversation_id}
POST /api/chat/turns/mux/{mux_id}/detach   {attach_id}
```

The stream is SSE. Each relay frame is wrapped unmodified:

```
data: {"a": "<attach_id>", "f": "<the frame as the relay sent it>"}
data: {"a": "<attach_id>", "end": true}
```

- The client chooses `attach_id` and registers its reader before sending
  the attach request, so no frame can arrive unrouted.
- The attach response carries the turn's headers (model attribution, the
  server-authored message id).
- Server side, each attach is an ordinary `chat_turn_relay.subscribe`. The
  relay is unchanged: the turn counts the mux as a subscriber for its
  disconnect grace timer and for `has_viewer`. Closing the mux removes all
  of its subscriptions, as closing that many dedicated streams would.
- The mux's queue is bounded (256 frames), so a long replay is pulled at
  the client's pace. Waiting frames are written as one chunk (up to 64).
- Client side, `attachViaMux()` returns a `Response` whose body is the
  turn's frames in the same bytes as the dedicated stream. `sendPayload`
  changes in one expression: a reattach with
  `isStreamingToCurrentConversation` false calls `attachViaMux` instead of
  `fetch`.
- The connection closes 5 s after its last turn detaches.

### Failure behaviour

| Event | Result |
|---|---|
| Server has no mux endpoint, or the open fails | dedicated stream; not retried for 60 s |
| Attach answers 404 (no turn) | that response is returned, as the dedicated endpoint's would be |
| Attach answers 410 / 409 | that turn takes a dedicated stream |
| Attach answers 429 (the mux holds `MAX_ATTACHES`) | a second mux is opened and the turn attached there; a dedicated stream only when that is refused too. Before 2026-12-01 every turn past the cap took a dedicated connection: a tree with more running children than one mux holds exhausted the browser's six connections per origin, and every other request (the handoff drawer's draft POST among them) queued in the browser with no timeout and no trace in the server log |
| Mux connection drops | every reader rejects with `TypeError`, as a dropped stream does |
| Reader cancelled or aborted | that turn is detached; the others continue |

### Debugging

- The viewed conversation: unchanged.
- A background turn: its attach is a `POST …/attach` row (request names the
  conversation, response headers are the turn's). Its frames are in the
  mux row's EventStream tab, filterable by attach id.
- `GET /api/chat/turn/{id}/stream` still replays any one turn.

A turn attached through the mux stays on it if its conversation is then
opened; it is not moved to a dedicated stream.

## Measurements (2026-11-20, 16 turns x 2,000 frames, loopback)

| | 16 dedicated streams | one mux |
|---|---|---|
| Live, end to end over HTTP | 1.15 s | 0.48 s |
| Replay of finished turns | 81 ms | 19 ms |
| Server CPU per frame, through the response | 20 us | 13 us |
| Response writes | 48,016 | 3,003 |
| Bytes | 4.05 MB | 5.68 MB |

The envelope costs 40% more bytes (JSON escaping) and saves the per-frame
write. A length-prefixed format would save the bytes but would not show in
the inspector's EventStream tab.

## Limits

- One mux per tab until it is full (64 attaches); then another. Tabs with
  background turns attached hold one connection per 64, plus one for a
  viewed turn. The budget is the browser's: six connections per origin
  across every tab of the profile, so three tabs each showing a running
  conversation already hold six.
- A handed-off stream stays on the mux when its conversation is opened
  again.
- A background turn (the handoff drawer's draft request) is not a relay
  turn and keeps its own connection.
- The six are per origin, and `localhost` and `127.0.0.1` are different
  origins for the same server. A second-origin "lane" for the conversation
  that has priority (`priorityLane.ts`, decided 2026-12-11) was never built
  and was dropped 2026-12-20: with stage 3 a tab's streams hold none of
  the six, so there is no queue for it to pass.

## Stage 2: handing a dedicated stream off (built 2026-11-22)

A turn the tab sends streams on its `POST /api/chat` response, and a turn
attached while on screen on its own `/stream`. Both kept that connection
after the user moved to another conversation, so six of them starved the
browser as before. Seen with stage 1 deployed on a host with many running
threads: `listChats`, `getChat` and `bulkSync` timeouts and a static chunk
that would not load, while the server answered `curl` at once.

```mermaid
sequenceDiagram
  participant B as Browser (wrapped stream)
  participant D as Dedicated response
  participant M as Mux
  participant R as Relay
  Note over B: conversation leaves the screen
  B->>M: attach {conversation, handoff: token}
  M->>R: subscribe(handoff=token)
  Note over R: one lock hold: marker into D's queue, mux subscribed, no replay
  R-->>D: frames ..., ": ziya-handoff token", frames
  R-->>M: frames from the marker on
  B->>B: pass D up to the marker, then switch to the mux body
  B-xD: cancel (connection released)
```

- **Server:** `chat_turn_relay.subscribe(handoff=token)` registers a
  live-only subscriber and puts `: ziya-handoff <token>` into every queue
  already subscribed, under the lock that also serialises publishing. The
  old stream up to the marker plus the new one from there is every frame
  once. The marker is a comment frame, is not recorded, and is ignored by
  any reader not waiting for it. The mux open response carries
  `X-Ziya-Mux-Handoff: 1`; a client never hands off to a server without
  it, since that server would replay the turn.
- **Browser:** `sendPayload` passes its response through
  `trackDedicatedStream()`, which returns a Response with the same status,
  headers and bytes. `setViewedConversation()` (called from
  `ChatTurnReattachWatcher`) hands off every tracked stream whose
  conversation is not on screen. `sendPayload` reads one uninterrupted
  body and is otherwise unchanged; Stop works as before (cancelling the
  body cancels whichever source is live).

| Event | Result |
|---|---|
| Attach refused, mux unavailable, or server without handoff | stream stays dedicated; bytes held back are released at once |
| Marker not seen within 15 s | handoff given up, mux attach dropped, stream stays dedicated |
| Turn ends before the marker | body ends normally; mux attach dropped |
| Reader cancelled or aborted mid-handoff | old stream and mux attach both cancelled |

Measured (16 live turns x 2,000 frames, loopback): wrapped and never
moved 1.11 s against 1.12 s unwrapped; wrapped and moved 0.48 s; old
connections released 28 ms after the view changed.

## Stage 3: the mux on a WebSocket (2026-12-18)

Stages 1 and 2 made streams cheap per tab, not per browser. The mux state
is per tab, so each tab held one SSE mux (one of the six) and, for a
running conversation on screen, one dedicated stream (another). Three such
tabs held all six for as long as their turns ran. Reported with many
long-running turns: the page never loaded from `localhost` and loaded from
`127.0.0.1`, which is a separate pool, while the server answered `curl`.

A browser does not count a WebSocket against the six HTTP connections.

```
WS /ws/chat/turns/mux
  server -> client   text messages: whole frames of the SSE mux stream,
                     unchanged, plus  data: {"re": attach_id, "status", "headers"}
  client -> server   {"op": "attach", attach_id, conversation_id, handoff?}
                     {"op": "detach", attach_id}
```

- Same `_Mux`, same pumps, same relay subscriptions as the SSE mux; only
  the carrier differs. Both count toward `MAX_MUXES`.
- Attach and detach travel on the socket, so they cannot queue behind a
  full HTTP pool. Ops are handled one at a time in the order sent, so a
  detach sent after an attach always finds its pump.
- The attach answer carries the status and turn headers of the HTTP attach
  (404, 409, 429, 422). The client turns it into a `Response`, so
  `attachOn` and everything above it are unchanged.
- The origin check is `is_websocket_origin_allowed`, before `accept`.
- With a socket the conversation on screen uses the mux too
  (`muxCarriesViewedTurn()`): a reattach attaches through it, and a turn
  the tab sends is handed off (stage 2) as soon as its response starts. A
  tab then holds no long-lived HTTP connection. The viewed turn no longer
  has its own row in the network inspector; its frames are in the socket's
  message list.
- Write order (2026-12-21). Sharing the socket, the viewed turn queued
  first-come behind every other attached turn's replay, its attach answer
  too: up to minutes on a loaded server. Each attach has its own bounded
  lane (`LANE_FRAMES`). The writer sends attach answers, then the lanes of
  the conversation the `view` op names, then the other lanes round robin.
  Order within one attach is unchanged.

| Event | Result |
|---|---|
| No `WebSocket`, the socket is refused, or it has not opened in 5 s | the SSE mux, exactly as stages 1 and 2; the socket is not tried again for 60 s |
| Socket drops | every reader, and every unanswered attach, rejects with `TypeError`, as a dropped stream does; the next attach opens a new socket |
| Attach answers 429 | a second socket |
| On the SSE mux | the conversation on screen keeps its dedicated stream |

Not chosen: HTTP/2 (needs TLS in the browser, so a certificate each user
would have to trust, and a server other than uvicorn); a SharedWorker
owning one SSE mux for all tabs (still one of the six, and one more per
tab for the viewed turn).

Limits: after a socket fails to open, a tab stays on its SSE mux until
that mux closes, even once the 60 s have passed. Short requests still
share six connections; nothing here multiplexes them.

Tests: `tests/test_chat_turn_mux_ws.py`,
`frontend/src/utils/__tests__/chatTurnMuxWs.test.ts`.
