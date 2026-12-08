/**
 * @jest-environment jsdom
 *
 * WriteGrantsChip — standing consent grants, visible and revocable
 * (design/scope-consent.md D4).
 *
 * Seam under test: GET /api/consent/grants?conversation_id= becomes a chip
 * in the input-box row (absent when nothing stands); opening it lists each
 * grant; Revoke DELETEs /api/consent/grants/{id} and the row leaves; a
 * consent_answered frame refreshes the list so a grant made a moment ago
 * appears without a reload.
 *
 * The chip is raised only by a grant wider than what the approval panel
 * opens on (reported 2026-12-05: a chip for every conversation-length
 * approval of a file or a tool op was noise).  Narrow grants raise no chip
 * and are still listed, and revocable, when a wide grant raises it.
 *
 * Each row says what the grant is and where it came from (same report: a
 * whole-project grant whose row gave no hint of either): the stored rule
 * as text, and the conversation whose approval made it.
 */

import React from 'react';
import { render, screen, fireEvent, waitFor, act, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import WriteGrantsChip, {
  agoText, askedForText, chipText, grantTarget, isWideGrant, originConversation, ruleTone, wideFirst,
} from '../WriteGrantsChip';
import { CONSENT_ANSWERED_EVENT } from '../../utils/consentStore';

jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../context/ConversationListContext', () => ({
  useConversationList: () => ({
    conversations: [{ id: 'conv-9', title: 'Fix sidebar overflow' }, { id: 'conv-8', title: '' }],
  }),
}));

const grant = (over: Record<string, unknown> = {}) => ({
  id: 'g1', tool: 'file_write', level: 'conversation', root: '/p', conversation_id: 'conv-1',
  op: null, path: '/p/frontend/src', kind: 'dir', rule: 'RULE src conv',
  granted_at: Date.now() / 1000 - 720, used: 7, path_display: 'frontend/src', ...over,
});

// The two shapes an approval at the panel's opening choice leaves behind
// when kept for the conversation: the exact file, and one tool op.
const narrowFile = (over: Record<string, unknown> = {}) => grant({
  id: 'n-file', tool: 'git', kind: 'file', path: '/p/app/x.py', path_display: 'app/x.py',
  rule: 'RULE narrow file', ...over,
});
const narrowOp = (over: Record<string, unknown> = {}) => grant({
  id: 'n-op', tool: 'git', op: 'commit', kind: null, path: null, path_display: undefined,
  rule: 'RULE narrow op', ...over,
});

/** Resolves once the component has received the grants list at least `n` times. */
const listsServed = async (n = 1) => {
  await waitFor(() => expect(
    fetchMock.mock.calls.filter(c => String(c[0]).startsWith('/api/consent/grants') && !c[1]?.method),
  ).toHaveLength(n));
  await act(async () => { await Promise.resolve(); });
};

let fetchMock: jest.Mock;
let served: unknown[];

beforeEach(() => {
  served = [];
  fetchMock = jest.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'DELETE') return { ok: true, status: 200, json: async () => ({}) } as any;
    if (url.startsWith('/api/consent/grants')) return { ok: true, status: 200, json: async () => served } as any;
    return { ok: false, status: 404, json: async () => ({}) } as any;
  });
  (global as any).fetch = fetchMock;
});

describe('WriteGrantsChip', () => {
  it('renders nothing when no grant stands, and asks for this conversation', async () => {
    const { container } = render(<WriteGrantsChip conversationId="conv-1" />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(fetchMock.mock.calls[0][0]).toBe('/api/consent/grants?conversation_id=conv-1');
    expect(container.querySelector('[data-testid="write-grants-chip"]')).toBeNull();
  });

  it('shows a chip naming the first grant and the count, and the table on click', async () => {
    served = [grant(), grant({ id: 'g2', kind: 'file', path_display: 'app/x.py', rule: 'RULE x' }),
              grant({ id: 'g3', level: 'project', kind: 'project', path_display: '', rule: 'RULE all' })];
    render(<WriteGrantsChip conversationId="conv-1" />);
    const chip = await screen.findByTestId('write-grants-chip');
    expect(chip).toHaveTextContent('3 write grants · frontend/src/** +2');
    fireEvent.click(chip);
    const rows = await screen.findAllByTestId('write-grant-row');
    expect(rows).toHaveLength(3);
    // The stored rule is the row's title: what the panel showed is what stands.
    expect(rows[0]).toHaveAttribute('title', 'RULE src conv');
    expect(rows[0]).toHaveTextContent('12 min ago');
    expect(rows[0]).toHaveTextContent('used 7×');
    // Wide grants are listed first: the directory, the project, then the file.
    expect(rows[1]).toHaveTextContent('whole project');
    expect(rows[1]).toHaveTextContent('this project (all chats)');
    expect(rows[2]).toHaveAttribute('title', 'RULE x');
  });

  it('Revoke DELETEs the grant and the row leaves', async () => {
    served = [grant()];
    render(<WriteGrantsChip conversationId="conv-1" />);
    fireEvent.click(await screen.findByTestId('write-grants-chip'));
    const revoke = await screen.findByRole('button', { name: /revoke frontend\/src/i });
    served = [];
    fireEvent.click(revoke);
    await waitFor(() => {
      const del = fetchMock.mock.calls.find(c => c[1]?.method === 'DELETE');
      expect(del?.[0]).toBe('/api/consent/grants/g1');
    });
    await waitFor(() => expect(screen.queryByTestId('write-grants-chip')).toBeNull());
  });

  it('a consent_answered frame refreshes the list, so a new grant appears without a reload', async () => {
    const { container } = render(<WriteGrantsChip conversationId="conv-1" />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(container.querySelector('[data-testid="write-grants-chip"]')).toBeNull();
    served = [grant()];
    act(() => {
      document.dispatchEvent(new CustomEvent(CONSENT_ANSWERED_EVENT, {
        detail: { request_id: 'conv:conv-1:t1', decision: 'approve', scope: 'conversation' },
      }));
    });
    expect(await screen.findByTestId('write-grants-chip')).toHaveTextContent('1 write grant · frontend/src/**');
  });
});

describe('WriteGrantsChip: only a wide grant raises the chip', () => {
  it('conversation grants at the file or the tool op raise no chip', async () => {
    served = [narrowFile(), narrowFile({ id: 'n-file-2', path_display: 'app/y.py' }), narrowOp()];
    const { container } = render(<WriteGrantsChip conversationId="conv-1" />);
    // The list did arrive with three grants in it; the absence below is a decision, not an empty answer.
    await listsServed();
    expect(await (await fetchMock.mock.results[0].value).json()).toHaveLength(3);
    expect(container.querySelector('[data-testid="write-grants-chip"]')).toBeNull();
  });

  it.each([
    ['a directory for this conversation', grant({ id: 'w' }), 'frontend/src/**'],
    ['the whole project for this conversation', grant({ id: 'w', kind: 'project', path_display: '' }), 'whole project'],
    ['a file kept for the project', narrowFile({ id: 'w', level: 'project', conversation_id: null }), 'app/x.py'],
    ['a tool op kept for the project', narrowOp({ id: 'w', level: 'project', conversation_id: null }), 'git commit'],
  ])('%s raises it', async (_name, wide, target) => {
    served = [wide];
    render(<WriteGrantsChip conversationId="conv-1" />);
    expect(await screen.findByTestId('write-grants-chip')).toHaveTextContent(`1 write grant · ${target}`);
  });

  it('names the wide grant, and lists the narrow ones with it so they can be revoked', async () => {
    // Server order puts the narrow grants first; the chip must not be named after one.
    served = [narrowFile(), narrowOp(), grant({ id: 'w' })];
    render(<WriteGrantsChip conversationId="conv-1" />);
    const chip = await screen.findByTestId('write-grants-chip');
    expect(chip).toHaveTextContent('3 write grants · frontend/src/** +2');
    fireEvent.click(chip);
    const rows = await screen.findAllByTestId('write-grant-row');
    expect(rows.map(r => r.getAttribute('title'))).toEqual(['RULE src conv', 'RULE narrow file', 'RULE narrow op']);
    fireEvent.click(await screen.findByRole('button', { name: /revoke app\/x\.py/i }));
    await waitFor(() => {
      const del = fetchMock.mock.calls.find(c => c[1]?.method === 'DELETE');
      expect(del?.[0]).toBe('/api/consent/grants/n-file');
    });
  });

  it('revoking the last wide grant takes the chip down although narrow grants still stand', async () => {
    served = [grant({ id: 'w' }), narrowOp()];
    render(<WriteGrantsChip conversationId="conv-1" />);
    fireEvent.click(await screen.findByTestId('write-grants-chip'));
    const revoke = await screen.findByRole('button', { name: /revoke frontend\/src/i });
    served = [narrowOp()];
    fireEvent.click(revoke);
    await waitFor(() => expect(screen.queryByTestId('write-grants-chip')).toBeNull());
  });

  it('a narrow approval answered a moment ago raises nothing; widening does', async () => {
    const { container } = render(<WriteGrantsChip conversationId="conv-1" />);
    await listsServed(1);
    const answered = () => act(() => {
      document.dispatchEvent(new CustomEvent(CONSENT_ANSWERED_EVENT, {
        detail: { request_id: 'conv:conv-1:t1', decision: 'approve', scope: 'conversation' },
      }));
    });
    served = [narrowFile()];
    answered();
    await listsServed(2);
    expect(container.querySelector('[data-testid="write-grants-chip"]')).toBeNull();
    served = [narrowFile(), grant({ id: 'w' })];
    answered();
    expect(await screen.findByTestId('write-grants-chip')).toHaveTextContent('2 write grants · frontend/src/** +1');
  });
});

describe('WriteGrantsChip: a row says what the grant is and where it came from', () => {
  // The grant as reported: whole project, every chat, nothing else on the row.
  const projectWide = (over: Record<string, unknown> = {}) => grant({
    id: 'pw', level: 'project', kind: 'project', path: '/p', path_display: '', conversation_id: null,
    rule: '`file_write` may write anywhere in this project (never `.git` or the install directory) '
      + 'in every conversation of this project, until revoked without asking.',
    ...over,
  });
  const details = async () => {
    render(<WriteGrantsChip conversationId="conv-1" />);
    fireEvent.click(await screen.findByTestId('write-grants-chip'));
    return screen.findAllByTestId('write-grant-detail');
  };

  it('shows the stored rule as text under the row', async () => {
    served = [projectWide()];
    const [detail] = await details();
    expect(within(detail).getByTestId('write-grant-rule')).toHaveTextContent(
      '`file_write` may write anywhere in this project (never `.git` or the install directory) '
      + 'in every conversation of this project, until revoked without asking.');
  });

  it('links a project grant to the conversation whose approval made it', async () => {
    served = [projectWide({ granted_in: 'conv-9', tool_call_id: 't1', asked_for: ['README.md', 'docs/a.md'] })];
    const [detail] = await details();
    const link = within(detail).getByRole('link', { name: 'Fix sidebar overflow' });
    expect(link).toHaveAttribute('href', 'ziya://chat/conv-9');
    expect(within(detail).getByTestId('write-grant-origin')).toHaveTextContent(
      'Granted in Fix sidebar overflow · asked for README.md +1');
  });

  it('a grant stored before origins were recorded says so instead of saying nothing', async () => {
    served = [projectWide()];
    const [detail] = await details();
    expect(within(detail).getByTestId('write-grant-origin')).toHaveTextContent(
      'Origin not recorded (granted before origins were stored).');
    expect(within(detail).queryByRole('link')).toBeNull();
  });

  it('names this conversation, an untitled one, and one that is not listed', async () => {
    served = [
      grant({ id: 'here', granted_in: 'conv-1' }),
      projectWide({ id: 'untitled', granted_in: 'conv-8' }),
      projectWide({ id: 'gone', granted_in: 'gone-1234-5678', answered_by: 'terminal' }),
    ];
    const [here, untitled, gone] = await details();
    expect(here).toHaveTextContent('Granted in this conversation');
    expect(within(here).queryByRole('link')).toBeNull();
    expect(within(untitled).getByRole('link', { name: 'an untitled conversation' }))
      .toHaveAttribute('href', 'ziya://chat/conv-8');
    expect(gone).toHaveTextContent(
      'Granted in a conversation not in the conversation list (gone-123) · answered at the terminal');
    expect(within(gone).queryByRole('link')).toBeNull();
  });

  it('a conversation grant from before origins were recorded is still attributed to its conversation', async () => {
    served = [grant()];  // conversation_id conv-1, no granted_in
    const [detail] = await details();
    expect(within(detail).getByTestId('write-grant-origin')).toHaveTextContent('Granted in this conversation');
  });

  it('every row has its detail, in the same order', async () => {
    served = [narrowFile({ granted_in: 'conv-1', asked_for: ['app/x.py'] }), grant({ id: 'w', rule: 'RULE wide' })];
    const rows = await details();
    expect(screen.getAllByTestId('write-grant-row')).toHaveLength(2);
    expect(rows.map(r => within(r).getByTestId('write-grant-rule').textContent)).toEqual(['RULE wide', 'RULE narrow file']);
    // A file grant's row already names the file: no "asked for" repeat.
    expect(rows[1]).not.toHaveTextContent('asked for');
  });
});

describe('pure helpers', () => {
  it('ruleTone follows how wide the grant is', () => {
    expect(ruleTone(grant({ kind: 'project' }) as any)).toBe('#cf1322');
    expect(ruleTone(grant() as any)).toBe('#d48806');
    expect(ruleTone(narrowFile() as any)).toBe('#2dd4bf');
    expect(ruleTone(narrowOp() as any)).toBe('#2dd4bf');
    expect(ruleTone(narrowOp({ level: 'project' }) as any)).toBe('#d48806');
  });

  it('originConversation and askedForText read what was recorded', () => {
    expect(originConversation(grant({ granted_in: 'a', conversation_id: 'b' }) as any)).toBe('a');
    expect(originConversation(grant({ conversation_id: 'b' }) as any)).toBe('b');
    expect(originConversation(grant({ conversation_id: null }) as any)).toBeNull();
    expect(askedForText(grant({ asked_for: ['a.py'] }) as any)).toBe('a.py');
    expect(askedForText(grant({ asked_for: ['a.py', 'b.py', 'c.py'] }) as any)).toBe('a.py +2');
    expect(askedForText(grant({ asked_for: null }) as any)).toBe('');
    expect(askedForText(narrowFile({ asked_for: ['app/x.py'] }) as any)).toBe('');
  });

  it('isWideGrant: a directory, the project, or anything kept for the project', () => {
    expect(isWideGrant(grant() as any)).toBe(true);
    expect(isWideGrant(grant({ kind: 'project' }) as any)).toBe(true);
    expect(isWideGrant(narrowFile({ level: 'project' }) as any)).toBe(true);
    expect(isWideGrant(narrowOp({ level: 'project' }) as any)).toBe(true);
    expect(isWideGrant(narrowFile() as any)).toBe(false);
    expect(isWideGrant(narrowOp() as any)).toBe(false);
  });

  it('wideFirst keeps every grant and the server order within each group', () => {
    const all = [narrowFile(), grant({ id: 'w1' }), narrowOp(), grant({ id: 'w2', kind: 'project' })] as any[];
    expect(wideFirst(all).map(g => g.id)).toEqual(['w1', 'w2', 'n-file', 'n-op']);
    expect(wideFirst([])).toEqual([]);
  });

  it('grantTarget names what a grant covers', () => {
    expect(grantTarget(grant() as any)).toBe('frontend/src/**');
    expect(grantTarget(grant({ kind: 'file', path_display: 'a.py' }) as any)).toBe('a.py');
    expect(grantTarget(grant({ kind: 'project' }) as any)).toBe('whole project');
    expect(grantTarget(grant({ kind: null, path: null, tool: 'git', op: 'commit' }) as any)).toBe('git commit');
  });

  it('chipText counts and abbreviates', () => {
    expect(chipText([])).toBe('');
    expect(chipText([grant() as any])).toBe('1 write grant · frontend/src/**');
    expect(chipText([grant() as any, grant() as any])).toBe('2 write grants · frontend/src/** +1');
  });

  it('agoText buckets sensibly', () => {
    const now = 1_000_000_000_000;
    expect(agoText(now / 1000 - 10, now)).toBe('just now');
    expect(agoText(now / 1000 - 600, now)).toBe('10 min ago');
    expect(agoText(now / 1000 - 7200, now)).toBe('2 h ago');
    expect(agoText(now / 1000 - 3 * 86400, now)).toBe('3 days ago');
  });
});
