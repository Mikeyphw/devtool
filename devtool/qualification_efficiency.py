"""QRE11: advisory efficiency observations over native qualification results.

This module neither issues qualification nor changes a producer, receipt, policy,
workflow or remote reference. Historical proof formats and pins remain untouched.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from time import monotonic_ns

from . import source_reuse as reuse
from .host_capabilities import publish_atomic_noreplace

SCHEMA = 'devtool.qualification-efficiency.v1'
ESTIMATES = 'devtool.qualification-efficiency-estimates.v1'
MAX_REPORT = 1024 * 1024
MAX_ROWS = 256
METRICS = ('build_seconds', 'runner_seconds', 'download_count', 'download_bytes')
STATES = {'EXACT_COMMIT_QUALIFIED': 'executed', 'INPUT_EQUIVALENT_REUSED': 'reused',
          'TREE_EQUIVALENT_REUSED': 'reused', 'FRESH_VALIDATION_REQUIRED': 'fresh_required'}


def _require(condition):
    if not condition:
        raise ValueError('Invalid or incomplete qualification efficiency observation')


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(',', ':')).encode('ascii')


def _sha(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _nonnegative(value):
    return type(value) is int and 0 <= value < 2**63


def _identity(value, regex):
    _require(reuse.match(regex, value))
    return value


def _reason(value):
    _require(value is None or value in reuse.INVALIDATION_REASONS)
    return value


def _locator(row, *, shard=False):
    """Only digest and numeric identity fields are retained, never raw logs/URLs."""
    _require(isinstance(row, dict))
    numeric = ('run_id', 'run_attempt', 'artifact_id', 'shard' if shard else 'job_id')
    _require(all(_positive(row.get(key)) for key in numeric))
    result = {key: row[key] for key in numeric}
    if shard:
        _require(result['shard'] <= 24)
    hash_key = 'sha256' if shard else 'artifact_sha256'
    result['artifact_sha256'] = _identity(row.get(hash_key), reuse.HEX)
    for key, regex in (('tested_source_sha', reuse.SHA), ('source_tree', reuse.SHA),
                       ('build_input_sha256', reuse.HEX), ('recursive_source_sha256', reuse.HEX)):
        if key in row:
            result[key] = _identity(row[key], regex)
    return result


def _members(row):
    manifest = row.get('artifact_outputs')
    if manifest is None:
        return []
    _require(isinstance(manifest, dict) and manifest.get('algorithm') == reuse.ARTIFACT_ALGORITHM)
    items = manifest.get('files')
    _require(isinstance(items, list) and 1 <= len(items) <= 32)
    result = []
    names = set()
    for item in items:
        _require(isinstance(item, dict))
        name = _identity(item.get('name'), reuse.OUTPUT_NAME)
        _require(name.casefold() not in names and item.get('kind') in reuse.OUTPUT_KINDS
                 and _positive(item.get('size')) and item.get('mode') in ('0644', '0755'))
        names.add(name.casefold())
        result.append({'name': name, 'kind': item['kind'], 'size': item['size'],
                       'sha256': _identity(item.get('sha256'), reuse.HEX), 'mode': item['mode']})
    return sorted(result, key=lambda item: item['name'])


def _base(kind, repository, source, tree, evidence, elapsed_ns):
    _require(isinstance(repository, str) and len(repository) <= 200)
    _identity(repository, reuse.SLUG)
    _identity(source, reuse.SHA)
    if tree is not None:
        _identity(tree, reuse.SHA)
    _require(elapsed_ns is None or _nonnegative(elapsed_ns))
    return {'schema': SCHEMA, 'kind': kind, 'repository': repository,
            'source_sha': source, 'source_tree': tree,
            'native_observation_sha256': _sha(evidence), 'advisory_only': True,
            'qualification_granted': False, 'dispatch_authorized': False,
            'release_qualified': False, 'device_qualified': False,
            'measurement': {'observation_elapsed_ns': elapsed_ns,
                            'scope': 'native-observation-including-provider-reads',
                            'kind': 'measured' if elapsed_ns is not None else 'unavailable'}}


def _row(unit, decision, satisfied, reason=None, *, origin=None, current=None, members=(), blocked=()):
    _require(decision in ('reused', 'executed', 'fresh_required') and type(satisfied) is bool)
    _require(decision != 'fresh_required' or not satisfied)
    _require((decision == 'reused') == (origin is not None))
    result = {'unit': unit, 'decision': decision, 'satisfied': satisfied,
              'invalidation_reason': _reason(reason), 'blocked_by': list(blocked),
              'origin': origin, 'origin_sha256': _sha(origin) if origin is not None else None, 'current': current,
              'artifact_reused': bool(decision == 'reused' and members),
              'artifact_outputs': list(members)}
    return result


def _finish(report, rows, *, complete, estimates=None):
    _require(type(complete) is bool and len(rows) <= MAX_ROWS
             and len({r['unit'] for r in rows}) == len(rows))
    report['units'] = sorted(rows, key=lambda row: row['unit'])
    report['inventory_complete'] = complete
    counts = Counter(row['decision'] for row in rows)
    report['counts'] = {name: counts[name] for name in ('reused', 'executed', 'fresh_required')}
    report['counts']['satisfied'] = sum(row['satisfied'] for row in rows)
    report['counts']['artifact_reused'] = sum(row['artifact_reused'] for row in rows)
    report['invalidation_reasons'] = dict(sorted(Counter(row['invalidation_reason'] for row in rows
                                                         if row['invalidation_reason']).items()))
    report['savings'] = _savings(rows, complete, estimates)
    return report


def source_report(native, *, elapsed_ns=None, estimates=None):
    """Project the native postmerge result; never use this projection for admission."""
    _require(isinstance(native, dict) and native.get('schema') == 'devtool.delivery-pr-merge.v1')
    report = _base('postmerge', native['repository'], native['head_sha'], native.get('source_tree'), native, elapsed_ns)
    observed = native.get('source_reuse')
    merge = native.get('merge')
    report['target_sha'] = _identity(merge['merge_commit'], reuse.SHA) if merge is not None else None
    _require(_positive(native.get('number')))
    report['pr_number'] = native['number']
    if observed is None:
        report['status'] = 'NOT_ENROLLED_OR_UNOBSERVED'
        return _finish(report, [], complete=False, estimates=estimates)
    _require(isinstance(observed, dict) and report['target_sha'] is not None)
    invalidation = observed.get('invalidation') or {}
    if invalidation.get('decision') == 'REFUSED':
        report['status'] = 'REFUSED'
        report['refusal_reason'] = _reason(invalidation.get('reason'))
        return _finish(report, [], complete=False, estimates=estimates)
    _require(observed.get('source_sha') == report['source_sha'] and observed.get('source_tree') == report['source_tree']
             and observed.get('target_sha') == report['target_sha'])
    report['policy_sha256'] = _identity(observed.get('policy_sha256'), reuse.HEX)
    gates = observed.get('gates')
    actions = invalidation.get('gates')
    _require(isinstance(gates, list) and 0 < len(gates) <= MAX_ROWS and isinstance(actions, list) and len(actions) == len(gates))
    decisions = {a['gate']: a for a in actions}
    _require(len(decisions) == len(gates) and set(decisions) == {g['gate'] for g in gates})
    rows = []
    for gate in gates:
        unit = _identity(gate['gate'], reuse.GATE)
        decision = STATES[gate['state']]
        action = decisions[unit]
        blocked = action['blocked_by_root']
        _require(isinstance(blocked, list) and len(set(blocked)) == len(blocked)
                 and set(blocked) <= set(decisions) and unit not in blocked
                 and all(decisions[root]['decision'] == 'FRESH_REQUIRED' for root in blocked)
                 and _positive(gate['workflow_id']) and action['workflow_id'] == gate['workflow_id']
                 and action['satisfied'] is (decision != 'fresh_required' and not blocked)
                 and action['decision'] == ('FRESH_REQUIRED' if decision == 'fresh_required' else 'PRESERVE_VERIFIED'))
        original = gate['original'].get('historical_original', gate['original']) if decision == 'reused' else None
        origin = _locator(original) if original is not None else None
        current = _locator(gate) if decision != 'fresh_required' else None
        members = _members(gate) if current else []
        if origin is not None:
            _require(origin['run_id'] != current['run_id'] and _members(original) == members)
        rows.append(_row(unit, decision, action['satisfied'], action['reason'],
                         origin=origin, current=current, members=members, blocked=blocked))
        rows[-1]['workflow_id'] = gate['workflow_id']
    report['status'] = 'OBSERVED'
    return _finish(report, rows, complete=True, estimates=estimates)


def ci24_report(native, *, elapsed_ns=None, estimates=None):
    """Only an exact, currently complete native CI24 observation has a shard roster."""
    _require(isinstance(native, dict) and native.get('workflow') == 'CI24')
    report = _base('ci24', native['repository'], native['source_sha'], native.get('source_tree'), native, elapsed_ns)
    for key in ('run_id', 'run_attempt', 'pr_number', 'workflow_id'):
        value = native.get(key)
        _require(value is None or _positive(value))
        report[key] = value
    inv = native.get('invalidation')
    _require(inv is None or native.get('ci_verified') is not True)
    if inv is not None:
        from .ci24_shard_reuse import project_invalidation
        plan = project_invalidation(inv)
        _require(plan is not None)
        report['status'] = 'INVALIDATED'
        report['independently_verified_shards'] = plan['independently_verified']
        rows = [_row(f"shard-{r['shard']:02d}", 'fresh_required', False, r['reason']) for r in plan['failures']]
        return _finish(report, rows, complete=False, estimates=estimates)
    if native.get('qualification_scope') == 'tree-equivalent':
        report['status'] = 'TREE_EQUIVALENT_CAMPAIGN_NOT_EXACT'
        report['tested_source_sha'] = _identity(native.get('tested_source_sha'), reuse.SHA)
        return _finish(report, [], complete=False, estimates=estimates)
    proof = native.get('verification') or {}
    exact = (native.get('state') == 'PASS_CI24_VERIFIED' and native.get('ci_verified') is True
             and native.get('qualification_complete') is True and native.get('qualification_scope') == 'exact-source'
             and native.get('tested_source_sha') == native['source_sha'] and proof.get('complete') is True
             and proof.get('run_id') == report['run_id'] and proof.get('run_attempt') == report['run_attempt']
             and _positive(report['run_id']) and _positive(report['run_attempt']))
    if not exact or 'shards_reused' not in proof:
        report['status'] = 'SHARD_TELEMETRY_UNAVAILABLE' if exact else 'PENDING_OR_UNVERIFIED'
        return _finish(report, [], complete=False, estimates=estimates)
    reused, fresh, provenance = proof['shards_reused'], proof['shards_fresh'], proof['shard_provenance']
    _require(isinstance(reused, list) and isinstance(fresh, list) and isinstance(provenance, dict)
             and all(type(n) is int and 1 <= n <= 24 for n in reused + fresh)
             and sorted(reused + fresh) == list(range(1, 25))
             and set(provenance) == {str(n) for n in range(1, 25)})
    rows = []
    for n in range(1, 25):
        item = provenance[str(n)]
        origin = _locator(item['origin'], shard=True) if n in reused else None
        _require((n in reused) == (item['origin'] is not None) and
                 (origin is None or origin['run_id'] != report['run_id']))
        current = {'run_id': report['run_id'], 'run_attempt': report['run_attempt'], 'shard': n,
                   'build_input_sha256': _identity(item['fingerprint'], reuse.HEX)}
        rows.append(_row(f'shard-{n:02d}', 'reused' if n in reused else 'executed', True,
                         origin=origin, current=current))
    report['status'] = 'OBSERVED'
    archives = proof.get('artifact_archive_sha256')
    if archives is not None:
        _require(isinstance(archives, dict) and 0 < len(archives) <= MAX_ROWS)
        report['verified_archives'] = {
            _identity(name, re.compile(r'[A-Za-z0-9_.-]{1,200}\Z')): _identity(value, reuse.HEX)
            for name, value in sorted(archives.items())}
    return _finish(report, rows, complete=True, estimates=estimates)


def _savings(rows, complete, estimates):
    """Estimates are separately reviewed counterfactuals, never actual billed time.

    One origin job/shard may cover multiple gates. Do not multiply an estimate
    for that execution; refuse ambiguous baselines instead of double counting.
    """
    origins = {}
    for row in rows:
        origin = row['origin']
        if origin is not None:
            key = (origin['run_id'], origin['run_attempt'], origin.get('job_id'), origin.get('shard'))
            origins.setdefault(key, []).append(row)
    values = {key: [] for key in METRICS}
    used = set()
    if estimates is not None:
        _require(isinstance(estimates, dict) and set(estimates) == {'schema', 'rows'}
                 and estimates['schema'] == ESTIMATES and isinstance(estimates['rows'], list)
                 and len(estimates['rows']) <= MAX_ROWS)
        for estimate in estimates['rows']:
            _require(isinstance(estimate, dict) and set(estimate) == {'unit', 'origin_sha256', *METRICS})
            match = [(key, row) for key, group in origins.items() for row in group
                     if row['unit'] == estimate['unit'] and _sha(row['origin']) == estimate['origin_sha256']]
            _require(len(match) == 1 and match[0][0] not in used and len(origins[match[0][0]]) == 1)
            used.add(match[0][0])
            for metric in METRICS:
                value = estimate[metric]
                _require(value is None or _nonnegative(value))
                if value is not None:
                    values[metric].append(value)
    totals = {}
    for metric, samples in values.items():
        known = complete and len(samples) == len(origins)
        totals[metric] = sum(samples) if known else None
        _require(totals[metric] is None or _nonnegative(totals[metric]))
    return {'kind': 'estimated', 'basis': 'reviewed-counterfactual-baselines-not-billing-or-measurement',
            'unique_reused_executions': len(origins), 'reviewed_estimates': len(used),
            'estimates_sha256': _sha(estimates) if estimates is not None else None,
            'avoided_build_seconds': totals['build_seconds'],
            'saved_runner_seconds': totals['runner_seconds'],
            'saved_runner_minutes': (totals['runner_seconds'] / 60 if totals['runner_seconds'] is not None else None),
            'avoided_download_count': totals['download_count'], 'avoided_download_bytes': totals['download_bytes']}


def summary(report):
    c = report['counts']
    prefix = '' if report['inventory_complete'] else 'partial / unavailable inventory · '
    return (f"{prefix}{c['reused']} reused · {c['executed']} executed · {c['fresh_required']} fresh required · "
            f"{c['satisfied']} satisfied")


def display_details(report):
    """Bounded display of the advisory data; never turn telemetry into a verdict."""
    costs = report['savings']
    def metric(key):
        value = costs[key]
        return 'unknown' if value is None else str(value)
    reasons = report['invalidation_reasons']
    refusal = report.get('refusal_reason')
    detail = (', '.join(f'{reason}: {count}' for reason, count in reasons.items())
              or refusal or 'none observed')
    elapsed = report['measurement']['observation_elapsed_ns']
    return {'efficiency_status': report['status'], 'efficiency_summary': summary(report),
            'efficiency_reasons': detail,
            'efficiency_provenance': (f"{costs['unique_reused_executions']} original executions; "
                                      f"{report['counts']['artifact_reused']} build artifact gates reused; "
                                      f"{len(report.get('verified_archives', {}))} verified archives"),
            'efficiency_savings': (f"estimated: build seconds {metric('avoided_build_seconds')}; "
                                   f"runner minutes {metric('saved_runner_minutes')}; "
                                   f"downloads {metric('avoided_download_count')}; bytes {metric('avoided_download_bytes')}"),
            'efficiency_overhead': ('not measured' if elapsed is None else
                                    f'{elapsed / 1_000_000_000:.3f}s measured observation (including provider reads)')}


def _observe_ci24(root, args):
    from . import qualification_workflows as q
    from .ci24_shard_reuse import CI24ShardInvalidation, project_invalidation
    head, branch = q._identity(root)
    slug = q.resolve_repository('', root)
    selectors = {'pr_number': args.pr_number, 'run_id': args.run_id}
    def selected():
        return q._ci24_lookup(root, head, slug=slug, branch=branch, **selectors)
    before = selected()
    before_id = ((before.row.get('last_observation') or {}).get('id') if before else None)
    try:
        result = q.ci24_track(root, approved=False, explicit_run_id=args.run_id, pr_number=args.pr_number,
                              checks=1, interval=1, auth=args.auth)
    except CI24ShardInvalidation as exc:
        after = selected()
        _require(after is not None and after.canonical)
        latest = after.row.get('last_observation') or {}
        _require(latest.get('status') == 'FAILED' and latest.get('id') is not None
                 and latest['id'] != before_id and latest.get('error_code') == 'CI24_SHARD_REUSE_INVALIDATED'
                 and latest.get('run_id') == after.row.get('run_id')
                 and project_invalidation(latest.get('invalidation')) == exc.plan)
        result = q._public_ci(after.row)
        _require(result.get('ci_verified') is False and result.get('invalidation') == exc.plan)
    _require(q._identity(root) == (head, branch) and result.get('source_sha') == head
             and result.get('repository') == slug
             and (args.pr_number is None or result.get('pr_number') == args.pr_number)
             and (args.run_id is None or result.get('run_id') == args.run_id))
    return result


def _output_path(root, path):
    _require(path.is_absolute() and '..' not in path.parts and path.parent.resolve(strict=True) == path.parent
             and path.parent.is_dir() and not path.is_relative_to(root.resolve())
             and not path.exists() and not path.is_symlink())
    info = path.parent.stat()
    _require(info.st_uid == os.geteuid() and stat.S_ISDIR(info.st_mode) and not info.st_mode & 0o077)
    return path


def retain(root, path, report):
    """Explicit exclusive local publication; no overwrite or proof authority."""
    path = _output_path(root, path)
    raw = _canonical(report) + b'\n'
    _require(len(raw) <= MAX_REPORT)
    # An interrupted publication can retain a private staging file; it never
    # exposes incomplete bytes at the requested path or overwrites a receipt.
    fd, staged = tempfile.mkstemp(prefix='.efficiency-staged-', dir=path.parent)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    publish_atomic_noreplace(Path(staged), path)
    _require(path.read_bytes() == raw)
    return hashlib.sha256(raw).hexdigest()


def _load_estimates(path, expected):
    _identity(expected, reuse.HEX)
    from .launcher_v4_package import pinned_read
    return reuse.strict_json(pinned_read(path, expected, limit=MAX_REPORT))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='Fresh absolute path in an existing private directory outside the checkout')
    parser.add_argument('--estimates', type=Path)
    parser.add_argument('--estimates-sha256')
    parser.add_argument('--json', action='store_true')
    sub = parser.add_subparsers(dest='operation', required=True)
    post = sub.add_parser('postmerge'); post.add_argument('--id', required=True)
    ci = sub.add_parser('ci24'); selector = ci.add_mutually_exclusive_group(required=True)
    selector.add_argument('--pr-number', type=int); selector.add_argument('--run-id', type=int)
    ci.add_argument('--auth', choices=('auto', 'app'), default='auto')
    args = parser.parse_args(argv)
    try:
        root = args.repo.resolve(strict=True)
        _output_path(root, args.output)
        _require((args.estimates is None) == (args.estimates_sha256 is None))
        estimates = _load_estimates(args.estimates, args.estimates_sha256) if args.estimates else None
        start = monotonic_ns()
        if args.operation == 'postmerge':
            _require(re.fullmatch(r'[a-f0-9]{32}', args.id) is not None)
            from .delivery_pr_merge import run
            native = run('postmerge', args.id, root, approved=False, display=False, durable=False)
            report = source_report(native, elapsed_ns=monotonic_ns()-start, estimates=estimates)
            qualified = native.get('postmerge_policy_qualified') is True
        else:
            _require(_positive(args.pr_number if args.pr_number is not None else args.run_id))
            native = _observe_ci24(root, args)
            report = ci24_report(native, elapsed_ns=monotonic_ns()-start, estimates=estimates)
            qualified = native.get('ci_verified') is True and native.get('qualification_complete') is True
        retain(root, args.output, report)
        if args.json:
            print(json.dumps(report, sort_keys=True, indent=2))
        else:
            for label, value in display_details(report).items():
                print(f"{label.removeprefix('efficiency_')}: {value}")
        return 0 if qualified else 3
    except (reuse.ERRORS + (RuntimeError, OverflowError)):
        # Native exceptions may contain credentials; do not echo provider prose.
        print('QUALIFICATION_EFFICIENCY_OBSERVATION_REFUSED', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
