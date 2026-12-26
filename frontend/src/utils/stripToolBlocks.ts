/**
 * Remove tool calls and their output from message content, for exports
 * made with "Include tool calls" off (ExportConversationModal).
 *
 * What a tool call looks like in stored content (utils/renderToolPart.ts,
 * utils/toolGroupDisplay.ts, apis/chatApi.ts):
 *   - a fence of four or more backticks whose info string starts `tool:`;
 *   - `<!-- TOOL_BLOCK_START:name|header|id -->` ... `<!-- TOOL_BLOCK_END:name|id -->`
 *     around a JSON body (hierarchical results);
 *   - lone comment lines: TOOL_MARKER, TOOL_GROUP_START, TOOL_GROUP_END and
 *     the legacy TOOL_GROUP;
 *   - the `<img alt="Rendered diagram">` line a diagram render result adds.
 *
 * The scan is by line and follows ordinary code fences, so a tool fence
 * quoted inside a code block is content and is kept.  A tool fence with no
 * closing line (a call still running) is removed to the end, as the renderer
 * draws it.  Content with nothing to remove is returned by identity.
 */

const TOOL_FENCE_OPEN = /^ {0,3}(`{4,})tool:/;
const CODE_FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})/;
const BLOCK_START = /^\s*<!--\s*TOOL_BLOCK_START:([^|>\s]+)\|/;
const MARKER_LINE = /^\s*<!--\s*TOOL_(?:MARKER|GROUP|GROUP_START|GROUP_END):[^>]*-->\s*$/;
const DIAGRAM_IMG_LINE = /^\s*<img\b[^>]*\balt="Rendered diagram"[^>]*>\s*$/;

/** DOM counterpart, for the browser-print PDF fallback (utils/pdfExport.ts). */
export const TOOL_DOM_SELECTOR = '.tool-group, [data-tool-block], img[alt="Rendered diagram"]';

const closes = (line: string, ch: string, len: number): boolean => {
    const m = /^ {0,3}(`+|~+)[ \t]*$/.exec(line);
    return !!m && m[1][0] === ch && m[1].length >= len;
};

export function stripToolBlocks(content: string): string {
    if (!content || !/tool:|TOOL_|Rendered diagram/.test(content)) return content;
    const lines = content.split('\n');
    const out: string[] = [];
    let changed = false;
    // After a removal, blank lines that would double up are dropped too.
    let squeeze = false;
    const drop = () => { changed = true; squeeze = true; };
    for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const toolFence = TOOL_FENCE_OPEN.exec(line);
        if (toolFence) {
            let j = i + 1;
            while (j < lines.length && !closes(lines[j], '`', toolFence[1].length)) j++;
            i = j;
            drop();
            continue;
        }
        const codeFence = CODE_FENCE_OPEN.exec(line);
        if (codeFence) {
            const ch = codeFence[1][0];
            out.push(line);
            let j = i + 1;
            while (j < lines.length) {
                out.push(lines[j]);
                if (closes(lines[j], ch, codeFence[1].length)) break;
                j++;
            }
            i = j;
            squeeze = false;
            continue;
        }
        const start = BLOCK_START.exec(line);
        if (start) {
            const endTag = `<!-- TOOL_BLOCK_END:${start[1]}`;
            let j = i;
            while (j < lines.length && !lines[j].includes(endTag)) j++;
            // No END: not a block the renderer would draw; leave it.
            if (j < lines.length) {
                i = j;
                drop();
                continue;
            }
        }
        if (MARKER_LINE.test(line) || DIAGRAM_IMG_LINE.test(line)) {
            drop();
            continue;
        }
        if (squeeze && line.trim() === '' && (out.length === 0 || out[out.length - 1].trim() === '')) continue;
        squeeze = false;
        out.push(line);
    }
    return changed ? out.join('\n') : content;
}

/**
 * The messages with tool calls removed.  A message that held nothing but
 * tool calls is left out; one with nothing to remove is returned by identity.
 */
export function stripToolBlocksFromMessages<T extends { content?: string }>(messages: T[]): T[] {
    const out: T[] = [];
    for (const m of messages) {
        if (!m.content) { out.push(m); continue; }
        const content = stripToolBlocks(m.content);
        if (content === m.content) { out.push(m); continue; }
        if (content.trim() === '') continue;
        out.push({ ...m, content });
    }
    return out;
}
