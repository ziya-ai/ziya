/**
 * The composer attaches a file with an unrecognised name when its content
 * is text only.
 *
 * Seam under test: utils/textSniff is unit-tested and EditSection is tested
 * mounted; what can go missing here is the connection, a file with no known
 * type still pushed straight to "Unsupported file type" without the content
 * check.  Static wiring assertions, as in audioFileTranscriptionWiring.test.ts.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = fs.readFileSync(path.join(__dirname, '../SendChatContainer.tsx'), 'utf8');

function ingestFiles(): string {
  const start = SRC.indexOf('const ingestFiles = useCallback');
  expect(start).toBeGreaterThan(-1);
  const end = SRC.indexOf('}, [supportsVision, processImageFiles, isTextFile', start);
  expect(end).toBeGreaterThan(start);
  return SRC.slice(start, end);
}

describe('composer: unrecognised file names are checked by content', () => {
  test('the classifier sends an unrecognised file to the content check, not to unsupported', () => {
    const fn = ingestFiles();
    const classify = fn.slice(fn.indexOf('for (let i = 0'), fn.indexOf('// Handle image files'));
    expect(classify).toMatch(/isTextFile\(file\)/);            // the section is the classifier
    expect(classify).toMatch(/unknownFiles\.push\(file\)/);
    expect(classify).not.toMatch(/unsupported\.push/);
  });

  test('the content check runs with the text size limit and attaches through the text path', () => {
    const fn = ingestFiles();
    expect(SRC).toMatch(/import \{ readUnknownFileAsText \} from '\.\.\/utils\/textSniff'/);
    expect(fn).toMatch(/for \(const file of unknownFiles\)/);
    expect(fn).toMatch(/readUnknownFileAsText\(file, MAX_TEXT_SIZE\)/);
    expect(fn).toMatch(/verdict\.kind === 'text'\) attachText\(file, verdict\.text\)/);
    expect(fn).toMatch(/verdict\.kind === 'too_large'\) warnTooLarge\(file\)/);
  });

  test('the content check comes after known text files and before the unsupported warning', () => {
    const fn = ingestFiles();
    const known = fn.indexOf('for (const file of textFiles)');
    const unknown = fn.indexOf('for (const file of unknownFiles)');
    const warning = fn.indexOf('Unsupported file type');
    expect(known).toBeGreaterThan(-1);
    expect(unknown).toBeGreaterThan(known);
    expect(warning).toBeGreaterThan(unknown);
  });
});
