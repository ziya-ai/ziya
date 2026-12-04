/**
 * No nested function in ChatProvider or MUIChatHistory may read the
 * conversation list (or values built from it) straight from render scope.
 *
 * Observed 2026-11-25 (heap snapshot, tab up 4.75 h, 749 MB): 80 ChatProvider
 * and 61 MUIChatHistory render scopes were alive, retaining 114 MB and 103 MB.
 * V8 keeps ONE context object per render for every variable any nested
 * closure reads.  useCallback returns functions from older renders, each
 * holding its render's context, which holds callbacks from still older
 * renders (window.debugIndexedDB -> forkConversation -> getProcessingState ->
 * startNewEphemeralChat -> ...).  Because nested functions read
 * `conversations`, each retained context pinned that render's whole list and
 * every message in it.
 *
 * The chain itself is unavoidable; what it holds is not.  These variables
 * are read through refs assigned during render, so a retained context holds
 * a ref object instead of the data.  One nested read of the bare variable
 * puts it back in the context and restores the leak, so this fails on any.
 *
 * Resolution is by symbol (TypeScript checker): a parameter or local that
 * shadows the name is not a read of the render-scope variable.
 */
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

const ROOT = path.join(__dirname, '..', '..', '..', '..');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { analyse } = require(path.join(ROOT, 'scripts', 'mem_probe', 'render_scope_refs.js'));

const SRC = path.join(ROOT, 'frontend', 'src');
const GUARDED: [string, string, string[]][] = [
    [path.join(SRC, 'context', 'ChatContext.tsx'), 'ChatProvider', ['conversations', 'currentMessages']],
    [path.join(SRC, 'components', 'MUIChatHistory.tsx'), 'MUIChatHistory',
        ['conversations', 'treeDataRaw', 'treeDataVisible', 'treeData', 'flatNodes']],
    // Mounted once per rendered message through useSendPayload, each with a
    // window listener that lives as long as the message.  Heap snapshots of
    // 2026-12-03: after six turns 10 of 17 live copies of an 1,843-entry
    // conversation list were held by the listener in useResolvedModelPin,
    // and 4 more by useResearchMode callbacks.
    [path.join(SRC, 'hooks', 'useResolvedModelPin.ts'), 'useResolvedModelPin', ['conversations', 'folders']],
    [path.join(SRC, 'hooks', 'useResearchMode.ts'), 'useResearchMode', ['conversations', 'folders']],
];

describe('render-scope capture of the conversation list', () => {
    it('the analyser reports nested reads and ignores shadowing and render-level reads', () => {
        const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scope-'));
        const file = path.join(dir, 'Sample.tsx');
        fs.writeFileSync(file, [
            'export function Sample() {',
            '  const [items] = useState([]);',
            '  const n = items.length;',                       // render level: allowed
            '  const a = useCallback(() => items.length, []);', // nested read
            '  const b = useMemo(() => ({ items }), [items]);', // nested shorthand read; dep array is render level
            '  const c = (items: any[]) => items.length;',      // shadowed parameter
            '  const d = () => other.items;',                   // property name
            '  return n;',
            '}',
        ].join('\n'));
        const { hits } = analyse(file, 'Sample', 'items');
        expect(hits.map((h: any) => h.line)).toEqual([4, 5]);
        expect(hits[1].shorthand).toBe(true);
    });

    for (const [file, component, names] of GUARDED) {
        for (const name of names) {
            it(`${component}: no nested function reads \`${name}\``, () => {
                const { hits, text } = analyse(file, component, name);
                const lines = text.split('\n');
                const report = hits.map((h: any) => `${path.basename(file)}:${h.line}: ${lines[h.line - 1].trim()}`);
                // Read it through the ref assigned during render instead.
                expect(report).toEqual([]);
            });
        }
    }

    it('the refs are assigned during render, not in an effect', () => {
        const chat = fs.readFileSync(GUARDED[0][0], 'utf8');
        expect(chat).toMatch(/const conversationsRef = useRef\(conversations\);\n\s*conversationsRef\.current = conversations;/);
        expect(chat).toMatch(/const currentMessagesValueRef = useRef\(currentMessages\);\n\s*currentMessagesValueRef\.current = currentMessages;/);
        const hist = fs.readFileSync(GUARDED[1][0], 'utf8');
        for (const v of GUARDED[1][2]) {
            expect(hist).toMatch(new RegExp(`const ${v}Ref = useRef\\(${v}\\);\\n\\s*${v}Ref\\.current = ${v};`));
        }
        for (const [file, , names] of GUARDED.slice(2)) {
            const hook = fs.readFileSync(file, 'utf8');
            for (const v of names) {
                expect(hook).toMatch(new RegExp(`const ${v}Ref = useRef\\(${v}\\);\\n\\s*${v}Ref\\.current = ${v};`));
            }
        }
    });
});
