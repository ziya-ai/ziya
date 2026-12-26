# File content search service

Status: **implemented 2026-12-24** · Code: `app/utils/search_service.py`,
`app/mcp/tools/search_tools.py` (`file_search`) · Tests:
`tests/test_search_service.py` · Related: `design/job-runner.md` (the
recursive-grep guard, `app/utils/scan_guard.py`).

## Problem

Every content search was a shell command. On a 2.45 TB project the job
records held 1,570 recursive-grep jobs: BSD grep at 1 to 35 MB/s, up to 14
at once on 18 cores, 142 longer than 30 minutes, 33 killed at the 6 h cap
with nothing usable. Lane conversations repeated the same scan over the
same tree, loops ran one full pass per key, and `-o` with `.{0,200}`
context ran at 0.85 MB/s.

Bounding the shell command (`scan_guard`) stops the worst cases. It does
not make a search fast, shared or limited in number. That needs a service.

## What the service does

| Property | How |
|---|---|
| Fast engine, one interface | ripgrep when found on `PATH` or beside Ziya's interpreter (where the PyPI `ripgrep` wheel installs `rg`); otherwise Python `re` over each file. The caller does not choose; the result names the engine |
| One meaning for globs | The service walks the tree itself and hands files to the engine. `include` / `exclude` follow `.gitignore` rules relative to `path`. Symbolic links are not followed, `.git` is not entered, a file with a NUL in its first 8 KB is binary and skipped |
| Limited concurrency | `ZIYA_SEARCH_MAX_CONCURRENT` (default 2) searches run at once on the server, over all conversations and projects. Others wait up to their own `timeout_s`, then get `busy` |
| Time limit | `timeout_s` (default 60, max 900). At the limit the search returns what it found with `complete: false`, `reason: timeout` and the files and bytes it covered |
| No repeats | A search identical to one in flight waits for that result (`shared: true`) |
| Many patterns, one pass | `patterns=[...]` with `fixed` and `by_pattern`: files and matches per pattern, each file's patterns, and the patterns with no match |
| Bounded output | `max_results` rows inline (default 200, max 2,000). Beyond that all rows go to `.ziya/search/s_<id>.jsonl` (kept 7 days), which `analyze` reads. Match lines are cut to about 240 bytes around the match |
| Unchanged directories are not read twice | A completed search keeps a digest per directory (each kept file's name, size, modification time, change time and inode) and each matching file's result. The same search again reads only directories whose digest differs and reuses the rest; the result reports `reused` and `searched` separately. Equality only, no clock comparison. Kept in memory for the last 16 distinct searches, up to 300,000 directories and 200,000 result rows each; `fresh=true` reads everything |
| Walk and read overlap | The walk runs on its own thread and queues batches (1,000 files or 2 GB) for the engine |
| Low priority, all cores | ripgrep runs under `nice -n 10` with `cpu / slots` threads, so it yields to interactive work and otherwise uses the machine |
| Ships with Ziya | `ripgrep` 14.1 from PyPI is a dependency: it has wheels for macOS (x86_64, arm64), Linux (glibc and musl; x86_64, aarch64 and others) and Windows. 15.x is excluded because it publishes wheels for two platforms only and would build from source elsewhere |

## Modes

| `mode` | A result row |
|---|---|
| `files` (default) | `{path}`, plus `patterns` with `by_pattern` |
| `matches` | `{path, line, text}`: one row per matching line |
| `count` | `{path, count}`, most matches first |

## Measured (2026-12-24, 430 MB in 48 CSV files, warm cache, this machine)

| Search | `grep -r` | service, ripgrep | service, Python |
|---|---|---|---|
| 9-way alternation, `-E` | 19.2 s (22 MB/s) | 0.09 s | 1.5 s |
| 68 literal keys (`-F -f`) | 64.0 s (7 MB/s) | 0.23 s, with per-key attribution | 0.21 s |

The file set repeats one 1 MB block, so these are upper bounds for a cold
tree: there the disk sets the rate for any engine.

The same alternation, repeated:

| Run | ripgrep | Python | Read |
|---|---|---|---|
| First | 0.10 s | 1.53 s | 430 MB |
| Repeat, nothing changed | 0.003 s | 0.003 s | 0 |
| Repeat, one file appended to | 0.05 s | 0.19 s | 54 MB (that file's directory) |

## Limits and known gaps

- The Python engine uses one core for matching, and its regular-expression
  syntax differs from ripgrep's in places. A result from it carries a note.
- ripgrep stops reading a file at a NUL after the first 8 KB; the Python
  engine reads on.
- Each search walks the tree again, which is what detects change. There is
  no index: the first run of a new pattern reads every byte.
- Reuse is per identical search and is lost when the server restarts. A
  change to one file makes its whole directory be read again.
- A file rewritten with the same size while its modification time, change
  time and inode all stay the same would be missed. No ordinary write does
  that: the change time cannot be set by a program.
- An agent's `read_deny` rule is checked against `path` only. A denied
  directory below a searched one is still searched.
- `run_shell_command` and `job_start` still accept `grep -r`. The session
  prompt and the `scan_too_large` refusal point to `file_search`.
- An install made before the dependency was added has no `rg` until it is
  upgraded; it uses the Python engine and says so in each result.
- The suite passes against ripgrep 14.1.0 (the pinned wheel's binary, macOS
  arm64) and 15.1.0. The other platforms' wheels were not run.
