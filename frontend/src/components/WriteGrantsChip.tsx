/**
 * WriteGrantsChip — the standing consent grants in effect for this chat
 * (design/scope-consent.md D4).
 *
 * A grant is what an approval at a wider rung or duration leaves behind:
 * "file_write may write anything under frontend/src/ for the rest of this
 * conversation".  Those are invisible once the panel closes, so this chip
 * sits in the input-box row whenever a wide one stands (isWideGrant), and
 * opens a table with tool, paths, duration, when it was granted, how often
 * it was used, and a Revoke button.  Revoking makes the next covered call
 * ask again.  Under each row: the rule as it was stored, and the
 * conversation whose approval made it.
 *
 * A grant no wider than what the panel opens on (this conversation, at the
 * exact file or the one tool op) raises no chip.  It is listed in the table
 * when the chip is up for a wider grant, and covers that conversation only.
 *
 * Source: GET /api/consent/grants?conversation_id= (the conversation's own
 * grants plus the project's), refreshed when a consent is answered and on
 * a slow poll so a revocation from another window shows up.
 */

import React, { useCallback, useEffect, useState } from 'react';
import { Button, Popover, Tooltip } from 'antd';
import { SafetyCertificateOutlined } from '@ant-design/icons';
import { CONSENT_ANSWERED_EVENT } from '../utils/consentStore';
import { chatLink } from '../utils/ziyaLinks';
import { useTheme } from '../context/ThemeContext';
import { useConversationList } from '../context/ConversationListContext';

/** Wire shape of app/utils/consent_grants.py ``Grant.public``. */
export interface WriteGrant {
  id: string;
  tool: string;
  level: 'conversation' | 'project';
  root: string;
  conversation_id?: string | null;
  op?: string | null;
  path?: string | null;
  kind?: 'file' | 'dir' | 'project' | null;
  rule: string;
  granted_at: number;   // seconds since the epoch
  used: number;
  path_display?: string;
  // Origin: the approval that made the grant.  Absent on grants stored
  // before it was recorded.
  granted_in?: string | null;     // conversation the approval was answered in
  tool_call_id?: string | null;
  answered_by?: string | null;    // 'terminal', or '' for an answer over the API
  asked_for?: string[] | null;    // paths that approval was asked for
}

/** What a grant covers, as the chip and table show it. */
export function grantTarget(g: WriteGrant): string {
  if (g.kind === 'project') return 'whole project';
  if (g.kind === 'dir') return `${g.path_display ?? g.path ?? ''}/**`;
  if (g.kind === 'file') return g.path_display ?? g.path ?? '';
  return g.op && g.op !== '*' ? `${g.tool} ${g.op}` : g.tool;
}

/**
 * Is this grant wider than what the approval panel opens on?
 *
 * The panel opens at the exact file(s), or for an ask-mode tool at the one
 * op.  Kept for this conversation, that is the narrowest rule an approval
 * can leave standing, and a chip for it was noise.  Such an approval stores
 * one grant per file, so a nine-file `git` call added nine to the count.
 * A directory, the whole project, or anything kept for the project is a
 * rule the human widened, and that is what the chip reports.
 */
export function isWideGrant(g: WriteGrant): boolean {
  return g.level === 'project' || g.kind === 'dir' || g.kind === 'project';
}

/** Wide grants first, each group in the order the server listed it. */
export function wideFirst(grants: WriteGrant[]): WriteGrant[] {
  return [...grants.filter(isWideGrant), ...grants.filter(g => !isWideGrant(g))];
}

/** Colour of a grant's rule line: how wide it is, as the approval panel colours it. */
export function ruleTone(g: WriteGrant): string {
  if (g.kind === 'project') return '#cf1322';
  if (g.kind === 'dir') return '#d48806';
  if (g.kind === 'file') return '#2dd4bf';
  return g.level === 'project' ? '#d48806' : '#2dd4bf';
}

/**
 * The conversation whose approval made a grant, when known.  A conversation
 * grant stored before origins were recorded is still keyed by the
 * conversation it was made in.
 */
export function originConversation(g: WriteGrant): string | null {
  return g.granted_in || g.conversation_id || null;
}

/** "README.md +1": what the approval was asked for; '' when the row already says it. */
export function askedForText(g: WriteGrant): string {
  const ps = g.asked_for ?? [];
  if (ps.length === 0 || g.kind === 'file') return '';
  return ps.length > 1 ? `${ps[0]} +${ps.length - 1}` : ps[0];
}

/** "3 write grants · frontend/src/** +2" */
export function chipText(grants: WriteGrant[]): string {
  const n = grants.length;
  if (n === 0) return '';
  const head = `${n} write grant${n === 1 ? '' : 's'} · ${grantTarget(grants[0])}`;
  return n > 1 ? `${head} +${n - 1}` : head;
}

export function agoText(grantedAtSeconds: number, nowMs = Date.now()): string {
  const s = Math.max(0, Math.round(nowMs / 1000 - grantedAtSeconds));
  if (s < 60) return 'just now';
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  if (h < 48) return `${h} h ago`;
  return `${Math.round(h / 24)} days ago`;
}

export async function fetchGrants(conversationId?: string): Promise<WriteGrant[]> {
  try {
    const q = conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : '';
    const res = await fetch(`/api/consent/grants${q}`);
    if (!res.ok) return [];
    const body = await res.json();
    return Array.isArray(body) ? (body as WriteGrant[]) : [];
  } catch {
    return [];
  }
}

export async function revokeGrant(id: string): Promise<boolean> {
  try {
    const res = await fetch(`/api/consent/grants/${encodeURIComponent(id)}`, { method: 'DELETE' });
    // 404: already gone (another window revoked it) — the row leaves either way.
    return res.ok || res.status === 404;
  } catch {
    return false;
  }
}

const POLL_MS = 30_000;

export function useWriteGrants(conversationId: string): [WriteGrant[], () => void] {
  const [grants, setGrants] = useState<WriteGrant[]>([]);
  const refresh = useCallback(() => {
    if (!conversationId) { setGrants([]); return; }
    fetchGrants(conversationId).then(setGrants);
  }, [conversationId]);
  useEffect(() => {
    refresh();
    document.addEventListener(CONSENT_ANSWERED_EVENT, refresh);
    const id = window.setInterval(refresh, POLL_MS);
    return () => {
      document.removeEventListener(CONSENT_ANSWERED_EVENT, refresh);
      window.clearInterval(id);
    };
  }, [refresh]);
  return [grants, refresh];
}

const LEVEL_LABEL: Record<WriteGrant['level'], string> = {
  conversation: 'this conversation',
  project: 'this project (all chats)',
};

/**
 * Where a grant came from.  Reads the conversation list for the title, so it
 * is mounted only inside the open table, never by the chip itself.
 */
const GrantOrigin: React.FC<{ grant: WriteGrant; conversationId: string }> = ({ grant, conversationId }) => {
  const { conversations } = useConversationList();
  const from = originConversation(grant);
  const asked = askedForText(grant);
  if (!from && !asked) {
    return <span data-testid="write-grant-origin">Origin not recorded (granted before origins were stored).</span>;
  }
  const listed = from ? conversations.find(c => c.id === from) : undefined;
  return (
    <span data-testid="write-grant-origin">
      {!from && 'Granting conversation not recorded'}
      {from && from === conversationId && 'Granted in this conversation'}
      {from && from !== conversationId && listed && (
        <>Granted in <a href={chatLink(from)}>{listed.title || 'an untitled conversation'}</a></>
      )}
      {from && from !== conversationId && !listed
        && `Granted in a conversation not in the conversation list (${from.slice(0, 8)})`}
      {asked && <> · asked for <code>{asked}</code></>}
      {grant.answered_by === 'terminal' && ' · answered at the terminal'}
    </span>
  );
};

const GrantsTable: React.FC<{
  grants: WriteGrant[];
  conversationId: string;
  busy: string | null;
  onRevoke: (g: WriteGrant) => void;
  isDarkMode: boolean;
}> = ({ grants, conversationId, busy, onRevoke, isDarkMode }) => {
  const border = isDarkMode ? '#333' : '#e8e8e8';
  const th: React.CSSProperties = { textAlign: 'left', padding: '4px 8px', borderBottom: `1px solid ${border}`, opacity: 0.7, fontWeight: 500 };
  const td: React.CSSProperties = { padding: '5px 8px', verticalAlign: 'top' };
  return (
    <div style={{ maxWidth: 640, fontSize: 12.5 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 6 }}>
        <strong>Write grants in effect</strong>
        <span style={{ opacity: 0.7 }}>beyond the project write policy</span>
      </div>
      <table style={{ width: '100%', borderCollapse: 'collapse' }} aria-label="Write grants">
        <thead>
          <tr><th style={th}>Tool</th><th style={th}>Covers</th><th style={th}>Duration</th><th style={th}>Granted</th><th style={th} /></tr>
        </thead>
        <tbody>
          {grants.map(g => (
           <React.Fragment key={g.id}>
            <tr
              data-testid="write-grant-row"
              title={g.rule}
              style={{ background: g.level === 'project' ? 'rgba(212,136,6,.10)' : undefined }}
            >
              <td style={td}><code>{g.tool}</code></td>
              <td style={td}><code>{grantTarget(g)}</code></td>
              <td style={td}>{g.level === 'project' ? <b>{LEVEL_LABEL.project}</b> : LEVEL_LABEL.conversation}</td>
              <td style={{ ...td, opacity: 0.7, whiteSpace: 'nowrap' }}>{agoText(g.granted_at)} · used {g.used}×</td>
              <td style={{ ...td, textAlign: 'right' }}>
                <Button size="small" loading={busy === g.id} onClick={() => onRevoke(g)} aria-label={`Revoke ${grantTarget(g)}`}>
                  Revoke
                </Button>
              </td>
            </tr>
            {/* What the grant is, in the words that were stored, and which approval made it. */}
            <tr
              data-testid="write-grant-detail"
              style={{ background: g.level === 'project' ? 'rgba(212,136,6,.10)' : undefined }}
            >
              <td colSpan={5} style={{ padding: '0 8px 8px' }}>
                {g.rule && (
                  <div data-testid="write-grant-rule" style={{ borderLeft: `3px solid ${ruleTone(g)}`, paddingLeft: 8 }}>
                    {g.rule}
                  </div>
                )}
                <div style={{ opacity: 0.7, marginTop: 3 }}>
                  <GrantOrigin grant={g} conversationId={conversationId} />
                </div>
              </td>
            </tr>
           </React.Fragment>
          ))}
        </tbody>
      </table>
      <div style={{ marginTop: 8, opacity: 0.7, fontSize: 12 }}>
        Revoking makes the next covered call ask again. Nothing here ever covers <code>.git</code>,
        the install directory, or paths outside the project.
      </div>
    </div>
  );
};

const WriteGrantsChip: React.FC<{ conversationId: string }> = ({ conversationId }) => {
  const { isDarkMode } = useTheme();
  const [grants, refresh] = useWriteGrants(conversationId);
  const [busy, setBusy] = useState<string | null>(null);
  const onRevoke = useCallback(async (g: WriteGrant) => {
    setBusy(g.id);
    const ok = await revokeGrant(g.id);
    setBusy(null);
    if (ok) refresh();
  }, [refresh]);

  // The chip names a wide grant; the table lists every standing one.
  const listed = wideFirst(grants);
  if (listed.length === 0 || !isWideGrant(listed[0])) return null;
  const wide = grants.some(g => g.level === 'project' || g.kind === 'project');
  const tone = wide ? '#d48806' : '#2dd4bf';
  return (
    <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 8 }}>
      <Popover
        trigger="click"
        placement="topLeft"
        content={(
          <GrantsTable grants={listed} conversationId={conversationId} busy={busy}
                       onRevoke={onRevoke} isDarkMode={isDarkMode} />
        )}
      >
        <Tooltip title="Standing approvals for writes outside the write policy. Click to review or revoke.">
          <span
            role="button"
            tabIndex={0}
            data-testid="write-grants-chip"
            style={{
              display: 'inline-flex', alignItems: 'center', gap: 6, padding: '4px 10px',
              borderRadius: 8, fontSize: 13, cursor: 'pointer', userSelect: 'none',
              background: isDarkMode ? '#1f1f1f' : '#f0f0f0', border: `1px solid ${tone}`,
              maxWidth: 320, whiteSpace: 'nowrap',
            }}
          >
            <SafetyCertificateOutlined style={{ color: tone }} />
            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>{chipText(listed)}</span>
          </span>
        </Tooltip>
      </Popover>
    </div>
  );
};

export default WriteGrantsChip;
