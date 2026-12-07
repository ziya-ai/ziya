/**
 * Handoff API client — design/conversation-handoff.md.
 *
 * Mirrors app/api/handoff.py.  Same project/header resolution as beadApi.
 */

import { timedFetchJson, SINGLE_TIMEOUT_MS } from './timedFetch';

export interface HandoffDocument {
  document: string;
  generatedAt: number;
  updatedAt?: number;
  editedAt?: number | null;
  sourceMessageCount?: number;
  tokenEstimate?: number;
}

export interface HandoffState {
  conversationId: string;
  title: string;
  messageCount: number;
  draft: HandoffDocument | null;
  handoff: HandoffDocument | null;
  lineageKind: 'fork' | 'branch' | 'handoff' | null;
  branchedFrom: string | null;
  handedOffTo: string | null;
  predecessors: { id: string; title: string | null; messageCount: number | null }[];
  openBeads: { id: string; content: string; status: string }[];
  additionalFiles: string[];
  contextPressure: number | null;
  /** The last prompt as sent, after the tributary fold.  Lower than
   *  contextPressure only while older tool output is folded. */
  sentPressure?: number | null;
}

export interface HandoffCommitResponse {
  ok: boolean;
  child: Record<string, any> & { id: string; title: string };
  sourceId: string;
  handedOffTo: string;
}

function headers(): Record<string, string> {
  const h: Record<string, string> = { 'Content-Type': 'application/json' };
  const path = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
  if (path) h['X-Project-Root'] = path;
  return h;
}

function getProjectId(override?: string | null): string {
  return override || (window as any).__ZIYA_CURRENT_PROJECT_ID__ || 'default';
}

/**
 * Pass the conversation's OWN projectId.  The window's current project is
 * only a fallback: with windows open on several projects, or a global
 * conversation shown outside its home, the two differ, and a commit routed
 * by the window wrote the continuation into the wrong project.
 */
function base(chatId: string, projectId?: string | null): string {
  return `/api/v1/projects/${getProjectId(projectId)}/chats/${chatId}/handoff`;
}

async function check<T>(res: Response, what: string): Promise<T> {
  if (!res.ok) {
    let detail = '';
    try { detail = (await res.json())?.detail || ''; } catch { /* ignore */ }
    throw new Error(`${what} failed: ${res.status}${detail ? ` — ${detail}` : ''}`);
  }
  return res.json();
}

export async function getHandoffState(chatId: string, projectId?: string | null): Promise<HandoffState> {
  return timedFetchJson<HandoffState>(base(chatId, projectId), { headers: headers() },
    SINGLE_TIMEOUT_MS, 'Load handoff state', res => check<HandoffState>(res, 'Load handoff state'));
}

/** Edit the living draft on a SOURCE.  Empty document clears it. */
export async function editHandoffDraft(chatId: string, document: string, projectId?: string | null) {
  return check<{ ok: boolean; draft: HandoffDocument | null; cleared?: boolean }>(
    await fetch(`${base(chatId, projectId)}/draft`, { method: 'PATCH', headers: headers(), body: JSON.stringify({ document }) }),
    'Save handoff draft');
}

/** Edit the inherited document on a CONTINUATION. */
export async function editInheritedHandoff(chatId: string, document: string, projectId?: string | null) {
  return check<{ ok: boolean; handoff: HandoffDocument }>(
    await fetch(base(chatId, projectId), { method: 'PATCH', headers: headers(), body: JSON.stringify({ document }) }),
    'Save handoff document');
}

export async function commitHandoff(
  chatId: string, body: { document?: string; workingSet?: string[]; title?: string },
  projectId?: string | null,
): Promise<HandoffCommitResponse> {
  return check(await fetch(`${base(chatId, projectId)}/commit`, { method: 'POST', headers: headers(), body: JSON.stringify(body) }),
    'Create continuation');
}

/** Create a conversation that drafts this one's handoff by reading it in
 *  windows (for a source too large to draft itself).  The caller sends
 *  `prompt` as the drafter's first message. */
export async function createHandoffDrafter(
  chatId: string, projectId?: string | null,
): Promise<{ ok: boolean; drafter: Record<string, any> & { id: string; title: string }; prompt: string }> {
  return check(await fetch(`${base(chatId, projectId)}/drafter`, { method: 'POST', headers: headers() }),
    'Start handoff drafter');
}
