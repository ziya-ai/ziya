/**
 * Seam guards for conversation export (reported 2026-12-26).
 *
 * 1. Images attached to a message live in `message.images`, not in its
 *    content.  The chat draws them (Conversation.tsx); the /print page that
 *    every HTML and PDF export is rendered from must draw them too, and the
 *    export dialog must send them.
 * 2. The "Export Ready" panel shows an HTML export rendered in a sandboxed
 *    frame, not its first characters as markup.
 */
import * as fs from 'fs';
import * as path from 'path';

const read = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', '..', ...p), 'utf8');
const printPage = read('components', 'PrintRenderPage.tsx');
const modal = read('components', 'ExportConversationModal.tsx');
const thinking = read('utils', 'thinkingBlocks.ts');

describe('attached images', () => {
    const start = printPage.indexOf('filteredMessages.map(');
    const loop = printPage.slice(start, printPage.indexOf('</React.Suspense>', start));

    it('are drawn by the print page, with the message and before its text', () => {
        expect(start).toBeGreaterThan(-1);
        expect(loop).toContain('msg.images');
        expect(loop).toContain('data:${im.mediaType};base64,${im.data}');
        expect(loop.indexOf('msg.images')).toBeLessThan(loop.indexOf("markdown={msg.content || ''}"));
    });

    it('only for the image types a message can carry', () => {
        expect(loop).toMatch(/\^image\\\/\(png\|jpeg\|gif\|webp\)\$/);
    });

    it('reach the server: the dialog sends whole messages, and resolving thinking keeps their other fields', () => {
        expect(modal).toMatch(/fetch\('\/api\/export\/rendered'[\s\S]{0,400}messages: exportMessages/);
        const fn = thinking.slice(thinking.indexOf('export function resolveThinkingMarkersInMessages'));
        expect(fn.slice(0, fn.indexOf('\n}\n'))).toContain('{ ...m, content:');
    });
});

describe('the Export Ready panel', () => {
    const start = modal.indexOf('const renderExportedPreview');
    const panel = modal.slice(start, modal.indexOf('const renderProgress'));

    it('shows an HTML export rendered in a frame that runs nothing', () => {
        expect(start).toBeGreaterThan(-1);
        const at = panel.indexOf('data-testid="export-html-preview"');
        expect(at).toBeGreaterThan(-1);
        const tag = panel.slice(panel.lastIndexOf('<iframe', at), panel.indexOf('/>', at));
        expect(tag).toContain('sandbox=""');
        expect(tag).toContain('srcDoc={exportedContent!}');
    });

    it('chooses the frame for HTML and keeps the text view for markdown', () => {
        expect(panel).toMatch(/\{htmlExportMeta \? \(\s*<iframe/);
        expect(panel).toContain('exportedContent!.substring(0, 1500)');
        // htmlExportMeta is set only by the HTML route and cleared by the markdown one.
        expect(modal).toMatch(/setExportedContent\(data\.content\);\s*setHtmlExportMeta\(null\);/);
    });
});
