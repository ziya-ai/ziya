"""Make the fonts in dvisvgm SVG output usable by browsers.

dvisvgm's default output embeds each TeX font as an SVG ``<font>`` element and
styles text with ``text.f0 {font-family:cmr10}``.  No current browser
implements SVG fonts, so the ``<text>`` elements were drawn in the default
serif while positioned with Computer Modern metrics, and glyphs dvisvgm maps
to private-use code points (the cmex integral and summation signs, the cmsy
turnstile) were not drawn at all.

``embed_svg_fonts`` rebuilds every embedded SVG font as a WOFF and references
it from an ``@font-face`` rule with a ``data:`` URI, leaving the ``<text>``
elements as they are, so text stays selectable and recolourable.

It also scopes names.  An SVG mounted inline shares the page's stylesheet and
font namespace: two diagrams both define ``text.f0`` and a family ``cmr10``
(each a different glyph subset), and the later diagram's rules restyle the
earlier one.  Class and family names therefore get a per-diagram suffix.

The function never raises; on any failure it returns its input, or as much of
the conversion as succeeded.
"""

from __future__ import annotations

import base64
import hashlib
import html
import io
import logging
import re

logger = logging.getLogger(__name__)

#: Revision of this post-processing.  Part of the renderer's SVG cache key, so
#: changing the output format here retires previously cached SVGs.
SVG_FONT_REV = "wf1"

#: Root-element marker carrying the scope suffix; its presence makes a second
#: pass a no-op.
SCOPE_ATTR = "data-font-scope"

_FONT_RE = re.compile(r"<font\b[^>]*\bid=(['\"])([^'\"]+)\1[^>]*>(.*?)</font>\s*", re.S)
_GLYPH_RE = re.compile(r"<glyph\b[^>]*?/?>")
_FACE_RULE_RE = re.compile(r"@font-face\s*\{[^}]*?font-family\s*:\s*['\"]?([A-Za-z0-9_-]+)")
_STYLE_RE = re.compile(r"(<style\b[^>]*>)(.*?)(</style>)", re.S)


def _attr(tag: str, name: str) -> str | None:
    m = re.search(r"\b%s=(['\"])(.*?)\1" % re.escape(name), tag, re.S)
    return m.group(2) if m else None


def _build_woff(family: str, body: str) -> bytes:
    """Build a WOFF (CFF outlines) from the contents of one SVG <font>."""
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.t2CharStringPen import T2CharStringPen
    from fontTools.svgLib.path import parse_path

    face = re.search(r"<font-face\b[^>]*>", body)
    face_tag = face.group(0) if face else ""
    upm = int(float(_attr(face_tag, "units-per-em") or 1000))
    ascent = int(float(_attr(face_tag, "ascent") or 750))
    descent = abs(int(float(_attr(face_tag, "descent") or 250)))

    order = [".notdef"]
    cmap: dict[int, str] = {}
    charstrings = {".notdef": T2CharStringPen(upm // 2, None).getCharString()}
    metrics = {".notdef": (upm // 2, 0)}
    for tag in _GLYPH_RE.findall(body):
        raw = _attr(tag, "unicode")
        if raw is None:
            continue
        char = html.unescape(raw)
        if len(char) != 1 or ord(char) in cmap:
            continue                    # ligature strings have no cmap entry
        advance = int(round(float(_attr(tag, "horiz-adv-x") or 0)))
        name = "u%04X" % ord(char)
        pen = T2CharStringPen(advance, None)
        path = _attr(tag, "d")
        if path:
            parse_path(path, pen)
        order.append(name)
        cmap[ord(char)] = name
        charstrings[name] = pen.getCharString()
        metrics[name] = (advance, 0)
    if not cmap:
        raise ValueError("font %s has no usable glyphs" % family)

    fb = FontBuilder(upm, isTTF=False)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap(cmap)
    fb.setupCFF(family, {"FullName": family}, charstrings, {})
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=ascent, descent=-descent)
    fb.setupNameTable({"familyName": family, "styleName": "Regular"})
    fb.setupOS2(sTypoAscender=ascent, sTypoDescender=-descent,
                usWinAscent=ascent, usWinDescent=descent)
    fb.setupPost()
    # Fixed timestamps: identical input must give identical bytes.
    fb.font["head"].created = fb.font["head"].modified = 0
    fb.font.recalcTimestamp = False
    fb.font.flavor = "woff"
    buf = io.BytesIO()
    fb.font.save(buf)
    return buf.getvalue()


def _convert_fonts(svg: str) -> str:
    """Replace each SVG <font> that converts cleanly with an @font-face rule."""
    rules: list[str] = []

    def replace(match: re.Match) -> str:
        family = match.group(2)
        try:
            woff = _build_woff(family, match.group(3))
        except Exception as exc:        # leave this font as dvisvgm wrote it
            logger.debug("SVG font %s not converted: %s", family, exc)
            return match.group(0)
        rules.append(
            "@font-face{font-family:%s;src:url(data:application/x-font-woff;base64,%s)"
            " format('woff');}" % (family, base64.b64encode(woff).decode("ascii")))
        return ""

    out = _FONT_RE.sub(replace, svg)
    if not rules:
        return svg
    out = re.sub(r"<defs>\s*</defs>\s*", "", out)
    block = "\n".join(rules) + "\n"
    style = _STYLE_RE.search(out)
    if style:
        body = style.group(2)
        cdata = body.find("<![CDATA[")
        at = style.start(2) + (cdata + len("<![CDATA[") if cdata >= 0 else 0)
        return out[:at] + ("\n" if cdata >= 0 else "") + block + out[at:]
    root = re.search(r"<svg\b[^>]*>", out)
    if not root:
        return svg
    return (out[:root.end()] + "\n<style type='text/css'>\n<![CDATA[\n" + block
            + "]]>\n</style>" + out[root.end():])


def _scope_names(svg: str, tag: str) -> str:
    """Suffix dvisvgm's fN classes, and every @font-face family, with tag."""
    families = set(_FACE_RULE_RE.findall(svg))

    def scope_style(match: re.Match) -> str:
        css = re.sub(r"\.f(\d+)(?=[\s{,])", r".f\1-%s" % tag, match.group(2))
        if families:
            names = "|".join(sorted(map(re.escape, families), key=len, reverse=True))
            css = re.sub(r"(font-family\s*:\s*['\"]?)(%s)(?![A-Za-z0-9_-])" % names,
                         r"\1\2-%s" % tag, css)
        return match.group(1) + css + match.group(3)

    out = _STYLE_RE.sub(scope_style, svg)
    out = re.sub(r"\bclass=(['\"])f(\d+)\1", r"class=\1f\2-%s\1" % tag, out)
    return re.sub(r"<svg\b", "<svg %s='%s'" % (SCOPE_ATTR, tag), out, count=1)


def embed_svg_fonts(svg: str) -> str:
    """Return svg with browser-usable fonts and per-diagram class/family names."""
    try:
        root = re.search(r"<svg\b[^>]*>", svg)
        if not root or SCOPE_ATTR in root.group(0):
            return svg
        tag = hashlib.sha1(svg.encode("utf-8")).hexdigest()[:8]
        converted = svg
        if "<font" in svg:
            try:
                converted = _convert_fonts(svg)
            except ImportError as exc:
                logger.warning("fontTools unavailable; LaTeX SVG text will use a "
                               "fallback font: %s", exc)
        return _scope_names(converted, tag)
    except Exception as exc:
        logger.warning("LaTeX SVG font embedding failed; serving dvisvgm output "
                       "unchanged: %s", exc)
        return svg
