"""The retained-result store is bounded and inheritance copies no bytes.

Reported 2026-12-07: 11 GB under ~/.ziya/tool_results on one machine.  The
store had no size limit of any kind, and every handoff-style child took a
full re-encrypted copy of its parent's whole snapshot.

Real ALE and real files (the fixture of test_tool_result_store.py).  Each
"is evicted" / "is not readable" assertion is paired with a read that works.
"""
import asyncio
import json
import os

import pytest

from app.utils import retained_result_presentation as rp
from app.utils import tool_result_store as store
from tests.test_tool_result_store import case, retain  # noqa: F401 -- case is a fixture


def _path(owner, receipt):
    return store._dir(owner) / (receipt['handle'] + '.json')


def _as(owner):
    from app.context import set_conversation_id
    set_conversation_id(owner)


def _physical_bytes():
    seen = {}
    for p in store._root().glob('*/tr-*.json'):
        st = p.stat()
        seen[(st.st_dev, st.st_ino)] = st.st_size
    return sum(seen.values())


def _age(owner, receipt, seconds):
    p = _path(owner, receipt)
    st = p.stat()
    os.utime(p, (st.st_atime, st.st_mtime - seconds))


# ── inheritance without copying bytes ────────────────────────────────────

def test_a_handoff_chain_shares_one_stored_copy_and_keeps_the_guarantees(case):
    kept = [retain(case, f'RESULT_{i} ' + 'x' * 50_000) for i in range(3)]
    before = _physical_bytes()
    assert store.inherit('parent', 'next', None, handoff=True, seal=True) == {'status': 'available'}
    later = retain(case, 'AFTER_THE_HANDOFF')
    assert store.inherit('next', 'third', None, handoff=True, seal=True) == {'status': 'available'}
    for r in kept:
        assert _path('next', r).samefile(_path('parent', r))
        assert _path('third', r).samefile(_path('parent', r))
        ref = _path('third', r).with_suffix('.ref').read_bytes()
        assert store.is_encrypted(ref) and b'third' not in ref and len(ref) < 2_000
    # Three owners hold 150 KB each; the disk holds it once (plus `later`).
    assert _physical_bytes() - _path('parent', later).stat().st_size == before
    _as('third')
    page = store.read_page(kept[0]['handle'])
    assert page['text'].startswith('RESULT_0 ')
    assert (page['created_at'], page['expires_at']) == (kept[0]['created_at'], kept[0]['expires_at'])
    with pytest.raises(store.RetainedResultError):          # produced after the snapshot
        store.read_page(later['handle'])
    store.delete_owner('parent', preserve_moved=False)
    store.delete_owner('next', preserve_moved=False)
    store.cleanup()
    assert [store.read_page(r['handle'])['text'][:8] for r in kept] == ['RESULT_0', 'RESULT_1', 'RESULT_2']


def test_the_reference_is_what_grants_a_linked_record(case):
    a, b = retain(case, 'ALPHA'), retain(case, 'BETA')
    store.inherit('parent', 'child', [a['handle']])
    _as('child')
    assert store.read_page(a['handle'])['text'] == 'ALPHA'            # control
    # A bare link to another owner's record is not a grant.
    os.link(_path('parent', b), _path('child', b))
    with pytest.raises(store.RetainedResultError, match='ownership'):
        store.read_page(b['handle'])
    # A reference cannot be moved to another record.
    ref_a = _path('child', a).with_suffix('.ref')
    _path('child', b).with_suffix('.ref').write_bytes(ref_a.read_bytes())
    with pytest.raises(store.RetainedResultError):
        store.read_page(b['handle'])
    # Without its reference the first is not readable either.
    ref_a.unlink()
    with pytest.raises(store.RetainedResultError, match='ownership'):
        store.read_page(a['handle'])
    _as('parent')
    assert store.read_page(b['handle'])['text'] == 'BETA'             # the source is untouched


def test_a_filesystem_without_hard_links_gets_a_copy(case, monkeypatch):
    r = retain(case, 'COPIED_INSTEAD')

    tried = []

    def no_links(*_a, **_k):
        tried.append(1)
        raise OSError('links not supported')

    monkeypatch.setattr(store.os, 'link', no_links)
    assert store.inherit('parent', 'child', None, handoff=True) == {'status': 'available'}
    assert tried                                                    # control: a link was attempted
    assert not _path('child', r).samefile(_path('parent', r))
    assert not list(store._dir('child').glob('*.ref'))
    _as('child')
    assert store.read_page(r['handle'])['text'] == 'COPIED_INSTEAD'


def test_deleting_a_run_keeps_what_a_conversation_inherited_from_it(case, monkeypatch):
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {'run_id': 'r1'})
    r = store.retain('FROM_THE_RUN', project_root=str(case[0]), conversation_id=None,
                     tool_use_id='t', tool_name='probe')
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {})
    store.inherit('run:r1', 'chat1', [r['handle']])
    assert _path('chat1', r).samefile(_path('run:r1', r))             # a link, not a copy
    store.cleanup(run_id='r1')
    store.cleanup()
    _as('chat1')
    assert store.read_page(r['handle'])['text'] == 'FROM_THE_RUN'


def test_spawned_handoff_children_link_to_the_parents_snapshot(case):
    from app.utils import chat_spawn
    r = retain(case, 'y' * 30_000)
    children = [{'id': f'kid{i}', 'lineageKind': 'handoff', 'branchedFrom': 'parent'} for i in range(4)]
    before = _physical_bytes()
    chat_spawn._inherit_retained(children)
    assert [c['_retainedResultsInheritance'] for c in children] == [{'status': 'available'}] * 4
    assert all(_path(c['id'], r).samefile(_path('parent', r)) for c in children)
    assert _physical_bytes() == before


# ── limits ───────────────────────────────────────────────────────────────

def test_a_result_over_the_per_result_limit_keeps_its_head_and_says_so(case, monkeypatch):
    monkeypatch.setattr(store, 'MAX_RESULT_BYTES', 12_000)
    monkeypatch.setattr(rp, 'reader_available', lambda tools=None: True)
    body = ''.join(f'line {i:05d} of the log\n' for i in range(1_000))[:17_000]
    text = 'é' * 3_000 + body                                         # 23,000 bytes
    live, receipt = rp.prepare_text(text, tool_name='probe', project_root=str(case[0]),
                                    conversation_id='parent')
    assert receipt['source_chars'] == 20_000 and receipt['total_chars'] == 9_000
    assert 'first 9000 of 20000 characters kept (over the per-result size limit)' in live
    assert _path('parent', receipt).stat().st_size < 16_000
    page = store.read_page(receipt['handle'], offset=6_000)
    assert page['eof'] is True and page['text'] == body[3_000:6_000]
    assert 'Only the first 9000 of 20000 characters were kept' in page['note']
    # Control: a result under the limit is whole and says nothing of it.
    small = retain(case, body[:11_000])
    assert 'source_chars' not in small and small['total_chars'] == 11_000
    assert 'kept' not in rp.receipt_line(small)


def test_an_owner_over_its_limit_loses_its_oldest_and_the_reader_is_told(case, monkeypatch):
    from app.mcp.tools.tool_result_tools import ToolResultReadTool
    first, second = retain(case, 'FIRST ' + 'a' * 4_000), retain(case, 'SECOND ' + 'b' * 4_000)
    _age('parent', first, 200)
    _age('parent', second, 100)
    other = retain(case, 'OTHER_OWNER ' + 'c' * 4_000, cid='bystander')
    size = _path('parent', first).stat().st_size
    monkeypatch.setattr(store, 'MAX_OWNER_BYTES', 2 * size + 100)
    third = retain(case, 'THIRD ' + 'd' * 4_000)
    assert not _path('parent', first).exists()
    with pytest.raises(store.RetainedResultError) as gone:
        store.read_page(first['handle'])
    assert str(gone.value) == store.EVICTED_MESSAGE
    shown = asyncio.run(ToolResultReadTool().execute(handle=first['handle']))
    assert shown == {'error': True, 'message': store.EVICTED_MESSAGE}
    assert store.read_page(second['handle'])['text'].startswith('SECOND')
    assert store.read_page(third['handle'])['text'].startswith('THIRD')
    _as('bystander')
    assert store.read_page(other['handle'])['text'].startswith('OTHER_OWNER')
    # The result just written is never the one evicted, even alone over the limit.
    monkeypatch.setattr(store, 'MAX_OWNER_BYTES', 10)
    lone = retain(case, 'LONE ' + 'e' * 4_000, cid='bystander')
    assert store.read_page(lone['handle'])['text'].startswith('LONE')
    with pytest.raises(store.RetainedResultError, match='size limit'):
        store.read_page(other['handle'])


def test_the_sweep_bounds_the_store_counting_shared_records_once(case, monkeypatch):
    old, mid = retain(case, 'OLD ' + 'a' * 4_000), retain(case, 'MID ' + 'b' * 4_000)
    new = retain(case, 'NEW ' + 'c' * 4_000, cid='other')
    _age('parent', old, 300)
    _age('parent', mid, 200)
    store.inherit('parent', 'heir', None, handoff=True)               # two more holds, no more bytes
    size = _path('parent', old).stat().st_size
    assert len(list(store._root().glob('*/tr-*.json'))) == 5
    # Five holds of ~4 KB, three stored records: a limit of three and a bit
    # evicts nothing.
    monkeypatch.setattr(store, 'MAX_STORE_BYTES', 3 * size + 300)
    store.cleanup()
    assert len(list(store._root().glob('*/tr-*.json'))) == 5
    # Room for two: the oldest record goes, from every owner that held it.
    monkeypatch.setattr(store, 'MAX_STORE_BYTES', 2 * size + 300)
    store.cleanup()
    assert not _path('parent', old).exists() and not _path('heir', old).exists()
    for owner in ('parent', 'heir'):
        _as(owner)
        with pytest.raises(store.RetainedResultError) as gone:
            store.read_page(old['handle'])
        assert str(gone.value) == store.EVICTED_MESSAGE
        assert store.read_page(mid['handle'])['text'].startswith('MID')
    _as('other')
    assert store.read_page(new['handle'])['text'].startswith('NEW')


def test_limits_come_from_the_environment_and_zero_means_none(case, monkeypatch):
    from app.config.env_registry import REGISTRY
    for name in (store.RESULT_LIMIT_ENV, store.OWNER_LIMIT_ENV, store.STORE_LIMIT_ENV):
        assert name in REGISTRY
    monkeypatch.setattr(store, 'MAX_OWNER_BYTES', 10)
    monkeypatch.setattr(store, 'MAX_STORE_BYTES', 10)
    monkeypatch.setattr(store, 'MAX_RESULT_BYTES', 10)
    for name in (store.RESULT_LIMIT_ENV, store.OWNER_LIMIT_ENV, store.STORE_LIMIT_ENV):
        monkeypatch.setenv(name, '0')
    a, b = retain(case, 'a' * 5_000), retain(case, 'b' * 5_000)
    store.cleanup()
    assert [store.read_page(r['handle'])['total_chars'] for r in (a, b)] == [5_000, 5_000]
    monkeypatch.setenv(store.OWNER_LIMIT_ENV, '6000')                 # control: the variable is read
    c = retain(case, 'c' * 5_000)
    assert store.read_page(c['handle'])['total_chars'] == 5_000
    with pytest.raises(store.RetainedResultError, match='size limit'):
        store.read_page(a['handle'])


def test_the_sweep_removes_stray_references_and_old_eviction_markers(case, monkeypatch):
    r = retain(case, 'KEPT')
    store.inherit('parent', 'child', [r['handle']])
    directory = store._dir('child')
    stray = directory / ('tr-' + 'f' * 32 + '.ref')
    stray.write_bytes(_path('child', r).with_suffix('.ref').read_bytes())
    fresh, stale = directory / ('tr-' + 'a' * 32 + '.evicted'), directory / ('tr-' + 'b' * 32 + '.evicted')
    fresh.touch()
    stale.touch()
    os.utime(stale, (0, store.time.time() - 3_700))                   # the fixture's TTL is 3600 s
    store.cleanup()
    assert not stray.exists() and not stale.exists()
    assert fresh.exists() and _path('child', r).with_suffix('.ref').exists()
    _as('child')
    assert store.read_page(r['handle'])['text'] == 'KEPT'
