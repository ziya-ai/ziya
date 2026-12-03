/**
 * Content check for files whose name says nothing about what they hold.
 *
 * The composer and the message editor attach a file as text when its MIME
 * type or extension is on a known list.  A file with no extension (LICENSE,
 * a captured log) or an extension on no list (.out, .tfvars, .j2) used to be
 * refused as "Unsupported file type" whatever it contained.  This is the last
 * resort for those: read the bytes and attach the file only when all of it
 * is text.
 *
 * Text here means valid UTF-8 (ASCII included) with no control bytes other
 * than the ones text files carry.  UTF-16 fails the check and stays
 * unsupported: the attach path decodes as UTF-8 only.
 */

/** Bytes examined before deciding whether to read the rest of the file. */
export const SNIFF_HEAD_BYTES = 8192;

// C0 controls that occur in text: tab, LF, VT, FF, CR, and the BEL, BS and
// ESC that terminal captures and ANSI-coloured logs contain.  Any other
// byte below 0x20, NUL above all, marks the content as binary.
const TEXT_CONTROL_BYTES = new Set([0x07, 0x08, 0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x1b]);

/**
 * The bytes decoded as UTF-8 when they are text only, otherwise null.
 * `truncated` says the bytes are a prefix of a longer file, so a multi-byte
 * character cut off at the end is not an error.
 */
export function decodeTextOnly(bytes: Uint8Array, truncated = false): string | null {
  if (bytes.length === 0) return null;
  for (let i = 0; i < bytes.length; i++) {
    const b = bytes[i];
    if (b === 0x7f || (b < 0x20 && !TEXT_CONTROL_BYTES.has(b))) return null;
  }
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes, { stream: truncated });
  } catch {
    return null;
  }
}

export type UnknownFileVerdict =
  | { kind: 'text'; text: string }
  | { kind: 'too_large' }
  | { kind: 'not_text' };

async function readBytes(blob: Blob): Promise<Uint8Array> {
  return new Uint8Array(await blob.arrayBuffer());
}

/**
 * Classify a file no name-based rule recognised.
 *
 * The head is checked first, so a large binary is refused after one small
 * read.  A file whose head is text but which exceeds `maxBytes` is reported
 * as too large, not as unsupported.  Otherwise the whole file must pass.
 * A read error rejects; callers treat that as unsupported.
 */
export async function readUnknownFileAsText(file: Blob, maxBytes: number): Promise<UnknownFileVerdict> {
  const headOnly = file.size > SNIFF_HEAD_BYTES;
  const head = await readBytes(headOnly ? file.slice(0, SNIFF_HEAD_BYTES) : file);
  const headText = decodeTextOnly(head, headOnly);
  if (headText === null) return { kind: 'not_text' };
  if (file.size > maxBytes) return { kind: 'too_large' };
  if (!headOnly) return { kind: 'text', text: headText };
  const text = decodeTextOnly(await readBytes(file));
  return text === null ? { kind: 'not_text' } : { kind: 'text', text };
}
