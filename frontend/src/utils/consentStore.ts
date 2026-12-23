/**
 * consentStore — the pure half of the chat-side consent runtime
 * (design/consent-runtime.md step 3).
 *
 * Two inputs, one view:
 *   - stream events ``consent_opened`` / ``consent_answered`` (live turn,
 *     forwarded by chatApi as DOM CustomEvents), and
 *   - ``GET /api/consent/open?conversation_id=`` (the reconnect handshake —
 *     a consent whose ``consent_opened`` frame rolled out of the relay
 *     buffer must still be answerable).
 *
 * Kept free of React so the reducer can be unit-tested and so both the
 * chat StreamedContent panel and any future tile can share it.
 */

/** Durations.  ``session`` and ``always`` were retired (design/scope-consent.md D2). */
export type ConsentScope = 'once' | 'conversation' | 'project';
export type ConsentDecision = 'approve' | 'reject';

/** What an approval at a rung is kept for (design/scope-consent.md D5). */
export interface ScopeVerb {
  /** 'create' (new files only) or 'write' (create or change). */
  id: string;
  label: string;
  /** The rule each standing duration would store for this verb. */
  rules?: Partial<Record<ConsentScope, string>>;
}

/** One rung of the path-scope ladder (design/scope-consent.md D1), narrowest first. */
export interface ScopeRung {
  kind: 'file' | 'dir' | 'project';
  /** file rung: the exact paths shown. */
  paths?: string[];
  /** dir / project rung: project-relative directory, '' for the whole project. */
  path?: string;
  files?: number;
  files_capped?: boolean;
  /** The rule each standing duration would store, verbatim from the server. */
  rules?: Partial<Record<ConsentScope, string>>;
  /** Offered only when the call creates files: narrowest first, the first is
   *  the default.  Absent means the rung stores a plain write rule. */
  verbs?: ScopeVerb[];
}

export interface ToolCallPayload {
  kind: 'tool_call';
  tool: string;
  op: string;
  args: Record<string, unknown>;
  preflight: Record<string, unknown> | null;
  tool_id?: string;
  /** Paths outside the write policy this call asks to write (design/scope-consent.md). */
  outside_policy?: { path: string; reason?: string }[];
  /** Argument names the human may rewrite before approving (e.g. a commit message). */
  editable?: string[];
  /** Rungs the human may approve at; empty means nothing here is grantable. */
  scope_ladder?: ScopeRung[];
  /** D3: the rung this conversation last chose, when it still contains the paths. */
  suggested_scope?: string;
  /** For an ask-mode tool: the (tool, op) rule each duration would store. */
  op_rules?: Partial<Record<ConsentScope, string>>;
}

export interface QuestionPayload {
  kind: 'question';
  text: string;
  choices: string[];
}

export type ConsentPayload = ToolCallPayload | QuestionPayload;

/** Wire shape of a ``consent_opened`` frame and of /api/consent records. */
export interface ConsentRecord {
  request_id: string;
  conversation_id?: string;
  owner_id?: string;
  tool_id?: string;
  payload: ConsentPayload;
  scopes?: ConsentScope[];
  opened_at?: number;
  ttl_ms?: number | null;
  answer?: { decision: ConsentDecision; scope?: ConsentScope; answer?: string } | null;
  closed?: boolean;
}

export interface ConsentAnsweredEvent {
  request_id: string;
  decision: ConsentDecision;
  scope: ConsentScope;
  /** The rule now standing, verbatim as the panel showed it; '' when nothing was remembered. */
  rule?: string;
  path_scope?: string | null;
  /** The verb the grant was stored with; null when the rung offered none. */
  verb?: string | null;
  write_grant_paths?: string[];
}

export const CONSENT_OPENED_EVENT = 'ziyaConsentOpened';
export const CONSENT_ANSWERED_EVENT = 'ziyaConsentAnswered';

/** Open requests, oldest first, keyed by request_id. */
export type OpenConsents = ConsentRecord[];

export function conversationOf(rec: ConsentRecord): string | undefined {
  return rec.conversation_id ?? rec.owner_id;
}

/** Add or replace a record; a settled/closed record is dropped. */
export function applyOpened(list: OpenConsents, rec: ConsentRecord): OpenConsents {
  const rest = list.filter(r => r.request_id !== rec.request_id);
  if (rec.closed || rec.answer) return rest;
  return [...rest, rec].sort((a, b) => (a.opened_at ?? 0) - (b.opened_at ?? 0));
}

export function applyAnswered(list: OpenConsents, ev: { request_id: string }): OpenConsents {
  return list.filter(r => r.request_id !== ev.request_id);
}

/** Replace the set for ONE conversation with the server's authoritative list,
 *  leaving other conversations' entries untouched. */
export function applyServerList(
  list: OpenConsents, conversationId: string, fromServer: ConsentRecord[],
): OpenConsents {
  const others = list.filter(r => conversationOf(r) !== conversationId);
  const mine = fromServer
    .filter(r => !r.closed && !r.answer)
    .map(r => ({ ...r, conversation_id: r.conversation_id ?? conversationId }));
  return [...others, ...mine].sort((a, b) => (a.opened_at ?? 0) - (b.opened_at ?? 0));
}

export function openFor(list: OpenConsents, conversationId: string): OpenConsents {
  return list.filter(r => conversationOf(r) === conversationId);
}

/** Human-readable one-liner for the panel header. */
export function describe(rec: ConsentRecord): string {
  const p = rec.payload;
  if (p.kind === 'question') return p.text || 'This turn is waiting for your input.';
  const op = p.op && p.op !== '*' ? ` ${p.op}` : '';
  if (p.outside_policy && p.outside_policy.length > 0) {
    return `Allow ${p.tool}${op} outside the write policy?`;
  }
  return `Allow ${p.tool}${op}?`;
}

export const SCOPE_LABELS: Record<ConsentScope, string> = {
  once: 'this call only',
  conversation: 'this conversation',
  project: 'this project',
};

/**
 * Index of the directory rung ``suggested_scope`` names, else 0 (the file).
 * The whole project is never the opening choice, whatever was suggested:
 * from there one change of duration makes a project-wide grant.
 */
export function suggestedRungIndex(ladder: ScopeRung[], suggested?: string | null): number {
  if (suggested === undefined || suggested === null) return 0;
  const want = suggested === '.' ? '' : suggested.replace(/\/+$/, '');
  const i = ladder.findIndex(r => r.kind === 'dir' && (r.path ?? '') === want);
  return i < 0 ? 0 : i;
}

/** The ``path_scope`` a rung sends: undefined (omitted) for the file, '' for the project. */
export function pathScopeOf(rung: ScopeRung | undefined): string | undefined {
  if (!rung || rung.kind === 'file') return undefined;
  return rung.path ?? '';
}

/** What the scope dropdown shows for a rung. */
export function rungLabel(rung: ScopeRung): string {
  if (rung.kind === 'project') return 'whole project';
  if (rung.kind === 'file') {
    const ps = rung.paths ?? [];
    return ps.length === 1 ? ps[0] : `these ${ps.length} files`;
  }
  return `${rung.path}/`;
}

/** The verb in effect at a rung: the chosen one if the rung offers it, else
 *  the rung's first (narrowest); undefined when the rung offers none. */
export function verbOf(rung: ScopeRung | undefined, chosen?: string): ScopeVerb | undefined {
  const verbs = rung?.verbs ?? [];
  if (verbs.length === 0) return undefined;
  return verbs.find(v => v.id === chosen) ?? verbs[0];
}

/**
 * The rule a (rung, duration) would store, or null when nothing is
 * remembered.  A verb's rule wins over the rung's, and a path rule over the
 * (tool, op) rule, as on the server.
 */
export function ruleFor(
  p: ToolCallPayload, rung: ScopeRung | undefined, scope: ConsentScope,
  verb?: string,
): string | null {
  if (scope === 'once') return null;
  return verbOf(rung, verb)?.rules?.[scope]
    ?? rung?.rules?.[scope] ?? p.op_rules?.[scope] ?? null;
}

export async function fetchOpenConsents(conversationId: string): Promise<ConsentRecord[]> {
  try {
    const res = await fetch(`/api/consent/open?conversation_id=${encodeURIComponent(conversationId)}`);
    if (!res.ok) return [];
    const body = await res.json();
    return Array.isArray(body) ? (body as ConsentRecord[]) : [];
  } catch {
    return [];
  }
}

export async function answerConsent(
  requestId: string,
  decision: ConsentDecision,
  scope: ConsentScope = 'once',
  answer = '',
  edits: Record<string, string> = {},
  pathScope?: string,
  verb?: string,
): Promise<{ ok: boolean; status: number; detail?: string }> {
  try {
    const body: Record<string, unknown> = { decision, scope: decision === 'reject' ? 'once' : scope, answer };
    // Edits only ride an approval; a reject runs nothing.
    if (decision === 'approve' && Object.keys(edits).length > 0) body.edits = edits;
    // The rung approved at; omitted for the exact files, '' for the whole project.
    if (decision === 'approve' && pathScope !== undefined) body.path_scope = pathScope;
    // What the approval is kept for; sent only when the rung offered a choice.
    if (decision === 'approve' && verb !== undefined) body.verb = verb;
    const res = await fetch(`/api/consent/${encodeURIComponent(requestId)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (res.ok) return { ok: true, status: res.status };
    let detail: string | undefined;
    try { detail = (await res.json())?.detail; } catch { /* body optional */ }
    return { ok: false, status: res.status, detail };
  } catch (e) {
    return { ok: false, status: 0, detail: String(e) };
  }
}
