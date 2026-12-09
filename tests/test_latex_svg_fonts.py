"""Font embedding for server-rendered LaTeX SVG (app.utils.latex_svg_fonts).

dvisvgm embeds SVG <font> elements, which browsers do not draw.  The helper
re-embeds them as WOFF @font-face rules and scopes class/family names per
diagram.  The last tests assert the seam: LatexRenderer.render must return the
processed SVG, and its cache key must not collide with pre-change entries.
"""

import base64
import io
import re

import pytest

from app.services.latex_renderer import LatexRenderer
from app.utils.latex_svg_fonts import SCOPE_ATTR, SVG_FONT_REV, embed_svg_fonts

fontTools = pytest.importorskip("fontTools")
from fontTools.ttLib import TTFont  # noqa: E402

# Shape of real dvisvgm 3.6 output (chemfig H3C): two fonts, class-styled text.
GLYPH_C = ("M56 342C56 135 218-22 404-22C567-22 665 117 665 233C665 243 665 250 652 250"
           "C641 250 641 244 640 234C632 91 525 9 416 9C355 9 159 43 159 341"
           "C159 640 354 674 415 674C524 674 613 583 633 437Z")


def dvisvgm_svg(text_x="-54.2", extra_glyph=""):
    return f"""<?xml version='1.0' encoding='UTF-8'?>
<svg version='1.1' xmlns='http://www.w3.org/2000/svg' width='96.2pt' height='8.3pt' viewBox='-66 -66 96.2 8.3'>
<defs>
<font id='cmr10' horiz-adv-x='0'>
<font-face font-family='cmr10' units-per-em='1000' ascent='750' descent='250'/>
<glyph unicode='C' horiz-adv-x='722' vert-adv-y='722' glyph-name='C' d='{GLYPH_C}'/>
{extra_glyph}</font>
<font id='cmex10' horiz-adv-x='0'>
<font-face font-family='cmex10' units-per-em='1000' ascent='772' descent='2960'/>
<glyph unicode='&#xe033;' horiz-adv-x='472' vert-adv-y='472' glyph-name='integraltext' d='M100 0L200 700L300 0Z'/>
</font>
</defs>
<style type='text/css'>
<![CDATA[text.f0 {{font-family:cmr10;font-size:9.96264px}}
text.f1 {{font-family:cmex10;font-size:9.96264px}}
]]>
</style>
<g id='page1'>
<text class='f0' x='{text_x}' y='-57.7'>C</text>
<text class='f1' x='-40' y='-57.7'>&#xe033;</text>
<path d='M0 0H10' fill='none'/>
</g>
</svg>"""


def faces(svg):
    """{family: TTFont} for every embedded @font-face rule."""
    found = re.findall(
        r"@font-face\{font-family:([\w-]+);src:url\(data:application/x-font-woff;base64,([^)]+)\)", svg)
    return {name: TTFont(io.BytesIO(base64.b64decode(data))) for name, data in found}


def scope(svg):
    return re.search(rf"{SCOPE_ATTR}='([0-9a-f]+)'", svg).group(1)


def test_svg_fonts_become_woff_font_faces_with_the_same_glyphs_and_metrics():
    out = embed_svg_fonts(dvisvgm_svg())
    assert "<font" not in out and "<glyph" not in out
    tag = scope(out)
    embedded = faces(out)
    assert set(embedded) == {f"cmr10-{tag}", f"cmex10-{tag}"}
    cmr = embedded[f"cmr10-{tag}"]
    assert cmr.flavor == "woff"
    glyph = cmr.getBestCmap()[ord("C")]
    assert cmr["hmtx"][glyph][0] == 722
    assert cmr["head"].unitsPerEm == 1000
    # The private-use integral is the glyph a fallback font cannot supply.
    cmex = embedded[f"cmex10-{tag}"]
    assert 0xE033 in cmex.getBestCmap()
    assert cmex["hhea"].descent == -2960


def test_text_elements_survive_and_reference_the_scoped_rules():
    src = dvisvgm_svg()
    out = embed_svg_fonts(src)
    tag = scope(out)
    assert out.count("<text") == src.count("<text") == 2
    assert f"<text class='f0-{tag}' x='-54.2' y='-57.7'>C</text>" in out
    assert f"text.f0-{tag} {{font-family:cmr10-{tag};font-size:9.96264px}}" in out
    assert f"text.f1-{tag} {{font-family:cmex10-{tag};" in out
    assert "class='f0'" not in out and "text.f0 " not in out
    assert "<path d='M0 0H10' fill='none'/>" in out      # geometry untouched


def test_two_diagrams_get_different_scopes_and_one_diagram_is_stable():
    a = embed_svg_fonts(dvisvgm_svg(text_x="-54.2"))
    b = embed_svg_fonts(dvisvgm_svg(text_x="-10.0"))
    assert scope(a) != scope(b)
    assert a == embed_svg_fonts(dvisvgm_svg(text_x="-54.2"))   # deterministic bytes
    assert embed_svg_fonts(a) == a                               # second pass is a no-op


def test_a_font_that_cannot_be_converted_is_left_in_place():
    bad = dvisvgm_svg().replace("d='M100 0L200 700L300 0Z'", "d='M100 Q'")
    out = embed_svg_fonts(bad)
    tag = scope(out)
    assert "<font id='cmex10'" in out               # kept as dvisvgm wrote it
    assert f"cmr10-{tag}" in faces(out)             # the good font still converts
    assert f"text.f1-{tag} {{font-family:cmex10;" in out   # unconverted family not renamed


def test_svg_without_fonts_or_not_svg_is_returned_usable():
    plain = "<svg xmlns='http://www.w3.org/2000/svg'><path d='M0 0H1'/></svg>"
    out = embed_svg_fonts(plain)
    assert "<path d='M0 0H1'/>" in out and "@font-face" not in out
    assert embed_svg_fonts("not svg") == "not svg"


# -- seam: the renderer serves the processed SVG ---------------------------

_cap = LatexRenderer().probe()
needs_svg = pytest.mark.skipif(
    not (_cap.has_latex and _cap.has_dvisvgm), reason="dvisvgm not installed")


@needs_svg
def test_renderer_serves_svg_with_embedded_fonts(tmp_path):
    renderer = LatexRenderer(cache_dir=tmp_path / "cache")
    body = r"\node at (0,0) {$\int_0^\infty e^{-x}\,dx - \alpha$ text};"
    result = renderer.render("tikz", body, fmt="svg")
    assert result.ok, result.error
    svg = result.content.decode("utf-8")
    assert "<text" in svg, "text must stay selectable"
    assert "<font" not in svg, "SVG fonts are not drawn by browsers"
    tag = scope(svg)
    embedded = faces(svg)
    assert any(name.startswith("cmex10-") for name in embedded), embedded.keys()
    used = set(re.findall(r"font-family:([\w-]+);font-size", svg))
    assert used and used <= set(embedded), "every text class needs an embedded face"
    assert all(name.endswith(tag) for name in used)
    # Served from cache, it is the same processed document.
    again = renderer.render("tikz", body, fmt="svg")
    assert again.cached and again.content == result.content


def test_svg_cache_key_carries_the_font_revision():
    key = LatexRenderer._cache_key("doc", "svg")
    assert SVG_FONT_REV in key.split(".")
    import hashlib
    legacy = hashlib.sha256(b"doc").hexdigest() + ".svg"
    assert key != legacy, "SVGs cached before font embedding must not be served"
    assert SVG_FONT_REV not in LatexRenderer._cache_key("doc", "png")
