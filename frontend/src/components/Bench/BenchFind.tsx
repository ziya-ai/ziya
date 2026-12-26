/**
 * Find view (design/capabilities-hub.md, slice 8b).
 *
 * Browse is a QUERY, not a shelf.  The sources behind the bench hold tens of
 * thousands of skills and MCP servers, so this view never lists a catalog:
 *
 *   empty query   panels derived from THIS bench -- skills here that need a
 *                 server the config lacks, installed skills whose source moved
 *                 on, skills in the sources whose requirements the servers on
 *                 hand already satisfy.  No curated default, no trust tier.
 *   a query       one column per source: top-N hits, "+M more", and a link to
 *                 the full registry.  A registry support level is a badge on
 *                 a hit, nothing more.
 *
 * A renderer: results arrive through ``model.find``, installs go through
 * ``model.install`` (which lands files at the lens's layer and places them
 * there in one call).  It fetches nothing.
 *
 * With ``model.findSources`` every source is asked on its own: a column per
 * source appears at once and is filled when that source answers, so a source
 * that answers in 0.2 s is not held back by one that takes 15 s.  Without it
 * one request is made and the columns arrive together.
 */
import React, { useEffect, useRef, useState } from 'react';
import type { FindColumn, FindHit, FindHome, FindResponse, FindSource } from '../../hooks/useBench';
import { isFindResults, MCP_FIND_COLUMN } from '../../hooks/useBench';
import type { Layer, PlacementState } from '../../utils/activation';
import {
    REGISTRY_OFF_EVENT, readRegistriesOff, sameRegistrySet, writeRegistriesOff,
} from '../../utils/registrySelection';
import { useBenchActions } from './BenchActions';
import { KindMark, columnKind, kindColor } from './KindMark';
import { rejectionText } from './laneDnd';

export interface BenchFindModel {
    find: (q: string, n?: number, registriesOff?: string[], source?: string) => Promise<FindResponse>;
    /** The skill sources a query goes to; absent = one request for all of them. */
    findSources?: () => Promise<FindSource[]>;
    /** Absent = read-only (no install buttons). */
    install?: (source: string, id: string, state: PlacementState | null) => Promise<unknown>;
    /** Install an MCP server from its registry.  Absent = MCP hits only link
     *  to the registry panel. */
    installServer?: (serviceId: string, providerId?: string | null) => Promise<{ server_name?: string; warnings?: string[] }>;
    lens: Layer;
}

export interface BenchFindProps {
    model: BenchFindModel;
    /** Open already searching for this (e.g. a server a package is missing). */
    initialQuery?: string;
}

export const DEBOUNCE_MS = 300;
/** A column still waiting shows the seconds it has waited from here on. */
export const SLOW_S = 2;
const N = 8;
const LANDS_IN: Record<Layer, string> = {
    user: 'your skills (every project)', project: "this project's skills", conversation: "this project's skills",
};

const border = '1px solid var(--mockup-border, rgba(127,127,127,0.35))';
const muted: React.CSSProperties = { opacity: 0.6 };
const label: React.CSSProperties = { fontSize: 10, letterSpacing: '.08em', opacity: 0.6, margin: '6px 0 4px' };
const smallBtn: React.CSSProperties = { fontSize: 11, padding: '2px 8px', borderRadius: 5, color: 'inherit', background: 'none', border, cursor: 'pointer' };
const linkBtn: React.CSSProperties = { border: 'none', background: 'none', color: 'inherit', cursor: 'pointer',
                                       textDecoration: 'underline', padding: 0, fontSize: 11 };
const shortVersion = (v?: string | null) => (v ? (v.length > 12 ? v.slice(0, 8) : v) : '—');

const TEAL = '#0d9488';
const FIND_CSS = `
@keyframes ziya-find-sweep { from { transform: translateX(-100%); } to { transform: translateX(350%); } }
@keyframes ziya-find-spin { to { transform: rotate(360deg); } }`;

const Spinner: React.FC = () => (
    <span aria-hidden style={{ display: 'inline-block', width: 10, height: 10, borderRadius: '50%', flexShrink: 0,
                               border: '2px solid rgba(13,148,136,0.3)', borderTopColor: TEAL,
                               animation: 'ziya-find-spin 0.8s linear infinite' }} />
);

/** Seconds since it was mounted, from SLOW_S on. */
const Elapsed: React.FC = () => {
    const [s, setS] = useState(0);
    useEffect(() => {
        const t = setInterval(() => setS(x => x + 1), 1000);
        return () => clearInterval(t);
    }, []);
    return s >= SLOW_S ? <span data-testid="find-elapsed">{s}s</span> : null;
};

/** The one install under way: the row it belongs to and what to say about it. */
interface Busy { key: string; name: string; from: string; verb: 'Installing' | 'Updating'; detail: string; }
const NO_PROGRESS = 'no progress is reported until it finishes';

export const BenchFind: React.FC<BenchFindProps> = ({ model, initialQuery = '' }) => {
    const { find, findSources, install, installServer, lens } = model;
    const { openRegistry } = useBenchActions();
    const [q, setQ] = useState(initialQuery);
    const [tick, setTick] = useState(0);          // bumped after an install to re-ask the same query
    const [result, setResult] = useState<FindResponse | null>(null);
    const [loading, setLoading] = useState(false);
    // Sources asked for the current query that have not answered yet, and how many were asked.
    const [pending, setPending] = useState<string[]>([]);
    const [asked, setAsked] = useState(0);
    const sourcesRef = useRef<FindSource[] | null>(null);
    const [error, setError] = useState<string | null>(null);
    const [notice, setNotice] = useState<string | null>(null);
    // Whether the notice reports a failure.
    const [failed, setFailed] = useState(false);
    // The install under way (skill, update or MCP server); one at a time.
    const [busy, setBusy] = useState<Busy | null>(null);
    const sourceName = (source: string) =>
        (result && isFindResults(result) ? result.per_source.find(c => c.source === source)?.name : undefined)
        ?? (source === MCP_FIND_COLUMN ? 'MCP registry' : source);
    const seq = useRef(0);
    const lastQ = useRef('');
    // MCP registries switched off: one setting shared with the registry panel.
    const [off, setOff] = useState<string[]>(readRegistriesOff);
    useEffect(() => {
        const onChanged = () => setOff(prev => {
            const next = readRegistriesOff();
            return sameRegistrySet(prev, next) ? prev : next;
        });
        window.addEventListener(REGISTRY_OFF_EVENT, onChanged);
        return () => window.removeEventListener(REGISTRY_OFF_EVENT, onChanged);
    }, []);
    const toggleRegistry = (id: string) => {
        const next = off.includes(id) ? off.filter(x => x !== id) : [...off, id];
        writeRegistriesOff(next);
        setOff(next);
    };

    // The home panels load at once and a re-ask is immediate; a typed query
    // waits for the keys to settle.  A late answer to an earlier ask is dropped.
    useEffect(() => {
        const mine = ++seq.current;
        const live = () => seq.current === mine;
        const delay = q === lastQ.current ? 0 : DEBOUNCE_MS;
        lastQ.current = q;
        // At once, before the keys settle: the view shows it has the query.
        setLoading(true);
        const whole = () => (off.length ? find(q, N, off) : find(q, N)).then(
            r => { if (live()) { setResult(r); setError(null); } },
            e => { if (live()) setError(String((e as Error)?.message ?? e)); },
        ).finally(() => { if (live()) { setPending([]); setLoading(false); } });
        const each = async () => {
            let sources: FindSource[];
            try {
                sources = sourcesRef.current ?? (sourcesRef.current = await findSources!());
            } catch {
                if (live()) void whole();
                return;
            }
            if (!live()) return;
            const stubs: FindColumn[] = [
                ...sources.map(s => ({ source: s.id, name: s.name, kind: s.kind, total: null, hits: [] })),
                { source: MCP_FIND_COLUMN, name: 'MCP registry', kind: 'mcp', total: null, hits: [] },
            ];
            // A column keeps what it showed (dimmed) until its source answers.
            setResult(prev => ({ q, per_source: stubs.map(s =>
                (prev && isFindResults(prev) && prev.per_source.find(c => c.source === s.source)) || s) }));
            setError(null);
            setAsked(stubs.length);
            setPending(stubs.map(s => s.source));
            let left = stubs.length;
            for (const stub of stubs) {
                find(q, N, off.length ? off : undefined, stub.source).then(
                    // No column in the answer: the source is unavailable and its column is dropped.
                    (r): FindColumn | null => (isFindResults(r) ? r.per_source.find(c => c.source === stub.source) ?? null : null),
                    (e): FindColumn | null => ({ ...stub, error: String((e as Error)?.message ?? e) }),
                ).then(col => {
                    if (!live()) return;
                    setResult(prev => (prev && isFindResults(prev) ? { ...prev, per_source: col
                        ? prev.per_source.map(c => (c.source === stub.source ? col : c))
                        : prev.per_source.filter(c => c.source !== stub.source) } : prev));
                    setPending(p => p.filter(s => s !== stub.source));
                    if (--left === 0) setLoading(false);
                });
            }
        };
        const t = setTimeout(() => { void (q.trim() && findSources ? each() : whole()); }, delay);
        return () => clearTimeout(t);
    }, [find, findSources, q, tick, off]);
    // Waiting with no column of its own to say so: what is shown is the last answer.
    const stale = loading && pending.length === 0;
    const staleStyle: React.CSSProperties = { opacity: stale ? 0.5 : 1, transition: 'opacity 0.15s' };

    const doInstall = async (h: { source: string; id: string; name: string }, state: PlacementState | null) => {
        if (!install || busy) return;
        setNotice(null);
        setBusy({ key: `${h.source}:${h.id}`, name: h.name, from: sourceName(h.source),
                  verb: state ? 'Installing' : 'Updating',
                  detail: `fetching the files from the source, then writing them to ${LANDS_IN[lens]}; ${NO_PROGRESS}` });
        try {
            await install(h.source, h.id, state);
            setFailed(false);
            setNotice(state ? `${h.name} installed → ${state === 'always' ? 'on hand' : 'within reach'}` : `${h.name} updated`);
            setTick(t => t + 1);
        } catch (e) {
            const reason = (e as { reason?: unknown })?.reason;
            setFailed(true);
            setNotice(typeof reason === 'string' ? rejectionText(reason, h.name)
                                                 : `Could not install ${h.name}: ${String((e as Error)?.message ?? e)}`);
        } finally {
            setBusy(null);
        }
    };

    const doInstallServer = async (h: FindHit) => {
        if (!installServer || busy) return;
        setNotice(null);
        setBusy({ key: `${h.source}:${h.id}`, name: h.name, from: sourceName(h.source), verb: 'Installing',
                  detail: `the registry is installing the server; ${NO_PROGRESS}` });
        try {
            // A server listed in several registries is installed from the first.
            const r = await installServer(h.id, h.provider ? h.provider.split(',')[0].trim() : null);
            const warnings = r?.warnings ?? [];
            setFailed(false);
            setNotice(`${r?.server_name || h.name} installed${warnings.length ? `, with warnings: ${warnings.join('; ')}` : ''}`);
            setTick(t => t + 1);
        } catch (e) {
            setFailed(true);
            setNotice(`Could not install ${h.name}: ${String((e as Error)?.message ?? e)}`);
        } finally {
            setBusy(null);
        }
    };

    const hitRow = (h: FindHit, kind: string) => (
        <div key={`${h.source}:${h.id}`} data-testid={`hit-${h.source}:${h.id}`}
             style={{ padding: '5px 8px', borderTop: border, display: 'flex', flexDirection: 'column', gap: 2, fontSize: 11 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <KindMark kind={columnKind(kind)} />
                <b style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{h.name}</b>
                {h.provider && (
                    <span data-testid={`hit-provider-${h.id}`} title="Registry this server is listed in" style={{ ...muted, fontSize: 10 }}>{h.provider}</span>
                )}
                {h.support_level && (
                    <span data-testid="hit-support" style={{ fontSize: 9, padding: '0 5px', borderRadius: 8, border, opacity: 0.8 }}>{h.support_level}</span>
                )}
                {h.installed && <span data-testid={`hit-installed-${h.id}`} style={{ fontSize: 10, color: '#0d9488' }}>installed</span>}
            </div>
            {h.description && (
                <div style={{ ...muted, fontSize: 10, overflow: 'hidden', display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical' }}>
                    {h.description}
                </div>
            )}
            {h.tags && h.tags.length > 0 && (
                <div data-testid={`hit-tags-${h.id}`} style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                    {h.tags.map(t => (
                        <span key={t} style={{ fontSize: 9, padding: '0 5px', borderRadius: 8, border, opacity: 0.7 }}>{t}</span>
                    ))}
                </div>
            )}
            {h.matched && h.matched.length > 0 && (
                <div style={{ fontSize: 10 }}><span style={muted}>{kind === 'mcp' ? 'tools' : 'skills'}: </span>{h.matched.join(', ')}</div>
            )}
            {h.missing_requires && h.missing_requires.length > 0 && (
                <div data-testid={`hit-needs-${h.id}`} style={{ fontSize: 10, color: '#d46b08' }}>needs {h.missing_requires.join(', ')}</div>
            )}
            <div style={{ display: 'flex', gap: 6, marginTop: 2 }}>
                {kind === 'mcp'
                    ? (installServer
                        ? !h.installed && (
                            <button type="button" aria-label={`Install ${h.name}`} data-testid={`hit-install-${h.id}`}
                                    disabled={busy !== null} onClick={() => void doInstallServer(h)}
                                    style={{ ...smallBtn, display: 'inline-flex', gap: 5, alignItems: 'center',
                                             opacity: busy !== null && busy.key !== `${h.source}:${h.id}` ? 0.5 : 1 }}>
                                {busy?.key === `${h.source}:${h.id}` ? <><Spinner /> installing…</> : 'install'}
                            </button>)
                        : openRegistry && <button type="button" onClick={openRegistry} style={linkBtn}>open registry ▸</button>)
                    : install && !h.installed && (busy?.key === `${h.source}:${h.id}` ? (
                        <span data-testid={`hit-installing-${h.id}`}
                              style={{ fontSize: 11, color: TEAL, display: 'inline-flex', gap: 5, alignItems: 'center' }}>
                            <Spinner /> installing…
                        </span>
                    ) : (
                        <>
                            <button type="button" aria-label={`Install ${h.name} on hand`} disabled={busy !== null}
                                    onClick={() => void doInstall(h, 'always')} style={{ ...smallBtn, opacity: busy ? 0.5 : 1 }}>→ on hand</button>
                            <button type="button" aria-label={`Install ${h.name} within reach`} disabled={busy !== null}
                                    onClick={() => void doInstall(h, 'ondemand')} style={{ ...smallBtn, opacity: busy ? 0.5 : 1 }}>→ within reach</button>
                        </>
                    ))}
            </div>
        </div>
    );

    const home = (h: FindHome) => {
        const empty = h.needs.length + h.updates.length + h.pairs_with.length === 0;
        return (
            <div data-testid="find-home" data-stale={String(stale)}
                 style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: 12, ...staleStyle }}>
                {h.needs.length > 0 && (
                    <section data-testid="find-needs" style={{ border, borderRadius: 6, padding: 8 }}>
                        <div style={label}>THIS BENCH NEEDS</div>
                        {h.needs.map(n => (
                            <div key={n.key} style={{ fontSize: 11, display: 'flex', gap: 6, alignItems: 'baseline', flexWrap: 'wrap' }}>
                                <b>{n.name}</b><span style={muted}>needs</span>
                                {n.missing.map(m => (
                                    <button key={m} type="button" onClick={() => setQ(m.slice(m.indexOf(':') + 1))} style={linkBtn}
                                            title="Search the sources for this server">{m}</button>
                                ))}
                            </div>
                        ))}
                    </section>
                )}
                {h.updates.length > 0 && (
                    <section data-testid="find-updates" style={{ border, borderRadius: 6, padding: 8 }}>
                        <div style={label}>UPDATES</div>
                        {h.updates.map(u => (
                            <div key={u.key} style={{ fontSize: 11, display: 'flex', gap: 6, alignItems: 'center' }}>
                                <b style={{ flex: 1 }}>{u.name}</b>
                                <span style={muted}>{shortVersion(u.installed_version)} → {shortVersion(u.current_version)}</span>
                                {install && (
                                    <button type="button" aria-label={`Update ${u.name}`} disabled={busy !== null}
                                            style={{ ...smallBtn, opacity: busy !== null && busy.key !== `${u.source}:${u.id}` ? 0.5 : 1 }}
                                            onClick={() => void doInstall({ source: u.source, id: u.id, name: u.name }, null)}>
                                        {busy?.key === `${u.source}:${u.id}` ? 'updating…' : 'update'}</button>
                                )}
                            </div>
                        ))}
                    </section>
                )}
                {h.pairs_with.length > 0 && (
                    <section data-testid="find-pairs" style={{ border, borderRadius: 6, padding: 8 }}>
                        <div style={label}>PAIRS WITH WHAT YOU HAVE</div>
                        <div style={{ ...muted, fontSize: 10 }}>skills whose servers are already on this bench</div>
                        {h.pairs_with.map(p => hitRow(p, 'skill'))}
                    </section>
                )}
                {empty && (
                    <div data-testid="find-home-empty" style={{ ...muted, fontSize: 11 }}>
                        Nothing to suggest from this bench yet — type to search the sources.
                    </div>
                )}
            </div>
        );
    };

    const columns = (cols: FindColumn[]) => (
        <div data-testid="find-columns" data-stale={String(stale)}
             style={{ display: 'grid', gridTemplateColumns: `repeat(${Math.max(1, cols.length)}, minmax(0, 1fr))`, gap: 12, flex: 1, minHeight: 0, ...staleStyle }}>
            {cols.map(c => {
                const more = c.total !== null ? Math.max(0, c.total - c.hits.length) : 0;
                const ck = columnKind(c.kind);
                const waiting = pending.includes(c.source);
                return (
                    <section key={c.source} data-testid={`find-col-${c.source}`} data-kind={ck} aria-busy={waiting}
                             style={{ border, borderTop: `3px solid ${kindColor(ck)}`, borderRadius: 6, minHeight: 0, overflowY: 'auto' }}>
                        {/* A heading, not a result: tinted, upper case and ruled off, so it
                            does not read as the first hit (which is a mark and a bold name too). */}
                        <div data-testid={`find-col-head-${c.source}`} role="heading" aria-level={3}
                             style={{ padding: '5px 8px', fontSize: 10, display: 'flex', gap: 6, alignItems: 'baseline',
                                      background: 'rgba(127,127,127,0.14)', borderBottom: border, marginBottom: 6 }}>
                            <KindMark kind={ck} />
                            <span style={{ fontWeight: 700, textTransform: 'uppercase', letterSpacing: '.08em' }}>{c.name}</span>
                            <span style={{ ...muted, fontSize: 10 }}>{ck === 'mcp' ? 'servers' : `skills · ${c.kind}`}</span>
                            {waiting ? (
                                <span data-testid={`find-col-pending-${c.source}`} role="status"
                                      style={{ marginLeft: 'auto', fontSize: 10, color: TEAL, display: 'inline-flex', gap: 5, alignItems: 'center' }}>
                                    <Spinner /> searching… <Elapsed key={q} />
                                </span>
                            ) : c.total !== null && (
                                <span style={{ ...muted, marginLeft: 'auto', fontSize: 10 }}>{c.total} match{c.total === 1 ? '' : 'es'}</span>
                            )}
                        </div>
                        {c.registries && c.registries.length > 0 && (
                            <div data-testid="find-registries" role="group" aria-label="Registries searched"
                                 style={{ padding: '0 8px 6px', display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                                {c.registries.map(r => (
                                    <button key={r.id} type="button" role="checkbox" aria-checked={r.selected}
                                            data-testid={`find-registry-${r.id}`} onClick={() => toggleRegistry(r.id)}
                                            title={r.selected ? `Searching ${r.name}; click to leave it out` : `${r.name} is left out; click to search it`}
                                            style={{ fontSize: 10, padding: '1px 7px', borderRadius: 10, cursor: 'pointer',
                                                     background: r.selected ? 'rgba(20,184,166,0.15)' : 'none',
                                                     color: r.selected ? '#0d9488' : 'inherit', opacity: r.selected ? 1 : 0.55,
                                                     border: r.selected ? '1px solid #0d9488' : border }}>
                                        {r.selected ? '✓ ' : ''}{r.name}
                                    </button>
                                ))}
                            </div>
                        )}
                        {!waiting && c.error && <div role="alert" style={{ padding: 8, fontSize: 11, color: '#d46b08' }}>unavailable: {c.error}</div>}
                        {!waiting && !c.error && c.hits.length === 0 && <div style={{ ...muted, padding: 8, fontSize: 11 }}>no match</div>}
                        {waiting && c.hits.length === 0 && (
                            <div style={{ ...muted, padding: 8, fontSize: 11 }}>asking {c.name}…</div>
                        )}
                        <div data-testid={`find-col-hits-${c.source}`} data-stale={String(waiting)}
                             style={{ opacity: waiting ? 0.4 : 1, transition: 'opacity 0.15s' }}>
                            {c.hits.map(h => hitRow(h, c.kind))}
                        </div>
                        {(more > 0 || c.source === MCP_FIND_COLUMN) && (
                            <div data-testid={`find-more-${c.source}`} style={{ padding: '5px 8px', borderTop: border, fontSize: 10, display: 'flex', gap: 8 }}>
                                {more > 0 && <span style={muted}>+{more} more</span>}
                                {c.source === MCP_FIND_COLUMN && openRegistry && (
                                    <button type="button" data-testid="find-open-registry" onClick={openRegistry} style={linkBtn}>open full registry ▸</button>
                                )}
                            </div>
                        )}
                    </section>
                );
            })}
        </div>
    );

    return (
        <div data-testid="bench-find" style={{ display: 'flex', flexDirection: 'column', gap: 8, flex: 1, minHeight: 0 }}>
            <style>{FIND_CSS}</style>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <input data-testid="find-input" value={q} onChange={e => setQ(e.target.value)} autoFocus
                       placeholder="search skills and MCP servers…" aria-label="Search the sources"
                       style={{ flex: 1, fontSize: 13, padding: '5px 10px', borderRadius: 6, border, background: 'none', color: 'inherit' }} />
                {loading && (
                    <span data-testid="find-loading"
                          style={{ fontSize: 11, color: TEAL, display: 'inline-flex', gap: 6, alignItems: 'center' }}>
                        <Spinner />
                        {pending.length > 0 ? `searching… ${asked - pending.length} of ${asked} sources answered` : 'searching…'}
                    </span>
                )}
            </div>
            {/* Always 2px tall, so the results do not jump when it starts. */}
            <div data-testid="find-progress" data-active={String(loading)} aria-hidden
                 style={{ height: 2, borderRadius: 1, overflow: 'hidden', background: loading ? 'rgba(13,148,136,0.15)' : 'transparent' }}>
                {loading && (
                    <div style={{ width: '30%', height: '100%', background: TEAL, animation: 'ziya-find-sweep 1.1s ease-in-out infinite' }} />
                )}
            </div>
            <div style={{ ...muted, fontSize: 10 }}>a query goes to every source; installs land in {LANDS_IN[lens]}</div>
            {error && <div role="alert" style={{ fontSize: 11, color: '#d46b08' }}>Could not search: {error}</div>}
            {busy && (
                <div data-testid="find-installing"
                     style={{ fontSize: 11, display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap', padding: '4px 8px',
                              borderRadius: 6, color: TEAL, background: 'rgba(13,148,136,0.1)' }}>
                    <Spinner />
                    <span>{busy.verb} <b>{busy.name}</b> from {busy.from}…</span>
                    <Elapsed />
                    <span style={{ ...muted, color: 'inherit' }}>{busy.detail}</span>
                </div>
            )}
            {notice && (
                <div role="status" data-outcome={failed ? 'failed' : 'ok'}
                     style={{ fontSize: 11, whiteSpace: 'pre-wrap', color: failed ? '#d46b08' : TEAL }}>{failed ? '✗ ' : '✓ '}{notice}</div>
            )}
            {result && (isFindResults(result) ? columns(result.per_source) : home(result))}
        </div>
    );
};
