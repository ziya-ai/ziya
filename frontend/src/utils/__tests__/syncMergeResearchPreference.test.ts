/**
 * Conversation.researchPreference through the sync merge (utils/syncMerge.ts).
 *
 * 2026-12-07: a mode turned off in one browser came back.  The listing did
 * not carry the field, so a tab holding an older copy adopted the server's
 * version, kept its own Quick, and pushed it with its next save.
 */
import {
  mergeServerChat, ServerChatSummary, LocalShell, MergeDecisionCtx,
} from '../syncMerge';

const NOW = 1_750_000_000_000;
const QUICK = { rigor: 'quick' };

const mergeCtx = (): MergeDecisionCtx => ({
  projectId: 'proj-1', isActiveConv: false, now: NOW, staleShellAgeMs: 10 * 60 * 1000,
});
const sc = (over: Partial<ServerChatSummary> = {}): ServerChatSummary => ({
  id: 'conv-1', title: 'Hello', projectId: 'proj-1', messageCount: 4,
  lastActiveAt: NOW - 60_000, _version: NOW, ...over,
});
const local = (over: Record<string, unknown> = {}): LocalShell => ({
  id: 'conv-1', title: 'Hello', messages: [{}, {}, {}, {}],
  lastAccessedAt: NOW - 30_000, _version: NOW - 5_000, ...over,
} as LocalShell);

describe('mergeServerChat: researchPreference', () => {
  it('a newer server summary that cleared the mode clears the local copy', () => {
    const d = mergeServerChat(sc({ researchPreference: null }), local({ researchPreference: QUICK }), mergeCtx());
    expect(d.action).toBe('set');
    expect((d as any).record.researchPreference).toBeNull();
  });

  it('a newer server summary that set a mode sets it locally', () => {
    const d = mergeServerChat(sc({ researchPreference: { rigor: 'deep' } }), local(), mergeCtx());
    expect((d as any).record.researchPreference).toEqual({ rigor: 'deep' });
  });

  it('a server that does not report the field leaves the local value', () => {
    const d = mergeServerChat(sc(), local({ researchPreference: QUICK }), mergeCtx());
    expect(d.action).toBe('set');                                   // control: the branch ran
    expect((d as any).record.researchPreference).toEqual(QUICK);
  });

  it('a newer local copy is not overwritten by an older summary', () => {
    const d = mergeServerChat(
      sc({ _version: NOW - 10_000, researchPreference: QUICK }),
      local({ researchPreference: null }), mergeCtx());
    expect((d as any).record?.researchPreference ?? null).toBeNull();
  });

  it('a server-only shell carries the summary value', () => {
    const d = mergeServerChat(sc({ researchPreference: QUICK }), undefined, mergeCtx());
    expect((d as any).record.researchPreference).toEqual(QUICK);
  });
});
