# Ziya feature request: let processes Ziya spawns write to the dataset store, and let later conversations find what they wrote

Written 2026-12-11. Reader: the model that builds generic Ziya.
This document stands alone and replaces every earlier version of this request. Disregard any earlier text that
mentions "H1 to H8", "S1 to S6", netscan, or a telemetry skill.

## 1. How to read this

- **Everything asked for is a change to generic Ziya.** It can be built and tested with a 30-line Python script
  that writes a parquet file of made-up rows. Sections 5 to 8 are the whole specification.
- **Nothing here requires access to the project that wrote it, to its data, or to any skill or connector.** Do not
  design for a particular connector. The only "connector" Ziya has to know about is "some script Ziya spawned".
- **Not asked for:** a tool that queries external sources, slicing or retrying queries, a query cache, knowledge of
  any data source, or changes to any skill.
- Section 9 gives measurements from one project as the reason for the request. They are background. You do not need
  to reproduce or verify them.
- Names proposed here (`ZIYA_DATASET_URL`, tool and field names) are proposals. Choose others if they fit the code
  better, and say which.

## 2. The request in one paragraph

In heavy data work the model does not pull rows through tools. It writes a script, runs it with `job_start` or the
shell tool, and the script fetches rows and writes CSV or parquet files into the project. Those files never reach
the dataset store unless the model later calls `dataset_register` by hand, and when it does, the store records
nothing about what the file covers. A later conversation therefore cannot find the rows and fetches them again.
The request: (a) a job's declared tabular outputs become datasets automatically, (b) the dataset list can be
filtered and searched, (c) a spawned process can register and append to datasets over local HTTP, the way it can
already record ledger claims, and (d) a dataset can be keyed and appended to, records what it covers, and can
answer "which part of this request is not here yet".

```mermaid
flowchart LR
  M["Model writes a script"] --> J["job_start or shell tool"]
  J --> S["Script fetches rows from anywhere"]
  S --> F["CSV or parquet files in the project"]
  F -. "today: only if the model calls dataset_register afterwards" .-> D["Dataset store"]
  S == "requested: register, append, coverage, missing" ==> D
  D --> A["analyze, charts, ledger"]
  D == "requested: dataset_find" ==> N["A later conversation"]
```

## 3. What exists today (Ziya 0.9.5.0.post22, observed from a running instance)

| Surface | Observed |
|---|---|
| Model tools | `dataset_register(path \| records \| csv_text, name, format, record_path, sheet)`, `dataset_describe(id)`, `dataset_preview(id, ...)`, `dataset_list(all_conversations)`, `analyze(sql, inputs, name, ...)`, `store_output(schema, data)` |
| Dataset record | `id`, `name`, `row_count`, `columns`, `head`, `source` (`kind`: file, records or analyze; `path` for a file), `conversation_id`, `created_at`, `sha256`, `lineage` (for `analyze`: SQL and input hashes) |
| `dataset_list` | One argument, `all_conversations`. With it set, one project returned 11,943 datasets in a 5.08 MB tool result. No filter, search or limit. |
| HTTP, datasets | `GET /api/datasets` (optional `conversation_id`; unfiltered it returned 4.07 MB), `GET` and `DELETE /api/datasets/{id}`, `GET /api/datasets/{id}/rows`. `POST /api/datasets` and `PUT /api/datasets/{id}` return 405. |
| HTTP, ledger | `POST /api/ledger/record`, `/query`, `/render`, `/verify`, with header `x-ziya-ledger-scope` |
| Environment of a spawned process | Shell tool and jobs both get `ZIYA_LEDGER_URL` and `ZIYA_LEDGER_SCOPE`; jobs also get `ZIYA_JOB_ID`. Nothing for datasets. |
| `job_start(outputs=[...])` | Declared outputs are hashed into the evidence ledger when the job exits. They are not registered as datasets. |
| `analyze` | DuckDB. Interval macros join intervals to intervals (`intervals_union`, `_intersect`, `_subtract`). Native `ASOF LEFT JOIN` runs; a table function named `interval_join` is refused as not allowed. |

So a spawned process can already write to the ledger and cannot write to the dataset store. That asymmetry is the
core of this request.

## 4. Terms

- **Spawned process**: any process started by the shell tool, `job_start`, or a Task Card block.
- **Keyed dataset**: a dataset with a project-wide unique `name`, a declared `key` (list of columns) and optional
  `partition` column, that grows by appends. Rows with an existing key are replaced, not duplicated.
- **Cover**: a statement by a writer that it fetched everything for a time window and a set of entities, whether or
  not any rows came back. Coverage is the union of covers. It is declared, not inferred from rows, because "no rows
  for entity X in this hour" is a valid result that must not be fetched again.
- **Entity**: whatever the rows are per: a device, a host, a customer, a satellite. A string id.

## 5. Changes requested, in priority order

Each is useful without the ones after it.

### C1. A job's declared tabular outputs become datasets

When a job exits, each path in `outputs` that is CSV, TSV, JSONL or parquet is registered as a dataset.

- `source.kind = "job"`, with `job_id`, command, working directory, exit code, the file's sha256, and the
  conversation or Task Card run that owns the job.
- The file stays where the job wrote it. The dataset refers to it by path, as file datasets do now.
- A directory output is scanned one level deep for those file types; cap the number registered (suggest 50) and
  report the rest as skipped.
- A failed job still registers what it wrote, flagged with the exit code.
- If a sidecar file `<output>.meta.json` exists, its contents are stored as the dataset's metadata (section 6).
- The job result returned to the model lists the dataset ids created.

### C2. Filter and search the dataset list

1. `dataset_list` and `GET /api/datasets` take: `name` (substring, case-insensitive), `columns` (all must be
   present), `path_prefix`, `kind`, `conversation_id`, `since` (timestamp or days), `label` (C3 metadata), `limit`
   (default 50) and `offset`. Newest first. The reply states the total count matched.
2. New tool `dataset_find(label=, columns=, window=[t0, t1], entities=[...], limit=)`: datasets whose metadata or
   covers overlap the request, ranked by how much of the request they cover. Each hit reports the covered part
   and the uncovered part of the window and entity list.
3. After this exists, add one sentence to the "Working with data" part of the system prompt: before fetching rows,
   call `dataset_find`.

### C3. A dataset write path for spawned processes

Set `ZIYA_DATASET_URL` (for example `http://127.0.0.1:<port>/api/datasets`) in every spawned process, beside
`ZIYA_LEDGER_URL`. Authorise with the same scope token and header the ledger uses. The wire format is in section 7.

- JSON over local HTTP, so a script needs only the standard library.
- Files are passed by path, never uploaded: results reach tens of millions of rows. The server reads the file. Apply
  the same path rules as `dataset_register(path=...)`.
- A dataset created this way belongs to the conversation or run in the scope token, exactly as if the model had
  called `dataset_register`.
- When the variable is absent (a script run outside Ziya), nothing is expected of Ziya. Scripts treat absence as
  "do not report". Section 8 has a client that does this.

### C4. Keyed datasets: append, coverage, missing

- `append` to a keyed dataset upserts on `key`. Appending the same rows twice changes nothing.
- Each append may carry a cover: `{t0, t1, entities: [...] | "all", provisional: bool}`. A provisional cover means
  the source may still change for that window; `missing` reports it as missing so that it is fetched again, and
  the later append replaces the rows by key.
- `coverage` returns the merged covers and, per partition, row count, min and max of `time_col`, and the number of
  distinct values of `entity_col`.
- `missing(name, t0, t1, entities)` returns the parts of the requested window and entity list that no
  non-provisional cover holds, as a list of `{t0, t1, entities}`. This is `intervals_subtract` per entity, with
  entities that share the same gaps grouped together.
- `analyze` reads a keyed dataset as one table, by id or by name.
- Appending rows whose columns differ from the dataset's is an error (HTTP 409), not a silent widening.
- Storage layout is your choice. Parquet partitioned by the `partition` column is the obvious one.
- Model tools for the same operations: `dataset_append`, and `coverage` and `missing` either as tools or as fields
  of `dataset_describe`.

### C5. Point-in-interval join in `analyze`

The existing macros join intervals to intervals. A common need is to join each point (entity, timestamp) to the
interval (entity, start, end) that contains it.

- Minimum: state in the `analyze` tool description that `ASOF LEFT JOIN` is available, with one example.
- Full: `interval_join(points, intervals, 'entity', 'ts', 'start', 'end', priority := 'col')`. A left join to the
  interval with `start <= ts < end` for the same entity. Output has every point column, every interval column, and
  `n_matches`. When several intervals contain the point, the one with the largest `priority` value is returned;
  without `priority`, the latest `start`. A point with no interval is kept with nulls and `n_matches = 0`.

### C6. Named entity sets

Lists of entity ids are reused across conversations for weeks. `entity_set_save(name, ids, note)`,
`entity_set_get(name)`, `entity_set_list()`: project-scoped, versioned (a save under an existing name adds a
version). `dataset_find` and `missing` accept `"@name"` where they take an entity list. Readable by a spawned
process at `GET $ZIYA_DATASET_URL/entity-sets/{name}`.

### C7. One hint at job exit

When a job exits and tabular files newer than the job's start exist under its working directory that were not in
`outputs`, add one line to the job result: the paths (up to 5) and "declare these in `outputs` to register them".
A hint only. Never a failure.

## 6. Dataset metadata (new optional fields on the dataset record)

Supplied by a `.meta.json` sidecar (C1), by `register` (C3), or by new optional arguments to `dataset_register`.

| Field | Type | Meaning |
|---|---|---|
| `label` | string | What the rows are, in the writer's words. Free text, used for search. Example: `"orders.daily_totals"`. |
| `time_col` | string | Column holding the row's time. |
| `entity_col` | string | Column holding the entity id. |
| `key` | list of strings | Columns that identify a row. Makes the dataset keyed. |
| `partition` | string | Column or expression to partition by. Default: UTC day of `time_col`. |
| `covers` | list of `{t0, t1, entities, provisional}` | See section 4. Times are ISO 8601 UTC. |
| `producer` | object | Free-form: script path, script hash, query template hash, parameters. Stored, not interpreted. |

Ziya computes and stores, without being told: row count, columns and types, and, when the columns are named,
min and max of `time_col` and the distinct count of `entity_col`.

## 7. HTTP interface, version 1

Base: `$ZIYA_DATASET_URL`. Header: the ledger's scope header with `$ZIYA_LEDGER_SCOPE`. All bodies and replies are
JSON. Every reply carries `"protocol": 1`.

| Call | Request body | Reply |
|---|---|---|
| `POST /register` | `{path, name?, format?, meta?}` (`meta` as in section 6) | `{id, name, row_count, keyed}` |
| `POST /append` | `{name, path, cover?}` | `{id, rows_in, rows_added, rows_replaced}` |
| `POST /coverage` | `{name}` | `{covers: [...], partitions: [{partition, rows, t_min, t_max, entities}]}` |
| `POST /missing` | `{name, t0, t1, entities}` | `{missing: [{t0, t1, entities}], known: bool}` (`known` false when the name does not exist; then `missing` is the whole request) |
| `POST /find` | `{label?, columns?, window?, entities?, limit?}` | `{hits: [{id, name, label, covered, uncovered}]}` |
| `GET /entity-sets/{name}` | | `{name, version, ids}` |

Errors: 400 malformed, 403 scope or path refused, 404 unknown name on `append` or `coverage`, 409 column mismatch.
`register` with a `name` that already exists as a keyed dataset is an error; use `append`.

## 8. Reference client and acceptance tests

This client is the test fixture. It uses only the standard library and does nothing when Ziya is absent.

```python
import json, os, urllib.request

def ziya_datasets(call, **body):
    """POST to the dataset interface of the Ziya that spawned this process. None when there is none."""
    base = os.environ.get("ZIYA_DATASET_URL")
    if not base:
        return None
    req = urllib.request.Request(base.rstrip("/") + "/" + call, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "x-ziya-ledger-scope": os.environ.get("ZIYA_LEDGER_SCOPE", "")})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)
```

Fixture data: a script `gen.py DAY ENTITY...` that writes `out_<DAY>.parquet` with columns `entity` (string),
`ts` (timestamp, one row per entity per minute of that UTC day) and `value` (float). Entity `e9` gets no rows.

| # | Test | Passes when |
|---|---|---|
| T1 | `job_start("python3 gen.py 2026-01-01 e1 e2", outputs=["out_2026-01-01.parquet"])` | The job result lists a dataset id. `analyze` reads it by that id. Its record shows `source.kind = "job"` and the job id. No `dataset_register` call was made. |
| T2 | `dataset_list(name="out_2026", limit=5)` in a project with thousands of datasets | At most 5 entries and a total count; the result is under 20 KB. |
| T3 | A job prints `sorted(k for k in os.environ if k.startswith("ZIYA_DATA"))` | `ZIYA_DATASET_URL` is present in a job, in the shell tool and in a Task Card block. |
| T4 | A script calls `register` on `out_2026-01-01.parquet` with `name = "t_minute"` and `meta = {label: "t.minute", time_col: "ts", entity_col: "entity", key: ["entity", "ts"]}`, then `append` of the same file | `register` replies `keyed: true` and the file's row count. The append replies `rows_added = 0`, and `row_count` is unchanged. |
| T5 | `append` 01-01 for `e1, e2` with cover `{t0: 01-01, t1: 01-02, entities: [e1, e2]}`; then `missing(t0: 01-01, t1: 01-03, entities: [e1, e2, e3])` | `missing` is `[{01-02..01-03, [e1, e2]}, {01-01..01-03, [e3]}]` in some order. |
| T6 | `append` with cover entities `[e9]` and a file with no `e9` rows; then `missing` for `e9` on that day | `missing` is empty: a cover with no rows counts. |
| T7 | `append` with `provisional: true` for 01-02; `missing` over 01-02; `append` again for 01-02 with changed `value` and `provisional: false` | First `missing` returns 01-02. After the second append, row count for 01-02 is unchanged, values are the new ones, `missing` is empty. |
| T8 | `append` a file with an extra column | HTTP 409; the dataset is unchanged. |
| T9 | Conversation A does T4 and T5. A new conversation B, with no shared history, calls `dataset_find(label="t.minute", window=[01-01, 01-03], entities=[e1, e2])` | One hit, `t_minute`, with covered = 01-01 and uncovered = 01-02 for `e1, e2`. |
| T10 | The client above run with `ZIYA_DATASET_URL` unset | Returns `None`; the script's output files are identical. |
| T11 | `analyze` with a point table and an interval table where one point lies in two intervals | With `interval_join(..., priority := 'p')`: one row for that point, `n_matches = 2`, the interval with the larger `p`. |
| T12 | A job writes `extra.csv` and does not declare it | The job result carries the one-line hint naming `extra.csv`. The job's exit status is unchanged. |

## 9. Why: measurements from one project (background only)

One project, six days, taken from its own query log and file tree. No action depends on these numbers.

| Measure | Value |
|---|---|
| Queries issued by spawned scripts | 882,268, returning about 10.4 billion rows over 563 query-hours |
| Served from the scripts' own query cache (keyed on statement text) | 2.3 %; 70 % of those within an hour of the first run |
| Executed statements whose text had never run before | 95.9 % |
| Executed statements belonging to a statement shape that ran 100 times or more (same statement, other time window or entity list) | 73.6 % |
| Scripts written in 12 days that fetch rows | 11,645 |
| Scripts, of 48,609 written in those 12 days, that mention the ledger or any dataset tool | 2 |
| Datasets in the project's store | 11,943, with no way to filter them |

What these say:

1. The same rows are fetched again and again with a different window or entity list. A cache keyed on the statement
   cannot help, because the statement text differs each time. Only a store that knows which window and entities it
   already holds can. That is C4, and it is why coverage is declared per window and entity.
2. The system prompt already tells the model that rows belong in a dataset. Scripts ignore it because a script has
   no way to comply. Where a shorter path was provided elsewhere (a library call for retries), the share of
   scripts with a hand-written retry loop fell from 53 % to 6 % in a month. Provide the path (C1, C3) and it is
   taken.
3. Reuse has to work across conversations, since most scripts come from Task Card lanes and child conversations.
   That is C2.

## 10. Decisions left to the implementer

- Names of the variable, tools, routes and fields.
- Whether keyed datasets share the `ds_` id space or get their own.
- Storage layout and where partitions live.
- Whether `coverage` and `missing` are separate model tools or part of `dataset_describe`.
- The cap on entities stored per cover (suggest storing the list up to 10,000 ids and a count beyond that, with
  `missing` treating an over-cap cover as covering only the entities it can name).
- Retention of datasets created by C1 when the file they point to is deleted.

Please reply with: which of C1 to C7 you will build, the names you chose, and any test in section 8 whose expected
result you think is wrong.
