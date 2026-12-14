"""DT-20261209-03: bounded scoped discovery and safe observer refusals."""
from __future__ import annotations

import copy
import json

import pytest

from devtool import delivery_session as ds, observer_recovery as proof
from devtool.native_refusal import describe, typed_projection
from devtool.native_interfaces import main
from devtool.native_repository import identity
from devtool.launcher_v4_recovery import recover_package
from devtool.run_recovery import plan, reconcile
from devtool.xdg import state_roots
from test_eor15_observer_recovery import (RID, catalog, journal, legacy_row,
                                         repo, synthetic)  # noqa: F401


def extra(path, original, n, **fields):
    record = copy.deepcopy(original)
    record.update(id=f'{n:032x}', **fields)
    ds._write(path / (record['id'] + '.json'), record)


def test_large_global_inventory_real_legacy_recovery(synthetic):
    repo, sid = synthetic
    legacy_row(repo, sid)
    original = journal(sid).read_bytes()
    record = ds._read(journal(sid))
    folder = journal(sid).parent
    for n in range(1100):
        extra(folder, record, n, repository='Unrelated/Project' if n % 2 else record['repository'],
              head=record['head'] if n % 2 else 'other-branch')
    assert [s['id'] for s in ds.inventory(repo, limit=1)] == [sid]
    p = plan(repo, RID)
    assert p['retirement_eligible'] and p['observer_proof']['session_id'] == sid, p
    assert not p['replay_authorized'] and not p['observer_proof']['acceptance_inferred']
    assert reconcile(repo, RID, expected_plan_sha256=p['plan_sha256'])['reconciled']
    assert journal(sid).read_bytes() == original
    assert catalog(repo).runs[RID]['status'] == 'interrupted'
    assert 'exit_code' not in catalog(repo).runs[RID]
    # Later journal updates must also work beyond the old global 1024 bound.
    ds._write(journal(sid), record)
    assert journal(sid).read_bytes() == original


@pytest.mark.parametrize('fault,expected', [
    ('matching', 'DELIVERY_DELIVERY_INVENTORY_EXCEEDS_BOUNDED_SESSION_COUNT'),
    ('global', 'DELIVERY_INVENTORY_GLOBAL_BUDGET_EXHAUSTED'),
    ('entry', 'DELIVERY_INVENTORY_ENTRY_BUDGET_EXHAUSTED'),
    ('bytes', 'DELIVERY_INVENTORY_BYTE_BUDGET_EXHAUSTED'),
    ('duplicate', 'DELIVERY_CONFLICTING_CANONICAL_AND_LEGACY_DELIVERY_JOURNALS'),
    ('conflicting-scope', 'DELIVERY_CONFLICTING_CANONICAL_AND_LEGACY_DELIVERY_JOURNALS'),
    ('corruption', 'DELIVERY_DELIVERY_JOURNAL_INTEGRITY_MISMATCH'),
    ('scope', 'DELIVERY_INVENTORY_JOURNAL_SCOPE_INVALID'),
])
def test_inventory_refusal(repo, monkeypatch, fault, expected):
    saved = ds.start(repo)
    sid = saved['id']; folder = journal(sid).parent
    record = ds._read(journal(sid)); original = journal(sid).read_bytes()
    if fault in ('duplicate', 'conflicting-scope'):
        legacy = state_roots()[1] / 'delivery' / 'sessions'
        ds._directory(legacy, create=True)
        changed = copy.deepcopy(record)
        if fault == 'conflicting-scope':
            changed['repository'] = 'Unrelated/Project'
        ds._write(legacy / journal(sid).name, changed)
    elif fault == 'entry':
        (folder / 'nonjournal').touch()
        monkeypatch.setattr(ds, '_MAX_INVENTORY_ENTRIES', 1)
    elif fault == 'bytes':
        monkeypatch.setattr(ds, '_MAX_INVENTORY_BYTES', len(original) - 1)
    else:
        extra(folder, record, 1, **({'repository': 'Unrelated/Project'} if fault != 'matching' else {}))
        path = folder / (f'{1:032x}.json')
        if fault == 'global':
            monkeypatch.setattr(ds, '_MAX_INVENTORY_JOURNALS', 1)
        elif fault == 'corruption':
            obj = json.loads(path.read_text()); obj['head_sha'] = 'f'*40
            path.write_text(json.dumps(obj))
        elif fault == 'scope':
            obj = ds._read(path); obj['repository'] = None; ds._write(path, obj)
    with pytest.raises(ds.DeliverySessionError) as error:
        ds.inventory(repo, limit=1)
    assert error.value.diagnostic_code == expected
    assert (folder / (sid + ".json")).read_bytes() == original


@pytest.mark.parametrize('fault,expected', [
    ('global', 'DELIVERY_INVENTORY_GLOBAL_BUDGET_EXHAUSTED'),
    ('unknown', 'OBSERVER_NATIVE_EVIDENCE_UNAVAILABLE'),
    ('untrusted-observer', 'OBSERVER_NATIVE_EVIDENCE_UNAVAILABLE'),
    ('spoofed-code', 'OBSERVER_NATIVE_EVIDENCE_UNAVAILABLE'),
    ('unexpected', 'OBSERVER_NATIVE_EVIDENCE_UNAVAILABLE'),
    ('typed-observer', 'OBSERVER_LEGACY_PRODUCER_UNPROVEN'),
])
def test_refusal_survives_recovery_interfaces(synthetic, monkeypatch, capsys, fault, expected):
    repo, sid = synthetic; legacy_row(repo, sid)
    original = journal(sid).read_bytes(); before = copy.deepcopy(catalog(repo).runs[RID])
    if fault == 'global':
        extra(journal(sid).parent, ds._read(journal(sid)), 1, repository='Unrelated/Project')
        monkeypatch.setattr(ds, '_MAX_INVENTORY_JOURNALS', 1)
    else:
        def fail(*args, **kwargs):
            if fault == 'typed-observer':
                raise proof.ObserverRefusal('private-secret-path', code=expected)
            if fault == 'spoofed-code':
                raise proof.ObserverRefusal('OBSERVER_LEGACY_PRODUCER_UNPROVEN')
            if fault == 'unexpected':
                raise IndexError('private-secret-path')
            raise (proof.ObserverRefusal if fault == 'untrusted-observer' else RuntimeError)('private-secret-path')
        monkeypatch.setattr(proof, 'observe', fail)
    base = ['--repo', str(repo)]
    assert main([*base, 'recovery-plan', '--run-id', RID]) == 0
    response = capsys.readouterr().out; observed = json.loads(response)['data']
    assert observed['observer_refusal_code'] == expected
    assert observed['observer_diagnostic'] == describe(expected)
    assert not observed['retirement_eligible'] and not observed['replay_authorized']
    assert 'private-secret-path' not in response
    assert main([*base, 'recover-interruption', '--yes', '--expected-run-id', RID,
                 '--expected-plan-sha256', observed['plan_sha256']]) == 2
    response = capsys.readouterr().out; error = json.loads(response)
    assert error['refusal_code'] == expected and error['diagnostic'] == describe(expected)
    assert 'private-secret-path' not in response
    source = identity(repo)
    with pytest.raises(ValueError) as refusal:
        recover_package(repo, {'source': source}, {}, source['source_tree'], approved=True)
    assert typed_projection(refusal.value) == describe(expected)
    # Exercise the actual forward adapter and current reader with the real
    # recovery guard; isolate only package execution dispatch in this fixture.
    from devtool import launcher_v4 as ui, launcher_v4_native as native, launcher_v4_package as package
    from devtool.native_refusal import result_diagnostic
    from tests.test_launcher_v4_declarative import members
    monkeypatch.setattr(native, 'execute', lambda *a: recover_package(repo, {'source': source}, {}, source['source_tree']))
    raw = package.build_data(members(), protocol=package.PROJECT_SCHEMA)
    archive = repo.parent / 'adapter-package.zip'; archive.write_bytes(raw)
    result = repo.parent / 'adapter-result.json'
    args = ['diagnose', '--package', str(archive), '--sha256', package.sha(raw), '--repo', str(repo),
            '--runtime', str(repo.parent / 'runtime'), '--runtime-commit', '1'*40, '--runtime-tree', '2'*40]
    rc = native.main([*args, '--result', str(result)])
    receipt = ui._read_result(result, ui.parser().parse_args(args), rc)
    assert rc == 2 and receipt['ok'] is False
    assert result_diagnostic(receipt) == describe(expected)
    assert 'private-secret-path' not in result.read_text()
    assert expected in capsys.readouterr().err
    assert catalog(repo).runs[RID] == before and journal(sid).read_bytes() == original


def test_reviewed_successor_inventory_ignores_unrelated_journals(repo):
    from devtool.reviewed_merge_successor import _journal_rows
    source = identity(repo)
    saved = ds.start(repo, base_sha=source['source_sha'])
    path = journal(saved['id']); before = path.read_bytes(); record = ds._read(path)
    for n in range(1100):
        extra(path.parent, record, n, repository='Unrelated/Project')
    binding = {'repository': source['repository'], 'branch': source['branch'],
               'base_branch': 'main', 'base_commit': source['source_sha'],
               'upstream_commit': source['source_sha'], 'merge_commit': 'f'*40,
               'predecessor_pr': 51}
    assert _journal_rows(repo, binding, [path.parent])['id'] == saved['id']
    assert path.read_bytes() == before


def test_default_matching_inventory_exceeds_legacy_bound(repo):
    saved = ds.start(repo)
    path = journal(saved['id']); record = ds._read(path)
    for n in range(130):
        extra(path.parent, record, n)
    rows = ds.inventory(repo)
    assert len(rows) == 131 and len({row['id'] for row in rows}) == 131
    with pytest.raises(ds.DeliverySessionError) as failure:
        ds.inventory(repo, limit=128)
    assert failure.value.diagnostic_code == 'DELIVERY_DELIVERY_INVENTORY_EXCEEDS_BOUNDED_SESSION_COUNT'
