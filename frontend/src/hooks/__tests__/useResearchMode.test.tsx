/**
 * @jest-environment jsdom
 *
 * useResearchMode against stub records: what a choice, the chip's × and
 * the footer pick write, and to which layer (design/research-modes.md,
 * "Composer mode control").
 */
import { renderHook, act } from '@testing-library/react';
import { armOverlay, armedOverlay, takeOverlay } from '../../utils/researchMode';

const mockChat: any = {
    conversations: [], folders: [], currentConversationId: 'c1',
    updateFolder: jest.fn(), setConversationResearchPreference: jest.fn(),
};
const mockProject: any = { currentProject: null, updateProject: jest.fn() };
jest.mock('../../context/ChatContext', () => ({ useChatContext: () => mockChat }));
jest.mock('../../context/ProjectContext', () => ({ useProject: () => mockProject }));
// eslint-disable-next-line import/first
import { useResearchMode } from '../useResearchMode';

const records = (conv: any, folder: any, project: any) => {
    mockChat.conversations = [{ id: 'c1', folderId: 'f1', researchPreference: conv }];
    mockChat.folders = [{ id: 'f1', researchPreference: folder }];
    mockProject.currentProject = { id: 'p1', settings: { researchPreference: project } };
};

beforeEach(() => {
    jest.clearAllMocks();
    armOverlay('c1', null);
    records(null, null, null);
});

describe('useResearchMode', () => {
    it('a one-question choice saves nothing and is shown until sent', () => {
        const { result } = renderHook(() => useResearchMode());
        act(() => result.current.choose({ rigor: 'quick', evidence: 'off', posture: 'act', output: 'brief' }, false, true));
        expect(mockChat.setConversationResearchPreference).not.toHaveBeenCalled();
        expect(result.current.mode.rigor).toBe('quick');
        expect(result.current.sources.rigor).toBe('question');
        let spent: unknown = null;
        act(() => { spent = takeOverlay('c1'); });
        expect(spent).toEqual({ rigor: 'quick', output: 'brief' });   // what the send spends
    });

    it('a kept choice is saved on the conversation', () => {
        const { result } = renderHook(() => useResearchMode());
        act(() => result.current.choose({ rigor: 'deep', evidence: 'off', posture: 'act', output: 'conversational' }, true, true));
        expect(mockChat.setConversationResearchPreference).toHaveBeenCalledWith('c1', { rigor: 'deep' });
        expect(armedOverlay('c1')).toBeNull();
    });

    it('the footer pick is for the next question', async () => {
        records({ rigor: 'deep' }, null, null);
        const { result } = renderHook(() => useResearchMode());
        await act(() => result.current.setRigor('quick'));
        expect(armedOverlay('c1')).toEqual({ rigor: 'quick' });
        await act(() => result.current.setRigor('deep'));   // back to what is saved
        expect(armedOverlay('c1')).toBeNull();
        expect(mockChat.setConversationResearchPreference).not.toHaveBeenCalled();
    });

    it('the × clears the mode on the conversation, folder and project, and what is held', async () => {
        // 2026-12-04: the × wrote "standard" on this conversation only, so a
        // project's Quick stayed on in every conversation that inherits it.
        records({ rigor: 'quick' }, { rigor: 'quick', evidence: 'cited' }, { rigor: 'quick' });
        armOverlay('c1', { output: 'brief' });
        const { result } = renderHook(() => useResearchMode());
        expect(result.current.mode).toMatchObject({ rigor: 'quick', evidence: 'cited', output: 'brief' });
        await act(() => result.current.turnOff());
        expect(armedOverlay('c1')).toBeNull();
        expect(mockChat.setConversationResearchPreference).toHaveBeenCalledWith('c1', null);
        expect(mockChat.updateFolder).toHaveBeenCalledWith(expect.objectContaining({ id: 'f1', researchPreference: null }));
        expect(mockProject.updateProject).toHaveBeenCalledWith('p1', { settings: { researchPreference: null } });
    });

    it('the × leaves a layer that sets none of it alone', async () => {
        records(null, null, { rigor: 'quick' });
        const { result } = renderHook(() => useResearchMode());
        await act(() => result.current.turnOff());
        expect(mockChat.setConversationResearchPreference).not.toHaveBeenCalled();
        expect(mockChat.updateFolder).not.toHaveBeenCalled();
        expect(mockProject.updateProject).toHaveBeenCalledTimes(1);
    });
});
