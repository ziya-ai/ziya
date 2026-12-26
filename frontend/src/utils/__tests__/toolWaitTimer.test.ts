/**
 * The wait tools' elapsed timer: the placeholder body and its parser
 * (utils/toolWaitTimer.ts), and the two call sites that connect them.
 *
 * The round trip is the point: chatApi writes runningBody into the block
 * and ToolBlock reads it with parseWaitStart.  Each half being right
 * proves nothing if the other never calls it, so the wiring is asserted
 * on the source of both call sites, by identifier.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    RUNNING_SENTINEL, isWaitTool, parseWaitStart, runningBody, waitElapsedSeconds, waitStartMs,
} from '../toolWaitTimer';
import { groupMemberProgress } from '../toolGroupTokens';

const NOW = Date.UTC(2026, 11, 24, 21, 30, 0);
const START_S = NOW / 1000 - 754;            // 12 min 34 s earlier, server epoch seconds

describe('isWaitTool', () => {
    it.each(['job_wait', 'mcp_job_wait', 'shadow_wait', 'mcp_shadow_wait'])('%s is a wait tool', (n) => {
        expect(isWaitTool(n)).toBe(true);
    });
    it.each(['job_start', 'mcp_run_shell_command', 'shadow_send', 'job_wait_all', 'xjob_wait', ''])(
        '%s is not', (n) => { expect(isWaitTool(n)).toBe(false); });
});

describe('runningBody / parseWaitStart round trip', () => {
    it.each(['mcp_job_wait', 'mcp_shadow_wait'])('%s carries the server start through the block', (tool) => {
        const body = runningBody(tool, START_S, NOW);
        expect(body.split('\n')[0]).toBe(RUNNING_SENTINEL);
        expect(parseWaitStart(tool, body)).toBe(START_S * 1000);
        expect(waitElapsedSeconds(parseWaitStart(tool, body)!, NOW)).toBe(754);
    });

    it('survives the surrounding whitespace a fence body arrives with', () => {
        expect(parseWaitStart('mcp_job_wait', `\n${runningBody('mcp_job_wait', START_S, NOW)}\n`))
            .toBe(START_S * 1000);
    });

    it('leaves every other tool with the bare sentinel', () => {
        expect(runningBody('mcp_file_read', START_S, NOW)).toBe(RUNNING_SENTINEL);
        expect(parseWaitStart('mcp_file_read', runningBody('mcp_job_wait', START_S, NOW))).toBeNull();
    });

    it('falls back to now when the server sent no start (older server)', () => {
        expect(waitStartMs(undefined, NOW)).toBe(NOW);
        expect(waitStartMs('1766611800', NOW)).toBe(NOW);
        expect(waitStartMs(NaN, NOW)).toBe(NOW);
        expect(parseWaitStart('mcp_job_wait', runningBody('mcp_job_wait', undefined, NOW))).toBe(NOW);
    });

    it('never starts in the future (server clock ahead of the browser)', () => {
        expect(waitStartMs(NOW / 1000 + 90, NOW)).toBe(NOW);
        expect(waitElapsedSeconds(NOW + 5000, NOW)).toBe(0);
    });
});

describe('parseWaitStart refuses everything that is not the placeholder', () => {
    const tool = 'mcp_job_wait';
    it.each([
        ['a result', '{"ok": true, "reason": "exit", "exit_code": 0}'],
        ['the bare sentinel', RUNNING_SENTINEL],
        ['an unparseable start', `${RUNNING_SENTINEL}\n⏱ started yesterday`],
        ['a result that quotes the placeholder', `${runningBody(tool, START_S, NOW)}\nexit 0`],
        ['empty', ''],
    ])('%s', (_label, content) => {
        expect(parseWaitStart(tool, content)).toBeNull();
    });
});

describe('a timed placeholder still counts as a running group member', () => {
    it('groupMemberProgress sees it as not done', () => {
        const tokens = [
            { type: 'code', lang: 'tool:mcp_job_wait|Job Wait|json', text: runningBody('mcp_job_wait', START_S, NOW) },
            { type: 'code', lang: 'tool:mcp_file_read|File Read|text', text: 'contents' },
        ];
        expect(groupMemberProgress(tokens, 2)).toEqual({ seen: 2, done: 1 });
    });
});

describe('wiring', () => {
    const read = (...p: string[]) => fs.readFileSync(path.resolve(__dirname, '..', '..', ...p), 'utf8');

    it('chatApi writes the server start into a wait tool placeholder', () => {
        const api = read('apis', 'chatApi.ts');
        expect(api).toMatch(/import\s*\{[^}]*runningBody[^}]*\}\s*from\s*'\.\.\/utils\/toolWaitTimer'/);
        const branch = api.slice(api.indexOf("unwrappedData.type === 'tool_start'"));
        expect(branch).toMatch(/isWaitTool\(toolName\)/);
        expect(branch).toMatch(/runningBody\(toolName,\s*unwrappedData\.started_at\)/);
        // The write happens before the block is appended to the message.
        expect(branch.indexOf('runningBody(')).toBeLessThan(branch.indexOf('currentContent += toolStartDisplay'));
    });

    it('ToolBlock reads it back and mounts the timer in the header', () => {
        const md = read('components', 'MarkdownRenderer.tsx');
        expect(md).toMatch(/parseWaitStart\(name,\s*props\.content\)/);
        expect(md).toMatch(/headerExtra=\{<ToolWaitElapsed startMs=\{waitStart\}/);
        // ...and GenericToolBlock actually draws what it is handed.
        const generic = md.slice(md.indexOf('const GenericToolBlock'));
        expect(generic).toMatch(/\{headerExtra\}/);
    });
});
