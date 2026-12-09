/**
 * The sidebar's sort-only fast path must keep every node's children.
 *
 * 2026-12-08: `lastTreeDataRef.current.map(cloneNode)` handed Array.map's
 * index to cloneNode as its depth, so each top-level node past index 30 was
 * returned with `children: []`.  Sending a message takes that path (only
 * the sort inputs change), so child conversations and folder contents
 * vanished from the list until the stream ended and a full rebuild ran.
 *
 * Runs the memo body itself, lifted out of MUIChatHistory.tsx: the component
 * needs the whole context stack to render.
 */
import * as fs from 'fs';
import * as path from 'path';
import * as ts from 'typescript';
import * as hash from '../../utils/chatTreeHash';
import * as activity from '../../utils/chatTreeActivity';
import * as sort from '../../utils/chatTreeSort';
import * as chains from '../../utils/handoffChains';
import * as lineage from '../../utils/lineage';
import { countConversationRows } from '../../utils/chatTreeFlagFilter';

const src = fs.readFileSync(path.resolve(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');
const lines = src.split('\n');

function memoBody(): string {
  const start = lines.findIndex(l => l.includes('const treeDataRaw = useMemo(() => {'));
  const end = lines.findIndex((l, i) => i > start && l.startsWith('  }, [conversations, folders, pinnedFolders'));
  const fnStart = lines.findIndex(l => l.startsWith('function reanchorTaskPlanFolders('));
  const fnEnd = lines.findIndex((l, i) => i > fnStart && l === '}');
  expect(start).toBeGreaterThan(-1);
  expect(end).toBeGreaterThan(start);
  expect(fnStart).toBeGreaterThan(-1);
  const body = `${lines.slice(fnStart, fnEnd + 1).join('\n')}\nreturn (() => {\n${lines.slice(start + 1, end).join('\n')}\n})();`;
  return ts.transpileModule(body, { compilerOptions: { target: ts.ScriptTarget.ES2019 } }).outputText;
}

function makeBuilder() {
  const js = memoBody();
  // The refs the memo keeps between renders: one set per builder.
  const refs = {
    lastTreeDataInputsRef: { current: 0 }, lastSortHashRef: { current: 0 },
    lastTreeDataRef: { current: [] as any[] }, lastCacheProjectIdRef: { current: undefined },
    lastAnchoredIdsRef: { current: new Set<string>() }, lastFolderMapRef: { current: new Map() },
    lastTaskPlanBoostRef: { current: new Map() },
  };
  return (conversations: any[], folders: any[], streaming: string[]): any[] => {
    const scope: Record<string, unknown> = {
      ...hash, ...activity, ...sort, ...chains, ...lineage, ...refs,
      localStorage: { setItem() { /* checkpoint writes */ } },
      console: { debug() {}, log() {}, warn() {}, error() {} },
      jobsSignature: () => '',
      reportedMissingCurrentIds: new Set<string>(), reportedInactiveCurrentIds: new Set<string>(),
      folders, conversationsRef: { current: conversations },
      pinnedFolders: new Set<string>(), pinnedConversations: new Set<string>(),
      isProjectSwitching: false, currentProject: { id: 'p' }, currentConversationId: 'k0',
      streamingConversations: new Set(streaming), runningTaskConversations: new Set<string>(),
      conversationTaskBindings: new Map(), runStatusIndex: { conversations: {}, jobs: {} }, jobsSeen: {},
    };
    // eslint-disable-next-line no-new-func
    return new Function(...Object.keys(scope), js)(...Object.values(scope));
  };
}

const conv = (id: string, extra: object = {}) => ({
  id, title: id, isActive: true, messages: [], lastAccessedAt: 1000, lastActiveAt: 1000, ...extra,
});

describe('sort-only fast path keeps children', () => {
  // 40 root conversations, each with one fork under it: more top-level
  // nodes than the depth cap of 30.
  const conversations: any[] = [];
  for (let i = 0; i < 40; i++) {
    conversations.push(conv(`P${i}`, { lastActiveAt: 1000 + i, lastAccessedAt: 1000 + i }));
    conversations.push(conv(`k${i}`, { branchedFrom: `P${i}`, lineageKind: 'fork' }));
  }
  const folders = [{ id: 'f', name: 'F', createdAt: 1 }];

  it('a stream starting drops no conversation from the tree', () => {
    const build = makeBuilder();
    const idle = build(conversations, folders, []);
    expect(countConversationRows(idle)).toBe(80);
    // Same records, one now streaming: structure unchanged, sort inputs
    // changed, so the memo re-sorts the cached tree.
    const streaming = build(conversations, folders, ['k0']);
    expect(streaming).not.toBe(idle);                       // control: it did not just return the cache
    expect(countConversationRows(streaming)).toBe(80);
    // The children are still under their parents, past index 30 included.
    const parents = streaming.filter((n: any) => n.conversation?.id?.startsWith('P'));
    expect(parents).toHaveLength(40);
    for (const p of parents) expect(p.children).toHaveLength(1);
  });

  it('cloneNode is never handed to map directly', () => {
    // As a call (followed by ; or a chained call), not the comment that names it.
    expect(src).not.toMatch(/\.map\(cloneNode\)\s*[;.]/);
    expect(src).toMatch(/lastTreeDataRef\.current\.map\(\(n: any\) => cloneNode\(n\)\)/);
  });
});
