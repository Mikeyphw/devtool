"""Candidate additive source-qualifier bridge for a generic Python timeout.

This is an evidence verifier, NOT an admitted Agent Contracts source route.
The original pinned qualifier and its failed receipt are never rewritten.
"""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import subprocess
import sys

from devtool import local_source_qualification as partitions

SCHEMA = 'devtool.partitioned-source-recovery.v1'
QUALIFIER_SHA256 = '8f4d8123f6baed9e89c0862caaa77ca0232f2a016ee717dd273d724bec4f7961'


def qualifier(path):
    path = Path(path).resolve(strict=True)
    partitions.require(partitions.file_hash(path)[0] == QUALIFIER_SHA256,
                       'PINNED_QUALIFIER_CHANGED')
    spec = importlib.util.spec_from_file_location('_qre20_original_qualifier', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def generic_plan(q, repo, review):
    repository = review['repository']
    # Repository-specific historical routes retain their original verifier.
    partitions.require(not q.autonexus_identity(repository) and repository.lower() not in
                       ('mikeyphw/instadmx', 'mikeyphw/mmrl-shared'), 'SPECIAL_PROFILE_NOT_ADMITTED')
    q.require_source_profile_available(repository)
    pre, post, tracked, changed = q.inventory(repo, review['base_commit'], review['post_commit'])
    q.require_source_profile_available(repository, post)
    profiles = q.detect(repo, tracked, changed, repository)
    partitions.require(pre == review['base_tree'] and post == review['post_tree'] and
                       profiles == ['python'], 'GENERIC_PYTHON_PROFILE_REQUIRED')
    steps = q.plan(repo, tracked, changed, profiles, repository)
    # Independently reconstruct only the ordinary Python profile. Any extra
    # mandatory native step or special annotation refuses rather than drops it.
    files = [p for p in changed if p in tracked and Path(p).suffix.lower() in ('.py', '.pyi')]
    files = files or sorted(p for p in tracked if p.endswith(('.py', '.pyi')))
    partitions.require(bool(files), 'EMPTY_PYTHON_INVENTORY')
    tests = [p for p in files if Path(p).name.startswith('test_') or Path(p).name.endswith('_test.py')]
    expected = [('python-version', ['--version']),
                ('python-compile', ['-m', 'compileall', '-q', '-f', *files]),
                ('python-lint', ['-m', 'ruff', 'check', *files])]
    if any(p.endswith(('mypy.ini', '.mypy.ini')) for p in tracked) or (
            'pyproject.toml' in tracked and '[tool.mypy]' in (repo / 'pyproject.toml').read_text()):
        expected.append(('python-type', ['-m', 'mypy', *files]))
    if tests:
        expected.append(('python-targeted', ['-m', 'pytest', *tests]))
    expected.append(('python-tests', ['-m', 'pytest']))
    partitions.require(steps == [{'id': name, 'argv': [sys.executable, *args]} for name, args in expected],
                       'SPECIAL_OR_CHANGED_QUALIFICATION_PLAN')
    return changed, profiles, steps


def reconcile(repo, output, review, review_pin, plan_pin, qualifier_path):
    partitions.agent_only()
    partitions.review_model(review)
    partitions.require(review['qualifier_sha256'] == QUALIFIER_SHA256 and
                       review['origin_timeout'] is not None, 'EXACT_ORIGINAL_TIMEOUT_REQUIRED')
    q = qualifier(qualifier_path)
    repo = Path(repo).resolve(strict=True)
    original = Path(review['origin_timeout']['receipt_path'])
    receipt = partitions.load(original, review['origin_timeout']['receipt_sha256'])
    changed, profiles, steps = generic_plan(q, repo, review)
    partitions.require(receipt.get('checkout_base') == review['base_commit'] and
                       receipt.get('changed_paths') == changed and receipt.get('profiles') == profiles and
                       receipt.get('runner_sha256') == QUALIFIER_SHA256 and
                       len(receipt.get('steps', [])) == len(steps), 'ORIGINAL_PLAN_CHANGED')
    # Preserve and validate every other gate, including capability-pending
    # results. Never manufacture a successful original python-tests row.
    prior = {}
    prefix = []
    executable = Path(review['python']).resolve(strict=True)
    exe_hash = partitions.file_hash(executable)[0]
    for row, step in zip(receipt['steps'], steps):
        name = step['id']
        partitions.require(row.get('id') == name and row.get('argv') == q.normalized(step['argv']) and
                           row.get('actual_argv') == [review['python'], *step['argv'][1:]] and
                           row.get('executable') == str(executable) and row.get('executable_sha256') == exe_hash and
                           row.get('log') == name + '.log' and type(row.get('exit_code')) is int,
                           'ORIGINAL_GATE_IDENTITY_CHANGED')
        raw = partitions.read(original.parent / row['log'])
        partitions.require(partitions.digest(raw) == row.get('log_sha256'), 'ORIGINAL_GATE_LOG_CHANGED')
        if name == 'python-tests':
            partitions.require(row['status'] == 'FAIL' and row['exit_code'] == 124,
                               'ORIGINAL_GATE_NOT_TIMEOUT')
            continue
        reason = q.unavailable_reason(step, row['exit_code'], raw.decode(errors='replace'), False,
                                      row['executable'], prior)
        good = row['status'] == 'PASS' and row['exit_code'] == 0 and not row.get('reason')
        pending = (row['status'] == q.PENDING and reason is not None and reason == row.get('reason'))
        partitions.require(good or pending, 'ORIGINAL_REQUIRED_GATE_NOT_SATISFIED')
        prior[name] = row['status']
        prefix.append(row)
    result = partitions.verify(repo, output, review, review_pin, plan_pin)
    partitions.require(result['status'] == 'COMPLETE_LOCAL_EVIDENCE', 'PARTITION_COVERAGE_INCOMPLETE')
    return {'schema': SCHEMA, 'status': 'CAPABILITY_PENDING' if q.PENDING in prior.values() else 'COMPLETE_LOCAL_EVIDENCE',
            'qualifier_sha256': QUALIFIER_SHA256, 'bridge_sha256': partitions.file_hash(Path(__file__))[0],
            'review_sha256': review_pin, 'plan_sha256': plan_pin,
            'original_receipt_sha256': review['origin_timeout']['receipt_sha256'],
            'original_status': 'FAIL', 'prefix_steps': prefix,
            'partition_gate': {'id': 'python-tests', 'logical_argv': partitions.GATE,
                               'execution_kind': 'PARTITION_RECONCILED',
                               'summary_sha256': partitions.digest(partitions.canonical(result)),
                               'summary': result},
            'source_admitted': False, 'hosted_ci24_qualified': False, 'release_qualified': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('repo', 'output', 'review', 'qualifier'):
        parser.add_argument('--' + key, type=Path, required=True)
    for key in ('review-sha256', 'plan-sha256'):
        parser.add_argument('--' + key, required=True)
    args = parser.parse_args(argv)
    try:
        review = partitions.load(args.review, args.review_sha256)
        result = reconcile(args.repo, args.output, review, args.review_sha256,
                           args.plan_sha256, args.qualifier)
        print(partitions.canonical(result).decode(), end='')
        return 0 if result['status'] == 'COMPLETE_LOCAL_EVIDENCE' else 3
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        code = str(exc) if isinstance(exc, partitions.Refusal) else type(exc).__name__
        print(partitions.canonical({'schema': SCHEMA, 'status': 'REFUSED', 'reason': code,
                                    'source_admitted': False}).decode(), end='')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
