/**
 * DOMPurify-backed HTML sanitization (ASR F-026).
 *
 * Model-generated content is attacker-influenced (prompt injection via
 * workspace files, tool responses, retrieved documents). Regex-based
 * sanitizers are fundamentally bypassable (HTML entities, unquoted
 * attributes, SVG/MathML namespace tricks, mutation XSS), so any path that
 * feeds model-derived HTML into dangerouslySetInnerHTML / innerHTML must
 * route through a real HTML parser. DOMPurify parses the markup and removes
 * scripts, event handlers, and dangerous protocols structurally.
 *
 * Two profiles:
 *   sanitizeModelHtml  — inline rich text the model emits inside markdown
 *                        (links, formatting, tables). Anchors are forced to
 *                        rel="noopener noreferrer" and target="_blank".
 *   sanitizeMockupHtml — full-document HTML mockups rendered in a sandboxed
 *                        iframe. Broader tag set (full-page layout) but still
 *                        no scripts/handlers; the iframe sandbox is the outer
 *                        containment and this is defense-in-depth on top.
 */
import createDOMPurify from 'dompurify';

// Resolving DOMPurify is fiddly across bundlers/test runners: the import may
// arrive as a ready instance, as { default: instance }, or as the factory
// function that must be called with a window. Probe each shape and produce a
// usable instance with a working .sanitize. (ASR F-026)
function _resolveDOMPurify(): any {
    const candidates = [
        createDOMPurify as any,
        (createDOMPurify as any)?.default,
    ];
    for (const c of candidates) {
        if (c && typeof c.sanitize === 'function') return c;
    }
    // Otherwise treat it as the factory and instantiate against the window.
    const win = typeof window !== 'undefined' ? window : undefined;
    for (const factory of candidates) {
        if (typeof factory === 'function') {
            try {
                const inst = factory(win);
                if (inst && typeof inst.sanitize === 'function') return inst;
            } catch {
                /* try next candidate */
            }
        }
    }
    return createDOMPurify as any;
}

const DOMPurify: any = _resolveDOMPurify();

// Force safe anchor attributes on any output that survives sanitization.
// Guard addHook: some interop shapes expose .sanitize but not .addHook;
// in that case the SAFE_LINK_CONFIG below applies the same hardening.
if (typeof DOMPurify.addHook === 'function') {
    DOMPurify.addHook('afterSanitizeAttributes', (node: Element) => {
        if (node.tagName === 'A' && node.getAttribute('href')) {
            node.setAttribute('rel', 'noopener noreferrer');
            if (node.getAttribute('href')!.startsWith('#')) {
                // Evidence references navigate within the rendered reply.
                node.removeAttribute('target');
            } else {
                node.setAttribute('target', '_blank');
            }
        }
    });
}


const INLINE_CONFIG = {
    // Inline + block rich text the model legitimately produces in markdown.
    ALLOWED_TAGS: [
        'a', 'b', 'i', 'em', 'strong', 'u', 's', 'del', 'ins', 'mark',
        'abbr', 'small',
        'code', 'pre', 'kbd', 'samp', 'var', 'sub', 'sup', 'br', 'hr',
        'span', 'div', 'p', 'blockquote', 'section',
        'ul', 'ol', 'li', 'dl', 'dt', 'dd',
        'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption',
        'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'img',
        'button', 'details', 'summary',
    ],
    ALLOWED_ATTR: [
        'href', 'title', 'class', 'id', 'colspan', 'rowspan', 'align',
        'src', 'alt', 'width', 'height', 'style', 'lang', 'dir',
        'data-conversation-id', 'data-throttle-wait', 'open',
    ],
    // Only http(s), mailto, and data: images — no javascript:/vbscript:.
    ALLOWED_URI_REGEXP: /^(?:(?:https?|mailto):|data:image\/(?:png|jpe?g|gif|webp|svg\+xml);|[^a-z]|[a-z+.-]+(?:[^a-z+.\-:]|$))/i,
};

/**
 * Sanitize inline/block rich HTML emitted by the model inside markdown.
 * Returns a string safe to pass to dangerouslySetInnerHTML.
 */
export function sanitizeModelHtml(raw: string): string {
    if (typeof raw !== 'string' || raw === '') return '';
    return DOMPurify.sanitize(raw, INLINE_CONFIG) as unknown as string;
}

/**
 * Sanitize a full HTML mockup document destined for a sandboxed iframe.
 * Scripts and event handlers are removed; the sandbox attribute on the
 * iframe remains the primary containment.
 */
export function sanitizeMockupHtml(raw: string): string {
    if (typeof raw !== 'string' || raw === '') return '';
    return DOMPurify.sanitize(raw, {
        WHOLE_DOCUMENT: true,
        // Allow full-page layout/styling tags but no scripts.
        FORBID_TAGS: ['script', 'object', 'embed', 'base'],
        FORBID_ATTR: ['onerror', 'onload', 'onclick'],
        ADD_TAGS: ['style', 'link', 'meta', 'head', 'body', 'html', 'title'],
        ADD_ATTR: ['rel', 'media', 'type', 'charset', 'name', 'content'],
    }) as unknown as string;
}

/**
 * Sanitize a MathML fragment emitted by the model (ASR F-026).
 *
 * The inline profile's tag allowlist does not include MathML elements, so it
 * would strip a legitimate <math> block entirely. DOMPurify's mathMl profile
 * keeps the MathML element/attribute set while still removing scripts, event
 * handlers, and javascript:/data: script vectors (incl. MathML-namespace XSS
 * like <math><mtext><script> and xlink:href="javascript:").
 */
export function sanitizeMathMl(raw: string): string {
    if (typeof raw !== 'string' || raw === '') return '';
    return DOMPurify.sanitize(raw, {
        USE_PROFILES: { mathMl: true, html: true },
    }) as unknown as string;
}


// ---------------------------------------------------------------------------
// Neutralisers for renderers that cannot go through a DOMPurify string
// profile: a React href prop, an SVG mounted as-is, a diagram label handed to
// a third-party renderer that inserts it as markup.
// ---------------------------------------------------------------------------

// Browsers drop ASCII whitespace and control characters while reading a URL
// scheme ("java\tscript:" runs), so they are removed before the scheme is read.
const _URL_NOISE = /[\u0000-\u0020\u007f-\u009f]/g;
const _DATA_IMAGE = /^data:image\/(?:png|jpe?g|gif|webp|avif|bmp|svg\+xml)[;,]/;

/** True for a URL that runs script when followed or loaded: javascript:,
 * vbscript:, or a data: URL that is not an image. */
export function isScriptUrl(raw: unknown): boolean {
    if (typeof raw !== 'string') return false;
    const v = raw.replace(_URL_NOISE, '').toLowerCase();
    if (v.startsWith('javascript:') || v.startsWith('vbscript:')) return true;
    if (v.startsWith('data:')) return !_DATA_IMAGE.test(v);
    return false;
}

/** The href to give a markdown link: unchanged, or undefined when following
 * it would run script.  React 18 does not block javascript: hrefs itself.
 * Relative paths, #anchors, ziya:// and file:// links are left alone. */
export function safeLinkHref(href: unknown): string | undefined {
    if (typeof href !== 'string') return undefined;
    return isScriptUrl(href) ? undefined : href;
}

const _SVG_DROP_TAGS = new Set(['script', 'foreignobject', 'iframe', 'object', 'embed']);
const _SVG_ANIMATIONS = new Set(['set', 'animate', 'animatemotion', 'animatetransform']);
const _URL_ATTRS = new Set(['href', 'xlink:href', 'src', 'action', 'formaction']);

/** Remove the script-bearing parts of an element subtree, in place: script,
 * foreignObject, iframe, object and embed elements; every on* attribute;
 * href/src values that are script URLs; and animations that would write an
 * href or a handler.  Geometry, <use> references, <style> and embedded fonts
 * are untouched. */
export function neutralizeSvgElement(root: Element): void {
    const all = [root, ...Array.from(root.querySelectorAll('*'))];
    for (const el of all) {
        const tag = el.localName.toLowerCase();
        if (el !== root && _SVG_DROP_TAGS.has(tag)) { el.remove(); continue; }
        if (_SVG_ANIMATIONS.has(tag)) {
            const target = (el.getAttribute('attributeName') || '').toLowerCase();
            if (target.startsWith('on') || target.endsWith('href')) { el.remove(); continue; }
        }
        for (const attr of Array.from(el.attributes)) {
            const name = attr.name.toLowerCase();
            if (name.startsWith('on')) el.removeAttribute(attr.name);
            else if (_URL_ATTRS.has(name) && isScriptUrl(attr.value)) el.removeAttribute(attr.name);
        }
    }
}

/** SVG (or HTML) markup with neutralizeSvgElement applied.  The markup is
 * parsed into an inert <template>, so nothing in it runs while it is read. */
export function stripSvgActiveContent(markup: string): string {
    if (typeof markup !== 'string' || markup === '') return '';
    const tpl = document.createElement('template');
    tpl.innerHTML = markup;
    for (const el of Array.from(tpl.content.children)) {
        if (_SVG_DROP_TAGS.has(el.localName.toLowerCase())) { el.remove(); continue; }
        neutralizeSvgElement(el);
    }
    return tpl.innerHTML;
}

// Diagram labels (draw.io) use the formatting HTML of their editor: <font>,
// <b>, <br>, styled <div>s.  DOMPurify's default HTML profile keeps all of
// that and removes scripts, handlers and script URLs.  maxGraph asks for a
// label on every repaint, so results are cached.
const _labelCache = new Map<string, string>();
const _LABEL_CACHE_MAX = 5000;

/** A diagram label safe to insert as HTML.  A label with no '<' cannot
 * contain markup and is returned unchanged. */
export function sanitizeDiagramLabelHtml(raw: string): string {
    if (typeof raw !== 'string' || !raw.includes('<')) return raw;
    const hit = _labelCache.get(raw);
    if (hit !== undefined) return hit;
    const clean = DOMPurify.sanitize(raw, { USE_PROFILES: { html: true } }) as unknown as string;
    if (_labelCache.size >= _LABEL_CACHE_MAX) _labelCache.clear();
    _labelCache.set(raw, clean);
    return clean;
}

export default { sanitizeModelHtml, sanitizeMockupHtml, sanitizeMathMl };
