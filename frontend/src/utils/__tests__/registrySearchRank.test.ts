/**
 * Registry panel search: servers whose name or id match the query lead the
 * list (exact first, then containing), and the Sort dropdown orders within
 * each group.  The tier is unit-tested; the panel's use of it is checked in
 * source, as supportLevelRank.test.ts does, because the sort is an inline
 * closure in MCPRegistryModal.
 */
import * as fs from 'fs';
import * as path from 'path';
import { compareNameMatch, nameMatchTier } from '../registrySearchRank';

const svc = (serviceId: string, serviceName: string) => ({ serviceId, serviceName });

describe('nameMatchTier', () => {
    it.each([
        ['slack', 'Slack connector', 0],
        ['acme/x', 'Slack', 0],
        ['acme/slack-mcp', 'Chat bridge', 1],
        ['acme/x', 'Slack MCP Server', 1],
        ['acme/x', 'Chat bridge', 2],
    ])('%s / %s -> %i', (id, name, tier) => {
        expect(nameMatchTier('  SLACK ', svc(id, name))).toBe(tier);
    });

    it('an empty query promotes nothing', () => {
        expect(nameMatchTier('', svc('slack', 'slack'))).toBe(2);
        expect(nameMatchTier('   ', svc('slack', 'slack'))).toBe(2);
    });

    it('tolerates missing fields', () => {
        expect(nameMatchTier('slack', {})).toBe(2);
    });
});

describe('ordering a result list', () => {
    const byName = (a: { serviceName: string }, b: { serviceName: string }) =>
        a.serviceName.localeCompare(b.serviceName);
    const list = [
        svc('a/alpha', 'Alpha'),
        svc('a/slack-tools', 'Slack Tools'),
        svc('a/beta', 'Beta'),
        svc('a/slack', 'Slack'),
        svc('a/slack-archive', 'Slack Archive'),
    ];
    const sorted = (q: string) => [...list]
        .sort((a, b) => compareNameMatch(q, a, b) || byName(a, b))
        .map(s => s.serviceName);

    it('exact, then containing, then the existing sort', () => {
        expect(sorted('slack')).toEqual(['Slack', 'Slack Archive', 'Slack Tools', 'Alpha', 'Beta']);
    });

    it('with no query the existing sort is untouched', () => {
        expect(sorted('')).toEqual(['Alpha', 'Beta', 'Slack', 'Slack Archive', 'Slack Tools']);
    });
});

describe('MCPRegistryModal uses it', () => {
    const source = fs.readFileSync(
        path.join(__dirname, '..', '..', 'components', 'MCPRegistryModal.tsx'), 'utf8');
    const start = source.indexOf('// Apply sorting');
    const block = source.slice(start, source.indexOf('});', start));

    it('the list sort consults the name-match tier before the chosen sort', () => {
        expect(start).toBeGreaterThan(-1);
        const tier = block.indexOf('compareNameMatch(q, a, b)');
        expect(tier).toBeGreaterThan(-1);
        expect(tier).toBeLessThan(block.indexOf("sortBy === 'name'"));
    });
});

describe('same rule as the backend', () => {
    it('app/utils/registry_search_rank.py declares the same three tiers', () => {
        const py = fs.readFileSync(
            path.resolve(__dirname, '..', '..', '..', '..', 'app', 'utils', 'registry_search_rank.py'), 'utf8');
        expect(py).toMatch(/EXACT, CONTAINS, OTHER = 0, 1, 2/);
    });
});
