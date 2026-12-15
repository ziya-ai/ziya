"""The dataset interface for spawned processes, version 1 (design/dataset-reuse.md §11).

``handle(call, body, payload)`` is everything the HTTP routes do after
reading the body and verifying the scope token: it takes the tool's fields,
flat, under the same names, and returns ``(status, reply)``.  Every reply
carries ``"protocol": 1``; a refusal is ``{"protocol": 1, "error": {code,
message}}``.  The project comes from the token, never from the body.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from app.utils.logging_utils import logger

PROTOCOL = 1
MAX_BODY_BYTES = 8 * 1024 * 1024

_APPEND = ("name", "path", "records", "format", "cover", "remove_absent", "add_columns",
           "new_dataset", "key", "time_col", "entity_col", "partition", "label", "description",
           "producer")
_REGISTER = ("path", "name", "format", "label", "time_col", "entity_col", "covers",
             "description", "producer")
FIELDS: Dict[str, Tuple[str, ...]] = {
    "register": tuple(dict.fromkeys(_REGISTER + _APPEND)),
    "append": _APPEND,
    "coverage": ("name",),
    "missing": ("name", "t0", "t1", "entities"),
    "search": ("label", "columns", "t0", "t1", "entities", "limit"),
}
CALLS = tuple(FIELDS) + ("entity-sets",)

_STATUS = {"bad_token": 401, "path_refused": 403, "unknown_dataset": 404,
           "unknown_entity_set": 404, "unknown_call": 404, "columns_differ": 409,
           "definition_differs": 409, "cover_would_remove": 409, "conflicts_with_cover": 409,
           "similar_dataset": 409, "too_large": 413}


def error(code: str, message: str, **extra: Any) -> Tuple[int, Dict[str, Any]]:
    err = {"code": code, "message": message}
    err.update({k: v for k, v in extra.items() if v is not None})
    return _STATUS.get(code, 400), {"protocol": PROTOCOL, "error": err}


def _ok(reply: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    return 200, {"protocol": PROTOCOL, **reply}


def job_gone(payload: Dict[str, Any], *, now: Optional[float] = None) -> bool:
    """A job token whose job ended more than ``JOB_TOKEN_GRACE_S`` ago, or
    whose wrapper died (``lost``), is refused."""
    from app.utils.evidence.scope import JOB_TOKEN_GRACE_S
    job_id, root = payload.get("job_id"), payload.get("job_root") or payload.get("project_root")
    if not job_id:
        return False
    try:
        from app.jobs.manager import get_job_manager
        st = get_job_manager().get(str(job_id), str(root)).state()
    except Exception:  # noqa: BLE001 -- an unknown job is gone
        return True
    if st.get("state") == "running":
        return False
    if st.get("state") == "lost":
        return True
    ended = float(st.get("ended_at") or 0)
    return (now or time.time()) - ended > JOB_TOKEN_GRACE_S


def _job_outputs(payload: Dict[str, Any]) -> List[str]:
    """The outputs a job token's job was allowed to declare."""
    job_id, root = payload.get("job_id"), payload.get("job_root") or payload.get("project_root")
    if not job_id or not root:
        return []
    import json
    try:
        meta = json.loads((__import__("pathlib").Path(root) / ".ziya" / "jobs" / str(job_id)
                           / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [str(p) for p in meta.get("outputs") or []]


def allowed_prefixes_for(project_root: str) -> List[str]:
    """The absolute paths outside the project a call with this token may read
    (design/dataset-reuse.md §16): the token's project's write policy's safe
    paths, the user's approved external paths, and skill directories.  The
    project's own write policy, not the one the server happens to have
    loaded for another request."""
    out: List[str] = []
    try:
        from app.config.write_policy import get_write_policy_manager
        pol = get_write_policy_manager().get_effective_policy(project_root)
        for p in pol.get("safe_write_paths", []) or []:
            e = os.path.expanduser(str(p))
            if os.path.isabs(e):
                out.append(e)
    except Exception as e:  # noqa: BLE001 -- the project root alone is still allowed
        logger.debug(f"dataset_api: no write policy for {project_root}: {e}")
    try:
        from app.mcp.tools.fileio import _get_include_dir_prefixes
        out += _get_include_dir_prefixes()
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.utils.skill_resources import readable_skill_dirs
        out += list(readable_skill_dirs())
    except Exception:  # noqa: BLE001
        pass
    return out


def handle(call: str, body: Any, payload: Optional[Dict[str, Any]], *,
           allowed_prefixes: Optional[Iterable[str]] = None, method: str = "POST",
           check_job: Callable[[Dict[str, Any]], bool] = job_gone) -> Tuple[int, Dict[str, Any]]:
    """One call.  ``payload`` is the verified scope token (None: refused).
    ``allowed_prefixes`` None means the token's project's (``allowed_prefixes_for``)."""
    if not payload:
        return error("bad_token", "Missing, invalid or expired scope token "
                                  "(X-Ziya-Ledger-Scope). Run from a process Ziya started.")
    if payload.get("job_id") and check_job(payload):
        return error("bad_token", "This token's job has ended; a token dies with its job.")
    call = (call or "").strip("/")
    if call == "entity-sets" or call.startswith("entity-sets/"):
        return _entity_sets(call, body if isinstance(body, dict) else {}, payload)
    if call not in FIELDS:
        return error("unknown_call", f"No call {call!r}; the calls are {', '.join(CALLS)}.")
    if method != "POST":
        return error("bad_request", f"{call} is a POST.")
    if not isinstance(body, dict):
        return error("bad_request", "The body must be a JSON object of the tool's fields, flat.")
    unknown = sorted(set(body) - set(FIELDS[call]))
    if unknown:
        hint = (" Send the fields flat, as the tool takes them, not nested under meta."
                if "meta" in unknown else "")
        return error("bad_request", f"{call} has no field(s) {unknown}; its fields are "
                                    f"{', '.join(FIELDS[call])}.{hint}")
    root = payload["project_root"]
    prefixes = (allowed_prefixes_for(root) if allowed_prefixes is None
                else list(allowed_prefixes)) + _job_outputs(payload)
    owner = {k: payload[k] for k in ("run_id", "block_id", "iteration", "job_id") if payload.get(k)}
    conv = payload.get("conversation_id")
    from app.utils import dataset_keyed as K
    from app.utils.dataset_io import DatasetIOError
    try:
        if call in ("append", "register") and (call == "append" or body.get("key")):
            if call == "register" and body.get("covers") is not None and body.get("cover") is None:
                body = dict(body, cover=body.pop("covers"))
            reply = K.append(root, body.get("name"), allowed_prefixes=prefixes,
                             conversation_id=conv, owner=owner, via="http",
                             **{k: v for k, v in body.items() if k != "name"})
            if body.get("path") and payload.get("job_id"):
                from app.utils.dataset_jobs import record_append
                record_append(payload["job_id"], str(body["path"]), reply["name"])
            if call == "register":
                return _ok({"id": reply["id"], "name": reply["name"], "row_count": reply["row_count"],
                            "keyed": True, "created": reply["created"]})
            return _ok(reply)
        if call == "register":
            if not body.get("path"):
                return error("bad_request", "register needs path (absolute), or key and name to "
                                            "create a keyed dataset.")
            keyed_only = sorted(set(body) - set(_REGISTER))
            if keyed_only:
                return error("bad_request", f"{keyed_only} apply to a keyed dataset: send key "
                                            "(and name) to create one, or use append.")
            from app.utils import dataset_refs as R
            before = R.find_by_path(root, body["path"])
            meta = R.register(root, body["path"], conversation_id=conv, owner=owner,
                              allowed_prefixes=prefixes,
                              **{k: v for k, v in body.items() if k != "path"})
            return _ok({"id": meta["id"], "name": meta["name"], "row_count": meta["row_count"],
                        "keyed": False, "created": before is None, "version": meta["version"]})
        if call == "coverage":
            return _ok(K.coverage(root, body.get("name")))
        if call == "missing":
            return _ok(K.missing(root, body.get("name"), body.get("t0"), body.get("t1"),
                                 body.get("entities")))
        from app.utils.dataset_search import SearchError, search
        try:
            return _ok(search(root, **body))
        except SearchError as e:
            return error(e.code, str(e))
    except K.KeyedError as e:
        return error(e.code, str(e), **e.details)
    except DatasetIOError as e:
        return error(e.code, str(e))
    except Exception as e:  # noqa: BLE001 -- the caller gets the error, not a 500 page
        logger.warning(f"/api/datasets/v1/{call} failed: {e!r}")
        return 500, {"protocol": PROTOCOL, "error": {"code": "internal", "message": str(e)}}


def _entity_sets(call: str, query: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    from app.utils import entity_sets as es
    root = payload["project_root"]
    try:
        if call == "entity-sets":
            return _ok({"entity_sets": es.list_sets(root, limit=500)})
        name = call.split("/", 1)[1]
        version = query.get("version")
        rec = es.get(root, name, int(version) if version not in (None, "") else None)
        return _ok({"name": rec["name"], "version": rec["version"], "ids": rec["ids"],
                    "n": len(rec["ids"]), "sha256": rec["sha256"]})
    except es.EntitySetError as e:
        return error("unknown_entity_set", str(e))
    except (TypeError, ValueError) as e:
        return error("bad_request", str(e))


def env_for_child(envelope: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """The variables a spawned process gets for this interface, beside the ledger's."""
    if not envelope or not envelope.get("token"):
        return {}
    from app.utils.evidence.scope import dataset_url
    return {"ZIYA_DATASET_URL": str(envelope.get("dataset_url") or dataset_url())}


def client_dir() -> str:
    """The directory that holds only ``ziya_dataset_client.py``: appended to
    ``PYTHONPATH`` of every job and shell command."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "dataset_client")


def with_client_path(env: Dict[str, str]) -> Dict[str, str]:
    d = client_dir()
    parts = [p for p in (env.get("PYTHONPATH") or "").split(os.pathsep) if p]
    if d not in parts:
        parts.append(d)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env
