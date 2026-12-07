/**
 * The last few characters of a string that grows by appending, without
 * reading the string on every append.
 *
 * A stream's text is built with `+=`.  V8 keeps such a string as a tree of
 * its pieces, and any read of its characters (slice, endsWith, a regex)
 * first copies the whole of it into one flat string.  `text.slice(-60)` per
 * content chunk therefore copied the turn per chunk: 18.6 ms and 96 MB at
 * 96 MB of text (flight report of 2026-12-07, one stream of that size).
 *
 * The tracker keeps the tail itself.  `of` reads the string only when it is
 * not the one last seen, which `!==` decides without reading it when the
 * two are the same object or differ in length.
 */
export interface TailTracker {
  /** The last `size` characters of `content`. */
  of(content: string): string;
  /**
   * `content` is the string last passed to `of` (or to this) with `added`
   * appended.  Updates the tail from `added` alone.
   */
  appended(content: string, added: string): void;
}

export function createTailTracker(size: number): TailTracker {
  let source = '';
  let tail = '';
  return {
    of(content: string): string {
      if (content !== source) {
        tail = content.slice(-size);
        source = content;
      }
      return tail;
    },
    appended(content: string, added: string): void {
      tail = (tail + added).slice(-size);
      source = content;
    },
  };
}
