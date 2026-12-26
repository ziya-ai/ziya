/**
 * Export with "Include tool calls" off: tool calls and their output are
 * removed from message content (utils/stripToolBlocks.ts).
 *
 * The inputs are built with the helpers that write tool blocks into a
 * message (toolGroupDisplay), so a change to what is stored fails here
 * instead of leaking tool output into an export.
 */
import { stripToolBlocks, stripToolBlocksFromMessages } from '../stripToolBlocks';
import { appendGroupEnd, groupEndDisplay, groupMarker, groupStartDisplay } from '../toolGroupDisplay';

const F = '````';
const fence = (name: string, body: string, header = 'Shell: $ cat a | head') =>
    `\n\n${F}tool:${name}|${header}|text\n${body}\n${F}\n\n`;

describe('stripToolBlocks', () => {
    it('removes a tool fence and keeps the prose around it', () => {
        expect(stripToolBlocks(`Before.${fence('mcp_run_shell_command', '$ ls\nout')}After.`))
            .toBe('Before.\n\nAfter.');
    });

    it('removes a builtin tool (no mcp_ prefix) the same way', () => {
        expect(stripToolBlocks(`A${fence('file_read', 'x')}B`)).toBe('A\n\nB');
    });

    it('is not ended early by a code fence or a marker inside the output', () => {
        const body = '```ts\nconst x = 1;\n```\n<!-- TOOL_BLOCK_START:mcp_x|h|id -->';
        expect(stripToolBlocks(`A${fence('mcp_file_read', body)}B`)).toBe('A\n\nB');
    });

    it('removes a hierarchical result (comment pair around JSON)', () => {
        const s = 'A\n\n<!-- TOOL_BLOCK_START:mcp_WorkspaceSearch|🔐 Search|toolu_1 -->\n'
            + '{"_isStructuredToolResult":true,"summary":"3 hits"}\n'
            + '<!-- TOOL_BLOCK_END:mcp_WorkspaceSearch|toolu_1 -->\n\nB';
        expect(stripToolBlocks(s)).toBe('A\n\nB');
    });

    it('leaves a START with no END alone: the renderer does not draw it as a block', () => {
        const s = 'A\n<!-- TOOL_BLOCK_START:mcp_Search|Hdr|toolu_1 -->\nbody';
        expect(stripToolBlocks(s)).toBe(s);
    });

    it('removes a parallel group whole: markers, members, timing', () => {
        let s = 'A' + groupStartDisplay({ id: 'g1', size: 2, index: 0 })
            + '<!-- TOOL_MARKER:toolu_1 -->' + fence('mcp_a', '1', '⫽ one').replace(/^\n\n/, '\n')
            + fence('mcp_b', '2', '⫽ two');
        s = appendGroupEnd(s, { type: 'tool_group_end', group_id: 'g1', size: 2, wall_ms: 10, serial_ms: 20 }) + 'B';
        const out = stripToolBlocks(s);
        expect(out).toBe('A\n\nB');
        expect(out).not.toMatch(/TOOL_|tool:/);
    });

    it('removes the legacy group placeholder and its summary fence', () => {
        const end = { type: 'tool_group_end' as const, group_id: 'old', size: 2, wall_ms: 10, serial_ms: 20 };
        expect(stripToolBlocks(`A\n\n${groupMarker('old')}${groupEndDisplay(end)}B`)).toBe('A\n\nB');
    });

    it('removes the image a diagram render result adds', () => {
        const img = '\n\n<img src="data:image/png;base64,AAAA" alt="Rendered diagram" style="max-width:100%;" />\n\n';
        expect(stripToolBlocks(`A${img}${fence('mcp_render_diagram', 'ok').trimStart()}B`)).toBe('A\n\nB');
        // Any other image is content.
        const other = 'A\n\n<img src="x.png" alt="Architecture" />\n\nB';
        expect(stripToolBlocks(other)).toBe(other);
    });

    it('removes a call still running (no closing fence) to the end', () => {
        expect(stripToolBlocks(`A\n\n${F}tool:mcp_job_wait|Job Wait|json\n⏳ Running...`)).toBe('A\n');
    });

    it('keeps a tool fence quoted inside an ordinary code block', () => {
        const s = `Look:\n\n\`\`\`md\n${F}tool:mcp_a|h|text\nbody\n${F}\n\`\`\`\n\nDone.`;
        expect(stripToolBlocks(s)).toBe(s);
    });

    it('does not touch blank lines inside code elsewhere in the message', () => {
        expect(stripToolBlocks('```py\na\n\n\n\nb\n```' + fence('mcp_a', 'x') + 'T'))
            .toBe('```py\na\n\n\n\nb\n```\n\nT');
    });

    it('returns content with no tool call by identity', () => {
        for (const s of ['', 'plain', 'the tool: prefix in prose', '```diff\n-a\n+b\n```']) {
            expect(stripToolBlocks(s)).toBe(s);
        }
    });
});

describe('stripToolBlocksFromMessages', () => {
    it('drops a message that was only tool calls, and keeps the rest', () => {
        const msgs = [
            { role: 'human', content: 'q' },
            { role: 'assistant', content: fence('mcp_a', 'x') + fence('mcp_b', 'y') },
            { role: 'assistant', content: `Answer.${fence('mcp_a', 'x')}` },
            { role: 'assistant', content: '' },
        ];
        const out = stripToolBlocksFromMessages(msgs);
        expect(out).toHaveLength(3);
        expect(out[0]).toBe(msgs[0]);                       // untouched: same object
        expect(out[1]).toEqual({ role: 'assistant', content: 'Answer.\n' });
        expect(out[2]).toBe(msgs[3]);                       // empty before: not this filter's call
        expect(msgs[2].content).toContain('tool:mcp_a');    // the input is not mutated
    });
});
