/**
 * @jest-environment jsdom
 *
 * Evidence citations in chat text (utils/claimCitations.ts) and the marker
 * the server puts around a cited value (app/utils/evidence/citations.py):
 *
 *   <span class="ziya-claim" data-tip="…">41.3<sup class="ziya-claim-ref">
 *   <a href="#ev8e1d8a-1">1</a></sup></span>
 *
 * Reported 2026-12-01: `{{claim:orch.task_avg_prompt_k}}` showed in the
 * chat as typed.  The marker reaches the page through sanitizeModelHtml, so
 * what survives it is pinned here.
 *
 * The claimCitations and same-page-link tests fail until the
 * utils/claimCitations.ts and utils/domSanitize.ts diffs are applied.
 */
import { sanitizeModelHtml } from '../domSanitize';

// Request-helper tests use the window's project mirror. Avoid importing the
// application's database dependencies; provider behavior is tested separately.
jest.mock('../../context/ProjectContext', () => ({
    useProjectOptional: () => undefined,
}));

const MARK = '<span class="ziya-claim ziya-claim-flag" data-tip="main.mcp&#95;always&#95;tok@v1 &#183; drifted&#10;'
    + 'Population: tools (n&#61;143)">⚠ 18,250 tokens<sup class="ziya-claim-ref"><a href="#ev8e1d8a-2">2</a></sup></span>';

const dom = (html: string) => {
    const host = document.createElement('div');
    host.innerHTML = sanitizeModelHtml(html);
    return host;
};

describe('the citation marker through the sanitizer', () => {
    it('keeps the class, the tooltip text and the superscript link', () => {
        const span = dom(MARK).querySelector('span.ziya-claim.ziya-claim-flag')!;
        expect(span.getAttribute('data-tip')).toBe('main.mcp_always_tok@v1 · drifted\nPopulation: tools (n=143)');
        expect(span.textContent).toBe('⚠ 18,250 tokens2');
        expect(span.querySelector('sup.ziya-claim-ref a')!.getAttribute('href')).toBe('#ev8e1d8a-2');
    });

    it('keeps the id an Evidence row is found by', () => {
        expect(dom('<span id="ev8e1d8a-2">2</span>').querySelector('#ev8e1d8a-2')!.textContent).toBe('2');
    });

    it('a same-page link stays in the page; an external one still opens a new tab', () => {
        const a = dom(MARK).querySelector('a')!;
        expect(a.getAttribute('target')).toBeNull();
        const ext = dom('<a href="https://example.com/x">x</a>').querySelector('a')!;
        expect(ext.getAttribute('target')).toBe('_blank');
        expect(ext.getAttribute('rel')).toBe('noopener noreferrer');
    });
});

describe('claimCitations', () => {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const cc = () => require('../claimCitations');
    const TEXT = 'Average was {{claim:orch.task_avg_prompt_k|fmt=.1f}}k.';

    beforeEach(() => { cc().__resetForTests(); (window as any).__ZIYA_CURRENT_PROJECT_PATH__ = '/p/roj'; });

    it('recognises a citation and nothing else', () => {
        const { hasClaimCitation } = cc();
        expect(hasClaimCitation(TEXT)).toBe(true);
        expect(hasClaimCitation('{{ claim: a.b@v2.distribution.median | fmt=,.0f | unit }}')).toBe(true);
        expect(hasClaimCitation('{{index}} and {{claim.x}} and {claim:a}')).toBe(false);
        expect(hasClaimCitation('')).toBe(false);
    });

    it('asks the server once per text, for the current project, and caches the answer', async () => {
        const { renderClaimCitations, cachedClaimCitations } = cc();
        const fetchFn = jest.fn().mockResolvedValue({ ok: true, json: async () => ({ text: 'Average was MARKED.', evidence: { citations: 1 } }) });
        expect(cachedClaimCitations(TEXT)).toBeUndefined();
        const [a, b] = await Promise.all([renderClaimCitations(TEXT, fetchFn), renderClaimCitations(TEXT, fetchFn)]);
        expect(a).toBe('Average was MARKED.');
        expect(b).toBe(a);
        expect(await renderClaimCitations(TEXT, fetchFn)).toBe(a);
        expect(fetchFn).toHaveBeenCalledTimes(1);
        const [url, init] = fetchFn.mock.calls[0];
        expect(url).toBe('/api/ledger/render');
        expect(init.method).toBe('POST');
        expect(init.headers['X-Project-Root']).toBe('/p/roj');
        expect(JSON.parse(init.body)).toEqual({ text: TEXT });
        expect(cachedClaimCitations(TEXT)).toBe(a);
    });

    it('text without a citation is never sent', async () => {
        const fetchFn = jest.fn();
        expect(await cc().renderClaimCitations('plain text', fetchFn)).toBe('plain text');
        expect(fetchFn).not.toHaveBeenCalled();
    });

    it('a failed request shows the text as written and is not repeated', async () => {
        const { renderClaimCitations } = cc();
        const fetchFn = jest.fn().mockResolvedValue({ ok: false, status: 500 });
        expect(await renderClaimCitations(TEXT, fetchFn)).toBe(TEXT);
        fetchFn.mockRejectedValue(new Error('offline'));
        expect(await renderClaimCitations(TEXT + ' again', fetchFn)).toBe(TEXT + ' again');
        expect(await renderClaimCitations(TEXT, fetchFn)).toBe(TEXT);
        expect(fetchFn).toHaveBeenCalledTimes(2);
    });
});

describe('the renderer and the stylesheet are wired', () => {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const fs = require('fs'), path = require('path');
    const read = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', '..', ...p), 'utf-8');

    it('MarkdownRenderer resolves citations in replies, not in the user\'s own messages or mid-stream', () => {
        const src = read('components', 'MarkdownRenderer.tsx');
        expect(src).toContain("import { useClaimCitations } from '../utils/claimCitations';");
        expect(src).toContain("useClaimCitations(rawMarkdown, !externalStreaming && !isSubRender && role !== 'human')");
    });

    it('the chat stylesheet styles the marker and its tooltip', () => {
        const css = read('styles', 'theme-tokens.css');
        expect(css).toContain('.ziya-claim[data-tip]:hover::after');
        expect(css).toContain('.ziya-claim-ref a');
    });
});
