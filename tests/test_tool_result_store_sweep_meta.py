"""The periodic sweep learns a result's age from a small sidecar, not by
decrypting the result.

Found 2026-12-07: ``cleanup`` called ``_load`` on every stored record every
30 minutes to read its creation time, expiry, owner and run, which reads
and decrypts the whole text.  On an 11 GB store that is 11 GB per sweep.

Real ALE and real files (the fixture of test_tool_result_store.py).
"""
import json
import os

import pytest

from app.utils import tool_result_store as store
from tests.test_tool_result_store import case, retain  # noqa: F401 -- case is a fixture


def _path(owner, receipt):
    return store._dir(owner) / (receipt['handle'] + '.json')


def _as(owner):
    from app.context import set_conversation_id
    set_conversation_id(owner)


@pytest.fixture
def reads(monkeypatch):
    """Every file the store decrypts, and every whole-record load."""
    seen = {'decrypted': [], 'loaded': []}
    real_decrypt, real_load = store._decrypt_json, store._load
    monkeypatch.setattr(store, '_decrypt_json',
                        lambda path: (seen['decrypted'].append(path), real_decrypt(path))[1])
    monkeypatch.setattr(store, '_load', lambda path: (seen['loaded'].append(path), real_load(path))[1])
    return seen


def test_the_sweep_expires_results_without_decrypting_them(case, reads, monkeypatch):
    now = store.time.time()
    monkeypatch.setattr(store.time, 'time', lambda: now)
    old = retain(case, 'OLD ' + 'a' * 200_000)
    monkeypatch.setattr(store.time, 'time', lambda: now + 3_000)
    young = retain(case, 'YOUNG ' + 'b' * 200_000, cid='other')
    monkeypatch.setattr(store.time, 'time', lambda: now + 3_700)      # the fixture's TTL is 3600 s
    store.cleanup()
    assert reads['loaded'] == []
    assert len(reads['decrypted']) == 2                               # control: both were examined
    assert {p.suffix for p in reads['decrypted']} == {'.meta'}
    assert all(p.suffix == '.meta' and p.stat().st_size < 1_000
               for p in reads['decrypted'] if p.exists())
    assert not _path('parent', old).exists()                          # expired, by its sidecar
    assert not list(store._root().glob('*/' + old['handle'] + '.*'))   # its sidecar went with it
    _as('other')
    assert store.read_page(young['handle'])['text'].startswith('YOUNG')


def test_the_sidecar_holds_no_text(case):
    r = retain(case, 'SECRET_SENTINEL ' + 'x' * 20_000)
    meta_path = _path('parent', r).with_suffix('.meta')
    raw = meta_path.read_bytes()
    assert store.is_encrypted(raw) and b'SECRET_SENTINEL' not in raw and b'parent' not in raw
    meta = json.loads(case[2].decrypt(raw))
    assert set(meta) == {'schema', 'handle', 'owner', 'project_root', 'run_id', 'created_at', 'expires_at'}
    assert (meta['owner'], meta['created_at'], meta['expires_at']) == ('parent', r['created_at'], r['expires_at'])
    assert meta_path.stat().st_mode & 0o777 == 0o600


def test_a_record_stored_before_sidecars_is_read_once_then_never_again(case, reads):
    r = retain(case, 'LEGACY')
    store.inherit('parent', 'child', None, handoff=True)
    for owner in ('parent', 'child'):
        _path(owner, r).with_suffix('.meta').unlink()                 # as an existing store has it
    reads['loaded'].clear()
    store.cleanup()
    assert sorted(reads['loaded']) == sorted([_path('parent', r), _path('child', r)])
    reads['loaded'].clear()
    store.cleanup()
    assert reads['loaded'] == []                                      # control above: it did load, once
    for owner in ('parent', 'child'):
        meta = json.loads(case[2].decrypt(_path(owner, r).with_suffix('.meta').read_bytes()))
        assert (meta['owner'], meta['run_id']) == (owner, None)
        _as(owner)
        assert store.read_page(r['handle'])['text'] == 'LEGACY'


def test_a_sidecar_from_another_owner_is_not_believed(case, reads, monkeypatch):
    # The run's own hold says run r1; the chat's inherited hold says no run,
    # which is what keeps it when the run is deleted.  The run's sidecar put
    # beside the chat's hold must not get the chat's result removed.
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {'run_id': 'r1'})
    r = store.retain('FROM_THE_RUN', project_root=str(case[0]), conversation_id=None,
                     tool_use_id='t', tool_name='probe')
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {})
    store.inherit('run:r1', 'chat1', [r['handle']])
    _path('chat1', r).with_suffix('.meta').write_bytes(_path('run:r1', r).with_suffix('.meta').read_bytes())
    reads['loaded'].clear()
    store.cleanup(run_id='r1')
    store.cleanup()
    assert reads['loaded'] == [_path('chat1', r)]                     # fell back to the record
    store.cleanup()
    assert reads['loaded'] == [_path('chat1', r)]                     # and repaired the sidecar
    _as('chat1')
    assert store.read_page(r['handle'])['text'] == 'FROM_THE_RUN'


def test_removal_takes_the_sidecar_and_the_sweep_takes_strays(case, monkeypatch):
    now = store.time.time()
    monkeypatch.setattr(store.time, 'time', lambda: now)
    gone = retain(case, 'EXPIRES')
    kept = retain(case, 'KEPT', cid='other')
    stray = store._dir('other') / ('tr-' + 'f' * 32 + '.meta')
    stray.write_bytes(_path('other', kept).with_suffix('.meta').read_bytes())
    os.utime(_path('other', kept).with_suffix('.meta'))               # no effect on age: not what is read
    monkeypatch.setattr(store.time, 'time', lambda: now + 10)
    _as('other')
    assert store.read_page(kept['handle'])['text'] == 'KEPT'
    monkeypatch.setattr(store, 'MAX_OWNER_BYTES', 10)
    newer = retain(case, 'NEWER')                                     # evicts `gone` from 'parent'
    assert not _path('parent', gone).with_suffix('.meta').exists()
    assert _path('parent', newer).with_suffix('.meta').exists()
    store.cleanup()
    assert not stray.exists()
    assert _path('other', kept).with_suffix('.meta').exists()


def test_a_sidecar_that_cannot_be_written_does_not_fail_the_retain(case, reads, monkeypatch):
    real_publish = store._publish

    def publish(path, payload, sync=True):
        if path.suffix == '.meta':
            raise OSError('disk full')
        real_publish(path, payload, sync)

    with monkeypatch.context() as mp:
        mp.setattr(store, '_publish', publish)
        r = retain(case, 'RETAINED_ANYWAY')
    assert not _path('parent', r).with_suffix('.meta').exists()
    assert store.read_page(r['handle'])['text'] == 'RETAINED_ANYWAY'
    reads['loaded'].clear()
    store.cleanup()
    assert reads['loaded'] == [_path('parent', r)]                    # read once, sidecar written
    assert _path('parent', r).with_suffix('.meta').exists()
