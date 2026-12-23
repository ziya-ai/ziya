/**
 * What a run tile fetches.  Static, like the neighbouring wiring tests.
 *
 * The seams: services/taskRunApi (getRunLineage light, getTaskRun with a
 * validator; unit-tested in taskRunConditional), utils/singleFlight, and
 * the two callers.  Left on the old calls, the tile fetched whole records
 * for its attempt rail (9.4 MB for two attempts) and one whole run per
 * event, all at once.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = path.resolve(__dirname, '..', '..', '..');
const read = (rel: string) => fs.readFileSync(path.join(SRC, rel), 'utf8');

describe('the attempt rail', () => {
  const tile = read('components/TaskCard/TaskCardInlineTile.tsx');

  it('asks for the light lineage', () => {
    const calls = tile.match(/getRunLineage\([^)]*\)/g) ?? [];
    expect(calls.length).toBeGreaterThanOrEqual(1);
    for (const c of calls) expect(c).toMatch(/light:\s*true/);
  });

  it('reads from an attempt only what the light lineage keeps', () => {
    // The rail shows attempt, status, resume kind and progress; progress
    // comes from block statuses and iteration summaries.
    const outcome = read('components/TaskCard/partialOutcome.ts');
    const start = outcome.indexOf('export function progressCounts(');
    const end = outcome.indexOf('\nexport function ', start + 1);
    expect(start).toBeGreaterThan(-1);
    const counts = outcome.slice(start, end);
    expect(counts).toMatch(/run\.block_states/);
    expect(counts).toMatch(/iteration_summaries/);
    expect(counts).not.toMatch(/\.artifact\b|card_snapshot|call_snapshots/);
  });
});

describe('the run snapshot', () => {
  const hook = read('hooks/useTaskRunStream.ts');

  it('is requested one at a time, with the validator of the last body', () => {
    expect(hook).toMatch(/import \{ singleFlight \} from '\.\.\/utils\/singleFlight'/);
    expect(hook).toMatch(/singleFlight\(async \(\) =>/);
    expect(hook).toMatch(/getTaskRun\(projectId, runId, validator\)/);
    // No request outside the single-flight loader.
    expect((hook.match(/getTaskRun\(/g) ?? []).length).toBe(1);
  });

  it('forgets the validator when the snapshot in state is dropped', () => {
    const reset = hook.indexOf('setRun(null);');
    expect(reset).toBeGreaterThan(-1);
    expect(hook.slice(reset, reset + 300)).toMatch(/validator\.etag = null;/);
  });
});
