"""HF06: three independent native applies and reviewed campaign integration."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys

from devtool import git_campaign_lanes as lanes
from devtool import milestone_ledger as ledger, milestone_roadmap as structured
from devtool import launcher_v4_author as author, launcher_v4_package as packages
from devtool.launcher_v4_install import build
from tests.test_eor14_milestone_ledger import repo, git  # noqa: F401
from tests.test_launcher_v4_declarative import runtime, profile  # noqa: F401
from tests.test_qre38_structured_ledger import migrated, definition, event, edge
from tests.test_qre38_campaign_cli import call
from tests.test_qre38_campaign_lanes import refs


def test_native_multi_roadmap_and_independent_hotfix(repo, runtime, capsys, monkeypatch):
    root = repo / 'primary'
    root.mkdir()
    for child in list(repo.iterdir()):
        if child != root:
            child.rename(root / child.name)
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(repo / 'native-state'))
    monkeypatch.setenv('XDG_STATE_HOME', str(repo / 'state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(repo / 'data'))
    git(root, 'remote', 'add', 'origin', 'https://github.com/example/fixture.git')
    (root / 'src').mkdir()
    for name, text in {
        'normalize': 'def normalize(value):\n    return value\n',
        'render': 'def render(value):\n    return value\n',
        'guard': 'def guard(value):\n    return value.upper()\n',
    }.items():
        (root / 'src' / f'{name}.py').write_text(text)
    doc = migrated(root)
    for mid in ('HOTFIX01', 'INTEGRATION02'):
        doc['records'][-1]['roadmap'].append({'id': mid, 'name': mid, 'implementation': 'PLANNED',
            'acceptance': 'PENDING', 'dependency': 'Independent review required'})
    doc['roadmap_events'].extend([
        event(root, 'def-hotfix', 'HOTFIX01', definition=definition(root, family='INCIDENT', priority='NORMAL')),
        event(root, 'def-integration-02', 'INTEGRATION02', definition=definition(root, family='QRE',
              deps=[edge('EXT', 'QUALIFICATION', 'QUALIFIED', 'EXTERNAL')])),
    ])
    (root / ledger.LEDGER).write_bytes(structured.canonical(doc))
    git(root, 'add', '.'); git(root, 'commit', '-qm', 'Reviewed fixture roadmap and hotfix baseline')
    base = git(root, 'rev-parse', 'HEAD'); base_tree = git(root, 'rev-parse', 'HEAD^{tree}')
    specs = [
        ('left', 'QRE41', 'normalize', 'def normalize(value):\n    return value.strip()\n', "assert fn(' a ') == 'a'"),
        ('right', 'QRE43', 'render', "def render(value):\n    return f'[{value}]'\n", "assert fn('a') == '[a]'"),
        ('hotfix', 'HOTFIX01', 'guard', "def guard(value):\n    return '' if value is None else value.upper()\n", "assert fn(None) == ''\n    assert fn('a') == 'A'"),
    ]
    lane_roots = {}; spec = []
    for lid, mid, name, _, _ in specs:
        checkout = repo / lid; lane_roots[lid] = checkout
        git(root, 'worktree', 'add', '-q', '-b', f'lane-{lid}', str(checkout))
        spec.append({'id': lid, 'root': str(checkout), 'milestones': [mid], 'scope': {
            'known': True, 'reads': [], 'writes': [ledger.LEDGER, f'src/{name}.py', f'tests/test_{name}.py'], 'resources': []}})
    spec_file = repo / 'lanes.json'; spec_file.write_text(json.dumps(spec))
    cid = 'multi-roadmap-hotfix'
    proposal = call(capsys, root, 'lane-plan', cid, '--lanes-file', spec_file)
    state = call(capsys, root, 'lane-start', cid, '--lanes-file', spec_file, '--plan-sha256', proposal['digest'], yes=True)
    assert {v['family'] for lane in state['lanes'] for v in lane['definitions'].values()} == {'QRE', 'OTHER', 'INCIDENT'}
    launcher_pin = packages.sha(build(runtime)); runtime_commit = git(runtime, 'rev-parse', 'HEAD')
    runtime_tree = git(runtime, 'rev-parse', 'HEAD^{tree}')
    receipts = []
    for lid, mid, name, source, assertion in specs:
        private = repo / f'author-{lid}'
        subprocess.run(['git', 'clone', '-q', str(root), str(private)], check=True)
        git(private, 'remote', 'set-url', 'origin', 'https://github.com/example/fixture.git')
        git(private, 'config', 'user.name', 'Fixture author'); git(private, 'config', 'user.email', 'fixture@example.invalid')
        git(private, 'switch', '-c', f'lane-{lid}')
        (private / 'src' / f'{name}.py').write_text(source)
        test_path = f'tests/test_{name}.py'
        test = private / test_path
        test.write_text(f"from runpy import run_path\n\ndef test_{name}():\n    fn = run_path('src/{name}.py')['{name}']\n    {assertion}\n")
        lane_doc = ledger.parse((private / ledger.LEDGER).read_bytes())
        row = copy.deepcopy(lane_doc['records'][-1]); row.update(milestone=mid, base=base, next=None)
        next(x for x in row['roadmap'] if x['id'] == mid)['implementation'] = 'SOURCE_COMPLETE'
        row['regression'] = [{'path': test_path, 'sha256': ledger.digest(test.read_bytes()), 'scope': 'Actual feature or hotfix behavior'}]
        lane_doc['records'].append(row); (private / ledger.LEDGER).write_bytes(structured.canonical(lane_doc))
        git(private, 'add', '.'); git(private, 'commit', '-qm', f'Implement {mid}')
        family = lanes._lane(state, lid)['definitions'][mid]['family']
        config = {'schema': author.AUTHOR_SCHEMA, 'project': 'Private three-lane fixture', 'repository': 'example/fixture',
            'branch': f'lane-{lid}', 'base_branch': state['primary']['branch'], 'base_commit': base, 'base_tree': base_tree,
            'post_commit': git(private, 'rev-parse', 'HEAD'), 'post_tree': git(private, 'rev-parse', 'HEAD^{tree}'),
            'runtime_commit': runtime_commit, 'runtime_tree': runtime_tree, 'entry': 'one', 'milestone': mid,
            'roadmap': {'id': family, 'revision': '1', 'milestones': [{'id': mid, 'title': f'Implement {mid}'}]},
            'name': f'multi-{lid}', 'commit_message': f'feat: native {lid} increment', 'pr_title': 'Three lane integration',
            'pr_body': '', 'validation': profile([test_path])}
        raw = author.author(private, runtime, config); archive = repo / f'{lid}.zip'; archive.write_bytes(raw)
        plan = call(capsys, root, 'execution-plan', cid, '--mode', 'hybrid')
        assert plan['next_lane'] == lid and plan['execution_limit'] == 1
        result = call(capsys, root, 'execution-apply', cid, '--plan-sha256', plan['digest'], '--lane-id', lid, '--mode', 'hybrid',
            '--package', archive, '--package-sha256', packages.sha(raw), '--runtime', runtime, '--runtime-commit', runtime_commit,
            '--runtime-tree', runtime_tree, '--launcher-sha256', launcher_pin, yes=True)
        assert result['status'] == 'NATIVE_INCREMENT_CHECKPOINTED'
        state = result['state']; generation = lanes._lane(state, lid)['generations'][-1]
        receipt = generation['native']['receipt']
        assert receipt['session_id'] and receipt['transaction_id'] and generation['tree'] == config['post_tree']
        receipts.append(receipt)
        (repo / f'{lid}-checkpoint.json').write_text(json.dumps(state, indent=2))
    assert state['revision'] == 3
    assert len({r['session_id'] for r in receipts}) == len({r['transaction_id'] for r in receipts}) == 3
    assert call(capsys, root, 'execution-status', cid)['pending_intent'] is None
    before = refs(root); tips = {lid: git(path, 'rev-parse', 'HEAD') for lid, path in lane_roots.items()}
    plan = call(capsys, root, 'integration-plan', cid, '--lane', 'left', '--lane', 'right', '--lane', 'hotfix',
                '--gate', 'source', '--gate', 'integration', '--gate', 'hosted')
    assert [x['id'] for x in plan['selected']] == ['left', 'right', 'hotfix']
    assert all(len(x['native_receipts']) == 1 for x in plan['selected'])
    plan_file = repo / 'integration-plan.json'; plan_file.write_text(json.dumps(plan))
    dest = repo / 'combined'
    assert call(capsys, root, 'integration-prepare', cid, '--proposal-file', plan_file, '--plan-sha256', plan['digest'],
                '--destination', dest, '--branch', 'feature/combined', yes=True)['disposition'] == 'MATCHING'
    commits = []
    for index, (lid, mid, *_rest) in enumerate(specs):
        prior = git(dest, 'rev-parse', 'HEAD')
        if index == 0:
            git(dest, 'merge', '--no-ff', '-m', 'Reviewed first family', tips[lid])
        else:
            prior_doc = ledger.parse((dest / ledger.LEDGER).read_bytes())
            merge = subprocess.run(['git', '-C', str(dest), 'merge', '--no-ff', '--no-commit', tips[lid]], capture_output=True)
            assert merge.returncode == 1 and b'CONFLICT' in merge.stdout
            other = ledger.parse((lane_roots[lid] / ledger.LEDGER).read_bytes())
            current = {x['id']: x for x in prior_doc['records'][-1]['roadmap']}
            prior_doc['records'].append(other['records'][-1])
            combined = copy.deepcopy(other['records'][-1]); combined.update(milestone=('QRE44' if index == 1 else 'INTEGRATION02'), base=prior, next=None)
            for x in combined['roadmap']:
                if current[x['id']]['implementation'] == 'SOURCE_COMPLETE':
                    x['implementation'] = 'SOURCE_COMPLETE'
            prior_doc['records'].append(combined)
            (dest / ledger.LEDGER).write_bytes(structured.canonical(prior_doc))
            git(dest, 'add', '.'); git(dest, 'commit', '-qm', f'Reviewed ledger union for {lid}')
        commits.append(git(dest, 'rev-parse', 'HEAD'))
    args = (cid, '--proposal-file', plan_file, '--candidate-root', dest, *[a for commit in commits for a in ('--merge-commit', commit)])
    assert call(capsys, root, 'integration-review', *args[:-2], rc=2)['status'] == 'REFUSED'
    review = call(capsys, root, 'integration-review', *args)
    assert review['candidate']['commit'] == commits[-1] and len(review['steps']) == 3
    assert all(step['ledger_continuity']['source_continuity'] for step in review['steps'])
    assert not review['qualification_verified'] and not review['native_delivery_authorized']
    final = ledger.parse((dest / ledger.LEDGER).read_bytes())
    assert {x['id'] for x in final['records'][-1]['roadmap'] if x['implementation'] == 'SOURCE_COMPLETE'} >= {'QRE41', 'QRE43', 'HOTFIX01'}
    assert all(any(r == lane_row for r in final['records']) for lane_row in [ledger.parse((p / ledger.LEDGER).read_bytes())['records'][-1] for p in lane_roots.values()])
    tests = [f'tests/test_{name}.py' for _, _, name, *_ in specs]
    run = subprocess.run([sys.executable, '-B', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', *tests], cwd=dest,
                         capture_output=True, text=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}, check=False)
    (repo / 'combined-source.log').write_text(run.stdout + run.stderr)
    assert run.returncode == 0, run.stdout + run.stderr
    smoke = subprocess.run([sys.executable, '-B', '-c', "from runpy import run_path; n=run_path('src/normalize.py')['normalize']; r=run_path('src/render.py')['render']; g=run_path('src/guard.py')['guard']; assert r(g(n(' a '))) == '[A]'; assert r(g(None)) == '[]'; print('combined behavioral checks passed')"], cwd=dest, capture_output=True, text=True)
    (repo / 'combined-behavior.log').write_text(smoke.stdout + smoke.stderr)
    assert smoke.returncode == 0, smoke.stderr
    assert call(capsys, root, 'integration-apply', *args, '--review-sha256', '0'*64, yes=True, rc=2)['status'] == 'REFUSED'
    assert refs(root) == before
    result = call(capsys, root, 'integration-apply', *args, '--review-sha256', review['digest'], yes=True)
    assert result['refs_match'] and result['candidate']['commit'] == commits[-1] and not result['acceptance_verified']
    assert all(x['source_included'] for x in result['remaining_lanes'])
    rolled = call(capsys, root, 'integration-rollback', cid, '--state-sha256', result['state']['digest'], yes=True)
    assert rolled['state']['active'] is None and rolled['candidate']['commit'] == base
    assert call(capsys, root, 'lane-status', cid)['state'] == state
    assert git(root, 'rev-parse', 'HEAD') == base
    assert all(git(p, 'rev-parse', 'HEAD') == tips[lid] for lid, p in lane_roots.items())
    assert all(line in refs(root).splitlines() for line in before.splitlines())
    assert all(not git(p, 'status', '--porcelain') for p in (root, dest, *lane_roots.values()))
    (repo / 'multi-roadmap-evidence.json').write_text(json.dumps({'state': state, 'review': review, 'integration': result,
        'rollback': rolled, 'receipts': receipts, 'tips': tips}, indent=2))
