"""QRE38-HF01: real Git and native ledger checks, never acceptance grants."""
from __future__ import annotations

import copy
import json

import pytest

from devtool import milestone_ledger as m, milestone_roadmap as s
from tests.test_eor14_milestone_ledger import git, repo, row, enroll  # noqa: F401


def put(repo, path, data):
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(data)
    return path


def proof(repo, data, suffix='.source.txt'):
    sha = m.digest(data)
    path = s.proof_path(sha, suffix)
    put(repo, path, data)
    return {'path': path, 'sha256': sha}


def review(repo, subject):
    return proof(repo, s.canonical({'schema': s.REVIEW_SCHEMA, 'subject_sha256': s.pin(subject),
                                    'review_reference': 'review fixture', 'rationale': 'test only'}), '.json')


def edge(target, kind='IMPLEMENTATION', state='SOURCE_COMPLETE', typ='MILESTONE'):
    return {'target_type': typ, 'target': target, 'kind': kind, 'state': state, 'reason': 'fixture dependency'}


def definition(repo, *, deps=(), priority='HIGH', family='QRE', order=0):
    return {'family': family, 'priority': priority, 'owner_order': order,
            'requirements': [{'id': 'REQ01', 'source': proof(repo, b'Exact requirement bytes')}],
            'dependencies': list(deps)}


def event(repo, key, target, kind='DEFINE', **extra):
    result = dict(id=key, record='EOR15', milestone=target, kind=kind, reason='fixture review', **extra)
    result['review'] = review(repo, result)
    return result


def save(repo, doc):
    put(repo, m.LEDGER, s.canonical(doc))


def paths(repo):
    return git(repo, 'ls-files', '-m', '-o', '--exclude-standard').splitlines()


def migrated(repo):
    first = enroll(repo)
    old = (repo / m.LEDGER).read_bytes()
    migration = {'legacy_sha256': m.digest(old), 'legacy_record_count': 1}
    put(repo, s.legacy_path(migration), old)
    migration['review'] = review(repo, migration)
    second = row(repo, 'EOR15', None)
    second['roadmap'][0]['implementation'] = 'SOURCE_COMPLETE'
    for mid in ('QRE41', 'QRE42', 'QRE43', 'QRE44'):
        second['roadmap'].append({'id': mid, 'name': mid, 'implementation': 'PLANNED',
                                  'acceptance': 'PENDING', 'dependency': 'Review explicitly'})
    events = [event(repo, 'def-a', 'EOR14', definition=definition(repo)),
              event(repo, 'def-b', 'QRE41', definition=definition(repo, deps=[edge('EOR14')], priority='CRITICAL')),
              event(repo, 'def-c', 'QRE42', definition=definition(repo, deps=[edge('QRE41')], priority='HIGH')),
              event(repo, 'def-d', 'QRE43', definition=definition(repo, priority='HIGH', family='OTHER')),
              event(repo, 'def-e', 'QRE44', definition=definition(repo, deps=[edge('EXT', 'QUALIFICATION', 'QUALIFIED', 'EXTERNAL')]))]
    doc = {'schema': s.SCHEMA, 'records': [first, second], 'migration': migration, 'roadmap_events': events}
    save(repo, doc)
    return doc


def test_real_migration_and_read_only_plan(repo, capsys):
    doc = migrated(repo)
    base = git(repo, 'rev-parse', 'HEAD')
    plan = m.check(repo, commit_paths=paths(repo))['roadmap_plan']
    assert [item['id'] for item in plan['ready']] == ['QRE41', 'QRE43']
    assert plan['next'] is None and plan['dispatch_authorized'] is False
    assert {item['id'] for item in plan['blocked']} == {'QRE42', 'QRE44'}
    assert not plan['acceptance_verified'] and not plan['qualification_verified']
    payload = {path: (repo / path).read_bytes() for path in paths(repo)}
    assert m.check(repo, base=base, payload=payload)['roadmap_plan'] == plan
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'structured migration')
    head = git(repo, 'rev-parse', 'HEAD')
    assert m.check(repo, base=base, committed=True)['roadmap_plan'] == plan
    before = git(repo, 'status', '--porcelain')
    result = m.roadmap_plan(repo, commit=head)
    assert result['ledger_sha256'] == m.digest((repo / m.LEDGER).read_bytes())
    assert result['plan_sha256'] == s.pin({k:v for k,v in result.items() if k != 'plan_sha256'})
    assert m.main(['--repo', str(repo), '--base', head, '--plan']) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert git(repo, 'status', '--porcelain') == before
    assert m.parse(s.canonical(doc)) == doc
    # Historical v1 bytes remain independently readable, without claiming readiness.
    legacy = m.roadmap_plan(repo, commit=base)
    assert not legacy['ready'] and legacy['blocked'][0]['reasons'][0]['code'] == 'UNREVIEWED_LEGACY_DEPENDENCIES'


@pytest.mark.parametrize('fault', ['missing_archive', 'archive_drift', 'missing_review', 'review_drift',
                                  'bad_pin', 'cycle', 'missing_edge', 'duplicate_event', 'duplicate_definition',
                                  'alias_collision', 'drop_future', 'acceptance', 'unknown_field',
                                  'uncommitted_proof', 'wrong_migration', 'shared_credit_missing',
                                  'supersede_drops_requirement', 'stale_amendment', 'unreviewed_edge_removal'])
def test_migration_refusal(repo, fault):
    doc = migrated(repo)
    e = doc['roadmap_events']
    if fault == 'missing_archive': (repo / s.legacy_path(doc['migration'])).unlink()
    if fault == 'archive_drift': put(repo, s.legacy_path(doc['migration']), b'changed')
    if fault == 'missing_review': (repo / e[0]['review']['path']).unlink()
    if fault == 'review_drift': put(repo, e[0]['review']['path'], b'{}')
    if fault == 'bad_pin': e[0]['reason'] = 'unreviewed change'
    if fault == 'cycle': e[1] = event(repo, 'def-b', 'QRE41', definition=definition(repo, deps=[edge('QRE42')]))
    if fault == 'missing_edge': e[1] = event(repo, 'def-b', 'QRE41', definition=definition(repo, deps=[edge('UNKNOWN')]))
    if fault == 'duplicate_event': e.append(copy.deepcopy(e[0]))
    if fault == 'duplicate_definition': e.append(event(repo, 'duplicate', 'EOR14', definition=definition(repo)))
    if fault == 'alias_collision': e.append(event(repo, 'alias', 'QRE41', 'ALIAS', alias='QRE42'))
    if fault == 'drop_future': doc['records'][-1]['roadmap'].pop()
    if fault == 'acceptance': doc['records'][-1]['roadmap'][0]['acceptance'] = 'ACCEPTED'
    if fault == 'unknown_field': e[0]['extra'] = True
    if fault == 'wrong_migration': doc['migration']['legacy_record_count'] = 2
    if fault == 'shared_credit_missing':
        e.append(event(repo, 'credit', 'QRE43', 'CREDIT', provider_milestone='QRE41', requirement='REQ01',
                       provider_requirement='REQ01', evidence=proof(repo, b'No native evidence reference')))
    if fault == 'supersede_drops_requirement':
        doc['records'][-1]['roadmap'][2]['implementation'] = 'SUPERSEDED'
        e.append(event(repo, 'supersede', 'QRE41', 'SUPERSEDE', replacement='QRE43'))
    if fault == 'stale_amendment':
        e.append(event(repo, 'amend', 'QRE41', 'AMEND', definition=definition(repo),
                       previous_sha256='0'*64, retired_dependencies=[]))
    if fault == 'unreviewed_edge_removal':
        e.append(event(repo, 'amend', 'QRE41', 'AMEND', definition=definition(repo),
                       previous_sha256=s.pin(e[1]['definition']), retired_dependencies=[]))
    save(repo, doc)
    with pytest.raises((m.LedgerError, OSError)):
        m.check(repo, commit_paths=[m.LEDGER] if fault == 'uncommitted_proof' else paths(repo))


def append_record(repo, doc):
    result = copy.deepcopy(doc['records'][-1])
    result.update(milestone='QRE41', base=git(repo, 'rev-parse', 'HEAD'))
    doc['records'].append(result)
    return result


def test_append_and_no_downgrade(repo):
    doc = migrated(repo)
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'migrated')
    append_record(repo, doc)
    alias = event(repo, 'alias', 'QRE41', 'ALIAS', alias='SELECTIVE')
    alias['record'] = 'QRE41'; alias['review'] = review(repo, s.event_subject(alias))
    doc['roadmap_events'].append(alias)
    save(repo, doc)
    assert m.check(repo)['roadmap_plan']['aliases'] == {'SELECTIVE': 'QRE41'}
    removed = copy.deepcopy(doc); removed['roadmap_events'].pop(0); save(repo, removed)
    with pytest.raises(m.LedgerError): m.check(repo)
    save(repo, {'schema': m.SCHEMA, 'records': doc['records']})
    with pytest.raises(m.LedgerError): m.check(repo)


def test_reviewed_parallel_conflict(repo):
    doc = migrated(repo)
    other = copy.deepcopy(doc)
    other['roadmap_events'][0]['reason'] = 'Conflicting branch event'
    other['roadmap_events'][0]['review'] = review(repo, s.event_subject(other['roadmap_events'][0]))
    with pytest.raises(m.LedgerError):
        s.check_merge(doc, other, doc, lambda path: (repo / path).read_bytes())


def test_native_commit_and_package_preflight(repo):
    from devtool.launcher_v4_package import PackageError
    from tests.test_eor14_milestone_ledger import native_commit
    doc = migrated(repo)
    base = git(repo, 'rev-parse', 'HEAD')
    changes = paths(repo)
    payload = {path: (repo / path).read_bytes() for path in changes}
    manifest = {'source': {'source_sha': base}, 'inventory': []}
    assert m.review_package(repo, manifest, payload)['roadmap_plan']['dispatch_authorized'] is False
    damaged = dict(payload)
    damaged[doc['roadmap_events'][0]['review']['path']] = b'bad review'
    with pytest.raises(PackageError):
        m.review_package(repo, manifest, damaged)
    results = native_commit(repo, changes)
    assert all(r.returncode == 0 for r in results), [(r.name, r.output) for r in results]
    result = next(r.metadata['milestone_ledger'] for r in results if r.name == 'milestone-ledger-commit')
    assert result['head'] != base and result['committed_inventory'] is True
    assert result['roadmap_plan']['acceptance_verified'] is False
    assert git(repo, 'status', '--porcelain') == ''


def test_native_commit_refuses_bad_migration(repo):
    from tests.test_eor14_milestone_ledger import native_commit
    doc = migrated(repo)
    base = git(repo, 'rev-parse', 'HEAD')
    put(repo, s.legacy_path(doc['migration']), b'tampered archive')
    results = native_commit(repo, paths(repo))
    assert any(r.name == 'milestone-ledger' and r.returncode == 2 for r in results)
    assert not any(r.name == 'git-commit' for r in results)
    assert git(repo, 'rev-parse', 'HEAD') == base


def test_reviewed_amendment_and_credit_are_advisory(repo):
    doc = migrated(repo)
    events = doc['roadmap_events']
    previous = events[1]['definition']
    credit = proof(repo, b'Exact shared regression source, not a qualification receipt')
    doc['records'][-1]['regression'].append({**credit, 'scope': 'shared requirement source link'})
    events.append(event(repo, 'credit', 'QRE43', 'CREDIT', requirement='REQ01', provider_milestone='QRE41',
                        provider_requirement='REQ01', evidence=credit))
    amended = copy.deepcopy(previous)
    amended['dependencies'] = [edge('EOR14', 'QUALIFICATION', 'QUALIFIED')]
    events.append(event(repo, 'amend', 'QRE41', 'AMEND', definition=amended,
                        previous_sha256=s.pin(previous), retired_dependencies=previous['dependencies']))
    save(repo, doc)
    plan = m.check(repo)['roadmap_plan']
    assert plan['shared_credit'] == [{'id':'credit', 'source_link_current':True, 'qualification_verified':False}]
    assert 'QRE41' not in [item['id'] for item in plan['ready']]
    assert next(x for x in plan['blocked'] if x['id'] == 'QRE41')['reasons'][0]['code'] == 'INDEPENDENT_RECEIPT_REQUIRED'
    assert plan['dispatch_authorized'] is False


def test_reviewed_supersession_preserves_requirements_and_dependency(repo):
    doc = migrated(repo)
    events = doc['roadmap_events']
    # QRE43 must carry QRE41's exact obligations before replacing it.
    events[3] = event(repo, 'def-d', 'QRE43', definition=definition(repo, deps=[edge('EOR14')], family='OTHER'))
    doc['records'][-1]['roadmap'][2]['implementation'] = 'SUPERSEDED'
    events.append(event(repo, 'supersede', 'QRE41', 'SUPERSEDE', replacement='QRE43'))
    save(repo, doc)
    plan = m.check(repo)['roadmap_plan']
    assert plan['superseded'] == {'QRE41':'QRE43'}
    assert next(x for x in plan['blocked'] if x['id'] == 'QRE42')['reasons'][0]['resolved_target'] == 'QRE43'
    assert [x['id'] for x in plan['ready']] == ['QRE43']


def test_real_two_parent_structured_continuity(repo):
    from devtool.launcher_v4_package import MERGE_SUCCESSOR_SCHEMA
    doc = migrated(repo)
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'migration')
    migration_commit = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'switch', '-c', 'upstream')
    append_record(repo, doc)
    alias = event(repo, 'upstream-alias', 'QRE41', 'ALIAS', alias='SELECTIVE')
    alias['record'] = 'QRE41'; alias['review'] = review(repo, s.event_subject(alias))
    doc['roadmap_events'].append(alias)
    save(repo, doc)
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'upstream extension')
    upstream = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'switch', '-c', 'feature/merge', migration_commit)
    put(repo, 'independent.txt', b'Independent source')
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'independent source')
    base = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'merge', '--no-ff', '--no-commit', upstream)
    extra = copy.deepcopy(doc['records'][-1]); extra.update(milestone='QRE42', base=base)
    doc['records'].append(extra)
    save(repo, doc)
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'reviewed merge and append')
    merged = git(repo, 'rev-parse', 'HEAD')
    binding = {'schema': MERGE_SUCCESSOR_SCHEMA, 'repository':'example/devtool',
               'branch':'feature/merge', 'base_branch':'main', 'predecessor_pr':1}
    for key, commit in [('base',base),('upstream',upstream),('merge',merged)]:
        binding[key+'_commit'] = commit
        binding[key+'_tree'] = git(repo, 'rev-parse', commit+'^{tree}')
    assert m.reviewed_successor_continuity(repo, binding)['source_continuity'] is True
    # An actual committed successor that loses an upstream event must refuse.
    doc['roadmap_events'].pop(); save(repo, doc)
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'bad successor')
    binding['merge_commit'] = git(repo, 'rev-parse', 'HEAD')
    binding['merge_tree'] = git(repo, 'rev-parse', 'HEAD^{tree}')
    with pytest.raises(m.LedgerError, match='drops or changes roadmap event'):
        m.reviewed_successor_continuity(repo, binding)
