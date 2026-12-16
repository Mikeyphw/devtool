"""QRE03: real Git/policy/ZIP evidence; authenticated-provider boundary fixtures."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import yaml

from devtool import source_reuse as reuse
from test_eor13_source_reuse import BRANCH, IMAGE, IMAGE_ID, REPO, SLUG, WF, commit, git
from test_qre01_recursive_source import init
from test_qre02_build_inputs import BuildProvider, inputs, ROLES


OTHER = '.github/workflows/lint.yml'
CHILD = '.github/workflows/called.yml'
NESTED = '.github/workflows/nested.yml'
PIN = 'a' * 40


def capsule(gate):
    return [{'uses': 'actions/checkout@' + PIN},
            {'name': 'Capsule gate', 'run': f'python3 -I -B -m devtool.source_reuse --gate {gate} --proof "$RUNNER_TEMP/source-reuse.json"',
             'env': {'GH_TOKEN': '${{ github.token }}'}},
            {'name': 'Upload proof', 'uses': 'actions/upload-artifact@' + PIN,
             'with': {'name': f'devtool-source-reuse-{gate}-${{{{ github.run_id }}}}-${{{{ github.run_attempt }}}}',
                      'path': '${{ runner.temp }}/source-reuse.json', 'if-no-files-found': 'error'}}]


def job(name, steps=None, **kwargs):
    return {'name': name, 'runs-on': 'ubuntu-24.04', 'steps': [{'run': 'true'}] if steps is None else steps, **kwargs}


def doc(name, jobs, *, called=False):
    return {'name': name, 'on': 'workflow_call' if called else {'push': {'branches': [BRANCH]}, 'pull_request': {'branches': [BRANCH]}},
            'permissions': deepcopy(reuse.READ_PERMISSIONS), 'jobs': jobs}


def fixtures():
    upload = {'name': 'Upload data', 'uses': 'actions/upload-artifact@' + PIN,
              'with': {'name': 'fresh-data', 'path': 'out/data', 'if-no-files-found': 'error'}}
    download = {'name': 'Download data', 'uses': 'actions/download-artifact@' + PIN,
                'with': {'name': 'fresh-data', 'path': 'inputs'}}
    return {
        WF: doc('Source CI', {
            'prepare': job('Prepare', [{'run': 'true'}, upload]),
            'matrix': job('Test ${{ matrix.gate }}', capsule('${{ matrix.gate }}'), needs='prepare',
                          strategy={'matrix': {'gate': ['unit', 'integration']}, 'fail-fast': False}),
            'consume': job('Consume', [download, {'run': 'true'}], needs=['prepare', 'matrix']),
            'push_only': job('Push check', **{'if': "github.event_name == 'push'"}),
            'parallel': job('Parallel'),
        }),
        OTHER: doc('Lint CI', {'call': {'name': 'Call lint', 'uses': './' + CHILD}}),
        CHILD: doc('Called', {'nested': {'name': 'Nested', 'uses': './' + NESTED}}, called=True),
        NESTED: doc('Nested', {'lint': job('Lint', capsule('lint'))}, called=True),
    }


class GraphProvider(BuildProvider):
    def __init__(self, f):
        super().__init__(f)
        self.rows = {}; self.jobs = {}; self.records = {}; self.workflows = {}; self.artifacts = {}; self.ids = {}
        for g in f.policy['gates']:
            wid = g['workflow_id']
            if wid in self.workflows:
                continue
            self.workflows[wid] = {'id': wid, 'name': g['workflow_name'], 'path': g['workflow_path'], 'state': 'active'}
            for event, head, branch, offset in [('pull_request', f.head, 'feature', 100), ('push', f.target, BRANCH, 200)]:
                rid = wid + offset
                self.ids[wid, event] = rid
                self.rows[rid] = {'id': rid, 'run_attempt': 1, 'workflow_id': wid, 'name': g['workflow_name'], 'path': g['workflow_path'],
                                  'event': event, 'head_sha': head, 'head_branch': branch, 'status': 'completed', 'conclusion': 'success',
                                  'repository': deepcopy(REPO), 'head_repository': deepcopy(REPO),
                                  'pull_requests': [{'number': 7, 'head': {'sha': f.head}, 'base': {'ref': BRANCH, 'sha': f.base}}] if event == 'pull_request' else []}
                graph = reuse.graph_for_event(g['_workflow_graph'], event); jobs = []
                for i, (node_id, node) in enumerate(graph['nodes'].items()):
                    active = event in node['events']
                    step_names = []
                    if node_id in graph['qualification_gates']:
                        binding = graph['qualification_gates'][node_id]
                        step_names += [binding['capsule_step'], binding['upload_step']]
                    if node_id in graph.get('output_producers', {}):
                        step_names.append(graph['output_producers'][node_id])
                    for transfer in graph['artifact_transfers']:
                        if node_id == transfer['producer']:
                            step_names.append(transfer['producer_step'])
                        if node_id == transfer['consumer']:
                            step_names.append(transfer['consumer_step'])
                    jobs.append({'id': rid * 100 + i, 'name': node['name'], 'run_id': rid, 'run_attempt': 1,
                                 'status': 'completed', 'conclusion': 'success' if active else 'skipped',
                                 'steps': [{'name': n, 'status': 'completed', 'conclusion': 'success' if active else 'skipped'} for n in step_names]})
                self.jobs[rid] = jobs

    def workflow(self, slug, wid):
        assert slug == SLUG
        return deepcopy(self.workflows[int(wid)])

    def exact_workflow_runs(self, slug, wid, sha, branch, *, event):
        assert slug == SLUG
        rid = self.ids[wid, event]
        row = self.rows[rid]
        assert (sha, branch) == (row['head_sha'], row['head_branch'])
        return [deepcopy(row)]

    def put_gate(self, gate, row):
        rid = row['run_id']; aid = rid * 1000 + len(self.artifacts) + 1
        name = reuse.artifact_name(gate, rid, 1)
        previous = [k for k, v in self.artifacts.items() if v[:2] == (rid, name)]
        for k in previous:
            del self.artifacts[k]
        path = self.f.tmp / f'{aid}.zip'
        with ZipFile(path, 'w') as archive:
            archive.writestr('source-reuse.json', json.dumps(row))
        self.artifacts[aid] = (rid, name, path)

    def run_artifacts(self, slug, rid):
        return [{'id': aid, 'name': name} for aid, (run, name, _) in self.artifacts.items() if run == rid]

    def get_artifact(self, slug, aid):
        rid, name, path = self.artifacts[aid]; raw = path.read_bytes()
        return {'id': aid, 'name': name, 'size_in_bytes': len(raw), 'expired': False, 'digest': 'sha256:' + reuse.digest(raw),
                'workflow_run': {'id': rid, 'head_sha': self.rows[rid]['head_sha'], 'run_attempt': 1}}

    def artifact_download_location(self, slug, aid):
        return str(self.artifacts[aid][2])


def build_repo(tmp_path, monkeypatch, *, change=None, schema=2, gate_specs=None):
    root = init(tmp_path/'repo'); docs = fixtures()
    if change:
        change(docs)
    raw = {p: yaml.safe_dump(d, sort_keys=False).encode() for p, d in docs.items()}
    for path, value in raw.items():
        (root/path).parent.mkdir(parents=True, exist_ok=True); (root/path).write_bytes(value)
    (root/'src').mkdir(); (root/'src/main.py').write_text('x=1\n')
    for path in ROLES:
        (root/path).write_text(path+'\n')
    gates = []
    default_specs = [('unit', 42, 'Source CI', WF, 'Test unit'), ('integration', 42, 'Source CI', WF, 'Test integration'),
                     ('lint', 43, 'Lint CI', OTHER, 'Call lint / Nested / Lint')]
    for gid, wid, wf_name, wf_path, name in gate_specs or default_specs:
        gates.append({'id': gid, 'workflow_id': wid, 'workflow_name': wf_name, 'workflow_path': wf_path,
                      'workflow_sha256': reuse.digest(raw[wf_path]), 'job': name, 'step': 'Capsule gate',
                      'image': IMAGE, 'image_id': IMAGE_ID, 'producer_sha256': reuse.producer_sha256(),
                      'argv': ['test', gid], 'scope': 'linux/amd64', 'input_contract': reuse.FINGERPRINT_CONTRACT,
                      'submodules': [], 'build_inputs': inputs()})
    policy = {'schema_version': schema, 'repository': SLUG, 'repository_id': 99, 'base_branch': BRANCH, 'gates': gates}
    if schema == 2:
        policy['reusable_workflows'] = {p: reuse.digest(raw[p]) for p in (CHILD, NESTED)}
    path = root/reuse.POLICY; path.parent.mkdir(); path.write_text(json.dumps(policy))
    base = commit(root, 'reviewed'); git(root, 'checkout', '-b', 'feature'); (root/'src/main.py').write_text('x=2\n'); head = commit(root, 'source')
    identity = git(root, 'rev-parse', 'HEAD^{tree}')
    target = git(root, 'commit-tree', identity, '-p', base, '-p', head, '-m', 'merged')
    tested = git(root, 'commit-tree', identity, '-p', base, '-p', head, '-m', 'synthetic')
    f = SimpleNamespace(root=root, tmp=tmp_path, base=base, head=head, target=target, tested=tested, tree=identity, tested_tree=identity, gate=gates[0], calls=[])
    f.policy = reuse.load_policy(root, base, head, SLUG, 99, BRANCH)
    f.gates = {g['id']: g for g in f.policy['gates']}
    f.api = GraphProvider(f)
    f.binding = {'repository': SLUG, 'base': BRANCH, 'base_sha': base, 'head_sha': head, 'source_tree': identity, 'number': 7}
    f.proof = {'repository_id': 99, 'merge_commit': target}
    f.push_policy = {'required': {'Source CI': 42, 'Lint CI': 43}}
    f.evidence = {'runs': [{'workflow_id': wid, 'run_id': f.api.ids[wid, 'push'], 'attempt': 1} for wid in (42, 43)]}
    monkeypatch.setattr(reuse, 'capsule_image', lambda gate: IMAGE_ID)
    monkeypatch.setattr(reuse, 'verify_build_probes', lambda *args: None)
    monkeypatch.setattr(reuse, 'execute_capsule', lambda root, sha, gate, *args, **kw: f.calls.append((sha, gate['id'])))
    def download(client, slug, aid, output, expected, expected_size):
        location = client.artifact_download_location(slug, aid)
        data = Path(location).read_bytes(); output.write_bytes(data)
        output.chmod(0o600)
        if reuse.digest(data) != expected or len(data) != expected_size:
            output.unlink()
            raise reuse.RecoveryArchiveCorrupt("fixture archive differs")
        return {"archive_bytes": len(data)}
    monkeypatch.setattr('devtool.actions_artifacts.recover_archive', download)
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'proof-state'))
    event_path = tmp_path/'event.json'
    event_path.write_text(json.dumps({'number': 7, 'pull_request': {'base': {'sha': base, 'ref': BRANCH, 'repo': REPO},
                                                                 'head': {'sha': head, 'ref': 'feature', 'repo': REPO}}}))
    def host(gid, event, *, job_key=None):
        g = f.gates[gid]; sha = tested if event == 'pull_request' else target
        git(root, 'checkout', '--detach', sha)
        ref = 'refs/pull/7/merge' if event == 'pull_request' else 'refs/heads/main'
        env = {'GITHUB_REPOSITORY': SLUG, 'GITHUB_REPOSITORY_ID': '99', 'GITHUB_SHA': sha, 'GITHUB_EVENT_NAME': event,
               'RUNNER_OS': 'Linux', 'RUNNER_ARCH': 'X64', 'GITHUB_RUN_ID': str(f.api.ids[g['workflow_id'], event]), 'GITHUB_RUN_ATTEMPT': '1',
               'GITHUB_WORKFLOW_REF': SLUG+'/'+g['workflow_path']+'@'+ref, 'GITHUB_REF': ref, 'GITHUB_EVENT_PATH': str(event_path),
               'GITHUB_JOB': job_key or g['_workflow_graph']['nodes'][g['_workflow_node']]['job_key']}
        output = tmp_path / f'{gid}-{event}' / 'source-reuse.json'; output.parent.mkdir(exist_ok=True)
        row = reuse.hosted(root, gid, output, env, f.api)
        assert json.loads(output.read_text()) == row
        f.api.put_gate(g, row)
        return row
    f.host = host
    f.observe = lambda: reuse.observe(root, f.api, f.binding, f.proof, f.push_policy, f.evidence)
    return f


@pytest.fixture
def graph(tmp_path, monkeypatch):
    return build_repo(tmp_path, monkeypatch)


def test_graph_multiple_jobs_workflows_matrices_nested_and_fresh_transfer(graph):
    f = graph; g = f.gates['unit']['_workflow_graph']; lint = f.gates['lint']['_workflow_graph']
    assert set(g['nodes']) == {'prepare', 'matrix[0]', 'matrix[1]', 'consume', 'parallel', 'push_only'}
    assert g['nodes']['matrix[0]']['execution_needs'] == ['prepare']
    assert g['nodes']['consume']['execution_needs'] == ['matrix[0]', 'matrix[1]', 'prepare']
    assert g['nodes']['push_only']['events'] == ['push']
    assert g['artifact_transfers'] == [{'artifact': 'fresh-data', 'producer': 'prepare', 'producer_step': 'Upload data',
                                         'consumer': 'consume', 'consumer_step': 'Download data'}]
    assert set(lint['workflow_blobs']) == {OTHER, CHILD, NESTED}
    assert lint['nodes']['call/nested/lint']['name'] == 'Call lint / Nested / Lint'
    pr = {k: f.host(k, 'pull_request') for k in f.gates}
    push = {k: f.host(k, 'push') for k in f.gates}
    assert f.calls == [(f.tested, k) for k in f.gates]
    assert all(r['schema'] == reuse.GRAPH_SCHEMA and r['mode'] == 'executed' for r in pr.values())
    assert all(r['schema'] == reuse.GRAPH_SCHEMA and r['mode'] == 'reused' for r in push.values())
    assert push['unit']['original']['job_id'] != push['integration']['original']['job_id']
    assert push['unit']['original']['workflow_job_inventory_sha256'] == push['integration']['original']['workflow_job_inventory_sha256']
    assert all(push[k]['build_input_sha256'] == pr[k]['build_input_sha256'] for k in f.gates)
    observed = f.observe()
    assert observed['qualified'] and [r['state'] for r in observed['gates']] == ['INPUT_EQUIVALENT_REUSED'] * 3
    assert f.observe() == observed


@pytest.mark.parametrize('fault', ['missing-job', 'extra-job', 'duplicate-id', 'duplicate-name', 'wrong-attempt', 'wrong-run', 'failed-job',
                                  'unexpected-skip', 'unexpected-success', 'missing-capsule', 'skipped-proof-upload', 'reordered-proof',
                                  'skipped-transfer-upload', 'skipped-transfer-download'])
def test_graph_original_fault_forces_fresh_execution(graph, fault):
    f = graph; f.host('unit', 'pull_request'); rid = f.api.ids[42, 'pull_request']; jobs = f.api.jobs[rid]
    by_name = {j['name']: j for j in jobs}
    if fault == 'missing-job': jobs.pop()
    elif fault == 'extra-job': jobs.append({**jobs[0], 'name': 'Unknown', 'id': 999999})
    elif fault == 'duplicate-id': jobs[1]['id'] = jobs[0]['id']
    elif fault == 'duplicate-name': jobs[1]['name'] = jobs[0]['name']
    elif fault == 'wrong-attempt': jobs[0]['run_attempt'] = 2
    elif fault == 'wrong-run': jobs[0]['run_id'] = 999
    elif fault == 'failed-job': by_name['Parallel']['conclusion'] = 'failure'
    elif fault == 'unexpected-skip': by_name['Parallel']['conclusion'] = 'skipped'
    elif fault == 'unexpected-success': by_name['Push check']['conclusion'] = 'success'
    elif fault == 'missing-capsule': by_name['Test integration']['steps'].pop(0)
    elif fault == 'skipped-proof-upload': by_name['Test unit']['steps'][1]['conclusion'] = 'skipped'
    elif fault == 'reordered-proof': by_name['Test unit']['steps'].reverse()
    elif fault == 'skipped-transfer-upload': by_name['Prepare']['steps'][0]['conclusion'] = 'skipped'
    elif fault == 'skipped-transfer-download': by_name['Consume']['steps'][0]['conclusion'] = 'skipped'
    result = f.host('unit', 'push')
    assert result['mode'] == 'executed' and f.calls[-1] == (f.target, 'unit')


@pytest.mark.parametrize('fault', ['unknown-dependency', 'cycle', 'dynamic-condition', 'conditional-gate', 'duplicate-name',
                                  'dynamic-matrix', 'matrix-missing-value', 'matrix-duplicate', 'matrix-size',
                                  'unpinned-action', 'conditional-capsule', 'conditional-upload', 'shell-override',
                                  'unreviewed-reusable', 'reusable-secret', 'recursive-call', 'unordered-transfer',
                                  'duplicate-producer', 'foreign-transfer', 'artifact-input', 'ambiguous-step'])
def test_unreviewed_graph_refused_before_execution(tmp_path, monkeypatch, fault):
    def change(docs):
        jobs = docs[WF]['jobs']; matrix = jobs['matrix']; consume = jobs['consume']
        if fault == 'unknown-dependency': matrix['needs'] = 'missing'
        elif fault == 'cycle': jobs['prepare']['needs'] = 'consume'
        elif fault == 'dynamic-condition': jobs['parallel']['if'] = '${{ needs.prepare.outputs.good }}'
        elif fault == 'conditional-gate': matrix['if'] = "github.event_name == 'push'"
        elif fault == 'duplicate-name': jobs['parallel']['name'] = 'Prepare'
        elif fault == 'dynamic-matrix': matrix['strategy']['matrix'] = '${{ fromJSON(needs.prepare.outputs.matrix) }}'
        elif fault == 'matrix-missing-value': matrix['strategy']['matrix'] = {'other': ['a']}
        elif fault == 'matrix-duplicate': matrix['strategy']['matrix'] = {'gate': ['unit', 'unit']}
        elif fault == 'matrix-size': matrix['strategy']['matrix'] = {'gate': ['unit', 'integration'], 'extra': list(range(40))}
        elif fault == 'unpinned-action': jobs['parallel']['steps'] = [{'uses': 'actions/checkout@v4'}]
        elif fault == 'conditional-capsule': matrix['steps'][1]['if'] = '${{ false }}'
        elif fault == 'conditional-upload': matrix['steps'][2]['if'] = '${{ false }}'
        elif fault == 'shell-override': matrix['steps'][1]['shell'] = 'true {0}'
        elif fault == 'unreviewed-reusable': docs[OTHER]['jobs']['call']['uses'] = 'owner/repo/.github/workflows/test.yml@' + PIN
        elif fault == 'reusable-secret': docs[OTHER]['jobs']['call']['secrets'] = 'inherit'
        elif fault == 'recursive-call': docs[NESTED]['jobs']['loop'] = {'uses': './'+CHILD}
        elif fault == 'unordered-transfer': consume.pop('needs')
        elif fault == 'duplicate-producer': jobs['parallel']['steps'] = deepcopy(jobs['prepare']['steps'])
        elif fault == 'foreign-transfer': consume['steps'][0]['with']['run-id'] = 123
        elif fault == 'artifact-input': matrix['steps'].insert(1, deepcopy(consume['steps'][0]))
        elif fault == 'ambiguous-step': consume['steps'].append({'name': 'Download data', 'run': 'true'})
    with pytest.raises((reuse.GitHubActionsError, reuse.DeliverySessionError)):
        build_repo(tmp_path, monkeypatch, change=change)


def test_legacy_policy_cannot_admit_multi_job(tmp_path, monkeypatch):
    with pytest.raises(reuse.GitHubActionsError):
        build_repo(tmp_path, monkeypatch, schema=1)


def test_hosted_wrong_graph_job_refused(graph):
    with pytest.raises(reuse.GitHubActionsError, match='Hosted graph job identity'):
        graph.host('unit', 'pull_request', job_key='parallel')
    assert graph.calls == []


def test_candidate_cannot_edit_reusable_workflow(graph):
    f = graph; (f.root/CHILD).write_text((f.root/CHILD).read_text()+'\n')
    changed = commit(f.root, 'changed reusable')
    with pytest.raises(reuse.GitHubActionsError, match='reusable workflow changed'):
        reuse.load_policy(f.root, f.base, changed, SLUG, 99, BRANCH)


def test_independent_provider_fingerprint_includes_reusable_blob(graph):
    f = graph; gate = f.gates['lint']; identity, entries = reuse.local_tree_inventory(f.root, f.target)
    recursive = reuse.recursive_manifest_digest(SLUG, 99, identity, [])
    entries[CHILD] = ('100644', 'blob', 'a'*40, 12)
    with pytest.raises(reuse.GitHubActionsError, match='graph workflow object'):
        reuse.build_input_fingerprint(f.policy, gate, f.target, identity, entries, recursive)


def test_native_rejects_swapped_gate_receipt(graph):
    f = graph
    for k in f.gates: f.host(k, 'pull_request')
    push = {k: f.host(k, 'push') for k in f.gates}
    f.api.put_gate(f.gates['integration'], push['unit'])
    result = f.observe()
    assert not result['qualified'] and result['gates'][1]['state'] == 'FRESH_VALIDATION_REQUIRED'


def test_native_rejects_duplicate_workflow_evidence(graph):
    f = graph; f.evidence['runs'].append(deepcopy(f.evidence['runs'][0]))
    assert not f.observe()['qualified']


def test_native_rejects_graph_receipt_tampering(graph):
    f = graph
    for k in f.gates: f.host(k, 'pull_request')
    push = {k: f.host(k, 'push') for k in f.gates}
    f.api.put_gate(f.gates['unit'], {**push['unit'], 'workflow_graph_sha256': '0'*64})
    assert not f.observe()['qualified']


def test_static_matrix_include_exclude():
    matrix = {'language': ['python', 'rust'], 'version': [1, 2], 'exclude': [{'language': 'rust', 'version': 2}],
              'include': [{'color': 'green'}, {'language': 'python', 'color': 'blue'}, {'language': 'rust', 'version': 3, 'color': 'red'}]}
    assert reuse.graph_matrix({'strategy': {'matrix': matrix}}) == [
        {'language': 'python', 'version': 1, 'color': 'blue'}, {'language': 'python', 'version': 2, 'color': 'blue'},
        {'language': 'rust', 'version': 1, 'color': 'green'}, {'language': 'rust', 'version': 3, 'color': 'red'}]


def test_matrix_include_only():
    assert reuse.graph_matrix({'strategy': {'matrix': {'include': [{'gate': 'a'}, {'gate': 'b'}]}}}) == [{'gate': 'a'}, {'gate': 'b'}]


def test_matrix_reusable_calls_with_typed_nested_inputs(tmp_path, monkeypatch):
    def change(docs):
        docs[OTHER]['jobs']['call'].update(name='Call ${{ matrix.gate }}', strategy={'matrix': {'gate': ['lint', 'format']}})
        caller = docs[OTHER]['jobs']['call']; caller['with'] = {'gate': '${{ matrix.gate }}'}
        typed = {'workflow_call': {'inputs': {'gate': {'type': 'string', 'required': True},
                                               'enabled': {'type': 'boolean', 'default': True}}}}
        docs[CHILD]['on'] = deepcopy(typed); docs[NESTED]['on'] = deepcopy(typed)
        docs[CHILD]['jobs']['nested']['with'] = {'gate': '${{ inputs.gate }}', 'enabled': '${{ inputs.enabled }}'}
        docs[NESTED]['jobs']['lint'] = job('Check ${{ inputs.gate }}', capsule('${{ inputs.gate }}'), **{'if': '${{ inputs.enabled }}'})
    specs = [('unit', 42, 'Source CI', WF, 'Test unit'), ('integration', 42, 'Source CI', WF, 'Test integration'),
             ('lint', 43, 'Lint CI', OTHER, 'Call lint / Nested / Check lint'),
             ('format', 43, 'Lint CI', OTHER, 'Call format / Nested / Check format')]
    f = build_repo(tmp_path, monkeypatch, change=change, gate_specs=specs)
    g = f.gates['format']['_workflow_graph']
    assert set(g['nodes']) == {'call[0]/nested/lint', 'call[1]/nested/lint'}
    assert g['nodes']['call[1]/nested/lint']['inputs'] == {'gate': 'format', 'enabled': True}
    for k in f.gates: f.host(k, 'pull_request')
    assert all(f.host(k, 'push')['mode'] == 'reused' for k in f.gates)
    assert f.observe()['qualified'] and len(f.calls) == 4


@pytest.mark.parametrize('value', [{'unknown': 1}, {}, {'required': False}, {'required': '$(bad)'}, {'required': 5}, {'required': '${{ secrets.TOKEN }}'}])
def test_unreviewed_reusable_input_refused(value):
    trigger = {'workflow_call': {'inputs': {'required': {'type': 'string', 'required': True}}}}
    with pytest.raises(reuse.GitHubActionsError):
        reuse.graph_call_inputs(trigger, value)


def test_yaml_graph_rejects_aliases_duplicate_keys_and_tags():
    for raw in (b'a: &loop [*loop]', b'a: 1\na: 2\n', b'a: !!str true', b'a: ' + b'['*40 + b'0' + b']'*40):
        with pytest.raises(reuse.GitHubActionsError):
            reuse.graph_document(raw)
    assert reuse.graph_document(b'on: workflow_call\nyes: off\ntrue-string: true\n') == {'on': 'workflow_call', 'yes': 'off', 'true-string': True}


def test_cross_gate_roster_drift_invalidates_affected_workflow(graph, monkeypatch):
    f = graph
    for k in f.gates: f.host(k, 'pull_request')
    for k in f.gates: f.host(k, 'push')
    original = reuse.verify_run
    def drift(client, policy, gate, rid, attempt, event, head, branch):
        result = original(client, policy, gate, rid, attempt, event, head, branch)
        if gate['id'] == 'unit' and event == 'push':
            f.api.jobs[rid][0]['id'] += 10000
        return result
    monkeypatch.setattr(reuse, 'verify_run', drift)
    observed = f.observe()
    assert not observed['qualified']
    assert [r['state'] for r in observed['gates']] == ['FRESH_VALIDATION_REQUIRED', 'FRESH_VALIDATION_REQUIRED', 'INPUT_EQUIVALENT_REUSED']


def test_provider_job_roster_drift_during_artifact_read_forces_fresh(graph, monkeypatch):
    f = graph; f.host('unit', 'pull_request'); original = f.api.run_attempt_jobs; reads = 0
    def drift(slug, rid, attempt):
        nonlocal reads
        jobs = original(slug, rid, attempt)
        if rid == f.api.ids[42, 'pull_request']:
            reads += 1
            if reads == 2: jobs[0]['id'] += 10000
        return jobs
    monkeypatch.setattr(f.api, 'run_attempt_jobs', drift)
    assert f.host('unit', 'push')['mode'] == 'executed'
