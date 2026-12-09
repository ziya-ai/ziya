"""The Plotly chart skills and the renderer agree on colorscale names.

plotly.js resolves a colorscale name against 18 scales and silently draws its
default for anything else.  Three hops keep a model-written figure in the
colours it asked for: the skill text lists the 18 names, the frontend table
(plotlyPyCompat.ts) holds the same 18 and translates plotly.py's others, and
the preprocessor the plugin calls applies that translation.  Each hop is
asserted here; the TypeScript behaviour itself is covered by
frontend/src/plugins/d3/__tests__/plotlyPyCompat*.test.ts.
"""
import os
import re

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLOTLY_SKILLS = ["plotly_charts", "spatial_charts", "geo_maps"]


def _read(rel):
    with open(os.path.join(REPO, rel), encoding="utf-8") as f:
        return f.read()


def _prompt(skill_id):
    from app.data.built_in_skills import BUILT_IN_SKILLS
    for s in BUILT_IN_SKILLS:
        if s.get("id") == skill_id:
            return s["prompt"]
    raise AssertionError(f"{skill_id} is not registered in BUILT_IN_SKILLS")


def _native_names():
    ts = _read("frontend/src/plugins/d3/plotlyPyCompat.ts")
    m = re.search(r"PLOTLY_JS_NATIVE_COLORSCALES = \[(.*?)\];", ts, flags=re.S)
    assert m, "PLOTLY_JS_NATIVE_COLORSCALES not found in plotlyPyCompat.ts"
    names = re.findall(r"'([A-Za-z]+)'", m.group(1))
    assert len(names) == 18, names
    return names


@pytest.mark.parametrize("skill_id", PLOTLY_SKILLS)
def test_skill_lists_every_native_colorscale_name(skill_id):
    prompt = _prompt(skill_id)
    assert "plotly.js itself knows 18" in prompt
    start = prompt.index("plotly.js itself knows 18")
    listed = prompt[start:prompt.index(".\n", start + 30)]
    missing = [n for n in _native_names() if not re.search(rf"\b{n}\b", listed)]
    assert not missing, f"{skill_id} omits {missing}"
    assert "translated by the renderer" in prompt


@pytest.mark.parametrize("skill_id", PLOTLY_SKILLS)
def test_skill_recipes_use_only_native_names(skill_id):
    used = set(re.findall(r'"colorscale":\s*"([^"]+)"', _prompt(skill_id)))
    assert used, f"{skill_id} has no recipe with a named colorscale"
    assert used <= set(_native_names()), used - set(_native_names())


def test_plotly_charts_teaches_matches_not_shared_axes():
    prompt = _prompt("plotly_charts")
    assert '"matches"' in prompt
    assert "shared_xaxes" in prompt and "not layout.grid keys" in prompt


def test_preprocessor_applies_the_translation():
    ts = _read("frontend/src/plugins/d3/plotlyPreprocessor.ts")
    assert "from './plotlyPyCompat'" in ts
    body = ts[ts.index("export function preprocessPlotlySpec"):]
    assert "spec = normalizeNamedColorscales(spec);" in body
    assert "spec = linkGridSharedAxes(spec);" in body
    # The plugin must still route specs through that function.
    plugin = _read("frontend/src/plugins/d3/plotlyPlugin.ts")
    assert "plotlySpec = preprocessPlotlySpec(plotlySpec);" in plugin
