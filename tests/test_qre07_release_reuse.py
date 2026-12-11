"""Real Git/ZIP and native qualification; simulated provider and Android tools."""
from copy import deepcopy
import io
import json
import stat
import subprocess
from zipfile import ZipFile, ZipInfo

import pytest

from devtool import actions_android as android, actions_release as release, actions_unsigned as unsigned, release_reuse as rr, source_reuse as reuse
from devtool.actions_artifacts import check_zip
from devtool.delivery_ci_policy import POLICY_PATH
from devtool.github_actions import GitHubActionsError
from test_eor13_source_reuse import BRANCH, REPO, SLUG, commit, git
import test_qre03_workflow_graph as graph
from test_qre04_partial_qualification import by_id, remove_proof
from test_qre06_artifact_reuse import configured

WF = '.github/workflows/sign.yml'
RUN, AID = 777, 778
SIGNER, PACKAGE = 'b' * 64, 'org.example.release'
NAMES = ['Prepare verified candidate', 'Fresh sign', 'Attest release', 'Upload release']
META = {'schema': rr.INPUT, 'application_id': PACKAGE, 'version_code': 7, 'version_name': '1.0', 'variant': 'release'}
MEMBERS = {'AndroidManifest.xml': b'manifest-fixture', 'classes.dex': b'bytecode-fixture'}
OWNER = {'id': 123, 'type': 'User', 'login': SLUG.split('/')[0]}


def apk(*, signed=False, members=None):
    buf = io.BytesIO()
    with ZipFile(buf, 'w') as z:
        for name, data in (MEMBERS if members is None else members).items():
            z.writestr(ZipInfo(name), data)
        if signed:
            z.comment = b'simulated signature boundary, not real signature'
    return buf.getvalue()


def workflow():
    paths = '\n'.join('${{ runner.temp }}/qre-release/' + n for n in ('release.apk', rr.PREPARATION_FILE))
    return {'name': 'Signing', 'on': {'workflow_dispatch': {}}, 'jobs': {'sign': {
        'name': 'Sign release', 'runs-on': 'ubuntu-24.04', 'environment': rr.SIGNING_ENVIRONMENT,
        'steps': [{'name': NAMES[0], 'run': 'python -m devtool.release_reuse prepare'},
                  {'name': NAMES[1], 'run': 'apksigner sign --reviewed-fixture'},
                  {'name': NAMES[2], 'uses': 'actions/attest-build-provenance@' + graph.PIN, 'with': {'subject-path': paths}},
                  {'name': NAMES[3], 'uses': 'actions/upload-artifact@' + graph.PIN,
                   'with': {'name': 'signed-release', 'path': paths, 'if-no-files-found': 'error'}}]}}}


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    def factory(*, change_workflow=None, fresh_only=False, qualify=True, changed_input=None):
        def make(*, configure=None, change=None):
            def reviewed_commit(root, message):
                if message == 'reviewed':
                    path = root/reuse.POLICY
                    p = json.loads(path.read_text()); p['schema_version'] = 3
                    for g in p['gates']:
                        g.update(reuse_mode='equivalent', allow_failed_original=False, qualification_needs=[])
                    if configure:
                        configure(p)
                    path.write_text(json.dumps(p))
                    (root/'version.txt').write_text(json.dumps(META))
                    roster = {'schema_version': 1, 'repository': SLUG, 'base_branch': BRANCH, 'event': 'pull_request',
                              'release_qualification': 'separate', 'required_workflows': [
                                  {'name': 'Source CI', 'workflow_id': 42}, {'name': 'Lint CI', 'workflow_id': 43}]}
                    (root/POLICY_PATH).write_text(json.dumps(roster))
                    (root/rr.PUSH_POLICY).write_text(json.dumps({**roster, 'event': 'push', 'excluded_pr_workflows': []}))
                return commit(root, message)
            monkeypatch.setattr(graph, 'commit', reviewed_commit)
            return graph.build_repo(tmp_path, monkeypatch, change=change)
        def config(p):
            if fresh_only:
                by_id(p)['lint']['reuse_mode'] = 'fresh-only'
        def change(docs):
            docs[WF] = workflow()
            if change_workflow:
                change_workflow(docs[WF])
        f = configured(make, monkeypatch, change_policy=config, change_workflow=change)
        f.payload['app.apk'] = apk()
        if qualify:
            for gid in ('unit', 'integration'):
                f.host(gid, 'pull_request'); f.host(gid, 'push')
            if changed_input:
                git(f.root, 'checkout', '--detach', f.head)
                (f.root/changed_input).write_text(json.dumps({**META, 'version_code': 6}) if changed_input=='version.txt' else 'old config')
                old = commit(f.root, 'synthetic input difference')
                f.tested_tree = git(f.root, 'rev-parse', old+'^{tree}')
                f.tested = git(f.root, 'commit-tree', f.tested_tree, '-p', f.base, '-p', f.head, '-m', 'synthetic changed input')
                f.api.register(f.tested)
            f.original = f.host('lint', 'pull_request'); f.target_record = f.host('lint', 'push')
        git(f.root, 'checkout', '--detach', f.head)
        f.api.rows[RUN] = {'id': RUN, 'run_attempt': 1, 'workflow_id': 77, 'name': 'Signing', 'path': WF,
                          'event': 'workflow_dispatch', 'head_sha': f.target, 'head_branch': BRANCH,
                          'status': 'in_progress', 'conclusion': None, 'repository': REPO, 'head_repository': REPO}
        f.api.workflows[77] = {'id': 77, 'path': WF, 'state': 'active', 'name': 'Signing'}
        orig = f.api.workflow
        f.api.workflow = lambda slug, wid: orig(slug, '77' if wid == WF else wid)
        f.api.jobs[RUN] = [{'id': 77701, 'run_id': RUN, 'run_attempt': 1, 'name': 'Sign release',
                            'status': 'in_progress', 'conclusion': None, 'steps': [
                                {'name': n, 'status': 'in_progress' if i == 0 else 'queued', 'conclusion': None} for i,n in enumerate(NAMES)]}]
        f.environment = {'name': rr.SIGNING_ENVIRONMENT, 'id': 456, 'can_admins_bypass': False,
                         'deployment_branch_policy': {'protected_branches': True, 'custom_branch_policies': False},
                         'protection_rules': [{'type': 'required_reviewers', 'prevent_self_review': False, 'reviewers': [{'type': 'User', 'reviewer': OWNER}]}]}
        f.approvals = [{'state': 'approved', 'user': OWNER, 'environments': [{'id': 456, 'name': rr.SIGNING_ENVIRONMENT}]}]
        f.api.repository = lambda slug: {**REPO, 'owner': OWNER}
        get = f.api._get; f.protected = True
        def provider(path):
            if path.endswith('/environments/' + rr.SIGNING_ENVIRONMENT):
                return deepcopy(f.environment)
            r = get(path)
            if path.endswith('/branches/main'):
                r['protected'] = f.protected
            return r
        f.api._get = provider; f.api._request = lambda url, **kw: (deepcopy(f.approvals), {})
        f.policy_file = tmp_path/'private-release.json'
        f.spec = {'schema': rr.POLICY, 'repository': SLUG, 'repository_id': 99, 'base_branch': BRANCH, 'target_sha': f.target,
                  'pr_number': 7, 'gate_id': 'lint', 'unsigned_member': 'app.apk', 'metadata_path': 'version.txt',
                  'packaging_inputs': ['build.toml'], 'application_id': PACKAGE, 'signer_sha256': SIGNER,
                  'owner_reviewer_id': 123, 'workflow': WF, 'workflow_id': 77, 'workflow_sha256': reuse.digest((f.root/WF).read_bytes()),
                  'job': 'Sign release', 'prepare_step': NAMES[0], 'sign_step': NAMES[1], 'attest_step': NAMES[2],
                  'upload_step': NAMES[3], 'artifact_name': 'signed-release', 'signed_member': 'release.apk', 'native_release_sha256': rr.native_release_sha256()}
        def write_policy():
            f.policy_file.write_text(json.dumps(f.spec)); f.policy_file.chmod(0o600)
        write_policy(); f.write_policy = write_policy
        f.badging = f"package: name='{PACKAGE}' versionCode='7' versionName='1.0'\n"
        f.schemes = 'Verified using v1 scheme (JAR signing): false\nVerified using v2 scheme (APK Signature Scheme v2): true\n'
        actual_run = subprocess.run
        f.certificate = {'runInvocationURI': f'https://github.com/{SLUG}/actions/runs/{RUN}/attempts/1',
                         'sourceRepositoryIdentifier': '99', 'sourceRepositoryDigest': f.target,
                         'sourceRepositoryRef': 'refs/heads/main', 'sourceRepositoryURI': f'https://github.com/{SLUG}',
                         'buildSignerURI': f'https://github.com/{SLUG}/{WF}@refs/heads/main', 'buildSignerDigest': f.target,
                         'buildTrigger': 'workflow_dispatch', 'runnerEnvironment': 'github-hosted'}
        f.gh_calls = []
        def tool_run(argv, **kw):
            if argv[0] == 'apksigner':
                return subprocess.CompletedProcess(argv, 1, b'', b'')
            if argv[0] == 'gh':
                f.gh_calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, json.dumps([{'verificationResult': {'signature': {'certificate': f.certificate}}}]), '')
            return actual_run(argv, **kw)
        monkeypatch.setattr(subprocess, 'run', tool_run)
        monkeypatch.setattr(unsigned, '_tool', lambda name: name)
        monkeypatch.setattr(unsigned, '_run', lambda *a, **kw: f.badging)
        monkeypatch.setattr(rr, '_tool', lambda name: name)
        monkeypatch.setattr(rr, '_run', lambda argv, **kw: f.schemes if argv[0] == 'apksigner' else '')
        actual_which = release.shutil.which
        monkeypatch.setattr(release.shutil, 'which', lambda n, *a, **kw: 'gh' if n=='gh' else actual_which(n,*a,**kw))
        f.destination = tmp_path/'prepared'
        f.prepare = lambda: rr.prepare(f.root, f.api, str(f.policy_file), RUN, 1, f.destination)
        def signed_archive(receipt, *, signed=None, extra=False):
            f.api.rows[RUN].update(status='completed', conclusion='success')
            j = f.api.jobs[RUN][0]; j.update(status='completed', conclusion='success')
            for step in j['steps']:
                step.update(status='completed', conclusion='success')
            path = tmp_path/'signed-archive.zip'
            with ZipFile(path, 'w') as z:
                z.writestr('release.apk', apk(signed=True) if signed is None else signed)
                z.writestr(rr.PREPARATION_FILE, json.dumps(receipt))
                if extra:
                    z.writestr('extra', b'bad')
            f.api.artifacts[AID] = (RUN, 'signed-release', path)
            def archive(*a, **kw):
                check_zip(path)
                return {'file': str(path), 'sha256': reuse.digest(path.read_bytes())}
            f.final_signer = SIGNER
            f.final_badging = f.badging
            def android_tool(argv, **kw):
                if argv[0] == 'apksigner':
                    return 'Signer #1 certificate SHA-256 digest: ' + f.final_signer
                return f.final_badging
            monkeypatch.setattr(android, '_tool', lambda name: name)
            monkeypatch.setattr(android, '_run', android_tool)
            monkeypatch.setattr(android, 'verify_download', archive)
            monkeypatch.setattr(release, 'verify_download', archive)
            monkeypatch.setattr(rr, 'verify_download', archive)
        f.signed_archive = signed_archive
        f.verify = lambda: rr.verify(f.root, f.api, str(f.policy_file), RUN, 1, AID)
        return f
    return factory


def test_native_release_prepare_and_verify(scenario):
    f = scenario(); assert f.target_record['mode']=='reused'
    receipt = f.prepare()
    assert receipt['build_evidence']['state']=='INPUT_EQUIVALENT_REUSED'
    assert not receipt['qualified_release'] and receipt['signing_required']
    assert (f.destination/'app.apk').read_bytes()==apk()
    assert json.loads((f.destination/rr.PREPARATION_FILE).read_text())==receipt
    f.signed_archive(receipt); result = f.verify()
    assert result['qualified_release'] and not result['published'] and not result['ci24_qualified']
    assert result['signed_sha256']==reuse.digest(apk(signed=True))
    assert len(f.gh_calls)==2 and all('--deny-self-hosted-runners' in c for c in f.gh_calls)


@pytest.mark.parametrize('field,value', [('schema',1),('target_sha','x'),('repository_id',True),('signer_sha256','bad'),
    ('native_release_sha256','0'*64),('signed_member','../release.apk'),('packaging_inputs',[]),('application_id','bad')])
def test_bad_policy(scenario,field,value):
    f=scenario(qualify=False); f.spec[field]=value; f.write_policy()
    with pytest.raises(GitHubActionsError): rr.load_policy(f.root,str(f.policy_file))


@pytest.mark.parametrize('fault',['conditional','unpinned','attest-path','upload-path','environment','wrong-order'])
def test_workflow_refusal(scenario,fault):
    def change(doc):
        j=doc['jobs']['sign']; s=j['steps']
        if fault=='conditional': j['if']='true'
        if fault=='unpinned': s[2]['uses']='actions/attest-build-provenance@v3'
        if fault=='attest-path': s[2]['with']['subject-path']='only.apk'
        if fault=='upload-path': s[3]['with']['path']='*'
        if fault=='environment': j['environment']='unprotected'
        if fault=='wrong-order': s[0],s[1]=s[1],s[0]
    f=scenario(change_workflow=change,qualify=False)
    with pytest.raises(GitHubActionsError): rr.signing_workflow(f.root,rr.load_policy(f.root,str(f.policy_file)),f.binding)


@pytest.mark.parametrize('fault',['attempt','source','branch','unprotected','owner','event','workflow','approval','duplicate-job','early-signing','wrong-job'])
def test_signing_identity_refusal(scenario,fault):
    f=scenario(qualify=False); r=f.api.rows[RUN]
    if fault=='attempt': r['run_attempt']=2
    if fault=='source': r['head_sha']=f.head
    if fault=='branch': r['head_branch']='feature'
    if fault=='unprotected': f.protected=False
    if fault=='owner': f.approvals[0]['user']={**OWNER,'id':124}
    if fault=='event': r['event']='push'
    if fault=='workflow': r['workflow_id']=43
    if fault=='approval': f.approvals.clear()
    if fault=='duplicate-job': f.api.jobs[RUN].append(deepcopy(f.api.jobs[RUN][0]))
    if fault=='early-signing': f.api.jobs[RUN][0]['steps'][1].update(status='completed',conclusion='success')
    if fault=='wrong-job': f.api.jobs[RUN][0]['name']='Other'
    with pytest.raises(GitHubActionsError): f.prepare()
    assert not f.destination.exists()


@pytest.mark.parametrize('fault',['version','debug','prerequisite','branch-moved','dirty','unreviewed-packaging'])
def test_prepare_refuses_incompatible_inputs(scenario,fault):
    f=scenario()
    if fault=='version': f.badging=f.badging.replace("versionCode='7'","versionCode='8'")
    if fault=='debug': f.badging+='application-debuggable\n'
    if fault=='prerequisite': remove_proof(f,'unit','push')
    if fault=='branch-moved': f.api.branch=f.head
    if fault=='dirty': (f.root/'src/main.py').write_text('changed')
    if fault=='unreviewed-packaging': f.spec['packaging_inputs']=['src/main.py']; f.write_policy()
    with pytest.raises(GitHubActionsError): f.prepare()
    assert not f.destination.exists()


@pytest.mark.parametrize('changed_input',[None,'version.txt','build.toml'])
def test_fresh_artifact_can_be_signed(scenario,changed_input):
    f=scenario(fresh_only=changed_input is None,changed_input=changed_input)
    assert f.target_record['mode']=='executed'
    assert f.prepare()['build_evidence']['state']=='EXACT_COMMIT_QUALIFIED'


@pytest.mark.parametrize('fault',['receipt','payload','same-bytes','extra','v1','old-invocation','failed-sign','expired','wrong-final-cert','wrong-final-version'])
def test_final_refusal(scenario,fault):
    f=scenario(); receipt=f.prepare(); signed=None
    if fault=='receipt': receipt['release_inputs']['metadata']['version_code']=8
    if fault=='payload': signed=apk(signed=True,members={**MEMBERS,'classes.dex':b'changed'})
    if fault=='same-bytes': signed=apk()
    f.signed_archive(receipt,signed=signed,extra=fault=='extra')
    if fault=='v1': f.schemes=f.schemes.replace('signing): false','signing): true')
    if fault=='old-invocation': f.certificate['runInvocationURI']=f.certificate['runInvocationURI'].replace(str(RUN),'700')
    if fault=='wrong-final-cert': f.final_signer='c'*64
    if fault=='wrong-final-version': f.final_badging=f.final_badging.replace("versionCode='7'","versionCode='8'")
    if fault=='failed-sign': f.api.jobs[RUN][0]['steps'][1]['conclusion']='failure'
    if fault=='expired':
        orig=f.api.get_artifact; f.api.get_artifact=lambda slug,aid:{**orig(slug,aid),'expired':True} if aid==AID else orig(slug,aid)
    with pytest.raises(GitHubActionsError): f.verify()


def test_no_clobber(scenario):
    f=scenario(qualify=False); f.destination.mkdir(); sentinel=f.destination/'sentinel'; sentinel.write_bytes(b'keep')
    with pytest.raises(GitHubActionsError): f.prepare()
    assert sentinel.read_bytes()==b'keep'


@pytest.mark.parametrize('name',['../x','/x','x\\y','x/../y'])
def test_unsafe_payload(tmp_path,name):
    p=tmp_path/'apk'; p.write_bytes(apk(members={**MEMBERS,name:b'bad'}))
    with pytest.raises(GitHubActionsError): rr.apk_payload(p)


def test_symlink_payload(tmp_path):
    p=tmp_path/'apk'; p.write_bytes(apk())
    with ZipFile(p,'a') as z:
        info=ZipInfo('alias'); info.external_attr=stat.S_IFLNK<<16; z.writestr(info,'classes.dex')
    with pytest.raises(GitHubActionsError): rr.apk_payload(p)
