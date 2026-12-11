"""QRE06: actual ZIP bytes, native provenance and publication boundaries."""
from copy import deepcopy
import io
import json
import stat
import subprocess
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

import pytest

from devtool import source_reuse as reuse
from test_eor13_source_reuse import IMAGE_ID, SLUG, git
from test_qre04_partial_qualification import make, by_id, decisions, remove_proof
from test_qre03_workflow_graph import OTHER, NESTED

FILES = {'app.apk': b'unsigned apk fixture\x00\xff', 'report.xml': b'<testsuite/>', 'tool': b'#!/bin/sh\nexit 0\n'}
SPECS = [{'name': name, 'kind': kind, 'max_bytes': 1024, 'executable': name == 'tool'}
         for name, kind in zip(FILES, ('unsigned-apk', 'test-report', 'binary'), strict=True)]
REAL_EXECUTE = reuse.execute_capsule


def spec_gate():
    return {'artifact_outputs': deepcopy(SPECS)}


def make_zip(files=FILES):
    stream = io.BytesIO()
    with ZipFile(stream, 'w', ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return stream.getvalue()


def unpack(data, gate, destination=None):
    with ZipFile(io.BytesIO(data)) as archive:
        return reuse.read_output_archive(archive, gate, destination)


def configured(make, monkeypatch, *, change_policy=None, change_workflow=None):
    # Enroll lint only (a distinct job in a nested reusable workflow). The
    # unit and integration gates are unmodified QRE04 sibling obligations.
    def config(policy):
        by_id(policy)['lint']['artifact_outputs'] = deepcopy(SPECS)
        if change_policy:
            change_policy(policy)
    def workflow(docs):
        steps = docs[NESTED]['jobs']['lint']['steps']
        steps[1]['run'] = steps[1]['run'].replace('source-reuse.json', 'source-reuse-output/source-reuse.json')
        steps[2]['with']['path'] = '${{ runner.temp }}/source-reuse-output/'
        if change_workflow:
            change_workflow(docs)
    f = make(configure=config, change=workflow)
    g = f.gates['lint']; original = f.host
    def execute(root, sha, gate, *args, **kwargs):
        f.calls.append((sha, gate['id']))
        if reuse.artifact_gate(gate):
            return unpack(make_zip(f.payload), gate, kwargs['artifact_destination'])
        return None
    f.payload = deepcopy(FILES)
    monkeypatch.setattr(reuse, 'execute_capsule', execute)
    def host(gid, event):
        if gid != 'lint':
            return original(gid, event)
        sha = f.tested if event == 'pull_request' else f.target
        git(f.root, 'checkout', '--detach', sha)
        output = f.tmp / f'{gid}-{event}' / 'source-reuse-output' / 'source-reuse.json'
        output.parent.parent.mkdir(exist_ok=True)
        ref = 'refs/pull/7/merge' if event == 'pull_request' else 'refs/heads/main'
        env = {'GITHUB_REPOSITORY': SLUG, 'GITHUB_REPOSITORY_ID': '99', 'GITHUB_SHA': sha, 'GITHUB_EVENT_NAME': event,
               'RUNNER_OS': 'Linux', 'RUNNER_ARCH': 'X64', 'GITHUB_RUN_ID': str(f.api.ids[g['workflow_id'], event]), 'GITHUB_RUN_ATTEMPT': '1',
               'GITHUB_WORKFLOW_REF': SLUG+'/'+OTHER+'@'+ref, 'GITHUB_REF': ref, 'GITHUB_EVENT_PATH': str(f.tmp/'event.json'),
               'GITHUB_JOB': g['_workflow_graph']['nodes'][g['_workflow_node']]['job_key']}
        row = reuse.hosted(f.root, gid, output, env, f.api)
        assert row == json.loads(output.read_text())
        f.api.put_gate(g, row)
        aid = artifact_id(f, event)
        path = f.api.artifacts[aid][2]
        with ZipFile(path, 'a') as archive:
            for name in FILES:
                archive.write(output.parent / name, name)
        return row
    f.host = host
    return f


def artifact_id(f, event):
    rid = f.api.ids[43, event]
    return next(aid for aid, (run, name, _) in f.api.artifacts.items() if run == rid and name == reuse.artifact_name(f.gates['lint'], rid, 1))


def change_archive(f, event, mutate):
    path = f.api.artifacts[artifact_id(f, event)][2]
    with ZipFile(path) as archive:
        rows = {n: archive.read(n) for n in archive.namelist()}
    mutate(rows)
    path.write_bytes(make_zip(rows))


def test_real_payload_materialization_and_reuse(make, monkeypatch):
    f = configured(make, monkeypatch)
    first = f.host('lint', 'pull_request')
    assert first['schema'] == reuse.ARTIFACT_SCHEMA and first['mode'] == 'executed'
    f.payload['app.apk'] = b'new build should not execute'
    second = f.host('lint', 'push')
    assert second['mode'] == 'reused' and second['artifact_outputs'] == first['artifact_outputs']
    assert second['original']['artifact_id'] == artifact_id(f, 'pull_request')
    assert second['original']['artifact_outputs'] == second['artifact_outputs']
    assert second['original']['build_input_sha256'] == first['build_input_sha256']
    assert f.calls == [(f.tested, 'lint')]
    for name, data in FILES.items():
        path = f.tmp / 'lint-push/source-reuse-output' / name
        assert path.read_bytes() == data
        assert stat.S_IMODE(path.stat().st_mode) == (0o755 if name == 'tool' else 0o644)
    for g in ('unit', 'integration'):
        f.host(g, 'pull_request'); f.host(g, 'push')
    assert f.observe()['qualified']
    assert decisions(f.observe())['lint']['decision'] == 'REUSED_VERIFIED'


@pytest.mark.parametrize('fault', ['missing', 'expired', 'past-deadline', 'tampered-payload', 'missing-payload', 'extra-payload', 'proof-manifest', 'wrong-attempt', 'bad-digest'])
def test_bad_original_falls_back_to_fresh(make, monkeypatch, fault):
    f = configured(make, monkeypatch)
    f.host('lint', 'pull_request'); aid = artifact_id(f, 'pull_request')
    if fault == 'missing':
        remove_proof(f, 'lint', 'pull_request')
    elif fault in ('expired', 'past-deadline', 'wrong-attempt', 'bad-digest'):
        original = f.api.get_artifact
        def metadata(slug, identity):
            row = original(slug, identity)
            if identity == aid:
                if fault == 'expired': row['expired'] = True
                if fault == 'past-deadline': row['expires_at'] = '2000-01-01T00:00:00Z'
                if fault == 'wrong-attempt': row['workflow_run']['run_attempt'] = 2
                if fault == 'bad-digest': row['digest'] = 'sha256:' + '0'*64
            return row
        monkeypatch.setattr(f.api, 'get_artifact', metadata)
    elif fault == 'tampered-payload': change_archive(f, 'pull_request', lambda r: r.update({'app.apk': b'tampered'}))
    elif fault == 'missing-payload': change_archive(f, 'pull_request', lambda r: r.pop('app.apk'))
    elif fault == 'extra-payload': change_archive(f, 'pull_request', lambda r: r.update({'extra': b'x'}))
    else:
        def bad(r):
            row = json.loads(r['source-reuse.json']); row['artifact_outputs']['files'][0]['sha256'] = '0'*64
            r['source-reuse.json'] = json.dumps(row)
        change_archive(f, 'pull_request', bad)
    f.payload['app.apk'] = b'fresh build'
    row = f.host('lint', 'push')
    assert row['mode'] == 'executed' and 'original' not in row
    assert (f.tmp/'lint-push/source-reuse-output/app.apk').read_bytes() == b'fresh build'
    assert f.calls == [(f.tested, 'lint'), (f.target, 'lint')]
    assert decisions(f.observe())['lint']['decision'] == 'FRESH_QUALIFIED'


def test_changed_build_metadata_requires_fresh(make, monkeypatch):
    f = configured(make, monkeypatch, change_policy=lambda p: by_id(p)['lint']['build_inputs'].update(git_metadata='commit'))
    first = f.host('lint', 'pull_request'); second = f.host('lint', 'push')
    assert first['build_input_sha256'] != second['build_input_sha256'] and second['mode'] == 'executed'


def test_repackaged_target_must_equal_original_bytes(make, monkeypatch):
    f = configured(make, monkeypatch); f.host('lint', 'pull_request'); f.host('lint', 'push')
    def mutate(rows):
        rows['app.apk'] = b'forged but self-consistent'
        row = json.loads(rows['source-reuse.json']); entry = row['artifact_outputs']['files'][0]
        entry.update(size=len(rows['app.apk']), sha256=reuse.digest(rows['app.apk']))
        rows['source-reuse.json'] = json.dumps(row)
    change_archive(f, 'push', mutate)
    assert decisions(f.observe())['lint']['decision'] == 'FRESH_REQUIRED'


def test_expired_original_invalidates_reused_target(make, monkeypatch):
    f = configured(make, monkeypatch); f.host('lint', 'pull_request'); f.host('lint', 'push')
    remove_proof(f, 'lint', 'pull_request')
    assert decisions(f.observe())['lint']['decision'] == 'FRESH_REQUIRED'


@pytest.mark.parametrize('fault', ['missing', 'extra', 'duplicate', 'case', 'traversal', 'symlink', 'directory', 'empty', 'oversize', 'compression'])
def test_unsafe_output_archive_never_materializes(tmp_path, fault):
    files = deepcopy(FILES)
    stream = io.BytesIO()
    with ZipFile(stream, 'w') as z:
        if fault == 'missing': files.pop('report.xml')
        if fault == 'extra': files['other'] = b'x'
        if fault == 'case': files['APP.APK'] = files.pop('app.apk')
        if fault == 'traversal': files['../app.apk'] = files.pop('app.apk')
        if fault == 'empty': files['app.apk'] = b''
        if fault == 'oversize': files['app.apk'] = b'x'*1025
        for name, data in files.items():
            info = ZipInfo(name)
            if name == 'app.apk' and fault in ('symlink', 'directory'):
                info.external_attr = (stat.S_IFLNK if fault == 'symlink' else stat.S_IFDIR) << 16
            if fault == 'compression': info.compress_type = 12
            z.writestr(info, data)
        if fault == 'duplicate':
            with pytest.warns(UserWarning): z.writestr('app.apk', b'duplicate')
    stage = tmp_path / "stage"; stage.mkdir()
    with pytest.raises(reuse.GitHubActionsError): unpack(stream.getvalue(), spec_gate(), stage)
    assert not list(stage.iterdir())


@pytest.mark.parametrize('fault', ['empty', 'duplicate', 'case-alias', 'path', 'proof-name', 'kind', 'bool-size', 'negative', 'too-big', 'extra-field', 'mode'])
def test_unsafe_artifact_policy_refused(fault):
    g = spec_gate(); r = g['artifact_outputs']; first = r[0]
    if fault == 'empty': r.clear()
    if fault == 'duplicate': r.append(deepcopy(first))
    if fault == 'case-alias': r.append({**first, 'name': first['name'].upper()})
    if fault == 'path': first['name'] = '../x'
    if fault == 'proof-name': first['name'] = 'source-reuse.json'
    if fault == 'kind': first['kind'] = 'signed-release'
    if fault == 'bool-size': first['max_bytes'] = True
    if fault == 'negative': first['max_bytes'] = -1
    if fault == 'too-big': first['max_bytes'] = reuse.MAX_OUTPUT_BYTES
    if fault == 'extra-field': first['unexpected'] = 1
    if fault == 'mode': first['executable'] = 1
    with pytest.raises(reuse.GitHubActionsError): reuse.reviewed_artifact_outputs(g)


def test_publication_tamper_and_no_clobber(tmp_path):
    stage = tmp_path/'stage'; stage.mkdir(); g = spec_gate()
    manifest = unpack(make_zip(), g, stage)
    output = tmp_path/'target/source-reuse.json'
    record = {'artifact_outputs': manifest}
    (stage/'app.apk').write_bytes(b'changed')
    with pytest.raises(reuse.GitHubActionsError): reuse.publish_output(stage, output, g, record)
    assert not output.parent.exists()
    (stage/'app.apk').write_bytes(FILES['app.apk'])
    reuse.publish_output(stage, output, g, record)
    with pytest.raises(FileExistsError): reuse.publish_output(stage, output, g, record)
    assert (output.parent/'app.apk').read_bytes() == FILES['app.apk']
    assert json.loads(output.read_text()) == record


def test_actual_bounded_binary_subprocess_output():
    import sys
    payload = make_zip()
    # Cold interpreter startup under the native apply sandbox can exceed two seconds.
    # The dedicated QRE02 timeout test independently covers deadline enforcement.
    startup_budget = 15
    assert reuse.bounded_probe([sys.executable, '-c', f'import sys;sys.stdout.buffer.write({payload!r})'], startup_budget, limit=len(payload)) == payload
    with pytest.raises(reuse.GitHubActionsError):
        reuse.bounded_probe([sys.executable, '-c', f'import sys;sys.stdout.buffer.write({payload!r})'], startup_budget, limit=len(payload)-1)
    with pytest.raises(subprocess.CalledProcessError):
        reuse.bounded_probe([sys.executable, '-c', 'raise SystemExit(1)'], startup_budget, limit=1024)


def test_native_execute_capsule_reads_real_output_without_writable_host_mount(make, monkeypatch, tmp_path):
    f = configured(make, monkeypatch); g = f.gates['lint']; out = tmp_path/'staging'; out.mkdir()
    calls = []
    def run(source, cidfile, gate, image, argv, env, **options):
        calls.append(options)
        assert source.is_dir() and options == {'artifact_capture': True}
        return make_zip()
    monkeypatch.setattr(reuse, 'run_capsule', run)
    recursive = reuse.verified_recursive_checkout(f.root, f.head, f.api, f.policy, g, f.tree)
    manifest = REAL_EXECUTE(f.root, f.head, g, IMAGE_ID, recursive_policy=f.policy, expected_digest=recursive, artifact_destination=out)
    assert calls and manifest['files'][0]['sha256'] == reuse.digest(FILES['app.apk'])
    assert (out/'tool').read_bytes() == FILES['tool']


def test_mandatory_artifact_upload_path_is_reviewed(make, monkeypatch):
    def change(docs): docs[NESTED]['jobs']['lint']['steps'][2]['with']['path'] = '${{ runner.temp }}/source-reuse.json'
    with pytest.raises(reuse.GitHubActionsError): configured(make, monkeypatch, change_workflow=change)


def native_materialize(f, destination, gate='lint'):
    return reuse.materialize_verified_artifacts(f.root, f.api, f.binding, f.proof, f.push_policy, f.evidence, gate, destination)


def test_native_consumer_materializes_verified_target_with_provenance(make, monkeypatch, tmp_path):
    f = configured(make, monkeypatch); prior = f.host('lint', 'pull_request'); target = f.host('lint', 'push')
    destination = tmp_path/'native-outputs'
    result = native_materialize(f, destination)
    assert result['release_qualified'] is False and result['artifact_outputs'] == target['artifact_outputs'] == prior['artifact_outputs']
    assert json.loads((destination/'source-reuse.json').read_text()) == target
    assert (destination/'app.apk').read_bytes() == FILES['app.apk']
    assert decisions(result['qualification'])['lint']['satisfied']
    assert not result['qualification']['qualified']  # unrelated gates have not run
    with pytest.raises(reuse.GitHubActionsError): native_materialize(f, destination)


def test_native_consumer_refuses_blocked_prerequisite(make, monkeypatch, tmp_path):
    f = configured(make, monkeypatch, change_policy=lambda p: by_id(p)['lint'].update(qualification_needs=['unit']))
    f.host('lint', 'pull_request'); f.host('lint', 'push')
    output = tmp_path/'native-output'
    with pytest.raises(reuse.GitHubActionsError): native_materialize(f, output)
    assert not output.exists()
    f.host('unit', 'pull_request'); f.host('unit', 'push')
    assert native_materialize(f, output)['artifact_outputs']


def test_native_consumer_refuses_tamper_and_source_destination(make, monkeypatch, tmp_path):
    f = configured(make, monkeypatch); f.host('lint', 'pull_request'); f.host('lint', 'push')
    with pytest.raises(reuse.GitHubActionsError): native_materialize(f, f.root/'untracked')
    with pytest.raises(reuse.GitHubActionsError): native_materialize(f, tmp_path/'no-artifacts', 'unit')
    change_archive(f, 'push', lambda rows: rows.update({'app.apk': b'substitution'}))
    out = tmp_path/'output'
    with pytest.raises(reuse.GitHubActionsError): native_materialize(f, out)
    assert not out.exists()


def test_network_profile_artifact_provenance_retained(make, monkeypatch):
    from test_qre05_reviewed_environments import configure_gate
    f = configured(make, monkeypatch, change_policy=lambda p: configure_gate(by_id(p)['lint']))
    first = f.host('lint', 'pull_request'); second = f.host('lint', 'push')
    assert first['schema'] == second['schema'] == reuse.ARTIFACT_SCHEMA
    assert first['dependency_profile'] == second['original']['dependency_profile'] == second['dependency_profile']
    assert second['mode'] == 'reused' and second['artifact_outputs'] == first['artifact_outputs']
    assert decisions(f.observe())['lint']['satisfied']


def test_failed_fresh_capsule_does_not_publish_any_artifact(make, monkeypatch):
    f = configured(make, monkeypatch)
    f.payload['app.apk'] = b''
    with pytest.raises(reuse.GitHubActionsError): f.host('lint', 'pull_request')
    assert not (f.tmp/'lint-pull_request/source-reuse-output').exists()
    assert not f.api.artifacts


def test_actual_compiled_fixture_roundtrip(tmp_path):
    import shutil
    compiler = shutil.which('cc')
    if compiler is None:
        pytest.skip('Native C compiler not available for optional compiled fixture')
    source = tmp_path/'fixture.c'; binary = tmp_path/'fixture'
    source.write_text('int main(void) { return 17; }\n')
    subprocess.run([compiler, '-o', str(binary), str(source)], check=True, timeout=30)
    g = {'artifact_outputs': [{'name': 'fixture', 'kind': 'binary', 'max_bytes': 1024*1024, 'executable': True}]}
    stage = tmp_path/'stage'; stage.mkdir()
    manifest = unpack(make_zip({'fixture': binary.read_bytes()}), g, stage)
    output = tmp_path/'published/source-reuse.json'
    reuse.publish_output(stage, output, g, {'artifact_outputs': manifest})
    assert (output.parent/'fixture').read_bytes() == binary.read_bytes()
    assert subprocess.run([str(output.parent/'fixture')], check=False, timeout=5).returncode == 17


def test_publication_independent_readback_detects_changed_bytes(tmp_path, monkeypatch):
    stage = tmp_path/'stage'; stage.mkdir(); g = spec_gate()
    manifest = unpack(make_zip(), g, stage)
    output = tmp_path/'published/source-reuse.json'
    original = reuse.hashlib.file_digest
    def changed(stream, algorithm):
        path = output.parent/'app.apk'
        if path.exists():
            path.write_bytes(b'x'*len(FILES['app.apk']))
        return original(stream, algorithm)
    monkeypatch.setattr(reuse.hashlib, 'file_digest', changed)
    with pytest.raises(reuse.GitHubActionsError):
        reuse.publish_output(stage, output, g, {'artifact_outputs': manifest})
    assert not output.parent.exists()
