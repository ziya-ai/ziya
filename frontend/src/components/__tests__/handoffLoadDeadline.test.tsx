/** @jest-environment jsdom */
import React from 'react';
import { render, screen, act } from '@testing-library/react';
import '@testing-library/jest-dom';
import { SINGLE_TIMEOUT_MS, _muteDiagnosisForTests } from '../../api/timedFetch';
const mockErrors: string[] = [];
jest.mock('uuid', () => ({ v4: () => 'id' }));
jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => ({ streamingConversations: new Set() }) }));
jest.mock('../../context/ConversationListContext', () => ({ useConversationList: () => ({ conversations: [{ id: 'A', projectId: 'home' }, { id: 'B', projectId: 'home' }] }) }));
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../hooks/useHandoffDraftRequest', () => ({ useHandoffDraftRequest: () => () => {} }));
jest.mock('../../hooks/useSendPayload', () => ({ useSendPayload: () => ({}) }));
jest.mock('../../utils/handoffDraftModel', () => ({ DRAFT_TIER_LABELS: {}, DRAFT_TIER_ORDER: [], fetchModelTiers: async () => ({ tiers: [] }), readDraftTier: () => 'medium' }));
jest.mock('antd', () => {
  const R = require('react');
  return { ...jest.requireActual('antd'),
    Drawer: ({ open, title, children, footer }: any) => open ? R.createElement('div', {}, title, children, footer) : null,
    message: { error: (s: string) => mockErrors.push(s) },
  };
});
import HandoffDrawer from '../HandoffDrawer';
const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
let mode: 'headers' | 'body' | 'ok';
let signal: AbortSignal | null | undefined;
beforeEach(() => {
  // The timeout diagnosis probes through the same fetch and would replace `signal`.
  _muteDiagnosisForTests();
  jest.useFakeTimers(); mockErrors.length = 0;
  global.fetch = jest.fn((url: string, init?: RequestInit) => {
    signal = init?.signal;
    const pending = () => new Promise((_r, reject) => signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError'))));
    if (mode === 'headers') return pending();
    const id = url.includes('/chats/A/') ? 'A' : 'B';
    return Promise.resolve({ ok: true, json: mode === 'body' ? pending : async () => ({ title: id, draft: { document: `draft ${id}` }, additionalFiles: [], openBeads: [], predecessors: [] }) });
  }) as any;
});
afterEach(() => { jest.clearAllTimers(); jest.useRealTimers(); });
it.each(['headers', 'body'] as const)('unlocks the editor and shows a %s timeout without exposing the previous draft; reopening retries', async stall => {
  mode = 'ok'; const view = render(<HandoffDrawer conversationId="A" onClose={() => {}} />); await act(flush);
  const editor = () => document.querySelector('textarea')!;
  expect(editor()).toHaveValue('draft A');
  mode = stall; view.rerender(<HandoffDrawer conversationId="B" onClose={() => {}} />); await act(flush);
  expect(editor()).toBeDisabled();
  await act(async () => { jest.advanceTimersByTime(SINGLE_TIMEOUT_MS); await flush(); });
  expect(editor()).not.toBeDisabled(); expect(editor()).toHaveValue('');
  expect(mockErrors).toEqual([expect.stringMatching(/Load handoff state timed out/)]);
  expect(signal?.aborted).toBe(true);
  view.rerender(<HandoffDrawer conversationId={null} onClose={() => {}} />);
  mode = 'ok'; view.rerender(<HandoffDrawer conversationId="B" onClose={() => {}} />); await act(flush);
  expect(editor()).toHaveValue('draft B');
  expect(global.fetch).toHaveBeenLastCalledWith('/api/v1/projects/home/chats/B/handoff', expect.anything());
});
