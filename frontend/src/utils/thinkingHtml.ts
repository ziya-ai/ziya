import type { MarkedOptions, Token } from 'marked';

/**
 * Raw-HTML neutralisation for reasoning ("thinking") blocks.
 *
 * ThinkingBlock renders reasoning text with `marked.parse` and injects the
 * result via dangerouslySetInnerHTML.  marked passes raw HTML through
 * untouched, which has two consequences when a model reasons in XML/HTML
 * (a DrawIO <mxfile> template, an HTML mockup, ...):
 *
 *  1. Flicker while streaming.  A tag that is still incomplete at the end of
 *     the buffer fails marked's tag rule and is escaped, so it shows as
 *     visible text; the moment its `>` arrives it becomes an unknown DOM
 *     element and the text vanishes, one layout jump per delta.
 *  2. No sanitisation.  `<img onerror=...>` inside reasoning text would
 *     have executed.
 *
 * Applied per token through marked's `walkTokens`, so fenced code and code
 * spans, which marked already escapes, are never double-escaped.  An `html`
 * token whose tags are all in the small inline allowlist is rewritten with
 * bare tags (no attributes); anything else is escaped and renders as the
 * literal markup, identically whether the tag is partial or complete.
 *
 * Only marked's types are imported, so this module loads under the default
 * jest transform, which cannot load the ESM-only package.
 */

/**
 * Inline tags a model plausibly uses on purpose inside prose reasoning.
 * Attributes are dropped on output, so nothing here can carry a handler or
 * a URL.  Container, link and media tags (div, span, p, table, a, img) are
 * left out: in a thinking block they are more likely the subject of the
 * reasoning than formatting of it.
 */
export const THINKING_ALLOWED_TAGS: ReadonlySet<string> = new Set([
    'br', 'b', 'i', 'em', 'strong', 'u', 's', 'del',
    'sub', 'sup', 'code', 'kbd', 'mark', 'small', 'hr',
]);

const TAG_RE = /<(\/?)([a-zA-Z][\w:-]*)\b[^>]*>/g;

export function escapeHtmlText(s: string): string {
    return s
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

/**
 * If every tag in `html` is allowlisted, return it rewritten with bare tags
 * (text between tags escaped).  Return null when any tag is not allowlisted,
 * when the fragment holds a comment, doctype or processing instruction, or
 * when it holds no tag at all.
 */
export function normalizeAllowedThinkingHtml(html: string): string | null {
    if (/<!|<\?/.test(html)) return null;
    TAG_RE.lastIndex = 0;
    let out = '';
    let last = 0;
    let sawTag = false;
    let m: RegExpExecArray | null;
    while ((m = TAG_RE.exec(html)) !== null) {
        sawTag = true;
        const name = m[2].toLowerCase();
        if (!THINKING_ALLOWED_TAGS.has(name)) return null;
        out += escapeHtmlText(html.slice(last, m.index)) + `<${m[1]}${name}>`;
        last = m.index + m[0].length;
    }
    if (!sawTag) return null;
    return out + escapeHtmlText(html.slice(last));
}

/**
 * `walkTokens` callback: rewrite each `html` token in place so the parser's
 * verbatim html renderer emits either allowlisted bare tags or escaped text.
 * A block-level token is wrapped in a paragraph so the escaped text keeps
 * its paragraph spacing.
 */
export function neutralizeThinkingHtmlToken(token: Token): void {
    if (token.type !== 'html') return;
    const tok = token as Token & { text: string; block?: boolean };
    const normalized = normalizeAllowedThinkingHtml(tok.text);
    if (normalized !== null) {
        tok.text = normalized;
        return;
    }
    const escaped = escapeHtmlText(tok.text);
    tok.text = tok.block
        ? `<p>${escaped.trimEnd().replace(/\n/g, '<br>')}</p>\n`
        : escaped;
}

/** Options ThinkingBlock hands to `marked.parse`. */
export const THINKING_MARKED_OPTIONS: MarkedOptions = {
    breaks: true,
    gfm: true,
    walkTokens: neutralizeThinkingHtmlToken,
};
