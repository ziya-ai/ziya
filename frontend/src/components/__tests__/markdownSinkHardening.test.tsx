/**
 * @jest-environment jsdom
 *
 * Audit #1 sinks in chat markdown, through the REAL MarkdownRenderer and the
 * real marked lexer:
 *
 *   links       `<a href={linkToken.href}>` had no scheme check, and React
 *               18 does not block javascript: hrefs.
 *   code fence  CodeBlock's fallback "escape" (used before Prism is loaded,
 *               and for an unknown language) replaced '<' with '<', so a
 *               fence's text was inserted as HTML.
 *
 * Needs the ESM transform override for marked, like tildeFenceDollarLocalize:
 *   CI=true npx craco test markdownSinkHardening --watchAll=false \
 *     --transformIgnorePatterns "node_modules/(?!(marked|uuid|react-diff-view)/)"
 * Under the default runner the require fails and the cases are skipped; the
 * last case reports that, so a skip is visible rather than silent.
 */
jest.mock('uuid', () => ({ v4: () => 'msh-uuid' }));
jest.mock('prismjs/themes/prism.css', () => ({}), { virtual: true });
jest.mock('prismjs/themes/prism-tomorrow.css', () => ({}), { virtual: true });
jest.mock('react-diff-view/style/index.css', () => ({}), { virtual: true });
jest.mock('katex/dist/katex.min.css', () => ({}), { virtual: true });

jest.mock('../../context/ActiveChatContext', () => {
    const chat = {
        reasoningContentMap: new Map(), currentConversationId: 'msh', currentMessages: [],
        throttlingRecoveryData: new Map(), addStreamingConversation: () => {},
        setThrottlingRecoveryData: () => {},
    };
    return { useActiveChat: () => chat, useActiveChatOptional: () => chat };
});
jest.mock('../../context/StreamingContext', () => ({
    useStreamingContext: () => ({
        isStreaming: false, isStreamingAny: false,
        currentConversationId: 'msh', streamingConversations: new Set(),
    }),
}));
jest.mock('../../context/ThemeContext', () => ({
    useTheme: () => ({ isDarkMode: false, toggleTheme: () => {}, setTheme: () => {}, themeAlgorithm: undefined }),
}));
jest.mock('../../context/ProjectContext', () => {
    const project = { currentProject: { id: 't', name: 't', path: '/t' } };
    return { useProject: () => project, useProjectOptional: () => project };
});
jest.mock('../../context/FolderContext', () => ({
    useFolderContext: () => ({ checkedKeys: [], addFilesToContext: async () => [] }),
}));
jest.mock('../../hooks/useSendPayload', () => ({ useSendPayload: () => ({ send: async () => '' }) }));
jest.mock('../D3Renderer', () => ({
    D3Renderer: () => {
        const React = require('react');
        return React.createElement('div', { 'data-testid': 'd3-diagram-stub' }, 'diagram');
    },
}));

import React from 'react';
import { render, waitFor } from '@testing-library/react';

(global as any).IntersectionObserver = class {
    _cb: any;
    constructor(cb: any) { this._cb = cb; }
    observe(el: any) { this._cb && this._cb([{ isIntersecting: true, target: el, intersectionRatio: 1 }], this); }
    unobserve() {}
    disconnect() {}
    takeRecords() { return []; }
};
(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
if (!window.matchMedia) {
    (window as any).matchMedia = (q: string) => ({
        matches: false, media: q, onchange: null,
        addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, dispatchEvent() { return false; },
    });
}

let MarkdownRenderer: any;
let ACTIVE = false;
try {
    // eslint-disable-next-line @typescript-eslint/no-var-requires, global-require
    MarkdownRenderer = require('../MarkdownRenderer').MarkdownRenderer;
    ACTIVE = !!MarkdownRenderer;
} catch {
    ACTIVE = false;
}
const maybe = ACTIVE ? it : it.skip;

const renderMd = (markdown: string) => render(
    <MarkdownRenderer markdown={markdown} enableCodeApply={true} isStreaming={false} forceRender={true} />,
);

const handlerElements = (root: Element) =>
    Array.from(root.querySelectorAll('*')).filter(el =>
        Array.from(el.attributes).some(a => /^on/i.test(a.name)));

describe('markdown links', () => {
    maybe('a javascript: link renders without an href; an https link keeps its href', async () => {
        const { container } = renderMd('See [bad one](javascript:window.__msh=1) and [good one](https://example.com/x).');
        await waitFor(() => expect(container.textContent).toContain('good one'), { timeout: 15000 });
        const anchors = Array.from(container.querySelectorAll('a'));
        const bad = anchors.find(a => a.textContent === 'bad one');
        const good = anchors.find(a => a.textContent === 'good one');
        expect(bad).toBeDefined();
        expect(bad!.getAttribute('href')).toBeNull();
        expect(good!.getAttribute('href')).toBe('https://example.com/x');
        expect(container.innerHTML).not.toMatch(/href="javascript:/i);
    });
});

describe('code fence with no language', () => {
    maybe('shows markup as text and inserts no element from it', async () => {
        const fence = ['```', 'before <img src="x" onerror="window.__msh=2"> after', '```'].join('\n');
        const { container } = renderMd(fence);
        await waitFor(() => expect(container.textContent).toContain('before'), { timeout: 15000 });
        await new Promise(r => setTimeout(r, 200));
        expect(container.querySelector('pre img, code img')).toBeNull();
        expect(handlerElements(container)).toEqual([]);
        expect(container.textContent).toContain('<img src="x" onerror="window.__msh=2">');
        expect(container.textContent).toContain('after');
    });

    maybe('an unknown language behaves the same', async () => {
        const fence = ['```notalanguage', 'x <b onmouseover="window.__msh=3">bold?</b> y', '```'].join('\n');
        const { container } = renderMd(fence);
        await waitFor(() => expect(container.textContent).toContain('bold?'), { timeout: 15000 });
        await new Promise(r => setTimeout(r, 200));
        expect(container.querySelector('pre b, code b')).toBeNull();
        expect(handlerElements(container)).toEqual([]);
    });
});

describe('runner', () => {
    it('reports whether the real-renderer cases ran', () => {
        // eslint-disable-next-line no-console
        if (!ACTIVE) console.warn('markdownSinkHardening: MarkdownRenderer not loadable under this transform; cases skipped');
        expect(typeof ACTIVE).toBe('boolean');
    });
});
