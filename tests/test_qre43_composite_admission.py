"""Actual reviewed language-neutral composition through the production entry."""
from pathlib import Path
import json
import shutil
import subprocess
import sys

import pytest

from devtool import qualification_composite_admission as admission
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_graph_session as session
from devtool import qualification_selective_invalidation as graph
from devtool import local_source_qualification as q
from test_qre41_guest_gate import scenario, runtime, options, commit  # noqa: F401


def save(path, value):
    raw=q.canonical(value); path.write_bytes(raw); return guest.sha(raw)


def build(scenario, tmp_path, languages=('python','javascript'), external=False, fresh=False, warm=False):
    root,store,_,template,node=scenario
    sources={'python':('entry.py','def qualify():\n    from devtool import emit\n    emit("python")\n    return 0\n',guest.vm.PYTHON_ABI),
             'javascript':('entry.js','const d=require("devtool");module.exports=()=>{d.emit("javascript");return 0;};',guest.vm.JAVASCRIPT_ABI)}
    reviews={}; contracts=[]; requirements=[]
    for lang in languages:
        name, source, abi=sources[lang]; (root/name).write_text(source)
        reviews[lang]={**template,'gate':lang,'module':name,'abi':abi,'fuel':20000}
        contracts.append({'id':lang,'paths':template['paths'],'profile':'deterministic-guest','requires':[],'resources':[]})
        requirements.append({'id':lang+'-behavior','gates':[{'scope':'local-source','gate':lang}]})
    if len(languages)>1:
        requirements.append({'id':'combined-behavior','gates':[{'scope':'local-source','gate':lang} for lang in languages]})
    if external:
        requirements.append({'id':'browser-behavior','gates':[{'scope':'browser','gate':'browser-test'}]})
    base=commit(root,'language fixtures')
    plan=graph.plan(root,base,base,contracts,contracts)
    policy={'schema':graph.GRAPH_REVIEW,'repository':template['repository'],'repository_id':template['repository_id'],
            'previous_gates':contracts,'gates':contracts,'reviews':{k:e.digest(v) for k,v in reviews.items()},
            'retired_gates':{},'integration_gates':[],'plan_sha256':plan['plan_sha256']}
    request={'schema':session.SCHEMA,'base':base,'target':base,'store':str(store),'node':str(node),
             'plan':plan,'graph_review':policy,'graph_pin':e.digest(policy),'reviews':reviews,'external':{},'lanes':[],'fresh':fresh}
    if warm:
        # Warm only the first gate. The composite comparison must execute the
        # other gate fresh and verify the first against an independent run.
        first=contracts[0]; gid=first['id']
        # graph adapter binds the gate contract; warm an actual one-gate graph.
        old_plan=graph.plan(root,base,base,[first],[first]); old={**policy,'previous_gates':[first],'gates':[first],
            'reviews':{gid:policy['reviews'][gid]},'plan_sha256':old_plan['plan_sha256']}
        assert graph.execute_local_graph(root,store,old_plan,base,base,[first],[first],old,e.digest(old),{gid:reviews[gid]},node=node)['local_coverage_complete']
    if not fresh:
        request['independent_store']=str(q.private(tmp_path/'independent',create=True))
    request_path=tmp_path/'graph.json'; request_pin=save(request_path,request)
    review={'schema':admission.REVIEW,'repository':template['repository'],'repository_id':template['repository_id'],
            'source':base,'source_tree':plan['target_tree'],'graph_request_sha256':request_pin,
            'reader_sha256':q.file_hash(Path(admission.__file__))[0],'requirements':requirements,'hosted':None}
    path=tmp_path/'composite.json'; pin=save(path,review)
    return root,request_path,path,pin,review,request


def run(args, sid='composite'):
    root,graph_path,path,pin,*_=args
    return admission.execute(root,path,pin,graph_path,sid)


@pytest.mark.parametrize('language',['python','javascript'])
def test_actual_single_language(scenario,tmp_path,language):
    args=build(scenario,tmp_path,(language,),fresh=True)
    result=run(args)
    assert result['reviewed_coverage_complete'] and len(result['gates'])==1
    assert result['gates'][0]['state']=='FRESH_VERIFIED'
    assert not result['skip_authorized'] and not result['merge_authorized']
    if language=='python':
        root,store,_,_,_=scenario
        gate=args[-1]['reviews'][language]
        receipt=guest._scope(store,gate)/'attempt-000001/result.json'
        receipt.write_bytes(receipt.read_bytes().replace(b'EXECUTED_PASS',b'EXECUTED_FAIL'))
        with pytest.raises(guest.ERRORS,match='EVIDENCE_DIGEST_CHANGED'):
            run(args)


def test_real_mixed_fresh_reused_shared_credit_and_resume(scenario,tmp_path):
    args=build(scenario,tmp_path,warm=True)
    result=run(args)
    assert result['reviewed_coverage_complete'],result
    assert len(result['gates'])==2 and len(result['requirements'])==3
    assert {r['gate']:r['state'] for r in result['gates']}=={'python':'REUSED_VERIFIED','javascript':'FRESH_VERIFIED'}
    assert all(r['satisfied'] for r in result['requirements']) and run(args)==result


def test_browser_stays_pending_cli(scenario,tmp_path):
    root,graph_path,path,pin,*_=build(scenario,tmp_path,('javascript',),external=True,fresh=True)
    proc=subprocess.run([sys.executable,'-B','-m',admission.__name__,'--repo',str(root),'--review',str(path),
                        '--review-sha256',pin,'--graph-request',str(graph_path),'--session-id','browser'],capture_output=True,text=True,timeout=90)
    assert proc.returncode==3,proc.stderr
    result=q.parse(proc.stdout.encode()); assert not result['reviewed_coverage_complete']
    assert {r['scope']:r['state'] for r in result['gates']}=={'local-source':'FRESH_VERIFIED','browser':'PENDING_EXTERNAL'}


@pytest.mark.parametrize('mutation,reason',[
    ('missing','COMPOSITE_LOCAL_ROSTER_MISMATCH'),('foreign','COMPOSITE_LOCAL_ROSTER_MISMATCH'),
    ('duplicate','COMPOSITE_OVERLAPPING_REQUIREMENT'),('wrong-source','COMPOSITE_SOURCE_OR_REPOSITORY_CHANGED'),
    ('wrong-reader','COMPOSITE_REVIEW_CHANGED'),('unreviewed','TRUSTED_DIGEST_MISMATCH'),
    ('wrong-scope','COMPOSITE_LOCAL_ROSTER_MISMATCH'),('duplicate-requirement','COMPOSITE_REQUIREMENT_ROSTER'),
    ('no-baseline','COMPOSITE_FRESH_OR_COMPARISON_REQUIRED'),('blank-graph-pin','COMPOSITE_REVIEW_CHANGED')])
def test_refuse_invalid_review_before_execution(scenario,tmp_path,mutation,reason):
    root,graph_path,path,pin,review,request=build(scenario,tmp_path,('python',),fresh=True)
    if mutation=='missing': review['requirements']=[{'id':'browser','gates':[{'scope':'browser','gate':'test'}]}]
    elif mutation=='foreign': review['requirements'][0]['gates'][0]['gate']='not-current'
    elif mutation=='duplicate': review['requirements'][0]['gates']*=2
    elif mutation=='wrong-source': review['source']='0'*40
    elif mutation=='wrong-reader': review['reader_sha256']='0'*64
    elif mutation=='wrong-scope': review['requirements'][0]['gates'][0]['scope']='native'
    elif mutation=='duplicate-requirement': review['requirements']*=2
    elif mutation=='no-baseline': request['fresh']=False; review['graph_request_sha256']=save(graph_path,request)
    elif mutation=='blank-graph-pin': review['graph_request_sha256']=None
    elif mutation=='unreviewed': review['requirements'][0]['id']='changed'
    newpin=save(path,review)
    with pytest.raises((e.InputRefusal,q.Refusal),match=reason):
        admission.execute(root,path,pin if mutation=='unreviewed' else newpin,graph_path,'invalid')


from test_qre12_qualification_composition import composed, SID  # noqa: E402,F401
from test_qre41_native_build_isolation import native_runtime, toolchain  # noqa: E402,F401
from devtool import qualification_native_build as native_build, qualification_native_gate as native_gate  # noqa: E402


def test_real_local_and_hosted_composition(composed,native_runtime,options,tmp_path):
    f=composed; root=f.ci_root; store=q.private(tmp_path/'local-store',create=True)
    # The native delivery session is tied to the original feature worktree;
    # local qualification is tied to the exact merged target.
    chain=toolchain({'/bin/sh':'/bin/sh'})
    contract={'id':'shell','paths':['tools/producer.py'],'requires':[],'resources':[],'profile':'native'}
    execution={'schema':native_build.SCHEMA,'paths':contract['paths'],'external':{},
               'argv':['/bin/sh','-c','test -r /src/tools/producer.py && printf checked'],
               'environment':{},'toolchain':chain,'runtime':native_runtime,'timeout':30}
    gate={'schema':native_gate.REVIEW,'repository':f.selection['repository'],'repository_id':99,
          'gate':'shell','paths':contract['paths'],'requires':[],'adapter':native_build.ADAPTER,
          'execution':execution,'preflight':None}
    plan=graph.plan(root,f.target,f.target,[contract],[contract])
    policy={'schema':graph.GRAPH_REVIEW,'repository':gate['repository'],'repository_id':99,
            'previous_gates':[contract],'gates':[contract],'reviews':{'shell':e.digest(gate)},
            'retired_gates':{},'integration_gates':[],'plan_sha256':plan['plan_sha256']}
    req={'schema':session.SCHEMA,'base':f.target,'target':f.target,'store':str(store),'node':str(options['node']),
         'plan':plan,'graph_review':policy,'graph_pin':e.digest(policy),'reviews':{'shell':gate},'external':{},'lanes':[],'fresh':True}
    req_path=tmp_path/'composite-graph.json'; req_pin=save(req_path,req)
    selection=tmp_path/'composite-selection.json'; selection_pin=save(selection,f.selection)
    refs=[{'scope':'native','gate':'shell'},*({'scope':'hosted-source','gate':gid} for gid in f.selection['gates']),{'scope':'ci24','gate':'ci24'}]
    review={'schema':admission.REVIEW,'repository':gate['repository'],'repository_id':99,
            'source':f.target,'source_tree':plan['target_tree'],'graph_request_sha256':req_pin,
            'reader_sha256':q.file_hash(Path(admission.__file__))[0],
            'requirements':[{'id':'local-and-hosted','gates':refs}],
            'hosted':{'repo':str(f.root),'ci24_repo':str(root),'session':SID,'selection':str(selection),'selection_sha256':selection_pin}}
    path=tmp_path/'composite-review.json'; pin=save(path,review)
    report=admission.execute(root,path,pin,req_path,'integrated',client=f.api)
    assert report['reviewed_coverage_complete'],report
    assert len(report['gates'])==5 and report['hosted_report']['composition_qualified']
    assert report['gates'][-1]['scope']=='native' and report['gates'][-1]['state']=='FRESH_VERIFIED'
    # Derivation must use the prior policy roster, not the evidence selectors.
    derived = {**review, 'requirements':[], 'derive_requirements':True}
    _, _, _, required = admission._review(root,path,save(path,derived),req_path)
    assert required == {(ref['scope'],ref['gate']) for ref in refs}
    save(path,review)
    # Provider drift invalidates the hosted credit, not the completed local gate.
    f.ci_run['conclusion']='failure'
    result=admission.execute(root,path,pin,req_path,'integrated',client=f.api)
    assert not result['reviewed_coverage_complete'] and result['gates'][-1]['satisfied']
    assert not next(r for r in result['gates'] if r['scope']=='ci24')['satisfied']
    # Omitting a required hosted gate cannot be repaired by counting a
    # similarly named local gate; the original policy roster is authoritative.
    review['requirements'][0]['gates']=[ref for ref in refs if ref['gate']!='lint']
    with pytest.raises(e.InputRefusal,match='COMPOSITE_HOSTED_ROSTER_CHANGED'):
        admission.execute(root,path,save(path,review),req_path,'integrated',client=f.api)


# Opt-in derivation uses canonical committed TestSpec declarations, with the
# existing independently reviewed graph and actual toolchains.
def derived_project(scenario,tmp_path,native_runtime,*,shell='/bin/bash',with_go=True):
    root,_,_,template,_=scenario
    args=build(scenario,tmp_path,('python','javascript'),fresh=True)
    _,req_path,path,_,review,request=args
    policy=request['graph_review']; contracts=policy['gates']; reviews=request['reviews']
    declarations=[]
    def add(tid, gid, command, chain, env=None, deps=(), threads=False):
        env=env or {}; paths=['*']
        contracts.append({'id':gid,'paths':paths,'requires':list(deps),'resources':[],'profile':'native'})
        reviews[gid]={'schema':native_gate.REVIEW,'repository':template['repository'],'repository_id':template['repository_id'],
                      'gate':gid,'paths':paths,'requires':list(deps),'adapter':native_build.ADAPTER,'preflight':None,
                      'execution':{'schema':native_build.SCHEMA,'paths':paths,'external':{},'argv':command,
                                   'environment':env,'toolchain':chain,'runtime':native_runtime,'timeout':30,
                                   'execution_policy':{'threads':threads,'scratch_executable':False,'aggregate':None}}}
        declarations.append({'id':tid,'runner':'command','command':command,'cwd':'.','timeout_seconds':30,'env':env})
    (root/'check.sh').write_text('set -eu\n[[ $((2+3)) -eq 5 ]]\nprintf "shell-ok\\n"\n')
    add('shell-check','shell-native',[shell,'check.sh'],toolchain({shell:shell}))
    if with_go:
        go=shutil.which('go')
        if not go: pytest.skip('Go compiler unavailable')
        go_tool=Path(subprocess.check_output([go,'env','GOTOOLDIR'],text=True).strip())/'compile'
        if not go_tool.is_file(): pytest.skip('Go native compiler unavailable')
        (root/'check.go').write_text('package sample\nfunc Sum(a,b int) int { return a+b }\n')
        chain={'usr/bin/go-compile':{'path':str(go_tool.resolve()),'sha256':q.file_hash(go_tool)[0],'mode':'100755'}}
        add('go-check','go-native',['/usr/bin/go-compile','-p','sample','-o','/tmp/check.o','check.go'],chain,
            {'GOMAXPROCS':'1'},deps=('shell-native',),threads=True)
        declarations[-1]['dependencies']=['shell-check']
    def tomlval(v):
        return json.dumps(v) if not isinstance(v,dict) else '{'+', '.join(k+' = '+json.dumps(x) for k,x in v.items())+'}'
    def config(rows, extra=""):
        (root/'.devtool.toml').write_text('[project]\nrunner="command"\nroot="."\n'+'\n'.join(
            '\n[[test]]\n'+'\n'.join(k+' = '+tomlval(v) for k,v in r.items()) for r in rows)+extra)
    def refresh(rows=declarations, extra=''):
        config(rows,extra); target=commit(root,'declared qualification fixtures')
        plan=graph.plan(root,target,target,contracts,contracts)
        policy.update(previous_gates=contracts,gates=contracts,reviews={k:e.digest(v) for k,v in reviews.items()},plan_sha256=plan['plan_sha256'])
        request.update(base=target,target=target,plan=plan,graph_pin=e.digest(policy))
        review.update(source=target,source_tree=plan['target_tree'],graph_request_sha256=save(req_path,request),
                      requirements=[],derive_requirements=True)
        return root,req_path,path,save(path,review),review,request
    return refresh, declarations, request


def test_derived_project_go_shell_python_javascript(scenario,tmp_path,native_runtime):
    refresh,_,_=derived_project(scenario,tmp_path,native_runtime)
    args=refresh(); result=run(args,'mixed-derived')
    assert result['reviewed_coverage_complete'],result
    assert {r['gate'] for r in result['gates']}=={'python','javascript','shell-native','go-native'}
    assert {r['id'] for r in result['requirements']} >= {'derived-test-shell-check','derived-test-go-check'}
    assert all(r['state']=='FRESH_VERIFIED' for r in result['gates'])
    assert run(args,'mixed-derived')==result


def test_derived_project_real_zsh(scenario,tmp_path,native_runtime):
    shell=shutil.which('zsh')
    if not shell: pytest.skip('Zsh executable unavailable; not replaced by Bash')
    refresh,_,_=derived_project(scenario,tmp_path,native_runtime,shell=shell,with_go=False)
    result=run(refresh(),'zsh-derived')
    assert result['reviewed_coverage_complete'],result


@pytest.mark.parametrize('mutation', ['missing-command','wrong-env','wrong-timeout','partial-projection','missing-dependency','missing-zsh','required-tool','wrong-binary'])
def test_derived_project_refuses_incomplete_or_mismatched_gate(scenario,tmp_path,native_runtime,mutation):
    refresh,rows,request=derived_project(scenario,tmp_path,native_runtime,with_go=False)
    if mutation=='missing-command': rows.append({'id':'more','runner':'command','command':['/bin/bash','other.sh']})
    elif mutation=='missing-zsh': rows.append({'id':'zsh-required','runner':'command','command':['/usr/bin/zsh','check.sh']})
    elif mutation=='required-tool': rows[0]['required_tools']=['/usr/bin/absent-tool']
    elif mutation=='wrong-binary': rows[0]['command']=['/usr/bin/bash','check.sh']
    elif mutation=='wrong-env': rows[0]['env']={'MODE':'other'}
    elif mutation=='wrong-timeout': rows[0]['timeout_seconds']=60
    elif mutation=='missing-dependency': rows[0]['dependencies']=['missing']
    elif mutation=='partial-projection':
        request['reviews']['shell-native']['paths']=['check.sh']
        request['reviews']['shell-native']['execution']['paths']=['check.sh']
        next(g for g in request['graph_review']['gates'] if g['id']=='shell-native')['paths']=['check.sh']
    args=refresh(); root,gp,rp,pin,*_=args
    with pytest.raises(e.InputRefusal,match='COMPOSITE_PROJECT_(TEST_UNCOVERED_OR_AMBIGUOUS|DEPENDENCY_INVALID)'):
        admission._review(root,rp,pin,gp)


def test_derived_project_external_is_not_local_credit(scenario,tmp_path,native_runtime):
    refresh,rows,_=derived_project(scenario,tmp_path,native_runtime,with_go=False)
    rows.extend([{'id':'device','runner':'command','command':['/bin/bash','check.sh'],'requires_device':True},
                 {'id':'browser','runner':'browser','command':['/bin/bash','check.sh']},
                 {'id':'network','runner':'command','command':['/bin/bash','check.sh'],'requires_network':True},
                 {'id':'unknown-capability','runner':'command','command':['/bin/bash','check.sh'],'required_capabilities':['hardware-token']},
                 {'id':'optional','runner':'command','command':['/bin/false'],'required':False}])
    root,gp,rp,pin,*_=refresh()
    review,_,_,required=admission._review(root,rp,pin,gp)
    assert ('device','derived-external-device') in required and ('browser','derived-external-browser') in required
    assert ('hosted-project','derived-external-network') in required
    assert ('hosted-project','derived-external-unknown-capability') in required
    assert 'derived-test-optional' not in {r['id'] for r in review['requirements']}
    result=admission.execute(root,rp,pin,gp,'external-derived')
    assert not result['reviewed_coverage_complete']
    assert all(not r['satisfied'] and r['state']=='PENDING_EXTERNAL' for r in result['gates'] if r['scope'] in ('device','browser','hosted-project'))


def test_release_composes_existing_verifier_without_device_credit(scenario,tmp_path,monkeypatch):
    from devtool import actions_release
    from test_actions_08_release_security import Client, SIGNER, PKG, patched, archive_file
    root,gp,rp,_,review,_=build(scenario,tmp_path,('python',),fresh=True)
    class Provider(Client):
        def _get(self,path):
            if path == '/repos/'+review['repository']:
                return {'full_name':review['repository'],'id':review['repository_id']}
            assert path == '/repos/'+review['repository']+'/git/commits/'+review['source']
            return {'sha':review['source'],'tree':{'sha':review['source_tree']},'parents':[]}
    policy=tmp_path/'release-policy.json'
    pin=save(policy,{'schema':1,'repository':review['repository'],'workflow':actions_release._WORKFLOW,
                     'ref':'refs/heads/main','source_sha':review['source'],'signer_sha256':SIGNER,
                     'application_id':PKG,'format':'apk','minimum_version_code':7})
    policy.chmod(0o600)
    archive=archive_file(tmp_path); patched(monkeypatch,archive)
    checked=[]
    def attestation(package,policy):
        checked.append(package.read_bytes())
        return {'verified':True}
    monkeypatch.setattr(actions_release,'_attestation',attestation)
    review['release']={'policy':str(policy),'policy_sha256':pin,'run_id':42,'artifact_id':11,'member':'release.apk'}
    review['requirements'].append({'id':'external-scopes','gates':[{'scope':scope,'gate':gid} for scope,gid in
        [('signing','android-package'),('release','android-package'),('device','physical-tests')]]})
    provider=Provider(sha=review['source'])
    result=admission.execute(root,rp,save(rp,review),gp,'release-compose',client=provider)
    assert checked==[b'exact-signed-package'] and result['release_report']['qualified_release']
    states={r['scope']:r for r in result['gates']}
    assert states['signing']['satisfied'] and states['release']['satisfied']
    assert not states['device']['satisfied'] and not result['reviewed_coverage_complete']
    assert not result['release_authorized']
    policy.write_bytes(policy.read_bytes()+b' ')
    with pytest.raises(e.InputRefusal,match='COMPOSITE_RELEASE_POLICY_OR_SOURCE_CHANGED'):
        admission.execute(root,rp,save(rp,review),gp,'release-compose',client=provider)


def test_browser_adapter_refuses_node_substitution(scenario,tmp_path,monkeypatch):
    from devtool import standalone_js_qualification as js
    root,gp,rp,_,review,request=build(scenario,tmp_path,('javascript',),fresh=True)
    br=tmp_path/'browser-review.json'
    # Isolate the composite binding; the original adapter has separate schema
    # tests. Even an otherwise valid Node review may not claim browser credit.
    row={'repository':review['repository'],'post_commit':review['source'],'post_tree':review['source_tree'],
         'base_commit':request['base'],'mode':'node-test'}
    monkeypatch.setattr(js,'review_model',lambda value:value)
    review['browser']={'review':str(br),'review_sha256':save(br,row),'output':str(tmp_path/'out'),
                       'qualifier':str(tmp_path/'qualifier.py')}
    review['requirements'].append({'id':'browser','gates':[{'scope':'browser','gate':'javascript-tests'}]})
    with pytest.raises(e.InputRefusal,match='COMPOSITE_BROWSER_SOURCE_OR_SCOPE_CHANGED'):
        admission._review(root,rp,save(rp,review),gp)


def test_derived_target_uses_default_and_exact_environment(scenario,tmp_path,native_runtime):
    refresh,rows,request=derived_project(scenario,tmp_path,native_runtime,with_go=False)
    rows[0].pop('cwd')
    request['reviews']['shell-native']['execution']['environment']={'MODE':'default'}
    extra='\n[workspace]\ndefault_target="local"\n[targets.local]\nrunner="command"\nroot="."\n[targets.local.env]\nMODE="default"\n[targets.other]\nrunner="command"\nroot="."\n[targets.other.env]\nMODE="other"\n'
    root,gp,rp,pin,review,_=refresh(extra=extra)
    _,_,_,required=admission._review(root,rp,pin,gp)
    assert ('native','shell-native') in required
    review['project_target']='other'
    with pytest.raises(e.InputRefusal,match='COMPOSITE_PROJECT_TEST_UNCOVERED_OR_AMBIGUOUS'):
        admission._review(root,rp,save(rp,review),gp)
    review['project_target']='absent'
    with pytest.raises(e.InputRefusal,match='COMPOSITE_PROJECT_TARGET_UNKNOWN'):
        admission._review(root,rp,save(rp,review),gp)


def test_browser_composes_original_receipt_reader_fixture(scenario,tmp_path,monkeypatch):
    from devtool import standalone_js_qualification as js
    root,gp,rp,_,review,request=build(scenario,tmp_path,('javascript',),fresh=True)
    br=tmp_path/'browser-review.json'; output=q.private(tmp_path/'browser-evidence',create=True)
    row={'repository':review['repository'],'post_commit':review['source'],'post_tree':review['source_tree'],
         'base_commit':request['base'],'mode':'dotcli-browser','expected_tests':len(js.BROWSER_CASES)}
    argv=[sys.executable,'-I','-B',str(js.DOTCLI_BROWSER)]
    plan={'javascript_steps':[{'id':'javascript-tests','argv':argv}]}
    env={'env':{'PATH':'/usr/bin:/bin'}}
    row['environment_sha256']=q.digest(q.canonical(env)); pin=save(br,row)
    # Controlled adapter fixture: exercise the original receipt reader and its
    # actual semantic/log checks, not a real browser qualification.
    monkeypatch.setattr(js,'review_model',lambda value:value)
    monkeypatch.setattr(js,'plan',lambda *a:plan)
    monkeypatch.setattr(js,'environment',lambda *a:env)
    q.publish(output/'plan.json',plan); q.publish(output/'environment.json',env)
    raw=('\n'.join('QRE21_BROWSER_PASS '+case for case in js.BROWSER_CASES)+'\n').encode()
    (output/'javascript-tests.log').write_bytes(raw)
    step={'id':'javascript-tests','argv':argv,'exit_code':0,'executable':str(Path(sys.executable).resolve()),
          'executable_sha256':q.file_hash(sys.executable)[0],'log':'javascript-tests.log','log_sha256':q.digest(raw),
          'worker':str(root),'status':'PASS'}
    q.publish(output/'javascript-tests.json',step)
    q.publish(output/'receipt.json',{'schema':js.SCHEMA,'review_sha256':pin,'plan_sha256':q.digest(q.canonical(plan)),
        'steps':[step],'status':'COMPLETE_JS_EVIDENCE','source_admitted':False,'hosted_ci24_qualified':False,'release_qualified':False})
    review['browser']={'review':str(br),'review_sha256':pin,'output':str(output),'qualifier':str(tmp_path/'qualifier.py')}
    review['requirements'].append({'id':'browser','gates':[{'scope':'browser','gate':'javascript-tests'}]})
    pin=save(rp,review)
    # Verify the production host guard first. Then exercise only the controlled
    # receipt-reader fixture with an isolated-agent environment; no browser
    # execution or hosted qualification is inferred from this fixture.
    with monkeypatch.context() as hosted_env:
        hosted_env.setenv('GITHUB_ACTIONS', 'true')
        with pytest.raises(q.Refusal, match='ISOLATED_LINUX_AGENT_REQUIRED'):
            admission.execute(root,rp,pin,gp,'browser-fixture')
    with monkeypatch.context() as agent_env:
        agent_env.delenv('GITHUB_ACTIONS', raising=False)
        agent_env.delenv('CI24_SHARD', raising=False)
        result=admission.execute(root,rp,pin,gp,'browser-fixture')
        assert result['reviewed_coverage_complete'] and result['browser_report']['status']=='COMPLETE_JS_EVIDENCE'
        (output/'javascript-tests.log').write_bytes(b'# tests 7\n# pass 7\n')
        with pytest.raises(q.Refusal,match='REQUIRED_JS_GATE_FAILED'):
            admission.execute(root,rp,pin,gp,'browser-fixture')


def test_derived_prior_base_configuration_transition(scenario,tmp_path):
    root,gp,rp,_,review,request=build(scenario,tmp_path,('python',),fresh=True)
    config=root/'.devtool.toml'
    config.write_text('[project]\nrunner="command"\nroot="."\n[[test]]\nid="device-check"\nrunner="command"\ncommand=["test-device"]\nrequires_device=true\n')
    base=commit(root,'required device check')
    config.write_text('[project]\nrunner="command"\nroot="."\n')
    target=commit(root,'retire device declaration')
    policy=request['graph_review']; gates=policy['gates']
    plan=graph.plan(root,base,target,gates,gates)
    policy['plan_sha256']=plan['plan_sha256']
    request.update(base=base,target=target,plan=plan,graph_pin=e.digest(policy))
    review.update(source=target,source_tree=plan['target_tree'],graph_request_sha256=save(gp,request),
                  requirements=[],derive_requirements=True)
    with pytest.raises(e.InputRefusal,match='COMPOSITE_PROJECT_TRANSITION_REVIEW_REQUIRED'):
        admission._review(root,rp,save(rp,review),gp)
    review['project_transition_sha256']='0'*64
    with pytest.raises(e.InputRefusal,match='COMPOSITE_PROJECT_TRANSITION_REVIEW_REQUIRED'):
        admission._review(root,rp,save(rp,review),gp)
    review['project_transition_sha256']=admission.project_transition(root,request)
    _,_,_,required=admission._review(root,rp,save(rp,review),gp)
    assert required=={('local-source','python')}


@pytest.mark.parametrize('runner,task,capability,expected',[
    ('android',':app:connectedDebugAndroidTest',[], 'device'),
    ('gradle',':app:deviceDebugAndroidTest',[], 'device'),
    ('android',':app:connectedDebugAndroidTest',['emulator'], 'emulator'),
    ('instrumentation','',[], 'device'),
    ('android',':app:testDebugUnitTest',[], 'hosted-project')])
def test_android_scope_classification(runner,task,capability,expected):
    from devtool.test_model import TestSpec
    spec=TestSpec(id='test',name='test',runner=runner,gradle_tasks=(task,) if task else (),required_capabilities=tuple(capability))
    assert admission._external_scope(spec)==expected


def smoke_fixture(scenario,tmp_path,monkeypatch):
    """Real archive/registry checks with controlled provider and recorded observations.

    The fake APK bytes and receipt cannot establish live device acceptance.
    """
    from devtool import actions_r37_mmrl_device as android, actions_artifacts, artifact_registry
    from test_r37_mmrl_paired_device import make_fixture
    import hashlib
    root,store,base,template,node=scenario
    subprocess.run(['git','-C',str(root),'remote','set-url','origin','https://github.com/'+android.REPO+'.git'],check=True)
    args=build((root,store,base,{**template,'repository':android.REPO},node),tmp_path,('python',),fresh=True)
    root,gp,rp,_,review,request=args
    plan,archives=make_fixture(tmp_path,android)
    plan['source_sha']=review['source']
    # Rebind all synthetic fixture source receipts to the real fixture commit.
    import zipfile
    for path in archives.values():
        with zipfile.ZipFile(path) as z:
            members={name:z.read(name) for name in z.namelist()}
        with zipfile.ZipFile(path,'w') as z:
            for name,data in members.items():
                if name.endswith('.json'):
                    data=data.replace(b'a'*40,review['source'].encode())
                z.writestr(name,data)
    rows=[]
    for n,role in enumerate(android.ROLES,1):
        rows.append({'name':f'{android.ROLE_NAME[role]}-attempt1','id':n,'run_id':plan['run_id'],'run_attempt':1,
                     'head_sha':review['source'],'expired':False,'digest':'sha256:'+hashlib.sha256(archives[role].read_bytes()).hexdigest()})
    remote={'completed':True,'conclusion':'success','event':'workflow_dispatch','workflow_id':12,
            'run_attempt':1,'head_sha':review['source']}
    class Provider:
        def workflow(self,*_):return {'id':12}
        def _get(self,path):
            if path=='/repos/'+android.REPO:
                return {'full_name':android.REPO,'id':review['repository_id']}
            assert path=='/repos/'+android.REPO+'/git/commits/'+review['source']
            return {'sha':review['source'],'tree':{'sha':review['source_tree']},'parents':[]}
    provider=Provider()
    monkeypatch.setattr(android,'artifact_list',lambda *_:{'remote_run':remote,'artifacts':rows})
    live=android.select(provider,android.REPO,plan['run_id'],1,review['source'],plan['app_sha256'],plan['test_sha256'],plan['signer_sha256'])
    # Use the real imported-pair inspection, registry and cross-archive reader.
    # Provider archive authentication is a fixture, not a real GitHub exchange.
    def verify(client,slug,run_id,artifact_id,repo):
        row=rows[artifact_id-1]; role=android.ROLES[artifact_id-1]
        assert slug==android.REPO and run_id==plan['run_id']
        assert hashlib.sha256(archives[role].read_bytes()).hexdigest()==row['digest'][7:]
        return {'repository':slug,'run_id':run_id,'artifact_id':artifact_id,'sha256':row['digest'][7:],
                'file':str(archives[role]),'archive_verified':True}
    monkeypatch.setattr(actions_artifacts,'verify_download',verify)
    dest=android._local_path(root,live); dest.parent.mkdir(parents=True)
    targets=android._apk_targets(root,live)
    registry_ids={role:'test-'+role for role in ('app','test')}
    records=[]
    for role,member in [('app',android.APP_MEMBER),('test',android.TEST_MEMBER)]:
        with zipfile.ZipFile(archives[role]) as z: targets[role].write_bytes(z.read(member))
        records.append({'id':registry_ids[role],'sha256':plan[role+'_sha256'],'path':str(targets[role].relative_to(root)),
                        'metadata':{'remote_repository':android.REPO,'remote_run_id':plan['run_id'],'remote_run_attempt':1,
                            'remote_head_sha':review['source'],'remote_actions_artifact_authenticated':True,'pair_role':role,
                            'signer_sha256':plan['signer_sha256']}})
    registry=artifact_registry.registry_path(root); registry.parent.mkdir(parents=True,exist_ok=True)
    registry.write_text(json.dumps({'items':records}))
    artifacts={role:{'id':live['artifacts'][role]['id'],'digest':live['artifacts'][role]['digest']} for role in android.ROLES}
    receipt={'schema':'devtool.r37.pair-import.v1','status':'IMPORTED_VERIFIED_DEBUG_PAIR','repository':android.REPO,
             'workflow':android.WORKFLOW,'source_sha':review['source'],'run_id':plan['run_id'],'attempt':1,
             'app_sha256':plan['app_sha256'],'test_sha256':plan['test_sha256'],'signer_sha256':plan['signer_sha256'],
             'remote_actions_artifact_authenticated':True,'apk_signatures_independently_verified':True,
             'device_qualified':False,'release_qualified':False,'registry_ids':registry_ids,'artifacts':artifacts}
    dest.write_text(json.dumps(receipt))
    raw={'status':'passed','executed':3,'passed':3,'skipped':0,'failed':0,'returncode':0,
         'device_serial':'emulator-5554','runner':android.TEST_PACKAGE+'/'+android.RUNNER,
         'target_package':android.APP_PACKAGE,'test_package':android.TEST_PACKAGE}
    report={'schema':'devtool.r37.mmrl-device.v1','status':'PASS','debug_device_smoke_qualified':True,
            'device_qualified':False,'debug_device_qualified':False,'qualification_verdict':'PASSED_DEBUG_DEVICE_SMOKE_ONLY',
            'consumer_qualified':False,'release_qualified':False,'build_source_sha':review['source'],'run_id':plan['run_id'],
            'attempt':1,'workflow':android.WORKFLOW,'app_sha256':plan['app_sha256'],'test_sha256':plan['test_sha256'],
            'signer_sha256':plan['signer_sha256'],'registry_ids':registry_ids,'remote_artifacts':artifacts,
            'test_class':'com.dergoogler.mmrl.acceptance.OfficialDebugAcceptanceTest','expected_test_count':3,
            'instrumentation_returncode':0,'instrumentation':raw,
            'device':{'serial':'emulator-5554','state':'device','emulator':True,'physical':False},
            'crash_anr':{'status':'PASS','matching_crash_or_anr':False,'fresh_boundary_verified':True},
            'coverage':{k:'PASS' for k in ('instrumentation_suite','package_identity','crash_anr','launcher_resolves','startup_stability')}}
    return args,provider,plan,report,raw,targets,rows


def test_existing_android_smoke_composition(scenario,tmp_path,monkeypatch):
    args,provider,plan,report,raw,targets,rows=smoke_fixture(scenario,tmp_path,monkeypatch)
    root,gp,rp,_,review,_=args
    cfg={'scope':'emulator'}
    for key,value in [('plan',plan),('report',report),('instrumentation',raw)]:
        path=tmp_path/(key+'.json'); cfg[key]=str(path); cfg[key+'_sha256']=save(path,value)
    review['android_smoke']=cfg
    review['requirements'].append({'id':'smoke','gates':[{'scope':'emulator','gate':'mmrl-r37-debug-smoke'}]})
    review['requirements'].append({'id':'real-device','gates':[{'scope':'device','gate':'physical-tests'}]})
    pin=save(rp,review)
    result=admission.execute(root,rp,pin,gp,'android-smoke',client=provider)
    assert result['android_smoke_report']['status']=='REVIEWED_DEBUG_SMOKE'
    assert result['android_smoke_report']['device_reexecuted'] is False
    states={r['scope']:r for r in result['gates']}
    assert states['emulator']['satisfied'] and not states['device']['satisfied']
    assert not result['reviewed_coverage_complete']
    Path(cfg['instrumentation']).write_bytes(b'{}')
    with pytest.raises(q.Refusal,match='TRUSTED_DIGEST_MISMATCH'):
        admission.execute(root,rp,pin,gp,'android-smoke',client=provider)


@pytest.mark.parametrize('mutation,reason',[
    ('physical','scope mismatch'),('skipped','instrumentation result'),('stale','smoke report'),
    ('crash','crash/ANR'),('apk','bytes have disappeared or changed'),('expired','untrusted inventory')])
def test_reviewed_android_smoke_refusals(scenario,tmp_path,monkeypatch,mutation,reason):
    from devtool import actions_r37_mmrl_device as android
    args,provider,plan,report,raw,targets,rows=smoke_fixture(scenario,tmp_path,monkeypatch)
    scope='emulator'
    if mutation=='physical': scope='device'
    elif mutation=='skipped': raw['skipped']=1
    elif mutation=='stale': report['build_source_sha']='0'*40
    elif mutation=='crash': report['crash_anr']['matching_crash_or_anr']=True
    elif mutation=='apk': targets['test'].write_bytes(b'wrong')
    elif mutation=='expired': rows[1]['expired']=True
    with pytest.raises(android.GitHubActionsError,match=reason):
        android.verify_reviewed_smoke(provider,args[0],plan,report,raw,scope=scope)


from test_qre20_local_source_qualification import worker, reviewed as reviewed_campaign  # noqa: E402,F401
from test_qre40_dependency_preflight import reviewed_spec, row as dependency_row  # noqa: E402


def test_derived_actual_pytest_campaign(tmp_path,worker,options):
    root=tmp_path/'repo'
    paths=[str(Path(worker['python']).parent), *worker['path']]
    binding={**worker,'path':paths,'environment_sha256':q.digest(q.canonical(q.environment(worker['python'],paths,[])))}
    source=reviewed_campaign(root,binding,{'test_sample.py':'def test_pass(): assert 3 + 4 == 7\n'},partitions=1)
    (root/'.devtool.toml').write_text('[project]\nrunner="command"\nroot="."\n[[test]]\nid="pytest-full"\nrunner="pytest"\ncommand='+json.dumps([source['python'],'-m','pytest'])+'\n')
    target=commit(root,'configure full pytest obligation')
    source.update(post_commit=target,post_tree=e.commit_tree(root,target))
    pre,_=reviewed_spec(source,[dependency_row('tests/test_sample.py')])
    contract={'id':'pytest-native','paths':['*'],'requires':[],'resources':[],'profile':'native'}
    gate={'schema':native_gate.REVIEW,'repository':source['repository'],'repository_id':1,
          'gate':contract['id'],'paths':contract['paths'],'requires':[],'adapter':'pytest-campaign','execution':source,'preflight':pre}
    gates=[contract]; plan=graph.plan(root,source['base_commit'],target,gates,gates)
    policy={'schema':graph.GRAPH_REVIEW,'repository':source['repository'],'repository_id':1,
            'previous_gates':gates,'gates':gates,'reviews':{gate['gate']:e.digest(gate)},
            'retired_gates':{},'integration_gates':[],'plan_sha256':plan['plan_sha256']}
    request={'schema':session.SCHEMA,'base':source['base_commit'],'target':target,
             'store':str(q.private(tmp_path/'campaign-store',create=True)),'node':str(options['node']),
             'plan':plan,'graph_review':policy,'graph_pin':e.digest(policy),'reviews':{gate['gate']:gate},'external':{},'lanes':[],'fresh':True}
    gp=tmp_path/'campaign-graph.json'; rp=tmp_path/'campaign-composite.json'
    review={'schema':admission.REVIEW,'repository':source['repository'],'repository_id':1,
            'source':target,'source_tree':source['post_tree'],'graph_request_sha256':save(gp,request),
            'reader_sha256':q.file_hash(Path(admission.__file__))[0],'requirements':[],'hosted':None,
            'derive_requirements':True,'project_transition_sha256':admission.project_transition(root,request)}
    result=admission.execute(root,rp,save(rp,review),gp,'full-pytest')
    assert result['reviewed_coverage_complete'],result
    assert {r['id'] for r in result['requirements']} >= {'derived-test-pytest-full'}
    assert result['gates'][0]['execution_profile']=='pytest-campaign'


@pytest.mark.parametrize('override',[
    {'command':('/usr/bin/python','-m','pytest','-k','foo')}, {'timeout_seconds':10},
    {'selection_groups':('fast',)}, {'env':{'MODE':'other'}}, {'required_tools':('zsh',)},
    {'command':('/usr/bin/other-python','-m','pytest')}, {'cwd':'nested'}])
def test_campaign_match_does_not_waive_command_constraints(override):
    from devtool.test_model import TestSpec
    args={'id':'pytest','name':'pytest','runner':'pytest','command':('/usr/bin/python','-m','pytest')}
    execution={'gate':q.GATE,'python':'/usr/bin/python','path':['/usr/bin']}
    assert admission._campaign_matches(TestSpec(**args),execution,{})
    assert not admission._campaign_matches(TestSpec(**{**args,**override}),execution,{})


def test_nested_committed_cwd_real_zsh(scenario,tmp_path,native_runtime):
    shell = shutil.which('zsh')
    if not shell: pytest.skip('Zsh executable unavailable')
    refresh, rows, request = derived_project(scenario,tmp_path,native_runtime,shell=shell,with_go=False)
    root = scenario[0]
    (root/'nested').mkdir()
    (root/'check.sh').rename(root/'nested/check.sh')
    (root/'nested/check.sh').write_text('[[ $PWD == /src/nested ]] && [[ -n $ZSH_VERSION ]]\n')
    rows[0].pop('cwd')
    execution = request['reviews']['shell-native']['execution']
    execution['cwd'] = 'nested'
    args = refresh(extra='\n[workspace]\ndefault_target="nested"\n[targets.nested]\nrunner="command"\nroot="nested"\n')
    assert run(args,'nested-zsh')['reviewed_coverage_complete']
    execution.pop('cwd')
    (root/'nested/check.sh').write_text('[[ $PWD == /src/nested ]] && [[ -n $ZSH_VERSION ]]\n# revision\n')
    root,gp,rp,pin,*_ = refresh(extra='\n[workspace]\ndefault_target="nested"\n[targets.nested]\nrunner="command"\nroot="nested"\n')
    with pytest.raises(e.InputRefusal,match='COMPOSITE_PROJECT_TEST_UNCOVERED_OR_AMBIGUOUS'):
        admission._review(root,rp,pin,gp)


def test_derived_committed_pytest_group_matches_exact_nodes(scenario,tmp_path,native_runtime):
    refresh, rows, request = derived_project(scenario,tmp_path,native_runtime,with_go=False)
    root = scenario[0]
    (root/'test_group.py').write_text('def test_a(): pass\ndef test_b(): pass\n')
    manifest = root/'devtool-tests.toml'
    manifest.write_text('[[checks]]\nid="a"\nselector="test_group.py::test_a"\ndependencies=["b"]\n[[checks]]\nid="b"\nselector="test_group.py::test_b"\n[[groups]]\nid="quick"\nchecks=["a"]\n')
    rows[0].update(runner='pytest',command=[sys.executable,'-m','pytest'],selection_groups=['quick'])
    execution=request['reviews']['shell-native']['execution']
    execution['toolchain']=toolchain({sys.executable:sys.executable})
    execution['argv']=[sys.executable,'-m','pytest','test_group.py::test_a','test_group.py::test_b']
    root,gp,rp,pin,*_=refresh()
    # The ambient manifest must not change the committed selection.
    _, reviewed_request, local, required=admission._review(root,rp,pin,gp)
    assert ('native','shell-native') in required
    baseline=admission.derive(root,reviewed_request,local)
    manifest.write_text(manifest.read_text().replace('checks=["a"]','checks=["b"]'))
    try:
        assert admission.derive(root,reviewed_request,local)==baseline
    finally:
        subprocess.run(['git','-C',str(root),'restore','devtool-tests.toml'],check=True)
    execution['argv'].pop()
    (root/'test_group.py').write_text((root/'test_group.py').read_text()+'# revision\n')
    root,gp,rp,pin,*_=refresh()
    with pytest.raises(e.InputRefusal,match='COMPOSITE_PROJECT_TEST_UNCOVERED_OR_AMBIGUOUS'):
        admission._review(root,rp,pin,gp)
