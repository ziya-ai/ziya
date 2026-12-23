/** @jest-environment jsdom */
/**
 * Paused state for the sidebar's child controls (reported 2026-12-20: the
 * row menu listed Pause / Resume / Stop children the same way whatever the
 * state, and nothing on the row said its children were paused).
 *
 * Three pieces, each asserted on what it returns, and one seam:
 *   pausedConversations.ts   the ids the server holds paused
 *   chatTreeChildren.ts      a row's summary counts the paused ones under it
 *   childTreeActions.ts      what the menu shows for that summary
 *   MUIChatHistory.tsx       uses all three (static, like the other wiring tests)
 *
 * DIRECTION: fails before the change: the store and childrenMenuState do
 * not exist, and summarizeChildren has no paused count.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
  PAUSED_URL, getPausedConversations, refreshPausedConversations, resetPausedConversations,
  subscribePausedConversations,
} from '../pausedConversations';
import { summarizeChildren } from '../chatTreeChildren';
import { childrenMenuState } from '../childTreeActions';

const reply = (body: unknown, ok = true) => ({ ok, json: async () => body });
const conv = (id: string, children: any[] = []) => ({ id, conversation: { id }, children });

beforeEach(() => {
  jest.useFakeTimers();
  resetPausedConversations();
});
afterEach(() => {
  jest.useRealTimers();
  delete (global as any).fetch;
});

describe('the store', () => {
  test('reads the paused ids and tells subscribers only when they change', async () => {
    (global as any).fetch = jest.fn().mockResolvedValue(reply({ paused: ['b', 'a'] }));
    const heard = jest.fn();
    const off = subscribePausedConversations(heard);
    await refreshPausedConversations();
    expect(fetch).toHaveBeenCalledWith(PAUSED_URL);
    expect([...getPausedConversations()].sort()).toEqual(['a', 'b']);
    const first = getPausedConversations();
    const calls = heard.mock.calls.length;
    expect(calls).toBeGreaterThan(0);
    await refreshPausedConversations();                    // same answer
    expect(getPausedConversations()).toBe(first);          // same snapshot: no re-render
    expect(heard.mock.calls.length).toBe(calls);
    (global as any).fetch = jest.fn().mockResolvedValue(reply({ paused: [] }));
    await refreshPausedConversations();
    expect(getPausedConversations().size).toBe(0);
    expect(heard.mock.calls.length).toBe(calls + 1);
    off();
  });

  test('a failed request keeps what was known', async () => {
    (global as any).fetch = jest.fn().mockResolvedValue(reply({ paused: ['a'] }));
    await refreshPausedConversations();
    (global as any).fetch = jest.fn().mockRejectedValue(new Error('offline'));
    await refreshPausedConversations();
    (global as any).fetch = jest.fn().mockResolvedValue(reply({}, false));
    await refreshPausedConversations();
    expect([...getPausedConversations()]).toEqual(['a']);
  });

  test('polls while someone is subscribed, and stops when nobody is', async () => {
    (global as any).fetch = jest.fn().mockResolvedValue(reply({ paused: [] }));
    const off = subscribePausedConversations(() => {});
    await Promise.resolve();
    const afterSubscribe = (fetch as jest.Mock).mock.calls.length;
    expect(afterSubscribe).toBe(1);                        // read at once
    jest.advanceTimersByTime(20000);
    expect((fetch as jest.Mock).mock.calls.length).toBe(afterSubscribe + 1);
    off();
    jest.advanceTimersByTime(60000);
    expect((fetch as jest.Mock).mock.calls.length).toBe(afterSubscribe + 1);
  });
});

describe('a row summary counts paused conversations under it', () => {
  const tree = conv('P', [conv('k1', [conv('g1')]), conv('k2'), conv('k3')]);
  const ctx = (pausedIds?: ReadonlySet<string>) => ({
    currentConversationId: null, activeIds: new Set(['k3']), pausedIds });

  test('at any depth, beside the running count', () => {
    const s = summarizeChildren(tree, ctx(new Set(['k1', 'g1', 'elsewhere'])))!;
    expect(s.paused).toBe(2);
    expect(s.running).toBe(1);
    expect(s.total).toBe(4);
  });

  test('none paused, or no paused set: the summary is as it was', () => {
    expect(summarizeChildren(tree, ctx(new Set()))!.paused).toBeUndefined();
    expect(summarizeChildren(tree, ctx())).toEqual(
      { total: 4, direct: 3, running: 1, unread: 0, idle: 3 });
  });
});

describe('what the menu shows', () => {
  const s = (running: number, paused?: number) =>
    ({ total: 9, direct: 9, running, unread: 0, idle: 9 - running, paused });

  test('children running: Pause carries the count, Resume does not apply', () => {
    expect(childrenMenuState(s(9))).toEqual({
      status: 'Children: 9 running', held: false,
      pauseLabel: '⏸ Pause children (9)', pauseDisabled: false,
      resumeLabel: '▶ Resume children', resumeDisabled: true,
    });
  });

  test('children paused: says so, Resume carries the count, Pause does not apply', () => {
    expect(childrenMenuState(s(0, 9))).toEqual({
      status: '⏸ Children paused: 9', held: true,
      pauseLabel: '⏸ Pause children', pauseDisabled: true,
      resumeLabel: '▶ Resume children (9)', resumeDisabled: false,
    });
  });

  test('some of each: both apply', () => {
    const m = childrenMenuState(s(3, 6));
    expect(m.status).toBe('Children: 3 running, 6 paused');
    expect(m.pauseDisabled).toBe(false);
    expect(m.resumeDisabled).toBe(false);
  });

  test('nothing known to run: no status line, and Pause is left to the server', () => {
    // The browser does not know of a queued child; the server does.
    const m = childrenMenuState(s(0));
    expect(m.status).toBe('');
    expect(m.pauseDisabled).toBe(false);
    expect(m.resumeDisabled).toBe(true);
  });
});

describe('seam: MUIChatHistory uses them', () => {
  const SRC = fs.readFileSync(path.resolve(__dirname, '..', '..', 'components', 'MUIChatHistory.tsx'), 'utf8');
  const menu = SRC.slice(SRC.indexOf('const AntActionMenu = ('), SRC.indexOf('// Re-anchor TaskPlan folders'));

  test('the fold context carries the paused ids from the store', () => {
    expect(SRC).toMatch(/useSyncExternalStore\(subscribePausedConversations, getPausedConversations\)/);
    const ctx = SRC.slice(SRC.indexOf('const childFoldCtx = useMemo'), SRC.indexOf('const childFoldCtx = useMemo') + 600);
    expect(ctx).toContain('pausedIds');
    expect(ctx).toMatch(/\[[^\]]*pausedIds[^\]]*\]/);          // a dependency, so rows update
  });

  test('the menu takes its labels and disabled state from childrenMenuState', () => {
    expect(menu).toContain('childrenMenuState(childSummary)');
    expect(menu).toMatch(/key: 'children-pause', label: menuState\.pauseLabel, disabled: menuState\.pauseDisabled/);
    expect(menu).toMatch(/key: 'children-resume', label: menuState\.resumeLabel, disabled: menuState\.resumeDisabled/);
    expect(menu).toContain("key: 'children-status'");
    expect(menu).toContain('refreshPausedConversations()');    // after an action
  });

  test('the row shows a paused chip from the same count', () => {
    expect(SRC).toContain('data-testid="child-paused-chip"');
    expect(SRC).toMatch(/childSummary\.paused[\s\S]{0,400}paused/);
  });
});
