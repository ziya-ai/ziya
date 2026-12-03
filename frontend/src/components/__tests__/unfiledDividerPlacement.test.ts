/**
 * The "N unfiled" divider separates the root folders from the root chats.
 * With no root folder in view there is nothing to separate, and it must not
 * be drawn at all.
 *
 * Reported 2026-12-03: with the 7-day recency window hiding every folder,
 * the divider was drawn after the FIRST root chat.  The first two root rows
 * were the two segments of a handoff chain, so the line cut through the
 * bracket that joins them.  The guard was "something is already listed",
 * which is true of the second chat as much as of a chat that follows folders.
 *
 * Runs the real flattenVisibleNodes, sliced out of MUIChatHistory.tsx (the
 * component needs the full context stack to import).  childFolding is left
 * out, so the fold helpers it would call are never reached; they are passed
 * as functions that throw to prove it.
 */
import * as fs from 'fs';
import * as path from 'path';
import * as ts from 'typescript';

const SRC = fs.readFileSync(path.resolve(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');

function loadFlatten(): { flattenVisibleNodes: (nodes: any[], expanded: Set<string>) => any[]; UNFILED_DIVIDER_ID: string } {
  const start = SRC.indexOf('export const UNFILED_DIVIDER_ID');
  const end = SRC.indexOf('\nconst VIRTUAL_ROW_HEIGHT');
  expect(start).toBeGreaterThan(-1);
  expect(end).toBeGreaterThan(start);
  const js = ts.transpileModule(SRC.slice(start, end).replace('export const', 'const'),
    { compilerOptions: { target: ts.ScriptTarget.ES2019 } }).outputText;
  const refuse = (name: string) => () => { throw new Error(`${name} reached without childFolding`); };
  // eslint-disable-next-line no-new-func
  return new Function('planChainFolds', 'summarizeChildren', 'splitChildren', 'summarizeNodes',
    `${js}\nreturn { flattenVisibleNodes, UNFILED_DIVIDER_ID };`)(
    refuse('planChainFolds'), refuse('summarizeChildren'), refuse('splitChildren'), refuse('summarizeNodes'));
}

const chat = (id: string, extra: any = {}) =>
  ({ id: `conv-${id}`, name: id, conversation: { id }, children: [], ...extra });
const folder = (id: string, children: any[] = []) => ({ id, name: id, folder: { id }, children });
const segment = (rootId: string, index: number) => ({ handoffChain: { rootId, index, total: 2 } });

describe('unfiled divider placement', () => {
  const { flattenVisibleNodes, UNFILED_DIVIDER_ID } = loadFlatten();
  const rows = (tree: any[], expanded: string[] = []) =>
    flattenVisibleNodes(tree, new Set(expanded)).map(r => (r.id === UNFILED_DIVIDER_ID ? `divider:${r.dividerCount}` : r.id));

  it('control: folders then chats get one divider at the boundary, counting the root chats', () => {
    expect(rows([folder('f1'), folder('f2'), chat('a'), chat('b', { children: [chat('kid')] })]))
      .toEqual(['f1', 'f2', 'divider:2', 'conv-a', 'conv-b', 'conv-kid']);
  });

  it('no root folder in view: no divider anywhere, and every chat is still listed', () => {
    expect(rows([chat('a'), chat('b'), chat('c')])).toEqual(['conv-a', 'conv-b', 'conv-c']);
  });

  it('no root folder in view: nothing is drawn between the segments of a handoff chain', () => {
    const out = rows([
      chat('seg1', segment('seg1', 1)),
      chat('seg2', { ...segment('seg1', 2), children: [chat('kid')] }),
      chat('other'),
    ]);
    expect(out).toEqual(['conv-seg1', 'conv-seg2', 'conv-kid', 'conv-other']);
  });

  it('a first chat with nested children does not earn a divider before the second chat', () => {
    expect(rows([chat('a', { children: [chat('kid')] }), chat('b')]))
      .toEqual(['conv-a', 'conv-kid', 'conv-b']);
  });

  it('a folder that sits after the first chat (an anchored TaskPlan folder) does not start one', () => {
    const plan = { id: 'plan', name: 'plan', folder: { id: 'plan' }, taskPlan: {}, children: [] };
    expect(rows([chat('a'), plan, chat('b')])).toEqual(['conv-a', 'plan', 'conv-b']);
  });

  it('folders only: no divider', () => {
    expect(rows([folder('f1'), folder('f2')])).toEqual(['f1', 'f2']);
  });
});
