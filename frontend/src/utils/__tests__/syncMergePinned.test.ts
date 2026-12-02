/**
 * Conversation.pinned through the sync merge (utils/syncMerge.ts).
 *
 * The sidebar builds its pinned set from the conversation records, and for
 * a conversation this browser has not opened those records come from the
 * server SUMMARY.  Each branch that enumerates fields has to carry the
 * flag, a clear has to propagate, and the reference-reuse predicate has to
 * notice the change or the merged record is discarded.
 */
import {
  mergeServerChat, canReusePrevConversation,
  ServerChatSummary, LocalShell, MergeDecisionCtx,
} from '../syncMerge';

const NOW = 1_750_000_000_000;

const mergeCtx = (over: Partial<MergeDecisionCtx> = {}): MergeDecisionCtx => ({
  projectId: 'proj-1', isActiveConv: false, now: NOW, staleShellAgeMs: 10 * 60 * 1000, ...over,
});
const sc = (over: Partial<ServerChatSummary> = {}): ServerChatSummary => ({
  id: 'conv-1', title: 'Hello', projectId: 'proj-1', messageCount: 4,
  lastActiveAt: NOW - 60_000, _version: NOW - 60_000, ...over,
});
const local = (over: Partial<LocalShell> = {}): LocalShell => ({
  id: 'conv-1', title: 'Hello', messages: [{}, {}, {}, {}],
  lastAccessedAt: NOW - 30_000, _version: NOW - 30_000, ...over,
});

describe('mergeServerChat: pinned', () => {
  it('a server-only shell carries the summary pin', () => {
    const d = mergeServerChat(sc({ pinned: true }), undefined, mergeCtx());
    expect(d.action).toBe('set');
    expect((d as any).record.pinned).toBe(true);
  });

  it('a server-only shell with no pin is explicitly unpinned', () => {
    const d = mergeServerChat(sc(), undefined, mergeCtx());
    expect((d as any).record.pinned).toBe(false);
  });

  it('a newer server summary pins a local record (pinned in another browser)', () => {
    const d = mergeServerChat(
      sc({ _version: NOW, pinned: true }),
      local({ _version: NOW - 5_000 }),
      mergeCtx());
    expect((d as any).record.pinned).toBe(true);
  });

  it('a newer server summary UNPINS a local record', () => {
    const d = mergeServerChat(
      sc({ _version: NOW, pinned: false }),
      local({ _version: NOW - 5_000, pinned: true }),
      mergeCtx());
    expect((d as any).record.pinned).toBe(false);
  });

  it('a newer summary from a server that does not report the field leaves the local pin alone', () => {
    const d = mergeServerChat(
      sc({ _version: NOW }),
      local({ _version: NOW - 5_000, pinned: true }),
      mergeCtx());
    expect((d as any).record.pinned).toBe(true);
  });

  it('a local record that is newer keeps its own pin', () => {
    // lastActiveAt is set so the forward-only activity overlay does not
    // fire; with it the decision is a plain keep-local.
    const d = mergeServerChat(
      sc({ _version: NOW - 10_000, pinned: false }),
      local({ _version: NOW, pinned: true, lastActiveAt: NOW }),
      mergeCtx());
    expect(d.action).toBe('keep-local');
  });

  it('the unversioned overlays (activity time, counts) do not carry the server pin onto a newer local record', () => {
    // Server activity is ahead, so the merge returns a record; the pin on
    // it must still be the local one.
    const d = mergeServerChat(
      sc({ _version: NOW - 10_000, pinned: false, lastActiveAt: NOW }),
      local({ _version: NOW, pinned: true, lastActiveAt: NOW - 60_000 }),
      mergeCtx());
    expect(d.action).toBe('set');
    expect((d as any).record.pinned).toBe(true);
  });
});

describe('canReusePrevConversation: pinned', () => {
  const rec = (over: any = {}) => ({
    id: 'c', title: 't', folderId: null, messages: [], _version: 5, ...over,
  });

  it('reuses the previous object when nothing changed (baseline)', () => {
    expect(canReusePrevConversation(rec({ pinned: true }), rec({ pinned: true }))).toBe(true);
    // Absent and false are the same state.
    expect(canReusePrevConversation(rec({ pinned: false }), rec())).toBe(true);
  });

  it('does not reuse it when the pin changed at the same version', () => {
    expect(canReusePrevConversation(rec({ pinned: true }), rec())).toBe(false);
    expect(canReusePrevConversation(rec(), rec({ pinned: true }))).toBe(false);
  });
});
