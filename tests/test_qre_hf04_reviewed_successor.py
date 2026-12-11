"""Reviewed successors must preserve the existing branch and session lineage."""
import subprocess

import pytest

from devtool import delivery_session as ds, launcher_v4_package as p
from devtool import launcher_v4_merge as route, reviewed_merge_successor as successor
from devtool import reviewed_successor_push as guard
from tests.test_launcher_v4_reviewed_merge import args, data, attested, carrier  # noqa: F401
from tests.test_native_merge_delivery import git, merge  # noqa: F401


@pytest.fixture
def advance(attested):  # noqa: F811
    c = attested
    git(c.primary,'fetch',str(c.source),c.m['upstream_commit'])
    git(c.primary,'worktree','add','-b',c.m['branch'],str(c.dest),c.m['upstream_commit'])
    c.m.update(schema=p.MERGE_SUCCESSOR_SCHEMA, predecessor_pr=85)
    c.raw=p.build_data(data(c.m,c.bundle.read_bytes()),protocol=p.MERGE_SCHEMA)
    c.pkg=p.load_bytes(c.raw,p.sha(c.raw));c.path.write_bytes(c.raw)
    return c


def test_successor_lifecycle(advance):
    c=advance; flags=['--primary',str(c.primary)]
    old=ds.start(c.dest,base='main',base_sha=c.m['base_commit'])
    journal=next((c.dest.parent/'private'/'delivery'/'sessions').glob('*.json'))
    before=journal.read_bytes()
    assert route.execute_merge(args(c,'diagnose',*flags),c.pkg)[1]['snapshot_only']
    with pytest.raises(ValueError,match='approval'):
        route.execute_merge(args(c,'lifecycle',*flags,'--approve-apply'),c.pkg)
    assert git(c.dest,'rev-parse','HEAD')==c.m['upstream_commit']
    rc,result=route.execute_merge(args(c,'lifecycle',*flags,'--approve-prepare','--approve-apply','--approve-recovery'),c.pkg)
    assert rc==0 and result['operation']=='admitted-reviewed-successor'
    row=result['session'];assert row['id']!=old['id']
    assert row['reviewed_predecessor']['session_id']==old['id']
    assert journal.read_bytes()==before
    assert git(c.dest,'rev-parse','HEAD')==c.m['merge_commit']
    again=route.execute_merge(args(c,'lifecycle'),c.pkg)[1]
    assert again['session']['id']==row['id'] and not again['operation_replayed']
    assert journal.read_bytes()==before


def test_dirty_predecessor_refusal(advance):
    c=advance;(c.dest/'untracked').write_text('preserve')
    with pytest.raises((RuntimeError,ValueError),match='DIRTY'):
        successor.checkout(c.primary,c.dest,c.m)
    assert git(c.dest,'rev-parse','HEAD')==c.m['upstream_commit']


def test_unresolved_predecessor_refusal(advance):
    c=advance;old=ds.start(c.dest,base='main',base_sha=c.m['base_commit'])
    ds.record_intent(old['id'],'push','unfinished',approved=True)
    with pytest.raises(ValueError,match='unresolved'):
        successor.preview(c.dest,c.m)


def test_strict_schema(carrier):  # noqa: F811
    m=carrier.m
    assert p.merge_binding(m)==m
    for invalid in (dict(m,predecessor_pr=85),dict(m,schema=p.MERGE_SUCCESSOR_SCHEMA),dict(m,schema=p.MERGE_SUCCESSOR_SCHEMA,predecessor_pr=True),dict(m,schema=p.MERGE_SUCCESSOR_SCHEMA,predecessor_pr=0)):
        with pytest.raises(ValueError):p.merge_binding(invalid)


@pytest.mark.parametrize('drift',[False,True])
def test_native_advertisement_guard(merge,tmp_path,drift):  # noqa: F811
    repo,m=merge; remote=tmp_path/'remote.git';git(tmp_path,'init','--bare',str(remote))
    old=m['upstream_commit'];new=m['merge_commit'];ref='refs/heads/'+m['branch']
    advertised=m['base_commit'] if drift else old
    git(repo,'push',str(remote),advertised+':'+ref)
    hooks=guard.install(tmp_path/'hooks',m['branch'],old,new)
    result=subprocess.run(['git','-C',str(repo),'-c','core.hooksPath='+str(hooks),'push',str(remote),new+':'+ref],capture_output=True,text=True)
    assert (result.returncode!=0)==drift
    assert git(remote,'rev-parse',ref)==(advertised if drift else new)


def _admit(c):
    return route.execute_merge(args(c,'lifecycle','--primary',str(c.primary),'--approve-prepare','--approve-apply','--approve-recovery'),c.pkg)[1]['session']


def test_crash_after_git_before_journal(advance,monkeypatch):
    c=advance;old=ds.start(c.dest,base='main',base_sha=c.m['base_commit'])
    original=ds._write
    def fail(path,record):
        if record.get('reviewed_predecessor'):
            raise OSError('simulated journal publication failure')
        original(path,record)
    monkeypatch.setattr(ds,'_write',fail)
    with pytest.raises(OSError,match='publication failure'):_admit(c)
    assert git(c.dest,'rev-parse','HEAD')==c.m['merge_commit']
    monkeypatch.setattr(ds,'_write',original)
    result=_admit(c)
    assert result['reviewed_predecessor']['session_id']==old['id']
    assert len(list((c.dest.parent/'private'/'delivery'/'sessions').glob('*.json')))==2


def test_sealed_journal(advance):
    c=advance;old=ds.start(c.dest,base='main',base_sha=c.m['base_commit'])
    path=ds._path(ds._state_root(identity=old['id']),old['id']);raw=path.read_bytes()
    _admit(c)
    row=ds._read(path);row['events'].append({'kind':'late-observation'})
    with pytest.raises(ds.DeliverySessionError,match='sealed'):
        ds._write(path,row)
    assert path.read_bytes()==raw


def test_remote_pr_and_push_reconciliation(advance,monkeypatch,tmp_path):
    from devtool import delivery_github as dg
    c=advance;sid=_admit(c)['id'];m=c.m
    remote=tmp_path/'remote.git';git(tmp_path,'init','--bare',str(remote))
    ref='refs/heads/'+m['branch']
    git(c.dest,'push',str(remote),m['upstream_commit']+':'+ref,m['base_commit']+':refs/heads/main')
    def probe(root,branch):
        r=subprocess.run(['git','-C',str(remote),'rev-parse','--verify','refs/heads/'+branch],capture_output=True,text=True)
        return r.stdout.strip() if not r.returncode else None
    pr_number=[85];calls=[]
    def inventory(*a,**kw):
        assert kw['inventory_state']=='all'
        return [{'number':pr_number[0],'state':'open','head':{'repo':{'full_name':m['repository']},'ref':m['branch'],'sha':probe(None,m['branch']),'label':'example:'+m['branch']},'base':{'repo':{'full_name':m['repository']},'ref':'main','sha':m['base_commit']}}]
    monkeypatch.setattr(dg,'pull_requests',inventory)
    def publish(root,branch):
        calls.append(branch)
        argv=dg._push_argv(branch,reviewed_source=m['merge_commit'],reviewed_predecessor=m['upstream_commit'])
        assert '--force' not in ' '.join(argv)
        hooks=guard.install(tmp_path/'remote-hooks',branch,m['upstream_commit'],m['merge_commit'])
        argv[-2]=str(remote)
        return subprocess.run(['git','-C',root,'-c','core.hooksPath='+str(hooks),*argv],capture_output=True,text=True)
    kw=dict(remote_probe=probe,git_push=publish,successor_client=object())
    pr_number[0]=86
    with pytest.raises(ds.DeliverySessionError,match='existing'):
        dg.push(sid,yes=True,**kw)
    assert ds.status(sid)['intents']==[] and not calls
    pr_number[0]=85
    assert dg.push(sid,**kw)['state']=='PUSH_REQUIRES_APPROVAL'
    assert dg.push(sid,yes=True,**kw)['pushed_now']
    assert not dg.push(sid,yes=True,**kw)['pushed_now']
    assert calls==[m['branch']] and probe(None,m['branch'])==m['merge_commit']
