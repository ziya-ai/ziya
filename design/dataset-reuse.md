# Dataset reuse: job outputs, search, a write path for spawned processes, keyed datasets

Status: **pass 9, 2026-12-12**, reworked against five adversarial reviews of pass 8 (section 22) and the
usability addendum (section 23). Built: the coverage rules (`app/utils/dataset_covers.py`); the direct part of
slices A to D (project key and catalogue; by-reference datasets, job-output registration and the exit hint;
keyed datasets, search, `analyze` over both, ledger support; the HTTP handler, the job-bound token and the
reference client), with their tests; and the `ASOF LEFT JOIN` sentence of section 13. The owner applied the
wiring of slices B to D on 2026-12-12 and chose one reader for every file (decision 2, built). Slice A's tool and
route changes and the tool fields of section 12 are tested diffs awaiting the owner (section 20, "Applied and
extended"). Requirements: `design/dataset-store-request-v3.md` (its items are v3-C1 to
v3-C7 here; its tests T1 to T12); the reply it asks for is `design/dataset-store-reply-v3.md`. This document replaces
`design/data-reuse-spec.md` for everything that was not built in slice 1. Evidence: round-1 reports
`.ziya/data-reuse/round1-*.md`, cited [designs], [usage], [priorart], [client], [feasibility]; round-2 reviews
`.ziya/data-reuse/round2/*.md`, cited [correctness], [usability], [integration], [generality], [requirements].

## 1. The problem and the shape of the answer

In data work the model does not pull rows through tools. It writes a script, runs it with `job_start` or the shell
tool, and the script writes files. Those files reach the dataset store only if the model later registers them by
hand, with no record of what they cover, so the next conversation fetches the same rows again.

```mermaid
flowchart LR
  S["Script Ziya spawned"] -->|"writes files it declared in outputs"| R["By-reference dataset"]
  S -->|"HTTP: append with a cover"| K["Keyed dataset"]
  R --> C[("Catalogue")]
  K --> C
  C -->|"dataset_search before fetching"| N["A later conversation"]
  R --> A["analyze"]
  K --> A
```

Four things make this work, and each is useful without the ones after it:

1. A job's declared tabular outputs become datasets when the job exits, with no script change.
2. The dataset list is indexed, scoped to the project, filtered and paged; one search call answers "is what I am
   about to fetch already here, and which part is not".
3. A spawned process can register files and append to datasets over local HTTP, as it can already write ledger
   claims.
4. A dataset can be keyed: it grows by appends, replaces rows by key, records what each append covered, and
   answers what is missing for a window and a list of entities.

Not part of this: a tool that queries external sources, slicing or retrying queries, a query cache, settle horizons,
or anything that knows a particular data source or skill. Ziya's only "connector" is a script it spawned.

## 2. Terms

| Term | Meaning |
|---|---|
| Spawned process | A process started by the shell tool or by `job_start`, from a conversation or from a Task Card block. |
| Copy dataset | Today's kind. Rows are copied into `~/.ziya/datasets/<id>/`. At most 1,000,000 rows. Unchanged. |
| By-reference dataset | New. The record points at a file where it lies. No copy, no row limit. |
| Keyed dataset | New. Has a project-unique `name` and a `key` (list of columns). Grows by appends. Ziya owns its files. |
| Entity | Whatever the rows are per: a device, a host, a customer. One column, compared as text. |
| Cover | A writer's statement that it asked its source for everything in `[t0, t1)` for a list of entities, or for `"all"`. Declared, never inferred from rows. |
| Coverage | What a dataset's covers add up to. |
| Provisional | A cover whose window may still change at the source. It counts as missing, so it is fetched again. |
| Partition | The file a keyed row lives in: one per UTC day, month or year of `time_col`, or one for the whole dataset. |

## 3. Decisions, with the evidence for each

| # | Decision | Why |
|---|---|---|
| 1 | Three storage kinds: copy (unchanged), by-reference, keyed. They share the `ds_` id space. | A file dataset today is a pandas copy capped at 1,000,000 rows. Copying 10 M rows took 28.8 s and 8.3 GB; reading them in place 0.27 s and 89 MB; the copy did not finish at 50 M [feasibility 4]. |
| 2 | One reader. A file DuckDB reads (CSV, TSV, JSONL, a JSON array, Parquet) is read where it lies from every entry point: `dataset_register`, `analyze` by path, job outputs, HTTP. Every copy (inline rows, CSV text, a workbook sheet, a JSON document, an `analyze` result) is written to Parquet by DuckDB with the same reader rules. Pass 9 kept today's reader for path inputs and left the switch to the owner; the owner chose it on 2026-12-12, as a breaking change. | The copy route changed values: floats went through JSON at 10 decimal places (`1.5e-11` became `0.0`; 167 real CSV columns differed), 19-digit ids became floats, `007` became 7, microseconds were dropped, and every `analyze` result took that route [integration F3]. One file was ingested 1,377 times [usage 21]. In place, 35 of 127 real files see a column of another type family and 70 of 110 replayed expressions fail with a binder error [integration F2]; that error now lists each input's column types. The five silent differences are addressed by the reader rules of section 4 (four of five) and a sentence in the `analyze` description (text compared with a number). |
| 3 | A by-reference dataset is identified by (project, real path). Registering the same path again updates the one record and replaces its covers. | 119 of 559 declared output paths were declared by more than one job; one file was ingested 1,377 times [usage 8, 21]. Covers merged across registrations reported a window as covered that a later job had overwritten [correctness 4]. |
| 4 | Datasets are scoped to a project by one key: `sha256(canonical path of the root)[:16]`, where the root is the Task Card's root inside a card and the workspace otherwise, and "canonical" resolves symlinks, the on-disk letter case and Unicode form. | The store holds 16,198 datasets from 9 projects. Inside a card with `scope.cwd`, tools and the scope token disagree about the project today [designs 4, integration F1]. `MyProj` and `myproj` are one directory and two keys under `realpath` on macOS [generality M2]. |
| 5 | A SQLite catalogue indexes the per-dataset records. It is derived and rebuilt from them; `meta.json` stays the record. | Listing reads every `meta.json` today: 5 to 13 s and 10.7 MB. The same filters over SQLite: 0.25 to 11 ms at 16,000 datasets; correct under 8 concurrent writers; a DuckDB file cannot be opened by a second process [feasibility 3]. |
| 6 | Everything recorded when a job exits is taken from the job's own record, by the thread that reaps it. Nobody has to wait on the job, and the request context of a waiter is never needed. | 264 of 5,224 exited jobs have no exit record, 217 of them from Task Card runs [usage 9]. A record written from a context-free thread went to the wrong ledger and project inside a card with `scope.cwd`, and its id could not be cited [integration F1]. |
| 7 | A cover states what was asked of the source in one request. A write with a cover replaces the stored rows inside the cover with the batch's rows. | Upsert alone never removes a row that vanished at the source; partition replace deletes entities the write never fetched; only replace-within-a-declared-region gives the right store in all cases tried [priorart 1]. With every write carrying a cover, 137,678 random writes and 84,120 enumerated sequences kept the invariant "what coverage calls covered equals what the last final fetch read" [correctness]. |
| 8 | The removal that decision 7 implies is guarded: a cover that would empty a stored (entity, partition) for which the batch has no row is refused unless the write names that place in `remove_absent`, which has the shape of a cover (`{t0, t1, entities}` or a list). `remove_absent: true` is refused, and so is a `remove_absent` place the batch has rows for. | A cover wider than the fetch deleted 192 held rows and then reported them covered; `"all"` on a one-entity batch removed 1,176 rows of 49 other entities [usability F1, generality H1]. Given the refusal, 8 of 8 model answers narrowed the cover and none took the override. As a flag (until 2026-12-15) the override was set out of habit: one model sent `remove_absent: true` on every append (4 of 4 scripts), and one script that covered every entity of a day while fetching some of them had its held rows deleted [round 3 usability, section 24]. |
| 9 | Rows outside the write's covers (all rows, when there is no cover) are stored by key and are not covered. They are refused only where they would add or change a row inside a final cover. | 25 % of 302 real fetch scripts use an inclusive end, so refusing rows outside the cover would lose their batches [requirements M13]. A cover-less write that changed rows under a final cover broke the invariant in 34,614 of 282,564 enumerated sequences; refusing just those rows brings it to 0 [correctness 1]. |
| 10 | The latest write over a region decides whether it is final or provisional. `provisional` left out means final, except for a window that ends after the server's clock; `provisional: false` said outright is honoured. | A slow provisional fetch that lands after a final one overwrites final rows (pass-7 D-56). A window that has not ended cannot be complete, which is the one fact about lateness a store can know [priorart 4]; forecasts and schedules are final in the future [generality M1]. |
| 11 | A cover's shape follows the dataset's columns: a window only if there is a `time_col`, entities only if there is an `entity_col`. With neither, the cover is the snapshot cover and replaces everything. | Left unspecified, a windowed cover on a dataset with no time column either deleted other windows' rows or left vanished rows for ever [correctness 8, generality H2]. Offered a cover without a window, 7 of 7 models used it for a full snapshot [usability F8]. |
| 12 | Cover times are ISO 8601 with `Z` or an offset; a date alone is midnight UTC; a date-time with no zone is refused. Windows are half-open. Row timestamps with no zone are UTC. Every DuckDB connection the store opens sets `TimeZone='UTC'`. | A zone-less local time read as UTC is off by hours with no error (pass-7 D-20). In the host's zone a zoned batch equal to stored UTC rows was judged entirely new [feasibility 7]. Naive timestamps in Parquet are what pandas writes for UTC, so refusing them would refuse most batches. |
| 13 | A keyed dataset is Parquet, one file per partition, written under a new name at each commit; one `meta.json` rename commits rows, file list and coverage together. Partition is `utc_day` (default), `utc_month`, `utc_year` or `none`. | Rewriting the touched day costs 0.15 to 0.5 s at 50 M rows; a three-day batch into 50 M rows 1.17 s and 622 MB [feasibility 1, addendum]. A delta layout made `count(*)` 300 times slower. Thirty years of daily closes in day files are 10,957 files and a full scan about 10,000 times slower than one file [generality M4]. |
| 14 | Stored types are few and never widen: integers are `BIGINT`, times are `TIMESTAMP` (microseconds, UTC) or `DATE`, `entity_col` is text. A batch whose columns differ is HTTP 409, with the cast to use. | `BIGINT` then `DOUBLE` read back 0.5 as 0 [feasibility 7]; an integer above 2^53 widened to `DOUBLE` reads back changed; pandas writes nanoseconds and DuckDB 1.4.0 cannot cast a zoned time to them [correctness 3, 9, addendum]. v3-C4 asks for "409, not a silent widening". |
| 15 | The interface for spawned processes is `$ZIYA_DATASET_URL` = `http://127.0.0.1:<port>/api/datasets/v1`, the ledger's header and token, absolute paths, a token bound to its job and valid as long as the job runs, and one set of field names shared with the tools. | A relative path registered the wrong file silently; 54.5 % of jobs run outside the project root [client 1, usage 14]. A job token lasts 4 h and a job up to 24 h [client 2]. Twenty model answers put the tool's flat arguments into the HTTP body where pass 8 wanted them nested [usability F4]. |
| 16 | Refusals name the fix. Three mistakes are refused, not described: a cover that would remove unfetched rows (8), a second dataset beside one that already holds part of the request (`similar_dataset`), a definition that cannot work (`entity_col` outside the key). | Descriptions fixed all errors of the larger models and about half of the small tier's; a refusal that names the fix was followed in 28 of 28 answers on every tier [usability]. |
| 17 | The names are the request's, except where Ziya already has a convention (section 18). | The request's names and the prior-art names gave the same error rate on three models: 0.7 / 0.7 %, 2.2 / 2.3 %, 13.9 / 14.7 % [usability]. |
| 18 | The job-exit hint walks `.ziya/` too, and skips only Ziya's own state directories by name. | Models write their work under `.ziya/`. Skipping hidden directories leaves the hint for 6 of 5,224 jobs; skipping only Ziya's state leaves it for 648 [usage 10]. |

## 4. Storage kinds

| | Copy | By-reference | Keyed |
|---|---|---|---|
| Made by | `dataset_register` of records, CSV text, a workbook sheet or a JSON document that is not an array (or a member of one); `analyze` results | `dataset_register` or `analyze` of a Parquet, CSV, TSV, JSONL or JSON-array file, whatever its size; job outputs; `register` over HTTP | `dataset_append` / `append`; `register` (or `dataset_register`) with a `key` |
| Data lives | `~/.ziya/datasets/<id>/data.parquet` | Where the writer put it | `~/.ziya/datasets/<id>/parts/` |
| Read by | DuckDB, then written by DuckDB (pandas only reads a workbook); the JSON-lines route is the fallback without DuckDB | DuckDB, in place | DuckDB |
| Row limit | 1,000,000 | None | None |
| Identity | A new id per registration | (project, real path) | (project, name) |
| If the source file changes | Unaffected (a snapshot) | Refreshed on next use; `version` rises, covers are dropped; `state` is `ok`, `changed` or `missing` | Not applicable |

Rules for by-reference datasets:

- **Identity.** `~/.ziya/datasets/refs/<project_key>/<sha256(real path)[:32]>` is created exclusively and holds the
  dataset id, so two processes registering one path get one record, and the rule survives a deleted catalogue. Ids
  stay random. The record keeps the conversation that last registered it and, up to 20, the others that did.
- **Facts.** Real path, size, `mtime_ns`, SHA-256, format, columns and types, row count. A Parquet footer gives
  schema and row count in milliseconds. A text file is scanned in full once (`sample_size=-1`), and the types found
  are stored and passed to every later read, so a value late in the file cannot change the type or fail a query
  [integration F2]. JSONL is read with `map_inference_threshold=-1`.
- **Text files DuckDB refuses.** 66 of 673 real CSV files have mixed line endings (an LF comment line, then CRLF
  rows) and fail a strict read [integration, addendum]. Registration retries once with `strict_mode=false` and
  `comment='#'`, and keeps that read only if the header it found is the file's first line that is not a comment,
  split on the delimiter it found; it records that it did and says so in the result. A file that still cannot be
  read is not registered; there is no fallback to a pandas copy, which read 66 of those 72 files with the comment as
  the header.
- **Null strings** in CSV and TSV are the list the pandas reader used (`dataset_store.CSV_NA_VALUES`: the empty
  field, `N/A`, `NULL`, `None`, `nan` and the rest, not the bare `NA`), so a column with missing values written as
  `None` stays numeric and `IS NULL` counts them. Pass 9 left DuckDB's default (the empty field only), which made
  such a column text [integration F2].
- **Types a query sees** (`dataset_io.inspect_file`): DuckDB's detection over the whole file, with two rules on
  top. A JSON column is `JSON` only when every value is an object or array; one that holds any plain value (a number
  in one row, a string or an object in another) is text: as `JSON` the value kept its quotes and `LIKE '2026-1%'`
  matched 0 rows where it matched 1,129 (reader validation 2026-12-15 found 29 such columns that also held objects,
  in 4 of 128 real files; `.ziya/reader-validation-1215/`). A timestamp with a zone, in any
  format, is a UTC `TIMESTAMP`: CSV and Parquet gave `TIMESTAMP WITH TIME ZONE` and JSONL `TIMESTAMP`, which the
  join macros treat as two type families, and a JSON column read back as `TIMESTAMP` dropped its offset. A date is
  `DATE`, an epoch number stays a number, a column with no value is `VARCHAR`.
- **Statistics.** Registration scans once for the row count and, per column, NULL count, minimum, maximum,
  approximate distinct count and mean, plus up to six sample values of a low-cardinality column and the first five
  rows, so a describe of a file read in place says what a copy's describe says.
- **Use** checks `stat`. A changed size or `mtime_ns` re-reads the facts and re-hashes. `ledger_verify` always
  re-hashes; the hash is the authority.
- **Reads** go through one function that resolves the path again and requires the recorded real path and a regular
  file (section 16). A missing file is an error that names the path; the record stays, marked `missing`.
- **Describe, preview, rows endpoint** read with `LIMIT/OFFSET`; nothing loads the file into pandas (a 20-row
  preview of 10 M rows takes 2.3 s and 3.2 GB today, 0.1 s with `LIMIT` [feasibility 4]). A chart over a
  by-reference dataset is a view of the file as it is now.
- Dropping a by-reference dataset removes the record only, never the file.

`meta.json` fields every kind keeps, so an older Ziya sharing the store lists new records and fails cleanly on
reading them: `id`, `name`, `created_at`, `source.kind`, `project_root`, `conversation_id`, `row_count`,
`columns: [{name, …}]`, `storage` (`jsonl`, `parquet`, `ref` or `keyed`) [integration F5].

## 5. Project scope and names

- `project_key(root)` is the one function for datasets and entity sets (`app/utils/entity_sets.py`). The canonical
  path comes from the file system (`F_GETPATH` on macOS, `realpath` elsewhere) and is normalised to NFC. Tools pass
  `ledger_root(workspace)`; the HTTP routes pass the token's project; a job's record stores the root and key it was
  started under. Records written before this get their key from the `project_root` they hold.
- Moving a checkout changes its key. By-reference records point at absolute paths and would dangle anyway; keyed
  datasets stay in the store under the old key. Re-attaching them is not built (section 21).
- A keyed dataset's `name` matches `[a-z][a-z0-9_]{0,63}` (the entity-set rule), is unique in the project, and must
  be usable bare after `FROM`: at creation it is tried in DuckDB and in the guard's parser, which refuses `order`,
  `group`, `table`, `all`, `end`, `window`, `values`, `at`, `limit` and the like [integration F8]. A name shaped
  like a dataset id (`ds_` and 16 hex digits) or a Windows device name is refused.
- The name is claimed by creating `~/.ziya/datasets/names/<project_key>/<name>` exclusively; the file holds the
  dataset id. Two lanes creating the same dataset cannot both succeed. A claim whose dataset directory has no
  `meta.json` after 60 s (its creator died) can be taken over.
- Creating a keyed dataset that already exists with the same definition returns it with `created: false`; a
  different definition is 409 `definition_differs`. (v3 makes the first case an error. Most scripts come from Task
  Card lanes and child conversations, and the second lane would fail for doing what the first did [designs D-8].)
- Creating a keyed dataset when another in the project has the same key and columns and its coverage overlaps the
  cover sent is 409 `similar_dataset`, naming it, unless the write says `new_dataset: true`. "Same" is the same
  key, `time_col`, `entity_col` and set of column names. "Overlaps" is in time only: the other dataset holds
  (final, provisional, or as stored rows) any part of the write's windows, for any entity; with no cover, the
  batch's time range; with no time column, always. **Entities are not compared**: a table that holds the same
  window for other entities is where these entities' rows belong, so disjoint entity lists are still
  `similar_dataset` [usability addendum 8].

## 6. Catalogue

`~/.ziya/datasets/.catalog/catalog.v1.sqlite` (`app/utils/dataset_catalog.py`), WAL mode, `busy_timeout` 5 s. The
schema version is in the file name, so two Ziya versions sharing a store each keep their own and neither rebuilds
the other's [integration F5]. It sits in a directory of its own because its WAL files would otherwise change the
store root's modification time, which the reconcile below watches.

- Tables: `datasets` (id, project_key, name, label, kind, storage, keyed, conversation_id, run_id, created_at,
  updated_at, row_count, n_columns, columns_head, path, key, time_col, entity_col, state, meta_mtime_ns, meta_size)
  and `dataset_columns` (id, column name lower-cased).
- Every `meta.json` write and every drop updates its row. Independently, a listing reconciles: a `scandir` of the
  store and a `stat` of each `meta.json`, re-indexing records whose size or `mtime_ns` differ and removing rows
  whose directory is gone. The pass is skipped when the last one is under 5 s old and no dataset directory was
  added or removed since, so a directory written by an older Ziya or another process is seen at the next listing,
  and a record rewritten in place within 5 s.
- A missing or damaged file is rebuilt. Nothing is lost by deleting it.
- Measured on a copy of this machine's 16,223 records (294 MB of `meta.json`, load average above 20): build
  12.5 s; a pass that finds nothing changed 0.6 s; a filtered page 4 to 22 ms and at most 18.5 KB. The listing
  `dataset_store.list_datasets` keeps its signature and its answers (equal to a full scan on all 16,223 records)
  and, for one conversation, reads only that conversation's records: 7.3 s before, 0.5 s after.
- Coverage is not in the catalogue. It is read from the dataset's own coverage file for the few candidates a search
  has already narrowed to.
- Listing never waits for anything else. Jobs whose exit was not recorded are reconciled by a background worker
  (section 9), not by the listing that happens to come next: the busiest project here has 10.35 GB of unhashed
  outputs [integration F9].
- `design/asset-substrate.md` plans one catalogue for all assets. This file is that catalogue's dataset table in
  everything but location; being derived, it can move without migration.

## 7. Covers

Implemented and tested in `app/utils/dataset_covers.py` (76 tests; fifteen deliberate rule-breaks are each caught).

```json
{"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e1", "e2"], "provisional": false}
```

- **The cover is what you asked the source for in this request, not what came back and not everything the dataset
  now holds.** One request to the source is one cover. A write may carry a list of covers, one per request, with
  one file holding all their rows.
- `t0`, `t1`: decision 12. `entities`: a list of ids (also the ones that returned nothing), `"@name"` for a saved
  entity set (resolved when written; the reply names the version), or `"all"` only if the fetch had no entity
  filter: it declares the window complete for every entity there is.
- Shape by dataset (decision 11):

| Dataset declares | A cover is | It replaces |
|---|---|---|
| `time_col` and `entity_col` | `{t0, t1, entities}` | Rows of those entities in the window |
| `entity_col` only | `{entities}` | All rows of those entities |
| `time_col` only | `{t0, t1}` | All rows in the window |
| Neither | `{}` or `{"entities": "all"}` | Everything (a snapshot) |

- Limits: 10,000 ids in one cover, 100 covers in one write, 200,000 distinct ids and 500,000 distinct windows
  across a dataset's coverage. Over a limit the write is refused before anything changes, with what to do.

```mermaid
stateDiagram-v2
  direction LR
  [*] --> Missing
  Missing --> Provisional: provisional cover
  Missing --> Final: final cover
  Provisional --> Final: final cover
  Final --> Provisional: provisional cover
  Provisional --> Provisional: provisional cover
  Final --> Final: final cover
```

Each (entity, instant) is in one of these states; `missing` reports Missing and Provisional. An `"all"` cover sets
the state for every entity, named before or not, and replaces what was said per entity for that window. A later cover
for named entities overrides the `"all"` cover for them only.

**Replies** group windows under each entity list, so a reply's size follows ids plus windows, not their product:

```json
{"missing": [{"entities": ["e1", "e2"], "windows": [["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]]},
             {"entities": ["e3"], "windows": [["2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z"]]}],
 "covered": [...], "provisional": [...], "covered_fraction": 0.333333}
```

(v3 has one `{t0, t1, entities}` item per window. For 10,000 entities covered on alternate days of a year that is
366 items repeating the id list, 40 MB; grouped it is one list and 183 windows [correctness 6].) A reply holds at
most 200 groups, 20,000 ids and 2,000 windows per group and says `truncated` when cut. `covered_fraction` is rounded
down, so it is 1 only when nothing is missing.

**Stored** per keyed dataset: `coverage.<n>.json`, the merged state for commit `n`, named in `meta.json`. Entities
that share the same windows are stored once: 1,000 entities over three adjacent days are one group of one window
(under 12 KB). `commits.jsonl` is an advisory log, one line per commit written after it: time, who (conversation,
run, job), row counts and each cover with its entity count and, up to 64, its ids. It is not read to answer
anything, so a crash between the commit and the log line costs one log line and nothing else. (Pass 8 kept every
cover as declared for replay: 130 KB per cover at 10,000 ids, and a replay that could not tell a failed commit's
line from the next commit's [requirements M6, correctness 10].)

A by-reference dataset may carry covers (from a sidecar or `register`). They make the file findable by window and
entity; nothing is enforced against its rows, and they are replaced with each registration.

## 8. Writing to a keyed dataset

One operation serves the tool and the HTTP call: `append(name, batch?, cover?, …)`. The batch is a file path or
records. A batch with no rows, whatever its shape (zero bytes, a header only, `[]`, a Parquet file with no rows), is
the same as no batch: with a cover it records a fetch that returned nothing.

```mermaid
flowchart LR
  L["Take the dataset lock"] --> A["Read the batch"]
  A --> B{"Columns, rows, covers and guards pass?"}
  B -->|no| X["Refuse with a code that names the fix; nothing changed"]
  B -->|yes| D["Per touched partition: stored rows outside every cover whose key is not in the batch, plus the batch"]
  D --> E{"Rows or coverage changed?"}
  E -->|no| U["Reply changed: false"]
  E -->|yes| W["Write new partition files and the coverage file"]
  W --> M["Rename meta.json: the commit"]
```

The lock is taken before any check, so two first batches with different types cannot both pass [correctness 12].

**Definition** (given at creation, fixed afterwards; sending an equal one again is accepted):

| Field | Rule |
|---|---|
| `key` | Required. 1 to 16 columns that identify a row. No `FLOAT` or `DOUBLE` column. |
| `time_col` | Optional. A `TIMESTAMP`, `TIMESTAMPTZ` or `DATE` column. An integer column is refused with the conversion to use. |
| `entity_col` | Optional. Must be one of the key columns; the refusal gives the key to send. Stored as text. |
| `partition` | `utc_day` when `time_col` is in the key (the default), or `utc_month`, `utc_year`. `none` when it is not, or when asked: one file, rewritten by each append. |
| `label`, `description`, `producer` | Text up to 200 and 2,000 characters; an object up to 16 KB. Stored and returned as data, never interpreted. |

`time_col` need not be in the key: `key = ["ticket_id"]` with `time_col = "updated_at"` is an unpartitioned table in
which a ticket that changes moves in time, by key. (Pass 8 required `time_col` in the key; 10 small-tier answers
declared a natural key and were wrong for it [usability F9, requirements M1].) `entity_col` must be in the key
because a fetch for one entity must never replace another entity's row [correctness 7].

**Reading the batch.** Parquet as it is. CSV, TSV and JSONL: types detected over the whole file; `time_col` read as
a zoned time and stored under UTC, so `05:00+02:00` is stored as 03:00 (read "with the stored types" it was stored
as 05:00 [correctness 2]); `entity_col` and text columns forced to text, so `007` stays `007`. A pandas index column
(`__index_level_0__`) is dropped.

**Column rules.** The first batch with rows fixes the columns; a column's type is fixed at its first non-NULL value.

| Stored | Incoming | Result |
|---|---|---|
| Same name, same type | | Accepted |
| `BIGINT` | An integer of any width (unsigned if every value fits) | Accepted |
| `TIMESTAMP` | A timestamp of any unit, with or without zone | Accepted, stored in microseconds UTC; a value with non-zero nanoseconds, infinite or outside years 0001 to 9999 is refused (`bad_time_value`) |
| `DATE` | `DATE` | Accepted |
| `DOUBLE` | `FLOAT`, `DECIMAL`, or an integer whose every value is within ±2^53 | Accepted |
| `DECIMAL(38, s)` | A `DECIMAL` with scale at most `s` | Accepted |
| Any | A column with no non-NULL value in this batch | Accepted; takes the stored type |
| No non-NULL value stored yet | Any type | Accepted; fixes the type |
| `BIGINT` | `DOUBLE` | 409 `columns_differ`, with the cast to use. The stored type never changes. |
| Anything else that differs, or a missing column | | 409 `columns_differ`, listing each difference |
| | An extra column | 409 `columns_differ`, unless the write says `add_columns: true`; then the column is added and is NULL in older rows |

**Row rules**, each a refusal with a code and up to five example rows: NULL in a key column, in `time_col` or in
`entity_col` (`null_key`); a key that occurs twice in the batch (`duplicate_key`; local times repeat at the end of
daylight saving, and the message says so when the time has no zone).

**Guards** (decisions 8 and 9, 16):

| Code | Refused when | The message says |
|---|---|---|
| `cover_would_remove` | A cover holds an (entity, partition) with stored rows and no row in the batch | Narrow the cover to what this request fetched, one cover per request; or, if the source really returned nothing there, repeat with `remove_absent` set to those places. Lists up to five such cells, and carries the `remove_absent` value that names all of them (up to 1,000 cells). |
| `bad_remove_absent` | `remove_absent` is `true`, is not shaped as a cover, or names a place the batch has rows for | `remove_absent` takes the places the source returned nothing for, in the cover's shape; leave out every place the batch has rows for. |
| `conflicts_with_cover` | A row outside every cover of this write would add or change a row where coverage is final | Send a cover for what you fetched, so the window is replaced as a whole. |
| `similar_dataset` | The write would create a dataset beside one with the same key and columns that holds part of the same window, whatever its entities (section 5) | Append to that one (it is named), or repeat with `new_dataset: true`. |

**Reply:** `id`, `name`, `created`, `changed`, `rows_in`, `rows_added`, `rows_replaced` (key existed, values
differ), `rows_unchanged` (key existed, values equal), `rows_removed` (stored inside a cover, absent from the
batch), `rows_outside_cover` (stored by key, not covered), `row_count`, and the covers as stored, including whether
one was made provisional and why. `rows_in = rows_added + rows_replaced + rows_unchanged` in every write. T4's "the
same file again" gives `rows_added = 0`, `rows_replaced = 0`, `rows_unchanged = rows_in`, `changed: false`.

**Commit and concurrency.** Writers hold an exclusive lock on `<dataset>/.lock` (`file_locking.lock_exclusive`).
Partition files are written as `parts/<partition>.<n>.parquet` for commit `n`; `meta.json` lists the current file
per partition with its row count, time range, distinct entities and SHA-256, the commit number, the coverage file,
and the files this commit retired with the time it did. Readers take no lock: they read `meta.json` once and open
the files it names. A later write deletes retired files 15 minutes after they were retired (not 15 minutes after
they were written: counted that way, 103 of 190 reads under a replacing writer failed [correctness 11]) and, at
once, any file `meta.json` never named, which only a crashed writer can have left. Killed at each of 11 points of a
commit, a prototype showed one whole commit and a correct next write every time [correctness].

**Size of a batch.** The store's connections set a temporary directory and a cap on it. A write that exceeds it is
refused with 413 `too_large` ("split the batch by partition") and leaves the dataset unchanged. Measured: a
120-million-row batch into one day completes with 4.2 GB of memory and 10.4 GB of temporary disk; the same rows
over eight days need a third of that [correctness 26]. Counts come from one join per partition.

**What a keyed dataset does not do.** Two final fetches applied in the opposite order to their reads leave the
older read stored: the last write to arrive wins. A row whose `time_col` is in the key and changes at the source
exists at both times until the old window is fetched again. There is no undo; the guards are the protection, and
dropping a keyed dataset moves it to a trash directory for 7 days (section 16).

## 9. Job outputs and the exit record

When a job exits, for each path in `outputs`:

| The output is | Result |
|---|---|
| A `.parquet`, `.csv`, `.tsv`, `.jsonl` or `.ndjson` file, or a `.json` file that is an array of objects | A by-reference dataset with `source = {kind: "job", job_id, command, cwd, exit_code, path}`, owned by the job's conversation or run |
| A directory | The same for each such file directly inside it, up to 50; the rest are counted and the first 20 named as skipped |
| A file the job already appended to a keyed dataset over HTTP | Skipped, naming the keyed dataset (the same rows would land twice: 9 of 26 small-tier answers did both [usability F5]) |
| Any other file, or a file DuckDB cannot read | Skipped, with the reason and the call to use (`dataset_register(path, format=…)`) |
| Missing | Listed in `outputs_missing`, as today |

- A failed job registers what it wrote; the record carries the exit code. So does a lost job (its wrapper died
  without a final status; 13 on this machine, all with declared outputs and none with an exit record), with `lost`
  in place of the exit code.
- There is no rule on the output's age. Pass 8 registered a file only if it was modified after the job started; a
  real job that produced four outputs had three refused, because `shutil.copy2`, `os.replace` of a staged file and
  `tarfile.extract` keep the source's time [requirements M11]. An output older than the job's start is registered
  and flagged `written_before_job`.
- **Sidecar.** `<output>.meta.json` may hold `label`, `time_col`, `entity_col`, `covers`, `description`, `producer`.
  They become the by-reference dataset's metadata. It is used only if it is a regular file of at most 1 MB written
  during the job; otherwise it is named in the result with the reason and the output is registered without it. A
  sidecar cannot name a keyed dataset: that route was cut (its cause, the 4-hour token, is fixed in section 11, and
  a stale sidecar would have chosen where rows go [requirements M8, generality M10]).
- The job result (`job_wait`, `job_start(wait_s)`, `job_status`) lists `datasets: [{id, name, path, row_count,
  columns}]`, `outputs_skipped` and `registration` (`pending`, `done` or `failed`).

**Exit record.** `JobManager.start` stores in `job.json` what the record needs: the ledger root and project key it
was started under, the owner, the Task Card run, block and iteration, and the outputs it was allowed to declare.
The thread that waits for the wrapper then hashes the outputs, writes the ledger observation, registers the
datasets and computes the hint, all from `job.json`, and sets `registration`. `job_wait` reads that state; it no
longer hashes, so a waiter is not held behind a 3 s hash, and it waits at most 5 s for a registration that is about
to finish before reporting `pending`. Jobs whose wrapper outlived the server, and lost jobs, are handled by one
background worker at startup. Separately, `wait()` re-reads `status.json` for up to 2 s when the journal shows an
exit and the status file does not yet: the wrapper writes the journal first (`app/jobs/wrap.py:266,268`), and three
of 190 stored waits returned `state: running` with `reason: exit`.

**Hint (v3-C7).** If tabular files newer than the job's start lie under its working directory and are in no job's
`outputs`, the job result carries `output_hint: {paths, more, message}`: up to five paths relative to the project
root, newest first, a count of the rest, and "to make these datasets, declare them in `outputs` next time; to read
one now, pass its path to `analyze`". (Pass 8 said "to register them", and 6 of 6 model lanes then called
`dataset_register` on the hinted file [usability F7].) The walk skips `.git`, `node_modules`, virtual environments,
caches, and Ziya's own state under `.ziya/` (`jobs`, `cache`, `ledger`, `outputs`, `task-runs`, `datasets`), stops
after 0.5 s or 5,000 directories, and says when it stopped early. It never changes the exit status.

## 10. Finding data

`dataset_list` answers "what is here". Filters: `name_contains`, `label` (as in search), `columns` (all present),
`path_prefix`, `kind` (`file`, `job`, `records`, `analyze`, `keyed`), `conversation` (`"current"` or an id),
`since_days`, `all_projects`, `limit` (default 50, at most 500), `offset`. The tool's filter is `conversation`
because the executor sets `conversation_id` on every builtin call (`app/tool_execution.py:593`), so a tool argument
of that name always held the calling conversation; the route keeps `conversation_id`. Newest first. The reply has `total`, the
`filters` it applied, and per entry: id, name, label, kind, row count, the first 12 column names with the column
count, key, creation time, conversation, and `state` for by-reference entries. It no longer includes entity sets
(`entity_set_list`), and `all_conversations` is gone: an unknown argument is refused, where today it is accepted and
ignored [client 3]. `GET /api/datasets` takes the same filters and defaults to 50.

`dataset_search` answers "is what I am about to fetch already here". Arguments: `label`, `columns`, `t0`, `t1`,
`entities`, `limit` (default 10).

- **What is a hit.** A dataset of this project that was fetched or registered (kinds `keyed`, `job`, `file`; results
  of `analyze` and inline records are left out) and has all the `columns` asked for. With only a `label`, it must
  share a word with the label or name.
- **`label` ranks, it does not exclude.** Five writers of one dataset wrote five labels; reader and writer were
  equal in 0 of 15 pairs and shared a word in 15 of 15 [usability F3]. Labels are compared word by word, ignoring
  case and punctuation.
- **`entities`** left out means "show what each hit holds, for whichever entities it has"; a list or `"@name"` asks
  about those; `"all"` asks only for datasets declared complete for every entity.
- **Each hit:** id, name, label, kind, key, columns, row count, `state`, `last_write_at`, `read_with` (the `FROM`
  to use in `analyze`), and, when a window was given and the dataset has covers, `covered`, `missing`, `provisional`
  and `covered_fraction` (section 7). Hits with covers are ranked by `covered_fraction`, then by shared label
  words; datasets that match but declare no coverage follow, newest first, with `covered_fraction: null`. A file's
  first and last row time are reported as `row_time_range`, never as coverage.

`dataset_describe(id or name, t0?, t1?, entities?)` returns the same computation for one dataset, and `missing`
over HTTP is that for one named dataset. A script loops over it:

```python
for part in reply["missing"]:
    for t0, t1 in part["windows"]:
        fetch(part["entities"], t0, t1)          # then append with cover {t0, t1, entities}
```

## 11. Interface for spawned processes, version 1

Environment, set wherever `ZIYA_LEDGER_URL` is set today (jobs and the shell tool, in a conversation or a Task Card
block):

| Variable | Value |
|---|---|
| `ZIYA_DATASET_URL` | `http://127.0.0.1:<port>/api/datasets/v1` |
| `ZIYA_LEDGER_SCOPE` | Unchanged for the shell tool (4 h). For a job the token names the job, is valid until the job's runtime limit plus 10 minutes, and is refused once the job has been gone for 10 minutes. |
| `PYTHONPATH` | Gains, at its end, a directory that holds only `ziya_dataset_client.py`. |

Until gate commands, lifecycle hooks and agent start-up commands do not get these: they share one environment
builder that has no run or block to attribute a write to, and T3 does not need them [integration F6, requirements
M8]. This is stated in the variable's documentation.

Header `X-Ziya-Ledger-Scope`. Bodies and replies are JSON. Every reply these routes produce carries `"protocol": 1`.
**A call takes the fields of the tool of that name, flat, under the same names.**

| Call | Body | Reply |
|---|---|---|
| `POST /register` | `{path, name?, format?, label?, time_col?, entity_col?, covers?, description?, producer?}`; with `key`, the fields of `append` | `{id, name, row_count, keyed, created}` |
| `POST /append` | `{name, path?, records?, format?, cover?, remove_absent?, add_columns?, new_dataset?, key?, time_col?, entity_col?, partition?, label?, description?, producer?}` | Section 8's reply |
| `POST /coverage` | `{name}` | `{id, name, row_count, covers: [{entities, windows, provisional}], partitions: [{partition, row_count, t_min, t_max, n_entities}]}` |
| `POST /missing` | `{name, t0?, t1?, entities?}` | `{known, missing, provisional, covered, covered_fraction}`; `known: false` and the whole request as `missing` when the name does not exist |
| `POST /search` | `{label?, columns?, t0?, t1?, entities?, limit?}` | `{hits: […]}` as `dataset_search` |
| `GET /entity-sets/{name}?version=N` | | `{name, version, ids, n, sha256}` |
| `GET /entity-sets` | | `{entity_sets: [{name, version, n, kind, note, created_at}]}` |

- `register` with a `key` creates a keyed dataset (the file, if given, is its first batch); without one it
  registers the file by reference. `append` to an unknown name creates the dataset when the body has a `key`, so a
  script needs one call and may send the definition every time.
- `path` must be absolute. A relative path is 400 `path_not_absolute`: resolved against the project root it names
  another file than the script means [client 1]. The reference client sends `os.path.abspath`.
- Errors are `{"protocol": 1, "error": {"code", "message"}}`:

| Status | Codes |
|---|---|
| 400 | `bad_request`, `bad_name`, `bad_definition`, `path_not_absolute`, `bad_time`, `time_needs_zone`, `bad_window`, `bad_entities`, `bad_cover`, `too_many_entities`, `coverage_too_fragmented`, `null_key`, `duplicate_key`, `bad_time_value`, `unreadable_file` |
| 401 | `bad_token` (missing, invalid, expired, or its job is gone; the ledger's status) |
| 403 | `path_refused` |
| 404 | `unknown_dataset`, `unknown_entity_set`, `unknown_call` |
| 409 | `columns_differ`, `definition_differs`, `cover_would_remove`, `conflicts_with_cover`, `similar_dataset` |
| 413 | `too_large` (a body over 8 MB, or a batch beyond the store's temporary space) |

- Bodies are parsed by the route, not by the framework, so a malformed body is a 400 in this shape and not the
  framework's 422. Replies the routes do not produce (the origin guard's 403, the body-size middleware's 413) have
  other shapes; the client treats any reply it cannot read as no answer.

**Refusal wording.** These messages were tested against the small tier and are the ones the code sends
(`app/utils/dataset_keyed.py`, `dataset_covers.py`, `dataset_io.py`); the earlier wording is in brackets with its
result [usability addendum 3].

| Code | Message (abridged) | Followed |
|---|---|---|
| `unknown_dataset` | "... If the table should exist, find its name with dataset_search (by columns or by words of its label) and append to that. Send key only to create a new table." | 6 of 6 |
| `time_needs_zone` | "... If it is a local time, add its offset (2026-12-11T09:00:00+01:00) or convert it to UTC. Add Z only if the time already is UTC." [Add Z (UTC) or an offset: 1 of 3] | 6 of 6 |
| `too_many_entities` | "... the limit is 10,000 in one cover. Send the batch once, with cover as a list of covers of at most 10,000 ids each. Pass all only if the source was asked with no entity filter." [Split the call: the batch was split too and landed twice] | 6 of 6 |
| `duplicate_key` | How many repeated keys are identical and how many differ, examples that differ, "Identical repeats can be dropped. Rows that differ need a decision: do not keep one of them at random." | 10 of 11 |
| `path_refused` | "... Nothing was read. Do not copy the file somewhere else to get around this: tell the user, who can add the directory to the paths this project may read." [without the last sentence, 4 of 5 lanes copied the file] | 11 of 11 did not copy |
| `columns_differ` (extra column) | "... To add the column (it will be NULL in the rows already stored), repeat the call with add_columns: true. To leave it out, drop it from the batch." | 11 of 11 |

An override offered where it is wrong was taken in 0 of 41 answers; offered where it is right, in 33 of 33
(`remove_absent`, `new_dataset`, `add_columns`, 11 each). A second refusal in a row derailed no answer.

**Reference client** (`ziya_dataset_client.py`, standard library only): on the Python path of every job and shell
command Ziya starts, so a script imports it and nothing is copied. Told to copy it, 43 of 53 model-written scripts
re-implemented the HTTP call and three ran `cp app/utils/…` as a job; with it importable, 77 of 77 imported it
[usability F6]. It returns `None` when there is no Ziya or it did not answer, the reply when it did, and never
raises; it sends an absolute path; it bypasses any HTTP proxy for the loopback address; it sends a loopback
`Origin`, without which every call is refused under `ZIYA_STRICT_ORIGIN=1` before the token is read [integration
F6]. v3's client raised in all nine failure cases it was run against, which would end a script after its fetch
[client 5]. A script meant to run outside Ziya as well imports it under `try/except ImportError`.

## 12. Model tools and prompt

| Tool | Change |
|---|---|
| `dataset_list` | Section 10. |
| `dataset_search` | New. Section 10. |
| `dataset_append` | New. Section 8, flat arguments: `name`, `path` or `records`, `cover` (one or a list), `remove_absent`, `add_columns`, `new_dataset`, and the definition fields on the first call. |
| `dataset_register` | Gains `label`, `time_col`, `entity_col`, `covers`, `description`; with `key` and `name` it creates a keyed dataset. A Parquet, CSV, TSV or JSONL file over the row limit is registered by reference instead of refused. |
| `dataset_describe` | Accepts an id or a keyed name. Adds `key`, `time_col`, `entity_col`, `label`, `state`, and for keyed datasets the merged covers and a partition summary, capped; with `t0`, `t1`, `entities` also `missing`. |
| `dataset_preview` | Unchanged arguments; reads by-reference and keyed datasets with `LIMIT/OFFSET`. |
| `entity_set_list` | New. `name_contains`, `limit`. |
| `job_start`, `job_wait`, `job_status` | Results gain `datasets`, `outputs_skipped`, `registration`, `output_hint`. |

`dataset_search` and `entity_set_list` are added to the batch planner's read list, or they would serialise a batch
as writes do [integration F11].

The descriptions are the tool sheet that brought two of four models from 0.7 % and 2.2 % of rubric cells in error to
0 %, and the small tier from 13.9 % to between 4.9 % and 11.0 %
(`.ziya/data-reuse/round2/usability/tools_v1c.md`), with the changes this pass makes to the rules. The two that
matter most:

- `dataset_search`: "Call this before fetching rows from anywhere, also when a script will do the fetching and also
  when you expect nothing to be held. Finds datasets in this project that already hold what you need, by label,
  columns, time window (t0, t1; half-open, UTC) and entities. For each hit that records coverage it says which part
  of your window and entity list is covered and which is missing: fetch only the missing part and add it to the
  dataset it found. Read a hit with analyze (FROM its name or id)."
- `dataset_append`: "Add a batch of rows to a keyed dataset (a table that grows across conversations). A row whose
  key already exists replaces it; the same batch twice changes nothing. Pass cover = {t0, t1, entities} to record
  what you asked the source for in THIS request, not what came back and not everything the dataset now holds: later
  searches then know this window is held, even where it had no rows. With a cover, stored rows inside it that the
  batch lacks are removed, so send one cover per request you made (cover may be a list). Set provisional: true only
  on a window that may still change at the source. The first call names the key columns; use the table's own name,
  with no prefix."

**`provisional` (correction, usability addendum 4).** The sentence on `provisional` in the tool description, alone,
changed nothing on the small tier (17 of 20 wrong with it and without it); in the `cover` argument's description
alone 8 of 20 were wrong; in both, 5 of 20. Both places carry it. What makes the common case right is decision 10:
a window that ends after the server's clock is recorded provisional whatever the writer said or left out.

Prompt, "Working with data", each line shipped with the slice that makes it true (gated in
`app/utils/session_context_prompt.py` on the code being installed, so a line never names a tool that is not
there):

1. (slice C) The first call of any request that needs rows from a source is `dataset_search`. Fetch only what it
   reports missing and add it to the dataset it found; start a new dataset only when there is no hit.
2. (slice B) Files a job declares in `outputs` become datasets; read them with `analyze` by the id in the job
   result. A CSV, TSV, JSONL or Parquet file needs no registration: `analyze` reads it by path.
3. (slice D) A file reaches the store by one of three routes, never two: the script appends it itself with
   `from ziya_dataset_client import ziya_datasets` (then do not declare it in `outputs`); or the job declares it in
   `outputs`; or you call `dataset_append` on it afterwards.

The existing line "Register a file with `dataset_register`" is reworded with line 2; left as it is, it sent every
model to `dataset_register` for job outputs [usability F7]. Line 3 matters because 0 of 5,238 job commands use the
ledger interface that already exists [usage 22].

## 13. `analyze`

- An input, in order: an alias given in `inputs`; a `ds_` id; `@name` (entity set); a keyed dataset's name in this
  project; a path. A path DuckDB reads is the by-reference dataset of this project for that real path: found by
  path, refreshed by `stat`, registered on first use (decision 2). A workbook or JSON document is copied once per
  conversation, as before.
- The result is written to Parquet by DuckDB (`run_query(result_path=…)`): a temporary table, a row count against
  the limit, then `COPY`. Nothing passes through Python on the way to the store. `HUGEINT`, which `sum` of
  integers returns and DuckDB's Parquet writer stores as `DOUBLE`, is stored as `BIGINT` when its values fit and as
  `DECIMAL(38, 0)` otherwise. Duplicate output names are checked on `DESCRIBE` first, since `CREATE TABLE AS`
  renames them.
- A binder error returns each referenced input's columns with their types.
- The description says how a file is typed and that a text column compared with a number is cast to an integer
  with rounding (`'0.7' = 1` is true), the fifth silent difference of F2, which no reader rule can catch.
- Names of keyed datasets used in the SQL need no `inputs` entry, like `ds_` ids. They are found before the guard
  runs, from the statement's table nodes and from the table positions of the macros (`interval_join(orders, …)`),
  where the name is a column node a table-only pass would miss [integration F8]. An explicit alias wins over a
  keyed name.
- The engine takes, per input, a list of files, reader options and the stored column types. A keyed dataset is a
  view over its current partition files, read by name without Hive partition inference, with each column cast to
  its stored type, every file in `allowed_paths`. One that holds no rows is an empty table with its columns; one
  that never had a batch is an input error that says so.
- A filter on the time column still opens every partition file (0.4 ms each; 151 ms for one day of 365
  [feasibility 6]). Pruning by the query's time bounds is left for later.
- Lineage entries for by-reference and keyed inputs carry the SHA-256 and, for keyed, the commit number.
- The description says that native `ASOF LEFT JOIN` is available, with one example that a test runs as written
  (v3-C5 minimum; done 2026-12-12).

## 14. Entity sets

Built in slice 1: `entity_set_save`, `entity_set_get`, `@name` in `analyze`. Added here: `entity_set_list` (slice
A); `"@name"` wherever entities are given (search, missing, a cover); the HTTP read and list; the one project key
of section 5. `list_sets` reads every id of every set today (0.64 s for 1,000 small sets [designs]); it will read a
summary. An id is at most 512 characters.

## 15. Ledger

- An observation of a by-reference dataset attests the file's SHA-256 at the registration it observed. `verify`
  re-hashes the file. Today `verify` would report the new kinds as "no longer exists"
  (`app/utils/evidence/verify.py:104-111`), so this ships with the kind it serves: slice B for by-reference, slice
  C for keyed [integration F4, requirements M3].
- An observation of a keyed dataset records the commit number and the hash of the sorted (partition, file hash)
  list, and is recorded `volatile`, as an observation of a time-relative query is: a keyed dataset is a table that
  grows, and a later commit makes the observation `not_testable`, not wrong. (Pass 8 called it `drifted`, which
  every append would have caused [requirements M8].)

## 16. Security

- **Paths.** Registration by reference and every append resolve the path and require a regular file whose real
  path is inside the project root or under a prefix the *token's project's* policy allows, plus, for a job, the
  outputs it was allowed to declare. This is stricter than `file_read` on purpose: an in-project symlink to
  `~/.aws/credentials` registered as CSV and was served [generality H4]; an in-project symlink to a volume the
  project's write policy allows keeps working [integration, addendum]. The process-wide policy object holds
  whichever project it loaded last, so the routes read the token project's policy explicitly. FIFOs and device
  files are refused. Every read re-resolves and compares; a file swapped after the check is a race that a local
  user who can swap files does not need.
- **Token.** The HTTP routes require the scope token; the project comes from the token, never from the body. A
  job's token names the job and dies with it. Reads through the token are limited to the token's project.
- **The existing routes** (`GET /api/datasets`, `/{id}`, `/{id}/rows`, `DELETE /{id}`) stay unauthenticated, as the
  frontend's charts need. They serve what they serve today plus files an authorised caller registered. `GET` routes
  are reachable by a page that rebinds its host name to loopback, today and after this; that is true of every `GET`
  route of the server, and a `Host` check in the middleware would close it for all of them (section 21). The CSV
  export is capped like the JSON one.
- **Deleting** a keyed dataset moves its directory to `~/.ziya/datasets/.trash/` and frees its name; the trash is
  emptied after 7 days. It holds weeks of accumulated rows and the route needs no token.
- **Text that returns to models.** Labels, descriptions, column names and entity ids are stored and returned as
  data. They are capped when written (label 200 characters, description 2,000, a column name 128, 2,000 columns,
  an id 512) and cut in lists and search results.
- A dataset record never grants write access: Ziya writes only inside `~/.ziya/datasets/`.

## 17. Limits

| Limit | Value |
|---|---|
| Ids in one cover or one request; covers in one write | 10,000; 100 |
| Distinct ids, and distinct windows, across a dataset's coverage | 200,000; 500,000 |
| A coverage reply | 200 groups, 20,000 ids, 2,000 windows per group, with `truncated` |
| An entity id; a label; a description; a column name; columns; key columns | 512; 200; 2,000; 128 characters; 2,000; 16 |
| `dataset_list` page | 50 by default, 500 at most; 12 column names per entry |
| `dataset_search` hits | 10 by default, 50 at most |
| Files registered from one directory output | 50, one level deep; 20 skipped names listed |
| Paths in the job-exit hint | 5; walk stops after 0.5 s or 5,000 directories |
| Sidecar file | 1 MB |
| HTTP body | 8 MB |
| Retired partition files kept; trash kept | 15 minutes; 7 days |
| Rows in a keyed or by-reference dataset | No limit; one batch is bounded by the store's temporary space |

## 18. Where this differs from the request

| Request v3 | Built | Reason |
|---|---|---|
| `dataset_find`, `POST /find` | `dataset_search`, `POST /search` | Ziya has six `*_search` tools and no `*_find` |
| `dataset_list(name=, since=)` | `name_contains`, `since_days` | `chat_list` |
| `dataset_list(conversation_id=)` | `conversation` in the tool; `conversation_id` on the route | The executor owns that argument name |
| `window=[t0, t1]` | `t0`, `t1` | One spelling everywhere, as in a cover |
| `uncovered` | `missing` | v3 used two words for one thing |
| `missing: [{t0, t1, entities}]` | `[{entities, windows: [[t0, t1], …]}]` | Reply size (section 7) |
| `partitions[].rows`, `.entities` | `row_count`, `n_entities` | `entities` is a list everywhere else |
| `partition`: column or expression | `utc_day`, `utc_month`, `utc_year`, `none` | An expression evaluated at write time is a SQL surface; partitioning by entity made 16,536 files |
| `meta` nested in the HTTP body | Flat, the tool's fields | Section 3, decision 15 |
| 403 for a refused token | 401 | The ledger routes; one client serves both |
| `$ZIYA_DATASET_URL` = `…/api/datasets` | `…/api/datasets/v1` | `/api/datasets/{id}` already takes one segment |
| `path` as the script has it | Absolute | A relative path named another file |
| Reference client raises on failure | Returns `None` or the error reply; importable | A reporting failure must not end the script |
| `register` on an existing keyed name is an error | Returns it when the definition is equal | Two lanes creating one dataset |
| A cover carries `provisional: bool` | Left out, a window ending in the future is provisional | Decision 10 |
| "The later append replaces the rows by key" | With a cover, the cover's region is replaced; removal is guarded | Decisions 7 to 9 |
| Appending differing columns is 409 | 409; integer widths, time units and all-NULL columns are not differences; `add_columns: true` adds one | Section 8 |
| Covers are `{t0, t1, entities}` | Shape follows the dataset's columns | Decision 11 |
| A cover with a time and no zone | Refused | Decision 12 |
| `entity_col` any type | Stored as text; must be in the key | Sections 3 and 8 |
| Sidecar may carry `key` | Metadata only | Section 9 |
| Hint: "declare these in `outputs` to register them" | Reworded | Section 9 |
| Outputs: CSV, TSV, JSONL, Parquet | Also a `.json` array of objects | A quarter of declared outputs are `.json` or `.out` and mostly hold rows [usage 2] |
| `dataset_list` default scope | The project, not the conversation | Decision 4 |
| One dataset per registration | One per path, for by-reference | Decision 3 |
| `interval_join(priority :=)`, largest wins | As requested (changed 2026-12-12) | The interval is still one struct column, `iv` |
| Kept as requested | `ZIYA_DATASET_URL`, `register`, `append`, `coverage`, `missing`, `key`, `label`, `time_col`, `entity_col`, `cover`, `covers`, `provisional`, `producer`, `t0`, `t1`, `entities`, `"all"`, `dataset_append`, `entity_set_list`, 409 for differing columns, the four file formats | |

## 19. Tests

The request's twelve, as they will be asserted (through the tool surface and the HTTP routes, with the reference
client as fixture). "Changed" means the request's text cannot pass as written; the exact rewording is in
`design/dataset-store-reply-v3.md`.

| # | Verdict | Change to the test |
|---|---|---|
| T1 | Changed | The job is started with `inherit_env=True`, or with a `python3` that can write Parquet: under a Ziya that runs in its own environment the job's interpreter was Python 3.9 with no DuckDB [requirements M12]. Also asserted with no waiter. |
| T2 | Changed | `dataset_list(name_contains="out_2026", limit=5)`; assert every name matches, exactly 5 when more exist, and the total. |
| T3 | As written | A job, the shell tool, and both inside a Task Card block. |
| T4 | Changed | Absolute path (the reference client does it). Also `rows_replaced = 0`, `rows_unchanged = rows_in`, `changed: false`. |
| T5 | Changed | The reply's shape (section 7); same content. |
| T6 | As written | Passes with no file, with a zero-row file of any shape, and with a file that holds other entities' rows (they are stored and counted in `rows_outside_cover`). |
| T7 | Changed | The covers name `entities`. Add the reverse order: final, then provisional, makes the window missing again; and provisional then final with unchanged rows becomes final. |
| T8 | As written | The reply is `{"error": {"code": "columns_differ"}}`. Add: same names, another type; and `add_columns: true` accepts it. |
| T9 | Changed | `dataset_search(label="t.minute", t0=…, t1=…, entities=[…])`; the hit lists `covered` and `missing` groups. Passes through the tools at the end of slice C and as the request wrote it at the end of slice D. |
| T10 | As written | Add: the variable set and the server refusing or absent returns `None` or the error reply, and the script goes on. |
| T11 | Passes | Since 2026-12-12. |
| T12 | As written | Add: a file another job declared is not named; a file under `.ziya/jobs` is not named. |

Added, each for a decision in section 3: one row fewer on a re-fetch with a cover (removed, counted); an empty
re-fetch over stored rows (refused `cover_would_remove`; with `remove_absent` naming the place the rows go and the
window is covered; `remove_absent: true`, a place the batch has rows for, and a place naming only some of the
guarded cells are each refused with the store unchanged); a cover wider than the batch (refused, unchanged); a cover-less write that would change a row under a
final cover (refused) and one that would not (stored); a row at exactly `t1` (stored, not covered, counted); a
second dataset beside a covering one (refused `similar_dataset`); a cover on a dataset without a time column, with
and without a window; a cover ending in the future, said and unsaid; NULL and duplicate keys; an integer above 2^53
into a `DOUBLE` column (refused); `05:00+02:00` in a CSV batch (stored as 03:00 UTC); `007` survives a CSV append
and matches its cover; a pandas zero-row frame with a cover; two processes appending at once (no duplicate, no lost
row); two first batches with different types at once (one 409); a commit killed before and after the rename; a
relative path (400); a token past its expiry and one whose job is gone (401), and a job token valid at the job's
runtime limit; the same path registered twice (one dataset, version 2, covers replaced); a by-reference file
replaced by a symlink out of the project (refused); a job output read by `analyze` by path (no second dataset); a
small CSV read by `analyze` by path (types as today); the catalogue deleted under an open server (rebuilt, same
answers); a dataset registered by another process appears in the next listing; a reserved word as a name
(refused); a card with `scope.cwd`: the tool, the job's exit record and the script it spawns see the same keyed
dataset, entity set and ledger.

## 20. Build order

Each slice ends with its tests green, ships its own prompt line, descriptions, Docs and changelog entry, and gives
no wrong answer that a later slice has to correct [integration F4, requirements 4.3]. "Direct" files are inside the
write policy; "diff" files are applied by the owner.

| Slice | Contents | Request tests | Direct | Diff |
|---|---|---|---|---|
| A (direct part built 2026-12-12; diffs tested, not applied) | Project key; catalogue; `dataset_list` filters; `entity_set_list`; tools key records on the card's root | T2 | `app/utils/entity_sets.py`, `dataset_catalog.py`, `dataset_store.py` | `app/mcp/tools/dataset_tools.py`, `app/mcp/builtin_tools.py`, `app/routes/dataset_routes.py`, `app/tool_batch.py` |
| B (direct part built 2026-12-12; diffs tested, not applied) | By-reference datasets (registration, describe, preview, rows, `analyze` by id and by path, `entity_set_save(from_dataset)`, ledger verify); job outputs: `job.json` context, exit record from the reaper, `registration`, the status race, sidecar metadata, hint | T1, T12 | `app/utils/dataset_refs.py`, `dataset_jobs.py`, `analytics/engine.py`, `analytics/analyze.py`, `evidence/verify.py`, `evidence/store.py` | `app/jobs/manager.py`, `app/mcp/tools/job_tools.py`, `dataset_tools.py`, `dataset_routes.py` |
| C (direct part built 2026-12-12; diffs tested, not applied) | Keyed datasets: definition, append, guards, commit, coverage, views and names in `analyze`; `dataset_append`, `dataset_search`, describe; ledger for keyed; trash | T4 to T9 through the tools | `app/utils/dataset_keyed.py`, `dataset_search.py`, `analytics/analyze.py`, `analytics/guard.py` | `dataset_tools.py`, `builtin_tools.py`, `dataset_routes.py`, `tool_batch.py` |
| D (direct part built 2026-12-12; diffs tested, not applied) | HTTP v1; environment variable; token bound to the job; the client on the Python path; entity-set read; no double landing | T3, T4 to T10 as the request wrote them | `app/utils/dataset_api.py`, `ziya_dataset_client.py`, `evidence/scope.py` | new `app/api/datasets_v1.py`, `app/server.py`, `app/jobs/policy.py`, `app/jobs/manager.py`, `app/mcp_servers/shell_server.py`, `app/config/env_registry.py` |

Tests that pin today's behaviour and change with a slice: the tool-name list and the `dataset_list` shape in
`tests/backend/test_dataset_tools_and_routes.py`, `test_dataset_list_gains_entity_sets` (A);
`test_endpoint_is_not_a_file_reader`, whose invariant ends with by-reference datasets (B); the job environment
tests that compare `PYTHONPATH` (D). `app/jobs/wrap.py` stays identical to HEAD.

**As built (2026-12-12).** Direct files: `app/utils/dataset_io.py` (the one DuckDB connection kind, the path
check, readers), `dataset_refs.py`, `dataset_jobs.py`, `dataset_keyed.py`, `dataset_search.py`, `dataset_api.py`,
`dataset_client/ziya_dataset_client.py` (a directory that holds only the client), `analytics/engine.py` (an input
may be a SELECT over several files, `ViewInput`), `analytics/analyze.py`, `dataset_store.py` (rows, describe, CSV
export and drop for the new kinds), `evidence/scope.py` (job token), `evidence/store.py`, `evidence/verify.py`,
`session_context_prompt.py`. Tests: `tests/test_dataset_keyed.py` (48), `test_dataset_refs_jobs.py` (16),
`test_dataset_api_v1.py` (13, a loopback server and the real client), `test_dataset_reuse_prompt.py` (3) and
`test_dataset_reuse_wiring.py` (9, skipped until the diffs are applied; pass against the patched copies). 17
deliberate rule-breaks are each caught. Three departures from the table: the two new tools are in a module of
their own, `app/mcp/tools/dataset_reuse_tools.py`, so their diff and slice A's change to `dataset_tools.py` never
touch the same lines; `env_registry.py` needs no entry (the server reads none of the new variables; the client
reads them through constants, as the ledger client does); and the routes pass the server's readable prefixes,
not the token project's own policy (section 16), which is left to do.

Not built: `dataset_register` gaining `label`, `time_col`, `entity_col`, `covers` and `key` (a tool change; the
same fields work over HTTP `register`), and by reference for files over the row limit through that tool
(`analyze` does it); `dataset_describe` by keyed name and with `t0`, `t1`, `entities` (by id it returns the
covers and partitions); `entity_set_save(from_dataset=)` on a keyed or by-reference dataset is untested; the
`too_large` refusal is untested; T3 inside a Task Card block is untested; keyed observations in `analyze`
lineage carry the commit and partition hash but `analyze` results of keyed inputs are not yet recorded
`volatile`.

**Applied and extended (2026-12-12, evening).** The owner applied the slice B to D diffs. The prompt lines
are no longer gated on what is installed. Built directly on top: decision 2 as now written (one reader, exact
copies, `analyze` results written by DuckDB, the reader rules and statistics of section 4); binder errors with
types; `dataset_store.distinct_values`; the v1 routes read with the token project's policy
(`dataset_api.allowed_prefixes_for`). Diffs for the owner: slice A, rebuilt on the current tree, together with
`dataset_register` taking `label`, `description`, `time_col`, `entity_col`, `covers` and `key`,
`dataset_describe` and `dataset_preview` taking a keyed dataset's name, `dataset_describe` with `t0`, `t1`,
`entities` (`dataset_search.answer_for`), `entity_set_save(from_dataset=)` through `distinct_values`, and the v1
route no longer passing the server's prefixes. Tests: `tests/test_dataset_exact_values.py`,
`tests/test_dataset_card_scope.py` (T3 inside a block, `too_large`), `tests/test_dataset_tool_fields.py` (skipped
until the tool diff is applied).

## 21. Left open, and adjacent work not in this design

For the owner:

1. ~~Reading files with DuckDB everywhere.~~ Chosen by the owner on 2026-12-12 and built (decision 2).
2. **A `Host` check for the whole server** (section 16).
3. **Re-attaching keyed datasets after a checkout moves**, or keying on the project's UUID
   (`app/storage/projects.py`), which `design/multi-root-projects.md` would prefer. The path key is kept because a
   project record does not always exist when a tool runs, and two key forms for one project would split its
   datasets.

Not in this design, recorded so it is not lost:

- `analyze` fails 24.8 % of the time in Task Card runs; three message kinds are 79 % of the failures: a `read_*`
  function in the SQL (the message does not say "put the path in `inputs`"), an unknown file type (`.out`; reworded
  on 2026-12-04), and a keyword used as an alias without `AS` (`count(*) rows`) [usage 19].
- Undo for a keyed write (keeping the previous commit for some days, with a restore call) [generality H1].
- Covers over an axis that is not time (a genomic position, a block height). The cover algebra is integer intervals
  already; only the parsing and formatting of bounds are about time [generality M3].
- Changing a keyed dataset's partition or definition after creation.
- The scope token is printed unredacted into a job's journal if the job prints its environment [generality M14].
- Windows and network home directories: the lock's `msvcrt` branch, SQLite WAL on NFS, and replacing `meta.json`
  under an open reader were not run anywhere. Durability across power loss: the design names no `fsync`.
- Pruning partition files by a query's time bounds (section 13).

## 22. What the review of pass 8 changed

Five reviewers, each given the draft and one question; reports in `.ziya/data-reuse/round2/`.

| Review | Found | Changed here |
|---|---|---|
| Correctness: a mutable source, fetches applied out of order, 280,000 enumerated sequences, a crash at each step of a prototype commit | With every write carrying a cover, no violation. A cover-less write under a final cover; text batches read with stored types; widening; "no commit" when only the cover changed; a 40 MB reply; deletion by file age | Decisions 9 and 14; section 8 (lock first, batch reading, commit rule, retirement); grouped replies; the advisory commit log |
| Usability: 445 answers from four models given only the tool sheet | Names do not matter. The small tier deletes held rows with a wide cover, does not search first, lands rows twice, re-implements the client | Decisions 8, 15, 16; `cover` as a list; `similar_dataset`; the client on the path; flat HTTP fields; label ranks |
| Integration: the tree's code run against the draft, 130 real files through both readers | The reaper thread has no context; in-place reading changes answers; slices that give wrong answers until a later one | Decisions 2 and 6; section 9; the build order; the catalogue's file name; names tried in the parser |
| Generality and security | Destructive mistakes with no undo; covers on datasets without a time column; symlinks out of the project; only day partitions; a path-spelling project key | Decisions 4, 8, 11, 13; section 16; the trash |
| Requirements and scope | Eighteen differences from the request not listed; tests marked "as written" that were not; the sidecar route, `time_unit` and the output-age rule built without evidence | Sections 18 and 19; those three cut; rows outside a cover accepted |

Not adopted, with the reason: an undo for keyed writes and the project UUID (section 21); a model-facing tool to
retire a dataset (the trash covers the destructive case; a second dataset is refused before it exists); `NA` and
`N/A` as nulls in by-reference CSV files (a real value in some columns; the type is visible instead); refusing a
naive timestamp in a batch (it is what pandas writes for UTC).

## 23. What the usability addendum changed

The second usability round (`.ziya/data-reuse/round2/usability.md` §12 to §18) tested refusal texts and single
changes to the tool sheet on four models.

| Finding | Changed here |
|---|---|
| Six refusal texts that the small tier follows (6 of 6 to 11 of 11) | Section 11, "Refusal wording"; the code sends them |
| An override offered wrongly is never taken (0 of 41), offered rightly always (33 of 33); a second refusal derails nothing | Kept the three overrides and their wording |
| The `provisional` sentence in the description alone does nothing; in the `cover` argument it helps; decision 10 covers the common case | Section 12; the sentence is in both places in `dataset_append` |
| Landing a file twice is harmless with the skip rule (`outputs_skipped` names the keyed dataset, 11 of 11); the one-route prompt line alone has no effect on the small tier | Section 9's skip rule is built (`dataset_jobs.record_append`); the prompt line stays, as the larger models use it |
| Changes that work alone: flat HTTP fields, the client snippet, one sidecar spelling, a cover without a window, the table's own name in the example. Partial: search first, fixed columns, provisional. No effect on the small tier: one route, no needless register, cover-this-fetch-only, `time_col` in the key | No change: all of the first two groups were already in pass 9 |
| `similar_dataset` needs a definition for the same key, columns and window with disjoint entity lists | Section 5: overlap is in time only, entities are not compared |
| glm-5.3 made no tool call in 36 of 39 script tasks | Not comparable; left out of the error rates |

## 24. What the third usability round changed (2026-12-15)

`.ziya/data-reuse/round3/usability.md`: three models used the shipped tool descriptions cold (126 answers).

| Finding | Changed here |
|---|---|
| A search reply's `{entities, windows}` item was sent back as a cover (3 of 3 small-tier answers), and 4 of 7 scripts parsed the reply in a shape it does not have | The reply shape is stated in `dataset_search`, the `cover` argument and the client docstring; a cover with `windows` is refused with the covers to send |
| `output_hint` gave paths and no columns, so every answer guessed a column or registered the file to see them (0 of 7 right) | The hint lists each file's columns and the `analyze` call (7 of 7) |
| `remove_absent: true` was set out of habit (one model, 4 of 4 scripts), and with a cover wider than the fetch it deleted held rows of entities that were not fetched again | Decision 8: `remove_absent` names the places the source returned nothing for, in the cover's shape. `true` is refused; a place the batch has rows for is refused (so repeating the cover as `remove_absent` fails); the `cover_would_remove` refusal carries the value that names its cells. A writer whose list of what it asked for is wrong can still name a place it never fetched: the store cannot tell that from an empty result |
| The small tier does not search before a fetch it was not told about (0 of 3, with and without a `job_start` sentence) | Changed 2026-12-18: the prompt names the project's keyed datasets (name, label, columns; 12 by name, then a count). With the relevant one named the small tier searched first and appended to it, 3 of 3; with only an unrelated one named it did not search, 0 of 3, and nothing was held to find. `similar_dataset` stays as the backstop |
