/**
 * @jest-environment jsdom
 *
 * Audit #1 sinks inside a tool block (MarkdownRenderer ToolBlock):
 *
 *   GenericToolBlock  rendered a tool result's markdown with marked and put
 *                     the HTML into the page unsanitised; a fetched page, a
 *                     README or a Slack message could carry an element with an
 *                     event handler.
 *   DiffLine          inserted any diff line containing the literal Prism
 *                     marker `<span class="token` as finished HTML.
 *
 * jsdom does not load images, so the assertions are on what reaches the DOM:
 * no element carries an on* attribute.  Each is paired with a positive check
 * that the surrounding content rendered, so an empty render cannot pass.
 * marked is mocked to the identity, as in toolDiffPreview.test.tsx, so the
 * raw HTML reaches the sanitiser exactly as the tool returned it.
 */
jest.mock('marked', () => {
  const m: any = (s: string) => s;
  m.lexer = () => [];
  m.parse = (s: string) => s;
  m.parseInline = (s: string) => s;
  m.walkTokens = () => {};
  m.setOptions = () => {};
  m.use = () => {};
  m.Lexer = class { static lex() { return []; } };
  return { marked: m, Lexer: m.Lexer, Tokens: {} };
});
jest.mock('uuid', () => ({ v4: () => 'tbsh-uuid' }));
jest.mock('prismjs/themes/prism.css', () => ({}), { virtual: true });
jest.mock('prismjs/themes/prism-tomorrow.css', () => ({}), { virtual: true });
jest.mock('react-diff-view/style/index.css', () => ({}), { virtual: true });
jest.mock('katex/dist/katex.min.css', () => ({}), { virtual: true });

jest.mock('../../context/ActiveChatContext', () => {
  const chat = {
    reasoningContentMap: new Map(), currentConversationId: 'c', currentMessages: [],
    throttlingRecoveryData: new Map(), addStreamingConversation: () => {},
    setThrottlingRecoveryData: () => {},
  };
  return { useActiveChat: () => chat, useActiveChatOptional: () => chat };
});
jest.mock('../../context/StreamingContext', () => ({
  useStreamingContext: () => ({
    isStreaming: false, isStreamingAny: false, currentConversationId: 'c',
    streamingConversations: new Set<string>(),
  }),
}));
jest.mock('../../context/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false, toggleTheme: () => {}, setTheme: () => {} }),
}));
jest.mock('../../context/ProjectContext', () => ({
  useProject: () => ({ currentProject: { id: 'p', name: 'p', path: '/p' } }),
}));
jest.mock('../../context/FolderContext', () => ({
  useFolderContext: () => ({ checkedKeys: [], addFilesToContext: async () => [] }),
}));
jest.mock('../../hooks/useSendPayload', () => ({
  useSendPayload: () => ({ send: async () => '' }),
}));

import React from 'react';
import { render, waitFor, fireEvent } from '@testing-library/react';

(global as any).IntersectionObserver = class {
  observe() {} unobserve() {} disconnect() {} takeRecords() { return []; }
};
(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
if (!window.matchMedia) {
  (window as any).matchMedia = (q: string) => ({
    matches: false, media: q, onchange: null, addEventListener() {}, removeEventListener() {},
    addListener() {}, removeListener() {}, dispatchEvent() { return false; },
  });
}

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { ToolBlock } = require('../MarkdownRenderer');

const handlerElements = (root: Element) =>
  Array.from(root.querySelectorAll('*')).filter(el =>
    Array.from(el.attributes).some(a => /^on/i.test(a.name)));

describe('tool result markdown (GenericToolBlock)', () => {
  it('sanitizes the HTML of a markdown tool result and still renders it', async () => {
    const result = '**Fetched page** summary\n\n'
      + '<img src="x" onerror="window.__tbsh=1"> and <a href="https://example.com/doc">a link</a>';
    const { container } = render(
      <ToolBlock toolName="mcp_fetch|Fetch: https://example.com" content={result} isDarkMode={false} />,
    );
    // Expand if the block came up collapsed.
    const toggle = Array.from(container.querySelectorAll('div,button,span'))
      .find(el => /Fetch/.test(el.textContent || '') && (el as HTMLElement).onclick !== undefined);
    if (toggle && !container.textContent!.includes('summary')) fireEvent.click(toggle);
    await waitFor(() => expect(container.textContent).toContain('summary'), { timeout: 8000 });

    expect(handlerElements(container)).toEqual([]);
    expect(container.innerHTML).not.toContain('window.__tbsh');
    const link = container.querySelector('a[href="https://example.com/doc"]');
    expect(link).not.toBeNull();
    expect(link!.textContent).toBe('a link');
  });
});

describe('diff line containing the Prism marker (DiffLine)', () => {
  beforeEach(() => { (window as any).enableCodeApply = 'true'; });

  it('is highlighted as text, not inserted as HTML', async () => {
    // A .py path, as in toolDiffPreview.test.tsx: that is the routing that
    // reaches DiffViewWrapper -> DiffLine for a file_write tool block.
    const PATCH = [
      'diff --git a/app/x.py b/app/x.py',
      '--- a/app/x.py',
      '+++ b/app/x.py',
      '@@ -1,1 +1,1 @@',
      '-old_marker = 1',
      // (A line that also reads `window.__…` is routed to the plain-text
      // view, not DiffLine, so the handler body here is a bare `z`.)
      '+s = \'<span class="token x"></span><img src="x" onerror="z">\'',
    ].join('\n');
    const { container } = render(
      <ToolBlock toolName="mcp_file_write|file write: app/x.py" content={PATCH} isDarkMode={false} />,
    );
    // The tool block first shows the patch as text, then mounts the diff
    // renderer: wait for the DiffLine rows themselves.
    await waitFor(() => {
      expect(container.querySelectorAll('[data-testid="diff-line"]').length).toBeGreaterThanOrEqual(2);
      expect(container.textContent).toContain('old_marker');
    }, { timeout: 8000 });
    await new Promise(r => setTimeout(r, 300));   // let each row's highlight effect run
    expect(container.textContent).toContain('<span class="token x">');
    expect(handlerElements(container)).toEqual([]);
    expect(container.querySelector('img')).toBeNull();
    // The marker text is shown to the reader, as the source contains it.
    expect(container.textContent).toContain('<img src="x" onerror="z">');
  });
});
