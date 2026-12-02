"""Compact AST index: disk format v2, lean in-memory objects, no duplicate edges.

Measured 2026-11-28 on a 3,888-file project: the v1 cache was 343 MB of
JSON (42% of it uuid strings, 15% the file path repeated in every node)
and loading it left the process at ~2.5 GB RSS.
"""

import collections
import json

import pytest

from app.utils.ast_parser import disk_cache as dc
from app.utils.ast_parser.python_parser import PythonASTParser
from app.utils.ast_parser.typescript_parser import TypeScriptASTConverter
from app.utils.ast_parser.unified_ast import Edge, Node, SourceLocation, UnifiedAST
from app.utils.ast_parser.ziya_ast_enhancer import ZiyaASTEnhancer

SRC = '''import os
from a.b import c as d

class K(Base):
    """doc"""
    def m(self, x: int) -> str:
        y = helper(x, os.sep)
        return y

def helper(a, b):
    return a

async def top():
    helper(1, 2)
'''


def _parse(path="/p/mod.py", src=SRC):
    p = PythonASTParser()
    return p.to_unified_ast(p.parse(path, src), path)


def _sig(n):
    loc = n.source_location
    return (n.node_type, n.name, loc.file_path, loc.start_line, loc.start_column,
            loc.end_line, loc.end_column, json.dumps(n.attributes, sort_keys=True))


def _shape(ast):
    nodes = collections.Counter(_sig(n) for n in ast.nodes.values())
    edges = collections.Counter(
        (_sig(ast.nodes[e.source_id]), _sig(ast.nodes[e.target_id]), e.edge_type,
         json.dumps(e.attributes, sort_keys=True))
        for e in ast.edges)
    return nodes, edges


# ── duplicate edges ────────────────────────────────────────────────

def test_typescript_child_gets_exactly_one_contains_edge():
    pos = lambda l: {"startLine": l, "startColumn": 1, "endLine": l, "endColumn": 9}
    tree = {"kind": "SourceFile", "children": [
        {"kind": "ArrowFunction", "pos": pos(1), "children": [
            {"kind": "JsxElement", "pos": pos(2), "children": [
                {"kind": "JsxSelfClosingElement", "pos": pos(3)}]}]},
        {"type": "variable", "name": "v", "pos": pos(5), "children": [
            {"kind": "ArrowFunction", "pos": pos(6)}]},
    ]}
    ast = TypeScriptASTConverter("/p/a.tsx").convert(tree)
    by_line = {n.source_location.start_line: nid for nid, n in ast.nodes.items()
               if n.node_type != "module"}
    triples = [(e.source_id, e.target_id, e.edge_type) for e in ast.edges]
    # the containment chain exists ...
    assert (by_line[1], by_line[2], "contains") in triples
    assert (by_line[2], by_line[3], "contains") in triples
    assert (by_line[5], by_line[6], "contains") in triples
    # ... and each link exists once
    assert len(triples) == len(set(triples)) == 5


# ── compact encoding ───────────────────────────────────────────────

def test_compact_round_trip_through_json_is_lossless():
    ast = _parse()
    assert len(ast.nodes) > 10 and len(ast.edges) > 10
    back = UnifiedAST.from_compact(json.loads(json.dumps(ast.to_compact())))
    assert _shape(back) == _shape(ast)
    assert back.metadata == ast.metadata


def test_compact_stores_the_path_once_and_is_much_smaller():
    ast = _parse(path="/a/rather/long/project/path/mod.py")
    compact = json.dumps(ast.to_compact(), separators=(",", ":"))
    legacy = json.dumps(ast.to_dict(), separators=(",", ":"))
    assert compact.count("/a/rather/long/project/path/mod.py") == 1
    assert len(compact) * 3 < len(legacy)


def test_node_in_another_file_keeps_its_own_path():
    ast = UnifiedAST()
    ast.set_metadata("file_path", "/p/a.py")
    a = ast.add_node("function", "f", SourceLocation("/p/a.py", 1, 1, 2, 1))
    b = ast.add_node("function", "g", SourceLocation("/p/other.py", 3, 1, 4, 1), {"k": 1})
    ast.add_edge(a, b, "calls")
    back = UnifiedAST.from_compact(json.loads(json.dumps(ast.to_compact())))
    assert _shape(back) == _shape(ast)


def test_loaded_ids_are_unique_across_files_so_merge_keeps_everything():
    data = _parse().to_compact()
    one, two = UnifiedAST.from_compact(data), UnifiedAST.from_compact(data)
    assert not set(one.nodes) & set(two.nodes)
    project = UnifiedAST()
    project.merge(one)
    project.merge(two)
    assert len(project.nodes) == 2 * len(one.nodes)
    assert len(project.edges) == 2 * len(one.edges)


def test_to_json_round_trip_keeps_edges_attached_to_nodes():
    ast = _parse()
    back = UnifiedAST.from_json(ast.to_json())
    assert _shape(back) == _shape(ast)


# ── lean objects ───────────────────────────────────────────────────

def test_ast_objects_carry_no_instance_dict_and_no_empty_attribute_dict():
    loc = SourceLocation("/p/a.py", 1, 1, 1, 2)
    node, edge = Node("n1", "function", "f", loc), Edge("n1", "n2", "calls")
    for obj in (loc, node, edge):
        assert not hasattr(obj, "__dict__")
    assert edge._attributes is None and node._attributes is None
    # still behaves as a dict for callers
    assert edge.attributes == {} and node.attributes == {}
    edge.attributes["position"] = 2
    assert edge.to_dict()["attributes"] == {"position": 2}


# ── disk cache and enhancer seam ───────────────────────────────────

@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    src = tmp_path / "proj"
    src.mkdir()
    (src / "a.py").write_text("def alpha():\n    return 1\n\ndef caller():\n    alpha()\n")
    (src / "b.py").write_text("def beta():\n    return 2\n")
    ZiyaASTEnhancer(ast_resolution="medium")._process_directory(
        str(src), lambda p: False, 15)
    return src


def test_cache_on_disk_is_version_3_compact(project):
    assert dc.CACHE_VERSION == 3
    entries = dc.load_cache(str(project))
    assert set(entries) == {str(project / "a.py"), str(project / "b.py")}
    entry = entries[str(project / "a.py")]["ast"]
    assert set(entry) == {"m", "t", "a", "n", "e"}
    assert all(isinstance(r[0], int) and isinstance(r[1], int) for r in entry["e"])


def test_queries_work_on_an_index_hydrated_from_disk(project):
    e = ZiyaASTEnhancer(ast_resolution="medium")
    assert e._hydrate_from_cache(dc.load_cache(str(project))) == 2
    qe = e.query_engines["project"]
    defs = [n for n in qe.find_definitions("alpha") if n.node_type == "function"]
    assert [(n.source_location.file_path, n.source_location.start_line) for n in defs] == \
        [(str(project / "a.py"), 1)]
    # edge-based lookup: proves edge endpoints were remapped with the nodes
    calls = [edge for edge in qe.edge_type_index.get("calls", [])
             if edge.target_id == defs[0].node_id]
    assert len(calls) == 1
    assert [c.source_location.start_line for c in qe.get_function_calls("alpha")] == [5]
    scopes = qe._get_containing_scopes(calls[0].source_id)
    assert [s.name for s in scopes][0] == "caller"


def test_per_file_engines_are_built_on_first_use(project):
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e._hydrate_from_cache(dc.load_cache(str(project)))
    a = str(project / "a.py")
    assert len(e.query_engines) == 1, "only the project engine is built up front"
    assert a in e.query_engines
    engine = e.query_engines.get(a)
    assert engine.ast is e.ast_cache[a]
    assert e.query_engines[a] is engine and len(e.query_engines) == 2
    assert e.query_engines.get(str(project / "nope.py")) is None
    assert str(project / "nope.py") not in e.query_engines


def test_unusable_cache_entry_is_reparsed_not_dropped(project):
    entries = dc.load_cache(str(project))
    entries[str(project / "a.py")]["ast"] = {"nodes": {}, "edges": []}  # v1 shape
    dc.save_cache(str(project), entries)
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e._process_directory(str(project), lambda p: False, 15)
    assert {n.name for n in e.ast_cache[str(project / "a.py")].nodes.values()} >= {"alpha", "caller"}
    assert set(dc.load_cache(str(project))[str(project / "a.py")]["ast"]) == {"m", "t", "a", "n", "e"}


def test_save_writes_entry_by_entry(project, monkeypatch):
    entries = dc.load_cache(str(project))

    def boom(*a, **k):
        raise AssertionError("whole-document json.dump used")

    monkeypatch.setattr(dc.json, "dump", boom)
    dc.save_cache(str(project), entries)
    assert dc.load_cache(str(project)) == entries


# ── shared attributes ──────────────────────────────────────────────

REFS = "def f(a, b, c):\n    return g(a) + g(b) + g(c) + a + b + c\n"


def test_identical_attributes_are_stored_once_per_file():
    ast = _parse(src=REFS)
    loads = [n for n in ast.nodes.values() if n.attributes == {"context": "Load"}]
    assert len(loads) >= 6
    compact = json.loads(json.dumps(ast.to_compact()))
    assert compact["a"].count({"context": "Load"}) == 1
    assert len(compact["a"]) < len(ast.nodes) / 2
    back = UnifiedAST.from_compact(compact)
    assert _shape(back) == _shape(ast)
    shared = [n.attributes for n in back.nodes.values() if n.attributes == {"context": "Load"}]
    assert len(shared) == len(loads) and all(a is shared[0] for a in shared)
    # saving an index that was loaded keeps the table small
    assert len(back.to_compact()["a"]) == len(compact["a"])


def test_shared_attributes_are_read_only_and_a_node_can_be_given_its_own():
    back = UnifiedAST.from_compact(json.loads(json.dumps(_parse(src=REFS).to_compact())))
    one, two = [n for n in back.nodes.values() if n.attributes == {"context": "Load"}][:2]
    for write in (lambda d: d.__setitem__("x", 1), lambda d: d.update(x=1),
                  lambda d: d.pop("context"), lambda d: d.setdefault("x", 1), lambda d: d.clear()):
        with pytest.raises(TypeError):
            write(one.attributes)
    assert two.attributes == {"context": "Load"}
    one.attributes = {**one.attributes, "x": 1}
    assert one.attributes == {"context": "Load", "x": 1} and two.attributes == {"context": "Load"}
    # still an ordinary dict to readers
    assert repr(two.attributes) == "{'context': 'Load'}"
    assert json.dumps(two.attributes) == '{"context": "Load"}'
    assert isinstance(two.attributes, dict) and two.attributes.get("nope", 7) == 7


def test_equal_but_differently_typed_values_are_not_merged():
    ast = UnifiedAST()
    ast.set_metadata("file_path", "/p/a.py")
    for i, v in enumerate([1, True, 1.0, "1", None, 0, False]):
        ast.add_node("variable", f"v{i}", SourceLocation("/p/a.py", i + 1, 1, i + 1, 2), {"k": v})
    a = ast.add_node("call", "c", SourceLocation("/p/a.py", 9, 1, 9, 2), {"params": [{"name": "x"}]})
    b = ast.add_node("call", "c", SourceLocation("/p/a.py", 10, 1, 10, 2), {"params": [{"name": "x"}]})
    ast.add_edge(a, b, "argument", {"position": 0})
    ast.add_edge(b, a, "argument", {"position": False})
    back = UnifiedAST.from_compact(json.loads(json.dumps(ast.to_compact())))
    assert _shape(back) == _shape(ast)
    values = [n.attributes["k"] for n in back.nodes.values() if n.node_type == "variable"]
    assert [type(v) for v in values] == [int, bool, float, str, type(None), int, bool]


# ── streaming hydration, no disk read on a live index ──────────────

def test_indexing_never_holds_the_whole_parsed_cache(project, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the whole cache was parsed into one dict")

    monkeypatch.setattr(dc, "load_cache", boom)
    seen = []
    real = dc.iter_cache
    monkeypatch.setattr(dc, "iter_cache", lambda root: (seen.append(p) or (p, e) for p, e in real(root)))
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e._process_directory(str(project), lambda p: False, 15)
    assert sorted(seen) == [str(project / "a.py"), str(project / "b.py")]
    assert {n.name for n in e.project_ast.nodes.values()} >= {"alpha", "beta", "caller"}


def test_reindex_of_a_live_index_does_not_read_the_disk_cache(project, monkeypatch):
    import time
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e._process_directory(str(project), lambda p: False, 15)
    kept = e.ast_cache[str(project / "b.py")]
    before = dc.load_cache(str(project))

    def boom(*a, **k):
        raise AssertionError("disk cache read for an index already in memory")

    monkeypatch.setattr(dc, "iter_cache", boom)
    time.sleep(0.02)
    (project / "a.py").write_text("def gamma():\n    return 3\n")
    e._process_directory(str(project), lambda p: False, 15)
    assert e.ast_cache[str(project / "b.py")] is kept, "unchanged file not re-parsed"
    assert "gamma" in {n.name for n in e.project_ast.nodes.values()}
    assert "alpha" not in {n.name for n in e.project_ast.nodes.values()}
    after = dc.load_cache(str(project))
    assert after[str(project / "b.py")] == before[str(project / "b.py")], "unchanged entry rewritten intact"
    assert after[str(project / "a.py")] != before[str(project / "a.py")]
    fresh = ZiyaASTEnhancer(ast_resolution="medium")
    assert fresh._hydrate_from_cache(after) == 2
    assert "gamma" in {n.name for n in fresh.project_ast.nodes.values()}


def test_truncated_cache_serves_the_entries_before_the_damage(tmp_path, monkeypatch):
    import gzip
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = str(tmp_path / "proj")
    entries = {f"/p/f{i}.py": {"mtime": 1.0, "size": i, "ast": {"pad": "x" * 200}} for i in range(10)}
    dc.save_cache(root, entries)
    path = dc._cache_path(root)
    text = gzip.open(path, "rt", encoding="utf-8").read()
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(text[: len(text) * 6 // 10])
    got = dict(dc.iter_cache(root))
    assert 0 < len(got) < 10 and all(entries[k] == v for k, v in got.items())
    assert dc.load_cache(root) == {}, "load_cache stays all-or-nothing"


# ── edge adjacency built on use ────────────────────────────────────

def test_per_node_edge_lists_are_not_built_for_ordinary_queries(project):
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e._hydrate_from_cache(dc.iter_cache(str(project)))
    qe = e.query_engines["project"]
    a = str(project / "a.py")
    ctx = qe.get_context_for_location(a, 5, 5)
    assert (ctx["type"], ctx["name"]) == ("call", "alpha")
    assert [s["name"] for s in ctx["scopes"]] == ["caller", "a"]
    assert qe.get_function_calls("alpha") and qe.get_dependencies(a) == []
    assert qe.generate_summary(a)["type_counts"]["function"] == 2
    assert "incoming_edges" not in vars(qe) and "outgoing_edges" not in vars(qe)
    # still available, in the same shape, to anything that asks
    caller = [n for n in qe.find_definitions("caller") if n.node_type == "function"][0]
    assert [x.edge_type for x in qe.outgoing_edges[caller.node_id]] == ["contains"]
    assert [x.source_id for x in qe.incoming_edges[caller.node_id]] == \
        [n.node_id for n in qe.find_definitions("a") if n.node_type == "module"]
    assert qe.find_patterns({"node_type": "function", "name": "caller",
                             "children": [{"node_type": "call", "name": "alpha"}]})
