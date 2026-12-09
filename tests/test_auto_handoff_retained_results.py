"""An automatic handoff's continuation can read its predecessor's retained
tool results (app/utils/auto_handoff.py, hand_off).

Found 2026-12-07: _prepare wrote the continuation with
chat_spawn._write_children, which tells the chat-creation hook the retained
results were already inherited, and nothing had inherited them.  Every tr-
handle in the predecessor's transcript was unreadable from the continuation.
A handoff committed from the drawer and a handoff-style chat_spawn child
both inherit; this path alone did not.
"""
import os

import pytest

from app.utils import auto_handoff as ah
from app.utils import chat_spawn as sp
from app.utils import handoff_prelude as hp

from tests.test_auto_handoff import start
from tests.test_chat_spawn import _ask
from tests.test_server_turn import B, _disk, env, wait_done  # noqa: F401 -- env is a fixture


@pytest.fixture(autouse=True)
def _clean():
    sp._reset_for_tests()
    ah._reset_for_tests()
    hp.clear_pressure_cache()
    yield
    sp._reset_for_tests()
    ah._reset_for_tests()
    hp.clear_pressure_cache()


async def test_the_continuation_reads_its_predecessors_retained_results(env, tmp_path, monkeypatch):
    from app import context
    from app.plugins.interfaces import EncryptionPolicy
    from app.utils import encryption as enc
    from app.utils import tool_result_store as store
    _src, parent = env
    encryptor = enc.DataEncryptor()
    encryptor._policy = EncryptionPolicy(enabled=True)
    encryptor._kek, encryptor._kek_id = os.urandom(32), "auto-handoff-test"
    encryptor._keyring = enc.Keyring(tmp_path / "keyring.json")
    encryptor._initialized = True
    encryptor._generate_dek()
    monkeypatch.setattr(store, "get_encryptor", lambda: encryptor)
    project = tmp_path / "proj"
    project.mkdir()
    receipt = store.retain("FOUND_BEFORE_THE_HANDOFF", project_root=str(project),
                           conversation_id=parent, tool_use_id="t", tool_name="probe")
    _ask(parent)

    child = await ah.hand_off(parent, "context", start_turn=start())
    assert child is not None and child["id"] != parent      # control: the handoff happened
    await wait_done(child["id"])

    root_token = context._request_project_root.set(str(project))
    cid_token = context._request_conversation_id.set(child["id"])
    try:
        assert store.read_page(receipt["handle"])["text"] == "FOUND_BEFORE_THE_HANDOFF"
    finally:
        context._request_conversation_id.reset(cid_token)
        context._request_project_root.reset(root_token)
    assert _disk(B, child["id"])["_retainedResultsInheritance"] == {"status": "available"}
