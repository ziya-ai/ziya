"""The dataset interface for spawned processes over HTTP (design/dataset-reuse.md §11; v3 T4 to T10).

A loopback HTTP server stands in for the route: it reads the body, verifies
the scope token with the ledger's ``scope.verify`` and calls
``dataset_api.handle``, which is all the FastAPI route will do.  Scripts
call it through the real ``ziya_dataset_client``, so the client and the
handler are tested across the wire, not each against a mock of the other.
"""
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

from app.utils import dataset_api as api, dataset_catalog  # noqa: E402
from app.utils.evidence import scope  # noqa: E402

PREFIX = "/api/datasets/v1/"


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _call(self, method):
        self.server.seen.append(dict(self.headers))
        path, _, query = self.path.partition("?")
        if not path.startswith(PREFIX):
            return self._reply(404, {"detail": "Not Found"})
        if method == "POST":
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._reply(*api.error("bad_request", "The body is not JSON."))
        else:
            from urllib.parse import parse_qsl
            body = dict(parse_qsl(query))
        payload = scope.verify(self.headers.get(scope.HEADER))
        self._reply(*api.handle(path[len(PREFIX):], body, payload, method=method,
                                check_job=self.server.check_job))

    def do_POST(self):
        self._call("POST")

    def do_GET(self):
        self._call("GET")


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    dataset_catalog._reset_for_tests()
    root = (tmp_path / "proj").resolve()
    root.mkdir()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.seen, srv.check_job = [], lambda payload: False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    token = scope.issue(str(root), {"conversation_id": "c1"})
    env = {"ZIYA_DATASET_URL": f"http://127.0.0.1:{srv.server_port}{PREFIX.rstrip('/')}",
           "ZIYA_LEDGER_SCOPE": token}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    yield root, srv, env
    srv.shutdown()
    dataset_catalog._reset_for_tests()


def client():
    sys.path.insert(0, api.client_dir())
    try:
        import ziya_dataset_client
        return ziya_dataset_client.ziya_datasets
    finally:
        sys.path.remove(api.client_dir())


def gen(root, day, ents, extra=None):
    """The request's fixture: one row per entity per minute of a UTC day (an hour here)."""
    rows = [{"entity": e, "ts": pd.Timestamp(day) + pd.Timedelta(minutes=m), "value": float(m)}
            for e in ents for m in range(60)]
    df = pd.DataFrame(rows, columns=["entity", "ts", "value"])
    if extra:
        df[extra] = 1
    p = root / f"out_{day}.parquet"
    df.to_parquet(p, index=False)
    return p


DEF = dict(key=["entity", "ts"], time_col="ts", entity_col="entity")


def test_t4_register_keyed_then_append_the_same_file(server):
    root, _srv, _env = server
    zd = client()
    p = gen(root, "2026-01-01", ["e1", "e2"])
    r = zd("register", path=str(p), name="t_minute", label="t.minute", **DEF)
    assert r == {"protocol": 1, "id": r["id"], "name": "t_minute", "row_count": 120, "keyed": True,
                 "created": True}
    a = zd("append", name="t_minute", path=str(p))
    assert a["protocol"] == 1 and a["rows_added"] == 0 and a["rows_replaced"] == 0
    assert a["rows_unchanged"] == 120 and a["changed"] is False and a["row_count"] == 120


def test_t5_t6_t7_missing_and_covers_over_the_wire(server):
    root, _srv, _env = server
    zd = client()
    p = gen(root, "2026-01-01", ["e1", "e2"])
    zd("append", name="t_minute", path=str(p), cover={"t0": "2026-01-01", "t1": "2026-01-02",
                                                       "entities": ["e1", "e2"]}, **DEF)
    m = zd("missing", name="t_minute", t0="2026-01-01", t1="2026-01-03", entities=["e1", "e2", "e3"])
    got = {tuple(g["entities"]): g["windows"] for g in m["missing"]}
    assert got == {("e1", "e2"): [["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]],
                   ("e3",): [["2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z"]]}
    q = gen(root, "2026-01-02", ["e1"])
    zd("append", name="t_minute", path=str(q),
       cover={"t0": "2026-01-02", "t1": "2026-01-03", "entities": ["e1", "e9"]}, remove_absent=False)
    m = zd("missing", name="t_minute", t0="2026-01-02", t1="2026-01-03", entities=["e9"])
    assert m["missing"] == []                                   # T6: a cover with no rows counts
    zd("append", name="t_minute", path=str(q),
       cover={"t0": "2026-01-02", "t1": "2026-01-03", "entities": ["e1"], "provisional": True})
    assert zd("missing", name="t_minute", t0="2026-01-02", t1="2026-01-03", entities=["e1"])["missing"]
    c = zd("coverage", name="t_minute")
    assert c["row_count"] == 180 and {p["partition"] for p in c["partitions"]} == {"2026-01-01", "2026-01-02"}


def test_t8_an_extra_column_is_409_and_changes_nothing(server):
    root, _srv, _env = server
    zd = client()
    zd("append", name="t_minute", path=str(gen(root, "2026-01-01", ["e1"])), **DEF)
    r = zd("append", name="t_minute", path=str(gen(root, "2026-01-02", ["e1"], extra="w")))
    assert r["error"]["code"] == "columns_differ" and "add_columns: true" in r["error"]["message"]
    assert zd("coverage", name="t_minute")["row_count"] == 60


def test_t9_search_finds_the_covering_dataset(server):
    root, _srv, _env = server
    zd = client()
    zd("append", name="t_minute", path=str(gen(root, "2026-01-01", ["e1", "e2"])), label="t.minute",
       cover={"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e1", "e2"]}, **DEF)
    s = zd("search", label="t.minute", t0="2026-01-01", t1="2026-01-03", entities=["e1", "e2"])
    (hit,) = s["hits"]
    assert hit["name"] == "t_minute" and hit["read_with"] == "t_minute"
    assert hit["covered"] == [{"entities": ["e1", "e2"],
                               "windows": [["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]]}]
    assert hit["missing"][0]["windows"] == [["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]]
    assert hit["covered_fraction"] == 0.5


def test_flat_fields_only_and_meta_nested_is_refused(server):
    root, _srv, _env = server
    zd = client()
    r = zd("register", path=str(gen(root, "2026-01-01", ["e1"])), name="t", meta={"key": ["entity"]})
    assert r["error"]["code"] == "bad_request" and "flat" in r["error"]["message"]
    r = zd("nonsense", name="t")
    assert r["error"]["code"] == "unknown_call"


def test_register_by_reference_over_http(server):
    root, _srv, _env = server
    zd = client()
    p = gen(root, "2026-01-01", ["e1"])
    r = zd("register", path=str(p), label="raw minute file", time_col="ts", entity_col="entity")
    assert r["keyed"] is False and r["created"] is True and r["row_count"] == 60
    again = zd("register", path=str(p))
    assert again["id"] == r["id"] and again["created"] is False and again["version"] == 2
    r = zd("register", path=str(p), cover={"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e1"]})
    assert r["error"]["code"] == "bad_request" and "key" in r["error"]["message"]


def test_the_client_sends_an_absolute_path_and_an_origin_and_ignores_proxies(server, monkeypatch):
    root, srv, _env = server
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")      # nothing listens there
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    zd = client()
    gen(root, "2026-01-01", ["e1"])
    monkeypatch.chdir(root)
    r = zd("append", name="t_minute", path="out_2026-01-01.parquet", **DEF)
    assert r["rows_added"] == 60, r
    assert srv.seen[-1]["Origin"].startswith("http://127.0.0.1:")


def test_t10_the_client_never_raises(server, monkeypatch):
    root, srv, env = server
    zd = client()
    monkeypatch.delenv("ZIYA_DATASET_URL")
    assert zd("missing", name="t") is None                      # no Ziya
    monkeypatch.setenv("ZIYA_DATASET_URL", "http://127.0.0.1:9/api/datasets/v1")
    assert zd("missing", name="t") is None                      # no answer
    monkeypatch.setenv("ZIYA_DATASET_URL", env["ZIYA_DATASET_URL"])
    monkeypatch.setenv("ZIYA_LEDGER_SCOPE", "forged.token")
    r = zd("missing", name="t")
    assert r["error"]["code"] == "bad_token"                    # refused: the reply, not an exception
    monkeypatch.setenv("ZIYA_DATASET_URL", env["ZIYA_DATASET_URL"].replace("/v1", "/v0"))
    assert zd("missing", name="t") is None                      # a reply it cannot read


def test_a_job_token_dies_with_its_job(server, monkeypatch):
    root, srv, _env = server
    zd = client()
    monkeypatch.setenv("ZIYA_LEDGER_SCOPE", scope.issue(str(root), {"job_id": "job_x"},
                                                        job_root=str(root)))
    srv.check_job = lambda payload: payload.get("job_id") == "job_x"
    r = zd("missing", name="t", t0="2026-01-01", t1="2026-01-02")
    assert r["error"]["code"] == "bad_token" and "job" in r["error"]["message"]
    srv.check_job = lambda payload: False
    assert zd("missing", name="t", t0="2026-01-01", t1="2026-01-02")["known"] is False


def test_a_job_append_is_recorded_so_its_exit_does_not_land_the_file_twice(server, monkeypatch):
    from app.utils import dataset_jobs as J
    root, _srv, _env = server
    zd = client()
    monkeypatch.setenv("ZIYA_LEDGER_SCOPE", scope.issue(str(root), {"job_id": "job_y"}, job_root=str(root)))
    p = gen(root, "2026-01-01", ["e1"])
    assert zd("append", name="t_minute", path=str(p), **DEF)["rows_added"] == 60
    assert J.appended_paths("job_y") == {str(p): "t_minute"}


def test_entity_sets_over_get(server):
    from app.utils import entity_sets as es
    root, _srv, _env = server
    es.save(str(root), "fleet", ["e1", "e2"])
    zd = client()
    r = zd("entity-sets/fleet", _method="GET", version=1)
    assert r["ids"] == ["e1", "e2"] and r["n"] == 2 and r["version"] == 1
    assert zd("entity-sets", _method="GET")["entity_sets"][0]["name"] == "fleet"
    assert zd("entity-sets/nope", _method="GET")["error"]["code"] == "unknown_entity_set"


def test_a_script_imports_the_client_from_its_python_path(server, tmp_path):
    root, _srv, env = server
    gen(root, "2026-01-01", ["e1"])
    script = root / "s.py"
    script.write_text("from ziya_dataset_client import ziya_datasets\n"
                      "r = ziya_datasets('append', name='t_minute', path='out_2026-01-01.parquet',"
                      " key=['entity','ts'], time_col='ts', entity_col='entity')\n"
                      "print(r['rows_added'])\n")
    child = api.with_client_path({k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
    child.update(env)
    out = subprocess.run([sys.executable, str(script)], cwd=root, env=child, capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "60"
    # The directory on the path holds only the client.
    assert sorted(p for p in os.listdir(api.client_dir()) if p != "__pycache__") == ["ziya_dataset_client.py"]


def test_a_job_envelope_names_its_job_and_outlives_the_shell_token(tmp_path, monkeypatch):
    import time
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    env = scope.build_job_envelope(str(root), "c1", job_id="job_z", max_runtime_s=24 * 3600)
    payload = scope.verify(env["token"])
    assert payload["job_id"] == "job_z" and payload["job_root"] == str(root)
    assert payload["exp"] - time.time() > 24 * 3600
    assert env["dataset_url"].endswith("/api/datasets/v1")
    assert api.env_for_child(env) == {"ZIYA_DATASET_URL": env["dataset_url"]}
    assert scope.provenance_from_scope(payload)["job_id"] == "job_z"
