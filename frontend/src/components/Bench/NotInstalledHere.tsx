/**
 * What installed packages need that is not configured here, listed by
 * package.  A renderer: the list arrives from the server (``view.missing``)
 * and "find" is reported up; nothing is installed from here.
 *
 * ``installable`` rows can be found in a registry and get the find action.
 * The rest are servers a package's own agents define; they are named so the
 * gap is visible.  When the package says how it starts one (``config``), the
 * entry can be copied for mcp_config.json, and ``blockers`` says what that
 * command cannot find on this machine.  Nothing is written from here.
 */
import React from 'react';

export interface LaunchConfig { command: string; args: string[]; env: Record<string, string>; }

export interface MissingCapability {
    kind: string; name: string; groups: string[][]; installable: boolean;
    /** One line from the package manager about this server. */
    note?: string | null;
    /** How the package starts the server, when it says. */
    config?: LaunchConfig | null;
    /** What that command cannot find here; empty = nothing found wrong. */
    blockers?: string[];
}

export const NO_PACKAGE = 'Other';

const roots = (m: MissingCapability): string[] =>
    (m.groups.length ? Array.from(new Set(m.groups.map(g => g[0]))) : [NO_PACKAGE]);

/** Packages A-Z, each with the capabilities it is missing. */
export function missingByPackage(missing: MissingCapability[]): Array<{ pkg: string; items: MissingCapability[] }> {
    const by = new Map<string, MissingCapability[]>();
    for (const m of missing) {
        for (const r of roots(m)) by.set(r, [...(by.get(r) ?? []), m]);
    }
    return Array.from(by.entries())
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([pkg, items]) => ({ pkg, items }));
}

/** The words after a server's name: the package manager's note, else what blocks it. */
export function missingLabel(m: MissingCapability): string {
    if (m.installable) return '';
    if (m.note) return ` (${m.note})`;
    if (m.blockers?.length) return ' (cannot start yet)';
    return ' (not in a registry)';
}

function missingTitle(m: MissingCapability): string | undefined {
    if (m.installable) return undefined;
    const lines = (m.blockers ?? []).map(b => `Cannot start yet: ${b}`);
    lines.push(m.config
        ? 'The package defines this server for another client. To use it in Ziya, copy its config into '
          + 'mcpServers in mcp_config.json, then reload the config from MCP servers.'
        : 'The package defines this server for another client, in its agents\' own '
          + 'config. To use it in Ziya, add it to mcp_config.json.');
    return lines.join('\n');
}

/** The entry as it goes under ``mcpServers`` in mcp_config.json. */
export const configSnippet = (m: MissingCapability): string =>
    JSON.stringify({ [m.name]: m.config }, null, 2);

export interface NotInstalledHereProps {
    missing: MissingCapability[];
    /** Open the Find view on this name; absent = no find action. */
    onFind?: (name: string) => void;
}

const linkBtn: React.CSSProperties = {
    border: 'none', background: 'none', color: 'inherit', cursor: 'pointer',
    textDecoration: 'underline', padding: 0, fontSize: 11,
};

export const NotInstalledHere: React.FC<NotInstalledHereProps> = ({ missing, onFind }) => {
    const [copied, setCopied] = React.useState<string | null>(null);
    const copy = (m: MissingCapability) => {
        const clipboard = typeof navigator !== 'undefined' ? navigator.clipboard : undefined;
        if (!clipboard) return;
        clipboard.writeText(configSnippet(m)).then(() => setCopied(m.name), () => setCopied(null));
    };
    if (missing.length === 0) return null;
    return (
        // Capped and scrolling: many packages each missing servers must not
        // take the board's height.  No shrink, so the cap is what it gets.
        <div data-testid="bench-missing" style={{ fontSize: 11, display: 'flex', flexDirection: 'column', gap: 2,
                                                 maxHeight: 96, overflowY: 'auto', flexShrink: 0 }}>
            {missingByPackage(missing).map(({ pkg, items }) => (
                <div key={pkg} data-testid={`missing-pkg-${pkg}`}
                     style={{ display: 'flex', gap: 8, alignItems: 'baseline', flexWrap: 'wrap' }}>
                    <span title={"The package's agents, and any of its skills that call these servers, "
                                 + 'will not find them. Where its cards sit on the board is not affected.'}>
                        <b>{pkg}</b> <span style={{ color: '#d46b08' }}>expects {items.length} MCP
                        server{items.length === 1 ? '' : 's'} that {items.length === 1 ? 'is' : 'are'} not
                        configured in Ziya:</span>
                    </span>
                    {items.map(m => (m.installable && onFind ? (
                        <button key={m.name} type="button" data-testid={`missing-find-${pkg}|${m.name}`}
                                title="Search the sources for this server" onClick={() => onFind(m.name)} style={linkBtn}>
                            {m.name} · find ▸
                        </button>
                    ) : (
                        <span key={m.name} style={{ display: 'inline-flex', gap: 6, alignItems: 'baseline' }}>
                            <span data-testid={`missing-item-${pkg}|${m.name}`} style={{ opacity: 0.7 }}
                                  title={missingTitle(m)}>
                                {m.name}{missingLabel(m)}
                            </span>
                            {m.config && (
                                <button type="button" data-testid={`missing-copy-${pkg}|${m.name}`} style={linkBtn}
                                        title="Copy this server's entry for mcpServers in mcp_config.json"
                                        onClick={() => copy(m)}>
                                    {copied === m.name ? 'copied' : 'copy config'}
                                </button>
                            )}
                        </span>
                    )))}
                </div>
            ))}
        </div>
    );
};
