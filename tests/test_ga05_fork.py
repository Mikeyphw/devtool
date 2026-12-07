"""GA05: real Git graphs/worktrees and native journals; provider boundary fixtures."""
from __future__ import annotations
import hashlib
import json
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from devtool import ga05_fork as fork, delivery_session as ds, delivery_github as dg
from devtool import github_installations as gi, github_relationships as gr, github_app as app

_ACTUAL_LIVE_BRANCH = fork._live_branch


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True, stderr=subprocess.PIPE).strip()


def add(root, name, value):
    (root / name).write_text(value)
    git(root, 'add', name); git(root, 'commit', '-m', value)
    return git(root, 'rev-parse', 'HEAD')


@pytest.fixture
def graph(tmp_path, monkeypatch):
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path / 'private'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'legacy'))
    root = tmp_path / 'fork'; root.mkdir(); git(root, 'init', '-b', 'main')
    git(root, 'config', 'user.name', 'Fixture'); git(root, 'config', 'user.email', 'fixture@example.invalid')
    git(root, 'remote', 'add', 'origin', 'https://github.com/example/fork.git')
    base = add(root, 'shared', 'common'); git(root, 'branch', 'upstream')
    f = add(root, 'fork.txt', 'fork'); git(root, 'switch', 'upstream')
    u = add(root, 'upstream.txt', 'upstream'); git(root, 'switch', 'main')
    rows = {'example/fork': gi.RepositoryObservation('example/fork', 101, 'example', 11, 111, 11, 1,
              'base', 'selected', 'private', True, 'other/upstream', 202, 22, 'main', False, False,
              'SCOPED_APP_READ_VERIFIED'),
            'other/upstream': gi.RepositoryObservation('other/upstream', 202, 'other', 22, None, None, None,
              'public', 'public', 'public', False, None, None, None, 'main', False, False,
              'PUBLIC_ANONYMOUS_METADATA_ONLY')}
    commits = {'example/fork': f, 'other/upstream': u}
    def observe(registry, repo, branch):
        ob = rows[repo]; commit = commits[repo]
        return ob, dict(repository=ob.repository, repository_id=ob.repository_id, owner_id=ob.owner_id,
                        installation_id=ob.installation_id, app_id=ob.app_id, role=ob.role, branch=branch,
                        commit=commit, tree=git(root, 'rev-parse', commit+'^{tree}'), protected=True, default_branch='main')
    monkeypatch.setattr(fork, '_live_branch', observe)
    policy = tmp_path / 'policy.json'
    def policy_options(**overrides):
        nodes = [{k: getattr(ob, k) for k in ('repository','repository_id','owner_id','role','installation_id','visibility')} for ob in rows.values()]
        obj = {'schema': gr.SCHEMA,'policy_id':'w5-fixture','source_sha':commits['example/fork'],
               'repositories':nodes,'relations':[{'kind':'fork_of','source':'example/fork','target':'other/upstream','policy_ref':'policy/fork.json'}]}
        raw = json.dumps(obj).encode(); policy.write_bytes(raw)
        return {'registry_path':policy,'registry_sha256':hashlib.sha256(raw).hexdigest(),'upstream':'other/upstream',
                'fork_branch':'main','upstream_branch':'main','feature_branch':'feature/w5-sync',**overrides}
    return SimpleNamespace(root=root, base=base, f=f, u=u, rows=rows, commits=commits,
                           policy_options=policy_options, path=tmp_path)


def reviewed_merge(g):
    git(g.root, 'switch', '-c', 'reviewed'); git(g.root,'merge','--no-ff','-m','reviewed upstream',g.u)
    result = git(g.root,'rev-parse','HEAD'); git(g.root,'switch','main'); return result


def test_real_divergence_plan_and_native_idempotency(graph):
    g=graph; candidate=reviewed_merge(g)
    before=git(g.root,'worktree','list','--porcelain'); original=git(g.root,'show-ref')
    result=fork.inspect(g.root, **g.policy_options(candidate=candidate))
    assert result['disposition']=='DIVERGED' and (result['ahead'],result['behind'])==(1,1)
    assert result['merge_preview']['state']=='CLEAN'
    assert result['merge_preview']['tree']==git(g.root,'rev-parse',candidate+'^{tree}')
    assert result['fork_changes']==[{'path':'fork.txt','status':'A'}]
    assert result['upstream_changes']==[{'path':'upstream.txt','status':'A'}]
    assert git(g.root,'show-ref')==original and git(g.root,'worktree','list','--porcelain')==before
    assert not result['write_authorized'] and result['hosted_acceptance']=='PENDING'
    review=result['review']; path=g.path/'review.json'; path.write_bytes(fork.canonical(review))
    assert fork.load_review(path,result['review_sha256'])==review
    dest=g.path/'feature'; sessions=g.path/'sessions'
    with pytest.raises(fork.ForkRefused,match='PREPARE_APPROVAL_REQUIRED'):
        fork.prepare(g.root,dest,review,approved=False)
    assert not dest.exists()
    assert fork.prepare(g.root,dest,review,approved=True)['mutation_performed']
    assert not fork.prepare(g.root,dest,review,approved=True)['mutation_performed']
    assert git(g.root,'rev-parse','HEAD')==g.f and (g.root/'fork.txt').read_text()=='fork'
    assert git(dest,'rev-parse','HEAD')==candidate
    assert (dest/'fork.txt').exists() and (dest/'upstream.txt').exists()
    with pytest.raises(fork.ForkRefused,match='SESSION_APPROVAL_REQUIRED'):
        fork.start(dest,review,approved=False,state_root=sessions)
    r=fork.start(dest,review,approved=True,state_root=sessions)
    assert fork.start(dest,review,approved=True,state_root=sessions)['id']==r['id']
    assert ds.status(r['id'],state_root=sessions)['source_binding']=='matching'
    assert r['fork_review']==review
    with pytest.raises(ds.DeliverySessionError,match='reconciliation'):
        ds.start(dest,base='main',base_sha=g.f,state_root=sessions)
    with pytest.raises(ds.DeliverySessionError,match='scoped App'):
        dg.push(r['id'],yes=True,state_root=sessions)
    assert not ds.status(r['id'],state_root=sessions)['intents']


def test_conflict_preview_and_review_refusal(graph):
    g=graph
    f=add(g.root,'shared','fork edit'); git(g.root,'switch','upstream'); u=add(g.root,'shared','upstream edit'); git(g.root,'switch','main')
    g.commits.update({'example/fork':f,'other/upstream':u})
    result=fork.inspect(g.root, **g.policy_options())
    assert result['merge_preview']=={'state':'CONFLICTS','tree':None,'conflicts':['shared']}
    assert result['overlap']==['shared'] and result['review'] is None
    with pytest.raises(fork.ForkRefused,match='FAST_FORWARD_WOULD_LOSE_FORK_COMMITS'):
        fork.inspect(g.root, **g.policy_options(candidate=u))
    assert git(g.root,'status','--porcelain')==''


def test_remote_drift_and_review_digest(graph):
    g=graph; review=fork.inspect(g.root,**g.policy_options(candidate=reviewed_merge(g)))['review']
    dest=g.path/'feature'
    g.commits['other/upstream']=g.base
    with pytest.raises(fork.ForkRefused,match='REMOTE_REVIEW_DRIFT'):
        fork.prepare(g.root,dest,review,approved=True)
    assert not dest.exists()
    g.commits['other/upstream']=g.u
    g.rows['other/upstream']=replace(g.rows['other/upstream'],repository_id=999)
    with pytest.raises(fork.ForkRefused,match='REMOTE_REVIEW_UNAVAILABLE'):
        fork.prepare(g.root,dest,review,approved=True)
    assert not dest.exists()


def test_behind_sync_fast_forward_is_feature_only(graph):
    g=graph
    # Make upstream contain both existing tips without changing the fork main.
    g.commits['other/upstream']=reviewed_merge(g)
    result=fork.inspect(g.root,**g.policy_options())
    assert result['disposition']=='BEHIND' and result['review']['feature']['commit']==g.commits['other/upstream']
    assert fork.merge_binding(result['review']) is None
    assert git(g.root,'rev-parse','HEAD')==g.f


def test_contribution_requires_scoped_roles_and_upstream_ancestry(graph):
    g=graph; candidate=reviewed_merge(g)
    with pytest.raises(fork.ForkRefused,match='CONTRIBUTION_REQUIRES'):
        fork.inspect(g.root,**g.policy_options(mode='contribute',candidate=candidate))
    g.rows['example/fork']=replace(g.rows['example/fork'],role='head')
    g.rows['other/upstream']=replace(g.rows['other/upstream'],role='base',installation_id=222,
                   installation_account_id=22,app_id=2,evidence='SCOPED_APP_READ_VERIFIED')
    result=fork.inspect(g.root,**g.policy_options(mode='contribute',candidate=candidate))
    assert result['review']['mode']=='contribute' and fork.target(result['review'])['repository_id']==202
    assert fork.merge_binding(result['review']) is None
    with pytest.raises(fork.ForkRefused,match='CONTRIBUTION_MUST_INCLUDE'):
        fork.inspect(g.root,**g.policy_options(mode='contribute',candidate=g.f))


def session_fixture(g):
    # Fast-forward synchronization fixture (two immutable tips).
    g.commits['other/upstream']=reviewed_merge(g)
    review=fork.inspect(g.root,**g.policy_options())['review']
    dest=g.path/'feature'; sessions=g.path/'sessions'
    fork.prepare(g.root,dest,review,approved=True)
    record=fork.start(dest,review,approved=True,state_root=sessions)
    return record,sessions,dest


def app_transport(g, monkeypatch):
    # Real create-only Git mutation in a disposable local bare remote.
    # Scope and argv validation stay native; no actual App token is used.
    remote=g.path/'remote.git'; git(g.root,'init','--bare',str(remote))
    git(g.root,'push',str(remote),'refs/heads/main:refs/heads/main')
    calls=[]; issued=[]
    class Access:
        repository='example/fork'; repository_id=101; installation_id=111; app_id=1
        def __init__(self, capability): self.capability=capability
        def public_receipt(self):
            return {'mode':'app','repository':self.repository,'repository_id':self.repository_id,
                    'installation_id':self.installation_id,'app_id':self.app_id,'capability':self.capability}
    class Provider:
        def issue(self, repository, capability):
            assert repository=='example/fork'; issued.append(capability); return Access(capability)
    monkeypatch.setattr(app.AppInstallationProvider,'from_environment',lambda **kw:Provider())
    def transport(root, argv, credential, *, timeout, fork_review=None):
        app._check_git_argv(argv,credential.capability)
        if argv[0]=='push':
            assert fork_review is not None
            fork.verify_checkout(root,fork_review)
            fork.recheck(fork_review)
        calls.append(list(argv))
        safe=[str(remote) if part=='origin' else part for part in argv]
        return subprocess.run(['git','-C',str(root),*safe],capture_output=True,text=True,timeout=timeout)
    monkeypatch.setattr(app,'run_git_authenticated',transport)
    return remote,calls,issued,Access


def test_native_create_only_push_and_no_replay(graph,monkeypatch):
    g=graph; r,state,dest=session_fixture(g)
    remote,calls,issued,_=app_transport(g,monkeypatch)
    preview=dg.push(r['id'],auth='app',state_root=state)
    assert preview['state']=='PUSH_REQUIRES_APPROVAL' and set(issued)=={'repository_read'}
    assert not ds.status(r['id'],state_root=state)['intents']
    result=dg.push(r['id'],auth='app',yes=True,state_root=state)
    assert result['state']=='PUSH_VERIFIED' and result['pushed_now']
    pushes=[c for c in calls if c[0]=='push']; ref='refs/heads/'+r['head']
    assert pushes==[['push','--porcelain','--force-with-lease='+ref+':','origin',r['head_sha']+':'+ref]]
    assert git(remote,'rev-parse',ref)==r['head_sha']
    assert git(remote,'rev-parse','main')==g.f
    assert not dg.push(r['id'],auth='app',yes=True,state_root=state)['pushed_now']
    assert len([c for c in calls if c[0]=='push'])==1
    assert ds.status(r['id'],state_root=state)['intents'][0]['state']=='confirmed'


def test_push_existing_branch_drift_refuses_before_intent(graph,monkeypatch):
    g=graph; r,state,dest=session_fixture(g)
    remote,calls,issued,_=app_transport(g,monkeypatch)
    git(g.root,'push',str(remote),'main:refs/heads/'+r['head'])
    with pytest.raises(ds.DeliverySessionError,match='already exists'):
        dg.push(r['id'],auth='app',yes=True,state_root=state)
    assert git(remote,'rev-parse','refs/heads/'+r['head'])==g.f
    assert not ds.status(r['id'],state_root=state)['intents']
    assert not any(c[0]=='push' for c in calls)


def test_uncertain_native_push_positive_reconciliation_only(graph,monkeypatch):
    g=graph; r,state,dest=session_fixture(g)
    remote,calls,issued,_=app_transport(g,monkeypatch)
    transport=app.run_git_authenticated
    def uncertain(root,argv,credential,*,timeout,fork_review=None):
        if argv[0]=='push':
            calls.append(argv)
            raise subprocess.TimeoutExpired(argv,timeout)
        return transport(root,argv,credential,timeout=timeout,fork_review=fork_review)
    monkeypatch.setattr(app,'run_git_authenticated',uncertain)
    with pytest.raises(ds.DeliverySessionError,match='intent remains unresolved'):
        dg.push(r['id'],auth='app',yes=True,state_root=state)
    intent=ds.status(r['id'],state_root=state)['intents'][0]
    assert intent['state']=='unresolved'
    with pytest.raises(ds.DeliverySessionError,match='cannot be replayed'):
        dg.push(r['id'],auth='app',yes=True,state_root=state)
    with pytest.raises(ds.DeliverySessionError,match='positive push reconciliation'):
        dg.push(r['id'],auth='app',yes=True,state_root=state,recovery_intent_id=intent['id'])
    assert len([c for c in calls if c[0]=='push'])==1
    git(dest,'push',str(remote),'HEAD:refs/heads/'+r['head'])
    assert not dg.push(r['id'],auth='app',yes=True,state_root=state)['pushed_now']
    assert ds.status(r['id'],state_root=state)['intents'][0]['state']=='confirmed'


@pytest.mark.parametrize('uncertain',[False,True])
def test_native_draft_pr_exact_binding_and_recovery(graph,monkeypatch,uncertain):
    g=graph; r,state,dest=session_fixture(g)
    posts=[]; rows=[]
    item={'number':1,'state':'open','draft':True,'head':{'sha':r['head_sha'],'ref':r['head'],
          'label':'example:'+r['head'],'repo':{'full_name':'example/fork','id':101}},
          'base':{'ref':r['base'],'sha':r['base_sha'],'repo':{'full_name':'example/fork','id':101}}}
    class Client:
        _token='fixture-only'
        def app_receipt(self):
            return {'mode':'app','repository':'example/fork','repository_id':101,'installation_id':111,'app_id':1}
        def _get(self,path):
            return {'commit':{'sha':r['base_sha'] if path.endswith('/main') else r['head_sha']}}
    client=Client()
    monkeypatch.setattr(dg,'pull_requests',lambda *a,**k:rows[:])
    def post(c,method,path,payload):
        assert method=='POST' and path=='/repos/example/fork/pulls'
        assert payload['draft'] is True and payload['base']=='main' and payload['head']==r['head']
        posts.append(payload)
        if uncertain: raise ds.DeliverySessionError('fixture uncertain')
        rows.append(item); return item
    monkeypatch.setattr(dg,'_github_request',post)
    assert dg.pr(r['id'],auth='app',client=client,state_root=state)['state']=='PR_REQUIRES_APPROVAL'
    if uncertain:
        with pytest.raises(ds.DeliverySessionError,match='fixture uncertain'):
            dg.pr(r['id'],auth='app',client=client,state_root=state,yes=True)
        assert not dg.pr(r['id'],auth='app',client=client,state_root=state)['successor_permitted']
        with pytest.raises(ds.DeliverySessionError,match='do not retry'):
            dg.pr(r['id'],auth='app',client=client,state_root=state,yes=True)
        rows.append(item)
    else:
        assert dg.pr(r['id'],auth='app',client=client,state_root=state,yes=True)['created_now']
    assert not dg.pr(r['id'],auth='app',client=client,state_root=state,yes=True)['created_now']
    assert len(posts)==1
    item['head']['repo']['id']=404
    with pytest.raises(ds.DeliverySessionError,match='PR_NUMERIC_REPOSITORY_IDENTITY'):
        dg.pr(r['id'],auth='app',client=client,state_root=state,yes=True)
    assert len(posts)==1


def test_shared_operator_projection(graph):
    from devtool.operator_status import project_delivery_status,render_status_text
    r,state,_=session_fixture(graph)
    result=project_delivery_status(ds.status(r['id'],state_root=state))
    assert result['fork_review']['state']=='RECORDED_NEEDS_REMOTE_RECHECK'
    assert not result['fork_review']['write_authorized']
    assert result['ci']['overall_acceptance']=='BLOCKED_OR_PENDING'
    for compact in (False,True):
        text=render_status_text(result,compact=compact)
        assert 'Reviewed fork: example/fork #101' in text and 'Reviewed upstream: other/upstream #202' in text
        assert 'no write grant' in text


def test_real_app_transport_guard_supports_single_parent_fork_candidate(graph,monkeypatch):
    import time
    g=graph
    # The upstream is now a linear successor of the fork, not a merge commit.
    git(g.root,'switch','-c','linear-upstream'); g.commits['other/upstream']=add(g.root,'linear','linear')
    git(g.root,'switch','main'); r,state,dest=session_fixture_linear(g)
    row=r['fork_review']['fork']; ref='refs/heads/'+r['head']
    access=app.InstallationAccess(repository=row['repository'],repository_id=row['repository_id'],
            app_id=row['app_id'],installation_id=row['installation_id'],account='example',capability='branch_write',
            permissions={'contents':'write'},expires_at=int(time.time())+3600,token='fixture-token-never-emitted')
    argv=['push','--porcelain','--force-with-lease='+ref+':','origin',r['head_sha']+':'+ref]
    with pytest.raises(app.GitHubAppError,match='REVIEWED_MERGE_SOURCE_REFUSED'):
        app.run_git_authenticated(dest,argv,access)
    original=subprocess.run; calls=[]
    def transport(cmd,*args,**kwargs):
        if cmd[0]=='git' and 'push' in cmd and '--porcelain' in cmd:
            calls.append(cmd)
            assert 'fixture-token-never-emitted' not in str(cmd)
            return subprocess.CompletedProcess(cmd,0,'','')
        return original(cmd,*args,**kwargs)
    monkeypatch.setattr(subprocess,'run',transport)
    assert app.run_git_authenticated(dest,argv,access,fork_review=r['fork_review']).returncode==0
    assert len(calls)==1
    with pytest.raises(app.GitHubAppError,match='CREATE_ONLY_REQUIRED'):
        app.run_git_authenticated(dest,['push','--porcelain','origin',ref+':'+ref],access,fork_review=r['fork_review'])
    assert len(calls)==1


def session_fixture_linear(g):
    review=fork.inspect(g.root,**g.policy_options())['review']
    dest=g.path/'feature'; state=g.path/'sessions'
    fork.prepare(g.root,dest,review,approved=True)
    return fork.start(dest,review,approved=True,state_root=state),state,dest


@pytest.mark.parametrize('advanced',[False,True])
def test_exact_missing_upstream_object_import_preserves_all_refs(graph,monkeypatch,advanced):
    g=graph; upstream=g.path/'independent-upstream'
    git(g.root,'clone','--no-hardlinks',str(g.root),str(upstream))
    git(upstream,'config','user.name','Upstream');git(upstream,'config','user.email','upstream@example.invalid')
    git(upstream,'switch','-c','remote-topic','origin/upstream')
    commit=add(upstream,'new-upstream','new-upstream');g.commits['other/upstream']=commit
    tree=git(upstream,'rev-parse',commit+'^{tree}')
    original=fork._live_branch
    def observe(registry,repository,branch):
        if repository=='example/fork':return original(registry,repository,branch)
        ob=g.rows[repository]
        return ob,dict(repository=ob.repository,repository_id=ob.repository_id,owner_id=ob.owner_id,
                   installation_id=None,app_id=None,role='public',branch=branch,commit=commit,tree=tree,
                   protected=True,default_branch='remote-topic')
    monkeypatch.setattr(fork,'_live_branch',observe)
    if advanced:add(upstream,'race','changed-after-observation')
    oldrefs=git(g.root,'show-ref'); oldworktrees=git(g.root,'worktree','list','--porcelain'); oldremote=git(g.root,'remote','-v')
    assert subprocess.run(['git','-C',str(g.root),'cat-file','-e',commit],capture_output=True).returncode!=0
    options=g.policy_options(upstream_branch='remote-topic');options.pop('feature_branch')
    with pytest.raises(fork.ForkRefused,match='FETCH_APPROVAL_REQUIRED'):
        fork.fetch_upstream(g.root,approved=False,**options)
    run=subprocess.run; fetches=[]
    def transport(argv,*args,**kwargs):
        if argv[-3:]==['fetch','--prune','origin']:
            # Only the HTTPS transport is replaced in this fixture. Actual
            # Git fetch, alternate object proof, bundle and import run unchanged.
            fetches.append(argv)
            assert kwargs['env']['GIT_TERMINAL_PROMPT']=='0'
            assert 'http.followRedirects=false' in argv and 'credential.helper=' in argv
            scratch=argv[argv.index('-C')+1]
            return run(['git','-C',scratch,'fetch','--no-tags',str(upstream),
                       'refs/heads/remote-topic:refs/remotes/origin/remote-topic'],
                       capture_output=True,text=True,timeout=30)
        return run(argv,*args,**kwargs)
    monkeypatch.setattr(subprocess,'run',transport)
    if advanced:
        with pytest.raises(fork.ForkRefused,match='FETCHED_UPSTREAM_IDENTITY_DRIFT'):
            fork.fetch_upstream(g.root,approved=True,**options)
        assert run(['git','-C',str(g.root),'cat-file','-e',commit],capture_output=True).returncode!=0
    else:
        out=fork.fetch_upstream(g.root,approved=True,**options)
        assert out['state']=='OBJECTS_IMPORTED' and not out['remote_mutation']
        assert git(g.root,'rev-parse',commit+'^{tree}')==tree
        assert fork.fetch_upstream(g.root,approved=True,**options)['state']=='OBJECTS_ALREADY_AVAILABLE'
    assert len(fetches)==1
    assert git(g.root,'show-ref')==oldrefs and git(g.root,'worktree','list','--porcelain')==oldworktrees
    assert git(g.root,'remote','-v')==oldremote and git(g.root,'status','--porcelain')==''


def test_live_branch_scoped_numeric_identity_and_ref_race(graph,monkeypatch):
    g=graph
    # The fixture patches the module function; recover its actual implementation
    # via the saved original below, not through a second remote engine.
    actual=_ACTUAL_LIVE_BRANCH
    registry=gr.load_registry(g.policy_options()['registry_path'],expected_sha256=g.policy_options()['registry_sha256'],expected_source_sha=g.f)
    row=g.rows['example/fork']
    monkeypatch.setattr(gi,'observe_installed',lambda *a,**k:row)
    access=SimpleNamespace(repository=row.repository,repository_id=row.repository_id,installation_id=row.installation_id,app_id=row.app_id,token='fixture-only')
    class Provider:
        def issue(self,repo,capability):
            assert (repo,capability)==(row.repository,'repository_read');return access
    monkeypatch.setattr(app.AppInstallationProvider,'from_environment',lambda **kw:Provider())
    reads=[]; raced=False
    class HTTP:
        def request(self,method,path,token):
            assert method=='GET' and token=='fixture-only';reads.append(path)
            if '/branches/' in path:
                assert path.endswith('/feature%2Fupstream')
                return {'name':'feature/upstream','protected':False,'commit':{'sha':g.u if raced and len(reads)>1 else g.f}}
            return {'sha':g.f,'commit':{'tree':{'sha':git(g.root,'rev-parse',g.f+'^{tree}')}}}
    monkeypatch.setattr(app,'_ProviderHTTP',HTTP)
    _,bound=actual(registry,row.repository,'feature/upstream')
    assert bound['repository_id']==101 and bound['commit']==g.f and len(reads)==3
    reads.clear();raced=True
    with pytest.raises(fork.ForkRefused,match='REMOTE_BRANCH_CHANGED'):
        actual(registry,row.repository,'feature/upstream')
    access.repository_id=999;reads.clear()
    with pytest.raises(fork.ForkRefused,match='APP_CREDENTIAL_IDENTITY_DRIFT'):
        actual(registry,row.repository,'feature/upstream')
    assert not reads


def test_contribution_draft_and_ci_separate_scoped_clients(graph,monkeypatch):
    from devtool.delivery_qualification import _live_pr
    from devtool.delivery_pr_merge import _binding
    g=graph; candidate=reviewed_merge(g)
    g.rows['example/fork']=replace(g.rows['example/fork'],role='head')
    g.rows['other/upstream']=replace(g.rows['other/upstream'],role='base',installation_id=222,
                    installation_account_id=22,app_id=2,evidence='SCOPED_APP_READ_VERIFIED')
    review=fork.inspect(g.root,**g.policy_options(mode='contribute',candidate=candidate))['review']
    dest=g.path/'contribution';state=g.path/'sessions';fork.prepare(g.root,dest,review,approved=True)
    r=fork.start(dest,review,approved=True,state_root=state)
    item={'number':1,'state':'open','draft':True,'head':{'sha':r['head_sha'],'ref':r['head'],
            'label':'example:'+r['head'],'repo':{'full_name':'example/fork','id':101}},
            'base':{'ref':r['base'],'sha':r['base_sha'],'repo':{'full_name':'other/upstream','id':202}}}
    rows=[];calls=[]
    class Client:
        _token='fixture-only'
        def __init__(self,row):self.row=row
        def app_receipt(self):return {'mode':'app',**{k:self.row[k] for k in ('repository','repository_id','installation_id','app_id')}}
        def _get(self,path):
            assert path.startswith('/repos/'+self.row['repository']+'/')
            if '/pulls/' in path:return item
            if '/git/ref/pull/' in path:return {'object':{'sha':r['head_sha']}}
            return {'commit':{'sha':r['head_sha'] if self.row==review['fork'] else r['base_sha']}}
    head=Client(review['fork']);base=Client(review['upstream'])
    def scoped(repo,capability,role='base'):
        calls.append((repo,capability,role));assert repo=='example/fork' and role=='head';return head
    monkeypatch.setattr(app,'make_app_client',scoped)
    monkeypatch.setattr(dg,'pull_requests',lambda *a,**k:rows[:])
    def post(c,method,path,payload):
        assert c is base and method=='POST' and path=='/repos/other/upstream/pulls'
        assert payload['head']=='example:'+r['head'] and payload['draft'] is True
        rows.append(item);return item
    monkeypatch.setattr(dg,'_github_request',post)
    assert dg.pr(r['id'],auth='app',client=base,state_root=state,yes=True)['created_now']
    assert calls==[('example/fork','repository_read','head')]
    saved=ds.status(r['id'],state_root=state)
    assert _live_pr(base,saved,head_client=head)[0]['number']==1
    with pytest.raises(ds.DeliverySessionError,match='Fork merge is not admitted'):
        _binding(r['id'],dest,state)
    with pytest.raises(ds.DeliverySessionError,match='Operation not admitted'):
        ds.record_intent(r['id'],'pr_comment','fixture',approved=True,state_root=state)
    item['base']['repo']['id']=999
    with pytest.raises(fork.ForkRefused,match='PR_NUMERIC_REPOSITORY'):
        _live_pr(base,saved,head_client=head)


def test_resolution_scope_requires_explicit_exact_extra_paths(graph):
    g=graph
    git(g.root,'switch','-c','reviewed');git(g.root,'merge','--no-ff','--no-commit',g.u)
    (g.root/'fork.txt').write_text('unreviewed replacement');git(g.root,'add','fork.txt')
    git(g.root,'commit','-m','reviewed merge with extra edit');candidate=git(g.root,'rev-parse','HEAD');git(g.root,'switch','main')
    with pytest.raises(fork.ForkRefused,match='UNREVIEWED_RESOLUTION_PATHS'):
        fork.inspect(g.root,**g.policy_options(candidate=candidate))
    with pytest.raises(fork.ForkRefused,match='UNREVIEWED_RESOLUTION_PATHS'):
        fork.inspect(g.root,**g.policy_options(candidate=candidate,resolution_paths=['upstream.txt']))
    result=fork.inspect(g.root,**g.policy_options(candidate=candidate,resolution_paths=['fork.txt']))
    assert result['review']['schema']==fork.RESOLUTION_SCHEMA
    assert 'fork.txt' in fork.render_plan(result)
    assert fork.prepare(g.root,g.path/'feature',result['review'],approved=True)['mutation_performed']
    assert (g.root/'fork.txt').read_text()=='fork'


def test_conflict_only_resolution_preserves_unrelated_paths(graph):
    g=graph
    g.commits['example/fork']=add(g.root,'shared','fork edit')
    git(g.root,'switch','upstream');g.commits['other/upstream']=add(g.root,'shared','upstream edit');git(g.root,'switch','main')
    git(g.root,'switch','-c','resolve')
    out=subprocess.run(['git','-C',str(g.root),'merge','--no-ff','--no-commit',g.commits['other/upstream']],capture_output=True)
    assert out.returncode==1
    (g.root/'shared').write_text('both edits reviewed');git(g.root,'add','shared');git(g.root,'commit','-m','resolved')
    candidate=git(g.root,'rev-parse','HEAD');git(g.root,'switch','main')
    result=fork.inspect(g.root,**g.policy_options(candidate=candidate))
    assert result['review']['schema']==fork.SCHEMA
    assert result['merge_preview']['conflicts']==['shared']


def test_prepare_rechecks_original_source_inside_native_lock(graph,monkeypatch):
    from contextlib import contextmanager
    from devtool import native_repository as nr
    g=graph; review=fork.inspect(g.root,**g.policy_options(candidate=reviewed_merge(g)))['review']
    original=nr.SingleRunLock
    @contextmanager
    def race(*args,**kwargs):
        with original(*args,**kwargs):
            add(g.root,'owner-change','untouched')
            yield
    monkeypatch.setattr(nr,'SingleRunLock',race)
    with pytest.raises(fork.ForkRefused,match='ORIGINAL_FORK_SOURCE_DRIFT'):
        fork.prepare(g.root,g.path/'feature',review,approved=True)
    assert not (g.path/'feature').exists() and (g.root/'owner-change').read_text()=='untouched'


def test_fork_ci_candidate_binds_numeric_pr_identity(graph):
    from copy import deepcopy
    g=graph;r,_,_=session_fixture(g)
    slug=r['repository'];repo={'id':101,'full_name':slug};number=12
    merge='f'*40
    run={'id':10,'run_attempt':1,'workflow_id':2,'event':'pull_request','head_sha':merge,
         'head_branch':r['head'],'repository':repo.copy(),'head_repository':repo.copy(),
         'status':'completed','conclusion':'success','name':'Required',
         'pull_requests':[{'number':number,'head':{'sha':r['head_sha'],'ref':r['head'],'repo':{'id':101}},
                           'base':{'sha':r['base_sha'],'ref':r['base'],'repo':{'id':101}}}]}
    def match(row):return dg._ci_candidate(row,r,{'number':number},merge)
    assert match(run)['attempt']==1
    for key in ('repository','head_repository','run_attempt','pull_requests'):
        bad=deepcopy(run);bad.pop(key);assert match(bad) is None
    for side in ('head','base'):
        bad=deepcopy(run);bad['pull_requests'][0][side]['repo']['id']=999;assert match(bad) is None
        bad=deepcopy(run);bad['pull_requests'][0][side]['sha']='e'*40;assert match(bad) is None
    bad=deepcopy(run);bad['repository']['id']=999;assert match(bad) is None
    bad=deepcopy(run);bad['pull_requests'][0]['number']=99;assert match(bad) is None
    bad=deepcopy(run);bad['pull_requests']=[];assert match(bad)
    bad['head_sha']=r['head_sha'];assert match(bad) is None


def test_native_fork_ci24_requires_archives_and_exact_run(graph,monkeypatch):
    from copy import deepcopy
    from devtool import qualification_workflows as native,ci24_profiles,delivery_qualification as dq
    r,_,dest=session_fixture(graph);r['pr']={'number':1};source=r['head_sha'];slug=r['repository']
    row=r['fork_review']['fork'];path=dest.parent/'native-ci24.json';path.write_text('{}')
    monkeypatch.setattr(native,'_state_path',lambda *a:path)
    monkeypatch.setattr(ci24_profiles,'select',lambda *a:SimpleNamespace(pr_workflow='ci.yml'))
    monkeypatch.setattr(ci24_profiles,'bind',lambda *a:None)
    result={'state':'PASS_CI24_VERIFIED','ci_verified':True,'qualification_scope':'exact-source',
            'source_sha':source,'tested_source_sha':source,'repository':slug,'run_id':9,'workflow_id':5,
            'qualification_complete':True,'event':'pull_request','pr_number':1,
            'verification':{'status':'PASS_CI24_VERIFIED','complete':True,'shards_verified':24,'shard_archives_verified':24,
                            'summary_archives_verified':1,'run_id':9,'run_attempt':2},
            'last_observation':{'status':'VERIFIED','run_id':9}}
    raw={'id':9,'run_attempt':2,'workflow_id':5,'event':'pull_request','head_sha':source,'head_branch':r['head'],
         'status':'completed','conclusion':'success','repository':{'id':101,'full_name':slug},
         'head_repository':{'id':101,'full_name':slug}}
    class Client:
        def app_receipt(self):return {'mode':'app',**{k:row[k] for k in ('repository','repository_id','installation_id','app_id')}}
        def get_run(self,repository,run_id):assert (repository,run_id)==(slug,9);return raw
    c=Client();monkeypatch.setattr(native,'ci24_resume',lambda *a,**k:result)
    assert dq._fork_regression(c,r)['passed']
    original=deepcopy(result)
    for key in ('shard_archives_verified','summary_archives_verified','complete'):
        result['verification'].pop(key);assert not dq._fork_regression(c,r)['passed'];result.update(deepcopy(original))
    raw['head_repository']['id']=999;assert not dq._fork_regression(c,r)['passed'];raw['head_repository']['id']=101
    result['pr_number']=2;assert not dq._fork_regression(c,r)['passed']


def test_fork_policy_uses_reviewed_target_and_refuses_identity_drift(graph,monkeypatch):
    from devtool import delivery_ci_policy as policy
    r,_,_=session_fixture(graph);review=r['fork_review'];target=review['fork']
    row={'id':target['repository_id'],'full_name':target['repository'],'owner':{'id':target['owner_id']}}
    class Client:
        def _get(self,path):assert path=='/repos/'+target['repository'];return row
    c=Client();calls=[]
    def read(client,**kw):
        assert client is c;calls.append(kw)
        return 'base-policy',target['commit']
    monkeypatch.setattr(policy,'load_upstream_policy',read)
    assert fork.target_policy(c,review)==('base-policy',target['commit'])
    assert calls==[{'expected_repository':target['repository'],'expected_base':target['branch'],'expected_base_sha':target['commit']}]
    row['id']=999
    with pytest.raises(fork.ForkRefused,match='CI_TARGET_REPOSITORY_DRIFT'):
        fork.target_policy(c,review)
    assert len(calls)==1


def test_fork_draft_post_requires_independent_draft_proof(graph,monkeypatch):
    g=graph;r,state,_=session_fixture(g);posts=[];rows=[]
    item={'number':1,'state':'open','draft':True,'head':{'sha':r['head_sha'],'ref':r['head'],
          'label':'example:'+r['head'],'repo':{'full_name':'example/fork','id':101}},
          'base':{'ref':r['base'],'sha':r['base_sha'],'repo':{'full_name':'example/fork','id':101}}}
    class Client:
        _token='fixture-only'
        def app_receipt(self):return {'mode':'app','repository':'example/fork','repository_id':101,'installation_id':111,'app_id':1}
        def _get(self,path):return {'commit':{'sha':r['base_sha'] if path.endswith('/main') else r['head_sha']}}
    def post(*args):
        posts.append(args);rows.append({**item,'draft':False});return item
    monkeypatch.setattr(dg,'pull_requests',lambda *a,**k:rows[:]);monkeypatch.setattr(dg,'_github_request',post)
    with pytest.raises(ds.DeliverySessionError,match='source/draft verification pending'):
        dg.pr(r['id'],auth='app',client=Client(),state_root=state,yes=True)
    assert ds.status(r['id'],state_root=state)['intents'][0]['state']=='unresolved'
    assert not dg.pr(r['id'],auth='app',client=Client(),state_root=state,yes=True)['created_now']
    assert len(posts)==1 and ds.status(r['id'],state_root=state)['pr']['draft'] is False


def test_fork_report_cli_exposes_scoped_qualification(graph, monkeypatch, capsys):
    from devtool.cli import build_parser
    from devtool import delivery_cli as cli, delivery_qualification as qualification
    record, state, dest = session_fixture(graph)
    monkeypatch.setattr(cli, 'report', lambda identity: ds.report(identity, state_root=state))
    calls = []
    def qualify(identity, *, request_id, auth):
        calls.append((identity, request_id, auth))
        return {'schema': 'devtool.delivery-qualification.v1', 'session_id': identity,
                'head_sha': record['head_sha'], 'remote_mutation_performed': False,
                'read_only': True, 'required_delivery_ci': {'state': 'PENDING', 'passed': False},
                'repository_regression': {'state': 'NATIVE_CI24_PENDING', 'passed': False}}
    monkeypatch.setattr(qualification, 'qualify', qualify)
    parser = build_parser()
    def report_args(root, *flags):
        return parser.parse_args(['--repo', str(root), 'delivery', 'session', 'report',
                                  '--id', record['id'], '--json', *flags])
    assert cli.run_delivery_command(report_args(dest)) == 0
    plain = json.loads(capsys.readouterr().out)
    assert not calls and 'qualification' not in plain
    assert cli.run_delivery_command(report_args(dest, '--auth', 'app')) == 0
    observed = json.loads(capsys.readouterr().out)
    assert calls == [(record['id'], '', 'app')]
    assert observed['qualification']['repository_regression']['state'] == 'NATIVE_CI24_PENDING'
    assert observed['operator_status']['ci']['overall_acceptance'] == 'BLOCKED_OR_PENDING'
    assert cli.run_delivery_command(report_args(graph.root, '--auth', 'app')) == 2
    assert len(calls) == 1
