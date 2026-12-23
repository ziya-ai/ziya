/**
 * ContextRecoveryCardView — what a person sees when a prompt was refused
 * as larger than the model's window and automatic recovery was not enough
 * (design/context-overflow-recovery.md, Surfaces).
 *
 * Top to bottom: what Ziya already tried, where the tokens are, one shared
 * "choose what to keep" section, then the two ways on, each with the size
 * it would leave.  Pure: the record and two callbacks in, choices out.
 * ContextRecoveryCard.tsx applies the choices.
 */
import React, { useMemo, useState } from 'react';
import {
    RecoveryChoices, RecoveryItem, RecoveryRecord, baseTokens, fmtTokens, initialChoices,
    liveRecommendation, option, pctOf, projectChoices, recommendationNote, unreferencedFiles,
} from '../utils/contextRecovery';

interface Props {
    record: RecoveryRecord;
    /** Turn numbers whose messages this client could not place. */
    unresolvedTurns?: ReadonlyArray<number>;
    busy?: boolean;
    onResume: (choices: RecoveryChoices) => void;
    onHandoff: (choices: RecoveryChoices) => void;
}

const ACCENT = 'var(--z-accent, #0d9488)';
const ACCENT_SOFT = 'var(--z-accent-soft, rgba(13,148,136,.12))';
const BORDER = '1px solid var(--z-border, rgba(128,128,128,.35))';
const TRACK = 'var(--z-inset, rgba(128,128,128,.22))';
const MUTED: React.CSSProperties = { color: 'var(--z-text-muted, #72736f)' };
const HEAD: React.CSSProperties = {
    ...MUTED, fontSize: 11, fontWeight: 600, letterSpacing: '.06em', textTransform: 'uppercase', marginTop: 16,
};
const TAG: React.CSSProperties = { ...MUTED, fontSize: 11, padding: '1px 7px', borderRadius: 8, border: BORDER, fontWeight: 400 };
const PILL: React.CSSProperties = {
    fontSize: 11, fontWeight: 600, padding: '1px 7px', borderRadius: 8, marginLeft: 6,
    background: '#2f6f4f', color: '#e8fff3', verticalAlign: 'middle',
};
const CHIP = (ok: boolean): React.CSSProperties => ({
    display: 'inline-block', marginTop: 3, fontSize: 11, fontWeight: 600, padding: '0 6px',
    borderRadius: 4, color: '#fff', background: ok ? '#2f6f4f' : '#b3443c',
});
/** An option row; checked rows are tinted so the chosen set reads at a glance. */
const row = (on: boolean, disabled = false): React.CSSProperties => ({
    display: 'flex', gap: 10, alignItems: 'baseline', marginTop: 2, padding: '7px 8px', borderRadius: 6,
    cursor: disabled ? 'default' : 'pointer', opacity: disabled ? 0.5 : 1,
    background: on && !disabled ? ACCENT_SOFT : 'transparent', fontVariantNumeric: 'tabular-nums',
});
const CHECK: React.CSSProperties = { accentColor: ACCENT, marginTop: 2, flex: 'none' };
const SAVING: React.CSSProperties = { whiteSpace: 'nowrap', fontVariantNumeric: 'tabular-nums' };

const SPENDERS: { key: keyof RecoveryRecord['breakdown']; label: string; color: string }[] = [
    { key: 'filesSelected', label: 'files you selected', color: 'var(--z-tok-files, #0d9488)' },
    { key: 'filesAuto', label: 'added files', color: '#5fb8ae' },
    { key: 'toolOutputEarlier', label: 'earlier tool output', color: 'var(--z-tok-tools, #7b6fb3)' },
    { key: 'toolOutputThisTurn', label: "this turn's tool output", color: '#a79ed0' },
    { key: 'chat', label: 'chat', color: 'var(--z-tok-chat, #2f7fc1)' },
    { key: 'toolsAndSkills', label: 'tools and skills', color: '#c75f8f' },
    { key: 'ast', label: 'ast', color: 'var(--z-tok-ast, #9a9a94)' },
];

const STEP_LABEL: Record<string, string> = {
    fold: 'Folded', tools_within_reach: 'Moved within reach', shed_results: 'Removed results',
    fold_turn_results: 'Set aside results',
};

const CHOICE_LABEL: Record<string, string> = { mute: 'muting', files: 'removing files' };

/** One strip node for what recovered an earlier refusal of this turn. */
function recoveryNode(recovery: string): { kind: string; title: string; detail: string } {
    if (recovery.startsWith('hold')) {
        const what = recovery.split(':')[1]?.split('+').map(k => CHOICE_LABEL[k] || k).join(', ');
        return { kind: 'hold', title: 'You chose', detail: what || 'to resume' };
    }
    const kinds = recovery.split('+').filter(Boolean);
    return {
        kind: kinds[0] || 'recovered',
        title: kinds.map(k => STEP_LABEL[k] || k).join(', '),
        detail: 're-sent',
    };
}

const Node: React.FC<{ kind: string; title: string; detail: string; note?: string; refused?: boolean; accepted?: boolean }> = (
    { kind, title, detail, note, refused, accepted }) => (
    <div data-testid="recovery-node" data-kind={kind}
        style={{ flex: '1 1 120px', border: BORDER, borderRadius: 6, padding: '6px 9px', fontSize: 12, lineHeight: 1.4 }}>
        <div style={{ fontWeight: 600 }}>{title}</div>
        <div style={{ fontVariantNumeric: 'tabular-nums' }}>{detail}</div>
        {note && <div style={{ ...MUTED, fontSize: 11 }}>{note}</div>}
        {(refused || accepted) && <span style={CHIP(!refused)}>{refused ? 'refused' : 'accepted'}</span>}
    </div>
);

const Arrow: React.FC = () => <span style={{ ...MUTED, alignSelf: 'center', flex: 'none' }}>→</span>;

const Meter: React.FC<{ tokens: number; limit: number; fits: boolean; testId: string; note: string }> = (
    { tokens, limit, fits, testId, note }) => (
    <>
        <div style={{ marginTop: 10, height: 6, borderRadius: 3, background: TRACK, overflow: 'hidden' }}>
            <div style={{
                width: `${Math.min(100, pctOf(tokens, limit))}%`, height: '100%',
                background: fits ? ACCENT : 'var(--z-tok-danger, #dc2626)',
            }} />
        </div>
        <div style={{ margin: '6px 0 12px', fontSize: 12, fontVariantNumeric: 'tabular-nums' }}>
            <b data-testid={testId} style={{ fontSize: 14 }}>{pctOf(tokens, limit)}%</b> · {fmtTokens(tokens)}{' '}
            <span style={MUTED}>{note}</span>
        </div>
    </>
);

export const ContextRecoveryCardView: React.FC<Props> = (
    { record, unresolvedTurns = [], busy = false, onResume, onHandoff }) => {
    const [choices, setChoices] = useState<RecoveryChoices>(() => {
        const c = initialChoices(record);
        return { ...c, muteTurns: c.muteTurns.filter(t => !unresolvedTurns.includes(t)) };
    });
    const p = useMemo(() => projectChoices(record, choices), [record, choices]);
    const auto = option(record, 'remove_auto_files');
    const selected = option(record, 'remove_selected_files');
    const mute = option(record, 'mute_turns');
    // One box for every selected file no turn has used.  It only fills
    // removeFiles, so the per-file boxes below stay the record of the choice.
    const unref = useMemo(() => unreferencedFiles(record), [record]);
    const unrefPaths = useMemo(() => unref.map(i => i.path as string), [unref]);
    const allUnref = unrefPaths.length > 0 && unrefPaths.every(p => choices.removeFiles.includes(p));
    const sent = record.attempts.length ? record.attempts[record.attempts.length - 1] : undefined;
    const earlier = record.attempts.slice(0, -1);
    const total = SPENDERS.reduce((n, s) => n + (Number(record.breakdown[s.key]) || 0), 0) || 1;
    // Recomputed from the boxes as they stand: the server's pick was priced
    // on its preselection and can name a destination that no longer fits.
    const recommended = liveRecommendation(record, p);
    const serverPick = record.recommendation?.destination ?? null;
    const liveNote = recommended !== serverPick && record.breakdown.dominant !== 'one_message'
        ? recommendationNote(record, p, recommended) : '';

    const toggle = <T,>(list: T[], v: T): T[] => (list.includes(v) ? list.filter(x => x !== v) : [...list, v]);
    const fileNote = (i: RecoveryItem) =>
        (i.lastTouch == null ? 'never referenced' : `last referenced in turn ${i.lastTouch}`);

    const dest = (id: 'resume' | 'handoff'): React.CSSProperties => ({
        flex: 1, minWidth: 280, borderRadius: 8, padding: '12px 14px',
        border: recommended === id ? `2px solid ${ACCENT}` : BORDER,
    });
    const button = (primary: boolean, disabled: boolean): React.CSSProperties => ({
        padding: '7px 16px', borderRadius: 6, fontWeight: 600, fontSize: 13,
        cursor: disabled ? 'not-allowed' : 'pointer', opacity: disabled ? 0.5 : 1,
        border: primary ? '1px solid transparent' : `1px solid ${ACCENT}`,
        background: primary ? ACCENT : 'transparent',
        color: primary ? 'var(--z-accent-text, #fff)' : ACCENT,
    });
    // The reason, with its first clause (the spender) in bold.
    const because = record.recommendation?.because || '';
    const semi = because.indexOf(';');
    const lead = semi > 0 ? because.slice(0, semi) : because;
    const rest = semi > 0 ? because.slice(semi + 1).trim() : '';
    const cap = (s: string) => (s ? s[0].toUpperCase() + s.slice(1) : s);

    return (
        <div data-testid="context-recovery-card" style={{
            margin: '12px 0', border: BORDER, borderRadius: 10, overflow: 'hidden',
            fontSize: 13, lineHeight: 1.45, fontFamily: 'var(--z-ui-font, sans-serif)',
        }}>
          <div style={{ padding: '14px 16px', borderBottom: BORDER }}>
            <div style={{ fontSize: 15, fontWeight: 600 }}>
                This {record.attempts.some(a => a.iteration > 0) ? 'turn' : 'message'} did not fit in the model's context window
            </div>
            <div style={{ ...MUTED, marginTop: 2 }}>Your message is kept and is sent again once there is room.</div>

            <div style={HEAD}>What Ziya already tried</div>
            <div data-testid="recovery-tried" style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'stretch', marginTop: 6 }}>
                {earlier.map((a, i) => {
                    const r = recoveryNode(a.recovery || '');
                    return (
                        <React.Fragment key={`earlier-${i}`}>
                            <Node kind="sent" title="Sent" detail={fmtTokens(a.tokens)} refused />
                            <Arrow />
                            <Node kind={r.kind} title={r.title} detail={r.detail} />
                            <Arrow />
                        </React.Fragment>
                    );
                })}
                {sent && <Node kind="sent" title="Sent" detail={fmtTokens(sent.tokens)} refused />}
                {record.steps.map((s, i) => (
                    <React.Fragment key={i}>
                        <Arrow />
                        <Node kind={s.kind} title={STEP_LABEL[s.kind] || s.kind}
                            detail={`−${fmtTokens(s.savedTokens)}`} note={s.summary} />
                    </React.Fragment>
                ))}
                {record.steps.length > 0 && (
                    <>
                        <Arrow />
                        <Node kind="resent" title="After these" detail={fmtTokens(baseTokens(record))} />
                    </>
                )}
            </div>
            {record.steps.length === 0 && (
                <div style={{ ...MUTED, fontSize: 12, marginTop: 4 }}>
                    Nothing older was left to fold, and no unused tools to move.
                </div>
            )}

            <div style={HEAD}>Where the {fmtTokens(baseTokens(record))} is</div>
            <div style={{ display: 'flex', height: 10, borderRadius: 5, overflow: 'hidden', marginTop: 6, background: TRACK }}>
                {SPENDERS.map(s => (
                    <div key={s.key} title={s.label} style={{
                        width: `${(100 * (Number(record.breakdown[s.key]) || 0)) / total}%`, background: s.color,
                    }} />
                ))}
            </div>
            <div style={{ ...MUTED, display: 'flex', gap: 12, flexWrap: 'wrap', fontSize: 12, marginTop: 6 }}>
                {SPENDERS.filter(s => Number(record.breakdown[s.key]) > 0).map(s => (
                    <span key={s.key} style={{ whiteSpace: 'nowrap' }}>
                        <span style={{ display: 'inline-block', width: 9, height: 9, borderRadius: 2, background: s.color, marginRight: 5, verticalAlign: 'middle' }} />
                        {s.label} {fmtTokens(Number(record.breakdown[s.key]))}</span>
                ))}
            </div>
            {record.breakdown.largest.length > 0 && (
                <div style={{ ...MUTED, fontSize: 12, marginTop: 4 }}>
                    Largest: {record.breakdown.largest.map(l =>
                        `${l.kind === 'turn' ? `turn ${l.ref}` : l.ref} (${fmtTokens(l.tokens)})`).join(' · ')}
                </div>
            )}
            {because && (
                <div data-testid="recovery-because" style={{
                    marginTop: 10, padding: '8px 12px', borderRadius: 6, fontSize: 12,
                    background: 'rgba(217,164,65,.15)', borderLeft: '3px solid #d9a441',
                }}><b>{cap(lead)}{rest ? '.' : ''}</b>{rest ? ` ${cap(rest)}` : ''}</div>
            )}
            {liveNote && (
                <div data-testid="recovery-live-note" style={{ ...MUTED, fontSize: 12, marginTop: 6 }}>{liveNote}</div>
            )}
          </div>

          <div style={{ padding: '2px 16px 16px' }}>
            <div style={HEAD}>1 · Choose what to keep</div>
            {(auto || selected) && (
                <div style={{ marginTop: 10, marginBottom: 4 }}><b>Files</b> <span style={TAG}>applies either way</span></div>
            )}
            {auto && (
                <label style={row(choices.removeAutoFiles)}>
                    <input type="checkbox" style={CHECK} checked={choices.removeAutoFiles}
                        onChange={() => setChoices(c => ({ ...c, removeAutoFiles: !c.removeAutoFiles }))} />
                    <span style={{ flex: 1 }}>Remove {auto.items.length} added file{auto.items.length === 1 ? '' : 's'}{' '}
                        <span style={MUTED}>(the model can still read them with tools)</span></span>
                    <span style={SAVING}>−{fmtTokens(auto.savedTokens)}</span>
                </label>
            )}
            {unrefPaths.length > 1 && (
                <button type="button" data-testid="recovery-remove-unreferenced" aria-pressed={allUnref}
                    style={{ ...row(allUnref), width: '100%', border: BORDER, font: 'inherit', color: 'inherit', textAlign: 'left' }}
                    onClick={() => setChoices(c => ({
                        ...c,
                        removeFiles: unrefPaths.every(p => c.removeFiles.includes(p))
                            ? c.removeFiles.filter(p => !unrefPaths.includes(p))
                            : [...c.removeFiles, ...unrefPaths.filter(p => !c.removeFiles.includes(p))],
                    }))}>
                    <span style={{ flex: 1 }}>{allUnref ? 'Keep' : 'Remove'} the {unrefPaths.length} unreferenced files{' '}
                        <span style={MUTED}>(selected, but not used by any turn so far)</span></span>
                    <span style={SAVING}>−{fmtTokens(unref.reduce((n, i) => n + (i.tokens || 0), 0))}</span>
                </button>
            )}
            {(selected?.items || []).map(i => (
                <label key={i.path} style={row(choices.removeFiles.includes(i.path as string))}>
                    <input type="checkbox" style={CHECK} checked={choices.removeFiles.includes(i.path as string)}
                        onChange={() => setChoices(c => ({ ...c, removeFiles: toggle(c.removeFiles, i.path as string) }))} />
                    <span style={{ flex: 1 }}>Remove {i.path} <span style={MUTED}>· {fileNote(i)}</span></span>
                    <span style={SAVING}>−{fmtTokens(i.tokens)}</span>
                </label>
            ))}
            {mute && (
                <>
                    <div style={{ marginTop: 14, marginBottom: 4 }}><b>Earlier turns</b> <span style={TAG}>only needed if you resume here</span></div>
                    {mute.items.map(i => {
                        const lost = unresolvedTurns.includes(i.turn as number);
                        return (
                            <label key={i.turn} style={row(choices.muteTurns.includes(i.turn as number), lost)}
                                title={lost ? 'This turn could not be matched to its messages here; mute it from the transcript.' : undefined}>
                                <input type="checkbox" style={CHECK} disabled={lost} checked={choices.muteTurns.includes(i.turn as number)}
                                    onChange={() => setChoices(c => ({ ...c, muteTurns: toggle(c.muteTurns, i.turn as number) }))} />
                                <span style={{ flex: 1, minWidth: 0 }}>Mute turn {i.turn}{' '}
                                    <span style={{ ...MUTED, fontStyle: 'italic' }}>· “{i.preview}”</span></span>
                                <span style={SAVING}>−{fmtTokens(i.tokens)}</span>
                            </label>
                        );
                    })}
                    <div style={{ ...MUTED, fontSize: 12, margin: '6px 0 0 30px' }}>
                        Muted turns stay in the transcript and can be unmuted. A new conversation does not send
                        earlier turns with every message, so there is nothing to mute there; it gets the handoff
                        document and can search and read any turn of this one.
                    </div>
                </>
            )}

            <div style={HEAD}>2 · Continue with these choices</div>
            <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', marginTop: 10 }}>
                <div data-testid="recovery-dest-resume" data-recommended={String(recommended === 'resume')} style={dest('resume')}>
                    <b style={{ fontSize: 14 }}>Resume here</b>
                    {recommended === 'resume' && <span style={PILL}>recommended</span>}
                    <Meter tokens={p.resume} limit={record.limit} fits={p.resumeFits} testId="recovery-resume-pct"
                        note={p.resumeFits ? 'The question is sent again.' : 'Still too large: remove more above.'} />
                    <button data-testid="recovery-resume-button" disabled={busy || !p.resumeFits}
                        style={button(recommended === 'resume', busy || !p.resumeFits)}
                        onClick={() => onResume(choices)}>Apply and resume</button>
                </div>
                <div data-testid="recovery-dest-handoff" data-recommended={String(recommended === 'handoff')} style={dest('handoff')}>
                    <b style={{ fontSize: 14 }}>⛓ Continue in a new conversation</b>
                    {recommended === 'handoff' && <span style={PILL}>recommended</span>}
                    <Meter tokens={p.handoff} limit={record.limit} fits={p.handoffFits} testId="recovery-handoff-pct"
                        note={`at start${record.destinations.handoff?.hasDraft ? '; a handoff draft exists' : '; no handoff draft yet'}. This transcript stays linked and readable.`} />
                    <button data-testid="recovery-handoff-button" disabled={busy || !p.handoffFits}
                        style={button(recommended === 'handoff', busy || !p.handoffFits)}
                        onClick={() => onHandoff({ ...choices, muteTurns: [] })}>
                        Hand off with {p.filesCarried} file{p.filesCarried === 1 ? '' : 's'}…
                    </button>
                </div>
            </div>
          </div>
        </div>
    );
};

export default ContextRecoveryCardView;
