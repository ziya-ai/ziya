/**
 * "Ask the model to draft it" used to end with an empty text box and one
 * fixed sentence whatever had happened: handoff_write refused, the turn cut
 * short, or the model answering in prose without calling the tool.
 * describeNoDraft turns what the background turn's stream carried into the
 * reason shown to the user.
 */
import { describeNoDraft, type BackgroundTurnOutcome } from '../handoffDrafter';

const outcome = (o: Partial<BackgroundTurnOutcome>): BackgroundTurnOutcome =>
    ({ text: '', endReason: null, toolResults: [], ...o });

describe('describeNoDraft', () => {
    it('reports a failed handoff_write with the tool error', () => {
        const d = describeNoDraft(outcome({
            toolResults: [{ name: 'handoff_write', result: 'ERROR: Could not save the handoff draft: disk full.' }],
        }));
        expect(d).toMatch(/handoff_write failed/);
        expect(d).toContain('disk full');
    });

    it('recognises the mcp_ prefixed name and a refused call', () => {
        const d = describeNoDraft(outcome({
            toolResults: [{ name: 'mcp_handoff_write', result: 'BLOCKED: Tool call blocked: handoff_write has been called repeatedly' }],
        }));
        expect(d).toMatch(/handoff_write failed/);
    });

    it('a handoff_write that succeeded is not reported as the reason', () => {
        const d = describeNoDraft(outcome({
            toolResults: [{ name: 'handoff_write', result: '{"ok": true, "action": "created"}' }],
        }));
        expect(d).toMatch(/reported success/);
        expect(d).not.toMatch(/failed/);
    });

    it('reports a turn that ended early', () => {
        expect(describeNoDraft(outcome({ endReason: 'no_activity' }))).toMatch(/no_activity/);
    });

    it('reports that the tool was never called, with the end of what the model said', () => {
        const d = describeNoDraft(outcome({
            text: 'x'.repeat(500) + ' I cannot summarise this conversation.',
            toolResults: [{ name: 'chat_read', result: 'ok' }],
        }));
        expect(d).toMatch(/did not call handoff_write/);
        expect(d).toContain('I cannot summarise this conversation.');
        expect(d.length).toBeLessThan(420);
    });

    it('is empty when nothing is known (older mock, no outcome)', () => {
        expect(describeNoDraft(undefined)).toBe('');
        expect(describeNoDraft(null)).toBe('');
    });
});
