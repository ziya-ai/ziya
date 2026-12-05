/**
 * Structural guard: a mirrored turn's last chunk must not outlive its end.
 *
 * The tab that owns a turn posts its final 'streaming-chunk' and then
 * 'streaming-ended' (chatApi.ts, success path).  A mirroring tab stashes
 * each chunk and writes it into streamedContentMap on the next animation
 * frame.  The end is handled before that frame, so the write landed after
 * the release and put the turn's full text back into the map, where
 * nothing removed it: one copy of every turn the tab mirrored, for the
 * life of the page.  The next send in that conversation then also took the
 * entry for a live stream ("Stream already active").
 *
 * Static for the reason given in streamingEndedEcho.test.ts.
 */
import * as fs from 'fs';
import * as path from 'path';

const CTX = fs.readFileSync(
  path.resolve(__dirname, '..', 'ChatContext.tsx'), 'utf8');

const code = CTX.split('\n').filter(l => !l.trim().startsWith('//')).join('\n');

function slice(startMarker: string, endMarker: string): string {
  const start = code.indexOf(startMarker);
  expect(start).toBeGreaterThan(-1);
  const end = code.indexOf(endMarker, start);
  expect(end).toBeGreaterThan(start);
  return code.slice(start, end);
}

describe('a mirrored chunk that arrives in the same frame as streaming-ended', () => {
  it('is written only while the conversation is still mirrored', () => {
    const chunk = slice('const handleStreamingChunk = (msg: any) => {', 'const handleStreamingState');
    const frame = chunk.slice(chunk.indexOf('requestAnimationFrame(() => {'));
    const guard = frame.indexOf('if (!remoteStreamingIdsRef.current.has(cid)) return;');
    const write = frame.indexOf('setStreamedContentMap(');
    expect(write).toBeGreaterThan(-1);       // the frame still applies chunks
    expect(guard).toBeGreaterThan(-1);
    expect(guard).toBeLessThan(write);
  });

  it.each([
    ['streaming-ended', 'const handleStreamingEnded = (msg: any) => {', 'const handleStreamingProbe'],
    ['streaming-orphaned', 'const handleStreamingOrphaned = (msg: any) => {', "projectSync.on('conversations-changed'"],
  ])('%s releases the mirror mark that guard reads', (_name, start, end) => {
    expect(slice(start, end)).toContain('remoteStreamingIdsRef.current.delete(id);');
  });
});
