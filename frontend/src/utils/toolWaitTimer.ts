/**
 * Elapsed timer for the wait tools (job_wait, shadow_wait).
 *
 * A wait can run for an hour, and its block showed only "⏳ Running...".
 * The placeholder chatApi writes for these two tools carries the time the
 * call began on a second line; ToolBlock reads it back and shows a ticking
 * timer in the header (components/ToolWaitElapsed.tsx).
 *
 * The start comes from the server's tool_start event (`started_at`, epoch
 * seconds).  Relay frames are replayed verbatim after a reload, so a start
 * taken from the browser's clock at receipt would restart the timer at
 * zero on every rejoin.
 *
 * Pure: no React, never throws.
 */

/** The body every in-flight tool block shows (chatApi tool_start). */
export const RUNNING_SENTINEL = '⏳ Running...';

const STARTED_PREFIX = '⏱ started ';
const WAIT_TOOL_RE = /^(?:mcp_)?(?:job_wait|shadow_wait)$/;

export function isWaitTool(toolName: string): boolean {
    return WAIT_TOOL_RE.test(toolName || '');
}

/**
 * Start of the call in epoch ms.  `startedAt` is the server's epoch
 * seconds; anything else (an older server, a malformed value) falls back
 * to now.  Never later than now: a server clock ahead of the browser's
 * would otherwise show a negative wait.
 */
export function waitStartMs(startedAt: unknown, nowMs: number = Date.now()): number {
    const ms = typeof startedAt === 'number' && Number.isFinite(startedAt) && startedAt > 0
        ? Math.round(startedAt * 1000) : nowMs;
    return Math.min(ms, nowMs);
}

/** The placeholder body for a tool: the sentinel, plus the start line for a wait tool. */
export function runningBody(toolName: string, startedAt: unknown, nowMs: number = Date.now()): string {
    if (!isWaitTool(toolName)) return RUNNING_SENTINEL;
    return `${RUNNING_SENTINEL}\n${STARTED_PREFIX}${new Date(waitStartMs(startedAt, nowMs)).toISOString()}`;
}

/**
 * The start (epoch ms) a wait tool's placeholder carries, or null when the
 * content is anything else: a result, another tool, a bare sentinel.
 */
export function parseWaitStart(toolName: string, content: string): number | null {
    if (!isWaitTool(toolName) || typeof content !== 'string') return null;
    const lines = content.trim().split('\n');
    if (lines.length !== 2 || lines[0].trim() !== RUNNING_SENTINEL) return null;
    if (!lines[1].startsWith(STARTED_PREFIX)) return null;
    const ms = Date.parse(lines[1].slice(STARTED_PREFIX.length).trim());
    return Number.isFinite(ms) ? ms : null;
}

/** Whole seconds waited so far; never negative. */
export function waitElapsedSeconds(startMs: number, nowMs: number = Date.now()): number {
    return Math.max(0, Math.floor((nowMs - startMs) / 1000));
}
