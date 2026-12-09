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
