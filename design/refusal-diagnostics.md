# Refusal diagnostics: a refusal that says what happened

Status: **server side built 2026-12-01** (record, executor, relay, server-started
turns; tests run). **Client side built and run in a mirror of the frontend; the
diffs are not applied and nothing has been run in a browser.**
Related: `app/utils/refusal_details.py`, `design/context-overflow-recovery.md`
(the same record-then-card shape), `frontend/src/utils/thinkingBlocks.ts`.

## What happened

2026-12-01, fable-5-2 on Bedrock, first request of a conversation (585,298 input
tokens, 583,193 of them a cache write). The first byte took 2 min 11 s; ten
seconds into the response, while the model was still reasoning, the stream ended
with `stop_reason: refusal`, `stop_details.category: cyber`.

The user saw a collapsed "Warning Details (Click to expand)" block holding one
sentence, ending "(Partial response preserved - 24 characters)", and a second
message with the same sentence as "[Response interrupted: …]".

| What was known at the refusal | What reached the user |
|---|---|
| Category and the provider's explanation | Yes, behind a click |
| It landed mid-response, during reasoning, 10 s in | No |
| 2 min 21 s since the request, tokens, what is billed | No |
| What the request held; what was new in it | No |
| The request id | Not captured |
| The reasoning that had streamed | Left as a marker in the second message; gone on reload |
| "24 characters of partial response" | Was the thinking marker |
| The error's type | Relayed as `unknown`, so the generic block was chosen |

A second defect was found on the way. A refusal that arrives **after answer text
has streamed** was not reported at all: the decider's text branch never read the
stop reason. A non-prefill model's turn ended as if complete; a prefill model was
sent a second request that continued the refused text; tool calls written before
the refusal were run.

## The record

`refusal_details.refusal_record(...)` is built by the executor at the refusal and
travels in the error chunk (`error` / `error_type` = `refusal`, `content` = the
record's plain `summary`, `refusal` = the record). `overflow_collect.relay_fields`
puts it in the error frame; `server.py` is unchanged.

| Field | From |
|---|---|
| `category`, `explanation` | `stop_details` |
| `meaning`, `note` | the provider's category table (`CATEGORY_INFO`) |
| `phase` | `before_output` / `reasoning` / `answer` / `tool_call`, from what the iteration streamed |
| `streamedSeconds`, `elapsedSeconds` | since the first content event; since the request was sent |
| `tokens`, `billing`, `billingText` | the iteration's usage; the provider's documented rule |
| `sent` | system, file-context and conversation characters, messages, tools |
| `newInRequest` | after a tool round: that round's results (exact). Otherwise the user's new message, or "first request" |
| `retry`, `retries` | why it was or was not retried; reduced requests actually sent |
| `model`, `provider`, `requestId` | executor; `provider.last_request_id` (Bedrock) |
| `actions` | by category: reword, different model, mute the turn, report; for `reasoning_extraction`, change the prompt |
| `headline`, `when`, `summary` | plain text for every reader without a card |

The classifier does not say which part of the request it acted on, and the record
does not guess. `newInRequest` states what changed since the last accepted
request, which is the one thing that can be said exactly.

## Behaviour

- **Nothing streamed** (no text, no tool call): as before. The ladder retries when
  the category is absent or `reasoning_extraction`; any other category ends the
  turn. Both exits now carry the record.
- **Output had started**: the turn ends with the record, whatever the category.
  Tool calls written before the stop are not run; the text is not continued.
- **Server-started turn**: `TurnAssembler` keeps the record and `ServerTurnWriter`
  saves it on the message when the turn produced nothing else. With partial text
  the text is kept and `turnError` carries the summary.
- **CLI, task runs**: unchanged code; they print `content`, which is now the summary.

## The card (client)

`Message.refusal` renders as `RefusalCard` in place of the message body.

1. Headline, category, and where it landed.
2. The path to the stop: Sent → Reasoning → Answer → Tool call → Stopped.
3. What the provider said (shown, not collapsed).
4. What the category covers, and that benign work can trigger it.
5. What was sent, and what was new in the request.
6. Reasoning before the stop: the blocks that streamed, read from the session's
   thinking map. They are never saved; after a reload the card says so.
7. What you can do. Controls: **Edit my message**, **Mute this turn**, **Copy
   details**. A different model is advice only.
8. Why it was not retried, the billing rule, tokens, model, request id.

What streamed before the stop is kept as its own message ahead of the card. It is
muted when it is the refused response's own partial answer (first request of the
turn); after tool rounds it is accepted work and stays unmuted. Thinking markers
alone are not a partial response.

## Decisions

- No automatic resubmission of a named category, on this or another model. The
  provider documents retrying on another model; whether Ziya offers that as one
  click is open.
- The reasoning trace is not persisted, as before.
- Billing is worded as the provider's documented rule, not as a statement about
  the invoice.

## Not done

- Nothing run in a browser. The client diffs were type-checked and tested in a
  copy of `frontend/src` under `/tmp`.
- Request id for the Anthropic-direct provider.
- A server-started turn with partial text gets no card.
- A turn watched live in a second window may show both the client's card and the
  server-saved error message. Not checked.
- "(Partial response preserved - N characters)" still counts thinking markers for
  errors other than refusals.

## Tests

- `tests/test_refusal_record.py`: the record; and that
  `frontend/src/utils/__tests__/refusalRecordFixture.json` is what the server builds.
- `tests/test_refusal_record_seam.py`: the real loop, the frame, a server-started
  turn, the Bedrock request id. Ten of twelve fail without the executor and
  Bedrock diffs.
- `frontend/src/utils/__tests__/refusalRecord.test.ts`,
  `components/__tests__/RefusalCard.test.tsx`, `apis/__tests__/chatApiRefusal.test.ts`.
