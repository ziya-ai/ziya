/**
 * A fenced diff block that holds several files names every one of them.
 *
 * The defect (2026-11-20): a model put three files in one diff fence.  The
 * block has one title bar, filled from the first file, and the per-file
 * header drew only the hunk markers and the Apply button, so the second and
 * third files were shown with no path anywhere.  The title bar was also
 * wrong for the first file: "new file mode" was looked for across the whole
 * block, so a modified file followed by a created one was titled
 * "Create New File", and a first file with no `diff --git` line took the
 * second file's name.
 */

// See diffFileTitle.test.ts for why these two are stubbed.
jest.mock('marked', () => {
    const marked = (s: string) => s;
    Object.assign(marked, {
        parse: (s: string) => s,
        setOptions: () => {},
        use: () => {},
        walkTokens: () => {},
        parseInline: (s: string) => s,
    });
    return { marked, Tokens: {} };
});
jest.mock('uuid', () => ({ v4: () => 'test-uuid' }));

import * as fs from 'fs';
import * as path from 'path';
import {
    diffFileStarts, extractDiffFileTitle, parsedDiffFileTitle,
} from '../MarkdownRenderer';

const MODIFY = [
    'diff --git a/kpop-tri/src/queuing/mod.rs b/kpop-tri/src/queuing/mod.rs',
    '--- a/kpop-tri/src/queuing/mod.rs',
    '+++ b/kpop-tri/src/queuing/mod.rs',
    '@@ -1,2 +1,3 @@',
    ' pub mod bicast_queue;',
    '+pub mod flow_classifier;',
    ' pub mod multi_queue;',
];
const HEADERLESS_MODIFY = MODIFY.slice(1);
const CREATE = [
    'diff --git a/kpop-tri/src/queuing/flow_classifier.rs b/kpop-tri/src/queuing/flow_classifier.rs',
    'new file mode 100644',
    '--- /dev/null',
    '+++ b/kpop-tri/src/queuing/flow_classifier.rs',
    '@@ -0,0 +1,1 @@',
    '+//! Per-CT light/heavy classification of downlink customer flows.',
];
const THIRD = [
    'diff --git a/kpop-tri/src/msg_queues.rs b/kpop-tri/src/msg_queues.rs',
    '--- a/kpop-tri/src/msg_queues.rs',
    '+++ b/kpop-tri/src/msg_queues.rs',
    '@@ -1 +1 @@',
    '-a',
    '+b',
];
const block = (...files: string[][]) => files.flat().join('\n');

describe('diffFileStarts', () => {
    it('finds each file of a block', () => {
        expect(diffFileStarts([...MODIFY, ...CREATE, ...THIRD]))
            .toEqual([0, MODIFY.length, MODIFY.length + CREATE.length]);
    });

    it('counts a first file that has no git line', () => {
        expect(diffFileStarts([...HEADERLESS_MODIFY, ...CREATE]))
            .toEqual([0, HEADERLESS_MODIFY.length]);
    });

    it('is one file for a single diff, with or without a git line', () => {
        expect(diffFileStarts(MODIFY)).toEqual([0]);
        expect(diffFileStarts(HEADERLESS_MODIFY)).toEqual([0]);
        expect(diffFileStarts([])).toEqual([0]);
        // Text before the header belongs to no file.
        expect(diffFileStarts(['', ...MODIFY])).toEqual([1]);
    });

    it('does not count a body line that quotes a git header', () => {
        const quoted = [...MODIFY, '+diff --git a/x b/x', ' diff --git a/y b/y'];
        expect(diffFileStarts(quoted)).toEqual([0]);
    });
});

describe('extractDiffFileTitle on a block with several files', () => {
    it('titles the first file from its own headers only', () => {
        // Control: the created file alone is a creation.
        expect(extractDiffFileTitle(block(CREATE)))
            .toBe('Create New File: kpop-tri/src/queuing/flow_classifier.rs');
        // The defect: its "new file mode" relabelled the file before it.
        expect(extractDiffFileTitle(block(MODIFY, CREATE)))
            .toBe('Modify: kpop-tri/src/queuing/mod.rs');
    });

    it('does not give a headerless first file the second file\'s name', () => {
        expect(extractDiffFileTitle(block(HEADERLESS_MODIFY, CREATE)))
            .toBe('kpop-tri/src/queuing/mod.rs');
    });

    it('a deletion later in the block does not relabel the first file', () => {
        const del = [
            'diff --git a/old.rs b/old.rs', 'deleted file mode 100644',
            '--- a/old.rs', '+++ /dev/null', '@@ -1 +0,0 @@', '-x',
        ];
        expect(extractDiffFileTitle(block(del))).toBe('Delete: old.rs');
        expect(extractDiffFileTitle(block(MODIFY, del)))
            .toBe('Modify: kpop-tri/src/queuing/mod.rs');
    });
});

describe('parsedDiffFileTitle', () => {
    it('names a file of each kind', () => {
        expect(parsedDiffFileTitle({ type: 'modify', oldPath: 'a.rs', newPath: 'a.rs' }))
            .toBe('Modify: a.rs');
        expect(parsedDiffFileTitle({ type: 'add', oldPath: '/dev/null', newPath: 'n.rs' }))
            .toBe('Create New File: n.rs');
        expect(parsedDiffFileTitle({ type: 'delete', oldPath: 'd.rs', newPath: '/dev/null' }))
            .toBe('Delete: d.rs');
        expect(parsedDiffFileTitle({ type: 'rename', oldPath: 'o.rs', newPath: 'p.rs' }))
            .toBe('Rename: o.rs → p.rs');
    });

    it('reads creation and deletion from a null side when the type is wrong', () => {
        expect(parsedDiffFileTitle({ type: 'modify', oldPath: 'dev/null', newPath: 'n.rs' }))
            .toBe('Create New File: n.rs');
        expect(parsedDiffFileTitle({ type: 'modify', oldPath: 'd.rs', newPath: '' }))
            .toBe('Delete: d.rs');
    });

    it('keeps a path that really starts with a/ or b/', () => {
        expect(parsedDiffFileTitle({ type: 'modify', oldPath: 'a/x.rs', newPath: 'a/x.rs' }))
            .toBe('Modify: a/x.rs');
    });

    it('says so when there is no path', () => {
        expect(parsedDiffFileTitle({ type: 'modify', oldPath: '', newPath: null }))
            .toBe('Unknown file');
    });
});

describe('wiring', () => {
    const src = fs.readFileSync(path.join(__dirname, '..', 'MarkdownRenderer.tsx'), 'utf8');

    it('each file of a multi-file block draws its own title, with the path on hover', () => {
        const start = src.indexOf('const renderFile = (file: any, fileIndex: number)');
        expect(start).toBeGreaterThan(-1);
        const header = src.slice(start, src.indexOf('<ApplyChangesButton', start));
        expect(header).toContain('parsedFilesRef.current.length > 1');
        expect(header).toMatch(/title=\{parsedDiffFileTitle\(file\)\}/);
        expect(header).toMatch(/>\{parsedDiffFileTitle\(file\)\}</);
    });

    it('the block title bar counts the files instead of naming only the first', () => {
        const start = src.indexOf('const fileTitle = useMemo(');
        expect(start).toBeGreaterThan(-1);
        const memo = src.slice(start, src.indexOf('[currentContent, extractFileTitle]', start));
        expect(memo).toContain('diffFileStarts(');
        expect(memo).toMatch(/\$\{fileCount\} files/);
        expect(memo.indexOf('diffFileStarts(')).toBeLessThan(memo.indexOf('extractFileTitle(currentContent)'));
    });
});
