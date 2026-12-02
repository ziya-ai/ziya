/**
 * @jest-environment jsdom
 *
 * useHandoffDraftRequest — the "Ask the model to draft it" path must be a
 * BACKGROUND, NON-PERSISTED turn: nothing in the composer, nothing streamed
 * into the transcript, the draft read back from the record, and a LOCAL
 * (muted, role 'system') notice added afterwards.  See
 * design/conversation-handoff.md, "who drafts".
 *
 * The turn's MODEL is the one thing it does not inherit from a normal send:
 * drafting defaults to the `medium` tier (the standard model) and only falls
 * back to the conversation's own pin when asked to, or when the tier table
 * cannot be read.
 */
import React from 'react';
import { renderHook, act } from '@testing-library/react';

const mockRunBackgroundTurn = jest.fn();
const mockGetHandoffState = jest.fn();
const mockAddMessageToConversation = jest.fn();
const mockResolveDraftTierModel = jest.fn();

// uuid is ESM-only; stub so the hook's import resolves under jest.
jest.mock('uuid', () => ({ v4: () => 'test-uuid' }));
jest.mock('../../apis/chatApi', () => ({ runBackgroundTurn: (...a: any[]) => mockRunBackgroundTurn(...a) }));
jest.mock('../../api/handoffApi', () => ({ getHandoffState: (...a: any[]) => mockGetHandoffState(...a) }));
jest.mock('../../utils/handoffDraftModel', () => ({
    DEFAULT_DRAFT_TIER: 'medium',
    resolveDraftTierModel: (...a: any[]) => mockResolveDraftTierModel(...a),
}));
jest.mock('../../context/ActiveChatContext', () => ({
    useActiveChat: () => ({
        currentConversationId: 'c1',
        currentMessages: [
            { role: 'human', content: 'q1' },
            { role: 'assistant', content: 'a1', muted: true },
            { role: 'human', content: 'q2' },
        ],
        addMessageToConversation: mockAddMessageToConversation,
    }),
}));
const mockHydrate = jest.fn();
jest.mock('../../utils/conversationHydration', () => ({
    hydrateConversationMessages: (...a: any[]) => mockHydrate(...a),
}));
jest.mock('../../context/ConversationListContext', () => ({
    useConversationList: () => ({
        conversations: [
            { id: 'c1', projectId: 'p', messages: [] },
            { id: 'other', projectId: 'p2', _isShell: true, messages: [{ role: 'human', content: 'first only' }] },
            { id: 'full', projectId: 'p', messages: [{ role: 'human', content: 'x' }] },
        ],
    }),
}));
jest.mock('../../context/ProjectContext', () => ({
    useProject: () => ({ currentProject: { id: 'p', name: 'P', path: '/p' }, activeSkillPrompts: '[skill]' }),
}));
jest.mock('../../context/FolderContext', () => ({ useFolderContext: () => ({ checkedKeys: ['a.py'] }) }));
jest.mock('../useResolvedModelPin', () => ({ useResolvedModelPin: () => ({ resolveFor: () => ({ model: 'pinned', scope: 'conversation', persistent: true }) }) }));

// The response of a turn held for its diffs is not in currentMessages yet;
// it lives in the streamed-content map until the turn ends.
const mockStreamed = new Map<string, string>();
jest.mock('../../context/StreamedContentContext', () => ({
    useStreamedContentRef: () => ({ current: { streamedContentMap: mockStreamed, reasoningContentMap: new Map() } }),
}));

import { useHandoffDraftRequest, DRAFT_REQUEST_PROMPT } from '../useHandoffDraftRequest';
import { applyDiffWaitEvent, clearDiffWait } from '../../utils/diffWaitStore';

afterEach(() => { mockStreamed.clear(); clearDiffWait('c1'); });

test('a turn held for its diffs: the draft is written from history plus the finished response', async () => {
    mockGetHandoffState.mockResolvedValue({ draft: null });
    mockStreamed.set('c1', 'Here is the fix, apply both diffs.');
    applyDiffWaitEvent('c1', { state: 'waiting', total: 2, remaining: 2, remaining_paths: [] });
    const { result } = renderHook(() => useHandoffDraftRequest());
    await act(async () => { await result.current('c1'); });
    const [messages] = mockRunBackgroundTurn.mock.calls[0];
    expect(messages.map((m: any) => [m.role, m.content])).toEqual([
        ['human', 'q1'], ['human', 'q2'], ['assistant', 'Here is the fix, apply both diffs.'],
    ]);
});

test('streamed text is not appended when the turn is not held (it would be a partial response)', async () => {
    mockGetHandoffState.mockResolvedValue({ draft: null });
    mockStreamed.set('c1', 'half a sent');
    const { result } = renderHook(() => useHandoffDraftRequest());
    await act(async () => { await result.current('c1'); });
    expect(mockRunBackgroundTurn.mock.calls[0][0].map((m: any) => m.content)).toEqual(['q1', 'q2']);
});

beforeEach(() => {
    jest.clearAllMocks();
    mockRunBackgroundTurn.mockResolvedValue(undefined);
    mockResolveDraftTierModel.mockResolvedValue('standard-model');
});

test('runs a full-context background turn on the MEDIUM tier by default and adds a muted local notice', async () => {
    mockGetHandoffState.mockResolvedValue({ draft: { document: '## Objective\nx', generatedAt: 1 } });
    const { result } = renderHook(() => useHandoffDraftRequest());
    let draft: any;
    await act(async () => { draft = await result.current('c1'); });

    expect(draft.document).toBe('## Objective\nx');
    // Same context a real send would carry: non-muted history, checked files,
    // skills — and the drafting instruction as the question.
    const [messages, question, files, cid, opts] = mockRunBackgroundTurn.mock.calls[0];
    expect(messages.map((m: any) => m.content)).toEqual(['q1', 'q2']);
    expect(question).toBe(DRAFT_REQUEST_PROMPT);
    expect(files).toEqual(['a.py']);
    expect(cid).toBe('c1');
    expect(opts.activeSkillPrompts).toBe('[skill]');
    // The model is NOT the conversation's pin: the default tier resolved
    // through the tier table pins the turn.
    expect(mockResolveDraftTierModel).toHaveBeenCalledWith('medium');
    expect(opts.resolvedModelPin).toEqual({ model: 'standard-model', scope: 'conversation', persistent: false });
    // The notice is local: system role + muted, so no send path includes it.
    const [notice, target] = mockAddMessageToConversation.mock.calls[0];
    expect(target).toBe('c1');
    expect(notice.role).toBe('system');
    expect(notice.muted).toBe(true);
    expect(notice.handoffNotice).toEqual({ kind: 'drafted' });
});

test('an explicit tier is resolved and pinned', async () => {
    mockGetHandoffState.mockResolvedValue({ draft: null });
    mockResolveDraftTierModel.mockResolvedValue('big-model');
    const { result } = renderHook(() => useHandoffDraftRequest());
    await act(async () => { await result.current('c1', { tier: 'large' }); });
    expect(mockResolveDraftTierModel).toHaveBeenCalledWith('large');
    expect(mockRunBackgroundTurn.mock.calls[0][4].resolvedModelPin.model).toBe('big-model');
});

test("tier null means the conversation's own model: its pin is used", async () => {
    mockGetHandoffState.mockResolvedValue({ draft: null });
    mockResolveDraftTierModel.mockResolvedValue(null);
    const { result } = renderHook(() => useHandoffDraftRequest());
    await act(async () => { await result.current('c1', { tier: null }); });
    expect(mockResolveDraftTierModel).toHaveBeenCalledWith(null);
    expect(mockRunBackgroundTurn.mock.calls[0][4].resolvedModelPin).toEqual({ model: 'pinned', scope: 'conversation', persistent: true });
});

test('an unreadable tier table falls back to the conversation pin rather than failing the draft', async () => {
    mockGetHandoffState.mockResolvedValue({ draft: null });
    mockResolveDraftTierModel.mockResolvedValue(null);
    const { result } = renderHook(() => useHandoffDraftRequest());
    await act(async () => { await result.current('c1'); });
    expect(mockRunBackgroundTurn).toHaveBeenCalledTimes(1);
    expect(mockRunBackgroundTurn.mock.calls[0][4].resolvedModelPin.model).toBe('pinned');
});

test('no notice when the model finished without saving a draft', async () => {
    mockGetHandoffState.mockResolvedValue({ draft: null });
    const { result } = renderHook(() => useHandoffDraftRequest());
    let draft: any;
    await act(async () => { draft = await result.current('c1'); });
    expect(draft).toBeNull();
    expect(mockAddMessageToConversation).not.toHaveBeenCalled();
});

test('the reason no draft was saved reaches the caller', async () => {
    // Seam: what the stream carried (runBackgroundTurn) -> describeNoDraft -> onNoDraft.
    mockGetHandoffState.mockResolvedValue({ draft: null });
    mockRunBackgroundTurn.mockResolvedValueOnce({
        text: '', endReason: null,
        toolResults: [{ name: 'handoff_write', result: 'ERROR: Could not save the handoff draft: disk full.' }],
    });
    const onNoDraft = jest.fn();
    const { result } = renderHook(() => useHandoffDraftRequest());
    await act(async () => { await result.current('c1', { onNoDraft }); });
    expect(onNoDraft).toHaveBeenCalledTimes(1);
    expect(onNoDraft.mock.calls[0][0]).toMatch(/handoff_write failed.*disk full/);
});

test('onNoDraft is not called when a draft was saved', async () => {
    mockGetHandoffState.mockResolvedValue({ draft: { document: 'doc', generatedAt: 1 } });
    const onNoDraft = jest.fn();
    const { result } = renderHook(() => useHandoffDraftRequest());
    await act(async () => { await result.current('c1', { onNoDraft }); });
    expect(onNoDraft).not.toHaveBeenCalled();
});

// "Hand off…" on a sidebar row opens the drawer for a conversation the window
// is not showing.  The draft must be written for THAT conversation, from its
// own full messages; the hook used to refuse ("Open the conversation before
// asking for a draft") and the drawer greyed the button out.
describe('a conversation the window is not showing', () => {
    test('is drafted from its own full messages, not the window\'s', async () => {
        mockGetHandoffState.mockResolvedValue({ draft: { document: 'doc', generatedAt: 1 } });
        mockHydrate.mockResolvedValue({
            source: 'idb', projectId: 'p2',
            messages: [
                { role: 'human', content: 'other q' },
                { role: 'assistant', content: 'dead end', muted: true },
                { role: 'assistant', content: 'other a' },
            ],
        });
        const { result } = renderHook(() => useHandoffDraftRequest());
        let draft: any;
        await act(async () => { draft = await result.current('other'); });

        expect(draft.document).toBe('doc');
        // The sidebar's record is a shell (first and last message only): it
        // is not offered as the source, so the full record is loaded.
        expect(mockHydrate).toHaveBeenCalledWith('other', { local: null, projectId: 'p2' });
        const [messages, question, files, cid] = mockRunBackgroundTurn.mock.calls[0];
        expect(messages.map((m: any) => m.content)).toEqual(['other q', 'other a']);
        expect(question).toBe(DRAFT_REQUEST_PROMPT);
        // The window's checked files belong to the conversation on screen.
        expect(files).toEqual([]);
        expect(cid).toBe('other');
        // Read back, and the notice added, on the conversation drafted.
        expect(mockGetHandoffState).toHaveBeenCalledWith('other', 'p2');
        expect(mockAddMessageToConversation.mock.calls[0][1]).toBe('other');
    });

    test('a full record already in memory is offered to the loader', async () => {
        mockGetHandoffState.mockResolvedValue({ draft: null });
        mockHydrate.mockResolvedValue({ source: 'local', messages: [{ role: 'human', content: 'x' }] });
        const { result } = renderHook(() => useHandoffDraftRequest());
        await act(async () => { await result.current('full'); });
        expect(mockHydrate.mock.calls[0][1].local).toMatchObject({ id: 'full' });
    });

    test('nothing to draft from: fails with a reason and sends nothing', async () => {
        mockHydrate.mockResolvedValue({ source: 'empty', messages: [] });
        const { result } = renderHook(() => useHandoffDraftRequest());
        await expect(result.current('other')).rejects.toThrow(/no messages/i);
        mockHydrate.mockResolvedValue({ source: 'empty', messages: [], error: new Error('503') });
        await expect(result.current('other')).rejects.toThrow(/could not load/i);
        expect(mockRunBackgroundTurn).not.toHaveBeenCalled();
    });

    test('control: the conversation on screen is drafted from memory, with its files', async () => {
        mockGetHandoffState.mockResolvedValue({ draft: null });
        const { result } = renderHook(() => useHandoffDraftRequest());
        await act(async () => { await result.current('c1'); });
        expect(mockHydrate).not.toHaveBeenCalled();
        expect(mockRunBackgroundTurn.mock.calls[0][2]).toEqual(['a.py']);
    });
});
