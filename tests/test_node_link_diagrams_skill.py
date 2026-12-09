"""The node_link_diagrams skill: specs for the network, force-directed, joint,
d3 and chord fences.

render_diagram advertised these types with no schema anywhere the model could
read, so a spec was a guess: fields were silently ignored (network `directed`,
joint `layout`) or the wrong renderer was chosen.  The skill is only useful if
(a) it is discoverable, (b) the system prompt sends the model to it, (c) its
recipes are valid input, and (d) the fields it names are ones the plugins
read.  Each hop is asserted here.
"""
import json
import os
import re

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D3 = "frontend/src/plugins/d3/"
FENCES = ("network", "force-directed", "joint")


def _read(rel):
    with open(os.path.join(REPO, rel), encoding="utf-8") as f:
        return f.read()


def _skill():
    from app.data.built_in_skills import BUILT_IN_SKILLS
    for s in BUILT_IN_SKILLS:
        if s.get("id") == "node_link_diagrams":
            return s
    raise AssertionError("node_link_diagrams is not registered in BUILT_IN_SKILLS")


def _recipes(fence):
    found = re.findall(r"```%s\n(.*?)\n```" % re.escape(fence), _skill()["prompt"], flags=re.S)
    assert found, f"skill prompt has no {fence} fence"
    return [json.loads(body) for body in found]  # not strict JSON -> bug in the skill


def test_skill_is_discoverable_with_a_catalog_line():
    from app.data.built_in_skills import MODEL_DISCOVERABLE
    s = _skill()
    assert s["visibility"] == MODEL_DISCOVERABLE
    assert s.get("catalog_description")
    for word in ("network", "force-directed", "joint", "chord"):
        assert word in s["keywords"], word


@pytest.mark.parametrize("fence", FENCES)
def test_recipe_declares_the_type_its_fence_routes_to(fence):
    for spec in _recipes(fence):
        assert spec["type"] == fence


@pytest.mark.parametrize("fence,node_key,link_key", [
    ("network", "nodes", "links"),
    ("force-directed", "nodes", "links"),
    ("joint", "elements", "connections"),
])
def test_recipe_links_only_name_nodes_that_exist(fence, node_key, link_key):
    """A link to an unknown id is dropped by all three plugins without an
    error, so a typo in a recipe would teach a silently incomplete picture."""
    for spec in _recipes(fence):
        ids = {n["id"] for n in spec[node_key]}
        assert ids and spec[link_key]
        for link in spec[link_key]:
            assert link["source"] in ids and link["target"] in ids, link
        for group in spec.get("groups", []):
            assert set(group["members"]) <= ids, group


def test_joint_recipe_uses_only_registered_shapes_and_routers():
    src = _read(D3 + "jointPlugin.ts")
    routing = _read(D3 + "jointLinkRouting.ts")
    for spec in _recipes("joint"):
        for el in spec["elements"]:
            assert re.search(r"^\s+%s: \(spec" % re.escape(el["type"]), src, flags=re.M), el["type"]
        for conn in spec["connections"]:
            for key in ("router", "connector"):
                if key in conn:
                    assert "'%s'" % conn[key] in routing, conn[key]


@pytest.mark.parametrize("source,fields", [
    ("networkDiagram.ts", ["groups", "members", "nodeColors", "nodeFill", "nodeStroke",
                           "labelColor", "linkColor", "linkOpacity", "weight"]),
    ("forceDirectedPlugin.ts", ["linkDistance", "charge", "collideRadius", "nodeColors",
                                "nodeColor", "linkColor", "linkOpacity", "labelColor",
                                "fx", "fy"]),
    ("jointPlugin.ts", ["embeds", "autoLayout", "strokeDasharray", "connections", "grid"]),
    ("chordPlugin.ts", ["directed", "ribbonOpacity", "arcStroke", "labelColor", "colors"]),
    ("basicChart.ts", ["bubble", "scatter", "size", "label", "value"]),
])
def test_every_field_the_skill_names_is_read_by_the_plugin(source, fields):
    prompt = _skill()["prompt"]
    src = _read(D3 + source)
    for field in fields:
        assert field in prompt, f"skill no longer documents {field}"
        assert re.search(r"\b%s\b" % re.escape(field), src), f"{source} does not read {field}"


def test_skill_states_the_limits_that_produce_a_silently_wrong_picture():
    prompt = _skill()["prompt"]
    assert '"directed" is ignored' in prompt          # network draws no arrows
    assert "every link gets an arrowhead" in prompt    # force-directed always does
    assert "always top-to-bottom" in prompt            # joint layout is fixed
    # The claims themselves: no arrow marker in network, a fixed rankDir in joint.
    assert "marker-end" not in _read(D3 + "networkDiagram.ts")
    assert "rankDir: 'TB'" in _read(D3 + "jointPlugin.ts")


def test_system_prompt_routes_to_the_skill_on_its_own_bullets():
    src = _read("app/agents/prompts.py")
    lines = [ln for ln in src.splitlines() if "`node_link_diagrams` skill" in ln]
    assert len(lines) == 2, lines
    assert any("-> chord" in ln for ln in lines)
    assert any("network / force-directed / joint" in ln for ln in lines)
    # The chord and packet bullets were once fused into one line.
    for ln in src.splitlines():
        assert not re.search(r'\S- "', ln), ln[:120]
    packet = [ln for ln in src.splitlines() if ln.startswith('- "the packet / frame')]
    assert len(packet) == 1


def test_fence_languages_reach_a_renderer():
    lang = _read("frontend/src/utils/d3FenceLang.ts")
    assert "network: 'network'" in lang and "'force-directed': 'force-directed'" in lang
    assert "lang === 'joint'" in _read("frontend/src/components/MarkdownRenderer.tsx")


def test_user_doc_covers_the_same_renderers():
    doc = _read("Docs/force-directed-graphs.md")
    for heading in ("## network", "## force-directed", "## joint", "## chord", "## d3"):
        assert heading in doc, heading
    assert "node_link_diagrams" in doc
