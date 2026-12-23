/**
 * @jest-environment jsdom
 *
 * Seam: a show_document block whose caption says kind="pdf" or kind="html"
 * (app/utils/show_document.py) is mounted by ToolBlock as a viewer frame,
 * not as text.
 *
 *  - PDF: an <iframe> on GET /api/v1/drag/pdf (the one framable response),
 *    with the project root in the URL because a frame sends no header, and
 *    no sandbox (Chromium does not start its PDF viewer in one).
 *  - HTML: the file is fetched (GET /api/v1/drag/file) into a sandboxed
 *    srcdoc frame without allow-same-origin.  The srcdoc opens with a CSP
 *    that admits one nonce; the file's scripts are gone and none of what is
 *    left carries that nonce.
 *  - A caption without kind (markdown, or HTML shown as source) still mounts
 *    the text block: the positive control for the dispatch.
 *
 * DIRECTION: against the unpatched ToolBlock there is no frame at all; the
 * PDF block is one line of text and the HTML block is a code listing.
 * What the frames do in a browser (the PDF viewer starting, hostile scripts
 * not running, #fragment links scrolling) is not observable in jsdom; it was
 * measured in Chromium and is recorded in the changelog entry.
 *
 * Mocks mirror showDocumentDownload.test.tsx (MarkdownRenderer's context needs).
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
jest.mock('uuid', () => ({ v4: () => 'sdv-uuid' }));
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
  useProjectOptional: () => ({ currentProject: { id: 'p', name: 'p', path: '/p' } }),
}));
jest.mock('../../context/FolderContext', () => ({
  useFolderContext: () => ({ checkedKeys: [], addFilesToContext: async () => [] }),
}));
jest.mock('../../hooks/useSendPayload', () => ({
  useSendPayload: () => ({ send: async () => '' }),
}));

import React from 'react';
import { render, fireEvent, waitFor } from '@testing-library/react';
import { TextEncoder as NodeTextEncoder, TextDecoder as NodeTextDecoder } from 'util';
import { createHash, webcrypto } from 'crypto';
import {
  HTML_VIEWER_SANDBOX, buildViewerSrcDoc, pdfViewUrl, viewerCsp, viewerKind,
} from '../../utils/documentViewer';

if (!(global as any).TextEncoder) (global as any).TextEncoder = NodeTextEncoder;
if (!(global as any).TextDecoder) (global as any).TextDecoder = NodeTextDecoder;
if (!(globalThis as any).crypto?.subtle) {
  Object.defineProperty(globalThis, 'crypto', { value: webcrypto, configurable: true });
}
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

const sha = (s: string) => createHash('sha256').update(Buffer.from(s, 'utf8')).digest('hex');
const doc = (fields: string, body: string) => `<!-- ziya:show_document ${fields} -->\n${body}`;

const PAGE = [
  '<!doctype html><html><head><title>Q3</title><base href="http://evil.example/">',
  '<meta http-equiv="Refresh" content="0;url=http://evil.example/">',
  '<script>window.parent.postMessage("HOSTILE","*")</script><style>h1{color:green}</style></head>',
  '<body><h1 id="top">Quarterly report</h1>',
  '<script nonce="guess">HOSTILE_BODY()</script>',
  '<a id="toc" href="#sec">Contents</a>',
  '<a id="ext" href="https://example.com/x">Source</a>',
  '<a id="rel" href="appendix.html">Appendix</a>',
  '<a id="js" href="javascript:HOSTILE_URL()">x</a>',
  '<h2 id="sec">Section</h2></body></html>',
].join('\n');

function serveFile(text: string | null) {
  const fetchMock = jest.fn(async (_url: string, _init?: RequestInit) => {
    if (text === null) {
      return { ok: false, status: 404, headers: { get: () => null },
        json: async () => ({ detail: 'not a file: docs/report.html' }) };
    }
    const bytes = new NodeTextEncoder().encode(text);
    return {
      ok: true, status: 200,
      headers: { get: (k: string) => (k.toLowerCase() === 'content-type' ? 'text/html' : null) },
      arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
    };
  });
  (global as any).fetch = fetchMock;
  return fetchMock;
}

const parse = (srcDoc: string) => new DOMParser().parseFromString(srcDoc, 'text/html');

beforeEach(() => { (window as any).__ZIYA_CURRENT_PROJECT_PATH__ = '/home/u/my proj'; });
afterEach(() => { delete (window as any).__ZIYA_CURRENT_PROJECT_PATH__; });

describe('pure helpers', () => {
  it('viewerKind needs both a viewer kind and a path', () => {
    expect(viewerKind({ kind: 'pdf', path: 'a.pdf' })).toBe('pdf');
    expect(viewerKind({ kind: 'html', path: 'a.html' })).toBe('html');
    expect(viewerKind({ kind: 'pdf' })).toBeNull();
    expect(viewerKind({ path: 'a.md', lines: '1-3' })).toBeNull();
    expect(viewerKind({ kind: 'image', path: 'a.png' })).toBeNull();
  });

  it('pdfViewUrl carries the path and the project root', () => {
    const u = new URL(pdfViewUrl('docs/My Spec.pdf', '/home/u/my proj'), 'http://x');
    expect(u.pathname).toBe('/api/v1/drag/pdf');
    expect(u.searchParams.get('path')).toBe('docs/My Spec.pdf');
    expect(u.searchParams.get('root')).toBe('/home/u/my proj');
    expect(new URL(pdfViewUrl('a.pdf', null), 'http://x').searchParams.has('root')).toBe(false);
  });

  it('the sandbox never grants the page the app origin', () => {
    expect(HTML_VIEWER_SANDBOX.split(' ')).not.toContain('allow-same-origin');
    expect(HTML_VIEWER_SANDBOX.split(' ')).not.toContain('allow-top-navigation');
  });

  it('buildViewerSrcDoc: CSP first, only our script, links made safe', () => {
    const out = buildViewerSrcDoc(PAGE, 'NONCE123');
    const d = parse(out);
    // The policy is the first thing in <head>, ahead of anything of the file's.
    const first = d.head.firstElementChild as HTMLElement;
    expect(first.tagName).toBe('META');
    expect(first.getAttribute('http-equiv')).toBe('Content-Security-Policy');
    expect(first.getAttribute('content')).toBe(viewerCsp('NONCE123'));
    expect(viewerCsp('NONCE123')).toContain("default-src 'none'");
    expect(viewerCsp('NONCE123')).not.toContain('unsafe-inline\'; script');
    // Exactly one script survives: ours, with the nonce.
    const scripts = Array.from(d.querySelectorAll('script'));
    expect(scripts).toHaveLength(1);
    expect(scripts[0].getAttribute('nonce')).toBe('NONCE123');
    expect(out).not.toContain('HOSTILE');
    expect(d.querySelector('base')).toBeNull();
    expect(d.querySelectorAll('meta[http-equiv]')).toHaveLength(1);
    // Positive: the page itself is intact.
    expect(d.querySelector('h1')!.textContent).toBe('Quarterly report');
    expect(d.querySelector('style')!.textContent).toContain('color:green');
    expect(d.title).toBe('Q3');
    // Links.
    expect(d.getElementById('toc')!.getAttribute('href')).toBe('#sec');
    const ext = d.getElementById('ext')!;
    expect(ext.getAttribute('href')).toBe('https://example.com/x');
    expect(ext.getAttribute('target')).toBe('_blank');
    expect(ext.getAttribute('rel')).toContain('noopener');
    const rel = d.getElementById('rel')!;
    expect(rel.hasAttribute('href')).toBe(false);
    expect(rel.getAttribute('title')).toContain('appendix.html');
    expect(rel.textContent).toBe('Appendix');
    expect(d.getElementById('js')!.hasAttribute('href')).toBe(false);
  });
});

describe('show_document block: PDF viewer', () => {
  it('mounts an unsandboxed frame on the PDF route, with the root in the URL', () => {
    const fetchMock = serveFile('unused');
    const { getByTestId, queryByText } = render(
      <ToolBlock toolName="show_document|Show Document"
        content={doc('path="docs/spec.pdf" bytes="20480" kind="pdf" pages="12"',
          '📄 **docs/spec.pdf** — PDF, 12 pages.')}
        isDarkMode={false} />,
    );
    const block = getByTestId('show-document');
    expect(block.getAttribute('data-viewer')).toBe('pdf');
    const frame = getByTestId('document-viewer-frame-inline') as HTMLIFrameElement;
    expect(frame.tagName).toBe('IFRAME');
    const u = new URL(frame.getAttribute('src')!, 'http://x');
    expect(u.pathname).toBe('/api/v1/drag/pdf');
    expect(u.searchParams.get('path')).toBe('docs/spec.pdf');
    expect(u.searchParams.get('root')).toBe('/home/u/my proj');
    expect(frame.hasAttribute('sandbox')).toBe(false);
    expect(block.textContent).toContain('docs/spec.pdf');
    expect(block.textContent).toContain('12 pages');
    // The fallback line is not what the user is shown, and nothing is fetched by script.
    expect(queryByText(/PDF, 12 pages\./)).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
    const tab = getByTestId('document-viewer-newtab');
    expect(tab.getAttribute('href')).toBe(frame.getAttribute('src'));
    expect(tab.getAttribute('target')).toBe('_blank');
  });

  it('a PDF block saved before the viewer existed gets one too', () => {
    const { getByTestId } = render(
      <ToolBlock toolName="mcp_show_document|🔐 document: a.pdf|markdown"
        content={doc('path="a.pdf" bytes="9" kind="pdf"',
          '📄 **a.pdf** — PDF. PDFs are not rendered inline; open the file, or ask for specific pages.')}
        isDarkMode={false} />,
    );
    expect(getByTestId('document-viewer-frame-inline').getAttribute('src')).toContain('/api/v1/drag/pdf?');
  });

  it('the pop-out shows the same document in a second frame', async () => {
    const { getByTestId, getByLabelText } = render(
      <ToolBlock toolName="show_document|Show Document"
        content={doc('path="docs/spec.pdf" bytes="20480" kind="pdf"', 'x')} isDarkMode={false} />,
    );
    fireEvent.click(getByLabelText('Open in a larger viewer'));
    await waitFor(() => expect(document.querySelector('[data-testid="document-viewer-frame-popout"]')).not.toBeNull());
    expect(document.querySelector('[data-testid="document-viewer-frame-popout"]')!.getAttribute('src'))
      .toBe(getByTestId('document-viewer-frame-inline').getAttribute('src'));
  });
});

describe('show_document block: HTML viewer', () => {
  const caption = (fileSha: string) =>
    `path="docs/report.html" bytes="${PAGE.length}" sha256="${fileSha}" kind="html"`;

  it('fetches the file into a sandboxed srcdoc frame', async () => {
    const fetchMock = serveFile(PAGE);
    const { getByTestId, queryByTestId } = render(
      <ToolBlock toolName="show_document|Show Document"
        content={doc(caption(sha(PAGE)), '📄 **docs/report.html** — HTML page.')} isDarkMode={false} />,
    );
    expect(getByTestId('show-document').getAttribute('data-viewer')).toBe('html');
    await waitFor(() => expect(queryByTestId('document-viewer-frame-inline')).not.toBeNull());
    expect(fetchMock.mock.calls[0][0]).toBe('/api/v1/drag/file?path=docs%2Freport.html');
    expect((fetchMock.mock.calls[0][1] as any).headers['X-Project-Root']).toBe('/home/u/my proj');
    const frame = getByTestId('document-viewer-frame-inline') as HTMLIFrameElement;
    expect(frame.getAttribute('sandbox')).toBe(HTML_VIEWER_SANDBOX);
    expect(frame.hasAttribute('src')).toBe(false);
    const srcDoc = frame.getAttribute('srcdoc')!;
    const d = parse(srcDoc);
    expect(d.querySelector('h1')!.textContent).toBe('Quarterly report');
    // The policy names a nonce, the one script left carries it, and the file's are gone.
    const csp = d.head.firstElementChild!.getAttribute('content')!;
    const nonce = /script-src 'nonce-([0-9a-f]{32})'/.exec(csp)![1];
    const scripts = Array.from(d.querySelectorAll('script'));
    expect(scripts.map(s => s.getAttribute('nonce'))).toEqual([nonce]);
    expect(srcDoc).not.toContain('HOSTILE');
    expect(queryByTestId('show-document-changed')).toBeNull();
  });

  it('says so when the file changed since it was shown', async () => {
    serveFile(PAGE + '<!-- edited -->');
    const { findByTestId } = render(
      <ToolBlock toolName="show_document|Show Document"
        content={doc(caption(sha(PAGE)), 'x')} isDarkMode={false} />,
    );
    expect((await findByTestId('show-document-changed')).textContent).toContain('changed since it was shown');
  });

  it('a file that can no longer be read is reported, not shown blank', async () => {
    serveFile(null);
    const { findByTestId, queryByTestId } = render(
      <ToolBlock toolName="show_document|Show Document"
        content={doc(caption(sha(PAGE)), 'x')} isDarkMode={false} />,
    );
    expect((await findByTestId('document-viewer-error')).textContent)
      .toContain('not a file: docs/report.html');
    expect(queryByTestId('document-viewer-frame-inline')).toBeNull();
  });
});

describe('show_document block: text blocks are unchanged', () => {
  it('HTML shown as source (no kind) and markdown keep the text block', () => {
    serveFile(PAGE);
    const { getByTestId, queryByTestId } = render(
      <ToolBlock toolName="show_document|Show Document"
        content={doc('path="docs/report.html" lines="1-3" total_lines="9" bytes="40" sha256="ab"',
          '~~~html\n<h1>x</h1>\n~~~')}
        isDarkMode={false} />,
    );
    const block = getByTestId('show-document');
    expect(block.hasAttribute('data-viewer')).toBe(false);
    expect(block.getAttribute('data-showing')).toBe('shown');
    expect(queryByTestId('document-viewer-frame-inline')).toBeNull();
    expect(block.querySelector('iframe')).toBeNull();
  });
});
