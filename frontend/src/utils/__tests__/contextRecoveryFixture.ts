/** A recovery record as app/utils/overflow_recovery.plan returns it for the
 *  file-heavy case; shared by the util and card tests.  Jest treats every file under
 *  __tests__ as a suite, hence the one check at the end. */
import type { RecoveryRecord } from '../contextRecovery';

export const fileHeavy = (): RecoveryRecord => ({
    turnStartedBy: 'person', decidedBy: 'person', outcome: 'card',
    limit: 1_000_000, fitTokens: 950_000, turnCount: 4,
    attempts: [{ iteration: 6, tokens: 1_090_000, outcome: 'refused' }],
    steps: [
        { kind: 'fold', summary: 'Folded 9 older tool results', items: [], savedTokens: 50_000, undoable: false },
        { kind: 'tools_within_reach', summary: 'Moved 79 unused tools and 0 skills within reach',
          items: [{ key: 'mcp:slack', tokens: 20_000, count: 79, kept: [] }], savedTokens: 20_000, undoable: true },
    ],
    breakdown: {
        filesSelected: 490_000, filesAuto: 310_000, toolOutputEarlier: 90_000, toolOutputThisTurn: 0,
        chat: 110_000, toolsAndSkills: 10_000, ast: 10_000, dominant: 'files_selected',
        largest: [{ kind: 'file', ref: 'written_a.py', tokens: 200_000 }, { kind: 'turn', ref: 2, tokens: 40_000 }],
    },
    options: [
        { id: 'remove_auto_files', appliesTo: 'either', savedTokens: 310_000, preselected: true,
          items: [{ path: 'written_a.py', tokens: 200_000, owner: 'auto' }, { path: 'written_b.py', tokens: 110_000, owner: 'inherited' }] },
        { id: 'remove_selected_files', appliesTo: 'either', savedTokens: 0, preselected: false,
          items: [{ path: 'chatApi.ts', tokens: 61_000, lastTouch: null }, { path: 'server.py', tokens: 142_000, lastTouch: 2 }] },
        { id: 'mute_turns', appliesTo: 'resume', savedTokens: 40_000, preselected: true,
          items: [{ turn: 2, tokens: 40_000, preview: 'stack trace', preselected: true },
                  { turn: 3, tokens: 20_000, preview: 'detour', preselected: false }] },
    ],
    destinations: {
        resume: { projectedTokens: 670_000, fits: true },
        handoff: { projectedTokens: 520_000, fits: true, projectedWithAllFiles: 830_000,
                   projectedWithNoFiles: 30_000, hasDraft: true },
    },
    recommendation: { destination: 'resume', optionIds: ['remove_auto_files', 'mute_turns'], because: 'files you selected are most of the prompt; folding, muting and handing off do not remove them; the suggested changes leave 67% here' },
});

it('the fixture is a record for a card', () => {
    expect(fileHeavy().outcome).toBe('card');
});
