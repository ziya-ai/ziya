/**
 * Viewer for a show_document block whose caption says kind="pdf" or
 * kind="html" (app/utils/show_document.py): the file is shown as the document
 * it is, in a frame, instead of as text.
 *
 * PDF: the frame loads GET /api/v1/drag/pdf, the one response the server sends
 * framable (app/middleware/security_headers.py).  A blob: URL cannot be used:
 * the page's CSP has no frame-src for blob:, and a blob document inherits
 * object-src 'none', which stops Chromium's PDF viewer.
 *
 * HTML: the file's text goes into a sandboxed srcdoc frame (opaque origin).
 * The frame allows scripts only so that ONE script of ours can run: a
 * `#fragment` link in a srcdoc document resolves against the parent's URL and
 * would load the app into the frame, so that script scrolls instead.  A
 * <meta> CSP placed first in <head> admits only that script's nonce, so the
 * file's own scripts, event handlers and network requests do not run.  The
 * nonce is made after the file is read; the file cannot name it.
 */
import type { CaptionFields } from './documentDownload';

export type ViewerKind = 'pdf' | 'html';

export const PDF_VIEW_PATH = '/api/v1/drag/pdf';

/** No allow-same-origin: the page keeps an opaque origin. */
export const HTML_VIEWER_SANDBOX = 'allow-scripts allow-popups allow-popups-to-escape-sandbox';

/** The viewer a caption asks for, or null for a text block. */
export function viewerKind(fields: CaptionFields): ViewerKind | null {
    if (!fields.path) return null;
    return fields.kind === 'pdf' || fields.kind === 'html' ? fields.kind : null;
}

/** An <iframe> cannot send X-Project-Root, so the root travels in the URL. */
export function pdfViewUrl(path: string, projectRoot?: string | null): string {
    const q = new URLSearchParams({ path });
    if (projectRoot) q.set('root', projectRoot);
    return `${PDF_VIEW_PATH}?${q.toString()}`;
}

export function viewerNonce(): string {
    const b = new Uint8Array(16);
    const c = (globalThis as any).crypto;
    if (c && c.getRandomValues) c.getRandomValues(b);
    else for (let i = 0; i < b.length; i++) b[i] = Math.floor(Math.random() * 256);
    return Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
}

export function viewerCsp(nonce: string): string {
    return `default-src 'none'; script-src 'nonce-${nonce}'; style-src 'unsafe-inline'; `
        + 'img-src data: https:; font-src data:; media-src data:';
}

/** Scrolls to the target of a #fragment link instead of navigating. */
const FRAGMENT_SCRIPT = `document.addEventListener('click', function (e) {
  var a = e.target && e.target.closest ? e.target.closest('a[href^="#"]') : null;
  if (!a) return;
  e.preventDefault();
  var id = a.getAttribute('href').slice(1);
  try { id = decodeURIComponent(id); } catch (err) {}
  var t = id ? (document.getElementById(id) || document.getElementsByName(id)[0]) : document.documentElement;
  if (t) t.scrollIntoView();
}, true);`;

const OPENS_ELSEWHERE = /^(https?:|mailto:)/i;
const HAS_SCHEME = /^[a-z][a-z0-9+.-]*:/i;

/**
 * The srcdoc for an HTML file.  Links that leave the page open in a new tab
 * (inside the frame they would be refused by the app's CSP and leave it
 * blank); links to other files cannot resolve from a srcdoc document and are
 * made inert, with the address kept as a tooltip.
 */
export function buildViewerSrcDoc(html: string, nonce: string): string {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    doc.querySelectorAll('script, base').forEach(el => el.remove());
    doc.querySelectorAll('meta[http-equiv]').forEach(el => {
        if ((el.getAttribute('http-equiv') || '').trim().toLowerCase() === 'refresh') el.remove();
    });
    doc.querySelectorAll('a[href], area[href]').forEach(a => {
        const href = (a.getAttribute('href') || '').trim();
        if (href.startsWith('#')) return;
        if (OPENS_ELSEWHERE.test(href)) {
            a.setAttribute('target', '_blank');
            a.setAttribute('rel', 'noopener noreferrer');
            return;
        }
        a.removeAttribute('href');
        // A path to another file is worth showing; a javascript: or data: URL is not.
        if (href && !HAS_SCHEME.test(href) && !a.getAttribute('title')) {
            a.setAttribute('title', `${href} (not reachable from this viewer)`);
        }
    });
    const script = doc.createElement('script');
    script.setAttribute('nonce', nonce);
    script.textContent = FRAGMENT_SCRIPT;
    const meta = doc.createElement('meta');
    meta.setAttribute('http-equiv', 'Content-Security-Policy');
    meta.setAttribute('content', viewerCsp(nonce));
    doc.head.insertBefore(script, doc.head.firstChild);
    doc.head.insertBefore(meta, doc.head.firstChild);
    return '<!DOCTYPE html>\n' + doc.documentElement.outerHTML;
}
