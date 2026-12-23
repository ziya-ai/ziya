/**
 * The deck lists runs as heads, one request at a time.
 *
 * Static, like the neighbouring deck wiring tests: the library needs the
 * project, chat and fetch contexts to mount.  What is pinned here is the
 * seam between services/taskRunApi (unit-tested in taskRunListSummary) and
 * the three places the deck fetches the project's runs.  Any one of them
 * left on the plain list brings back the failure: every run record of the
 * project, in full, on open and every 4 s (page deaths of 2026-12-16 and
 * 2026-12-21).
 */
import * as fs from 'fs';
import * as path from 'path';

const DIR = path.resolve(__dirname, '..');
const read = (f: string) => fs.readFileSync(path.join(DIR, f), 'utf8');
const library = read('TaskCardsLibrary.tsx');

/** Argument text of every listTaskRuns(...) call in the deck. */
function listCalls(): string[] {
  const out: string[] = [];
  const re = /listTaskRuns\(([^)]*)\)/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(library)) !== null) out.push(m[1]);
  return out;
}

describe('the deck fetches run heads', () => {
  it('every run-list fetch in the deck asks for the summary', () => {
    const calls = listCalls();
    // reload, the live poll and refreshRuns.
    expect(calls.length).toBeGreaterThanOrEqual(3);
    for (const args of calls) expect(args).toMatch(/summary:\s*true/);
  });

  it('the live poll skips a tick while the last request is unanswered', () => {
    const start = library.indexOf('const runsLive = hasLiveRuns(runIndex);');
    expect(start).toBeGreaterThan(-1);
    const end = library.indexOf('}, 4000);', start);
    expect(end).toBeGreaterThan(start);
    const poll = library.slice(start, end);
    expect(poll).toContain('listTaskRuns(');          // this is the poll
    expect(poll).toMatch(/if \(inFlight\) return;/);
    expect(poll).toMatch(/inFlight = true;/);
    expect(poll).toMatch(/finally\s*\{\s*inFlight = false;/);
  });

  it('what the deck reads from a listed run is in a head', () => {
    // A head has a run's top-level scalar fields only.  The two consumers
    // of the list are deckRunIndex and buildRunEntries; neither may start
    // reading a body from it.  (The rest of deckRunPaneModel reads
    // block_states from the run pane's own single-run fetch, not the list.)
    const model = read('deckRunPaneModel.ts');
    const start = model.indexOf('export function buildRunEntries(');
    expect(start).toBeGreaterThan(-1);
    const end = model.indexOf('\nexport function ', start + 1);
    expect(end).toBeGreaterThan(start);
    const consumers = read('deckRunIndex.ts') + model.slice(start, end);
    expect(consumers).toMatch(/\.status\b/);           // they do read the list
    expect(consumers).toMatch(/\.created_at\b/);
    expect(consumers).not.toMatch(/\.(block_states|artifact|card_snapshot|call_snapshots|progress_notes)\b/);
    // The pane's run is the single-run stream, which stays a full record.
    expect(read('DeckRunPane.tsx')).toMatch(/useTaskRunStream\(projectId, runId \?\? undefined\)/);
  });
});
