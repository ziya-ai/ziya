"""Subscripted atoms must not push the rest of a chemfig chain off its baseline.

chemfig attaches each bond at the vertical centre of the atom box it leaves
and enters.  An atom carrying a subscript is deeper than a bare one, so its
centre is lower, and every atom bonded after it is set lower by the same
amount.  With stock chemfig 1.71, ``\\chemfig{H_3C-CH_2-OH}`` puts ``OH``
0.75pt below ``CH2`` and draws the second bond 0.75pt below the first;
``\\chemfig{CH_3-CH_2-OH}`` steps down twice.

The chemfig profile redefines ``\\printatom`` so every printed atom has the
depth of a subscript.  These tests compile through the profile's own
``build_document`` and read glyph baselines and bond endpoints back out of
the PDF content stream, so they assert on what is drawn, not on the preamble
text.  They fail against a profile without the redefinition.
"""
import re
import shutil
import subprocess
import zlib

import pytest

from app.services.latex_profiles import get_profile

pytestmark = pytest.mark.skipif(
    shutil.which("pdflatex") is None, reason="no pdflatex")


def _draw_ops(body: str, tmp_path):
    """Compile ``body`` with the chemfig profile; return (glyphs, bonds).

    glyphs: [(char, baseline_y)] for full-size letters, in drawing order.
    bonds:  [(x0, y0, x1, y1)] straight segments.
    """
    doc = get_profile("chemfig").build_document(body, standalone=True, fmt="png")
    (tmp_path / "doc.tex").write_text(doc)
    proc = subprocess.run(
        ["pdflatex", "-no-shell-escape", "-interaction=nonstopmode", "doc.tex"],
        cwd=tmp_path, capture_output=True, timeout=120)
    pdf = tmp_path / "doc.pdf"
    if not pdf.exists():
        log = (tmp_path / "doc.log").read_text(errors="replace")
        if "chemfig.sty' not found" in log:
            pytest.skip("chemfig not installed")
        pytest.fail("compile failed: " + proc.stdout.decode(errors="replace")[-600:])
    content = None
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", pdf.read_bytes(), re.S):
        try:
            s = zlib.decompress(m.group(1)).decode("latin1")
        except zlib.error:
            continue
        if "TJ" in s:
            content = s
    assert content, "no text-bearing content stream found in the PDF"
    glyphs = [
        (t, float(y))
        for _x, y, t in re.findall(
            r"([-\d.]+) ([-\d.]+) Td\s*\[\(([^)]*)\)\]TJ", content)
        # A subscript digit is positioned RELATIVE to its letter (negative y).
        if t.isalpha()
    ]
    bonds = [
        tuple(float(v) for v in seg)
        for seg in re.findall(
            r"([-\d.]+) ([-\d.]+) m\s*([-\d.]+) ([-\d.]+) l", content)
    ]
    return glyphs, bonds


@pytest.mark.parametrize("body", [
    r"\chemfig{H_3C-CH_2-OH}",      # ethanol: bond 2 leaves the subscripted H_2
    r"\chemfig{CH_3-CH_2-OH}",      # both bonds leave a subscripted atom
])
def test_horizontal_chain_shares_one_baseline(body, tmp_path):
    glyphs, bonds = _draw_ops(body, tmp_path)
    # The path ran: all six letters and both bonds were found.
    assert "".join(c for c, _ in glyphs) in ("HCCHOH", "CHCHOH"), glyphs
    assert len(bonds) == 2, bonds
    baselines = {round(y, 2) for _, y in glyphs}
    assert len(baselines) == 1, f"atoms sit on different baselines: {glyphs}"
    bond_ys = {round(b[1], 2) for b in bonds} | {round(b[3], 2) for b in bonds}
    assert len(bond_ys) == 1, f"bonds are at different heights: {bonds}"


def test_skeletal_vertex_bonds_still_meet(tmp_path):
    """An empty atom must stay a zero-size box: the two bonds that meet at an
    unlabelled carbon share an endpoint.  A strut applied to empty atoms too
    opened a 3.5pt gap there."""
    glyphs, bonds = _draw_ops(
        r"\chemfig{H_2N-[:30]-[:-30](=[6]O)-[:30]OH}", tmp_path)
    assert "".join(c for c, _ in glyphs) == "HNOOH", glyphs
    assert len(bonds) == 5, bonds          # N-C, C-C, C=O (two strokes), C-O
    first_end, second_start = bonds[0][2:], bonds[1][:2]
    assert first_end == pytest.approx(second_start, abs=0.01), (
        f"bonds no longer join at the skeletal carbon: {bonds[:2]}")


def test_plain_ring_geometry_unchanged(tmp_path):
    """Benzene has no printed atoms, so the strut must not move anything."""
    _glyphs, bonds = _draw_ops(r"\chemfig{*6(=-=-=-)-[4]CH_3}", tmp_path)
    ring = bonds[:9]                        # 6 edges + 3 inner double strokes
    assert len(ring) == 9, bonds
    assert ring[0][:2] == pytest.approx((0.0, 0.0), abs=0.01)
