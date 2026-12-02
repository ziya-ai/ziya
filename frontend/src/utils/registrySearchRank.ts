/**
 * Name-match tier for MCP registry search results.
 *
 *   0  the query IS the server's name or id
 *   1  the name or id contains the query
 *   2  anything else (description, tag or tool hit)
 *
 * Sort by this first and keep the existing order within a tier.  Same rule
 * as app/utils/registry_search_rank.py and bench_find._match_rank.
 */
export interface NamedService {
    serviceId?: string;
    serviceName?: string;
}

export function nameMatchTier(query: string, service: NamedService): 0 | 1 | 2 {
    const needle = (query || '').trim().toLowerCase();
    if (!needle) return 2;
    const id = (service.serviceId || '').trim().toLowerCase();
    const name = (service.serviceName || '').trim().toLowerCase();
    if (needle === id || needle === name) return 0;
    if (id.includes(needle) || name.includes(needle)) return 1;
    return 2;
}

/** Comparator: negative when \`a\` belongs ahead of \`b\`; 0 within a tier or
 *  when there is no query. */
export function compareNameMatch(query: string, a: NamedService, b: NamedService): number {
    return nameMatchTier(query, a) - nameMatchTier(query, b);
}
