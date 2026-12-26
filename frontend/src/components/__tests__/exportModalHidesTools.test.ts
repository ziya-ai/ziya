/**
 * Seam guard: the export dialog's "Include tool calls" switch reaches every
 * export route.
 *
 * Three routes (markdown, HTML, server PDF) send messages from the modal;
 * the fourth (browser print, used when the server answers 501) clones the
 * live DOM.  A helper that strips tool blocks and a switch that toggles a
 * state are both useless unless the state gates what each route exports,
 * so the connections are asserted on the source, by identifier.
 */
import * as fs from 'fs';
import * as path from 'path';
import { TOOL_DOM_SELECTOR } from '../../utils/stripToolBlocks';

const read = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', '..', ...p), 'utf8');
const modal = read('components', 'ExportConversationModal.tsx');

describe('the switch', () => {
    it('is drawn, bound to the state, and on by default', () => {
        expect(modal).toContain('const [includeTools, setIncludeTools] = useState(true);');
        const at = modal.indexOf('data-testid="export-include-tools"');
        expect(at).toBeGreaterThan(-1);
        const tag = modal.slice(modal.lastIndexOf('<Switch', at), at);
        expect(tag).toContain('checked={includeTools}');
        expect(tag).toContain('onChange={setIncludeTools}');
    });

    it('is reset when the dialog closes and clears a generated export when changed', () => {
        expect(modal).toContain('setIncludeTools(true);');
        const clear = modal.slice(modal.indexOf('setHtmlExportMeta(null);\n    }, ['));
        expect(clear.slice(0, clear.indexOf(']);'))).toContain('includeTools');
    });
});

describe('the routes that send messages', () => {
    it('strip in the one list every route sends', () => {
        expect(modal).toMatch(/import\s*\{[^}]*stripToolBlocksFromMessages[^}]*\}\s*from\s*'\.\.\/utils\/stripToolBlocks'/);
        const memo = modal.slice(modal.indexOf('const exportMessages = React.useMemo('),
            modal.indexOf('const filteredMessages'));
        expect(memo).toMatch(/includeTools \? resolved : stripToolBlocksFromMessages\(resolved\)/);
        expect(memo).toMatch(/\[currentMessages, visible, includeTools\]/);
        // PDF and HTML send it directly; markdown sends a list derived from it.
        expect((modal.match(/messages:\s*exportMessages\b/g) ?? []).length).toBeGreaterThanOrEqual(2);
        expect(modal).toMatch(/let msgs = \[\.\.\.exportMessages\]/);
        expect(modal).toMatch(/messages:\s*filteredMessages\b/);
    });
});

describe('the browser-print fallback', () => {
    it('is handed the option', () => {
        const call = modal.slice(modal.indexOf('await exportConversationAsPdf({'));
        expect(call.slice(0, call.indexOf('});'))).toMatch(/^\s*includeTools,$/m);
    });

    it('removes tool blocks from the cloned DOM, by the shared selector', () => {
        const pdf = read('utils', 'pdfExport.ts');
        expect(pdf).toMatch(/import\s*\{[^}]*TOOL_DOM_SELECTOR[^}]*\}\s*from\s*'\.\/stripToolBlocks'/);
        expect(pdf).toMatch(/includeTools = true,/);
        expect(pdf).toMatch(/if \(!includeTools\) \{\s*clone\.querySelectorAll\(TOOL_DOM_SELECTOR\)\.forEach\(el => el\.remove\(\)\);/);
    });

    it('the selector names what the renderer actually puts in the DOM', () => {
        const parts = TOOL_DOM_SELECTOR.split(',').map(s => s.trim());
        expect(parts).toEqual(expect.arrayContaining(['.tool-group', '[data-tool-block]']));
        const md = read('components', 'MarkdownRenderer.tsx');
        // Every dispatch result is inside the marked wrapper, and the wrapper
        // is what the rest of the renderer mounts as ToolBlock.
        expect(md).toMatch(/const ToolBlock: React\.FC<ToolBlockProps> = \(props\) => \(\s*<div data-tool-block="" style=\{\{ display: 'contents' \}\}><ToolBlockBody \{\.\.\.props\} \/><\/div>/);
        expect(md).toContain('export { ToolBlock };');
        expect(read('components', 'ToolGroup.tsx')).toContain('className="tool-group"');
    });

    it('group spacing reaches through the wrapper', () => {
        const css = read('styles', 'toolGroup.css');
        expect(css).toContain('.tool-group-body > [data-tool-block] > *');
        expect(css).toContain('.tool-group-body > .tool-group-rail + [data-tool-block] > *');
        expect(css).toContain('.tool-group-body > [data-tool-block]:last-child > *');
    });
});
