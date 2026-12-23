/**
 * Pause, resume, stop or delete conversations of a running spawn tree
 * (app/utils/spawn_supervisor.py; design/spawn-supervisor.md, "Pause, stop
 * and delete").
 *
 *   children   every conversation under the one named, at any depth
 *   branch     the one named and everything under it
 */
export type TreeAction = 'pause' | 'resume' | 'stop' | 'delete';
export type TreeScope = 'children' | 'branch';

export interface TreeActionResult {
  ok: boolean;
  /** What the server did, or why it did nothing. */
  message: string;
}

export function treeActionUrl(conversationId: string, scope: TreeScope, action: TreeAction): string {
  return `/api/v1/chats/${encodeURIComponent(conversationId)}/supervisor/${scope}/${action}`;
}

/** The question asked before every conversation under one is stopped. */
export function stopChildrenQuestion(total: number): string {
  return `Stop the ${total} conversation${total === 1 ? '' : 's'} under this one? `
    + 'Their turns are cancelled and they are not restarted.';
}

export interface ChildrenMenuState {
  /** One line above the items; '' when nothing runs and nothing is paused. */
  status: string;
  /** Every known child under the row is paused. */
  held: boolean;
  pauseLabel: string;
  pauseDisabled: boolean;
  resumeLabel: string;
  resumeDisabled: boolean;
}

/**
 * Labels and disabled state of Pause / Resume children for a row.  The menu
 * listed both the same way whatever the state (reported 2026-12-20).
 * Resume does not apply when nothing is paused.  Pause does not apply when
 * children are paused and none runs; with neither known it is left to the
 * server, which knows of queued children the browser does not.
 */
export function childrenMenuState(
  summary: { running: number; paused?: number },
): ChildrenMenuState {
  const running = summary.running || 0;
  const paused = summary.paused || 0;
  const status = running && paused ? `Children: ${running} running, ${paused} paused`
    : paused ? `⏸ Children paused: ${paused}`
      : running ? `Children: ${running} running` : '';
  return {
    status, held: paused > 0 && running === 0,
    pauseLabel: running ? `⏸ Pause children (${running})` : '⏸ Pause children',
    pauseDisabled: paused > 0 && running === 0,
    resumeLabel: paused ? `▶ Resume children (${paused})` : '▶ Resume children',
    resumeDisabled: paused === 0,
  };
}

/** Never throws: a refusal or a failed request comes back as ok=false. */
export async function postTreeAction(
  conversationId: string, scope: TreeScope, action: TreeAction,
): Promise<TreeActionResult> {
  const failed = `Could not ${action} the child conversations.`;
  try {
    const response = await fetch(treeActionUrl(conversationId, scope, action), { method: 'POST' });
    const body = await response.json().catch(() => null);
    if (!response.ok) {
      return { ok: false, message: typeof body?.detail === 'string' ? body.detail : failed };
    }
    return { ok: true, message: typeof body?.message === 'string' ? body.message : 'Done.' };
  } catch {
    return { ok: false, message: failed };
  }
}
