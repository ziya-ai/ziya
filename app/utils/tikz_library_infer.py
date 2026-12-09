"""Infer the TikZ libraries a diagram body needs from the keys it uses.

A LaTeX profile preloads a handful of TikZ libraries (see
``app/services/latex_profiles.py``).  A body that uses a key from any other
library -- ``\\node[diamond]`` (shapes.geometric), ``decoration={snake}``
(decorations.pathmorphing), ``name intersections`` (intersections) -- aborts
with "I do not know the key '/tikz/...'" and produces no image, although the
body is valid TikZ.  A body may request a library itself with a leading
``\\usetikzlibrary{...}`` line, which the renderer merges into the preamble,
but a model rarely writes one: in a normal document that line lives in the
preamble, which a fence body must not contain.

``infer_tikz_libraries`` closes the gap: it maps the keys a body uses to the
libraries that define them, and the renderer merges the result into the
preamble exactly as it merges an explicit request.

Rules of the table:

* Every library named here ships inside the ``pgf`` distribution package,
  which every TikZ-family profile already requires.  A library needing a
  separate distribution package (``shadows.blur``) or another engine
  (``graphdrawing`` needs LuaTeX) is deliberately absent.
* A false positive costs a few milliseconds of load time and nothing else,
  so patterns favour recall.  Shape names are still matched in OPTION
  position (after ``[`` or ``,``) so the path operation ``ellipse`` or the
  plot mark ``mark=diamond*`` does not load a shape library.
* The function never raises: on any internal fault it returns what it has.
"""
from __future__ import annotations

import re

#: ``name`` used as a bare key in an option list: after ``[`` or ``,`` and
#: before ``,``, ``]`` or ``=``.
def _opt(names: str) -> str:
    return r"[\[,]\s*(?:" + names + r")\s*(?=[,\]=])"


#: (library, pattern).  Order is the order libraries are emitted in.
_RULES: tuple[tuple[str, str], ...] = (
    ("calc", r"\$\s*\("),
    ("positioning",
     r"\b(?:above|below|left|right)(?:\s+(?:left|right))?\s*=\s*[^,\]\n]*\bof\b"),
    ("arrows.meta",
     r"\b(?:Stealth|Latex|Straight Barb|Kite|Hooks|Implies"
     r"|Classical TikZ Rightarrow|Computer Modern Rightarrow)\b"
     r"|[-<>|]\{?(?:Triangle|Circle|Square|Diamond|Bar|Bracket|Parenthesis"
     r"|Rays|Ellipse|Rectangle|Turned Square)\b"
     r"|\{(?:Triangle|Circle|Square|Diamond|Bar|Bracket|Parenthesis)"
     r"(?:\[[^\]]*\])?\}\s*-"),
    ("arrows",
     r"(?:open\s+)?triangle\s+(?:45|60|90)\b|\bangle\s+(?:45|60|90)\b"
     r"|\bopen\s+diamond\b|\b(?:stealth|latex)'"),
    ("bending", r"\[[^\]\n]*\b(?:bend|flex'?)\b[^\]\n]*\]\s*\}"),
    ("patterns", r"\bpattern(?:\s+color)?\s*="),
    ("patterns.meta", r"\bpattern\s*=\s*\{\s*(?:Lines|Hatch|Dots|Stars)\b"),
    ("decorations.pathmorphing",
     r"\b(?:snake|zigzag|coil|bumps|saw|random steps|bent|straight zigzag)\b"),
    ("decorations.pathreplacing",
     r"\b(?:brace|ticks|expanding waves|waves|border|show path construction)\b"),
    ("decorations.markings", r"\bmarkings\b|\bmark\s*=\s*(?:at|between)\b"),
    ("decorations.text", r"\btext along path\b|\btext effects along path\b"),
    ("decorations.shapes",
     r"\b(?:shape backgrounds|crosses|triangles|footprints)\b"),
    ("decorations.fractals",
     r"\b(?:Koch curve type [12]|Koch snowflake|Cantor set)\b"),
    ("shapes.geometric", _opt(
        r"diamond|ellipse|regular polygon|star|trapezium|semicircle"
        r"|isosceles triangle|kite|dart|circular sector|cylinder")
     + r"|\b(?:regular polygon sides|star points|trapezium (?:left|right) angle"
       r"|isosceles triangle apex angle)\s*="),
    ("shapes.misc", _opt(
        r"rounded rectangle|chamfered rectangle|cross out|strike out"
        r"|forbidden sign")),
    ("shapes.multipart",
     r"\b(?:rectangle|circle|ellipse) split\b|\\nodepart\b"),
    ("shapes.symbols", _opt(
        r"cloud|starburst|signal|tape|magnifying glass|magnetic tape"
        r"|correct forbidden sign")),
    ("shapes.arrows", r"\b(?:single|double) arrow\b|\barrow box\b"),
    ("shapes.callouts", r"\b(?:rectangle|ellipse|cloud) callout\b"),
    ("automata", _opt(r"state|accepting|initial")
     + r"|\b(?:accepting|initial)\s+(?:by|where|above|below|left|right|text)\b"),
    ("petri", _opt(r"place|transition") + r"|\btokens?\s*="),
    ("er", _opt(r"entity|relationship|attribute|key attribute")),
    ("circuits.logic.US", r"\bcircuit logic US\b"),
    ("circuits.logic.IEC", r"\bcircuit logic IEC\b"),
    ("circuits.logic.CDH", r"\bcircuit logic CDH\b"),
    ("circuits.ee.IEC", r"\bcircuit ee IEC\b"),
    ("fit", r"\bfit\s*="),
    ("backgrounds",
     r"\bon background layer\b|\b(?:show|tight|loose) background\b"
     r"|\bbackground rectangle\b|" + _opt(r"framed|gridded")),
    ("matrix", r"\bmatrix of (?:math )?nodes\b|\bampersand replacement\b"),
    ("trees",
     r"\bgrow cyclic\b|\bgrow via three points\b|\bedge from parent fork\b"
     r"|\bsibling angle\b|\b(?:counter)?clockwise from\b"),
    ("mindmap", r"\bmindmap\b|" + _opt(r"concept|extra concept|annotation")),
    ("chains", r"\b(?:start|on|continue) chain\b|\bstart branch\b"),
    ("shadows",
     r"\b(?:drop|copy|double copy|general|circular drop|circular glow) shadow\b"),
    ("fadings", r"\b(?:path|scope|fit) fading\b|\\tikzfading\b"),
    ("shadings",
     r"\bshading\s*=\s*(?:color wheel|bilinear interpolation|Mandelbrot set)"
     r"|\b(?:upper|lower) (?:left|right)\s*="),
    ("intersections", r"\bname path(?: global)?\s*=|\bname intersections\b"),
    ("through", r"\bcircle through\b"),
    ("angles", r"\{\s*(?:right )?angle\s*=|\bangle (?:radius|eccentricity)\b"),
    ("quotes", r"[\[,]\s*\"[^\"\n]*\""),
    ("3d", r"\bcanvas is\b"),
    ("perspective", r"\b3d view\b|\bperspective\s*=|\btpp\b"),
    ("spy", r"\\spy\b|\bspy using\b"),
    ("math", r"\\tikzmath\b"),
    ("turtle", r"\bturtle\s*="),
    ("lindenmayersystems", r"\blindenmayer system\b|\bl-system\b"),
    ("svg.path", r"\bsvg\s*(?:\[[^\]]*\]\s*)?[\"{]"),
    ("graphs", r"\\graph\b"),
    ("plotmarks",
     r"\bmark\s*=\s*(?:triangle|square|diamond|pentagon|star|otimes|oplus"
     r"|asterisk|halfcircle|halfdiamond|halfsquare|Mercedes star|heart|text"
     r"|10-pointed star)"),
    ("calendar", r"\\calendar\b"),
    ("folding", r"\\tikzfoldingdodecahedron\b|\bfolding line length\b"),
)

_COMPILED: tuple[tuple[str, "re.Pattern[str]"], ...] = tuple(
    (lib, re.compile(pat)) for lib, pat in _RULES)

#: A ``decorate`` / ``decoration`` key with no recognised decoration name
#: (for instance a style defined elsewhere in the body).  TikZ reports "You
#: need to load a decoration library" without saying which, so load the three
#: general-purpose ones.
_DECORATION_RE = re.compile(r"\bdecorat(?:e|ion)\b")
_DECORATION_FALLBACK: tuple[str, ...] = (
    "decorations.pathmorphing", "decorations.pathreplacing",
    "decorations.markings",
)

#: A TeX comment: ``%`` not preceded by a backslash, to end of line.  Stripped
#: before matching so a commented-out construct does not load a library.
_COMMENT_RE = re.compile(r"(?<!\\)%[^\n]*")

#: Every library the table can emit, for tests and documentation.
KNOWN_LIBRARIES: tuple[str, ...] = tuple(dict.fromkeys(
    [lib for lib, _ in _RULES] + list(_DECORATION_FALLBACK)))


def infer_tikz_libraries(body: str,
                         already: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Libraries ``body`` needs that are not in ``already``.

    ``already`` is what the profile preloads plus what the body requested
    explicitly; those are never returned again.  Order follows the rule table,
    so the result is deterministic and the document (and its cache key) is
    stable for a given body.
    """
    found: list[str] = []
    try:
        if not body or "\\" not in body:
            return ()
        text = _COMMENT_RE.sub("", body)
        have = set(already)
        for lib, pattern in _COMPILED:
            if lib in have or lib in found:
                continue
            if pattern.search(text):
                found.append(lib)
        if _DECORATION_RE.search(text) and not any(
                lib.startswith("decorations.") for lib in found + list(have)):
            for lib in _DECORATION_FALLBACK:
                if lib not in have and lib not in found:
                    found.append(lib)
    except Exception:                      # pragma: no cover - defensive
        pass
    return tuple(found)
