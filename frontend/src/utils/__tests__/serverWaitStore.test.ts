/**
 * @jest-environment jsdom
 *
 * A window that never saw a turn start (another browser, a mirror tab that
 * did not take an orphaned turn over) showed no amber mark for a turn
 * waiting on the user, or an old green check (2026-12-24, case D).  The
 * running-turn poll is the source that needs no streaming mark.
 *
 * Hops: relay status (hold_reasons, awaiting_apply) -> ACTIVE_CHAT_TURNS_EVENT
 * -> serverWaitStore -> MUIChatHistory row and folder rollup.
 */
import * as fs from 'fs';
import * as path from 'path';
import { ACTIVE_CHAT_TURNS_EVENT } from '../chatTurnReattach';
import * as store from '../serverWaitStore';
import { rollUpFolderStatus } from '../chatTreeFolderBadge';

const poll = (statuses: any) =>
  window.dispatchEvent(new CustomEvent(ACTIVE_CHAT_TURNS_EVENT, { detail: { statuses } }));
const turn = (id: string, over: Record<string, unknown> = {}) =>
  ({ conversation_id: id, turn_id: `t-${id}`, active: true, hold_reasons: [], awaiting_apply: false, ...over });
const lookupNow = () => store.getServerWaitLookup();

beforeEach(() => store._resetServerWaitForTests());

describe('serverWaitOf', () => {
  it('reads each wait, in the row order', () => {
    expect(store.serverWaitOf(turn('a', { hold_reasons: ['tool:x', 'consent:r'] }))).toBe('consent');
    expect(store.serverWaitOf(turn('a', { hold_reasons: ['context_recovery:h'] }))).toBe('context');
    expect(store.serverWaitOf(turn('a', { awaiting_apply: true }))).toBe('apply');
    expect(store.serverWaitOf(turn('a', { awaiting_apply: true, hold_reasons: ['consent:r'] }))).toBe('apply');
    expect(store.serverWaitOf(turn('a', { hold_reasons: ['context_recovery:h', 'consent:r'] }))).toBe('context');
  });

  it('a running tool, a finished turn and garbage are not waits', () => {
    expect(store.serverWaitOf(turn('a', { hold_reasons: ['tool:x'] }))).toBeNull();
    expect(store.serverWaitOf(turn('a', { active: false, hold_reasons: ['consent:r'] }))).toBeNull();
    expect(store.serverWaitOf(null)).toBeNull();
    expect(store.serverWaitOf({ hold_reasons: 'consent:r' })).toBeNull();
  });
});

describe('the lookup', () => {
  it('follows the poll, and changes identity only when a wait changes', () => {
    const before = lookupNow();
    poll([turn('c', { hold_reasons: ['consent:r'] }), turn('d', { awaiting_apply: true }), turn('e')]);
    const during = lookupNow();
    expect(during).not.toBe(before);
    expect([during('c'), during('d'), during('e'), during(null)]).toEqual(['consent', 'apply', null, null]);
    poll([turn('d', { awaiting_apply: true }), turn('c', { hold_reasons: ['consent:r', 'tool:x'] })]);
    expect(lookupNow()).toBe(during);
    poll([turn('c', { hold_reasons: ['tool:x'] })]);
    expect(lookupNow()('c')).toBeNull();
    expect(lookupNow()('d')).toBeNull();
  });

  it('a failed poll (an empty list) clears it; a malformed one changes nothing', () => {
    poll([turn('c', { hold_reasons: ['consent:r'] })]);
    const held = lookupNow();
    poll(undefined);
    poll('nope');
    expect(lookupNow()).toBe(held);
    poll([]);
    expect(lookupNow()('c')).toBeNull();
  });
});

describe('a collapsed folder', () => {
  const conv = (id: string) => ({ id: `conv-${id}`, conversation: { id } });
  const folder = { id: 'f', folder: { id: 'f' }, children: [conv('a'), conv('b'), conv('s')] };

  it('counts what the server reports for a conversation this window is not streaming', () => {
    const r = rollUpFolderStatus(folder, {
      streamingIds: new Set(['s']), runStatusCounts: {},
      serverWait: id => (id === 'a' ? 'consent' : id === 'b' ? 'apply' : null),
    })!;
    expect(r.waitingBy).toEqual({ consent: 1, context: 0, apply: 1, question: 0 });
    expect(r.processing).toBe(1);
  });

  it('the server answer wins over the stream for the same conversation, and is not counted twice', () => {
    const r = rollUpFolderStatus(folder, {
      streamingIds: new Set(['a']), runStatusCounts: {},
      isWaitingOnUser: () => false, serverWait: id => (id === 'a' ? 'context' : null),
    })!;
    expect([r.waiting, r.waitingBy.context, r.processing]).toEqual([1, 1, 0]);
  });
});

describe('MUIChatHistory (seam)', () => {
  const src = fs.readFileSync(path.join(__dirname, '..', '..', 'components', 'MUIChatHistory.tsx'), 'utf8');

  it('reads the server wait, and draws it without the streaming mark', () => {
    expect(src).toMatch(/import \{[^}]*useServerWaitLookup[^}]*\} from '\.\.\/utils\/serverWaitStore'/);
    expect(src).toContain('const serverWait = useServerWaitLookup();');
    expect(src).toContain('const rowServerWait = convId ? serverWait(convId) : null;');
    for (const [name, reason] of [['rowAwaitingApply', 'apply'], ['rowAwaitingRecovery', 'context'],
      ['rowAwaitingConsent', 'consent']]) {
      const decl = src.match(new RegExp(`const ${name} = ([^;]*);`))![1];
      expect(decl).toContain(`|| rowServerWait === '${reason}'`);
    }
    const compute = src.match(/const folderRollup = ([^;]*);/)![1];
    expect(compute).toMatch(/^\s*serverWait,$/m);
  });
});
