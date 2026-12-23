/**
 * UpdateChip — the header's "Update ready" indicator (option A+C of the
 * 2026-11-11 mockups).  A quiet chip opens a popover that restarts now when
 * nothing is running, or queues the restart behind what is; while work is
 * listed, "Restart now" stops it and restarts without waiting.  An opt-in
 * switch restarts automatically whenever nothing is running.  While the
 * server restarts, a card replaces the "server unreachable" banner.
 * State and polling: utils/updateStatus.ts; server: app/utils/update_watch.py.
 */
import React, { useEffect, useRef, useState } from 'react';
import { Button, Popover, Switch } from 'antd';
import { useTheme } from '../context/ThemeContext';
import { useConversationList } from '../context/ConversationListContext';
import { useProject } from '../context/ProjectContext';
import { TASK_CARD_OPEN_EVENT } from '../hooks/useTaskBindings';
import { chatLink, projectLink, ziyaLinkFromEvent } from '../utils/ziyaLinks';
import {
    BusyItem, UpdateStatus, cancelRestart, clearRestartedNotice, dismissUpdate, isDismissed,
    requestRestart, setAutoRestart, startUpdatePolling, updateHooks, useUpdateState,
} from '../utils/updateStatus';

type Tone = 'teal' | 'amber';
const TONES = {
    teal: {
        light: { bg: '#e6f4f1', fg: '#0f5f58', border: '#b9ded7', dot: '#0f766e' },
        dark: { bg: 'rgba(45,212,191,0.12)', fg: '#5eead4', border: 'rgba(45,212,191,0.35)', dot: '#2dd4bf' },
    },
    amber: {
        light: { bg: '#fff7e6', fg: '#8a5a00', border: '#f1d9a6', dot: '#d9a441' },
        dark: { bg: 'rgba(217,164,65,0.14)', fg: '#f3c97a', border: 'rgba(217,164,65,0.4)', dot: '#d9a441' },
    },
};

interface ChipProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
    tone: Tone;
    dark: boolean;
    ring?: boolean;
}

const Chip = React.forwardRef<HTMLButtonElement, ChipProps>(({ tone, dark, ring, children, style, ...rest }, ref) => {
    const c = TONES[tone][dark ? 'dark' : 'light'];
    return (
        <button ref={ref} type="button" data-testid="update-chip" {...rest}
            style={{
                display: 'inline-flex', alignItems: 'center', gap: 6, padding: '2px 10px', borderRadius: 999,
                fontSize: 12, lineHeight: '20px', whiteSpace: 'nowrap', cursor: 'pointer',
                background: c.bg, color: c.fg, border: `1px solid ${c.border}`, ...style,
            }}>
            <span aria-hidden style={ring
                ? { width: 10, height: 10, borderRadius: '50%', border: `2px solid ${c.dot}`, borderTopColor: 'transparent', boxSizing: 'border-box' }
                : { width: 6, height: 6, borderRadius: '50%', background: c.dot }} />
            {children}
        </button>
    );
});
Chip.displayName = 'UpdateChipButton';

// A panel is 300px wide unless an entry of its list is wider: then it grows
// to fit the entry, up to PANEL_MAX_WIDTH, past which the entry wraps.
// `min-content` makes the list (sized to its longest entry) the only thing
// that can widen the panel; the prose around it wraps to the panel's width.
const PANEL_MAX_WIDTH = 'min(640px, calc(100vw - 48px))';
const panelStyle: React.CSSProperties = {
    width: 'min-content', minWidth: 300, maxWidth: PANEL_MAX_WIDTH, fontSize: 13,
};

// Each entry opens the work it names.  ziya:// links are followed by
// ZiyaLinkNavigator; a scheduled run has no conversation, so it opens its
// card in the deck (this project) or links to its project.
const BusyList: React.FC<{ busy: BusyItem[]; onNavigate: () => void }> = ({ busy, onNavigate }) => {
    const { conversations } = useConversationList();
    const { currentProject } = useProject();
    const openCard = (cardId: string) => (e: React.MouseEvent) => {
        e.preventDefault();
        window.dispatchEvent(new CustomEvent(TASK_CARD_OPEN_EVENT, { detail: { cardId } }));
        onNavigate();
    };
    const label = (b: BusyItem) => {
        if (b.kind === 'chat') {
            const title = conversations.find(c => c.id === b.id)?.title;
            return <>A response in <a href={chatLink(b.id)} style={{ fontWeight: 600 }}>{title || 'a conversation'}</a></>;
        }
        const what = b.kind === 'task_run' ? 'A Task Card run' : 'Delegated sub-tasks';
        const text = b.label ? <>{what}: <b>{b.label}</b></> : <>{what}</>;
        if (b.conversation_id) return <a href={chatLink(b.conversation_id)}>{text}</a>;
        if (b.project_id && b.project_id !== currentProject?.id) {
            return <>{text} in <a href={projectLink(b.project_id)}>another project</a></>;
        }
        if (b.kind === 'task_run' && b.card_id) {
            return <a href="#" onClick={openCard(b.card_id)}>{text}</a>;
        }
        return text;
    };
    // Scrolls once taller than 40% of the window: a long list ran off the
    // bottom of the screen and took the buttons under it along.
    return (
        <ul data-testid="update-busy-list"
            style={{
                margin: '0 0 12px', paddingLeft: 18, fontSize: 12, boxSizing: 'border-box',
                width: 'max-content', minWidth: '100%', maxWidth: PANEL_MAX_WIDTH,
                maxHeight: '40vh', overflowY: 'auto',
            }}>
            {busy.map(b => <li key={`${b.kind}:${b.id}`}>{label(b)}</li>)}
        </ul>
    );
};

const muted: React.CSSProperties = { opacity: 0.75 };

// Close a popover panel when a ziya:// link in it is followed.  On window,
// capture phase: ZiyaLinkNavigator stops the click at document, before any
// React handler would see it.
const useCloseOnZiyaLink = (onDone: () => void) => {
    const panelRef = useRef<HTMLDivElement>(null);
    useEffect(() => {
        const onClick = (e: MouseEvent) => {
            const inside = e.target instanceof Node && panelRef.current?.contains(e.target);
            if (inside && ziyaLinkFromEvent(e.target)) onDone();
        };
        window.addEventListener('click', onClick, true);
        return () => window.removeEventListener('click', onClick, true);
    }, [onDone]);
    return panelRef;
};

// What a queued restart is waiting for, behind the "Restarting after N tasks" chip.
export const QueuedPanel: React.FC<{ status: UpdateStatus; onDone: () => void }> = ({ status, onDone }) => {
    const panelRef = useCloseOnZiyaLink(onDone);
    return (
        <div ref={panelRef} data-testid="update-queued-panel" style={panelStyle}>
            <div style={{ fontWeight: 600, marginBottom: 2 }}>Restarting into {status.update!.version}</div>
            <div style={{ ...muted, marginBottom: 6 }}>Waiting for these to finish:</div>
            <BusyList busy={status.busy} onNavigate={onDone} />
            <div style={{ display: 'flex', gap: 8 }}>
                <Button size="small" danger disabled={status.prepare_failed}
                    onClick={() => { void requestRestart(true); onDone(); }}>Restart now</Button>
                <Button size="small" onClick={() => { void cancelRestart(); onDone(); }}>Cancel restart</Button>
            </div>
        </div>
    );
};

export const UpdatePanel: React.FC<{ status: UpdateStatus; onDone: () => void }> = ({ status, onDone }) => {
    const u = status.update!;
    const busy = status.busy;
    const primary = busy.length ? 'Restart when these finish' : (u.ready ? 'Restart now' : 'Restart when ready');
    const panelRef = useCloseOnZiyaLink(onDone);
    return (
        <div ref={panelRef} data-testid="update-panel" style={panelStyle}>
            <div style={{ fontWeight: 600, marginBottom: 2 }}>Ziya {u.version} is installed</div>
            {busy.length === 0 ? (
                <div style={{ ...muted, marginBottom: 10 }}>
                    You're running {status.running_version ?? 'an older version'}. Restarting takes a few
                    seconds; this tab reconnects and your conversations stay where they are.
                </div>
            ) : (
                <>
                    <div style={{ ...muted, marginBottom: 6 }}>Restarting now would stop:</div>
                    <BusyList busy={busy} onNavigate={onDone} />
                </>
            )}
            {!u.ready && !status.prepare_failed && (
                <div style={{ ...muted, fontSize: 12, marginBottom: 10 }}>Getting {u.version} ready…</div>
            )}
            {status.prepare_failed && (
                <div style={{ fontSize: 12, marginBottom: 10 }}>
                    Could not set up {u.version}. Stop ziya and start it again to use it.
                </div>
            )}
            {!status.can_restart && (
                <div style={{ fontSize: 12, marginBottom: 10 }}>
                    This server cannot restart itself. Stop ziya and start it again to use {u.version}.
                </div>
            )}
            {u.notes_url && (
                <div style={{ fontSize: 12, marginBottom: 12 }}>
                    <a href={u.notes_url} target="_blank" rel="noreferrer">What changed →</a>
                </div>
            )}
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                <Button type="primary" size="small" disabled={!status.can_restart || status.prepare_failed}
                    onClick={() => { void requestRestart(); onDone(); }}>{primary}</Button>
                {busy.length > 0 && (
                    <Button size="small" danger disabled={!status.can_restart || status.prepare_failed}
                        onClick={() => { void requestRestart(true); onDone(); }}>Restart now</Button>
                )}
                <Button size="small" onClick={() => { dismissUpdate(u.version); onDone(); }}>Later</Button>
            </div>
            <div style={{
                borderTop: '1px solid rgba(128,128,128,0.25)', marginTop: 12, paddingTop: 10,
                display: 'flex', alignItems: 'center', gap: 10,
            }}>
                <Switch size="small" checked={status.auto_restart} disabled={!status.can_restart}
                    aria-label="Restart automatically when nothing is running"
                    onChange={on => { void setAutoRestart(on); }} />
                <span style={{ fontSize: 12 }}>Restart automatically when nothing is running</span>
            </div>
        </div>
    );
};

const RestartingCard: React.FC<{ version: string | null; dark: boolean }> = ({ version, dark }) => (
    <div role="status" data-testid="update-restarting" style={{
        position: 'fixed', top: 64, left: '50%', transform: 'translateX(-50%)', zIndex: 10001,
        padding: '14px 22px', borderRadius: 10, textAlign: 'center',
        background: dark ? '#1f2427' : '#ffffff', color: dark ? '#e6e6e6' : '#1f2328',
        border: `1px solid ${dark ? 'rgba(45,212,191,0.35)' : '#b9ded7'}`, boxShadow: '0 6px 20px rgba(0,0,0,0.12)',
    }}>
        <div style={{ fontWeight: 600 }}>Restarting into {version ?? 'the new version'}…</div>
        <div style={{ ...muted, fontSize: 12 }}>This tab will reconnect by itself.</div>
    </div>
);

export const UpdateChip: React.FC = () => {
    const { isDarkMode } = useTheme();
    const st = useUpdateState();
    const [open, setOpen] = useState(false);
    useEffect(() => startUpdatePolling(), []);

    if (st.restarting) {
        return (
            <>
                <Chip tone="amber" dark={isDarkMode} ring>Restarting…</Chip>
                <RestartingCard version={st.restartingInto} dark={isDarkMode} />
            </>
        );
    }
    if (st.restartedInto) {
        return (
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 2 }}>
                <Chip tone="teal" dark={isDarkMode} onClick={() => updateHooks.reload()} title="Reload to use the new version">
                    Updated to {st.restartedInto} · Reload
                </Chip>
                <Button type="text" size="small" aria-label="Dismiss" onClick={clearRestartedNotice}>×</Button>
            </span>
        );
    }
    const s = st.status;
    if (!s || !s.update) return null;
    if (s.restart_requested) {
        // A forced restart waits for nothing, so it has no list to show.
        const n = s.restart_forced ? 0 : s.busy.length;
        const chip = (
            <Chip tone="amber" dark={isDarkMode} ring title={`Restarting into ${s.update.version}`}>
                {n ? `Restarting after ${n} ${n === 1 ? 'task' : 'tasks'}` : 'Restarting…'}
            </Chip>
        );
        return (
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 2 }}>
                {n ? (
                    <Popover open={open} onOpenChange={setOpen} trigger="click" placement="bottomRight"
                        content={<QueuedPanel status={s} onDone={() => setOpen(false)} />}>
                        {chip}
                    </Popover>
                ) : chip}
                {/* Closing here keeps the "Update ready" popover from opening by itself after a cancel. */}
                <Button type="link" size="small" onClick={() => { setOpen(false); void cancelRestart(); }}>Cancel</Button>
            </span>
        );
    }
    if (isDismissed(s.update.version)) return null;
    return (
        <Popover open={open} onOpenChange={setOpen} trigger="click" placement="bottomRight"
            content={<UpdatePanel status={s} onDone={() => setOpen(false)} />}>
            <Chip tone="teal" dark={isDarkMode}>Update ready</Chip>
        </Popover>
    );
};
