"""Register files and append rows in the dataset store of the Ziya that started this script.

    ziya_datasets(call, **body) -> dict or None

POSTs ``body`` as JSON to ``$ZIYA_DATASET_URL/<call>``, with the header
``X-Ziya-Ledger-Scope: $ZIYA_LEDGER_SCOPE``, and returns the reply.  ``call``
is one of: register, append, coverage, missing, search.  ``ziya_datasets(
"entity-sets/<name>", _method="GET", version=2)`` reads a saved entity set.

The body of each call is the arguments of the tool of the same name, and the
reply is that tool's reply:

- ``missing``: ``name, t0, t1, entities`` -> ``{missing, covered, provisional,
  covered_fraction, known, id, name}``.
- ``search``: the arguments of ``dataset_search`` -> ``{total, hits}``; a hit
  carries ``covered``, ``missing`` and ``provisional`` like the reply above.
- ``append``: the arguments of ``dataset_append`` (``path`` or ``records``) ->
  ``{rows_added, rows_replaced, rows_removed, row_count, covers, ...}``.
- ``register``: ``path`` (and ``name``, ``label``) -> ``{id, name, row_count}``.
- ``coverage``: ``name`` -> what the dataset holds, per partition.

``covered``, ``missing`` and ``provisional`` are lists of ``{"entities": [...],
"windows": [[t0, t1], ...]}``.  A cover you send is ``{"t0", "t1",
"entities"}``: to record a fetch of a missing item, send one cover per window,
``{"t0": w[0], "t1": w[1], "entities": item["entities"]}``.  An empty
``missing`` list means nothing in the request has to be fetched.

- Returns None when there is no Ziya (ZIYA_DATASET_URL is not set) or it did
  not answer.
- Returns the reply when it did; a refused call is
  ``{"protocol": 1, "error": {"code", "message"}}``.
- Never raises: a reporting failure must not end the script.
- Sends an absolute path.
- Bypasses any HTTP proxy for the loopback address.

Ziya puts this file's directory on the Python path of every job and shell
command it starts.  A script meant to run elsewhere too imports it as::

    try:
        from ziya_dataset_client import ziya_datasets
    except ImportError:
        def ziya_datasets(call, **body):
            return None

Standard library only (design/dataset-reuse.md §11).
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

__all__ = ["ziya_datasets"]

PROTOCOL = 1
ENV_URL = "ZIYA_DATASET_URL"
ENV_SCOPE = "ZIYA_LEDGER_SCOPE"
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _origin(base):
    try:
        u = urllib.parse.urlsplit(base)
        return f"{u.scheme}://{u.netloc}"
    except ValueError:
        return "http://127.0.0.1"


def ziya_datasets(call, _method="POST", **body):
    """Call the dataset interface of the Ziya that spawned this process.

    None when there is none or it did not answer; else the reply, which is
    ``{"protocol": 1, "error": {"code", "message"}}`` when Ziya refused the
    call.  Never raises.
    """
    try:
        base = os.environ.get(ENV_URL)
        if not base:
            return None
        if isinstance(body.get("path"), (str, os.PathLike)) and str(body["path"]):
            body["path"] = os.path.abspath(os.fspath(body["path"]))
        url = base.rstrip("/") + "/" + str(call).lstrip("/")
        data = None
        if _method == "GET":
            if body:
                url += "?" + urllib.parse.urlencode(body)
        else:
            data = json.dumps(body, default=str).encode("utf-8")
        # The origin guard refuses a write with no Origin under
        # ZIYA_STRICT_ORIGIN=1 before it reads the token.
        req = urllib.request.Request(url, data=data, method=_method, headers={
            "Content-Type": "application/json",
            "Origin": _origin(base),
            "X-Ziya-Ledger-Scope": os.environ.get(ENV_SCOPE, ""),
        })
        try:
            with _OPENER.open(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                reply = json.load(e)
            except Exception:  # noqa: BLE001 -- a reply we cannot read is no answer
                return None
            return reply if isinstance(reply, dict) and "protocol" in reply else None
    except Exception:  # noqa: BLE001 -- never raises
        return None
