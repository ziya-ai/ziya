/**
 * The hallucination failsafe's code-fence count reads the whole streamed
 * text, so it must not run for every content chunk.
 *
 * Death report of 2026-12-06 (RENDERER_DEATH after 475 min, 30 turns
 * streaming, 14-31 MB of text in flight): the JS heap swung 600-800 MB
 * every 5 s.  `currentContent.match(/^`{3,4}/gm)` ran once per chunk, and
 * V8 flattens the appended string for the regex, so each chunk copied the
 * whole turn (measured: ~4.8 MB allocated per chunk at 5 MB of text).
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = fs.readFileSync(path.resolve(__dirname, '..', 'chatApi.ts'), 'utf8');
const FENCE_SCAN = 'currentContent.match(/^`{3,4}/gm)';

function failsafeBlock(): string {
  const end = SRC.indexOf('// No hallucination detected — safe to add content');
  expect(end).toBeGreaterThan(-1);
  const start = SRC.lastIndexOf('if (contentToAdd) {', end);
  expect(start).toBeGreaterThan(-1);
  return SRC.slice(start, end);
}

describe('the failsafe fence count', () => {
  it('is not computed for every chunk', () => {
    const block = failsafeBlock();
    expect(block).not.toMatch(/const fenceMatches = currentContent\.match/);
    expect(block).not.toContain('if (!insideCodeFence) {');
    const at = block.indexOf(FENCE_SCAN);
    expect(at).toBeGreaterThan(-1);                       // control: the count still exists
    expect(block.split(FENCE_SCAN).length - 1).toBe(1);
    // It is the body of a function, not a value computed up front.
    expect(block.slice(0, at)).toMatch(/const insideCodeFence = \(\): boolean =>\s*\($/);
  });

  it('still keeps a match inside an open code fence from being acted on', () => {
    const block = failsafeBlock();
    const find = block.indexOf('HALLUCINATION_PATTERNS.find(');
    const gate = block.indexOf('if (matchedPattern && !insideCodeFence()) {');
    expect(find).toBeGreaterThan(-1);
    expect(gate).toBeGreaterThan(find);
    expect(block.indexOf('hallucinationDetected = true;')).toBeGreaterThan(gate);
  });
});
