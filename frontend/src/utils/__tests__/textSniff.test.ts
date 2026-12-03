/**
 * @jest-environment node
 *
 * utils/textSniff: the content check behind attaching a file whose name is
 * on no list.  Node environment because jsdom 16 has neither TextDecoder nor
 * Blob.arrayBuffer; the component-level path is covered in
 * components/__tests__/editSectionAttachments.test.tsx.
 */
import { TextEncoder, TextDecoder as NodeTextDecoder } from 'util';
import { decodeTextOnly, readUnknownFileAsText, SNIFF_HEAD_BYTES } from '../textSniff';

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { Blob: NodeBlob } = require('buffer');
if (!(global as any).TextDecoder) (global as any).TextDecoder = NodeTextDecoder;

const enc = (s: string) => new TextEncoder().encode(s);
const MAX = 5 * 1024 * 1024;
const verdict = (parts: (string | Uint8Array)[], max = MAX) =>
  readUnknownFileAsText(new NodeBlob(parts), max);

describe('decodeTextOnly', () => {
  test('accepts ASCII, UTF-8 and the control bytes text carries', () => {
    expect(decodeTextOnly(enc('plain\nline two\r\n\ttabbed'))).toBe('plain\nline two\r\n\ttabbed');
    expect(decodeTextOnly(enc('héllo – 日本語 🚀'))).toBe('héllo – 日本語 🚀');
    expect(decodeTextOnly(enc('\x1b[31mred\x1b[0m\x07\x08'))).toBe('\x1b[31mred\x1b[0m\x07\x08');
    expect(decodeTextOnly(new Uint8Array([0xef, 0xbb, 0xbf, 0x68, 0x69]))).toBe('hi');
  });

  test('refuses empty content, NUL, other control bytes and invalid UTF-8', () => {
    expect(decodeTextOnly(new Uint8Array(0))).toBeNull();
    expect(decodeTextOnly(enc('a\x00b'))).toBeNull();
    expect(decodeTextOnly(enc('a\x01b'))).toBeNull();
    expect(decodeTextOnly(enc('a\x7fb'))).toBeNull();
    expect(decodeTextOnly(new Uint8Array([0x68, 0xff, 0xfe]))).toBeNull();
  });

  test('refuses common binary headers and UTF-16', () => {
    expect(decodeTextOnly(new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))).toBeNull(); // PNG
    expect(decodeTextOnly(new Uint8Array([0x50, 0x4b, 0x03, 0x04]))).toBeNull();                         // zip
    expect(decodeTextOnly(new Uint8Array([0xff, 0xfe, 0x68, 0x00]))).toBeNull();                         // UTF-16LE
  });

  test('a character cut at the end is an error for a whole file, not for a prefix', () => {
    const cut = enc('abc日').slice(0, 5);
    expect(decodeTextOnly(cut)).toBeNull();
    expect(decodeTextOnly(cut, true)).toBe('abc');
  });
});

describe('readUnknownFileAsText', () => {
  test('small text is returned decoded', async () => {
    expect(await verdict(['small text\n'])).toEqual({ kind: 'text', text: 'small text\n' });
  });

  test('binary is not text', async () => {
    expect(await verdict([new Uint8Array([0, 1, 2, 3])])).toEqual({ kind: 'not_text' });
  });

  test('multi-byte characters straddling the head boundary do not fail the check', async () => {
    const long = '日'.repeat(10000) + '\nEND';
    expect(enc(long).length).toBeGreaterThan(SNIFF_HEAD_BYTES);
    expect(SNIFF_HEAD_BYTES % 3).not.toBe(0);
    expect(await verdict([long])).toEqual({ kind: 'text', text: long });
  });

  test('a text head followed by binary is not text: the whole file must pass', async () => {
    expect(await verdict(['x'.repeat(20000), new Uint8Array([0])])).toEqual({ kind: 'not_text' });
  });

  test('text over the limit is too large; binary over the limit is still not text', async () => {
    expect(await verdict(['x'.repeat(20000)], 10000)).toEqual({ kind: 'too_large' });
    expect(await verdict([new Uint8Array(20000)], 10000)).toEqual({ kind: 'not_text' });
  });

  test('a large binary costs one head read, not a whole-file read', async () => {
    const big = new NodeBlob([new Uint8Array(1 << 20)]);
    const reads: number[] = [];
    const spy: any = {
      size: big.size,
      slice: (a: number, b: number) => {
        const part = big.slice(a, b);
        return { size: part.size, arrayBuffer: () => { reads.push(part.size); return part.arrayBuffer(); } };
      },
      arrayBuffer: () => { reads.push(big.size); return big.arrayBuffer(); },
    };
    expect(await readUnknownFileAsText(spy, MAX)).toEqual({ kind: 'not_text' });
    expect(reads).toEqual([SNIFF_HEAD_BYTES]);
  });

  test('a read failure rejects, so the caller can report the file as unsupported', async () => {
    const unreadable: any = { size: 10, arrayBuffer: () => Promise.reject(new Error('is a directory')) };
    await expect(readUnknownFileAsText(unreadable, MAX)).rejects.toThrow('is a directory');
  });
});
