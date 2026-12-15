"""Independent prior-base reader admission and real reviewed publication gates."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from devtool import delivery_github as dg, delivery_session as ds
from devtool import launcher_v4_package as p, milestone_ledger as ledger
from devtool import milestone_partitions as parts, milestone_roadmap as roadmap
from devtool import native_merge_delivery as md, partition_publication as pub
from devtool import reviewed_merge_successor as successor
from tests.test_eor14_milestone_ledger import git, repo  # noqa: F401
from tests.test_qre38_partitioned_ledger import append, commit_append, enrolled  # noqa: F401
from tests.test_qre38_structured_ledger import migrated, put, review, paths


def independent_policy(repo, **overrides):
    # Compute the fixture authority's reader pin without invoking its reader
    # function, and commit it on the base before any partition candidate exists.
    runtime = Path(__file__).resolve().parents[1] / 'devtool'
    roster = {name: hashlib.sha256((runtime/name).read_bytes()).hexdigest()
              for name in pub.READER_FILES}
    pin = hashlib.sha256(json.dumps({'schema':'devtool.partition-reader-inventory.v1', 'files':roster},
                                    sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()
    policy = {'schema':pub.SCHEMA, 'repository':'example/fixture', 'base_branch':'main',
              'reader':pub.READER, 'reader_sha256':pin, 'review_reference':'Independent controlled fixture review'}
    policy.update(overrides)
    put(repo, pub.POLICY, roadmap.canonical(policy))
    git(repo, 'add', pub.POLICY); git(repo, 'commit', '-qm', 'Prior-base fixture reader review')
    return policy


def enrollment(repo):
    doc = migrated(repo)
    raw = (repo/ledger.LEDGER).read_bytes()
    base = git(repo,'rev-parse','HEAD')
    marker = {'schema':parts.SCHEMA, 'anchor_sha256':ledger.digest(raw), 'source_base':base}
    marker['review'] = review(repo, marker)
    put(repo,parts.MARKER,roadmap.canonical(marker))
    assert ledger.check(repo,commit_paths=paths(repo))['partitioned']
    git(repo,'add','.');git(repo,'commit','-qm','Partition enrollment')
    assert ledger.check(repo,base=base,committed=True)['record_count']==len(doc['records'])
    return base


@pytest.fixture
def approved(repo, monkeypatch):
    git(repo,'branch','-M','main')
    git(repo,'remote','add','origin','https://github.com/example/fixture.git')
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(repo.parent/(repo.name+'-state')))
    monkeypatch.setenv('XDG_STATE_HOME', str(repo.parent/(repo.name+'-legacy')))
    independent_policy(repo)
    enrollment(repo)
    return repo


def binding(root, base, upstream, head, *, selected=True):
    value = {'schema':p.MERGE_SUCCESSOR_SCHEMA if selected else p.MERGE_BINDING_SCHEMA,
             'repository':'example/fixture','base_branch':'main','branch':'feature/partition',
             'base_commit':base,'upstream_commit':upstream,'merge_commit':head,
             **{name+'_tree':git(root,'rev-parse',commit+'^{tree}')
                for name,commit in [('base',base),('upstream',upstream),('merge',head)]}}
    if selected:
        value['predecessor_pr'] = 85
    return value


def combined(root, *, selected=True, add=True):
    initial = git(root,'rev-parse','HEAD')
    right = root.parent/(root.name+'-right')
    git(root,'worktree','add','-qb','feature/partition',str(right),initial)
    base = commit_append(root,'QRE41')
    upstream = commit_append(right,'QRE43')
    # Make the exact first-parent merge in a separate authored worktree. The
    # existing PR checkout remains on the second parent until native admission.
    author = root.parent/(root.name+'-author')
    git(root,'worktree','add','-qb','author',str(author),base)
    if selected and add:
        append(author,'QRE42')
    git(author,'merge','--no-ff','--no-commit',upstream)
    git(author,'add','.');git(author,'commit','-qm','Reviewed partition publication')
    return author,right,binding(root,base,upstream,git(author,'rev-parse','HEAD'),selected=selected)


def session(root, base, **kw):
    return {'repo_root':str(root),'repository':'example/fixture','base_repository':'example/fixture',
            'base':'main','head':git(root,'branch','--show-current'),'base_sha':base,
            'head_sha':git(root,'rev-parse','HEAD'),**kw}


def test_independent_reader_and_serial_enrollment(repo):
    git(repo,'branch','-M','main')
    policy = independent_policy(repo)
    assert policy['reader_sha256'] == pub.reader_sha256()
    base = enrollment(repo)
    decision = pub.session_review(session(repo,base))
    assert decision['mode']=='ENROLLMENT' and decision['partitioned']
    assert not decision['acceptance_verified'] and not decision['publication_authorized']
    assert decision['policy_sha256']==ledger.digest(ledger.git_file(repo,base,pub.POLICY))
    base = git(repo,'rev-parse','HEAD')
    commit_append(repo,'QRE41')
    commit_append(repo,'QRE42')
    result = pub.session_review(session(repo,base))
    assert result['mode']=='LINEAR_APPEND'
    assert result['ledger_sha256']==ledger.roadmap_plan(repo,commit=result['head_commit'])['ledger_sha256']


def test_new_reviewed_merge_and_exact_source_bundle(approved, tmp_path):
    author,_,m = combined(approved,selected=False)
    result = pub.reviewed_merge(author,m)
    assert result['mode']=='REVIEWED_MERGE' and not result['publication_authorized']
    assert result['publication_records']==[] and result['record_count']==4
    md.verify_objects(approved,m)
    # Exercise the native detached object-store proof, not only a local reader.
    git(author,'branch','publication-fixture',m['merge_commit'])
    m['branch']='publication-fixture'
    bundle=tmp_path/'publication.bundle'
    git(author,'bundle','create',str(bundle),'refs/heads/publication-fixture','^'+m['base_commit'])
    before=git(approved,'show-ref')
    with md.reviewed_bundle_objects(approved,m,bundle,ledger.digest(bundle.read_bytes())) as isolated:
        assert pub.reviewed_merge(isolated,m)['ledger_sha256']==result['ledger_sha256']
    assert git(approved,'show-ref')==before


def test_real_reviewed_successor_admission_and_nonforce_publication(approved, tmp_path, monkeypatch):
    author,feature,m=combined(approved)
    result=ledger.reviewed_successor_continuity(approved,m)
    assert result['mode']=='REVIEWED_SUCCESSOR' and result['publication_records']==[parts.record_path('QRE42')]
    assert result['record_count']==5 and not result['acceptance_verified']
    before_main=git(approved,'rev-parse','HEAD')
    # Native reviewed successor object import and fast-forward, preserving the
    # previous session. Bundle advertises the actual intended feature name in
    # a separate authoring repository, never changing the target branch tip.
    exporter=tmp_path.parent/(tmp_path.name+'-exporter')
    subprocess.run(['git','clone','-q','--no-local',str(approved),str(exporter)],check=True)
    git(exporter,'branch','-f',m['branch'],m['merge_commit'])
    bundle=tmp_path/'successor.bundle'
    # Keep bundle outside the primary checkout so the fixture stays clean.
    bundle=tmp_path.parent/(tmp_path.name+'-successor.bundle')
    git(exporter,'bundle','create',str(bundle),'refs/heads/'+m['branch'],'^'+m['base_commit'])
    old=ds.start(feature,base='main',base_sha=m['base_commit'])
    old_path=ds._path(ds._state_root(identity=old['id']),old['id']); old_bytes=old_path.read_bytes()
    with pytest.raises(ValueError,match='approval'):
        successor.admit(approved,feature,m,bundle,ledger.digest(bundle.read_bytes()),approved=False)
    receipt=successor.admit(approved,feature,m,bundle,ledger.digest(bundle.read_bytes()),approved=True)
    sid=receipt['session']['id']
    assert receipt['session']['reviewed_predecessor']['session_id']==old['id']
    assert git(feature,'rev-parse','HEAD')==m['merge_commit'] and old_path.read_bytes()==old_bytes
    assert git(approved,'rev-parse','HEAD')==before_main
    again=successor.admit(approved,feature,m,bundle,ledger.digest(bundle.read_bytes()),approved=True)
    assert again['session']['id']==sid and not again['operation_replayed']
    # Use a genuine disposable bare Git remote with an authenticated-provider
    # fixture for the exact existing PR. No GitHub mutation occurs.
    remote=tmp_path.parent/(tmp_path.name+'-remote.git');git(approved,'init','--bare',str(remote))
    git(approved,'push',str(remote),m['base_commit']+':refs/heads/main',m['upstream_commit']+':refs/heads/'+m['branch'])
    def probe(root,branch):
        proc=subprocess.run(['git','-C',str(remote),'rev-parse','--verify','refs/heads/'+branch],capture_output=True,text=True)
        return proc.stdout.strip() if not proc.returncode else None
    def inventory(*a,**kw):
        return [{'number':85,'state':'open','head':{'repo':{'full_name':m['repository']},'ref':m['branch'],
                 'sha':probe(None,m['branch']),'label':'example:'+m['branch']},
                 'base':{'repo':{'full_name':m['repository']},'ref':'main','sha':m['base_commit']}}]
    monkeypatch.setattr(dg,'pull_requests',inventory)
    writes=[]
    def publish(root,branch):
        writes.append(branch)
        return subprocess.run(['git','-C',root,'push',str(remote),m['merge_commit']+':refs/heads/'+branch],
                              capture_output=True,text=True)
    kwargs={'remote_probe':probe,'git_push':publish,'successor_client':object()}
    assert dg.push(sid,**kwargs)['state']=='PUSH_REQUIRES_APPROVAL'
    assert not writes
    with pytest.raises(ds.DeliverySessionError,match='base moved'):
        dg.push(sid,yes=True,remote_probe=lambda root,branch:'f'*40 if branch=='main' else probe(root,branch),
                git_push=publish,successor_client=object())
    assert not writes and not ds.status(sid)['intents']
    assert dg.push(sid,yes=True,**kwargs)['pushed_now']
    assert not dg.push(sid,yes=True,**kwargs)['pushed_now']
    assert writes==[m['branch']] and probe(None,m['branch'])==m['merge_commit']
    assert old_path.read_bytes()==old_bytes


@pytest.mark.parametrize('fault',['missing','candidate-only','stale-reader','wrong-repo','wrong-branch','policy-change',
                                 'marker-removed','record-removed','invented-history','missing-base'])
def test_publication_refuses_before_any_intent(repo, fault):
    git(repo,'branch','-M','main');git(repo,'remote','add','origin','https://github.com/example/fixture.git')
    if fault not in ('missing','candidate-only'):
        overrides={'stale-reader':{'reader_sha256':'0'*64},'wrong-repo':{'repository':'other/fixture'},
                   'wrong-branch':{'base_branch':'other'}}.get(fault,{})
        independent_policy(repo,**overrides)
    enrollment(repo)
    base=git(repo,'rev-parse','HEAD')
    git(repo,'switch','-qc','feature/partition')
    commit_append(repo,'QRE41')
    if fault=='candidate-only': independent_policy(repo)
    if fault=='policy-change': independent_policy(repo,review_reference='Candidate self-approval')
    if fault in ('marker-removed','record-removed'):
        git(repo,'rm',parts.MARKER if fault=='marker-removed' else parts.record_path('QRE41'))
        git(repo,'commit','-qm','Remove immutable history')
    if fault=='invented-history':
        put(repo,'unreviewed.txt',b'not a native append');git(repo,'add','.');git(repo,'commit','-qm','Unreviewed source')
    state=repo.parent/(repo.name+'-journal')
    sid=ds.start(repo,base='main',base_sha=None if fault=='missing-base' else base,state_root=state)['id']
    before=ds._path(state,sid).read_bytes()
    with pytest.raises(ds.DeliverySessionError,match='Partition publication'):
        ds.record_intent(sid,'push','unsafe',approved=True,state_root=state)
    assert ds._path(state,sid).read_bytes()==before
    with pytest.raises(ds.DeliverySessionError,match='Partition publication'):
        dg.push(sid,yes=True,state_root=state,remote_probe=lambda *_:None,
                git_push=lambda *_:pytest.fail('Unexpected mutation'))
    assert not ds.status(sid,state_root=state)['intents']


def test_public_successor_requires_new_record(approved):
    author,_,m=combined(approved,add=False)
    with pytest.raises(ledger.LedgerError,match='append exactly one'):
        md.verify_objects(author,m)
    # Same exact union still supports the original private integration reader.
    assert ledger.integration_continuity(author,left=m['base_commit'],right=m['upstream_commit'],merged=m['merge_commit'])['partitioned']


def test_self_admission_and_policy_drift_at_merge_refused(enrolled):
    git(enrolled,'branch','-M','main')
    author,_,m=combined(enrolled)
    independent_policy(author)
    # Even a correctly hashed policy in the proposed source cannot admit the
    # reader. Existing base must independently authorize it.
    git(author,'reset','--soft',m['merge_commit'])
    git(author,'commit','--amend','--no-edit')
    m.update(merge_commit=git(author,'rev-parse','HEAD'),merge_tree=git(author,'rev-parse','HEAD^{tree}'))
    with pytest.raises(ledger.LedgerError,match='prior-base'):
        md.verify_objects(author,m)


def test_selected_runtime_reader_exact_git_inventory(approved, tmp_path):
    _,_,m = combined(approved)
    source = Path(__file__).resolve().parents[1]/'devtool'
    runtime = tmp_path.parent/(tmp_path.name+'-reader-runtime')
    runtime.mkdir()
    git(runtime,'init','-q');git(runtime,'config','user.name','Fixture');git(runtime,'config','user.email','fixture@example.invalid')
    for name in pub.READER_FILES:
        put(runtime,'devtool/'+name,(source/name).read_bytes())
    git(runtime,'add','.');git(runtime,'commit','-qm','Exact selected reader')
    exact = git(runtime,'rev-parse','HEAD')
    assert pub.require_runtime_reader(approved,m,runtime,exact)==pub.reader_sha256()
    # A dirty file must not affect inspection of the immutable selected object.
    name='devtool/milestone_partitions.py'
    put(runtime,name,(runtime/name).read_bytes()+b'\n# incompatible reader\n')
    assert pub.require_runtime_reader(approved,m,runtime,exact)==pub.reader_sha256()
    git(runtime,'add','.');git(runtime,'commit','-qm','Incompatible selected reader')
    with pytest.raises(ledger.LedgerError,match='differs from independently reviewed'):
        pub.require_runtime_reader(approved,m,runtime,git(runtime,'rev-parse','HEAD'))
    git(runtime,'rm',name);git(runtime,'commit','-qm','Missing reader')
    with pytest.raises(ledger.LedgerError,match='module missing or unsafe'):
        pub.require_runtime_reader(approved,m,runtime,git(runtime,'rev-parse','HEAD'))


def test_native_author_and_carrier_diagnose_partition_policy(approved, tmp_path):
    from devtool import launcher_v4_author as author_api, launcher_v4_merge as route
    from devtool import launcher_v4_native as native
    source=Path(__file__).resolve().parents[1]
    commit=git(source,'rev-parse','HEAD')
    runtime=tmp_path.parent/(tmp_path.name+'-clean-runtime')
    # CI may generate coverage and qualification outputs in the test checkout.
    # Read only its committed objects; do not clean or modify that checkout.
    git(source,'clone','--shared','--no-checkout',str(source),str(runtime))
    git(runtime,'remote','set-url','origin','https://github.com/Mikeyphw/devtool.git')
    git(runtime,'checkout','--detach',commit)
    assert git(runtime,'rev-parse','HEAD^{tree}')==git(source,'rev-parse',commit+'^{tree}')
    assert not git(runtime,'status','--porcelain','--untracked-files=all')
    author,_,m=combined(approved,selected=False)
    # The reviewed feature branch is the committed authored merge, not a
    # synthetic checkout identity. The runtime is independently pinned.
    m['branch']='author'
    bundle=tmp_path.parent/(tmp_path.name+'-author.bundle')
    git(author,'bundle','create',str(bundle),'refs/heads/author','^'+m['base_commit'])
    config={'schema':'devtool.launcher-merge-author.v1','project':'Partition review fixture',
            'entry':'QRE41','milestone':'QRE41',
            'roadmap':{'id':'fixture','revision':'1','milestones':[{'id':'QRE41','title':'Partition review'}]},
            'runtime_commit':git(runtime,'rev-parse','HEAD'),'runtime_tree':git(runtime,'rev-parse','HEAD^{tree}'),
            'pr_title':'Reviewed partition integration','pr_body':'Independent fixture policy.'}
    before=git(approved,'show-ref')
    raw=author_api.author_reviewed_merge(author,runtime,config,m,bundle,ledger.digest(bundle.read_bytes()))
    pkg=p.load_bytes(raw,p.sha(raw))
    package_path=tmp_path.parent/(tmp_path.name+'-package.zip');package_path.write_bytes(raw)
    dest=tmp_path.parent/(tmp_path.name+'-destination')
    args=native.parser().parse_args(['diagnose','--package',str(package_path),'--sha256',p.sha(raw),
         '--repo',str(dest),'--primary',str(approved),'--runtime',str(runtime),'--runtime-commit',config['runtime_commit'],
         '--runtime-tree',config['runtime_tree'],'--result',str(tmp_path.parent/(tmp_path.name+'-result.json'))])
    rc,report=route.execute_merge(args,pkg)
    assert rc==0 and report['snapshot_only'] and report['reviewed_merge']==m
    assert not dest.exists() and git(approved,'show-ref')==before
    # Dirty runtime still refused by production attestation, not hidden by the fixture.
    from devtool.native_runtime_preflight import NativePreflightError
    (runtime/'untracked-runtime-control.txt').write_text('dirty fixture control')
    with pytest.raises(NativePreflightError,match='dirty'):
        author_api.author_reviewed_merge(author,runtime,config,m,bundle,ledger.digest(bundle.read_bytes()))


def test_legacy_base_requires_exact_commit_for_mutation(repo):
    git(repo,'branch','-M','main')
    for remote in ('example/fixture', 'upstream/fixture'):
        record=session(repo,'b'*40)
        record['base_repository']=remote
        with pytest.raises(ledger.LedgerError,match='exact local prior base'):
            pub.session_review(record)
        record['base_sha']=git(repo,'rev-parse','HEAD')
        assert pub.session_review(record) is None
    assert pub.session_review(session(repo,None)) is None
    # A locally available noncommit is not equivalent to an absent base.
    blob=git(repo,'rev-parse','HEAD:'+git(repo,'ls-files').splitlines()[0])
    with pytest.raises(ledger.LedgerError,match='not an exact commit'):
        pub.session_review(session(repo,blob))


def test_provider_only_base_cannot_hide_local_enrollment(repo):
    git(repo,'branch','-M','main')
    legacy=git(repo,'rev-parse','HEAD')
    independent_policy(repo)
    enrollment(repo)
    git(repo,'switch','-qc','legacy-side',legacy)
    with pytest.raises(ledger.LedgerError,match='exact local prior base'):
        pub.session_review(session(repo,'b'*40))
    git(repo,'switch','main')
    with pytest.raises(ledger.LedgerError,match='exact local prior base'):
        pub.session_review(session(repo,'b'*40))


def test_shallow_unenrolled_history_not_negative_evidence(repo,tmp_path):
    target=tmp_path.parent/(tmp_path.name+'-shallow')
    git(repo,'clone','--depth=1',repo.as_uri(),str(target))
    with pytest.raises(ledger.LedgerError,match='Shallow'):
        pub.session_review(session(target,'b'*40))


def test_legacy_head_cannot_publish_against_enrolled_upstream(repo):
    git(repo,'branch','-M','main')
    legacy=git(repo,'rev-parse','HEAD')
    independent_policy(repo)
    enrollment(repo)
    enrolled_base=git(repo,'rev-parse','HEAD')
    git(repo,'switch','-qc','feature/legacy',legacy)
    record=session(repo,enrolled_base,base_repository='upstream/fixture')
    with pytest.raises(ledger.LedgerError,match='same-repository prior base'):
        pub.session_review(record)


@pytest.mark.parametrize('base_kind', ['unknown', 'remote-only-enrolled'])
def test_unpinned_native_publication_requires_actual_provider_base(repo, tmp_path, monkeypatch, base_kind):
    git(repo,'branch','-M','main')
    git(repo,'remote','add','origin','https://github.com/example/fixture.git')
    legacy=git(repo,'rev-parse','HEAD')
    if base_kind=='remote-only-enrolled':
        independent_policy(repo)
        enrollment(repo)
        actual=git(repo,'rev-parse','HEAD')
        # Keep the object without any ref advertising the remote-only history.
        git(repo,'switch','-qc','feature/legacy',legacy)
        git(repo,'branch','-f','main',legacy)
    else:
        actual='d'*40
        git(repo,'switch','-qc','feature/legacy')
    state=tmp_path/'publication-journal'
    item=ds.start(repo,base='main',state_root=state)
    path=ds._path(state,item['id']);before=path.read_bytes()
    def remote(_,branch):
        return actual if branch=='main' else None
    with pytest.raises(ds.DeliverySessionError,match='Partition publication'):
        dg.push(item['id'],yes=True,state_root=state,remote_probe=remote,
                git_push=lambda *_:pytest.fail('Unexpected push'))
    assert path.read_bytes()==before
    class Client:
        _token='fixture'
    monkeypatch.setattr(dg,'_remote_head',lambda _,slug,branch: actual if branch=='main' else item['head_sha'])
    monkeypatch.setattr(dg,'pull_requests',lambda *a,**kw:[])
    monkeypatch.setattr(dg,'_github_request',lambda *a,**kw:pytest.fail('Unexpected POST'))
    with pytest.raises(ds.DeliverySessionError,match='Partition publication'):
        dg.pr(item['id'],yes=True,state_root=state,client=Client())
    assert path.read_bytes()==before
