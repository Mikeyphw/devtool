"""M35: required native validation cannot disappear or bypass the scheduler."""
from argparse import Namespace
from pathlib import Path

import pytest

from devtool.artifact_tests import run_artifact_tests
from devtool.cli import _artifact_script_result, _required_artifact_validation_execution_guard
from devtool.workflow_scheduler import run_workflow_specs
from test_rm02_dependency_ready import _fixture, _cmd


def manifest(*refs, target='app'):
    return {'target': target, 'validation': {'required': True, 'restore': False, 'build': False,
                                             'test': False, 'refs': list(refs)}}


def setup(root, *, exit_code=0):
    return _fixture(root, jobs={'a': {'command': _cmd('a', .06, exit_code=exit_code)},
                                'b': {'command': _cmd('b', .06)},
                                'c': {'command': _cmd('c', .01)}},
                    edges={'a': [], 'b': [], 'c': ['a']})


def test_native_refs_only_executes_and_counts(tmp_path):
    cfg, _ = setup(tmp_path)
    m = manifest('workflow:build')
    result, _ = _artifact_script_result(cfg, Namespace(verbose=False, dry_run=False, json=True),
                                        tmp_path / 'fixture.zip', m, target='app', solution='',
                                        log_path=None, tasker_progress=None)
    assert result is not None and result.returncode == 0
    assert (tmp_path / 'out/c/finish').exists()
    assert _required_artifact_validation_execution_guard(m, validation_requested=True,
        validation_results=[], artifact_validation_result=result) is None
    assert len(result.metadata['lifecycle_steps']) == 3


def test_invalid_later_ref_never_spawns(tmp_path):
    setup(tmp_path)
    with pytest.raises((ValueError, RuntimeError, SystemExit)):
        run_artifact_tests(tmp_path, manifest('workflow:build', 'workflow:absent'))
    assert not (tmp_path / 'out').exists()


def test_explicit_unknown_target_never_falls_back(tmp_path):
    setup(tmp_path)
    with pytest.raises(ValueError, match='Unknown artifact validation target'):
        run_artifact_tests(tmp_path, manifest('workflow:build', target='foreign'))
    assert not (tmp_path / 'out').exists()


def test_required_dependency_failure_blocks_successor(tmp_path):
    setup(tmp_path, exit_code=9)
    results, _ = run_artifact_tests(tmp_path, manifest('workflow:build'))
    assert any(r.returncode == 9 for r in results)
    assert (tmp_path / 'out/b/finish').exists()
    assert not (tmp_path / 'out/c/start').exists()
    assert any(r.metadata.get('workflow_node_key') == 'app.build.c' and r.skipped for r in results)


def test_serial_policy_with_observer_does_not_parallelize(tmp_path):
    cfg, specs = setup(tmp_path)
    results, _, plan = run_workflow_specs(cfg, specs, verbose=False, dry_run=False,
        continue_on_error=True, parallel_requested=False, require_complete_graph=True,
        node_observer=lambda *_: None, log_path=None)
    assert all(r.returncode == 0 for r in results)
    assert plan.max_parallel_nodes == 1 and not plan.parallel_effective
    assert float((tmp_path/'out/b/start').read_text()) >= float((tmp_path/'out/a/finish').read_text())


def test_native_validation_uses_target_local_affinity(tmp_path):
    (tmp_path/'api').mkdir(); (tmp_path/'web').mkdir()
    (tmp_path/'.devtool.toml').write_text('''[project]
runner = "command"
[workspace]
default_target = "api"
[targets.api]
runner = "command"
root = "api"
[targets.api.jobs.check]
runner = "command"
command = ["python3", "-c", "raise SystemExit(99)"]
[targets.api.workflows]
gate = ["job:check"]
[targets.web]
runner = "command"
root = "web"
[targets.web.jobs.check]
runner = "command"
command = ["python3", "-c", "from pathlib import Path; Path('proof').write_text('web')"]
[targets.web.workflows]
gate = ["job:check"]
''')
    results, _ = run_artifact_tests(tmp_path, manifest('workflow:gate', target='web'))
    assert all(r.returncode == 0 for r in results)
    assert (tmp_path/'web/proof').read_text() == 'web'
    assert not (tmp_path/'api/proof').exists()


@pytest.mark.parametrize('field,value', [('source_sha','b'*40), ('pr_number',99),
    ('repository','other/repo'), ('event','workflow_dispatch'), ('qualification_complete',False),
    ('tested_source_sha','c'*40), ('qualification_scope','tree-equivalent')])
def test_ci24_observation_refuses_mismatched_evidence(monkeypatch, tmp_path, field, value):
    from devtool import launcher_v4_native as native, qualification_workflows as provider
    head = 'a'*40
    record = {'head_sha':head, 'head':'feature', 'repository':'Mikeyphw/devtool',
              'source_binding':'matching', 'pr':{'number':12,'head_sha':head}}
    monkeypatch.setattr(native, 'bound_session', lambda *a: record)
    monkeypatch.setattr(native, 'identity', lambda *a,**k:{'source_sha':head,'branch':'feature','repository':'Mikeyphw/devtool'})
    receipt = {'ci_verified':True,'state':'PASS_CI24_VERIFIED','qualification_scope':'exact-source',
        'tested_source_sha':head,'source_sha':head,'pr_number':12,'repository':'Mikeyphw/devtool',
        'event':'pull_request','run_id':42,'qualification_complete':True}
    receipt[field] = value
    calls=[]
    monkeypatch.setattr(provider,'ci24_track',lambda *a,**k:calls.append(k) or receipt)
    with pytest.raises(ValueError, match='CI24 receipt'):
        native._ci24(tmp_path, 'b'*32, Namespace(ci24_checks=2, interval=1))
    assert len(calls)==1 and calls[0]['approved'] is False


def test_incomplete_worker_inventory_blocks_dependents(monkeypatch, tmp_path):
    from devtool import runners
    cfg, specs = setup(tmp_path)
    original = runners.run_specs
    def partial(config, local_specs, **kwargs):
        if local_specs[0].metadata['workflow_node_key'] == 'app.build.a':
            return [], ''
        return original(config, local_specs, **kwargs)
    monkeypatch.setattr(runners,'run_specs',partial)
    results, _, plan = run_workflow_specs(cfg,specs,verbose=False,dry_run=False,continue_on_error=True,
        require_complete_graph=True,parallel_requested=False,log_path=None)
    assert any(r.failure_kind=='required_validation_not_executed' for r in results)
    assert dict(plan.node_outcomes)['app.build.a']=='failed'
    assert not (tmp_path/'out/c/start').exists()
