/**
 * A stream's whole text is not copied per content chunk, nor relayed to
 * other tabs faster than a size-scaled rate.
 *
 * Flight report of 2026-12-07 (RENDERER_DEATH, 71 turns streaming, one of
 * them holding 96.8 MB): the heap swung between 0.9 and 2.5 GB within
 * seconds.  `currentContent.slice(-60)` in the hallucination failsafe ran
 * per chunk and V8 copies an appended string on any read (measured 18.6 ms
 * per chunk at 96 MB); the cross-tab relay posted the whole text every
 * 300 ms.
 */
import * as fs from 'fs';
import * as path from 'path';
import { createTailTracker } from '../contentTail';
import { RELAY_CHARS_PER_SECOND, createStreamRelay, relayInterval } from '../streamRelay';

describe('createTailTracker', () => {
  it('gives the same tail as slicing, across appends', () => {
    const tracker = createTailTracker(60);
    let content = '';
    expect(tracker.of(content)).toBe('');
    for (const piece of ['short', ' text\n', 'x'.repeat(200), '<!-- TOOL_BL', 'é🙂', '']) {
      tracker.of(content);
      content += piece;
      tracker.appended(content, piece);
      expect(tracker.of(content)).toBe(content.slice(-60));
    }
  });

  it('re-reads a string changed some other way, same length included', () => {
    const tracker = createTailTracker(60);
    let content = 'a'.repeat(100);
    expect(tracker.of(content)).toBe('a'.repeat(60));
    content = content.substring(0, 90) + 'b'.repeat(10);          // same length
    expect(tracker.of(content)).toBe(content.slice(-60));
    content = content.substring(0, 20);                            // a rewind
    expect(tracker.of(content)).toBe(content);
    content = '';                                                  // a hold boundary
    expect(tracker.of(content)).toBe('');
  });

  it('does not read the string again when it is the one last seen', () => {
    const tracker = createTailTracker(4);
    let reads = 0;
    const real = String.prototype.slice;
    const spy = jest.spyOn(String.prototype, 'slice').mockImplementation(function (this: string, ...a: any[]) {
      if (this.length > 1000) reads++;
      return real.apply(this, a as [number?, number?]);
    });
    try {
      let content = 'x'.repeat(5000);
      tracker.of(content);
      expect(reads).toBe(1);                                       // control: the first look reads it
      for (let i = 0; i < 50; i++) {
        tracker.of(content);
        content += 'chunk';
        tracker.appended(content, 'chunk');
      }
      expect(tracker.of(content)).toBe('hunk');
      expect(reads).toBe(1);
    } finally {
      spy.mockRestore();
    }
  });
});

describe('chatApi reads the tail from the tracker', () => {
  const src = fs.readFileSync(path.resolve(__dirname, '..', '..', 'apis', 'chatApi.ts'), 'utf8');

  it('the failsafe overlap is not sliced from the whole text', () => {
    expect(src).not.toMatch(/currentContent\.slice\(-\d+\)/);
    expect(src).toContain('const overlapRaw = streamTail.of(currentContent);');
    expect(src).toContain('const streamTail = createTailTracker(60);');
  });

  it('the tail advances with the chunk that is appended', () => {
    const at = src.indexOf('// No hallucination detected — safe to add content');
    expect(at).toBeGreaterThan(-1);
    const block = src.slice(at, src.indexOf('flushStreamedContent();', at));
    const sync = block.indexOf('streamTail.of(currentContent);');
    const add = block.indexOf('currentContent += contentToAdd;');
    const advance = block.indexOf('streamTail.appended(currentContent, contentToAdd);');
    expect(sync).toBeGreaterThan(-1);
    expect(add).toBeGreaterThan(sync);
    expect(advance).toBeGreaterThan(add);
  });
});

describe('the relay slows down for a large stream', () => {
  it('keeps the base interval for ordinary streams', () => {
    expect(relayInterval(0, 300)).toBe(300);
    expect(relayInterval(100 * 1024, 300)).toBe(300);
    expect(relayInterval(96 * 1024 * 1024, 300)).toBe(48_000);
    expect(relayInterval(RELAY_CHARS_PER_SECOND, 300)).toBe(1000);
  });

  it('posts a large stream once per scaled interval and still delivers the latest', () => {
    let t = 0;
    const timers: Array<{ at: number; fn: () => void }> = [];
    const clock = {
      now: () => t,
      setTimeout: (fn: () => void, ms: number) => { timers.push({ at: t + ms, fn }); return timers.length; },
      clearTimeout: () => { },
    };
    const advance = (ms: number) => { t += ms; timers.splice(0).forEach(x => (x.at <= t ? x.fn() : timers.push(x))); };
    const posted: number[] = [];
    const relay = createStreamRelay(c => posted.push(c.length), 300, clock);
    const big = 'x'.repeat(4 * 1024 * 1024);                       // 2 s between posts
    relay.offer(big);
    expect(posted).toEqual([big.length]);                          // the first goes at once
    advance(400); relay.offer(big + 'a');
    advance(400); relay.offer(big + 'ab');
    expect(posted.length).toBe(1);                                 // 300 ms has passed twice
    advance(1300);
    expect(posted).toEqual([big.length, big.length + 2]);          // the latest, once
  });
});
