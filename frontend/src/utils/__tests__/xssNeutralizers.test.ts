/**
 * @jest-environment jsdom
 *
 * Neutralisers behind the audit-#1 sink fixes (domSanitize.ts,
 * vegaRecovery.restrictEmbedUsermeta).  Each "removed" assertion is paired
 * with a positive one showing the legitimate content survives, so a helper
 * that returned '' or dropped everything would fail.
 */
import {
    isScriptUrl, safeLinkHref, stripSvgActiveContent, neutralizeSvgElement,
    sanitizeDiagramLabelHtml,
} from '../domSanitize';
import { restrictEmbedUsermeta } from '../../plugins/d3/vegaRecovery';

describe('isScriptUrl / safeLinkHref', () => {
    it.each([
        'javascript:alert(1)',
        'JavaScript:alert(1)',
        ' java\tscript:alert(1)',
        'java\nscript:x',
        'vbscript:msgbox(1)',
        'data:text/html,<p>x</p>',
    ])('refuses %j', (href) => {
        expect(isScriptUrl(href)).toBe(true);
        expect(safeLinkHref(href)).toBeUndefined();
    });

    it.each([
        'https://example.com/a?b=c',
        'http://localhost:6969/',
        'mailto:a@b.c',
        'ziya://chat/abc',
        'file:///tmp/x.txt',
        'docs/readme.md',
        '#claim-3',
        'data:image/png;base64,iVBORw0KGgo=',
    ])('keeps %j unchanged', (href) => {
        expect(isScriptUrl(href)).toBe(false);
        expect(safeLinkHref(href)).toBe(href);
    });

    it('non-strings give no href', () => {
        expect(safeLinkHref(undefined)).toBeUndefined();
        expect(safeLinkHref(42 as any)).toBeUndefined();
    });
});

describe('stripSvgActiveContent', () => {
    const SVG = [
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" onload="window.__x=1">',
        '<style>@font-face{font-family:cmr;src:url(data:font/woff2;base64,AA==)}</style>',
        '<defs><path id="g0-1" d="M0 0L1 1"/></defs>',
        '<use xlink:href="#g0-1" x="3"/>',
        '<script>window.__x=2</script>',
        '<a href="javascript:window.__x=3"><text>bad link</text></a>',
        '<a href="https://example.com"><text>good link</text></a>',
        '<image href="data:image/png;base64,AA==" width="1" height="1"/>',
        '<rect width="5" height="5" onclick="window.__x=4"/>',
        '<set attributeName="href" to="javascript:window.__x=5"/>',
        '<foreignObject><div>fo</div></foreignObject>',
        '<text>label kept</text>',
        '</svg>',
    ].join('');

    const parse = (s: string) => {
        const host = document.createElement('div');
        host.innerHTML = s;
        return host;
    };

    it('removes handlers, scripts, script URLs, href animations and foreignObject', () => {
        const out = parse(stripSvgActiveContent(SVG));
        const all = Array.from(out.querySelectorAll('*'));
        expect(all.some(el => Array.from(el.attributes).some(a => a.name.startsWith('on')))).toBe(false);
        expect(out.querySelector('script')).toBeNull();
        expect(out.querySelector('set')).toBeNull();
        expect(out.querySelector('foreignObject, foreignobject')).toBeNull();
        expect(out.innerHTML).not.toMatch(/javascript:/i);
    });

    it('keeps geometry, <use> references, fonts, images and safe links', () => {
        const out = parse(stripSvgActiveContent(SVG));
        expect(out.querySelector('svg')).not.toBeNull();
        expect(out.querySelector('path#g0-1')).not.toBeNull();
        expect(out.querySelector('use')!.getAttribute('xlink:href')).toBe('#g0-1');
        expect(out.querySelector('style')!.textContent).toContain('@font-face');
        expect(out.querySelector('image')!.getAttribute('href')).toMatch(/^data:image\/png/);
        const links = Array.from(out.querySelectorAll('a'));
        expect(links.map(a => a.getAttribute('href'))).toEqual([null, 'https://example.com']);
        expect(out.textContent).toContain('label kept');
        expect(out.textContent).toContain('bad link');
        expect(out.querySelector('rect')!.getAttribute('width')).toBe('5');
    });

    it('drops a top-level script and handles empty input', () => {
        expect(stripSvgActiveContent('<script>x</script><svg><text>t</text></svg>')).not.toContain('<script');
        expect(stripSvgActiveContent('')).toBe('');
    });
});

describe('neutralizeSvgElement (graphviz anchors)', () => {
    it('drops a javascript: href on an SVG anchor in place and keeps an http one', () => {
        const host = document.createElement('div');
        host.innerHTML = '<svg><a href="javascript:x()"><text>n1</text></a>'
            + '<a xlink:href="https://example.com/n2"><text>n2</text></a></svg>';
        const svg = host.querySelector('svg')!;
        neutralizeSvgElement(svg);
        const as = Array.from(svg.querySelectorAll('a'));
        expect(as[0].getAttribute('href')).toBeNull();
        expect(as[1].getAttribute('xlink:href')).toBe('https://example.com/n2');
        expect(svg.textContent).toBe('n1n2');
    });
});

describe('sanitizeDiagramLabelHtml (draw.io labels)', () => {
    it('keeps the formatting HTML draw.io writes', () => {
        const label = '<b>Gateway</b><br><font color="#ff0000">edge</font><div style="font-size:9px">sub</div>';
        const out = sanitizeDiagramLabelHtml(label);
        const host = document.createElement('div');
        host.innerHTML = out;
        expect(host.querySelector('b')!.textContent).toBe('Gateway');
        expect(host.querySelector('br')).not.toBeNull();
        expect(host.querySelector('font')!.getAttribute('color')).toBe('#ff0000');
        expect(host.querySelector('div')!.getAttribute('style')).toContain('font-size');
    });

    it('removes handlers and script URLs', () => {
        const out = sanitizeDiagramLabelHtml(
            'Node<img src="x" onerror="window.__x=1"><a href="javascript:window.__x=2">go</a>');
        expect(out).not.toMatch(/onerror|javascript:/i);
        expect(out).toContain('Node');
        expect(out).toContain('go');
    });

    it('returns a label with no markup unchanged, entities included', () => {
        expect(sanitizeDiagramLabelHtml('A &amp; B')).toBe('A &amp; B');
        expect(sanitizeDiagramLabelHtml('plain')).toBe('plain');
    });
});

describe('restrictEmbedUsermeta (vega-embed option override)', () => {
    it('keeps only a theme from usermeta.embedOptions and does not mutate the input', () => {
        const spec = {
            mark: 'bar',
            usermeta: { note: 'kept', embedOptions: { theme: 'dark', actions: true, sourceHeader: '<b>x</b>' } },
        };
        const out: any = restrictEmbedUsermeta(spec);
        expect(out.usermeta.embedOptions).toEqual({ theme: 'dark' });
        expect(out.usermeta.note).toBe('kept');
        expect(out.mark).toBe('bar');
        expect(spec.usermeta.embedOptions.actions).toBe(true);
    });

    it('drops embedOptions entirely when it sets no theme', () => {
        const out: any = restrictEmbedUsermeta({ usermeta: { embedOptions: { actions: true } } });
        expect('embedOptions' in out.usermeta).toBe(false);
    });

    it('returns a spec without embedOptions as the same object', () => {
        const spec = { mark: 'line', usermeta: { a: 1 } };
        expect(restrictEmbedUsermeta(spec)).toBe(spec);
        const bare = { mark: 'point' };
        expect(restrictEmbedUsermeta(bare)).toBe(bare);
    });
});
