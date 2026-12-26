import { applyContinuationRewind } from '../continuationProtocol';

describe('applyContinuationRewind', () => {
    const cutoff = [
        '```diff',
        '+complete line',
        '+partial line ending at `',
    ].join('\n');

    it('removes the incomplete line using the explicit backend line offset', () => {
        expect(applyContinuationRewind(cutoff, { rewind_line: 2 })).toEqual({
            content: '```diff\n+complete line',
            applied: true,
        });
    });

    it('accepts zero as a valid rewind target', () => {
        expect(applyContinuationRewind(cutoff, { rewind_line: 0 })).toEqual({
            content: '',
            applied: true,
        });
    });

    it('rejects invalid or out-of-range offsets without deleting content', () => {
        for (const rewind_line of [-1, 1.5, 99, Number.NaN]) {
            expect(applyContinuationRewind(cutoff, { rewind_line })).toEqual({
                content: cutoff,
                applied: false,
            });
        }
    });

    it('preserves an existing trailing newline when no final line was partial', () => {
        const complete = '```diff\n+complete\n';
        expect(applyContinuationRewind(complete, { rewind_line: 3 })).toEqual({
            content: complete,
            applied: true,
        });
    });
});

// rewind_line counts lines of the model's text in the CURRENT model
// iteration; the browser holds the whole turn, with earlier iterations,
// tool blocks and thinking markers ahead of it.  Cutting the whole turn at
// that line number deleted nearly all of it whenever the cut-off came after
// a tool call.  The server now also sends the text it removed (drop_tail);
// the twin of app/utils/continuation_rewind.py apply_rewind.
describe('applyContinuationRewind with drop_tail', () => {
    const earlier =
        'First I will look at the file.\n\n'
        + '````tool:mcp_run_shell_command|Shell: ls|bash\n$ ls\na.py\nb.py\nc.py\n````\n\n'
        + '\n\n\u27E8THINKING:abc123:0\u27E9\n\n';
    const iteration = '```diff\n+a complete line\n+a line cut off mid-tok';

    it('removes the cut-off line and keeps everything before this iteration', () => {
        const event = { rewind_line: 2, drop_tail: '\n+a line cut off mid-tok' };
        expect(applyContinuationRewind(earlier + iteration, event)).toEqual({
            content: earlier + '```diff\n+a complete line',
            applied: true,
        });
    });

    it('the premise: the line number alone destroys the earlier content', () => {
        const byLine = applyContinuationRewind(earlier + iteration, { rewind_line: 2 });
        expect(byLine.content).toBe('First I will look at the file.\n');
    });

    it('a single partial line takes no newline from what came before', () => {
        expect(applyContinuationRewind(earlier + 'part', { rewind_line: 0, drop_tail: 'part' }))
            .toEqual({ content: earlier, applied: true });
    });

    it('an empty drop_tail changes nothing', () => {
        const content = earlier + 'whole\n';
        expect(applyContinuationRewind(content, { rewind_line: 2, drop_tail: '' }))
            .toEqual({ content, applied: true });
    });

    it('a tail the browser does not hold removes nothing', () => {
        const content = earlier + 'something else';
        expect(applyContinuationRewind(content, { rewind_line: 1, drop_tail: '\n+part' }))
            .toEqual({ content, applied: false });
    });

    it('sendPayload hands the whole event to it, and the server sends the field', () => {
        // eslint-disable-next-line @typescript-eslint/no-var-requires
        const fs = require('fs'); const path = require('path');
        const src = path.resolve(__dirname, '..', '..');
        const api = fs.readFileSync(path.join(src, 'apis', 'chatApi.ts'), 'utf8');
        expect(api).toContain('applyContinuationRewind(currentContent, jsonData)');
        const app = path.resolve(src, '..', '..', 'app');
        // The turn loop moved out of streaming_tool_executor.py (design/stream-loop-decomposition.md);
        // its stream-error phase is what rewinds a cut-off continuation.
        for (const emitter of ['message_stop_handler.py', 'agents/turn_loop/stream_error.py']) {
            const py = fs.readFileSync(path.join(app, emitter), 'utf8');
            const at = py.indexOf("'type': 'continuation_rewind'");
            expect(at).toBeGreaterThan(-1);
            expect(py.slice(at, at + 400)).toContain("'drop_tail':");
        }
    });
});
