"""Actual private storage and original native registry integration; provider fixtures."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import shutil
from zipfile import ZipFile

import pytest

from devtool import qualification_retention as retention
from devtool import qualification_registry as r
from devtool.github_actions import GitHubResourceUnavailable
from test_qre13_qualification_registry import registry, record_composition, fixture_value, stub  # noqa: F401
from test_qre12_qualification_composition import composed  # noqa: F401
from test_qre07_release_reuse import scenario, RUN, AID  # noqa: F401


NATIVE_DOWNLOAD = retention.artifacts.recover_archive


def date(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def store(tmp_path, registry, monkeypatch):
    path = tmp_path/'archive'; path.mkdir(mode=0o700)
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'state'))
    return retention.Store(path, registry)


def plan_for(store, result, ids, *, deadline=None, hold=None):
    return {'schema':retention.PLAN, 'repository_id':99, 'observation_id':result['id'],
            'artifact_ids':sorted(ids), 'retain_until':deadline or date(3600),
            'pending_release_sha256':hold, 'archive_directory':str(store.directory)}


class Provider:
    def __init__(self, path, observation):
        self.path = path; self.observation = observation; self.downloads = 0
        self.raw = {'id':1, 'name':'build-proof', 'size_in_bytes':path.stat().st_size, 'expired':False,
                    'digest':'sha256:'+observation['archive_sha256'],
                    'workflow_run':{'id':8, 'head_sha':'a'*40, 'run_attempt':1}}
        self.run = {'id':8, 'head_sha':'a'*40, 'run_attempt':1}
        self.catalog = [{'id':1, 'name':'build-proof'}]
        self.repo = {'id':99, 'full_name':'owner/repo'}
    def repository(self, slug):
        return deepcopy(self.repo)
    def get_artifact(self, slug, aid):
        return deepcopy(self.raw)
    def get_run(self, slug, rid):
        return deepcopy(self.run)
    def run_artifacts(self, slug, rid):
        return deepcopy(self.catalog)
    def artifact_download_location(self, slug, aid):
        self.downloads += 1
        return str(self.path)


def download(client, slug, aid, output, expected, expected_size):
    shutil.copyfile(client.artifact_download_location(slug, aid), output)
    output.chmod(0o600)
    if hashlib.sha256(output.read_bytes()).hexdigest() != expected or output.stat().st_size != expected_size:
        output.unlink()
        raise retention.artifacts.RecoveryArchiveCorrupt('fixture archive differs')
    return {'archive_bytes': expected_size}


@pytest.fixture
def observed(tmp_path, store, monkeypatch):
    path = tmp_path/'provider.zip'
    with ZipFile(path, 'w') as archive:
        archive.writestr('source-reuse.json', '{}')
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    value = fixture_value(marker='a')
    observation = {'artifact_id':1,'archive_sha256':sha,'expires_at':None,'availability':'OBSERVED_AVAILABLE',
                   'run_id':8,'run_attempt':1,'source_sha':'a'*40,'artifact_name':'build-proof'}
    value['artifact_observations'] = [observation]
    value['native_receipt']['gates'] = [{'gate':'build', 'artifact_id':1, 'artifact_sha256':sha,
                                          'artifact_outputs':{'files':[{'name':'app.apk'}]}}]
    value['native_receipt_sha256'] = r.digest(r.canonical(value['native_receipt']))
    stub(monkeypatch, value)
    root=tmp_path/'checkout'; root.mkdir()
    result=store.evidence.record('composition',root,None,{})
    plan=plan_for(store,result,[1]); client=Provider(path,observation)
    monkeypatch.setattr(retention.artifacts,'recover_archive',download)
    return store,plan,client


def test_archive_expiry_recover_exact_bytes_and_idempotence(observed,tmp_path):
    store,plan,client=observed
    assert store.retain(plan)['retention_protected']
    initial=store.archive(plan,client); assert initial['artifacts'][0]['archive_availability']=='VERIFIED_ARCHIVE'
    client.raw['expired']=True
    result=store.archive(plan,client)
    assert client.downloads==1
    assert result['artifacts'][0]['provider_availability']=='EXPIRED'
    assert result['artifacts'][0]['required_action']=='RECOVER_ARCHIVED_BYTES'
    assert result['historical_native_decision']=='NATIVE_QUALIFIED' and not result['qualification_conferred']
    target=tmp_path/'recovered';target.mkdir(mode=0o700)
    output=target/'build.zip'
    receipt=store.recover(plan,1,output)
    assert output.read_bytes()==client.path.read_bytes() and receipt['state']=='ARCHIVE_BYTES_RECOVERED'
    assert not receipt['qualification_conferred'] and not receipt['release_authorized']
    with pytest.raises(r.RegistryError):store.recover(plan,1,output)
    assert output.read_bytes()==client.path.read_bytes()


def test_expired_binary_targeted_regeneration_preserves_verdict(observed):
    store,plan,client=observed;store.retain(plan);client.raw['expired']=True
    row=store.status(plan,client)
    assert row['artifacts'][0]['required_action']=='REGENERATE_AFFECTED_ARTIFACT'
    assert row['artifacts'][0]['affected_scope']==[{'kind':'BUILD_OUTPUT','gate':'build'}]
    assert row['historical_native_decision']=='NATIVE_QUALIFIED' and not row['dispatch_authorized']
    with pytest.raises(r.RegistryError):store.archive(plan,client)
    assert client.downloads==0


def test_missing_catalog_and_inaccessible_distinct(observed,monkeypatch):
    store,plan,client=observed;store.retain(plan);client.catalog=[]
    assert store.status(plan,client)['artifacts'][0]['provider_availability']=='MISSING_FROM_CATALOG'
    def unavailable(*args):raise GitHubResourceUnavailable('404')
    monkeypatch.setattr(client,'get_artifact',unavailable)
    result=store.status(plan,client)['artifacts'][0]
    assert result['provider_availability']=='UNAVAILABLE_OR_INACCESSIBLE'
    assert result['required_action']=='REOBSERVE_AFFECTED_ARTIFACT'


@pytest.mark.parametrize('fault',['repo','attempt','source','digest','name','duplicate','parent','unknown-expiry'])
def test_provider_identity_refuses(observed,fault):
    store,plan,client=observed;store.retain(plan)
    if fault=='repo':client.repo['id']=100
    elif fault=='attempt':client.run['run_attempt']=2
    elif fault=='source':client.run['head_sha']='b'*40
    elif fault=='digest':client.raw['digest']='sha256:'+'f'*64
    elif fault=='name':client.raw['name']='other'
    elif fault=='duplicate':client.catalog*=2
    elif fault=='parent':client.raw['workflow_run']['id']=9
    else:client.raw['expired']=None
    assert store.status(plan,client)['artifacts'][0]['required_action']=='INTEGRITY_REVIEW_REQUIRED'
    with pytest.raises(r.RegistryError):store.archive(plan,client)
    assert client.downloads==0


def test_pending_release_hold_outlives_date(observed):
    store,plan,client=observed
    plan['retain_until']=date(-3600)
    with pytest.raises(r.RegistryError):store.retain(plan)
    plan['pending_release_sha256']='b'*64
    assert store.retain(plan)['retention_protected']
    assert store.archive(plan,client)['retention_protected']


@pytest.mark.parametrize('fault',['blob','entry','symlink','hardlink'])
def test_archive_corruption_refuses_no_overwrite(observed,tmp_path,fault):
    store,plan,client=observed;store.retain(plan);store.archive(plan,client)
    _, selected=store.binding(plan);artifact=selected[0]
    path=store.entry_path(plan,artifact) if fault=='entry' else store.blob_path(artifact)
    path.chmod(0o600)
    if fault in ('entry','blob'):path.write_bytes(b'corrupt')
    elif fault=='symlink':path.unlink();path.symlink_to(client.path)
    else:(tmp_path/'alias').hardlink_to(path)
    assert store.status(plan,None)['artifacts'][0]['archive_availability']=='ARCHIVE_UNVERIFIABLE'
    with pytest.raises(r.RegistryError):store.archive(plan,client)
    target=tmp_path/'out';target.mkdir(mode=0o700)
    with pytest.raises(r.RegistryError):store.recover(plan,1,target/'archive.zip')
    assert not list(target.iterdir())


def test_revoke_after_archive(observed,tmp_path):
    store,plan,client=observed;store.retain(plan);store.archive(plan,client)
    store.evidence.revoke(99,'observation_id',plan['observation_id'],'EVIDENCE_REVOKED')
    assert store.status(plan,None)['artifacts'][0]['required_action']=='TRUST_REVIEW_REQUIRED'
    target=tmp_path/'out';target.mkdir(mode=0o700)
    with pytest.raises(r.RegistryError):store.recover(plan,1,target/'archive.zip')
    with pytest.raises(r.RegistryError):store.archive(plan,client)


def test_concurrent_duplicate_retention(observed):
    store,plan,client=observed;store.retain(plan)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda _:store.archive(plan,client),range(8)))
    assert client.downloads==1 and all(row['artifacts'][0]['archive_availability']=='VERIFIED_ARCHIVE' for row in results)


def test_changed_after_download_refused(observed,monkeypatch):
    store,plan,client=observed;store.retain(plan)
    def drift(*args):
        value=download(*args);client.raw['expired']=True;return value
    monkeypatch.setattr(retention.artifacts,'recover_archive',drift)
    with pytest.raises(r.RegistryError):store.archive(plan,client)
    assert store.status(plan,client)['artifacts'][0]['archive_availability']=='UNARCHIVED'
    assert not list(store.directory.glob('*.zip'))


def test_cli_pin_and_unreviewed_plan(observed,tmp_path,capsys):
    store,plan,client=observed;path=tmp_path/'plan.json';raw=r.canonical(plan);path.write_bytes(raw)
    args=['--registry',str(store.evidence.directory),'--store',str(store.directory),'--plan',str(path),'--plan-sha256']
    assert retention.main(args+['f'*64,'retain'])==2
    assert retention.main(args+[r.digest(raw),'retain'])==0
    assert retention.main(args+[r.digest(raw),'status'])==0
    changed=deepcopy(plan);changed['artifact_ids']=[2];path.write_bytes(r.canonical(changed))
    assert retention.main(args+[r.digest(path.read_bytes()),'retain'])==2
    assert len(list(store.directory.glob('plan-*.json')))==1


def test_native_composition_retention(store,composed,monkeypatch,tmp_path):
    f=composed;result=record_composition(store.evidence,f)
    row=store.evidence.search(99,{'observation_id':result['id']})['records'][0]['observation']
    artifact=next(a for a in row['artifact_observations'] if a['run_id']!=77)
    plan=plan_for(store,result,[artifact['artifact_id']]);store.retain(plan)
    monkeypatch.setattr(retention.artifacts,'recover_archive',download)
    archived=store.archive(plan,f.api)
    assert archived['artifacts'][0]['archive_availability']=='VERIFIED_ARCHIVE'
    assert archived['artifacts'][0]['affected_scope'][0]['kind']=='QUALIFICATION_PROOF'
    assert not archived['qualification_conferred']
    target=tmp_path/'out';target.mkdir(mode=0o700)
    output=target/'proof.zip';store.recover(plan,artifact['artifact_id'],output)
    assert r.digest(output.read_bytes())==artifact['archive_sha256']


def test_native_release_archive_preserves_signing_boundaries(store,scenario,monkeypatch,tmp_path):
    f=scenario();prep=f.prepare();f.signed_archive(prep)
    result=store.evidence.record('release',f.root,f.api,{'policy':str(f.policy_file),'run_id':RUN,'run_attempt':1,'artifact_id':AID})
    plan=plan_for(store,result,[AID],hold='a'*64);store.retain(plan)
    monkeypatch.setattr(retention.artifacts,'recover_archive',download)
    archived=store.archive(plan,f.api)
    row=archived['artifacts'][0]
    assert row['archive_availability']=='VERIFIED_ARCHIVE' and {'kind':'SIGNED_RELEASE','gate':None} in row['affected_scope']
    assert not archived['release_authorized'] and not archived['qualification_conferred']
    target=tmp_path/'release-recovery';target.mkdir(mode=0o700)
    recovered=store.recover(plan,AID,target/'signed.zip')
    assert r.digest((target/'signed.zip').read_bytes())==row['archive_sha256'] and not recovered['release_authorized']


def test_native_ci24_missing_proof_is_scoped(store,composed,monkeypatch):
    f=composed;result=store.evidence.record('ci24',f.ci_root,f.api,{'run_id':77,'run_attempt':2})
    row=store.evidence.search(99,{'observation_id':result['id']})['records'][0]['observation']
    ids=[a['artifact_id'] for a in row['artifact_observations']]
    plan=plan_for(store,result,ids);store.retain(plan)
    original=f.api.get_artifact
    def expired(slug,aid):
        value=original(slug,aid)
        if aid==ids[0]:value['expired']=True
        return value
    monkeypatch.setattr(f.api,'get_artifact',expired)
    status=store.status(plan,f.api)
    assert len(status['artifacts'])==25
    assert status['artifacts'][0]['required_action']=='REVERIFY_AFFECTED_PROOF'
    assert status['artifacts'][0]['affected_scope']==[{'kind':'CI24_PROOF','gate':None}]
    assert all(a['required_action']=='ARCHIVE_AVAILABLE_BYTES' for a in status['artifacts'][1:])
    assert status['historical_native_decision']=='NATIVE_QUALIFIED' and not status['dispatch_authorized']


def test_native_download_transport_and_subset(observed,monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    store,plan,client=observed;store.retain(plan)
    # Exercise the real bounded native HTTP ZIP downloader, with a controlled
    # signed-response boundary (no network or credentials).
    monkeypatch.setattr(retention.artifacts,'recover_archive',NATIVE_DOWNLOAD)
    class Response(BytesIO):status=200
    def response(request,timeout):
        assert request.full_url=='https://objects.githubusercontent.com/archive'
        assert request.get_header('Authorization') is None
        return Response(client.path.read_bytes())
    client._opener=SimpleNamespace(open=response);client.timeout=2
    client.artifact_download_location=lambda *_:'https://objects.githubusercontent.com/archive'
    with pytest.raises(r.RegistryError):store.archive(plan,client,[999])
    assert store.archive(plan,client,[1])['artifacts'][0]['archive_availability']=='VERIFIED_ARCHIVE'


def test_unsafe_store_and_destination_refused(observed,tmp_path):
    store,plan,client=observed;store.retain(plan);store.archive(plan,client)
    public=tmp_path/'public';public.mkdir(mode=0o755)
    with pytest.raises(r.RegistryError):retention.Store(public,store.evidence)
    with pytest.raises(r.RegistryError):store.recover(plan,1,store.directory/'output.zip')
    with pytest.raises(r.RegistryError):store.recover(plan,1,public/'output.zip')


def test_staged_cleanup_preserves_substituted_inode(tmp_path):
    from os import open as open_fd, close, fstat, O_CREAT, O_EXCL, O_WRONLY
    path=tmp_path/'staged';fd=open_fd(path,O_CREAT|O_EXCL|O_WRONLY,0o600)
    original=fstat(fd);path.rename(tmp_path/'original');path.write_bytes(b'replacement')
    try:
        with pytest.raises(r.RegistryError):retention.cleanup_staged(path,original)
        assert path.read_bytes()==b'replacement'
    finally:close(fd)


def test_distinct_pending_release_holds_protect_same_bytes(observed):
    store,plan,client=observed
    store.retain(plan)
    second=deepcopy(plan);second['pending_release_sha256']='c'*64;second['retain_until']=date(-1000)
    store.retain(second)
    result=store.status(plan,None)['artifacts'][0]
    assert len(result['protecting_plans'])==2
    assert {p['pending_release_sha256'] for p in result['protecting_plans']}=={None,'c'*64}
    store.archive(plan,client);store.archive(second,client)
    assert client.downloads==1 and len(list(store.directory.glob('*.zip')))==1


def test_failed_download_preserves_no_published_archive(observed,monkeypatch):
    store,plan,client=observed;store.retain(plan)
    def wrong(*args):
        download(*args)
        raise retention.artifacts.RecoveryArchiveCorrupt('fixture archive differs')
    monkeypatch.setattr(retention.artifacts,'recover_archive',wrong)
    with pytest.raises(r.RegistryError):store.archive(plan,client)
    assert not list(store.directory.glob('*.zip'))
    assert store.status(plan,None)['artifacts'][0]['archive_availability']=='UNARCHIVED'


def test_expiration_deadline_is_independent_of_provider_flag(observed):
    store,plan,client=observed;store.retain(plan)
    client.raw['expires_at']=date(-10)
    result=store.status(plan,client)['artifacts'][0]
    assert result['provider_availability']=='EXPIRED' and result['required_action']=='REGENERATE_AFFECTED_ARTIFACT'


def test_unsafe_provider_zip_never_archived(observed,monkeypatch,tmp_path):
    # Create a distinct native observation with the exact malicious ZIP digest
    # to test ZIP validation independently of the digest mismatch guard.
    store,plan,client=observed
    with ZipFile(client.path,'w') as z:z.writestr('../unsafe',b'data')
    sha=r.digest(client.path.read_bytes());client.raw['digest']='sha256:'+sha
    client.raw['size_in_bytes']=client.path.stat().st_size
    original=store.evidence.search(99,{'observation_id':plan['observation_id']})['records'][0]['observation']
    original['artifact_observations'][0]['archive_sha256']=sha
    original['native_receipt']['gates'][0]['artifact_sha256']=sha
    original['native_receipt_sha256']=r.digest(r.canonical(original['native_receipt']))
    stub(monkeypatch,original)
    result=store.evidence.record('composition',tmp_path/'checkout',None,{})
    plan=plan_for(store,result,[1]);store.retain(plan)
    from devtool.github_actions import GitHubActionsError
    with pytest.raises(GitHubActionsError):store.archive(plan,client)
    assert not list(store.directory.glob('*.zip'))


def test_corrupt_other_plan_never_removes_protection(observed):
    store,plan,client=observed;store.retain(plan)
    second=deepcopy(plan);second['pending_release_sha256']='c'*64;store.retain(second)
    path=store.plan_path(second);path.chmod(0o600);path.write_bytes(b'corrupt')
    with pytest.raises(r.RegistryError):store.status(plan,None)
    assert path.read_bytes()==b'corrupt'


def test_qre42_retention_resumes_partial_transfer(observed, monkeypatch):
    from test_actions_04_artifact_retrieval import InterruptedResponse, Response, Opener
    from devtool.github_actions import GitHubActionsError
    store, plan, client = observed
    store.retain(plan)
    monkeypatch.setattr(retention.artifacts, 'recover_archive', NATIVE_DOWNLOAD)
    client.artifact_download_location = lambda *_: 'https://objects.githubusercontent.com/archive'
    client.timeout = 2
    data = client.path.read_bytes(); cut = len(data) // 2
    client._opener = Opener(InterruptedResponse(data[:cut]))
    with pytest.raises(GitHubActionsError, match='interrupted'):
        store.archive(plan, client)
    assert not list(store.directory.glob('*.zip'))
    stage, = store.directory.glob('.download-*.part')
    assert stage.read_bytes() == data[:cut]
    assert store.status(plan, None)['artifacts'][0]['archive_availability'] == 'UNARCHIVED'
    response = Response(data[cut:]); response.status = 206
    response.headers = {'Content-Range': f'bytes {cut}-{len(data)-1}/{len(data)}'}
    client._opener = Opener(response)
    result = store.archive(plan, client)
    assert client._opener.requests[0].get_header('Range') == f'bytes={cut}-'
    assert result['artifacts'][0]['archive_availability'] == 'VERIFIED_ARCHIVE'
    assert not stage.exists()
    path, = store.directory.glob('*.zip')
    assert path.read_bytes() == data and path.stat().st_mode & 0o222 == 0


def test_qre42_retention_adopts_complete_readonly_stage(observed, monkeypatch):
    store, plan, client = observed
    store.retain(plan)
    record, selected = store._require_plan(plan)
    before, _ = retention.provider_observation(client, record['observation'], selected[0])
    stage = retention.artifacts.recovery_archive_path(store.directory, before, selected[0]['archive_sha256'])
    stage.write_bytes(client.path.read_bytes()); stage.chmod(0o400)
    def forbidden(*args):
        pytest.fail('complete reviewed stage should not download again')
    monkeypatch.setattr(retention.artifacts, 'recover_archive', forbidden)
    assert store.archive(plan, client)['artifacts'][0]['archive_availability'] == 'VERIFIED_ARCHIVE'
    assert not stage.exists() and client.downloads == 0


def test_qre42_retention_refuses_corrupt_readonly_stage(observed):
    store, plan, client = observed
    store.retain(plan)
    record, selected = store._require_plan(plan)
    before, _ = retention.provider_observation(client, record['observation'], selected[0])
    stage = retention.artifacts.recovery_archive_path(store.directory, before, selected[0]['archive_sha256'])
    stage.write_bytes(b'bad'); stage.chmod(0o400)
    with pytest.raises(r.RegistryError):
        store.archive(plan, client)
    assert not list(store.directory.glob('*.zip')) and client.downloads == 0
