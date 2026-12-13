"""QRE28: independently derived event rosters and authenticated provider proofs."""
from copy import deepcopy
import json
import subprocess

import pytest

from devtool import source_reuse as s
from devtool import qualification_impact as impact
import test_qre03_workflow_graph as fixtures
from test_qre04_partial_qualification import make


ADAPTIVE = "${{ fromJSON(github.event_name == 'push' && '{\"shard\":[1,2,3]}' || '{\"shard\":[1]}') }}"
OUTPUT = '${{ fromJSON(needs.plan.outputs.matrix) }}'


def event_output(name, push, pr):
    def emit(value):
        return f"printf '%s\\n' '{name}={value}' >> \"$GITHUB_OUTPUT\""
    return f'if [ "$GITHUB_EVENT_NAME" = push ]; then\n  {emit(push)}\nelse\n  {emit(pr)}\nfi'


def dynamic(docs):
    jobs = docs[fixtures.WF]['jobs']
    jobs['plan'] = fixtures.job('Plan', [{'name': 'Emit matrix', 'id': 'emit', 'shell': 'bash',
        'run': event_output('matrix', '{"shard":[1,2,3]}', '{"shard":[1,2]}')}],
        outputs={'matrix': '${{ steps.emit.outputs.matrix }}'})
    jobs['flag'] = fixtures.job('Flag', [{'name': 'Emit flag', 'id': 'emit', 'shell': 'bash',
        'run': event_output('enabled', 'true', 'false')}], outputs={'enabled': '${{ steps.emit.outputs.enabled }}'})
    jobs['flagged'] = fixtures.job('Flagged', needs='flag', **{'if': "needs.flag.outputs.enabled == 'true'"})
    jobs['generated'] = fixtures.job('Generated ${{ matrix.shard }}', needs='plan', strategy={'matrix': OUTPUT})
    jobs['adaptive'] = fixtures.job('Adaptive ${{ matrix.shard }}', strategy={'matrix': ADAPTIVE})
    jobs['matrix']['needs'] = ['prepare', 'adaptive', 'generated']
    jobs['push_only']['if'] = "github.event_name == 'push' && true || false"


def version4(policy):
    policy['schema_version'] = 4


def test_dynamic_native_producer_and_independent_observer(make, tmp_path):
    f = make(configure=version4, change=dynamic)
    graph = f.gates['unit']['_workflow_graph']
    assert graph['algorithm'] == s.DYNAMIC_GRAPH_ALGORITHM
    pr = s.graph_for_event(graph, 'pull_request')
    push = s.graph_for_event(graph, 'push')
    assert len(push['nodes']) == len(pr['nodes']) + 3
    assert 'adaptive[2]' not in pr['nodes'] and 'adaptive[2]' in push['nodes']
    assert push['output_producers'] == {'plan': 'Emit matrix', 'flag': 'Emit flag'}
    assert push['nodes']['flagged']['events'] == ['push'] and pr['nodes']['flagged']['events'] == []
    assert 'generated[2]' not in pr['nodes'] and 'generated[2]' in push['nodes']
    command = dynamic_graph_command()
    for event, shards in [('pull_request', [1, 2]), ('push', [1, 2, 3])]:
        output = tmp_path / event
        result = subprocess.run(['bash', '-e', '-c', command], env={'GITHUB_OUTPUT': str(output), 'GITHUB_EVENT_NAME': event}, capture_output=True, check=True)
        assert result.returncode == 0 and json.loads(output.read_text().strip().split('=', 1)[1]) == {'shard': shards}
    before = {gid: f.host(gid, 'pull_request') for gid in f.gates}
    after = {gid: f.host(gid, 'push') for gid in f.gates}
    assert all(row['mode'] == 'executed' for row in before.values())
    assert all(row['mode'] == 'reused' for row in after.values())
    assert all(before[gid]['workflow_graph_sha256'] == after[gid]['workflow_graph_sha256'] for gid in f.gates)
    assert f.observe()['qualified']
    for event, expected in [('pull_request', False), ('push', True)]:
        rows = [{'gate': gid, 'decision': 'EXECUTE'} for gid in f.gates]
        impact.dependency_projection(f.policy, rows, event=event)
        assert ('adaptive[2]' in rows[0]['execution_prerequisites']) is expected


def dynamic_graph_command():
    docs = fixtures.fixtures(); dynamic(docs)
    return docs[fixtures.WF]['jobs']['plan']['steps'][0]['run']


@pytest.mark.parametrize('fault', ['extra', 'missing', 'wrong-attempt', 'failed-producer-step', 'missing-producer-step'])
def test_dynamic_provider_fault_refuses(make, fault):
    f = make(configure=version4, change=dynamic)
    gate = f.gates['unit']; rid = f.api.ids[42, 'pull_request']
    jobs = deepcopy(f.api.jobs[rid]); plan = next(j for j in jobs if j['name'] == 'Plan')
    if fault == 'extra':
        jobs.append({**jobs[0], 'name': 'Adaptive 3', 'id': 999999})
    elif fault == 'missing':
        jobs.pop()
    elif fault == 'wrong-attempt':
        plan['run_attempt'] = 2
    elif fault == 'failed-producer-step':
        plan['steps'][0]['conclusion'] = 'failure'
    else:
        plan['steps'] = []
    with pytest.raises(s.GitHubActionsError):
        s.graph_provider_job(jobs, gate, rid, 1, 'pull_request')


@pytest.mark.parametrize('fault', ['unknown-output', 'missing-edge', 'script', 'conditional-output', 'unreviewed-context', 'conditional-matrix', 'changed-capsule', 'bad-unused-branch', 'status-override'])
def test_dynamic_policy_rejects_unproven_graph(make, fault):
    def change(docs):
        dynamic(docs); jobs = docs[fixtures.WF]['jobs']
        if fault == 'unknown-output':
            jobs['generated']['strategy']['matrix'] = OUTPUT.replace('.matrix', '.other')
        elif fault == 'missing-edge':
            jobs['generated'].pop('needs')
        elif fault == 'script':
            jobs['plan']['steps'][0]['run'] += '; true'
        elif fault == 'conditional-output':
            jobs['plan']['if'] = "github.event_name == 'push'"
        elif fault == 'unreviewed-context':
            jobs['adaptive']['strategy']['matrix'] = '${{ fromJSON(github.event.inputs.matrix) }}'
        elif fault == 'conditional-matrix':
            jobs['adaptive']['if'] = "github.event_name == 'push'"
        elif fault == 'changed-capsule':
            jobs['matrix']['strategy']['matrix'] = ADAPTIVE.replace('shard', 'gate').replace('[1,2,3]', '["integration","unit"]').replace('[1]', '["unit","integration"]')
        elif fault == 'bad-unused-branch':
            jobs['adaptive']['strategy']['matrix'] = ADAPTIVE.replace('[1,2,3]', '[]')
        else:
            jobs['push_only']['if'] = "success() || github.event_name == 'push'"
    with pytest.raises(s.GitHubActionsError):
        make(configure=version4, change=change)


def test_legacy_policy_does_not_enable_dynamic_grammar(make):
    with pytest.raises(s.GitHubActionsError):
        make(change=dynamic)


@pytest.mark.parametrize('value,inputs,expected', [
    ("inputs.enabled && github.event_name == 'push'", {'enabled': True}, {'push'}),
    ("!inputs.enabled || github.event_name == 'pull_request'", {'enabled': False}, set(s.GRAPH_EVENTS)),
    ("inputs.kind == 'FAST' && inputs.count != 3", {'kind': 'fast', 'count': 2}, set(s.GRAPH_EVENTS)),
])
def test_typed_conditions(value, inputs, expected):
    assert s.dynamic_graph_condition(value, inputs) == expected


@pytest.mark.parametrize('value', ["false && secrets.token", 'always()', 'inputs.enabled == 1', 'inputs.unknown', 'github.ref == \'main\''])
def test_condition_refuses_unknown_or_coerced_context(value):
    with pytest.raises(s.GitHubActionsError):
        s.dynamic_graph_condition(value, {'enabled': True})


def test_invalid_original_output_producer_forces_fresh_capsule(make):
    f = make(configure=version4, change=dynamic)
    f.host('unit', 'pull_request')
    rid = f.api.ids[42, 'pull_request']
    producer = next(j for j in f.api.jobs[rid] if j['name'] == 'Plan')
    producer['steps'][0]['conclusion'] = 'skipped'
    current = f.host('unit', 'push')
    assert current['mode'] == 'executed' and f.calls[-1] == (f.target, 'unit')


def test_dynamic_graph_nested_local_call_typed_input(make):
    def change(docs):
        dynamic(docs)
        caller = docs[fixtures.OTHER]['jobs']['call']
        caller['with'] = {'enabled': True}
        child = docs[fixtures.CHILD]
        child['on'] = {'workflow_call': {'inputs': {'enabled': {'type': 'boolean', 'required': True}}}}
        child['jobs']['nested']['if'] = 'inputs.enabled && true'
    f = make(configure=version4, change=change)
    gate = f.gates['lint']; graph = gate['_workflow_graph']
    for event in s.GRAPH_EVENTS:
        node = s.graph_for_event(graph, event)['nodes'][gate['_workflow_node']]
        assert event in node['events']
    assert f.host('lint', 'pull_request')['mode'] == 'executed'
    assert f.host('lint', 'push')['mode'] == 'reused'


@pytest.mark.parametrize('fault', ['unreviewed-output-edge', 'unreviewed-output-step', 'output-injection'])
def test_literal_output_producer_negative_controls(make, fault):
    def change(docs):
        dynamic(docs); jobs = docs[fixtures.WF]['jobs']
        if fault == 'unreviewed-output-edge':
            jobs['flagged'].pop('needs')
        elif fault == 'unreviewed-output-step':
            jobs['flag']['outputs']['enabled'] = '${{ steps.other.outputs.enabled }}'
        else:
            jobs['plan']['steps'][0]['run'] = event_output('matrix', '{"shard":[1]}', "'; echo malicious; '")
    with pytest.raises(s.GitHubActionsError):
        make(configure=version4, change=change)
