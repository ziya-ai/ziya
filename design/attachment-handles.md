# Attachment handles: attached documents as paths, not replayed text

Status: **slices 1–3 implemented** (2026-11-27). Slice 4 open.
Related: `design/tributary-fold.md` (same idea for tool hunts),
`design/auto-context-tiers.md` (handles for files on disk),
`app/utils/attachment_store.py`, `frontend/src/utils/messageBody.ts`,
`frontend/src/utils/attachmentStore.ts`.

## Problem

A document dropped on the composer existed only as text on the browser's copy
of the message (`documents[].text`). `getApiResponse` put that text back into
the history on every later turn, so an attachment cost its full size on every
turn for the life of the conversation, and the only lever was muting the
message. Nothing checked size at entry: a drop too large for the model was
sent inline and rejected by the provider. There was no path a tool could
read, so "let the model fetch what it needs" was not possible.

## Rule

Reference material stays available and stops occupying context once it is no
longer fresh. For an attachment that means a path plus a one-line handle.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> located: send (POST /api/attachments)
    located --> inline: at or under auto_add_token_limit
    located --> handle: over auto_add_token_limit
    inline --> handle: 4 human turns follow it
```

1. **Located at send.** The browser cannot say where a dropped file came from
   (the File API exposes a name, not a path), so the server finds a path:
   - **In place.** A file with the same name and the same bytes already in the
     project is referenced where it is. Nothing is copied.
   - **Copy.** Anything else (a file from outside the project, or text
     extracted from a PDF or Office document, which exists nowhere as a file)
     is written to `.ziya/attachments/<conversation_id>/<sha8>-<name>`.
     `.ziya/` is always readable by the tools, so no grant is involved.

   The message keeps `path`, `sha256` and `chars`.
2. **Entry tier.** The server compares the file's token estimate with the
   project's `contextManagement.auto_add_token_limit` (default 12,500; `<= 0`
   disables). Over it, the browser drops the text from the message and the
   model receives only the handle, on the first turn as well. This is the case
   that used to end in a context-size error.
3. **Grace.** An inline attachment is sent in full on its own turn and the next
   three. Once **four** human messages follow it in the replayed history it is
   sent as its handle. Muted messages are not in the replayed history and do
   not count.
4. **Handle.** One line, built only from the file name, path and character
   count, so its bytes never change after the switch and the prompt cache is
   invalidated once:

       **📎 big.log** is an attached file that is not in context:
       `docs/big.log` (1234567 chars). Read or search it with tools when it
       is needed.

If locating fails, the attachment behaves as before (inline, never a handle),
so a storage problem cannot lose a document.

## Decisions

- **Fixed grace, four turns** (user, 2026-11-27), not pressure-gated. The
  tributary fold uses two; attachments are what the following questions are
  usually about, so they stay longer.
- **Prefer the source location over a copy** (user, 2026-11-27). A local file
  generally stays where it is for as long as the conversation needs it, and a
  retained copy in the working directory is a cost. A referenced file can
  change or disappear later; the handle then points at the current file, or at
  nothing. That is accepted.
- **The in-place search is by name, then size, then hash**, over the project
  tree without `.git`, `.ziya`, `node_modules`, `__pycache__` and virtualenvs,
  and stops after 2 s. A file outside the project cannot be found: the server
  has only a name and the bytes.
- **The browser decides, per send.** History is assembled in the browser
  (`getApiResponse`), so the grace is counted there (`humansAfterEach`). The
  server only locates the file and reports the entry tier.
- **No summary.** The handle carries no description of the content; the model
  reads the file.

## Not done (slice 4)

- **Copies are never removed.** They should go when the conversation is
  deleted, and probably after an age limit.
- **Files outside the project are always copied.** Referencing them in place
  needs the path from the user: the Add Path dialog already takes one, and a
  desktop wrapper could pass it on drop.
- A turn the server starts itself (`server_turn.history_from_record`) reads
  `content` only and never saw attachments; it still does not.
- A conversation opened from another project (global scope): the path is
  relative to the project it was attached in.
- Attachments of messages sent before this change have no path and stay inline.
- No pin ("keep this one inline") and no badge on the chip showing its tier.
- The token bar prices `documents[].text`, so an attachment that entered as a
  handle counts as zero and one past its grace still counts in full.
- Scanned PDFs (page images) are unchanged; they travel as images.
- The 5 MB per-file limit on dropped text files is unchanged.
