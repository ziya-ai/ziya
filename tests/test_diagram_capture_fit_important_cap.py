"""The capture-fit SVG rewrite must beat a stylesheet ``max-width: 100% !important``.

Incident 2026-12-14: the same mermaid sequenceDiagram came out of
render_diagram at 1280x684 (29 KB) on a cold browser and at 264x278 (6 KB,
unreadable) on every warm render after it.

Warm renders reached the capture before the mermaid plugin had sized the SVG
(see the plugin half of the fix and
frontend/src/plugins/d3/__tests__/mermaidDetachedContainerSizing.test.ts), so
the SVG still carried ``width="100%"`` and its wrapper's padding overflowed the
container by 16px. That fired the fit path at scale 1.0. _CAPTURE_FIT_JS then
set the container to ``inline-block; width:auto`` and wrote the SVG's size as
plain inline styles. index.css forces ``max-width: 100%``, ``width: auto`` and
``height: auto`` on ``.mermaid-wrapper svg``, all ``!important``, and those
outrank non-important inline styles. With its size taken from percentages
under a shrink-to-fit container, the SVG collapsed to 232px and the capture
to a 264px thumbnail: the step meant to unclip the drawing shrank it. (The
two rules were isolated by bisecting a snapshot of the live page's 200 KB of
CSS; without either one there is no collapse.)

This runs the real _CAPTURE_FIT_JS in Chromium against the harness DOM shape
(flex-centred 100vw root, padded overflow:hidden container, padded
overflow:auto flex wrapper, the index.css rules) and asserts the SVG keeps the
size the fit gave it. It fails against the pre-fix string (SVG ~232px wide).
"""
from __future__ import annotations

import pytest

from app.services.diagram_renderer import _CAPTURE_FIT_JS

# DOM skeleton and matching rules copied from the live /render page at the
# moment it reported 'complete' for the incident spec (rules from index.css
# and styles/mermaid-theme.css, filtered to sizing properties).
PAGE = """<!doctype html><html><head><style>
  body { margin: 0; }
  .d3-container:not(.d3-container .d3-container) { box-sizing: border-box; display: block;
      height: auto; margin: 1em 0; max-width: 100%; min-height: 50px; overflow: visible; position: relative; }
  .d3-container .d3-container { margin: 0; padding: 0; }
  .d3-container svg { display: block; height: auto; margin: 0 auto; max-width: 100%; }
  .mermaid-wrapper { display: flex; justify-content: center; max-width: 100%; overflow: visible;
      padding: 1em; width: 100%; }
  .mermaid-wrapper svg { min-width: 200px; max-width: 100% !important; width: auto !important; }
  .mermaid-container { overflow: visible !important; padding: 1em 0 !important; width: 100% !important; }
  .mermaid-container svg { max-width: 100% !important; }
  .mermaid-container, .mermaid-wrapper svg { height: auto !important; max-height: none !important; }
</style></head><body>
<div id="diagram-render-root" style="width:100vw;height:100vh;display:flex;align-items:center;justify-content:center;overflow:hidden">
 <div id="diagram-render-container" style="width:100%;height:auto;min-height:200px;padding:16px;overflow:hidden">
  <div class="d3-container" style="position:relative;width:100%;max-width:100%;height:auto;min-height:auto;display:block;margin:1em 0;padding:0;box-sizing:border-box;min-width:100%;overflow:visible">
   <div class="d3-container mermaid-renderer-container" style="width:100%;height:auto;display:flex;flex-direction:column;align-items:center;position:relative;box-sizing:border-box;overflow:visible;max-width:100%">
    <div class="mermaid-container" style="width:100%;height:auto">
     <div class="mermaid-wrapper" style="width:100%;max-width:100%;overflow:auto;padding:1em;display:flex;justify-content:center;align-items:flex-start">
      <svg xmlns="http://www.w3.org/2000/svg" width="100%" style="max-width: 850px;" viewBox="-50 -30 850 547" preserveAspectRatio="xMidYMid meet">
       <rect x="-50" y="-30" width="850" height="547" fill="#eef"/>
       <text x="10" y="20" font-size="16">Browser</text>
      </svg>
     </div>
    </div>
   </div>
  </div>
 </div>
</div></body></html>"""

SVG_BOX = """() => { const b = document.querySelector('#diagram-render-container svg').getBoundingClientRect();
                     return [b.width, b.height]; }"""


@pytest.fixture(scope="module")
def page():
    sync_api = pytest.importorskip("playwright.sync_api")
    try:
        pw = sync_api.sync_playwright().start()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"playwright driver unavailable: {e}")
    try:
        browser = pw.chromium.launch()
    except Exception as e:  # noqa: BLE001 -- no Chromium build installed
        pw.stop()
        pytest.skip(f"chromium unavailable: {e}")
    pg = browser.new_page(viewport={"width": 1280, "height": 960})
    yield pg
    browser.close()
    pw.stop()


def test_fit_keeps_the_svg_size_it_wrote_against_an_important_cap(page):
    page.set_content(PAGE)
    before_w, _ = page.evaluate(SVG_BOX)
    # Positive control: the scene is the harness state that triggered the
    # fit -- an SVG at its container's full width, not already collapsed.
    assert before_w > 1000

    page.evaluate(_CAPTURE_FIT_JS, {"scale": 1.0, "rewriteSvg": True})
    after_w, after_h = page.evaluate(SVG_BOX)

    # The fit unclips; it must not shrink the drawing it was asked to reveal.
    assert after_w >= before_w - 1, (before_w, after_w)
    # Aspect ratio of the 850x547 viewBox is kept.
    assert abs(after_w / after_h - 850 / 547) < 0.02

    # The container shrink-wraps the full-size drawing, so the element
    # screenshot is the diagram, not a thumbnail.
    box = page.locator("#diagram-render-container").bounding_box()
    assert box["width"] >= after_w
