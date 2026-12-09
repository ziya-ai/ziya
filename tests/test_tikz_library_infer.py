"""A TikZ-family fence body gets the libraries its keys need, unasked.

The tikz / pgfplots / circuitikz / forest / tikz-cd profiles preload a few
TikZ libraries.  A body using a key from any other one (``\\node[diamond]``,
``decoration={snake}``, ``name intersections``) aborted with "I do not know
the key '/tikz/...'" unless it began with its own ``\\usetikzlibrary`` line,
which a fence body rarely does.  ``infer_tikz_libraries`` maps keys to
libraries and ``LatexRenderer.render`` loads them.

The render tests go through the real renderer and are skipped without a TeX
toolchain.  Each body below was confirmed to FAIL to compile before the
inference was wired into ``render``.
"""
import glob
import os
import subprocess

import pytest

from app.services.latex_profiles import PROFILES
from app.services.latex_renderer import latex_renderer
from app.utils.tikz_library_infer import KNOWN_LIBRARIES, infer_tikz_libraries

TIKZ_PRELOADED = PROFILES["tikz"].libraries

#: library -> a minimal body that needs it.
CASES = {
    "decorations.pathmorphing": r"\draw[decorate, decoration={snake}] (0,0) -- (3,0);",
    "decorations.pathreplacing": r"\draw[decorate, decoration={brace}] (0,0) -- (3,0);",
    "decorations.markings": (
        r"\draw[postaction={decorate}, decoration={markings, "
        r"mark=at position 0.5 with {\arrow{>}}}] (0,0) -- (3,0);"),
    "shapes.geometric": r"\node[draw, diamond] {x};",
    "shapes.misc": r"\node[draw, rounded rectangle] {x};",
    "shapes.multipart": (
        r"\node[draw, rectangle split, rectangle split parts=2] "
        r"{a \nodepart{two} b};"),
    "shapes.symbols": r"\node[draw, cloud] {x};",
    "shapes.arrows": r"\node[draw, single arrow] {x};",
    "automata": (
        r"\node[state, initial] (q) {$q_0$}; "
        r"\node[state, accepting] at (2,0) {$q_1$};"),
    "arrows": r"\draw[-triangle 45] (0,0) -- (2,0);",
    "3d": (
        r"\begin{scope}[canvas is xy plane at z=1] "
        r"\draw (0,0) rectangle (1,1); \end{scope}"),
    "intersections": (
        r"\draw[name path=a] (0,0) -- (2,2); \draw[name path=b] (0,2) -- (2,0); "
        r"\fill[name intersections={of=a and b}] (intersection-1) circle (2pt);"),
    "angles": (
        r"\coordinate (A) at (1,0); \coordinate (B) at (0,0); "
        r"\coordinate (C) at (1,1); \draw (A)--(B)--(C); "
        r'\pic[draw, "$\theta$", angle radius=6mm] {angle=A--B--C};'),
    "quotes": r'\draw (0,0) to["label"] (2,0);',
    "fit": r"\node (a) {a}; \node (b) at (2,1) {b}; \node[draw, fit=(a)(b)] {};",
    "backgrounds": (
        r"\node (a) {a}; \begin{scope}[on background layer] "
        r"\fill[yellow] (-1,-1) rectangle (1,1); \end{scope}"),
    "matrix": r"\matrix[matrix of nodes] { a & b \\ c & d \\ };",
    "trees": r"\node {r} [grow cyclic] child {node {a}} child {node {b}};",
    "mindmap": (
        r"\path[mindmap, concept color=blue!30] node[concept] {root} "
        r"child[grow=0] {node[concept] {a}};"),
    "shadows": r"\node[draw, fill=white, drop shadow] {x};",
    "fadings": r"\fill[blue, path fading=east] (0,0) rectangle (2,1);",
    "shadings": r"\shade[shading=color wheel] (0,0) circle (1);",
    "chains": (
        r"\begin{scope}[start chain] \node[on chain] {a}; "
        r"\node[on chain] {b}; \end{scope}"),
    "through": r"\node[draw, circle through={(1,0)}] at (0,0) {};",
    "spy": (
        r"\begin{scope}[spy using outlines={circle, magnification=3, size=1cm}] "
        r"\draw (0,0) -- (1,1); \spy on (0.5,0.5) in node at (2,0); \end{scope}"),
    "perspective": r"\begin{scope}[3d view={30}{20}] \draw (0,0,0) -- (1,0,0); \end{scope}",
    "bending": r"\draw[-{Stealth[bend]}] (0,0) to[bend left] (2,0);",
    "circuits.logic.US": r"\begin{scope}[circuit logic US] \node[and gate] {}; \end{scope}",
    "petri": r"\node[place, tokens=1] {}; \node[transition] at (1,0) {};",
    "er": r"\node[entity] {e}; \node[attribute] at (2,0) {a};",
    "math": r"\tikzmath{\a=2;} \draw (0,0) -- (\a,0);",
    "turtle": r"\draw[turtle={home, forward, right, forward}];",
    "svg.path": r'\draw svg "M 0 0 L 20 20 h 10";',
    "graphs": r"\graph { a -> b -> c };",
}


def _toolchain():
    cap = latex_renderer.probe()
    if not cap.available:
        pytest.skip("no LaTeX toolchain available")


# -- the inference table ----------------------------------------------------

@pytest.mark.parametrize("library", sorted(CASES))
def test_library_is_inferred_from_its_key(library):
    assert library in infer_tikz_libraries(CASES[library], TIKZ_PRELOADED)


@pytest.mark.parametrize("body", [
    r"\draw[->] (0,0) -- (4,0) node[right] {$x$};",
    # ``ellipse`` as a path operation and ``diamond*`` as a plot mark are not
    # the shapes.geometric node shapes.
    r"\draw (0,0) ellipse (2 and 1);",
    # Prose inside a node, and a commented-out construct.
    r"\node {the state of the cloud}; % \node[diamond] {x};",
    r"\fill[blue!20] (0,0) circle (1); \draw[dashed, thick] (0,0) -- (1,1);",
    "",
    "no backslash at all",
])
def test_plain_bodies_infer_nothing(body):
    assert infer_tikz_libraries(body, TIKZ_PRELOADED) == ()


def test_preloaded_and_requested_libraries_are_not_repeated():
    body = r"\coordinate (m) at ($(0,0)!0.5!(2,2)$); \node[draw, diamond] {x};"
    assert infer_tikz_libraries(body, TIKZ_PRELOADED) == ("shapes.geometric",)
    # Without the tikz profile's preload, calc is needed as well.
    assert infer_tikz_libraries(body, ()) == ("calc", "shapes.geometric")
    assert infer_tikz_libraries(body, ("calc", "shapes.geometric")) == ()


def test_unnamed_decoration_loads_the_general_decoration_libraries():
    body = r"\draw[decorate, decoration={mystyle}] (0,0) -- (1,0);"
    got = infer_tikz_libraries(body, TIKZ_PRELOADED)
    assert "decorations.pathmorphing" in got
    assert "decorations.pathreplacing" in got


def test_result_is_deterministic():
    body = CASES["automata"] + CASES["shapes.geometric"] + CASES["fit"]
    assert infer_tikz_libraries(body) == infer_tikz_libraries(body)


def test_every_known_library_exists_in_the_installed_pgf():
    """A name that is not a real library would be a dead table entry."""
    try:
        root = subprocess.run(
            ["kpsewhich", "-var-value=TEXMFDIST"], capture_output=True,
            text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pytest.skip("kpsewhich not available")
    files = glob.glob(os.path.join(root, "tex", "generic", "pgf", "**",
                                   "*library*.code.tex"), recursive=True)
    if not files:
        pytest.skip("pgf library tree not found")
    have = set()
    for path in files:
        base = os.path.basename(path)[:-len(".code.tex")]
        for prefix in ("tikzlibrary", "pgflibrary"):
            if base.startswith(prefix):
                have.add(base[len(prefix):])
    assert [lib for lib in KNOWN_LIBRARIES if lib not in have] == []


# -- the seam: render() actually loads what was inferred ----------------------

@pytest.mark.parametrize("library", sorted(CASES))
def test_tikz_body_renders_without_its_own_usetikzlibrary(library):
    _toolchain()
    res = latex_renderer.render("tikz", CASES[library], fmt="png",
                                use_cache=False)
    assert res.ok, f"{library}: {res.error_kind}: {res.error}"
    assert res.content


@pytest.mark.parametrize("profile,prefix", [
    ("pgfplots", r"\begin{axis}\addplot{x};\end{axis}" "\n"),
    ("circuitikz", ""),
    ("forest", "[a [b]]\n"),
])
@pytest.mark.parametrize("library", [
    "patterns", "decorations.pathmorphing", "automata", "intersections",
])
def test_other_tikz_family_profiles_load_inferred_libraries(profile, prefix, library):
    """patterns is preloaded by tikz only; the others by none of the four."""
    _toolchain()
    missing = latex_renderer.missing_for_profile(PROFILES[profile])
    if missing:
        pytest.skip(f"{profile} not installed: {missing}")
    body = CASES.get(library) or r"\fill[pattern=north east lines] (0,0) rectangle (1,1);"
    res = latex_renderer.render(profile, prefix + body, fmt="png",
                                use_cache=False)
    assert res.ok, f"{profile}/{library}: {res.error_kind}: {res.error}"


def test_svg_path_also_loads_inferred_libraries():
    _toolchain()
    cap = latex_renderer.probe()
    if not (cap.has_latex and cap.has_dvisvgm):
        pytest.skip("no DVI/SVG path")
    res = latex_renderer.render(
        "tikz", CASES["shapes.geometric"] + CASES["decorations.pathmorphing"],
        fmt="svg", use_cache=False)
    assert res.ok, f"{res.error_kind}: {res.error}"


def test_inferred_library_is_loaded_guarded_in_the_document():
    """An inferred name missing from an older pgf must not abort the compile."""
    doc = PROFILES["tikz"].build_document(
        r"\node {x};", standalone=True,
        optional_libraries=("shapes.geometric", "calc"))
    assert (r"\IfFileExists{tikzlibraryshapes.geometric.code.tex}"
            r"{\usetikzlibrary{shapes.geometric}}") in doc
    # calc is already in the profile's own list: loaded once, not twice.
    assert doc.count("calc") == 1


def test_unknown_key_error_names_the_key_and_the_remedy():
    _toolchain()
    res = latex_renderer.render("tikz", r"\node[nosuchkeyatall] {x};",
                                fmt="png", use_cache=False)
    assert not res.ok
    assert res.error_kind == "compile"
    assert "/tikz/nosuchkeyatall" in res.error
    assert r"\usetikzlibrary" in res.error
    # The raw TeX line is cut at 79 columns; the cut text must not come back.
    assert "I am going t" not in res.error


def test_forest_roof_renders():
    """``roof`` needs forest's linguistics library, which the profile loads."""
    _toolchain()
    if latex_renderer.missing_for_profile(PROFILES["forest"]):
        pytest.skip("forest not installed")
    res = latex_renderer.render(
        "forest", "[IP [DP [she]] [VP [V [read]] [DP, roof [the long report]]]]",
        fmt="png", use_cache=False)
    assert res.ok, f"{res.error_kind}: {res.error}"
