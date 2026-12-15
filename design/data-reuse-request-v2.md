# Data reuse in Ziya: status of the 2026-11-02 requests and what is still needed

Written 2026-12-11 from the netscan project (`/Users/dcohn/netscan`). Reader: the Ziya harness development model.
This document stands alone. It replaces `data_reuse_endemic.md` (2026-11-02) as the request to act on; that file and
`kuiper_telemetry_connector_guidance.md` (the request to the connector skill's authors) are in the same directory.

> **Superseded on 2026-12-11 23:35 PST by `design/dataset-store-request-v3.md`**, which restates the request for
> generic Ziya only (v3-C1 to v3-C7) and says to disregard this document's H1 to H8, netscan and telemetry-skill
> framing. Kept for the measurements in sections 4 and 8.
>
> Saved verbatim into this repository on 2026-12-11 as the requirements source for `design/data-reuse-spec.md`
> pass 8. The earlier request is `design/data-reuse-endemic.md`; the connector guidance is
> `design/kuiper-telemetry-connector-guidance.md`. Section 3's status table was measured against the internal
> build `0.9.5.0.post22` (published 2026-12-08), which predates slice 1 (commit `8b9683cf`, 2026-12-09); see
> `design/data-reuse-spec.md` §0.5 for the status against the tree.

## 1. Summary

- On 2026-11-02 this project asked for eight harness changes (H1 to H8) so that telemetry rows pulled in one
  conversation are found and reused by the next. None is fully in place. Two are partly in place.
- The connector skill (kuiper-telemetry) took most of its own list: sliced pulls, retry, a "still filling" rule and
  no cache write on a bypassed query. Script hygiene improved with it.
- Reuse did not improve. On 2026-12-07 to 12-12, 2.3 % of 882,268 logged queries were served from a cache, and 70 %
  of those hits came within an hour of the result being stored.
- Two findings change the design:
  1. **A cache keyed on SQL text cannot deliver reuse.** 95.9 % of the 758,748 executed statements were unique texts,
     yet 73.6 % of them belong to 1,316 statement shapes that each ran 100 times or more. The same question is asked
     again with another window or another terminal list. Reuse has to be keyed on what was pulled (source table,
     entity, time), not on the statement.
  2. **The process that produces the rows cannot reach the dataset store.** Nearly all rows are pulled by scripts
     run through `job_start` or the shell tool. `dataset_register`, `analyze` and `store_output` are model tools, and
     the local HTTP API for datasets is read-only. A spawned process can record a ledger claim and nothing else.
- Smallest set of changes that would move the numbers, in order: register a job's declared tabular outputs as
  datasets with lineage and coverage (section 5, R1); filters and search on the dataset list (R2); a write endpoint
  for spawned processes that follows the existing `ZIYA_LEDGER_URL` convention (R3); keyed append with coverage and
  a "what is missing" query (R4).

## 2. Context the reader needs

**The work.** Network investigations over Kuiper telemetry: packet loss per customer terminal (CT), per satellite,
per contact. Sources are ClickHouse behind a Grafana proxy (the bulk), plus Atlas, Druid, Athena and CloudWatch.
A typical question needs 4-second or 20-second bins for tens to hundreds of CTs over hours to weeks, then joins to
contact legs and software versions.

**The connector.** The kuiper-telemetry skill (`~/.ziya/skills/kuiper-telemetry/scripts/`) ships with the Kuiper AI
capabilities package, not with Ziya, and is used from other harnesses. It must work with no Ziya present. Its
helpers (`graf_q.q`, `graf_q.q_sliced`, `slice_q.py`, `keyid_loss.py`, `atlas_q`, `druid_q`, `athena_q`, `cw_q`)
cache results by SQL hash under `$ATLAS_METRICS_CACHE` and write one line per query to a query log
(`<cache dir>/qlog/<UTC day>.jsonl`).

**How rows are produced today.**

```mermaid
flowchart LR
  M["Model writes a script"] --> J["job_start or shell tool"]
  J --> S["Script calls the skill's helpers"]
  S --> CH[("ClickHouse and other sources")]
  S --> F["CSV or parquet in the project tree"]
  S --> C["Skill cache keyed on SQL text"]
  F -. "only if the model later calls dataset_register by hand" .-> D["Ziya dataset store"]
  D --> A["analyze, ledger, charts"]
```

The dotted edge is the gap. The solid path on the left is where 758,748 queries and about 10.4 billion returned
rows went in six days. The store on the right sees a file only when the model registers it afterwards, and then
with no record of which table, window or entities it covers.

**Scale.** By modification date, 11,645 scripts that query through the connector were written under the project
between 2026-11-30 and 12-11 (364 in the week of 10-26 to 11-02). Many come from Task Card lanes and child
conversations, which is why reuse across conversations matters more than reuse within one.

## 3. Status of the 2026-11-02 harness requests

Checked 2026-12-11 against Ziya 0.9.5.0.post22, by calling the tools and probing spawned processes.

| Request | State | How it was checked |
|---|---|---|
| H1 `dataset_pull`: sliced, retried pull into a dataset | Not done | No such tool. Slicing and retry now exist in the skill (`q_sliced`). |
| H2 Partitioned, keyed datasets with append, dedupe and coverage | Not done | `dataset_register` takes one file or one set of records; no append, key or partition argument. `analyze` results do carry SQL and input hashes. |
| H3 `dataset_find` by table, window and entities | Not done | `dataset_list(all_conversations=true)` returned 11,943 datasets in a 5.08 MB response. It has no filter, search or limit. |
| H4 `interval_join` and `asof_join` macros in `analyze` | Partial | `interval_join(...)` is refused as a table function that is not allowed. DuckDB's native `ASOF LEFT JOIN` runs in `analyze`; the tool description does not say so. |
| H5 Named entity sets | Not done | No tool. |
| H6 Job runner environment; cache ownership and retention | Partial | A job runs under a clean interpreter (no Ziya path on `sys.path`; the scrub line fell from 5.5 % to 0.1 % of scripts). Nothing at harness level shows or bounds disk used by spawned processes. |
| H7 Advisory lint on scripts the model writes | Not done | A script with five of the listed anti-patterns drew no hint from `file_write` or from `job_start`. |
| H8 Data-sink protocol for connector skills | Not done | No sink variable is set. Spawned processes get `ZIYA_LEDGER_URL` (jobs also `ZIYA_JOB_ID`; the shell tool also `ZIYA_LEDGER_SCOPE`). The local API has `POST /api/ledger/{record,query,render,verify}` but only `GET` and `DELETE` under `/api/datasets`. |

What the skill delivered since, which the harness can build on:

- `q_sliced(template, t0, t1, step_min, params, windows=..., workers=, budget_s=)`: clock-aligned slices, one retry
  policy, a cut-result check, and `windows=` to run only the windows a store says are missing.
- `nocache=True` neither reads nor writes the cache. `nocache=None` with `until=` decides from the window's end.
- `settle_seconds(source)` and `LAG_S`: a window that ended less than 3 hours ago is never cached. The settle
  horizon itself is still unset (`None`) pending the data owners, so older windows are cached for 7 days.
- A query log with every statement, its rows, seconds, cache outcome, calling command and working directory.

Not delivered by the skill: typed or columnar results, a sink adapter, `--capabilities`, and window or parameter
fields in the query log for ClickHouse (see section 6).

## 4. What the measurements say now

All from the skill's query log in the default cache directory, 2026-12-07 to 12-12, unless a row says otherwise.

| Measure | Value |
|---|---|
| Queries logged | 882,268 |
| Served from cache | 20,206 (2.3 %) |
| Executed | 758,748, taking 563.4 query-hours and returning about 10.4 billion rows |
| Executed and stored in the cache | 249,850 |
| Stored results that were read back at least once | at most 5.9 % |
| Cache hits within 1 hour of the store | 14,135 (70 %) |
| Cache hits on a result more than a day old | 344 |
| Executed statements with a text not seen before | 727,789 (95.9 %) |
| Executed statements identical to an earlier executed one | 30,959 (4.1 %), 17.4 query-hours |
| Statement shapes (literals and numbers removed) | 26,816 |
| Shapes run 100 times or more | 1,316, holding 73.6 % of executed statements and 75.5 % of query time |
| Nightly run caches on disk (project tree) | 383 GB (about 110 GB on 2026-11-02) |
| Nightly loss-census runs 12-05 to 12-08 | 8,792 results stored, 142 cache hits (1.6 %) |

Script patterns, share of scripts that query through the connector, by modification date:

| Pattern | 10-26 to 11-02 (364 scripts) | 11-30 to 12-11 (11,645 scripts) |
|---|---|---|
| Own retry loop around the query call | 53.3 % | 6.2 % |
| Own time-slice loop | 33.2 % | 7.9 % |
| Uses `q_sliced`, `slice_q` or `keyid_loss` | 0.8 % | 29.1 % |
| Passes `nocache=True` | 50.0 % | 45.7 % |
| `pd.to_numeric` on results | 19.5 % | 16.2 % |
| Mentions the ledger or a dataset tool | 1 script of 2,380 | 2 scripts of 48,609 |

Reading:

1. Where the skill gave a shorter path (slicing, retry), the scripts took it within weeks. Where the instruction
   exists with no primitive behind it ("rows belong in a dataset"), nothing changed: 2 of 48,609 scripts touch the
   ledger or datasets.
2. The cache is a same-session convenience. It does not carry results between conversations, and it cannot: the
   statements differ in their literals, so the hash differs.
3. The repeated work is in the shapes. A store that knows "table T, measure set M, these CTs, these hours are
   already here" would let a new script pull only what is missing. A statement cache never can.
4. Dead writes moved. Bypassed queries no longer write, but default caching inside nightly run directories now
   holds 383 GB that is read back 1.6 % of the time. That is a skill default plus a project shim, not a harness
   defect; the harness can remove the reason for it by providing the store (R1 to R4).

## 5. Requests, in priority order

Each has a minimum version that is useful by itself, and a test.

### R1. Register a job's declared tabular outputs as datasets (new; smallest change with the largest reach)

`job_start(outputs=[...])` already hashes each declared output into the evidence ledger when the job exits.
Extend it: a declared output that is CSV, TSV, JSONL or parquet becomes a dataset, with lineage (job id,
conversation, command, script path and hash, exit code) and no script change.

- Minimum: registration plus lineage. The file stays where the job wrote it; the dataset points to it.
- Next: optional metadata supplied at `job_start` or in a sidecar `<output>.meta.json` the script writes:
  `{source, table, template_sha, t0, t1, time_col, entity_col, key: [...]}`. This is the coverage record R2 and R4
  search on.
- Test: a job that writes `out.parquet` and declares it appears in the dataset list with its job id, and
  `analyze` can read it by dataset id without a `dataset_register` call.

### R2. Make the dataset list searchable (was H3)

`dataset_list` should take `name` (substring or regex), `columns` (must contain), `source_path_prefix`,
`conversation_id`, `since`, `kind` (file, records, analyze) and `limit`, and return newest first. Then add
`dataset_find(table=, window=[t0, t1], entities=[...] or entity_set=)` over the coverage metadata of R1, ranked
by overlap, returning what is covered and what is not.

- Minimum: the filters and a default limit. An unfiltered call must not return 5 MB.
- Test: "Key-ID 4-second bins, Brewster CTs, 2026-12-08" returns the datasets that hold them, with the hours and
  CTs each one covers, in one call and under 20 KB.
- Prompt change once this exists: in "Working with data", add "before a pull, call `dataset_find`".

### R3. A dataset write path for spawned processes (was H8)

Follow the convention already in place for the ledger. Set `ZIYA_DATASET_URL` beside `ZIYA_LEDGER_URL` in every
process the harness spawns (shell tool, jobs, Task Card lanes), authorised by the same scope token. Version it.

Version 1, deliberately small, JSON over HTTP so a connector needs only the standard library:

| Call | Body | Returns |
|---|---|---|
| `POST /register` | `path`, `name`, optional metadata as in R1 | dataset id |
| `POST /append` | dataset id or name, `path`, `partition` | rows added, rows already present |
| `POST /coverage` | dataset id or name | per partition: time range, entities, rows |
| `POST /missing` | name, `t0`, `t1`, `entities` | windows and entities not yet present |

Requirements that come from the connector being shared with other harnesses:

- The variable's absence must change nothing. The skill then keeps its own local files.
- Publish the protocol as a one-page spec and a stub server, so another harness can implement the same four calls.
- The name `ZIYA_DATA_SINK` in the 2026-11-02 documents was a guess. Whatever name the harness chooses, state it;
  the skill request will be updated to match.
- Test: with the variable set, a script calls `/register` and the dataset is visible to `dataset_find`. With it
  unset, the same script produces the same rows and files.

### R4. Keyed, partitioned append with coverage (was H2)

A dataset may declare `key` columns and a `partition` column (UTC day is the right default for telemetry).

- `append` dedupes on the key, so pulling an overlapping window again adds nothing.
- `dataset_describe` reports coverage per partition and which partitions ended less than the source's lag ago
  (the skill exposes `LAG_S` and `settle_seconds`; an unknown source counts as never settled).
- `missing` (R3) is the query that turns "pull seven days" into "pull the three hours and one CT that are new".
  The skill's `q_sliced(windows=...)` already accepts that answer.
- Test: appending the same slice twice leaves the row count unchanged; `missing` over a window half covered
  returns exactly the uncovered half.

### R5. Point-in-interval join in `analyze` (was H4)

The existing `intervals_*` macros join intervals to intervals. Telemetry needs a point joined to the interval that
contains it: which contact leg served this CT in this 4-second bin.

- Minimum: say in the `analyze` description that `ASOF LEFT JOIN` is available, with one example.
- Full: `interval_join(points, intervals, 'entity', 'ts', 'start', 'end', priority := 'col')`, a left join to the
  containing interval with an `n_matches` column so ambiguity is visible, and the choice among several matches
  named in the call. Five scripts implemented this with three different rules on 2026-11-01.
- Test: a point inside two overlapping intervals returns one row with `n_matches = 2` and the interval chosen by
  `priority`.

### R6. Named entity sets (was H5)

`entity_set_save(name, ids, kind, note)`, `entity_set_get(name)`, versioned, listed with datasets, accepted as
`@name` by `dataset_find` and readable by spawned processes through R3. Rosters of terminals are reused for weeks
and today live in script literals; 26 recent scripts still recover one by parsing another script's source.

### R7. Advisory lint (was H7)

A one-line hint, never a block, when `file_write` or `job_start` sees a Python script that:

- passes `nocache=True` for a window with fixed past bounds ("use `until=` or `q_sliced`");
- wraps the query call in its own `for ... try ... sleep` loop ("the helper retries");
- rewrites a shared SQL constant with `.replace(` ("use the function's parameter");
- reads a list out of another script's source;
- writes CSV or parquet that the job did not declare in `outputs` (this one feeds R1).

Every one of these was written while the prompt already said not to.

### R8. Disk and retention visibility (rest of H6)

A harness-level view of disk used under the project by job journals (`.ziya/jobs`, 1.3 GB here) and by files that
jobs wrote, with a retention setting for journals. The 383 GB of skill cache is outside the harness's control and
is not asked for here.

### Dropped: H1 `dataset_pull`

Slicing, retry and the "still filling" rule now live in the connector, which knows its sources. With R3 and R4 the
harness supplies only the answer to "what is missing"; a separate pull tool would duplicate the skill.

## 6. What the connector skill still owes (for coordination, not for the harness to build)

- A sink adapter that calls R3 when the variable is set and writes local parquet with a coverage sidecar when it
  is not.
- Window, parameter and template-hash fields in the query log for sliced ClickHouse runs. The CloudWatch helpers
  log `t0` and `t1`; the ClickHouse path, 446,917 of the log lines on two sampled days, logs neither, so the log
  cannot serve as a coverage catalogue as it stands.
- Typed or columnar output (rows are still dicts), `--capabilities`, and confirmed settle horizons.
- A separate location for ad-hoc and run caches, and pruning of the query log (2.3 GiB in six days).

## 7. End-to-end acceptance

1. Conversation A pulls Key-ID 4-second bins for 64 CTs for 2026-12-08 through a job. Conversation B, started
   later with no shared history, asks for the same CTs for 12-08 and 12-09. B finds A's rows with one
   `dataset_find` call and its job queries only 12-09.
2. Re-running a pull that crashed queries only the windows `missing` returns.
3. A connector script run under another harness, with no Ziya variable set, returns the same rows.
4. The bin-to-leg join is written once per analysis, in SQL, and names its rule.
5. Share of queries served from a store or cache, measured from the skill's query log over a week, rises from
   2.3 %. The shape analysis in section 4 says about three quarters of executed statements are candidates.

## 8. Evidence and caveats

| Figure | Source |
|---|---|
| Cache use per day, 12-07 to 12-12 | dataset `ds_ea48e67ba1a69635` over the six query-log day files in `/tmp/atlas-metrics-cache-dcohn/qlog/`; ledger claim `reuse_audit_1211.default_cache_hit_pct` |
| Age of cache hits | dataset `ds_7c335453e0f2a7d7` |
| Unique texts and exact repeats | dataset `ds_edc31f8f2dc46b88` |
| Statement shapes | dataset `ds_3c6a011fafad4ce7` |
| Query-log fields per source | dataset `ds_a8c2d0e1d38e13aa` (12-08 and 12-11 only) |
| Nightly run caches | dataset `ds_4a2b8c666d6082a0`; `du` over `lc/runs/*/cache` and `runs/*/cache`; claim `reuse_audit_1211.run_cache_gb` |
| Script patterns | `/tmp/reuse_audit/cohort.py`, output `/tmp/reuse_audit/cohort.csv`; claim `reuse_audit_1211.own_retry_loop_pct_1130_1211` |
| Tool and API state | direct calls on 2026-12-11; `openapi.json` of the local server; job `job_4465d672bcc4` (environment), `job_129db33037c7` (lint probe) |

Caveats:

- The query log covers the default cache directory only. Queries run with the cache pointed at a nightly run
  directory are logged there and are counted only in the run-cache row.
- The log stores at most 4,000 characters of each statement; 182,412 ClickHouse statements on two sampled days
  were longer (mean 6,074). Shapes were formed from the stored part, so statements that differ only after 4,000
  characters fall into one shape, and the shape count is a lower bound.
- "Read back at most 5.9 %" sums distinct results per age bucket, so a result hit in two buckets counts twice.
- Script counts are by file modification time under the project tree and include scripts written by Task Card
  lanes and copies.
- A cache hit within the same session is counted as reuse here; the cross-conversation share is smaller than 2.3 %.
- The other items of `audit_2026-11-05.md` (run resumption, credential horizon, run visibility, table lineage)
  were not re-checked for this document.
