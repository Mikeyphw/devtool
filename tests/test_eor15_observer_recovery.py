"""Native observer retirement requires exact dispatch and journal proof."""
from __future__ import annotations

import copy
import hashlib
import os
from pathlib import Path
import select
import subprocess
import sys

import pytest

from devtool import delivery_session as ds
from devtool import observer_recovery as proof
from devtool.core_runtime import private_run_root
from devtool.execution_identity import command_digest
from devtool.launcher_v4_recovery import recover_package
from devtool.native_interruption import recover
from devtool.native_repository import identity
from devtool.run_recovery import plan, reconcile
from devtool.run_store import RunCatalog

RID = 'a' * 32


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'state'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'xdg-state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path/'xdg-data'))
    root = tmp_path/'repo'; root.mkdir()
    git(root, 'init', '-qb', 'main')
    git(root, 'config', 'user.name', 'Fixture')
    git(root, 'config', 'user.email', 'fixture@example.invalid')
    (root/'tracked').write_text('initial\n')
    git(root, 'add', '.'); git(root, 'commit', '-qm', 'base')
    git(root, 'checkout', '-qb', 'feature/observer')
    git(root, 'remote', 'add', 'origin', 'git@github.com:Fixture/Project.git')
    return root


def session(repo, *, existing_pr=False):
    saved = ds.start(repo)
    sid = saved['id']; sha = saved['head_sha']; branch = saved['head']
    push = f"{saved['repository']}:refs/heads/{branch}:{sha}"
    ds.record_intent(sid, 'push', push, approved=True)
    ds.confirm_intent(sid, 'push', push, {'head_sha': sha})
    key = hashlib.sha256(f"{saved['repository']}:main:{saved['repository']}:{branch}:{sha}".encode()).hexdigest()
    if not existing_pr:
        ds.record_intent(sid, 'pr_create', key, approved=True)
        ds.confirm_intent(sid, 'pr_create', key, {'head_sha': sha, 'pr_number': 51})
    ds.record_pr_observation(sid, {'number': 51, 'head_sha': sha, 'head': branch, 'base': 'main',
                                     'url': f"https://github.com/{saved['repository']}/pull/51"})
    return sid


def journal(sid):
    return ds._path(ds._state_root(identity=sid), sid)


def catalog(repo):
    return RunCatalog.open(private_run_root(repo), create=False)


def row_change(repo, fn):
    cat = catalog(repo); row = copy.deepcopy(cat.runs[RID]); fn(row); cat.add_run(row); cat.save()


def mutate_session(sid, fn):
    path = journal(sid); record = ds._read(path); fn(record); ds._write(path, record)


def observe_failure(repo, sid):
    ds.record_ci_observation(sid, {'state':'CHECKS_FAILED', 'checks_qualified':False,
        'source_sha':git(repo,'rev-parse','HEAD'), 'runs':[], 'required':['test']})


def argv(repo, sid):
    return ['--host','--repo',str(repo),'--no-clipboard','delivery','session','ci','--id',sid,
            '--checks','25','--interval','8']


@pytest.fixture(params=[False, True], ids=["created-pr", "existing-pr"])
def killed(repo, request):
    sid = session(repo, existing_pr=request.param)
    # Actual parser, RUN registration and dispatch; provider polling boundary
    # is replaced by a real durable observation and a controllable wait. No
    # remote access or mutation is performed in this isolated fixture.
    code = '''import os,sys,time
from devtool.cli import main
from devtool import delivery_github,delivery_session
from devtool.delivery_ci_policy import load_policy
from types import SimpleNamespace
import devtool.delivery_ci_policy as policies
policies.load_policy=lambda *a,**kw: SimpleNamespace(names=('test',),workflow_ids={'test':1},sha256='b'*64)
policies.check_requested=lambda *a:None
policies.assert_observation=lambda *a:None
def observe(sid,**kw):
 r=delivery_session.status(sid)
 delivery_session.record_ci_observation(sid,{'state':'CHECKS_FAILED','checks_qualified':False,'source_sha':r['head_sha'],'runs':[],'required':['test']})
 print('READY',flush=True)
 time.sleep(120)
delivery_github.observe_ci=observe
import devtool.cli as cli
cli._ensure_run_id=lambda a: sys.argv[1]
main(sys.argv[2:])
'''
    child = subprocess.Popen([sys.executable, '-u', '-B', '-c', code, RID, *argv(repo,sid)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([child.stdout], [], [], 30)[0], 'observer failed to reach dispatch'
        # Some CLI environments produce a line of status before polling.
        for _ in range(12):
            line = child.stdout.readline()
            if line.strip() == 'READY': break
            if not line: pytest.fail(child.stderr.read())
            assert select.select([child.stdout], [], [], 10)[0], line
        else: pytest.fail('observer fixture did not reach barrier')
        live = plan(repo, RID); assert live['classification'] == 'owner_live'
        child.kill(); child.wait(timeout=10)
        yield repo, sid
    finally:
        if child.poll() is None: child.kill()
        child.wait(timeout=10)
        child.stdout.close(); child.stderr.close()


def test_real_interrupted_observer_preserves_session_and_unknown_exit(killed):
    repo, sid = killed
    before = journal(sid).read_bytes(); original = copy.deepcopy(catalog(repo).runs[RID]); current = identity(repo)
    catalog_bytes = (private_run_root(repo)/'catalog.json').read_bytes()
    p = plan(repo,RID)
    assert p['classification'] == 'verified_interrupted_ci_observer', p
    assert p['observer_proof']['session_id'] == sid
    assert p['observer_proof']['ci_state'] == 'CHECKS_FAILED'
    assert p['observer_proof']['acceptance_inferred'] is False and p['retirement_eligible']
    assert recover(repo, approved=False)['run_ids'] == [RID]
    assert (private_run_root(repo)/'catalog.json').read_bytes() == catalog_bytes
    assert journal(sid).read_bytes() == before
    with pytest.raises(RuntimeError, match='plan changed'):
        reconcile(repo,RID,expected_plan_sha256='0'*64)
    out = recover(repo,approved=True,expected_run_id=RID,expected_plan_sha256=p['plan_sha256'])
    assert out['ready'] and not out['replay_authorized']
    assert out['actions'][0]['observer_proof'] == p['observer_proof']
    saved = catalog(repo).runs[RID]
    assert saved['status'] == 'interrupted' and saved['dispatch_state'] == 'reconciled-ci-observer'
    assert saved['native_recovery']['original_run'] == original
    assert saved['native_recovery']['exit_code_known'] is False and 'exit_code' not in saved
    assert journal(sid).read_bytes() == before and identity(repo)==current
    assert reconcile(repo,RID,expected_plan_sha256=p['plan_sha256'])['already_reconciled']
    assert recover(repo,approved=True)['actions']==[]


def test_successor_launcher_route_never_discovers_apply_scaffold(killed, monkeypatch):
    repo,sid=killed; source=identity(repo)
    def forbidden(*a,**kw): raise AssertionError('observer recovery must not look up an apply scaffold')
    monkeypatch.setattr('devtool.launcher_v4_recovery._scaffold_for_run', forbidden)
    manifest={'source':source}
    pending=recover_package(repo,manifest,{},source['source_tree'])
    assert not pending['ready'] and pending['run_ids']==[RID] and not pending['mutation_performed']
    result=recover_package(repo,manifest,{},source['source_tree'],approved=True)
    assert result['ready'] and not result['replay_authorized'] and result['next_action']=='apply'
    assert ds.status(sid)['ci']['state']=='CHECKS_FAILED'


@pytest.fixture
def synthetic(repo, request):
    """Canonical native record fixture with actual dead process identity."""
    from devtool.cli import build_parser, _register_cli_run_instance, _mark_cli_run_dispatched
    from devtool.process_identity import process_start_token
    sid=session(repo, existing_pr=getattr(request, "param", False)); raw=argv(repo,sid); args=build_parser().parse_args(raw)
    _register_cli_run_instance(args,raw,RID); _mark_cli_run_dispatched(args,RID)
    child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
    try:
        token=process_start_token(child.pid); assert token
    finally:
        child.kill(); child.wait(timeout=10)
    row_change(repo,lambda row:row.update(owner_pid=child.pid,owner_process_start=token))
    assert plan(repo,RID)['retirement_eligible']
    return repo,sid


@pytest.mark.parametrize('fault', ['other_command','operation','missing_binding','wrong_session','owner_missing',
                                   'intent','finished','foreign_repo','changed_source','dirty_source','competing_run',
                                   'session_corrupt','intent_unresolved','pr_mismatch','push_proof','check_unresolved',
                                   'session_event','session_wrong_worktree','symlink','fifo','legacy_unknown_producer'])
def test_refusal_without_catalog_mutation(synthetic,fault):
    repo,sid=synthetic
    def mutate(row):
        if fault=='other_command': row['command_id']='push'
        if fault=='operation': row['operation_id']='b'*32
        if fault=='missing_binding': row.pop('observation_binding')
        if fault=='wrong_session': row['observation_binding']['session_id']='b'*32
        if fault=='owner_missing': row['owner_process_start']=''
        if fault=='intent': row['transaction_intents']=['x']
        if fault=='finished': row['exit_code']=0
        if fault=='foreign_repo': row['repo_root']='/somewhere/else'
        if fault=='legacy_unknown_producer':
            row.pop('observation_binding'); row['execution_identity']={'native_stage':'native-source-bound-ci'}
    row_change(repo,mutate)
    if fault=='changed_source':
        (repo/'tracked').write_text('drift\n');git(repo,'add','.');git(repo,'commit','-qm','drift')
    if fault=='dirty_source': (repo/'tracked').write_text('dirty\n')
    if fault=='competing_run':
        cat=catalog(repo); other=copy.deepcopy(cat.runs[RID]);other['run_id']='b'*32;cat.add_run(other);cat.save()
    if fault=='session_corrupt': journal(sid).write_text('{}')
    if fault=='intent_unresolved': mutate_session(sid,lambda x:x['intents'][0].update(state='unresolved'))
    if fault=='pr_mismatch': mutate_session(sid,lambda x:x['pr'].update(number=99))
    if fault=='push_proof': mutate_session(sid,lambda x:x['intents'][0].update(evidence={'head_sha':'b'*40}))
    if fault=='check_unresolved': mutate_session(sid,lambda x:x.update(check_publications=[{'kind':'source','phase':'create_intent','attempt':1}]))
    if fault=='session_event': mutate_session(sid,lambda x:x['events'].append({'kind':'mutation_intent','at':ds._utc()}))
    if fault=='session_wrong_worktree': mutate_session(sid,lambda x:x.update(repo_root='/somewhere/else'))
    if fault in ('symlink','fifo'):
        path=journal(sid);path.unlink()
        if fault=='symlink':path.symlink_to(repo/'tracked')
        else:os.mkfifo(path,0o600)
    before=(private_run_root(repo)/'catalog.json').read_bytes()
    p=plan(repo,RID)
    assert not p['retirement_eligible'], (fault,p)
    with pytest.raises(RuntimeError,match='plan changed|unproven'):
        reconcile(repo,RID,expected_plan_sha256=p['plan_sha256'])
    assert (private_run_root(repo)/'catalog.json').read_bytes()==before


def test_session_poll_race_requires_new_plan(synthetic):
    repo,sid=synthetic; before=plan(repo,RID)
    observe_failure(repo,sid)
    after=plan(repo,RID)
    assert after['retirement_eligible'] and before['plan_sha256']!=after['plan_sha256']
    with pytest.raises(RuntimeError,match='plan changed'):
        reconcile(repo,RID,expected_plan_sha256=before['plan_sha256'])
    assert reconcile(repo,RID,expected_plan_sha256=after['plan_sha256'])['reconciled']


def legacy_row(repo,sid, *, wrong_digest=False, wrong_producer=False):
    runtime,(tree,cli)=next(iter(proof.REVIEWED_LEGACY.items()))
    def mutate(row):
        row.pop('observation_binding')
        row['execution_identity']={'schema':'devtool.execution-identity.v1','correlation_id':'c'*32,
            'package_sha256':'d'*64,'launcher_invocation_id':'f'*32,'runtime_commit':runtime,'runtime_tree':tree,
            'cli_sha256':cli if not wrong_producer else 'f'*64,'native_stage':'native-source-bound-ci',
            'command_sha256':command_digest(argv(repo,sid)) if not wrong_digest else 'e'*64}
    row_change(repo,mutate)


@pytest.mark.parametrize('fault',[None,'digest','producer','ambiguous'])
def test_legacy_exact_command_and_producer(synthetic,fault):
    repo,sid=synthetic
    legacy_row(repo,sid,wrong_digest=fault=='digest',wrong_producer=fault=='producer')
    if fault=='ambiguous': session(repo)
    p=plan(repo,RID)
    assert p['retirement_eligible'] is (fault is None),p
    if fault is None:
        assert p['observer_proof']['producer'] in proof.REVIEWED_LEGACY
        assert reconcile(repo,RID,expected_plan_sha256=p['plan_sha256'])['reconciled']


def test_recheck_under_session_lock(synthetic,monkeypatch):
    from contextlib import contextmanager
    repo,sid=synthetic; old=plan(repo,RID); real=ds._locked
    @contextmanager
    def change_before_lock(folder,**kw):
        # Simulate a cooperating writer finishing between review and lock.
        mutate_session(sid,lambda x:x.update(stage='OTHER'))
        with real(folder,**kw):yield
    monkeypatch.setattr(ds,'_locked',change_before_lock)
    with pytest.raises(RuntimeError,match='plan changed|unproven'):
        reconcile(repo,RID,expected_plan_sha256=old['plan_sha256'])
    assert catalog(repo).runs[RID]['status']=='running'


def test_catalog_change_invalidates_plan(synthetic):
    repo,sid=synthetic; before=plan(repo,RID)
    cat=catalog(repo);cat.add_run({'run_id':'c'*32,'status':'succeeded'});cat.save()
    assert plan(repo,RID)['retirement_eligible']
    with pytest.raises(RuntimeError,match='plan changed'):
        reconcile(repo,RID,expected_plan_sha256=before['plan_sha256'])


def test_native_interface_requires_exact_observer_review(synthetic,capsys):
    import json
    from devtool.native_interfaces import main
    repo,sid=synthetic; before=journal(sid).read_bytes()
    base=['--repo',str(repo)]
    assert main([*base,'recovery-plan','--run-id',RID])==0
    p=json.loads(capsys.readouterr().out)['data']
    assert main([*base,'recover-interruption','--yes'])==2
    data=json.loads(capsys.readouterr().out)
    assert data['refusal_code']=='RECOVERY_OBSERVER_EXACT_PLAN_REQUIRED'
    assert catalog(repo).runs[RID]['status']=='running'
    assert main([*base,'recover-interruption','--yes','--expected-run-id',RID,'--expected-plan-sha256',p['plan_sha256']])==0
    assert json.loads(capsys.readouterr().out)['data']['ready']
    assert journal(sid).read_bytes()==before


def test_contended_delivery_lock_does_not_wait(synthetic):
    repo,sid=synthetic; p=plan(repo,RID)
    with ds._locked(ds._state_root(identity=sid)):
        with pytest.raises(BlockingIOError):
            reconcile(repo,RID,expected_plan_sha256=p['plan_sha256'])
    assert catalog(repo).runs[RID]['status']=='running'
    assert reconcile(repo,RID,expected_plan_sha256=p['plan_sha256'])['reconciled']


@pytest.mark.parametrize('fault',['duplicate','hardlink','secret_state'])
def test_untrusted_journal_bytes_refused(synthetic,fault):
    repo,sid=synthetic; path=journal(sid)
    if fault=='duplicate':
        path.write_text(path.read_text().replace('"schema":','"schema":"duplicate", "schema":',1))
    elif fault=='hardlink': os.link(path,path.with_suffix('.link'))
    else:
        observe_failure(repo,sid)
        mutate_session(sid,lambda x:x['ci'].update(state='private-secret'))
    p=plan(repo,RID)
    assert not p['retirement_eligible'] and 'private-secret' not in str(p)


def test_observer_becoming_eligible_after_unlocked_review_refused(synthetic, monkeypatch):
    import devtool.run_recovery as recovery
    repo,sid=synthetic; reviewed=plan(repo,RID)
    # If the unlocked preview temporarily cannot prove the observer, the
    # subsequent exact plan must not authorize retirement without its lock.
    monkeypatch.setattr(recovery,'plan',lambda *a,**kw: {})
    with pytest.raises(RuntimeError,match='plan changed'):
        reconcile(repo,RID,expected_plan_sha256=reviewed['plan_sha256'])
    assert catalog(repo).runs[RID]['status']=='running'


REVIEWED_PR87 = ('043904c40434879f2ab319a9ee578b33261d0392',
                 '9cb89578f70d07e33db94e6b47c36789b1612715',
                 '0534f0dd10f7dc46d89235b721230d6af98c5a22d605d3859824ed71d9f01c9d')


@pytest.mark.parametrize('synthetic', [True], indirect=True)
@pytest.mark.parametrize('fault', [None, 'tree', 'cli', 'commit', 'digest', 'operation', 'stage',
                                   'missing_event', 'wrong_number', 'late_event', 'creation_event',
                                   'unresolved_creation', 'wrong_push', 'missing_push'])
def test_pr87_legacy_adopted_pr_recovery(synthetic, fault):
    repo, sid = synthetic
    runtime, tree, cli = REVIEWED_PR87
    def mutate(row):
        row.pop('observation_binding')
        row['execution_identity'] = {
            'schema': 'devtool.execution-identity.v1', 'correlation_id': 'c'*32,
            'package_sha256': 'd'*64, 'launcher_invocation_id': 'f'*32,
            'runtime_commit': 'e'*40 if fault == 'commit' else runtime,
            'runtime_tree': 'e'*40 if fault == 'tree' else tree,
            'cli_sha256': 'e'*64 if fault == 'cli' else cli,
            'native_stage': 'native-push' if fault == 'stage' else 'native-source-bound-ci',
            'command_sha256': 'e'*64 if fault == 'digest' else command_digest(argv(repo,sid)),
        }
        if fault == 'operation': row['operation_id'] = 'e'*32
    row_change(repo, mutate)
    def edit(record):
        events = record['events']
        if fault == 'missing_event':
            record['events'] = [e for e in events if e['kind'] != 'pr_observed']
        if fault == 'wrong_number':
            next(e for e in events if e['kind'] == 'pr_observed')['number'] = 52
        if fault == 'late_event':
            next(e for e in events if e['kind'] == 'pr_observed')['at'] = '2999-01-01T00:00:00+00:00'
        if fault == 'creation_event':
            events.append({'kind': 'mutation_confirmed', 'operation': 'pr_create',
                           'intent_id': 'e'*32, 'at': record['created_at']})
        if fault == 'unresolved_creation':
            record['intents'].append({'id': 'e'*32, 'operation': 'pr_create',
                                      'key_sha256': 'e'*64, 'state': 'unresolved'})
        if fault == 'wrong_push':
            record['intents'][0]['evidence'] = {'head_sha': 'e'*40}
        if fault == 'missing_push':
            record['intents'] = []
    mutate_session(sid, edit)
    before = journal(sid).read_bytes()
    original = copy.deepcopy(catalog(repo).runs[RID])
    p = plan(repo,RID)
    assert p['retirement_eligible'] is (fault is None), (fault,p)
    if fault is None:
        assert p['observer_proof']['producer'] == runtime
        assert p['observer_proof']['exit_code_known'] is False
        assert not p['observer_proof']['acceptance_inferred']
        assert reconcile(repo,RID,expected_plan_sha256=p['plan_sha256'])['reconciled']
        assert catalog(repo).runs[RID]['native_recovery']['original_run'] == original
        assert reconcile(repo,RID,expected_plan_sha256=p['plan_sha256'])['already_reconciled']
    else:
        assert catalog(repo).runs[RID] == original
    assert journal(sid).read_bytes() == before


def test_provider_adoption_records_observation_without_post(repo, monkeypatch):
    from devtool import delivery_github as github
    saved = ds.start(repo)
    sid, sha, branch = saved['id'], saved['head_sha'], saved['head']
    push = f"{saved['repository']}:refs/heads/{branch}:{sha}"
    ds.record_intent(sid, 'push', push, approved=True)
    ds.confirm_intent(sid, 'push', push, {'head_sha': sha})
    slug = saved['repository']
    item = {'number': 51, 'state': 'open',
            'head': {'sha': sha, 'ref': branch, 'label': f"{slug.split('/',1)[0]}:{branch}",
                     'repo': {'full_name': slug}},
            'base': {'ref': saved['base'], 'repo': {'full_name': slug}},
            'merge_commit_sha': None}
    monkeypatch.setattr(github, '_remote_head', lambda *a, **kw: sha)
    monkeypatch.setattr(github, 'pull_requests', lambda *a, **kw: [item])
    def no_post(*a, **kw):
        pytest.fail('Existing PR adoption attempted provider mutation')
    monkeypatch.setattr(github, '_github_request', no_post)
    result = github.pr(sid, yes=True, client=object())
    assert result['state'] == 'PR_VERIFIED' and not result['created_now']
    assert [i['operation'] for i in ds.status(sid)['intents']] == ['push']
    assert proof.snapshot(repo, sid, ds._utc())['pr_number'] == 51
