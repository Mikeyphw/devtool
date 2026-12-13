"""Graph QRE26 historical artifact reuse, native composition and retention."""
from copy import deepcopy
import json
from zipfile import ZipFile

from devtool import source_reuse as s, qualification_composition as composition
from test_eor13_source_reuse import BRANCH, REPO, SLUG, commit, git
from test_qre04_partial_qualification import make  # noqa: F401
from test_qre06_artifact_reuse import configured, FILES


def test_historical_graph_artifacts_are_reauthenticated_and_materialized(make, monkeypatch):
    f = configured(make, monkeypatch)
    api = f.api; root = f.root
    # Execute the original PR and verify its corresponding push.
    original = {gid: f.host(gid, 'pull_request') for gid in f.gates}
    prior = {gid: f.host(gid, 'push') for gid in f.gates}
    assert all(row['mode'] == 'reused' for row in prior.values())
    old_base, old_head, anchor = f.base, f.head, f.target
    prs = {7: deepcopy(api.pr)}
    old_get = api._get
    def get(path):
        if '/git/commits/' in path:
            sha = path.rsplit('/',1)[1]
            return {'sha':sha,'tree':{'sha':git(root,'rev-parse',sha+'^{tree}')},
                    'parents':[{'sha':p} for p in git(root,'show','-s','--format=%P',sha).split()]}
        if '/pulls/' in path:
            return deepcopy(prs[int(path.rsplit('/',1)[1])])
        return old_get(path)
    monkeypatch.setattr(api, '_get', get)
    monkeypatch.setattr(api,'exact_workflow_runs',lambda slug,wid,sha,branch,*,event:
        [deepcopy(r) for r in api.rows.values() if (r['workflow_id'],r['head_sha'],r['head_branch'],r['event']) == (wid,sha,branch,event)])
    monkeypatch.setattr(api,'commit_pull_requests',lambda slug,sha:
        [{'number':n} for n,p in prs.items() if p['merge_commit_sha']==sha])

    def new_run(wid,event,sha,number=None,base=None):
        template=api.ids[wid,event];rid=max(api.rows)+1
        row=deepcopy(api.rows[template]);row.update(id=rid,head_sha=sha,
            pull_requests=[] if number is None else [{'number':number,'head':{'sha':sha},'base':{'sha':base,'ref':BRANCH}}])
        api.rows[rid]=row;api.jobs[rid]=[dict(j,id=rid*100+i,run_id=rid) for i,j in enumerate(deepcopy(api.jobs[template]))]
        return rid

    def host(gid,sha,event,rid,*,base=None,head=None,number=8):
        gate=f.gates[gid];git(root,'checkout','--detach',sha)
        event_path=f.tmp/f'historical-event-{rid}.json'
        event_path.write_text(json.dumps({'number':number,'pull_request':{'base':{'sha':base,'ref':BRANCH,'repo':REPO},
                           'head':{'sha':head,'ref':'feature','repo':REPO}}}))
        ref='refs/heads/main' if event=='push' else f'refs/pull/{number}/merge'
        env={'GITHUB_REPOSITORY':SLUG,'GITHUB_REPOSITORY_ID':'99','GITHUB_SHA':sha,'GITHUB_EVENT_NAME':event,
             'RUNNER_OS':'Linux','RUNNER_ARCH':'X64','GITHUB_RUN_ID':str(rid),'GITHUB_RUN_ATTEMPT':'1',
             'GITHUB_WORKFLOW_REF':SLUG+'/'+gate['workflow_path']+'@'+ref,'GITHUB_REF':ref,'GITHUB_EVENT_PATH':str(event_path),
             'GITHUB_JOB':gate['_workflow_graph']['nodes'][gate['_workflow_node']]['job_key']}
        output=f.tmp/f'hist-{gid}-{rid}'/'source-reuse.json'
        if s.artifact_gate(gate):
            output=output.parent/'source-reuse-output'/output.name;output.parent.parent.mkdir()
        else:output.parent.mkdir()
        row=s.hosted(root,gid,output,env,api);api.put_gate(gate,row)
        if s.artifact_gate(gate):
            path=next(p for _,(run,name,p) in api.artifacts.items() if run==rid and name==s.artifact_name(gate,rid,1))
            with ZipFile(path,'a') as z:
                for name in FILES:z.write(output.parent/name,name)
        return row

    git(root,'checkout','--detach',anchor)
    cfg={'schema':s.HISTORY_SCHEMA,'repository':SLUG,'repository_id':99,'base_branch':BRANCH,'policy_sha256':f.policy['sha256'],
         'roots':{gid:{'event':'pull_request','commit':anchor,'pr_number':7} for gid in f.gates}}
    (root/s.HISTORY_POLICY).write_text(json.dumps(cfg))
    base=commit(root,'independent prior-base history review');api.register(base)
    enrollment={wid:new_run(wid,'push',base) for wid in (42,43)}
    for gid,g in f.gates.items():assert host(gid,base,'push',enrollment[g['workflow_id']])['mode']=='executed'
    (root/'README.md').write_text('new infrastructure docs\n')
    head=commit(root,'new PR');tree=git(root,'rev-parse',head+'^{tree}')
    tested=git(root,'commit-tree',tree,'-p',base,'-p',head,'-m','new synthetic merge')
    target=git(root,'commit-tree',tree,'-p',base,'-p',head,'-m','new actual merge')
    for sha in (head,tested,target):api.register(sha)
    prs[8]={'number':8,'state':'closed','merged':True,'merge_commit_sha':target,'base':{'ref':BRANCH,'repo':REPO},
            'head':{'ref':'feature','sha':head,'repo':REPO}}
    api.branch=target
    new_pr={wid:new_run(wid,'pull_request',head,8,base) for wid in (42,43)}
    new_push={wid:new_run(wid,'push',target) for wid in (42,43)}
    f.binding.update(number=8,base_sha=base,head_sha=head,source_tree=tree);f.proof.update(merge_commit=target)
    f.evidence={'runs':[{'workflow_id':wid,'run_id':rid,'attempt':1} for wid,rid in new_push.items()]}
    f.calls.clear();f.payload['app.apk']=b'fresh capsule would produce different bytes'
    for gid,g in f.gates.items():
        row=host(gid,tested,'pull_request',new_pr[g['workflow_id']],base=base,head=head)
        assert row['mode']=='reused' and row['original']['run_id']==original[gid]['run_id']
    for gid,g in f.gates.items():
        row=host(gid,target,'push',new_push[g['workflow_id']])
        assert row['mode']=='reused'
    assert f.calls==[]
    observed=s.observe(root,api,f.binding,f.proof,f.push_policy,f.evidence)
    assert observed['qualified'],observed
    result=s.materialize_verified_artifacts(root,api,f.binding,f.proof,f.push_policy,f.evidence,'lint',f.tmp/'materialized')
    assert not result['release_qualified']
    assert (f.tmp/'materialized/app.apk').read_bytes()==FILES['app.apk']
    policy=s.load_policy(root,base,head,SLUG,99,BRANCH);gate=next(g for g in policy['gates'] if g['id']=='lint')
    merge=s.merge_binding(api,policy,8,target)
    for event,rid in [('pull_request',new_pr[43]),('push',new_push[43])]:
        evidence=composition._source_evidence(root,api,policy,gate,merge,{'event':event,'run_id':rid,'run_attempt':1})
        assert evidence['state']=='INPUT_EQUIVALENT_REUSED'
        assert composition._source_stamp(root,api,policy,gate,evidence,merge)
    # Expiry/corruption of the actual root invalidates the current artifact.
    path=next(p for _,(rid,name,p) in api.artifacts.items() if rid==original['lint']['run_id'] and name==s.artifact_name(gate,rid,1))
    path.write_bytes(b'bad zip')
    assert not s.observe(root,api,f.binding,f.proof,f.push_policy,f.evidence)['qualified']
