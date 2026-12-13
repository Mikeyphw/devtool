"""Opt-in CI reuse with reviewed, immutable isolated execution inputs.

Never grants exact-commit, CI24, merge or release qualification. GitHub still
runs the required push job; its receipt distinguishes reused and executed work.
"""
from __future__ import annotations

import argparse
import base64
import binascii
from contextlib import contextmanager, nullcontext
import hashlib
import http.client
import ipaddress
import io
from datetime import datetime, timezone
from itertools import product
from importlib.resources import files
import json
import os
import posixpath
import stat
from pathlib import Path, PurePosixPath
import re
import selectors
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from urllib.parse import quote, urlsplit
from zipfile import ZipFile, BadZipFile
from zlib import error as ZlibError

from .actions_artifacts import _digest, _download_blob, _metadata, check_zip
from .actions_dispatch import _durable_record
from .ci_tree_evidence import git, tree
from .delivery_postmerge_policy import _strict_workflow
from .delivery_session import DeliverySessionError
from .github_actions import (GitHubActionsClient, GitHubActionsError,
                             GitHubGatewayReadUnavailable, GitHubResourceUnavailable)
from .native_source_identity import git_bytes
from .native_runtime_preflight import NativePreflightError

POLICY = 'config/delivery-source-reuse.json'
HISTORY_POLICY = 'config/delivery-source-reuse-history.json'
HISTORY_SCHEMA = 'devtool.source-reuse-history.v1'
MAX_HISTORY_DEPTH = 16
SCHEMA = 'devtool.source-reuse-proof.v1'
RECURSIVE_SCHEMA = 'devtool.source-reuse-proof.v2'
FINGERPRINT_SCHEMA = 'devtool.source-reuse-proof.v3'
FINGERPRINT_CONTRACT = 'reviewed-build-inputs-offline-v3'
FINGERPRINT_ALGORITHM = 'devtool.build-input-fingerprint.v1'
NETWORK_CONTRACT = 'reviewed-pinned-dependencies-v4'
NETWORK_SCHEMA = 'devtool.source-reuse-proof.v6'
ARTIFACT_SCHEMA = 'devtool.source-reuse-proof.v7'
ARTIFACT_ALGORITHM = 'devtool.artifact-output.v1'
MAX_OUTPUT_BYTES = 128 * 1024 * 1024
OUTPUT_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,119}\Z')
OUTPUT_KINDS = {'unsigned-apk', 'binary', 'package', 'test-report', 'lint-report', 'generated-output', 'intermediate'}
NETWORK_ALGORITHM = 'devtool.build-input-fingerprint.v2'
DEPENDENCY_ALGORITHM = 'devtool.dependency-staging.v1'
PROFILE_PROBES = {
    'android-gradle': {'jdk', 'gradle', 'android-sdk'},
    'flutter-dart': {'flutter', 'dart'},
    'python': {'python'},
    'rust': {'rustc', 'cargo'},
    'node-js': {'node', 'npm'},
    'kotlin-jvm': {'jdk', 'kotlin', 'gradle'},
    'reviewed-custom': {'toolchain'},
}
MAX_DEPENDENCIES = 256
MAX_DEPENDENCY_BYTES = 512 * 1024 * 1024
MAX_DEPENDENCY_TOTAL = 2 * 1024 * 1024 * 1024
DEPENDENCY_TIMEOUT = 120
STAGING_TIMEOUT = 900
MIN_SCRATCH_BYTES = 64 * 1024 * 1024
MAX_SCRATCH_BYTES = 16 * 1024 * 1024 * 1024
DEPENDENCY_HOST = re.compile(r'(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}\Z')
DEPENDENCY_PATH = re.compile(r'/[A-Za-z0-9._+/-]{1,2047}\Z')
DEPENDENCY_FILENAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,199}\Z')
CAPSULE_ENV = {'HOME': '/tmp', 'TZ': 'UTC', 'LANG': 'C', 'SOURCE_DATE_EPOCH': '0'}
INPUT_ROLES = {'dependency-lock', 'generated-source', 'patch', 'build-config', 'external-vendored', 'toolchain-lock', 'version-metadata'}
MAX_PROBE_OUTPUT = 65536
LEGACY_CONTRACT = 'reviewed-tree-only-offline-no-clock-history-event-or-secrets-v1'
RECURSIVE_CONTRACT = 'reviewed-recursive-tree-offline-no-clock-history-event-or-secrets-v2'
MAX_SUBMODULES = 64
MAX_DEPTH = 12
MAX_ENTRIES = 8192
SHA = re.compile(r'[0-9a-f]{40}\Z')
HEX = re.compile(r'[0-9a-f]{64}\Z')
SLUG = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z')
BRANCH = re.compile(r'[A-Za-z0-9._/-]{1,200}\Z')
WORKFLOW = re.compile(r'\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml\Z')
GATE = re.compile(r'[a-z][a-z0-9-]{0,63}\Z')
IMAGE = re.compile(r'[a-z0-9][a-z0-9./:_-]{0,254}@sha256:[0-9a-f]{64}\Z')
MAX_BYTES = 128 * 1024 * 1024
ERRORS = (GitHubActionsError, NativePreflightError, DeliverySessionError, OSError, ValueError, KeyError,
          TypeError, AttributeError, binascii.Error, BadZipFile, subprocess.SubprocessError, tarfile.TarError, http.client.HTTPException, ZlibError, EOFError)


# The public reason is selected at the actual guard, never parsed from provider
# prose, a subprocess exception, or a caller-supplied receipt. This diagnostic
# does not grant execution/dispatch authority or qualify any evidence.
INVALIDATION_SCHEMA = 'devtool.qualification-invalidation.v1'
INVALIDATION_REASONS = frozenset({
    'INPUTS_CHANGED', 'POLICY_CHANGED', 'WORKFLOW_CHANGED', 'IDENTITY_CHANGED',
    'EVIDENCE_MISSING', 'EVIDENCE_AMBIGUOUS', 'EVIDENCE_EXPIRED',
    'EVIDENCE_CORRUPT', 'EVIDENCE_CHANGED', 'EVIDENCE_UNVERIFIABLE',
    'PROVIDER_UNAVAILABLE', 'EXECUTION_NOT_SUCCESSFUL', 'PREREQUISITE_FAILED',
    'ROSTER_CHANGED', 'FRESH_ONLY', 'FRESH_ORIGINAL', 'FRESH_RETRY',
    'NO_ELIGIBLE_ORIGINAL', 'TARGET_EVIDENCE_MISSING', 'RELEASE_INPUTS_CHANGED',
    'EVIDENCE_REVOKED', 'TRUST_UNVERIFIABLE',
})


class ReuseInvalidation(GitHubActionsError):
    def __init__(self, reason, message):
        if reason not in INVALIDATION_REASONS:
            raise ValueError('Unknown qualification invalidation reason')
        self.reason = reason
        super().__init__(message)


def invalidation_reason(exc, default='EVIDENCE_UNVERIFIABLE'):
    if isinstance(exc, ReuseInvalidation) and exc.reason in INVALIDATION_REASONS:
        return exc.reason
    if isinstance(exc, (GitHubGatewayReadUnavailable, GitHubResourceUnavailable)):
        return 'PROVIDER_UNAVAILABLE'
    return default if default in INVALIDATION_REASONS else 'EVIDENCE_UNVERIFIABLE'


def need(ok, reason, *, invalidation=None):
    if not ok:
        if invalidation is not None:
            raise ReuseInvalidation(invalidation, reason)
        raise GitHubActionsError(reason)


def invalidate(entry, reason):
    # Discard all previously admitted provenance when a later readback fails.
    identity = {key: entry[key] for key in ('gate', 'workflow_id')}
    entry.clear()
    entry.update(**identity, state='FRESH_VALIDATION_REQUIRED',
                 invalidation=reason if reason in INVALIDATION_REASONS else 'EVIDENCE_UNVERIFIABLE')


def invalidation_plan(policy, results):
    """Minimal affected obligations, plus transitive unsatisfied prerequisites.

    A qualification-only edge blocks satisfaction; it is not a mutable
    build-output edge. Reviewed capsule admission separately excludes such
    inputs. Never destroy independently verified dependent evidence. This
    projection cannot authorize a retry or change exact provider job rosters.
    """
    gates = {gate['id']: gate for gate in policy['gates']}
    evidence = {entry['gate']: entry for entry in results}
    need(len(gates) == len(policy['gates']) == len(evidence) == len(results)
         and gates.keys() == evidence.keys(), 'Incomplete invalidation inventory')
    need(all(entry['workflow_id'] == gates[gid]['workflow_id'] and entry['state'] in
             ('FRESH_VALIDATION_REQUIRED', 'EXACT_COMMIT_QUALIFIED', 'INPUT_EQUIVALENT_REUSED', 'TREE_EQUIVALENT_REUSED')
             for gid, entry in evidence.items()), 'Unverified invalidation evidence state')
    roots = {}; pending = set(gates)
    while pending:
        ready = sorted(gid for gid in pending if set(gates[gid].get('qualification_needs', [])) <= roots.keys())
        need(ready, 'Invalid qualification dependency closure')
        for gid in ready:
            entry = evidence[gid]
            parents = gates[gid].get('qualification_needs', [])
            missing = {root for dep in parents for root in roots[dep]}
            if entry['state'] == 'FRESH_VALIDATION_REQUIRED':
                missing.add(gid)
            roots[gid] = sorted(missing)
            pending.remove(gid)
    items = []; workflows = {}
    for gid, gate in gates.items():
        entry = evidence[gid]
        fresh = entry['state'] == 'FRESH_VALIDATION_REQUIRED'
        blocked = sorted({root for dep in gate.get('qualification_needs', []) for root in roots[dep]})
        reason = entry.get('invalidation', 'EVIDENCE_UNVERIFIABLE') if fresh else None
        need(reason is None or reason in INVALIDATION_REASONS, 'Unreviewed invalidation reason')
        if fresh:
            workflows.setdefault(gate['workflow_id'], []).append(gid)
        items.append({'gate': gid, 'workflow_id': gate['workflow_id'],
                      'decision': 'FRESH_REQUIRED' if fresh else 'PRESERVE_VERIFIED',
                      'reason': reason, 'blocked_by_root': blocked,
                      'satisfied': not fresh and not blocked})
    return {'schema': INVALIDATION_SCHEMA, 'gates': items,
            'fresh_required': [row['gate'] for row in items if row['decision'] == 'FRESH_REQUIRED'],
            'workflows': [{'workflow_id': wid, 'affected_gates': ids} for wid, ids in sorted(workflows.items())],
            'dispatch_authorized': False,
            'next_action': 'RECONCILE_EXISTING_OR_APPROVED_FRESH_EXECUTION' if workflows else 'NONE'}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def producer_sha256():
    package = files("devtool")
    return graph_hash({name: digest(package.joinpath(name).read_bytes()) for name in
                       ("source_reuse.py", "qualification_trust.py", "qualification_registry.py",
                        "xdg.py", "storage_layout.py", "qualification_reservations.py", "actions_dispatch.py",
                        "host_file_lock.py", "launcher_v4_package.py")})


def match(regex, value):
    return isinstance(value, str) and regex.fullmatch(value) is not None


def positive(value):
    return type(value) is int and value > 0


def text(value):
    return isinstance(value, str) and 0 < len(value) <= 160 and value == value.strip() and all(ord(c) >= 32 for c in value)


def strict_json(raw):
    def pairs(values):
        row = {}
        for key, value in values:
            need(key not in row, 'Duplicate source reuse record key')
            row[key] = value
        return row
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: need(False, "Nonfinite source reuse JSON"))


def blob(root, commit, path, *, limit=65536):
    need(match(SHA, commit), 'Invalid source reuse commit')
    rows = git_bytes(root, 'ls-tree', '-z', commit, '--', path, offline=True)
    if not rows:
        return None
    expected = rb'100644 blob ([0-9a-f]{40})\t' + re.escape(path.encode()) + rb'\x00'
    result = re.fullmatch(expected, rows)
    need(result is not None, 'Unsafe source reuse policy or workflow blob')
    identity = result[1].decode()
    size = int(git_bytes(root, 'cat-file', '-s', identity, offline=True))
    need(0 <= size <= limit, 'Oversized source reuse blob')
    data = git_bytes(root, 'cat-file', 'blob', identity, offline=True)
    need(len(data) == size and git_object_digest('blob', data) == identity, 'Source reuse policy or workflow object differs')
    return data


# QRE03 uses a bounded, literal subset of Actions workflow syntax. The graph
# describes execution ordering, not an assertion that a dependency's verdict
# or binary can be inherited. Every enrolled capsule remains independently
# isolated and the original exact provider workflow conclusions remain required.
GRAPH_SCHEMA = 'devtool.source-reuse-proof.v4'
GRAPH_ALGORITHM = 'devtool.workflow-graph.v1'
DYNAMIC_GRAPH_ALGORITHM = 'devtool.workflow-graph.v2'
GRAPH_EVENTS = ('pull_request', 'push')
PARTIAL_SCHEMA = 'devtool.source-reuse-proof.v5'
PARTIAL_DECISION_SCHEMA = 'devtool.partial-source-qualification.v1'
JOB_KEY = re.compile(r'[A-Za-z_][A-Za-z0-9_-]{0,63}\Z')
PINNED_ACTION = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[a-f0-9]{40}\Z')
GRAPH_EXPR = re.compile(r'\$\{\{\s*(matrix|inputs)\.([A-Za-z_][A-Za-z0-9_-]*)\s*\}\}')
ARTIFACT_LABEL = re.compile(r'[A-Za-z0-9_.-]{1,120}\Z')
READ_PERMISSIONS = {'contents': 'read', 'actions': 'read', 'pull-requests': 'read'}


def graph_gate(gate):
    return '_workflow_graph' in gate


def graph_hash(graph):
    return digest(json.dumps(graph, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode('ascii'))


def graph_events(value):
    """Only conditions whose outcome is independently derivable are admitted."""
    if value is None or value is True or value in ('success()', '${{ success() }}', '${{ true }}'):
        return {'push', 'pull_request'}
    if value is False or value == '${{ false }}':
        return set()
    need(isinstance(value, str), 'Unsupported graph condition')
    expression = value.strip()
    if expression.startswith('${{') and expression.endswith('}}'):
        expression = expression[3:-2].strip()
    match_event = re.fullmatch(r"github\.event_name\s*(==|!=)\s*'(push|pull_request)'", expression)
    need(match_event is not None, 'Unsupported graph condition')
    op, event = match_event.groups()
    return {event} if op == '==' else {'push', 'pull_request'} - {event}


def dynamic_graph_condition(value, inputs, deps=(), outputs=None):
    """Evaluate a deliberately small, typed Actions predicate grammar.

    Job conditions are evaluated before matrix expansion. No eval, provider
    output, mutable context, status override, or truthiness coercion is used.
    """
    if value is None or type(value) is bool:
        return set(GRAPH_EVENTS) if value is not False else set()
    need(isinstance(value, str) and len(value) <= 1024, 'Unsupported dynamic graph condition')
    outputs = {} if outputs is None else outputs
    expr = value.strip()
    if expr.startswith('${{') and expr.endswith('}}'):
        expr = expr[3:-2].strip()

    need('success()' not in expr or expr == 'success()', 'Unsupported combined graph status expression')

    def atom(term, event):
        term = term.strip()
        if term in ('true', 'false', 'success()'):
            return term != 'false'
        m = re.fullmatch(r"(github\.event_name|inputs\.[A-Za-z_][A-Za-z0-9_-]*|needs\.[A-Za-z_][A-Za-z0-9_-]*\.outputs\.[A-Za-z_][A-Za-z0-9_-]*)\s*(==|!=)\s*('(?:[A-Za-z0-9_.-]{0,80})'|true|false|-?(?:0|[1-9][0-9]*))", term)
        if m:
            key, op, literal = m.groups()
            if key.startswith('needs.'):
                _, producer, _, output = key.split('.')
                need(producer in deps and output in outputs.get(producer, {}), 'Unreviewed dynamic graph condition output')
                lhs = outputs[producer][output]
            else:
                lhs = event if key == 'github.event_name' else inputs.get(key[7:])
            rhs = literal[1:-1] if literal.startswith("'") else ({'true': True, 'false': False}[literal] if literal in ('true', 'false') else int(literal))
            need(type(lhs) is type(rhs) and (type(rhs) is not int or abs(rhs) <= 2**53 - 1), 'Untyped dynamic graph comparison')
            equal = lhs.casefold() == rhs.casefold() if isinstance(lhs, str) else lhs == rhs
            return equal if op == '==' else not equal
        m = re.fullmatch(r'(!\s*)?inputs\.([A-Za-z_][A-Za-z0-9_-]*)', term)
        need(m is not None and type(inputs.get(m[2])) is bool, 'Unsupported dynamic graph condition')
        return not inputs[m[2]] if m[1] else inputs[m[2]]

    # Evaluate all atoms, even in unreachable branches, to refuse unknown syntax.
    result = set()
    for event in GRAPH_EVENTS:
        groups = [[atom(term, event) for term in group.split('&&')] for group in expr.split('||')]
        if any(all(group) for group in groups):
            result.add(event)
    return result


def dynamic_graph_outputs(job, event):
    """Independently derive outputs from a reviewed literal-only job.

    Admit one unconditional step with literal printf or exact event branch.
    The producer may not read checkout, network, secrets, arbitrary runtime
    context, or user scripts.
    The authenticated provider must later attest its mandatory step succeeded.
    """
    need(set(job) <= {'name', 'runs-on', 'steps', 'outputs', 'timeout-minutes'}
         and job.get('runs-on') == 'ubuntu-24.04', 'Unsupported dynamic graph output producer')
    steps = job.get('steps')
    outputs = job.get('outputs')
    need(isinstance(steps, list) and len(steps) == 1 and isinstance(steps[0], dict)
         and set(steps[0]) == {'name', 'id', 'run', 'shell'} and steps[0]['shell'] == 'bash'
         and graph_literal(steps[0]['name']) and match(JOB_KEY, steps[0]['id'])
         and isinstance(steps[0]['run'], str) and len(steps[0]['run']) <= 8192
         and isinstance(outputs, dict) and len(outputs) == 1, 'Unsupported dynamic graph output producer step')
    step = steps[0]
    name, ref = next(iter(outputs.items()))
    need(match(JOB_KEY, name) and ref == '${{ steps.' + step['id'] + '.outputs.' + name + ' }}',
         'Unreviewed dynamic graph output binding')
    prefix = "printf '%s\\n' '" + name + '='
    suffix = "' >> \"$GITHUB_OUTPUT\""
    def literal(command):
        need(command.startswith(prefix) and command.endswith(suffix), 'Unreviewed dynamic graph output command')
        raw = command[len(prefix):-len(suffix)]
        if raw.startswith('{'):
            graph_matrix({'strategy': {'matrix': dynamic_graph_json(raw)}})
        else:
            need(re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', raw) is not None, 'Invalid literal graph output')
        return raw
    command = step['run']
    branch = re.fullmatch(r'if \[ "\$GITHUB_EVENT_NAME" = (push|pull_request) \]; then\n  ([^\n]+)\nelse\n  ([^\n]+)\nfi', command)
    if branch:
        first, second = literal(branch[2]), literal(branch[3])
        value = first if event == branch[1] else second
    else:
        value = literal(command)
    return {name: value}, step['name']


def dynamic_graph_json(raw):
    # Refuse shell delimiters, line breaks, arbitrary strings and excessive JSON
    # before parsing. graph_matrix subsequently validates the complete roster.
    need(isinstance(raw, str) and len(raw) <= 4096 and re.fullmatch(r'[A-Za-z0-9_.,:\[\]{}" +\-]+', raw) is not None,
         'Unsupported dynamic graph JSON')
    try:
        value = strict_json(raw)
    except (ValueError, RecursionError) as exc:
        raise GitHubActionsError('Invalid dynamic graph JSON') from exc
    need(isinstance(value, dict), 'Dynamic graph matrix must be an object')
    return value


def dynamic_graph_strategy(job, inputs, event, deps, outputs):
    if 'strategy' not in job:
        return {}
    strategy = graph_expand(job['strategy'], {}, inputs, typed=True)
    need(isinstance(strategy, dict), 'Unsupported dynamic graph strategy')
    matrix = strategy.get('matrix')
    if isinstance(matrix, str):
        # Support only independently reproducible event selection, literal JSON,
        # or an explicit needs edge to a reviewed literal producer.
        m = re.fullmatch(r"\$\{\{\s*fromJSON\(\s*github\.event_name\s*==\s*'(push|pull_request)'\s*&&\s*'([^']*)'\s*\|\|\s*'([^']*)'\s*\)\s*\}\}", matrix)
        if m:
            first, second = dynamic_graph_json(m[2]), dynamic_graph_json(m[3])
            # Both branches must be fully valid, including the nonselected one.
            graph_matrix({'strategy': {**strategy, 'matrix': first}})
            graph_matrix({'strategy': {**strategy, 'matrix': second}})
            value = first if event == m[1] else second
        else:
            m = re.fullmatch(r"\$\{\{\s*fromJSON\(\s*'([^']*)'\s*\)\s*\}\}", matrix)
            if m:
                value = dynamic_graph_json(m[1])
            else:
                m = re.fullmatch(r'\$\{\{\s*fromJSON\(\s*needs\.([A-Za-z_][A-Za-z0-9_-]*)\.outputs\.([A-Za-z_][A-Za-z0-9_-]*)\s*\)\s*\}\}', matrix)
                need(m is not None and m[1] in deps and m[2] in outputs.get(m[1], {}), 'Unreviewed dynamic graph matrix source')
                value = dynamic_graph_json(outputs[m[1]][m[2]])
        strategy = {**strategy, 'matrix': value}
    return {'strategy': strategy}


def graph_for_event(graph, event):
    need(event in GRAPH_EVENTS, 'Unsupported graph event')
    return graph['event_graphs'][event] if graph.get('algorithm') == DYNAMIC_GRAPH_ALGORITHM else graph


def graph_matrix(job):
    """Bounded static axes, partial excludes, and literal include rows."""
    if 'strategy' not in job:
        return [{}]
    strategy = job['strategy']
    need(isinstance(strategy, dict) and set(strategy) <= {'matrix', 'fail-fast', 'max-parallel'}
         and 'matrix' in strategy and type(strategy.get('fail-fast', True)) is bool
         and type(strategy.get('max-parallel', 1)) is int and 1 <= strategy.get('max-parallel', 1) <= 64,
         'Unsupported graph matrix strategy')
    matrix = strategy['matrix']
    need(isinstance(matrix, dict) and 1 <= len(matrix) <= 14, 'Unsupported dynamic graph matrix')

    def scalar(value):
        return (type(value) in (str, int, bool) and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', str(value)) is not None
                and (type(value) is not int or abs(value) <= 2**53 - 1))

    def records(key):
        rows = matrix.get(key, [])
        need(isinstance(rows, list) and len(rows) <= 64 and all(
            isinstance(row, dict) and 1 <= len(row) <= 12
            and all(match(JOB_KEY, k) and scalar(v) for k, v in row.items()) for row in rows),
            'Invalid literal graph matrix row')
        need(len({graph_hash(row) for row in rows}) == len(rows), 'Duplicate graph matrix row')
        return rows

    include = records('include'); exclude = records('exclude')
    axes = {key: values for key, values in matrix.items() if key not in ('include', 'exclude')}
    count = 1
    for key, values in axes.items():
        need(match(JOB_KEY, key) and isinstance(values, list) and 1 <= len(values) <= 64
             and all(scalar(v) for v in values) and len({graph_hash(v) for v in values}) == len(values),
             'Invalid literal graph matrix axis')
        count *= len(values)
        need(count <= 64, 'Oversized graph matrix expansion')
    def agrees(row, pattern):
        return all(k in row and type(row[k]) is type(v) and row[k] == v for k, v in pattern.items())
    need(all(set(row) <= set(axes) for row in exclude), 'Unknown graph matrix exclude axis')
    originals = [dict(zip(axes, values)) for values in product(*axes.values())] if axes else []
    originals = [row for row in originals if not any(agrees(row, x) for x in exclude)]
    rows = [dict(row) for row in originals]; additional = []
    for entry in include:
        matches = [i for i, row in enumerate(originals) if agrees(row, {k: v for k, v in entry.items() if k in axes})]
        if matches:
            for i in matches:
                rows[i].update(entry)
        else:
            additional.append(dict(entry))
    rows += additional
    need(1 <= len(rows) <= 64 and len({graph_hash(row) for row in rows}) == len(rows),
         'Empty, oversized or ambiguous graph matrix roster')
    return rows


def graph_expand(value, row, inputs=None, *, typed=False):
    """Resolve only literal matrix/input substitutions, never arbitrary expressions."""
    inputs = {} if inputs is None else inputs
    if isinstance(value, str):
        def resolve(m):
            values = row if m[1] == 'matrix' else inputs
            need(m[2] in values, 'Missing reviewed graph expression value')
            return values[m[2]]
        def substitute(m):
            result = resolve(m)
            return str(result).lower() if type(result) is bool else str(result)
        if typed and GRAPH_EXPR.fullmatch(value):
            return resolve(GRAPH_EXPR.fullmatch(value))
        return GRAPH_EXPR.sub(substitute, value)
    if isinstance(value, list):
        return [graph_expand(v, row, inputs, typed=typed) for v in value]
    if isinstance(value, dict):
        return {k: graph_expand(v, row, inputs, typed=typed) for k, v in value.items()}
    return value


def graph_document(raw):
    # PyYAML's safe loader still supports recursive aliases and YAML 1.1's
    # surprising yes/no/on/off booleans. Bound the reviewed grammar before
    # constructing it and use explicit YAML 1.2-style booleans/decimal ints.
    import yaml
    class GraphLoader(yaml.SafeLoader):
        pass
    GraphLoader.yaml_implicit_resolvers = {
        k: [(tag, pattern) for tag, pattern in values
            if tag not in ('tag:yaml.org,2002:bool', 'tag:yaml.org,2002:int', 'tag:yaml.org,2002:timestamp')]
        for k, values in yaml.SafeLoader.yaml_implicit_resolvers.items()}
    GraphLoader.add_implicit_resolver('tag:yaml.org,2002:bool', re.compile(r'^(?:true|false)$', re.I), list('tTfF'))
    GraphLoader.add_implicit_resolver('tag:yaml.org,2002:int', re.compile(r'^-?(?:0|[1-9][0-9]*)$'), list('-0123456789'))
    def mapping(loader, node):
        result = {}
        for k, v in node.value:
            key = loader.construct_object(k)
            need(isinstance(key, str) and key not in result, 'Invalid or duplicate graph YAML key')
            result[key] = loader.construct_object(v)
        return result
    GraphLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        depth = 0
        for i, event in enumerate(yaml.parse(raw, Loader=GraphLoader)):
            depth += isinstance(event, yaml.CollectionStartEvent) - isinstance(event, yaml.CollectionEndEvent)
            need(i < 32768 and depth <= 32 and not isinstance(event, yaml.AliasEvent)
                 and not getattr(event, 'anchor', None) and not getattr(event, 'tag', None),
                 'Graph YAML aliases, explicit tags or excessive structure')
        result = yaml.load(raw, Loader=GraphLoader)
        need(isinstance(result, dict), 'Invalid graph workflow document')
        return result
    except (yaml.YAMLError, RecursionError) as exc:
        raise GitHubActionsError('Invalid graph workflow YAML') from exc


def graph_call_inputs(trigger, supplied):
    """Reviewed local workflow calls with bounded literal typed values only."""
    if trigger == 'workflow_call' or trigger == {'workflow_call': None}:
        spec = {}
    else:
        need(isinstance(trigger, dict) and set(trigger) == {'workflow_call'}
             and isinstance(trigger['workflow_call'], dict)
             and set(trigger['workflow_call']) <= {'inputs'}, 'Unsupported reusable workflow trigger or secrets/outputs')
        spec = trigger['workflow_call'].get('inputs', {})
    need(isinstance(spec, dict) and len(spec) <= 16 and isinstance(supplied, dict)
         and set(supplied) <= set(spec), 'Unknown reusable workflow input')
    values = {}
    types = {'string': str, 'boolean': bool, 'number': int}
    for key, entry in spec.items():
        need(match(JOB_KEY, key) and isinstance(entry, dict) and set(entry) <= {'type', 'required', 'default', 'description'}
             and isinstance(entry.get('type'), str) and entry['type'] in types
             and type(entry.get('required', False)) is bool, 'Unsupported reusable input declaration')
        kind = types[entry['type']]
        def valid(value):
            return (type(value) is kind and (kind is not str or value == '' or re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', value))
                    and (kind is not int or abs(value) <= 2**53 - 1))
        need('default' not in entry or valid(entry['default']), 'Invalid reusable input default')
        need(key in supplied or not entry.get('required', False), 'Missing required reusable input')
        value = supplied.get(key, entry.get('default', kind()))
        need(valid(value), 'Unreviewed reusable input value')
        values[key] = value
    return values


def graph_literal(value):
    return text(value) and '${{' not in value and '$(' not in value


def _compile_graph(root, base, head, raw, gates, branch, reusable_pins, *, event=None):
    """Compile reviewed workflow bytes to an exact, bounded provider roster.

    Local reusable calls are expanded recursively; their blobs are independently
    pinned and later verified in both tested source inventories. The graph is
    compiled only from previously reviewed policy/workflow bytes.
    """
    nodes = {}; workflow_blobs = {}; used = set(); calls = 0
    output_producers = {}
    main = gates[0]['workflow_path']
    workflow_blobs[main] = git_object_digest('blob', raw)
    doc = graph_document(raw)
    need(doc.get('name') == gates[0]['workflow_name'] and not ('on' in doc and True in doc)
         and doc.get('on', doc.get(True)) == {'push': {'branches': [branch]}, 'pull_request': {'branches': [branch]}},
         'Unreviewed graph workflow trigger or name')

    def compile_jobs(document, path, prefix, name_prefix, inherited, inherited_events, stack, inputs):
        nonlocal calls
        calls += 1
        need(calls <= 64 and len(stack) <= 8 and document.get('permissions') == READ_PERMISSIONS
             and set(document) <= {'name', 'on', 'permissions', 'jobs'}, 'Unreviewed graph workflow configuration')
        jobs = document.get('jobs')
        need(isinstance(jobs, dict) and 1 <= len(jobs) <= 64, 'Invalid graph workflow job inventory')
        keys = set(jobs)
        pending = {}
        for key, job in jobs.items():
            need(match(JOB_KEY, key) and isinstance(job, dict), 'Invalid graph job key')
            deps = job.get('needs', [])
            if isinstance(deps, str):
                deps = [deps]
            need(isinstance(deps, list) and all(isinstance(d, str) and d in keys and d != key for d in deps)
                 and len(set(deps)) == len(deps), 'Unknown or duplicate graph execution dependency')
            pending[key] = deps
        results = {}; outputs = {}
        while pending:
            ready = [key for key, deps in pending.items() if all(d in results for d in deps)]
            need(ready, 'Cyclic graph execution dependencies')
            for key in sorted(ready):
                job = jobs[key]; deps = pending.pop(key)
                parents = sorted({n for dep in deps for n in results[dep]} | set(inherited))
                events = inherited_events & (dynamic_graph_condition(job.get('if'), inputs, deps, outputs) if event is not None
                                             else graph_events(graph_expand(job.get('if'), {}, inputs, typed=True)))
                for parent in parents:
                    events &= set(nodes[parent]['events'])
                expanded = []
                # Only the opt-in dynamic grammar may select the matrix structure.
                strategy_job = (dynamic_graph_strategy(job, inputs, event, deps, outputs) if event is not None
                                else ({'strategy': graph_expand(job['strategy'], {}, inputs, typed=True)} if 'strategy' in job else {}))
                rows = graph_matrix(strategy_job)
                if event is not None and 'strategy' in job:
                    need(event in events, 'Conditional matrix job roster is ambiguous')
                if event is not None and 'outputs' in job:
                    need(event in events, 'Conditional dynamic output producer')
                    outputs[key], producer_step = dynamic_graph_outputs(job, event)
                    output_producers[prefix + key] = producer_step
                if 'uses' in job:
                    need(set(job) <= {'name', 'uses', 'needs', 'if', 'strategy', 'with'} and isinstance(job['uses'], str)
                         and job['uses'].startswith('./') and job['uses'][2:] in reusable_pins,
                         'Only reviewed local reusable workflows without secrets are admitted')
                    child = job['uses'][2:]
                    need(child not in stack and match(WORKFLOW, child), 'Recursive or invalid reusable workflow')
                    for source in (base, head):
                        child_raw = blob(root, source, child, limit=512 * 1024)
                        need(child_raw is not None and digest(child_raw) == reusable_pins[child], 'Reviewed reusable workflow changed')
                    called = graph_document(child_raw)
                    need(not ('on' in called and True in called), 'Ambiguous reusable workflow trigger')
                    trigger = called.get('on', called.get(True))
                    workflow_blobs[child] = git_object_digest('blob', child_raw); used.add(child)
                    labels = set()
                    for i, matrix in enumerate(rows):
                        label = graph_expand(job.get('name', key), matrix, inputs)
                        need(graph_literal(label) and ' / ' not in label and label not in labels, 'Invalid or duplicate reusable workflow display name')
                        labels.add(label)
                        supplied = graph_expand(job.get('with', {}), matrix, inputs, typed=True)
                        child_inputs = graph_call_inputs(trigger, supplied)
                        call_id = key + (f'[{i}]' if 'strategy' in job else '')
                        expanded.extend(compile_jobs(called, child, prefix + call_id + '/', name_prefix + label + ' / ',
                                                     parents, events, (*stack, child), child_inputs))
                else:
                    need(set(job) <= ({'name', 'runs-on', 'needs', 'if', 'strategy', 'steps', 'timeout-minutes'}
                                      | ({'outputs'} if event is not None else set())),
                         'Unsupported graph job configuration')
                    if 'timeout-minutes' in job:
                        need(type(job['timeout-minutes']) is int and 1 <= job['timeout-minutes'] <= 360, 'Invalid graph timeout')
                    for i, matrix in enumerate(rows):
                        need(graph_expand(job.get('runs-on'), matrix, inputs) == 'ubuntu-24.04', 'Unsupported graph runner')
                        label = graph_expand(job.get('name', key), matrix, inputs)
                        need(graph_literal(label) and ' / ' not in label, 'Ambiguous graph job display name')
                        name = name_prefix + label
                        need(text(name) and all(n['name'] != name for n in nodes.values()), 'Duplicate graph job display name')
                        steps = graph_expand(job.get('steps'), matrix, inputs)
                        need(isinstance(steps, list) and 1 <= len(steps) <= 30, 'Invalid graph steps')
                        for step in steps:
                            need(isinstance(step, dict) and 'continue-on-error' not in step
                                 and ('uses' not in step or match(PINNED_ACTION, step['uses'])), 'Unpinned or nonmandatory graph step')
                        node_id = prefix + key + (f'[{i}]' if 'strategy' in job else '')
                        need(len(nodes) < 128 and len(node_id) <= 256, 'Oversized graph job roster')
                        nodes[node_id] = {'name': name, 'job_key': key, 'workflow_path': path, 'matrix': matrix, 'inputs': inputs,
                                          'execution_needs': parents, 'events': sorted(events), 'steps': steps}
                        expanded.append(node_id)
                results[key] = expanded
        return [n for values in results.values() for n in values]

    compile_jobs(doc, main, '', '', [], {event} if event is not None else set(GRAPH_EVENTS), (main,), {})
    enrolled = {}; uploads = {}; downloads = []
    for gate in gates:
        selected = [(key, node) for key, node in nodes.items() if node['name'] == gate['job']]
        need(len(selected) == 1, 'Enrolled graph job missing or ambiguous')
        key, node = selected[0]
        need(key not in enrolled and (event in node['events'] if event is not None else set(node['events']) == set(GRAPH_EVENTS)),
             'Enrolled graph gate is duplicate or conditional')
        need(key not in output_producers, 'Dynamic output producer cannot be an enrolled gate')
        upload_step = validate_capsule_steps(node['steps'], gate, graph=True)
        enrolled[key] = {'gate': gate['id'], 'capsule_step': gate['step'], 'upload_step': upload_step}
    for key, node in nodes.items():
        for step in node['steps']:
            action = step.get('uses', '').split('@')[0]
            if action not in ('actions/upload-artifact', 'actions/download-artifact'):
                continue
            if key in enrolled and action == 'actions/upload-artifact':
                # Exactly one mandatory receipt upload already checked.
                continue
            need(key not in enrolled, 'Artifact input into reusable capsule is unsupported')
            options = step.get('with')
            need(isinstance(options, dict) and match(ARTIFACT_LABEL, options.get('name'))
                 and graph_literal(options.get('path')) and 'if' not in step,
                 'Unsupported graph artifact transfer')
            label = options['name']
            step_name = step.get('name')
            need(graph_literal(step_name) and sum(s.get('name') == step_name for s in node['steps']) == 1,
                 'Graph artifact transfer step requires unique name')
            if action == 'actions/upload-artifact':
                need(set(options) == {'name', 'path', 'if-no-files-found'} and options['if-no-files-found'] == 'error'
                     and label not in uploads and not label.startswith('devtool-source-reuse-'), 'Ambiguous graph artifact producer')
                uploads[label] = (key, step_name)
            else:
                need(set(options) == {'name', 'path'}, 'Cross-run or ambiguous graph artifact download')
                downloads.append((label, key, step_name))
    def ancestors(key):
        parents = set(nodes[key]['execution_needs']); todo = list(parents)
        while todo:
            for parent in nodes[todo.pop()]['execution_needs']:
                if parent not in parents:
                    parents.add(parent); todo.append(parent)
        return parents
    transfers = []
    for label, consumer, consumer_step in downloads:
        need(label in uploads, 'Missing graph artifact producer')
        producer, producer_step = uploads[label]
        need(producer in ancestors(consumer)
             and set(nodes[consumer]['events']) <= set(nodes[producer]['events']), 'Unordered or absent graph artifact producer')
        transfers.append({'artifact': label, 'producer': producer, 'producer_step': producer_step,
                          'consumer': consumer, 'consumer_step': consumer_step})
    graph = {'algorithm': GRAPH_ALGORITHM, 'workflow_path': main, 'workflow_blobs': workflow_blobs,
             'nodes': {key: {k: v for k, v in node.items() if k != 'steps'} for key, node in nodes.items()},
             'qualification_gates': enrolled, 'artifact_transfers': sorted(transfers, key=lambda t: (t['artifact'], t['consumer']))}
    if event is not None:
        graph['output_producers'] = output_producers
    return used, graph, nodes


def graph_workflow(root, base, head, raw, gates, branch, reusable_pins, *, dynamic=False):
    if not dynamic:
        used, graph, _ = _compile_graph(root, base, head, raw, gates, branch, reusable_pins)
    else:
        variants = {}; originals = {}; used = set()
        for event in GRAPH_EVENTS:
            pins, variants[event], originals[event] = _compile_graph(root, base, head, raw, gates, branch, reusable_pins, event=event)
            used.update(pins)
        graph = {**variants['push'], 'algorithm': DYNAMIC_GRAPH_ALGORITHM, 'event_graphs': variants}
        # One proof per gate still binds an identical isolated capsule on both
        # events. Event-dependent prerequisites may differ; capsule identity may not.
        for key, binding in graph['qualification_gates'].items():
            other = variants['pull_request']
            need(other['qualification_gates'].get(key) == binding, 'Dynamic graph gate identity differs between events')
            left, right = originals['push'][key], originals['pull_request'][key]
            need({k: v for k, v in left.items() if k not in ('events', 'execution_needs')} ==
                 {k: v for k, v in right.items() if k not in ('events', 'execution_needs')},
                 'Dynamic graph capsule differs between events')
            graph['nodes'] = {**graph['nodes'], key: {**graph['nodes'][key], 'events': sorted(GRAPH_EVENTS)}}
    for gate in gates:
        node_id = next(key for key, value in graph['qualification_gates'].items() if value['gate'] == gate['id'])
        gate['_workflow_graph'] = graph
        gate['_workflow_node'] = node_id
    return used


def partial_gate(gate):
    return 'reuse_mode' in gate


def validate_partial_policy(gates):
    """Reviewed qualification dependencies constrain satisfaction, not execution."""
    ids = {gate['id'] for gate in gates}
    pending = {}
    for gate in gates:
        deps = gate['qualification_needs']
        need(gate['reuse_mode'] in ('equivalent', 'fresh-only')
             and type(gate['allow_failed_original']) is bool
             and (gate['reuse_mode'] == 'equivalent' or not gate['allow_failed_original'])
             and isinstance(deps, list) and len(deps) <= 24
             and all(match(GATE, d) and d in ids and d != gate['id'] for d in deps)
             and len(set(deps)) == len(deps) and deps == sorted(deps), 'Invalid reviewed partial qualification gate')
        pending[gate['id']] = set(deps)
    complete = set()
    while pending:
        ready = {key for key, deps in pending.items() if deps <= complete}
        need(ready, 'Cyclic qualification dependencies')
        complete.update(ready)
        for key in ready:
            del pending[key]


def execution_closure(graph, node_id):
    closure = {node_id}
    todo = [node_id]
    while todo:
        for parent in graph['nodes'][todo.pop()]['execution_needs']:
            if parent not in closure:
                closure.add(parent)
                todo.append(parent)
    return closure


def partial_decisions(policy, results):
    """Report independently verified evidence separately from satisfaction.

    A missing prerequisite does not erase a valid isolated receipt, nor does
    that receipt alone discharge its dependent qualification obligation.
    No dispatch authority is conferred by this advisory reconciliation.
    """
    gates = {gate['id']: gate for gate in policy['gates']}
    evidence = {entry['gate']: entry for entry in results}
    pending = set(gates)
    outcomes = {}
    while pending:
        ready = sorted(gid for gid in pending if set(gates[gid]['qualification_needs']) <= outcomes.keys())
        need(ready, 'Cyclic partial qualification dependencies')
        for gid in ready:
            gate = gates[gid]
            state = evidence[gid]['state']
            decision = {'EXACT_COMMIT_QUALIFIED': 'FRESH_QUALIFIED',
                        'INPUT_EQUIVALENT_REUSED': 'REUSED_VERIFIED'}.get(state, 'FRESH_REQUIRED')
            blocked = [dep for dep in gate['qualification_needs'] if not outcomes[dep]['satisfied']]
            reason = {'REUSED_VERIFIED': 'VERIFIED_EQUIVALENT_INPUTS',
                      'FRESH_QUALIFIED': ('REVIEWED_FRESH_ONLY' if gate['reuse_mode'] == 'fresh-only' else 'CURRENT_CAPSULE_EXECUTED'),
                      'FRESH_REQUIRED': 'CURRENT_EVIDENCE_UNAVAILABLE_OR_INVALID'}[decision]
            outcomes[gid] = {'gate': gid, 'workflow_id': gate['workflow_id'], 'reuse_mode': gate['reuse_mode'],
                             'decision': decision, 'reason': reason, 'qualification_needs': gate['qualification_needs'],
                             'blocked_by': blocked, 'satisfied': decision != 'FRESH_REQUIRED' and not blocked}
            pending.remove(gid)
    ordered = [outcomes[g['id']] for g in policy['gates']]
    return {'schema': PARTIAL_DECISION_SCHEMA, 'gates': ordered,
            'fresh_required': [e['gate'] for e in ordered if e['decision'] == 'FRESH_REQUIRED'],
            'blocked_by_dependencies': [e['gate'] for e in ordered if e['blocked_by']],
            'qualified': all(e['satisfied'] for e in ordered)}


def graph_provider_job(jobs, gate, rid, attempt, event, *, workflow_conclusion="success"):
    graph = graph_for_event(gate['_workflow_graph'], event); roster = graph['nodes']
    need(isinstance(jobs, list) and len(jobs) == len(roster), 'Unreviewed graph provider job inventory')
    by_name = {}; ids = set()
    for job in jobs:
        need(isinstance(job, dict) and positive(job.get('id')) and job['id'] not in ids
             and job.get('run_id') == rid and job.get('run_attempt') == attempt
             and text(job.get('name')) and job['name'] not in by_name and job.get('status') == 'completed',
             'Invalid graph provider job binding')
        by_name[job['name']] = job; ids.add(job['id'])
    need(set(by_name) == {n['name'] for n in roster.values()}, 'Graph provider roster differs')
    partial = partial_gate(gate)
    failed_original = (partial and gate['reuse_mode'] == 'equivalent' and gate['allow_failed_original']
                       and event == 'pull_request' and workflow_conclusion == 'failure')
    need(workflow_conclusion == 'success' or failed_original, 'Unqualified graph workflow conclusion')
    conclusions = {key: by_name[node['name']].get('conclusion') for key, node in roster.items()}
    for key, node in roster.items():
        active = event in node['events'] and all(conclusions[parent] == 'success' for parent in node['execution_needs'])
        expected = ('success', 'failure') if active and failed_original else (('success',) if active else ('skipped',))
        # For the ordinary successful workflow, every statically active job
        # must succeed, regardless of an inconsistent provider dependency.
        if not failed_original:
            expected = ('success',) if event in node['events'] else ('skipped',)
        need(conclusions[key] in expected, 'Graph provider job conclusion differs')
    if failed_original:
        need('failure' in conclusions.values(), 'Failed workflow has no verified failed job')
    closure = execution_closure(graph, gate['_workflow_node']) if partial else set(roster)
    if partial:
        need(all(conclusions[node] == 'success' for node in closure), 'Partial gate execution dependency did not succeed')
    def success_step(node_id, name):
        steps = by_name[roster[node_id]['name']].get('steps')
        need(isinstance(steps, list) and 1 <= len(steps) <= 120 and all(isinstance(step, dict) for step in steps), 'Invalid graph step inventory')
        selected = [step for step in steps if step.get('name') == name]
        need(len(selected) == 1 and selected[0].get('status') == 'completed'
             and selected[0].get('conclusion') == 'success', 'Mandatory graph step did not succeed')
        return steps.index(selected[0])
    for node_id, step_name in graph.get('output_producers', {}).items():
        if conclusions[node_id] == 'success':
            success_step(node_id, step_name)
    for node_id, binding in graph['qualification_gates'].items():
        if node_id not in closure:
            continue
        need(success_step(node_id, binding['capsule_step']) < success_step(node_id, binding['upload_step']),
             'Graph proof upload precedes capsule')
    for transfer in graph['artifact_transfers']:
        # A successful workflow retains every mandatory transfer edge;
        # only a reviewed failed original is scoped to the selected closure.
        if (not failed_original or transfer['consumer'] in closure) and event in roster[transfer['consumer']]['events']:
            success_step(transfer['producer'], transfer['producer_step'])
            success_step(transfer['consumer'], transfer['consumer_step'])
    return by_name[roster[gate['_workflow_node']]['name']]


def load_policy(root, base, head, repository, repository_id, branch):
    """Only prior-base review can admit an opt-in; a candidate cannot enroll itself."""
    old = blob(root, base, POLICY)
    current = blob(root, head, POLICY)
    if old is None and current is None:
        return None
    need(old is not None and current == old, 'Source reuse policy requires separate base review', invalidation='POLICY_CHANGED')
    reviewed = validate_policy(root, base, head, repository, repository_id, branch, old)
    from .qualification_trust import reviewed_source
    trust = reviewed_source(root, base, head, repository_id)
    if trust.sha256 is not None:
        reviewed['_trust_denials'] = list(trust.denials)
        reviewed['_trust_policy_sha256'] = trust.sha256
    return reviewed


def validate_policy(root, base, head, repository, repository_id, branch, old, *, historical_pins=None):
    """Validate policy structure and pinned workflows, without granting admission.

    Only load_policy establishes prior-base authority for execution. Candidate
    migration checks may validate uncommitted bytes here without enrolling them.
    Historical reader pins are supplied only by the separate read-only policy
    evolution verifier; hosted execution and current qualification never use them.
    """
    need(isinstance(old, bytes) and 0 < len(old) <= 65536, 'Oversized source reuse policy')
    row = strict_json(old)
    need(isinstance(row, dict) and type(row.get('schema_version')) is int and row['schema_version'] in (1, 2, 3, 4)
         and set(row) == ({'schema_version', 'repository', 'repository_id', 'base_branch', 'gates'}
                          | ({'reusable_workflows'} if row['schema_version'] >= 2 else set()))
         and match(SLUG, repository) and row['repository'] == repository
         and positive(repository_id) and type(row['repository_id']) is int and row['repository_id'] == repository_id
         and match(BRANCH, branch) and '..' not in branch and row['base_branch'] == branch,
         'Unreviewed source reuse policy identity')
    gates = row['gates']
    need(isinstance(gates, list) and 1 <= len(gates) <= 25, 'Invalid source reuse gate inventory')
    graph_mode = row['schema_version'] >= 2
    partial_mode = row['schema_version'] >= 3
    reusable_pins = row.get('reusable_workflows', {})
    need(isinstance(reusable_pins, dict) and len(reusable_pins) <= 32
         and all(match(WORKFLOW, path) and match(HEX, sha) for path, sha in reusable_pins.items()), 'Invalid reusable workflow pins')
    seen = set(); workflows = {}; workflow_blobs = {}; groups = {}
    for gate in gates:
        need(isinstance(gate, dict), 'Invalid source reuse gate')
        fields = {'id', 'workflow_id', 'workflow_name', 'workflow_path', 'workflow_sha256', 'job', 'step', 'image', 'image_id', 'argv', 'scope', 'input_contract', 'producer_sha256'}
        if partial_mode:
            fields.update({'reuse_mode', 'allow_failed_original', 'qualification_needs'})
        if 'artifact_outputs' in gate:
            need(partial_mode and fingerprint_gate(gate), 'Artifact outputs require reviewed partial fingerprint policy')
            fields.add('artifact_outputs')
            reviewed_artifact_outputs(gate)
        if recursive_gate(gate):
            fields.add('submodules')
            reviewed_submodules(gate)
        if fingerprint_gate(gate):
            fields.add('build_inputs')
            reviewed_build_inputs(gate)
        need(set(gate) == fields
             and match(GATE, gate['id']) and positive(gate['workflow_id']) and text(gate['workflow_name'])
             and match(WORKFLOW, gate['workflow_path']) and match(HEX, gate['workflow_sha256'])
             and text(gate['job']) and text(gate['step']) and match(IMAGE, gate['image'])
             and isinstance(gate['image_id'], str) and re.fullmatch(r'sha256:[0-9a-f]{64}', gate['image_id'])
             and match(HEX, gate['producer_sha256'])
             and gate['producer_sha256'] == (producer_sha256() if historical_pins is None else historical_pins.get(gate['id']))
             and gate['scope'] == 'linux/amd64' and gate['input_contract'] in (LEGACY_CONTRACT, RECURSIVE_CONTRACT, FINGERPRINT_CONTRACT, NETWORK_CONTRACT)
             and isinstance(gate['argv'], list) and 1 <= len(gate['argv']) <= 64
             and all(isinstance(a, str) and 0 < len(a) <= 1024 and '\x00' not in a for a in gate['argv']),
             'Unsupported source reuse gate or execution contract')
        need(gate['id'] not in seen and (graph_mode or gate['workflow_id'] not in workflows), 'Duplicate source reuse gate or workflow')
        identity = (gate['workflow_name'], gate['workflow_path'], gate['workflow_sha256'])
        if graph_mode:
            need((gate['workflow_id'] not in workflows or workflows[gate['workflow_id']] == identity)
                 and all(wid == gate['workflow_id'] or (value[0] != identity[0] and value[1] != identity[1])
                         for wid, value in workflows.items()), 'Ambiguous graph workflow registration')
        need(not graph_mode or fingerprint_gate(gate), 'Graph gates require reviewed build inputs')
        need(not network_gate(gate) or partial_mode, 'Network dependency profile requires reviewed partial policy')
        seen.add(gate['id']); workflows[gate['workflow_id']] = identity
        for commit in (base, head):
            raw = blob(root, commit, gate['workflow_path'], limit=512 * 1024)
            need(raw is not None and digest(raw) == gate['workflow_sha256'], 'Reviewed source reuse workflow changed', invalidation='WORKFLOW_CHANGED')
        if graph_mode:
            groups.setdefault(gate['workflow_id'], (raw, []))[1].append(gate)
        else:
            validate_workflow(raw, gate, branch)
        workflow_blobs[gate['id']] = git_object_digest('blob', raw)
    if historical_pins is not None:
        need(set(historical_pins) == seen, 'Historical producer review does not cover the exact gate inventory')
    if partial_mode:
        validate_partial_policy(gates)
    if graph_mode:
        used = set()
        for raw, group in groups.values():
            used.update(graph_workflow(root, base, head, raw, group, branch, reusable_pins, dynamic=row['schema_version'] == 4))
        need(used == set(reusable_pins), 'Unused or missing reusable workflow pin')
    return {'sha256': digest(old), 'repository': repository, 'repository_id': repository_id,
            'base_branch': branch, 'gates': gates, 'policy_git_blob': git_object_digest('blob', old),
            'workflow_git_blobs': workflow_blobs}



def validate_workflow(raw, gate, branch):
    """A digest review is necessary; these additional restrictions are mandatory."""
    doc = _strict_workflow(raw)
    need(doc.get('name') == gate['workflow_name'] and not ('on' in doc and True in doc), 'Source reuse workflow name or trigger differs')
    triggers = doc.get('on', doc.get(True))
    need(triggers == {'push': {'branches': [branch]}, 'pull_request': {'branches': [branch]}}, 'Unreviewed source reuse trigger')
    need(doc.get('permissions') == {'contents': 'read', 'actions': 'read', 'pull-requests': 'read'}
         and not set(doc).intersection({'env', 'defaults'}), 'Source reuse workflow is not read only')
    jobs = doc.get('jobs')
    need(isinstance(jobs, dict) and len(jobs) == 1, 'Source reuse workflow must have one reviewed job')
    job = next(iter(jobs.values()))
    need(job.get('name') == gate['job'] and job.get('runs-on') == 'ubuntu-24.04'
         and not set(job).intersection({'uses', 'if', 'continue-on-error', 'strategy', 'container', 'services', 'environment', 'permissions', 'env', 'defaults'}), 'Unsupported source reuse job')
    validate_capsule_steps(job.get('steps'), gate)


def validate_capsule_steps(steps, gate, *, graph=False):
    need(isinstance(steps, list) and 1 <= len(steps) <= 30, 'Unreviewed source reuse workflow steps')
    selected = [step for step in steps if step.get('name') == gate['step']]
    proof_path = 'source-reuse-output/source-reuse.json' if artifact_gate(gate) else 'source-reuse.json'
    command = f'python3 -I -B -m devtool.source_reuse --gate {gate["id"]} --proof "$RUNNER_TEMP/{proof_path}"'
    need(len(selected) == 1 and selected[0].get('run', '').strip() == command
         and selected[0].get('env') == {'GH_TOKEN': '${{ github.token }}'}
         and not set(selected[0]).intersection({'if', 'working-directory'}), 'Source reuse capsule step is not mandatory or isolated')
    uploads = [step for step in steps if step.get('uses', '').startswith('actions/upload-artifact@')]
    expected_upload = {'name': f'devtool-source-reuse-{gate["id"]}-${{{{ github.run_id }}}}-${{{{ github.run_attempt }}}}',
                       'path': '${{ runner.temp }}/' + ('source-reuse-output/' if artifact_gate(gate) else 'source-reuse.json'), 'if-no-files-found': 'error'}
    need(len(uploads) == 1 and uploads[0].get('with') == expected_upload
         and 'if' not in uploads[0] and steps.index(uploads[0]) > steps.index(selected[0]),
         'Source reuse proof upload is not mandatory or bound to its run')
    for step in steps:
        need(isinstance(step, dict) and 'continue-on-error' not in step and ('uses' not in step or match(PINNED_ACTION, step['uses'])), 'Unpinned or nonmandatory source reuse step')
    if graph:
        need(set(selected[0]) == {'name', 'run', 'env'} and set(uploads[0]) == {'name', 'uses', 'with'}
             and graph_literal(gate['step']), 'Graph capsule and proof upload must be mandatory literal steps')
        name = uploads[0].get('name')
        need(graph_literal(name) and name != gate['step'] and sum(s.get('name') == name for s in steps) == 1,
             'Graph proof upload requires a unique explicit name')
        return name


def repository_matches(row, policy):
    return isinstance(row, dict) and row.get('full_name') == policy['repository'] and type(row.get('id')) is int and row['id'] == policy['repository_id']


def commit_identity(client, policy, commit):
    need(match(SHA, commit), 'Invalid hosted commit identity')
    row = client._get(f"/repos/{policy['repository']}/git/commits/{commit}")
    need(row.get('sha') == commit and match(SHA, (row.get('tree') or {}).get('sha')),
         'Hosted commit identity mismatch')
    parents = row.get('parents')
    need(isinstance(parents, list) and all(match(SHA, p.get('sha')) for p in parents), 'Missing hosted parent identity')
    return row['tree']['sha'], [p['sha'] for p in parents]


def artifact_name(gate, run, attempt):
    return f"devtool-source-reuse-{gate['id']}-{run}-{attempt}"


def artifact_gate(gate):
    return 'artifact_outputs' in gate


def reviewed_artifact_outputs(gate):
    """A prior-base reviewed, bounded flat roster; kind is not a release verdict."""
    rows = gate.get('artifact_outputs')
    need(isinstance(rows, list) and 1 <= len(rows) <= 32, 'Invalid reviewed artifact roster')
    names = set(); total = 0
    for row in rows:
        need(isinstance(row, dict) and set(row) == {'name', 'kind', 'max_bytes', 'executable'}
             and match(OUTPUT_NAME, row['name']) and row['name'].casefold() not in names
             and row['name'].casefold() != 'source-reuse.json' and not row['name'].endswith('.')
             and isinstance(row['kind'], str) and row['kind'] in OUTPUT_KINDS
             and positive(row['max_bytes']) and row['max_bytes'] <= MAX_OUTPUT_BYTES
             and type(row['executable']) is bool, 'Invalid reviewed artifact output')
        names.add(row['name'].casefold()); total += row['max_bytes']
    need(total <= MAX_OUTPUT_BYTES, 'Reviewed artifact output exceeds budget')
    return sorted(rows, key=lambda row: row['name'])


def read_output_archive(archive, gate, destination=None, *, has_proof=False):
    """Hash every payload byte, refusing extras, aliases, links and unsafe ZIPs.

    Destination, when supplied, is an empty private staging directory, not a
    consumer path. No extraction via ZipFile.extract or unreviewed mode bits.
    """
    roster = reviewed_artifact_outputs(gate)
    names = {row['name'] for row in roster} | ({'source-reuse.json'} if has_proof else set())
    infos = archive.infolist()
    need(len(infos) == len(names) and {i.filename for i in infos} == names, 'Artifact member inventory differs')
    for info in infos:
        need(info.orig_filename == info.filename and not info.is_dir()
             and stat.S_IFMT(info.external_attr >> 16) in (0, stat.S_IFREG)
             and not info.flag_bits & 1 and info.compress_type in (0, 8), 'Unsafe artifact ZIP member')
    if destination is not None:
        need(destination.is_dir() and not destination.is_symlink() and not any(destination.iterdir()), 'Unsafe artifact staging directory')
    manifest = []
    try:
        for row in roster:
            info = archive.getinfo(row['name'])
            need(0 < info.file_size <= row['max_bytes'], 'Artifact output size differs from reviewed budget')
            h = hashlib.sha256(); count = 0
            with archive.open(info) as stream:
                with (destination / row['name']).open('xb') if destination is not None else nullcontext() as target:
                    while chunk := stream.read(65536):
                        count += len(chunk)
                        need(count <= info.file_size, 'Artifact output expanded beyond declared size')
                        h.update(chunk)
                        if target is not None:
                            target.write(chunk)
                    if target is not None:
                        target.flush(); os.fsync(target.fileno())
                        os.fchmod(target.fileno(), 0o755 if row['executable'] else 0o644)
            need(count == info.file_size, 'Artifact output truncated')
            manifest.append({'name': row['name'], 'kind': row['kind'], 'size': count,
                             'sha256': h.hexdigest(), 'mode': '0755' if row['executable'] else '0644'})
    except BaseException:
        if destination is not None:
            for child in destination.iterdir():
                child.unlink()
        raise
    return {'algorithm': ARTIFACT_ALGORITHM, 'files': manifest}


def publish_output(staging, output, gate, record):
    """Publish only verified payloads, with proof last; never overwrite a run."""
    roster = reviewed_artifact_outputs(gate)
    manifest = record['artifact_outputs']
    need(manifest['algorithm'] == ARTIFACT_ALGORITHM and len(manifest['files']) == len(roster)
         and {p.name for p in staging.iterdir()} == {r['name'] for r in roster}, 'Staged artifact inventory differs')
    need(output.name == 'source-reuse.json' and output.parent.parent.is_dir()
         and output.parent.parent.resolve() == output.parent.parent, 'Unsafe artifact publication parent')
    output.parent.mkdir(mode=0o700)  # exclusive reservation; no overwrite
    try:
        for spec, row in zip(roster, manifest['files'], strict=True):
            source = staging / spec['name']; target = output.parent / spec['name']
            need(source.is_file() and not source.is_symlink() and row['name'] == spec['name']
                 and row['kind'] == spec['kind'] and row['mode'] == ('0755' if spec['executable'] else '0644')
                 and positive(row['size']) and row['size'] <= spec['max_bytes'], 'Staged artifact binding differs')
            h = hashlib.sha256(); count = 0
            with source.open('rb') as src, target.open('xb') as dest:
                while chunk := src.read(65536):
                    count += len(chunk); need(count <= row['size'], 'Staged artifact expanded')
                    h.update(chunk); dest.write(chunk)
                need(count == row['size'] and h.hexdigest() == row['sha256'], 'Staged artifact bytes changed')
                dest.flush(); os.fchmod(dest.fileno(), int(row['mode'], 8)); os.fsync(dest.fileno())
        # Independently verify the published files, rather than only the
        # bytes presented to the writer. The proof is the commit marker.
        for row in manifest['files']:
            target = output.parent / row['name']
            fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(stream.fileno())
                need(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                     and before.st_size == row['size'] and stat.S_IMODE(before.st_mode) == int(row['mode'], 8),
                     'Published artifact metadata differs')
                actual = hashlib.file_digest(stream, 'sha256').hexdigest()
                after = os.fstat(stream.fileno())
                need(actual == row['sha256'] and (before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                     (after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'Published artifact bytes differ')
        need({p.name for p in output.parent.iterdir()} == {r['name'] for r in roster}, 'Published artifact inventory differs')
        _durable_record(output, record)
    except BaseException:
        shutil.rmtree(output.parent)
        raise


def check_artifact_deadline(raw):
    """Expiry is checked against provider state and any advertised UTC deadline."""
    need(isinstance(raw, dict) and raw.get('expired') is False, 'Invalid or expired source reuse artifact',
         invalidation='EVIDENCE_EXPIRED' if isinstance(raw, dict) and raw.get('expired') is True else 'EVIDENCE_UNVERIFIABLE')
    expires = raw.get('expires_at')
    if expires is not None:
        try:
            deadline = datetime.fromisoformat(expires.replace('Z', '+00:00'))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ReuseInvalidation('EVIDENCE_UNVERIFIABLE', 'Invalid artifact expiration deadline') from exc
        need(deadline.tzinfo is not None, 'Artifact expiration timezone unavailable', invalidation='EVIDENCE_UNVERIFIABLE')
        need(deadline > datetime.now(timezone.utc), 'Artifact expiration deadline passed', invalidation='EVIDENCE_EXPIRED')


def proof_record(client, policy, gate, run, *, destination=None):
    slug = policy['repository']; rid = run['id']; attempt = run['run_attempt']
    name = artifact_name(gate, rid, attempt)
    items = [a for a in client.run_artifacts(slug, rid) if a.get('name') == name]
    need(len(items) == 1 and positive(items[0].get('id')), 'Missing or ambiguous source reuse artifact',
         invalidation='EVIDENCE_MISSING' if not items else 'EVIDENCE_AMBIGUOUS')
    raw = client.get_artifact(slug, items[0]['id'])
    check_artifact_deadline(raw)
    meta = _metadata(raw, slug, run, exact_id=items[0]['id'])
    limit = MAX_OUTPUT_BYTES + 1024 * 1024 if artifact_gate(gate) else 65536
    need(raw.get('expired') is False and meta['name'] == name and 0 < meta['size_in_bytes'] <= limit, 'Invalid source reuse artifact')
    expected = _digest(meta['digest'])
    with tempfile.TemporaryDirectory(prefix='devtool-source-proof-') as tmp:
        path = Path(tmp) / 'proof.zip'
        actual, size = _download_blob(client, client.artifact_download_location(slug, meta['id']), path)
        need(actual == expected and size == meta['size_in_bytes'], 'Source reuse artifact digest mismatch', invalidation='EVIDENCE_CORRUPT')
        with ZipFile(path) as archive:
            infos = archive.infolist()
            if artifact_gate(gate):
                proof = archive.getinfo('source-reuse.json')
                need(0 < proof.file_size <= 65536 and not proof.flag_bits & 1
                     and proof.compress_type in (0, 8), 'Invalid artifact proof size or encoding')
                manifest = read_output_archive(archive, gate, destination, has_proof=True)
                record = strict_json(archive.read(proof))
                need(record.get('artifact_outputs') == manifest, 'Artifact payload differs from proof', invalidation='EVIDENCE_CORRUPT')
            else:
                need(len(infos) == 1 and infos[0].filename == 'source-reuse.json' and 0 < infos[0].file_size <= 16384, 'Invalid source reuse artifact contents')
                check_zip(path)
                record = strict_json(archive.read(infos[0]))
    evidence = {'artifact_id': meta['id'], 'artifact_sha256': expected}
    final = client.get_artifact(slug, meta['id'])
    check_artifact_deadline(final)
    need(final == raw, 'Artifact metadata changed during verification', invalidation='EVIDENCE_CHANGED')
    need([a for a in client.run_artifacts(slug, rid) if a.get('name') == name] == items, 'Artifact inventory changed during verification', invalidation='EVIDENCE_CHANGED')
    if artifact_gate(gate):
        evidence['artifact_outputs'] = manifest
        evidence['artifact_expires_at'] = meta['expires_at']
    return record, evidence


def check_trust(policy, gate, *evidence):
    from .qualification_trust import guard
    # Reviewed inputs (including individual dependency pins and capsule digests)
    # plus exact native proof/locator. Never use a candidate-supplied verdict.
    guard(policy['repository_id'], policy.get('sha256'), policy.get('_trust_policy_sha256'), gate, *evidence, reviewed=policy.get('_trust_denials', ()))


def verify_run(client, policy, gate, rid, attempt, event, head, branch, *, destination=None):
    need(positive(rid) and positive(attempt), 'Invalid source reuse run identity')
    check_trust(policy, gate, head, {'run_id':rid, 'run_attempt':attempt})
    slug = policy['repository']; run = client.get_run(slug, rid)
    allow_failure = (partial_gate(gate) and gate['reuse_mode'] == 'equivalent'
                     and gate['allow_failed_original'] and event == 'pull_request')
    conclusions = ('success', 'failure') if allow_failure else ('success',)
    def valid(row):
        return (row.get('id') == rid and row.get('run_attempt') == attempt
                and row.get('workflow_id') == gate['workflow_id'] and row.get('name') == gate['workflow_name']
                and row.get('path') == gate['workflow_path'] and row.get('event') == event
                and row.get('head_sha') == head and row.get('head_branch') == branch
                and row.get('status') == 'completed' and row.get('conclusion') in conclusions
                and repository_matches(row.get('repository'), policy) and repository_matches(row.get('head_repository'), policy))
    need(valid(run), 'Unqualified source reuse run',
         invalidation='EXECUTION_NOT_SUCCESSFUL' if run.get('status') != 'completed' or run.get('conclusion') not in conclusions else 'IDENTITY_CHANGED')
    jobs = client.run_attempt_jobs(slug, rid, attempt)
    if graph_gate(gate):
        job = graph_provider_job(jobs, gate, rid, attempt, event, workflow_conclusion=run['conclusion'])
    else:
        need(isinstance(jobs, list) and len(jobs) == 1, 'Unreviewed source reuse job inventory')
        job = jobs[0]
    need(positive(job.get('id')) and job.get('run_id') == rid and job.get('run_attempt') == attempt
         and job.get('name') == gate['job'] and job.get('status') == 'completed' and job.get('conclusion') == 'success', 'Unqualified source reuse job',
         invalidation='EXECUTION_NOT_SUCCESSFUL' if job.get('status') != 'completed' or job.get('conclusion') != 'success' else 'IDENTITY_CHANGED')
    steps = job.get('steps')
    need(isinstance(steps, list) and 0 < len(steps) <= 120, 'Unqualified source reuse step inventory')
    selected = [s for s in steps if s.get('name') == gate['step']]
    need(len(selected) == 1 and selected[0].get('status') == 'completed' and selected[0].get('conclusion') == 'success', 'Source reuse capsule step did not succeed', invalidation='EXECUTION_NOT_SUCCESSFUL')
    if graph_gate(gate):
        upload_name = gate['_workflow_graph']['qualification_gates'][gate['_workflow_node']]['upload_step']
        uploaded = [s for s in steps if s.get('name') == upload_name]
        need(len(uploaded) == 1 and uploaded[0].get('status') == 'completed' and uploaded[0].get('conclusion') == 'success'
             and steps.index(uploaded[0]) > steps.index(selected[0]), 'Graph proof upload step did not succeed', invalidation='EXECUTION_NOT_SUCCESSFUL')
    record, artifact = (proof_record(client, policy, gate, run, destination=destination)
                        if artifact_gate(gate) else proof_record(client, policy, gate, run))
    final = client.get_run(slug, rid)
    need(valid(final) and final.get('conclusion') == run['conclusion'] and final.get('pull_requests') == run.get('pull_requests'), 'Source reuse run changed during readback', invalidation='EVIDENCE_CHANGED')
    need(client.run_attempt_jobs(slug, rid, attempt) == jobs, 'Source reuse job inventory changed during readback', invalidation='EVIDENCE_CHANGED')
    inventory = client.exact_workflow_runs(slug, gate['workflow_id'], head, branch, event=event)
    need(len(inventory) == 1 and valid(inventory[0]) and inventory[0].get('conclusion') == run['conclusion'],
         'Ambiguous or changed source reuse run inventory', invalidation='EVIDENCE_AMBIGUOUS')
    if graph_gate(gate):
        artifact.update(workflow_graph_sha256=graph_hash(gate['_workflow_graph']), workflow_node=gate['_workflow_node'],
                        workflow_job_inventory_sha256=graph_hash(sorted(jobs, key=lambda j: j['id'])))
    if partial_gate(gate):
        artifact['workflow_conclusion'] = run['conclusion']
    check_trust(policy, gate, record, artifact, graph_hash(record), {'run_id':rid, 'run_attempt':attempt})
    return run, record, {**artifact, 'run_id': rid, 'run_attempt': attempt, 'job_id': job['id']}


def record_binding(policy, gate, source, source_tree, image_id, run, attempt, event, recursive_digest=None, fingerprint=None):
    row = {'schema': SCHEMA, 'repository': policy['repository'], 'repository_id': policy['repository_id'],
            'policy_sha256': policy['sha256'], 'gate': gate['id'], 'workflow_id': gate['workflow_id'],
            'producer_sha256': gate['producer_sha256'],
            'workflow_sha256': gate['workflow_sha256'], 'source_sha': source, 'source_tree': source_tree,
            'image': gate['image'], 'image_id': image_id, 'scope': gate['scope'],
            'run_id': run, 'run_attempt': attempt, 'event': event}
    if recursive_gate(gate):
        need(match(HEX, recursive_digest), 'Missing recursive source identity')
        row.update(schema=RECURSIVE_SCHEMA, recursive_source_sha256=recursive_digest)
    else:
        need(recursive_digest is None, 'Unexpected recursive source identity')
    if fingerprint_gate(gate):
        need(match(HEX, fingerprint), 'Missing verified build input fingerprint')
        row.update(schema=FINGERPRINT_SCHEMA, build_input_sha256=fingerprint, fingerprint_algorithm=fingerprint_algorithm(gate))
    else:
        need(fingerprint is None, 'Unexpected build input fingerprint')
    if graph_gate(gate):
        row.update(schema=GRAPH_SCHEMA, workflow_graph_sha256=graph_hash(gate['_workflow_graph']), workflow_node=gate['_workflow_node'])
    if partial_gate(gate):
        row.update(schema=PARTIAL_SCHEMA, reuse_mode=gate['reuse_mode'],
                   qualification_needs=gate['qualification_needs'], allow_failed_original=gate['allow_failed_original'])
    if network_gate(gate):
        row.update(schema=NETWORK_SCHEMA, dependency_profile=dependency_binding(gate))
    if artifact_gate(gate):
        row.update(schema=ARTIFACT_SCHEMA, artifact_contract_sha256=graph_hash(reviewed_artifact_outputs(gate)))
    return row


def merge_binding(client, policy, pr_number, target, *, historical=False):
    slug = policy['repository']
    need(positive(pr_number), 'Invalid source reuse PR identity')
    pr = client._get(f'/repos/{slug}/pulls/{pr_number}')
    head = pr.get('head') or {}; base = pr.get('base') or {}
    need(pr.get('number') == pr_number and pr.get('state') == 'closed' and pr.get('merged') is True
         and pr.get('merge_commit_sha') == target and base.get('ref') == policy['base_branch']
         and repository_matches(head.get('repo'), policy) and repository_matches(base.get('repo'), policy)
         and match(SHA, head.get('sha')) and match(BRANCH, head.get('ref')),
         'Unqualified source reuse merge', invalidation='IDENTITY_CHANGED')
    identity, parents = commit_identity(client, policy, target)
    if not historical:
        need(client._get(f'/repos/{slug}/branches/{quote(policy["base_branch"], safe="")}')['commit']['sha'] == target, 'Source reuse target branch moved', invalidation='IDENTITY_CHANGED')
    # Merge-commit and synthetic-merge support only. Squash/rebase need fresh tests.
    need(len(parents) == 2 and parents[1] == head['sha'], 'Source reuse requires exact merge parents', invalidation='IDENTITY_CHANGED')
    return {'number': pr_number, 'base': parents[0], 'head': parents[1], 'head_branch': head['ref'], 'tree': identity, 'target': target}


def verify_original(client, policy, gate, merge, image_id, recursive_digest=None, *, root=None, fingerprint=None, destination=None):
    need(not partial_gate(gate) or gate['reuse_mode'] == 'equivalent', 'Reviewed gate requires fresh execution', invalidation='FRESH_ONLY')
    return _verify_original_evidence(client, policy, gate, merge, image_id, recursive_digest, root=root, fingerprint=fingerprint, destination=destination)


def _verify_original_evidence(client, policy, gate, merge, image_id, recursive_digest=None, *, root=None, fingerprint=None, destination=None, historical=False):
    """Evidence-only comparison; does not authorize reuse of a fresh-only gate.

    The adoption observer uses this read-only path after independently proving
    fresh target qualification. Execution must use verify_original above.
    """
    slug = policy['repository']; head = merge['head']; branch = merge['head_branch']
    rows = client.exact_workflow_runs(slug, gate['workflow_id'], head, branch, event='pull_request')
    need(len(rows) == 1 and rows[0].get('run_attempt') == 1, 'Original source reuse run missing, ambiguous or retried',
         invalidation='EVIDENCE_MISSING' if not rows else 'EVIDENCE_AMBIGUOUS' if len(rows) != 1 else 'IDENTITY_CHANGED')
    run, row, evidence = (verify_run(client, policy, gate, rows[0]['id'], 1, 'pull_request', head, branch, destination=destination)
                          if artifact_gate(gate) else verify_run(client, policy, gate, rows[0]['id'], 1, 'pull_request', head, branch))
    associations = run.get('pull_requests')
    need(isinstance(associations, list) and len(associations) == 1, 'Original source reuse PR association is ambiguous', invalidation='EVIDENCE_AMBIGUOUS')
    assoc = associations[0]
    need(assoc.get('number') == merge['number'] and (assoc.get('head') or {}).get('sha') == head
         and (assoc.get('base') or {}).get('sha') == merge['base'] and (assoc.get('base') or {}).get('ref') == policy['base_branch'], 'Original source reuse PR association differs', invalidation='IDENTITY_CHANGED')
    tested = row.get('source_sha'); identity, parents = commit_identity(client, policy, tested)
    need(parents == [merge['base'], head], 'Original tested checkout does not match merge parents', invalidation='IDENTITY_CHANGED')
    if fingerprint_gate(gate):
        need(root is not None and match(HEX, fingerprint), 'Missing target build input binding')
        recursive_digest, original_fingerprint = provider_build_inputs(root, client, policy, gate, tested, identity)
        need(original_fingerprint == fingerprint, 'Original gate build inputs differ', invalidation='INPUTS_CHANGED')
    else:
        need(identity == merge['tree'], 'Original tested checkout does not match merge tree', invalidation='INPUTS_CHANGED')
    expected = record_binding(policy, gate, tested, identity, image_id, run['id'], 1, 'pull_request', recursive_digest, fingerprint)
    expected.update(mode='executed', pr_number=merge['number'], pr_base=merge['base'], pr_head=head)
    history = None
    if not historical and row.get('mode') == 'reused':
        history = verify_history(root, client, policy, gate, merge['base'], tested, identity, image_id, fingerprint)
        need(history_review(root, client, policy, gate, merge['base'], merge['target'], merge['tree'])[0]
             == history['historical_review_sha256'], 'Historical merge review differs', invalidation='POLICY_CHANGED')
        expected.update(mode='reused', original=history)
        if artifact_gate(gate):
            need(history['artifact_outputs'] == evidence['artifact_outputs'], 'Historical PR payload differs', invalidation='EVIDENCE_CORRUPT')
    if artifact_gate(gate):
        expected['artifact_outputs'] = evidence['artifact_outputs']
    need(row == expected, 'Original source reuse proof differs from reviewed input binding', invalidation='EVIDENCE_CORRUPT')
    reread = merge_binding(client, policy, merge['number'], merge['target'], **({'historical': True} if historical else {}))
    need(reread == merge, 'Source reuse merge changed during readback', invalidation='IDENTITY_CHANGED')
    workflow_identity(client, policy, gate)
    result = {**evidence, 'tested_source_sha': tested, 'source_tree': identity, 'pr_number': merge['number']}
    if history is not None:
        result['historical_original'] = history
    if recursive_gate(gate):
        result['recursive_source_sha256'] = recursive_digest
    if fingerprint_gate(gate):
        need(provider_build_inputs(root, client, policy, gate, tested, identity) == (recursive_digest, fingerprint),
             'Original build input evidence changed during readback', invalidation='EVIDENCE_CHANGED')
        result.update(build_input_sha256=fingerprint, fingerprint_algorithm=fingerprint_algorithm(gate))
    if network_gate(gate):
        result['dependency_profile'] = dependency_binding(gate)
    check_trust(policy, gate, result, row, graph_hash(row))
    return result



def history_review(root, client, policy, gate, base, source, identity):
    """Independent prior-base admission; no receipt can select its own root."""
    need(root is not None and fingerprint_gate(gate)
         and (not partial_gate(gate) or gate['reuse_mode'] == 'equivalent'),
         'Historical reuse requires an equivalent fingerprint gate', invalidation='FRESH_ONLY')
    raw = blob(root, base, HISTORY_POLICY)
    need(raw is not None, 'Historical reuse has no prior-base review', invalidation='POLICY_CHANGED')
    base_tree, _ = commit_identity(client, policy, base)
    target_tree, target_parents = commit_identity(client, policy, source)
    expected = ('100644', 'blob', git_object_digest('blob', raw), len(raw))
    need(target_tree == identity and target_parents and target_parents[0] == base
         and provider_tree_inventory(client, policy['repository'], base_tree).get(HISTORY_POLICY) == expected
         and provider_tree_inventory(client, policy['repository'], target_tree).get(HISTORY_POLICY) == expected,
         'Historical reuse has no unchanged authenticated prior-base review', invalidation='POLICY_CHANGED')
    review = strict_json(raw)
    need(isinstance(review, dict) and set(review) == {'schema', 'repository', 'repository_id', 'base_branch', 'policy_sha256', 'roots'}
         and review['schema'] == HISTORY_SCHEMA and review['repository'] == policy['repository']
         and type(review['repository_id']) is int and review['repository_id'] == policy['repository_id']
         and review['base_branch'] == policy['base_branch'] and review['policy_sha256'] == policy['sha256'],
         'Historical review identity differs', invalidation='POLICY_CHANGED')
    roots = review['roots']
    eligible = {g['id'] for g in policy['gates'] if fingerprint_gate(g)
                and (not partial_gate(g) or g['reuse_mode'] == 'equivalent')}
    need(isinstance(roots, dict) and 0 < len(roots) <= 25 and set(roots) <= eligible,
         'Invalid historical gate roster', invalidation='POLICY_CHANGED')
    for locator in roots.values():
        need(isinstance(locator, dict) and match(SHA, locator.get('commit'))
             and (set(locator) == {'commit', 'event'} and locator['event'] == 'push'
                  or set(locator) == {'commit', 'event', 'pr_number'} and locator['event'] == 'pull_request'
                  and positive(locator['pr_number'])), 'Invalid historical execution root', invalidation='POLICY_CHANGED')
    need(gate['id'] in roots, 'Historical gate is not reviewed', invalidation='FRESH_ONLY')
    return digest(raw), roots[gate['id']]


def history_lineage(root, client, policy, base, anchor):
    """Bind a bounded first-parent walk to local Git objects and provider reads."""
    seen = []
    current = base
    for _ in range(MAX_HISTORY_DEPTH):
        identity, parents = commit_identity(client, policy, current)
        raw = git_bytes(root, 'cat-file', 'commit', current, offline=True)
        headers = raw.split(b'\n\n', 1)[0].splitlines()
        local_parents = [line[7:].decode('ascii') for line in headers if line.startswith(b'parent ')]
        need(git_object_digest('commit', raw) == current and headers[0] == b'tree ' + identity.encode('ascii')
             and parents == local_parents and current not in {r[0] for r in seen},
             'Historical ancestry differs', invalidation='IDENTITY_CHANGED')
        seen.append((current, identity, parents))
        if current == anchor:
            return seen
        need(bool(parents), 'Historical execution is not on reviewed ancestry', invalidation='IDENTITY_CHANGED')
        current = parents[0]
    raise ReuseInvalidation('IDENTITY_CHANGED', 'Historical execution exceeds reviewed ancestry bound')


def history_intervening_runs(root, client, policy, gate, lineage, fingerprint, *, include_anchor=False):
    """Do not cross an applicable failed, ambiguous or unproven push execution."""
    observations = []
    slug = policy['repository']; branch = policy['base_branch']
    for commit, identity, parents in (lineage if include_anchor else lineage[:-1]):
        if not parents:
            raise ReuseInvalidation('IDENTITY_CHANGED', 'Historical ancestry has no prior base')
        prior = load_policy(root, parents[0], commit, slug, policy['repository_id'], branch)
        need(prior is not None and prior['sha256'] == policy['sha256'],
             'Historical policy transition needs separate review', invalidation='POLICY_CHANGED')
        prior_gate = next(g for g in prior['gates'] if g['id'] == gate['id'])
        inputs = provider_build_inputs(root, client, prior, prior_gate, commit, identity)
        if inputs[1] != fingerprint:
            continue
        rows = client.exact_workflow_runs(slug, gate['workflow_id'], commit, branch, event='push')
        need(len(rows) == 1 and rows[0].get('run_attempt') == 1 and rows[0].get('status') == 'completed'
             and rows[0].get('conclusion') == 'success', 'Applicable historical push is not uniquely successful',
             invalidation='EXECUTION_NOT_SUCCESSFUL')
        run, record, evidence = verify_run(client, prior, prior_gate, rows[0]['id'], 1, 'push', commit, branch)
        expected = record_binding(prior, prior_gate, commit, identity, prior_gate['image_id'], run['id'], 1, 'push', *inputs)
        if artifact_gate(prior_gate):
            expected['artifact_outputs'] = evidence['artifact_outputs']
        expected['mode'] = record.get('mode')
        if expected['mode'] == 'reused':
            need(isinstance(record.get('original'), dict) and record['original'], 'Historical push origin missing', invalidation='EVIDENCE_CORRUPT')
            expected['original'] = record['original']
        need(expected['mode'] in ('executed', 'reused') and record == expected,
             'Historical push identity differs', invalidation='EVIDENCE_CORRUPT')
        check_trust(policy, gate, record, evidence)
        observations.append({'tested_source_sha': commit, 'event': 'push', 'run_id': run['id'],
                             'run_attempt': 1, 'job_id': evidence['job_id'], 'artifact_id': evidence['artifact_id'],
                             'artifact_sha256': evidence['artifact_sha256'], 'native_proof_sha256': graph_hash(record)})
    return observations



def history_current_run(client, policy, gate, run_id, event, head, branch, *, pr_fields):
    """A retry or a competing execution must never be replaced by history."""
    rows = client.exact_workflow_runs(policy['repository'], gate['workflow_id'], head, branch, event=event)
    need(len(rows) == 1, 'Historical target run is missing or ambiguous', invalidation='EVIDENCE_AMBIGUOUS')
    row = rows[0]
    need(row.get('id') == run_id and row.get('run_attempt') == 1 and row.get('event') == event
         and row.get('workflow_id') == gate['workflow_id'] and row.get('path') == gate['workflow_path']
         and row.get('name') == gate['workflow_name'] and row.get('head_sha') == head and row.get('head_branch') == branch
         and repository_matches(row.get('repository'), policy) and repository_matches(row.get('head_repository'), policy)
         and row.get('status') in ('queued', 'in_progress', 'completed')
         and (row.get('conclusion') is None if row['status'] != 'completed' else row.get('conclusion') == 'success'),
         'Historical target run is not the current first attempt', invalidation='EXECUTION_NOT_SUCCESSFUL')
    if event == 'pull_request':
        associations = row.get('pull_requests')
        need(isinstance(associations, list) and len(associations) == 1, 'Historical target PR is ambiguous', invalidation='EVIDENCE_AMBIGUOUS')
        assoc = associations[0]
        need(assoc.get('number') == pr_fields['pr_number'] and (assoc.get('head') or {}).get('sha') == pr_fields['pr_head']
             and (assoc.get('base') or {}).get('sha') == pr_fields['pr_base']
             and (assoc.get('base') or {}).get('ref') == policy['base_branch'], 'Historical target PR differs', invalidation='IDENTITY_CHANGED')

def verify_history(root, client, policy, gate, base, source, identity, image_id, fingerprint, *, destination=None):
    """Verify an immutable, directly executed historical root; never trust reuse chains.

    The caller supplies only current source context. Origin identity is selected
    exclusively by the reviewed base policy, independently checked against Git,
    provider objects, exact run/attempt/job, and retained artifact bytes.
    """
    review_digest, locator = history_review(root, client, policy, gate, base, source, identity)
    need(image_id == gate['image_id'] and match(HEX, fingerprint), 'Missing historical target input binding', invalidation='INPUTS_CHANGED')
    need(provider_build_inputs(root, client, policy, gate, source, identity)[1] == fingerprint,
         'Historical target inputs differ', invalidation='INPUTS_CHANGED')
    anchor = locator['commit']
    lineage = history_lineage(root, client, policy, base, anchor)
    _, anchor_tree, parents = lineage[-1]
    need(bool(parents), 'Historical execution root has no reviewed base', invalidation='IDENTITY_CHANGED')
    prior = load_policy(root, parents[0], anchor, policy['repository'], policy['repository_id'], policy['base_branch'])
    need(prior is not None and prior['sha256'] == policy['sha256'],
         'Historical origin policy differs', invalidation='POLICY_CHANGED')
    prior_gate = next(g for g in prior['gates'] if g['id'] == gate['id'])
    inputs = provider_build_inputs(root, client, prior, prior_gate, anchor, anchor_tree)
    need(inputs[1] == fingerprint, 'Historical origin inputs differ', invalidation='INPUTS_CHANGED')
    intervening = history_intervening_runs(root, client, policy, gate, lineage, fingerprint, include_anchor=locator['event'] == 'pull_request')
    if locator['event'] == 'pull_request':
        merge = merge_binding(client, prior, locator['pr_number'], anchor, historical=True)
        need(merge['base'] == parents[0] and merge['tree'] == anchor_tree and parents == [merge['base'], merge['head']],
             'Historical merge differs from lineage', invalidation='IDENTITY_CHANGED')
        evidence = _verify_original_evidence(client, prior, prior_gate, merge, image_id, inputs[0], root=root,
                                             fingerprint=fingerprint, destination=destination, historical=True)
    else:
        slug = policy['repository']; branch = policy['base_branch']
        rows = client.exact_workflow_runs(slug, gate['workflow_id'], anchor, branch, event='push')
        need(len(rows) == 1 and rows[0].get('run_attempt') == 1, 'Historical root run missing, ambiguous or retried',
             invalidation='EVIDENCE_AMBIGUOUS')
        run, row, evidence = verify_run(client, prior, prior_gate, rows[0]['id'], 1, 'push', anchor, branch,
                                        **({'destination': destination} if artifact_gate(gate) else {}))
        expected = record_binding(prior, prior_gate, anchor, anchor_tree, image_id, run['id'], 1, 'push', *inputs)
        expected['mode'] = 'executed'
        if artifact_gate(gate):
            expected['artifact_outputs'] = evidence['artifact_outputs']
        need(row == expected, 'Historical root is not directly executed evidence', invalidation='EVIDENCE_CORRUPT')
        evidence.update(tested_source_sha=anchor, source_tree=anchor_tree, recursive_source_sha256=inputs[0],
                        build_input_sha256=inputs[1], fingerprint_algorithm=fingerprint_algorithm(gate))
        if network_gate(gate):
            evidence['dependency_profile'] = dependency_binding(gate)
    need(history_review(root, client, policy, gate, base, source, identity) == (review_digest, locator)
         and history_lineage(root, client, policy, base, anchor) == lineage
         and history_intervening_runs(root, client, policy, gate, lineage, fingerprint, include_anchor=locator['event'] == 'pull_request') == intervening
         and provider_build_inputs(root, client, policy, gate, source, identity)[1] == fingerprint,
         'Historical evidence changed during readback', invalidation='EVIDENCE_CHANGED')
    workflow_identity(client, policy, gate)
    result = {**evidence, 'historical_review_sha256': review_digest, 'historical_commit': anchor,
              'historical_event': locator['event'], 'historical_lineage_sha256': graph_hash(lineage),
              'intervening_evidence_sha256': graph_hash(intervening), 'intervening_evidence': intervening}
    check_trust(prior, prior_gate, result, intervening)
    check_trust(policy, gate, result, intervening, source, identity)
    return result

def workflow_identity(client, policy, gate):
    row = client.workflow(policy['repository'], str(gate['workflow_id']))
    need(row.get('id') == gate['workflow_id'] and row.get('state') == 'active'
         and row.get('name') == gate['workflow_name'] and row.get('path') == gate['workflow_path'], 'Reviewed source reuse workflow is not active', invalidation='WORKFLOW_CHANGED')


def observe(root, client, binding, merge_proof, push_policy, evidence, *, _materialization=None):
    """Reauthenticate opt-in receipts; no policy changes the exact push roster."""
    try:
        policy = load_policy(root, binding['base_sha'], binding['head_sha'], binding['repository'], merge_proof['repository_id'], binding['base'])
        if policy is None:
            return None
        if all(not recursive_gate(g) for g in policy['gates']):
            source_entries(root, binding['head_sha'])
        required = push_policy['required'] if push_policy else {}
        need(all(required.get(g['workflow_name']) == g['workflow_id'] for g in policy['gates']), 'Source reuse policy is outside exact push roster', invalidation='POLICY_CHANGED')
        rows = {row['workflow_id']: row for row in evidence['runs']}
        if any(graph_gate(g) for g in policy['gates']):
            need(len(rows) == len(evidence['runs']), 'Ambiguous graph exact push inventory', invalidation='EVIDENCE_AMBIGUOUS')
        results = []
        selected_record = selected_gate = None
        for gate in policy['gates']:
            entry = {'gate': gate['id'], 'workflow_id': gate['workflow_id'], 'state': 'FRESH_VALIDATION_REQUIRED'}
            try:
                workflow_identity(client, policy, gate)
                live = rows.get(gate['workflow_id'])
                need(live is not None, 'Exact push evidence missing', invalidation='TARGET_EVIDENCE_MISSING')
                target = merge_proof['merge_commit']
                merge = merge_binding(client, policy, binding['number'], target)
                need(merge['base'] == binding['base_sha'] and merge['head'] == binding['head_sha'] and merge['tree'] == binding['source_tree'], 'Native merge binding differs', invalidation='IDENTITY_CHANGED')
                selected = _materialization is not None and gate['id'] == _materialization['gate_id']
                if selected:
                    need(artifact_gate(gate), 'Gate has no reviewed artifact outputs')
                run, row, artifact = verify_run(client, policy, gate, live['run_id'], live['attempt'], 'push', target, binding['base'],
                                                **({'destination': _materialization['staging']} if selected else {}))
                image_id = row.get('image_id')
                need(image_id == gate['image_id'], 'Resolved capsule image identity differs from review', invalidation='INPUTS_CHANGED')
                recursive_digest = fingerprint = None
                if fingerprint_gate(gate):
                    recursive_digest, fingerprint = provider_build_inputs(root, client, policy, gate, target, merge['tree'])
                elif recursive_gate(gate):
                    recursive_digest = provider_recursive_digest(root, client, policy, gate, merge['tree'])
                else:
                    source_entries(root, binding['head_sha'])
                expected = record_binding(policy, gate, target, merge['tree'], image_id, run['id'], run['run_attempt'], 'push', recursive_digest, fingerprint)
                if artifact_gate(gate):
                    expected['artifact_outputs'] = artifact['artifact_outputs']
                if row.get('mode') == 'executed':
                    need(row == {**expected, 'mode': 'executed'}, 'Fresh source proof differs', invalidation='EVIDENCE_CORRUPT')
                    entry.update(state='EXACT_COMMIT_QUALIFIED', **artifact)
                else:
                    need(run['run_attempt'] == 1, 'Retried push must execute fresh', invalidation='FRESH_RETRY')
                    original = verify_original(client, policy, gate, merge, image_id, recursive_digest, root=root, fingerprint=fingerprint)
                    if artifact_gate(gate):
                        need(original['artifact_outputs'] == artifact['artifact_outputs'], 'Reused artifact payload differs from original', invalidation='EVIDENCE_CORRUPT')
                    need(row == {**expected, 'mode': 'reused', 'original': original}, 'Reused source proof differs', invalidation='EVIDENCE_CORRUPT')
                    entry.update(state='INPUT_EQUIVALENT_REUSED' if fingerprint_gate(gate) else 'TREE_EQUIVALENT_REUSED', original=original, **artifact)
                workflow_identity(client, policy, gate)
                need(merge_binding(client, policy, binding['number'], target) == merge, 'Native merge readback changed', invalidation='IDENTITY_CHANGED')
                if fingerprint_gate(gate):
                    need(provider_build_inputs(root, client, policy, gate, target, merge['tree']) == (recursive_digest, fingerprint),
                         'Build input readback changed', invalidation='EVIDENCE_CHANGED')
                    entry.update(build_input_sha256=fingerprint, fingerprint_algorithm=fingerprint_algorithm(gate))
                elif recursive_gate(gate):
                    need(provider_recursive_digest(root, client, policy, gate, merge['tree']) == recursive_digest, 'Recursive source readback changed', invalidation='EVIDENCE_CHANGED')
                if network_gate(gate):
                    entry['dependency_profile'] = dependency_binding(gate)
                if recursive_gate(gate):
                    entry['recursive_source_sha256'] = recursive_digest
                check_trust(policy, gate, row, entry, expected, graph_hash(row))
                if selected:
                    selected_record, selected_gate = row, gate
            except ERRORS as exc:
                invalidate(entry, invalidation_reason(exc))
            results.append(entry)
        # All receipts of one workflow must describe one consistent exact
        # attempt and roster. Do not silently compose conflicting observations.
        graph_results = {}
        for entry in results:
            if 'workflow_job_inventory_sha256' in entry:
                graph_results.setdefault(entry['workflow_id'], []).append(entry)
        for group in graph_results.values():
            push = {(e['run_id'], e['run_attempt'], e['workflow_job_inventory_sha256']) for e in group}
            original = {(e['original']['run_id'], e['original']['run_attempt'], e['original']['workflow_job_inventory_sha256'])
                        for e in group if 'original' in e}
            if len(push) != 1 or len(original) > 1:
                for entry in group:
                    invalidate(entry, 'EVIDENCE_CHANGED')
        # Revocation may arrive while another gate is being verified. Recheck
        # every surviving gate before projecting the aggregate or publishing.
        for gate, entry in zip(policy['gates'], results, strict=True):
            if entry['state'] != 'FRESH_VALIDATION_REQUIRED':
                try:
                    check_trust(policy, gate, entry, binding['head_sha'], merge_proof['merge_commit'])
                except ERRORS as exc:
                    invalidate(entry, invalidation_reason(exc))
        result = {'policy_sha256': policy['sha256'], 'source_sha': binding['head_sha'],
                  'source_tree': binding['source_tree'], 'target_sha': merge_proof['merge_commit'], 'gates': results,
                  'qualified': all(r['state'] != 'FRESH_VALIDATION_REQUIRED' for r in results)}
        if all(partial_gate(gate) for gate in policy['gates']):
            result['partial_qualification'] = partial_decisions(policy, results)
            result['qualified'] = result['partial_qualification']['qualified']
        result['invalidation'] = invalidation_plan(policy, results)
        if result['qualified']:
            from .qualification_trust import guard
            guard(policy['repository_id'], graph_hash(result), reviewed=policy.get('_trust_denials', ()))
        if _materialization is not None:
            satisfaction = next((r for r in result.get('partial_qualification', {}).get('gates', [])
                                 if r['gate'] == _materialization['gate_id']), None)
            if selected_record is not None and selected_gate is not None and satisfaction is not None and satisfaction['satisfied']:
                _materialization.update(record=selected_record, gate=selected_gate)
            # Retain the read-only failure projection for the consumer. Never
            # publish staged bytes without the selected obligation's satisfaction.
        return result
    except ERRORS as exc:
        return {'policy_sha256': None, 'gates': [], 'qualified': False, 'reason': 'source-reuse-policy-not-reviewed',
                'invalidation': {'schema': INVALIDATION_SCHEMA, 'decision': 'REFUSED',
                                 'reason': invalidation_reason(exc), 'dispatch_authorized': False,
                                 'next_action': 'REVIEW_POLICY_OR_EVIDENCE'}}


def materialize_verified_artifacts(root, client, binding, merge_proof, push_policy, evidence, gate_id, destination):
    """Read-only native consumer interface over exact postmerge evidence.

    Reconcile the selected gate and its qualification prerequisites before
    publishing a fresh local directory. No signing or release approval is
    conferred, and no saved verdict or caller-supplied manifest is trusted.
    """
    destination = Path(destination)
    need(match(GATE, gate_id) and destination.is_absolute() and destination.parent.resolve() == destination.parent
         and destination.parent.is_dir() and not destination.exists() and not destination.is_symlink()
         and not destination.is_relative_to(root.resolve()), 'Unsafe native artifact destination')
    with tempfile.TemporaryDirectory(prefix='devtool-materialize-artifacts-') as tmp:
        staging = Path(tmp) / 'payload'; staging.mkdir(mode=0o700)
        selected = {'gate_id': gate_id, 'staging': staging}
        observation = observe(root, client, binding, merge_proof, push_policy, evidence, _materialization=selected)
        if observation is None or 'record' not in selected or 'gate' not in selected:
            plan = (observation or {}).get('invalidation') or {}
            action = next((row for row in plan.get('gates', []) if row['gate'] == gate_id), {})
            reason = action.get('reason') or ('PREREQUISITE_FAILED' if action.get('blocked_by_root') else plan.get('reason'))
            raise ReuseInvalidation(reason if reason in INVALIDATION_REASONS else 'EVIDENCE_UNVERIFIABLE',
                                    'Native artifact qualification could not be verified')
        output = destination / 'source-reuse.json'
        publish_output(staging, output, selected['gate'], selected['record'])
        return {'gate': gate_id, 'destination': str(destination), 'qualification': observation,
                'artifact_outputs': selected['record']['artifact_outputs'], 'release_qualified': False}


def recursive_git(root, *args):
    return git_bytes(root, *args, offline=True)


def recursive_gate(gate):
    return gate.get('input_contract') in (RECURSIVE_CONTRACT, FINGERPRINT_CONTRACT, NETWORK_CONTRACT)


def fingerprint_gate(gate):
    return gate.get('input_contract') in (FINGERPRINT_CONTRACT, NETWORK_CONTRACT)


def network_gate(gate):
    return gate.get('input_contract') == NETWORK_CONTRACT


def fingerprint_algorithm(gate):
    return NETWORK_ALGORITHM if network_gate(gate) else FINGERPRINT_ALGORITHM


def source_path(value):
    need(isinstance(value, str) and 0 < len(value.encode('utf-8')) <= 1024
         and not any(ord(c) < 32 or ord(c) == 127 for c in value) and '\\' not in value,
         'Unsafe recursive source path')
    parts = value.split('/')
    need(all(part and part not in ('.', '..') and part.casefold() != '.git' for part in parts),
         'Unsafe recursive source path')
    return value


def reviewed_submodules(gate):
    rows = gate.get('submodules')
    need(isinstance(rows, list) and len(rows) <= MAX_SUBMODULES, 'Invalid reviewed submodule roster')
    result = {}
    for row in rows:
        need(isinstance(row, dict) and set(row) == {'path', 'repository', 'repository_id'}
             and match(SLUG, row['repository']) and positive(row['repository_id'])
             and len(row['repository']) <= 160, 'Invalid reviewed submodule repository')
        path = source_path(row['path'])
        need(path not in result, 'Duplicate reviewed submodule path')
        result[path] = row
    return result


def reviewed_build_inputs(gate):
    """Prior-base reviewed inputs for isolated offline execution.

    The network profile admits only independently hash-verified staged files.
    No ambient environment, live build network, Git history, host tools,
    secret values or mutable host mounts are admitted.
    """
    row = gate.get('build_inputs')
    fields = {'source_paths', 'file_roles', 'environment', 'git_metadata', 'toolchain_probes'}
    if network_gate(gate):
        fields.add('dependency_profile')
    need(isinstance(row, dict) and set(row) == fields,
         'Invalid reviewed build input contract')
    paths = row['source_paths']
    need(isinstance(paths, list) and 1 <= len(paths) <= 256, 'Invalid build source selection')
    if paths != ['*']:
        for path in paths:
            source_path(path)
            need('*' not in path and '?' not in path and '[' not in path, 'Build source selection must be literal')
        need(len(set(paths)) == len(paths) and not any(a != b and b.startswith(a + '/') for a in paths for b in paths),
             'Overlapping build source selection')
    roles = row['file_roles']
    need(isinstance(roles, dict) and len(roles) <= 256, 'Invalid build input file roster')
    for path, role in roles.items():
        source_path(path)
        need(isinstance(role, str) and role in INPUT_ROLES and selected_path(path, paths), 'Unreviewed build input file role or selection')
    environment = row['environment']
    need(isinstance(environment, dict) and len(environment) <= 64, 'Invalid build environment roster')
    for name, value in environment.items():
        # Only reviewed build variables, not loader/credential/runtime control
        # variables or implicit pass-through from the host.
        need(isinstance(name, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}', name)
             and name not in CAPSULE_ENV and not name.startswith(('GIT_', 'GITHUB_', 'GH_', 'RUNNER_', 'DOCKER_', 'LD_', 'DYLD_', 'DEVTOOL_'))
             and not re.search(r'TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE|API_KEY|ACCESS_KEY|AUTH|SIGNING|KEYSTORE|COOKIE|PROXY', name)
             and name not in {'PATH', 'BASH_ENV', 'ENV', 'SHELLOPTS', 'SHELL', 'PYTHONPATH', 'PYTHONHOME', 'NODE_OPTIONS', 'JAVA_TOOL_OPTIONS', 'JDK_JAVA_OPTIONS'}
             and isinstance(value, str) and len(value.encode('utf-8')) <= 4096
             and all(32 <= ord(c) < 127 for c in value) and '${' not in value and '$(' not in value,
             'Unsafe or ambient build environment input')
    need(row['git_metadata'] in ('none', 'commit'), 'Unsupported Git metadata input contract')
    probes = row['toolchain_probes']
    need(isinstance(probes, list) and 1 <= len(probes) <= 32, 'Missing or excessive toolchain probes')
    names = set()
    for probe in probes:
        need(isinstance(probe, dict) and set(probe) == {'name', 'argv', 'stdout_sha256'}
             and match(GATE, probe['name']) and probe['name'] not in names and match(HEX, probe['stdout_sha256'])
             and isinstance(probe['argv'], list) and 1 <= len(probe['argv']) <= 32
             and all(isinstance(a, str) and 0 < len(a) <= 1024 and '\x00' not in a for a in probe['argv']),
             'Invalid reviewed toolchain probe')
        names.add(probe['name'])
    if network_gate(gate):
        need('dependency-lock' in roles.values(), 'Network dependency profile requires reviewed lock input')
        reviewed_dependency_profile(row['dependency_profile'], names)
    return row


def dependency_url(value, hosts):
    """Review exact credential-free HTTPS URLs; no redirects or ambient proxy."""
    need(isinstance(value, str) and len(value) <= 2300 and value.isascii()
         and not any(ord(c) <= 32 or ord(c) == 127 for c in value), 'Invalid dependency URL')
    url = urlsplit(value)
    need(url.scheme == 'https' and url.netloc in hosts and not url.query and not url.fragment
         and match(DEPENDENCY_PATH, url.path) and all(p not in ('', '.', '..') for p in url.path[1:].split('/'))
         and value == f'https://{url.netloc}{url.path}', 'Unreviewed dependency URL or origin')
    return url


def reviewed_dependency_profile(row, probes):
    need(isinstance(row, dict) and set(row) == {'profile', 'hosts', 'files', 'scratch_bytes'}, 'Invalid reviewed dependency profile')
    need(positive(row['scratch_bytes']) and MIN_SCRATCH_BYTES <= row['scratch_bytes'] <= MAX_SCRATCH_BYTES,
         'Invalid reviewed scratch budget')
    profile = row['profile']
    need(isinstance(profile, str) and profile in PROFILE_PROBES and PROFILE_PROBES[profile] <= probes,
         'Unreviewed build profile or missing toolchain probes')
    hosts = row['hosts']
    need(isinstance(hosts, list) and 1 <= len(hosts) <= 32
         and all(match(DEPENDENCY_HOST, h) for h in hosts) and hosts == sorted(set(hosts)),
         'Invalid reviewed dependency origins')
    dependencies = row['files']
    need(isinstance(dependencies, list) and 1 <= len(dependencies) <= MAX_DEPENDENCIES,
         'Missing or excessive reviewed dependencies')
    seen = set(); used = set(); total = 0
    for item in dependencies:
        need(isinstance(item, dict) and set(item) == {'name', 'url', 'sha256', 'size'}
             and match(DEPENDENCY_FILENAME, item['name']) and item['name'] not in seen
             and match(HEX, item['sha256']) and positive(item['size']) and item['size'] <= MAX_DEPENDENCY_BYTES,
             'Invalid reviewed dependency pin')
        seen.add(item['name']); used.add(dependency_url(item['url'], hosts).netloc)
        total += item['size']
    need(used == set(hosts) and total <= MAX_DEPENDENCY_TOTAL
         and [d['name'] for d in dependencies] == sorted(seen), 'Unbound origins, dependency order or size budget')
    return row


def dependency_binding(gate):
    """The provider can independently recompute the exact staged input roster.

    This is not a download receipt on its own. Only a successful reviewed
    producer execution can attest that every payload was verified and mounted.
    A reused receipt inherits that verified execution, not mutable URL contents.
    """
    row = reviewed_build_inputs(gate)['dependency_profile']
    return {'algorithm': DEPENDENCY_ALGORITHM, 'profile': row['profile'],
            'manifest_sha256': graph_hash(row), 'count': len(row['files']),
            'bytes': sum(d['size'] for d in row['files']),
            'retrieval': 'direct-https-public-ip-no-redirect-sha256-size',
            'execution_network': 'none', 'mount': '/deps:readonly', 'file_mode': '0444',
            'scratch_bytes': row['scratch_bytes'],
            'probe_scope': 'image-and-projected-source-without-dependencies'}


def resolve_dependency_addresses(host, timeout):
    # DNS resolution can block in libc even with a Python signal handler.
    # Run only the fixed resolver in a bounded subprocess with no shell.
    argv = [sys.executable, '-I', '-B', '-c',
            'import json,socket,sys; print(json.dumps(socket.getaddrinfo(sys.argv[1],443,type=socket.SOCK_STREAM)))', host]
    rows = json.loads(bounded_probe(argv, timeout))
    need(isinstance(rows, list) and 0 < len(rows) <= 64, 'Dependency resolver returned invalid inventory')
    return rows


def public_dependency_addresses(host, timeout=15):
    addresses = []
    for family, kind, proto, _, address in resolve_dependency_addresses(host, timeout):
        need(family in (socket.AF_INET, socket.AF_INET6) and kind == socket.SOCK_STREAM
             and proto == socket.IPPROTO_TCP and isinstance(address, (list, tuple))
             and len(address) == (2 if family == socket.AF_INET else 4) and address[1] == 443
             and (family == socket.AF_INET or address[2:] in ([0, 0], (0, 0))),
             'Invalid dependency resolver address')
        address = tuple(address)
        ip = ipaddress.ip_address(address[0])
        need(ip.is_global and not ip.is_multicast and not ip.is_reserved and not ip.is_loopback
             and not ip.is_link_local and not ip.is_unspecified and not getattr(ip, 'ipv4_mapped', None)
             and not (ip.version == 6 and any(ip in ipaddress.ip_network(network)
                                              for network in ('64:ff9b::/96', '64:ff9b:1::/48', '2002::/16', '2001::/32'))),
             'Dependency origin resolves to a nonpublic address')
        need(ip.version == (4 if family == socket.AF_INET else 6), 'Dependency resolver address family differs')
        if (family, kind, proto, address) not in addresses:
            addresses.append((family, kind, proto, address))
    need(0 < len(addresses) <= 32, 'Dependency origin address inventory unavailable')
    return addresses


def open_dependency_connection(host, deadline):
    """Pin the TCP connection to a checked DNS result and TLS to the exact host.

    No proxy, redirect, .netrc, credential callback, user CA or second DNS
    resolution is used. An unreachable address may fall through to another
    checked address; TLS validation failures are terminal.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    paths = ssl.get_default_verify_paths()
    cafile = paths.openssl_cafile if paths.openssl_cafile and Path(paths.openssl_cafile).is_file() else None
    capath = paths.openssl_capath if paths.openssl_capath and Path(paths.openssl_capath).is_dir() else None
    need(cafile is not None or capath is not None, 'System TLS trust store unavailable')
    context.load_verify_locations(cafile=cafile, capath=capath)
    for family, kind, proto, address in public_dependency_addresses(host, min(15, deadline - time.monotonic())):
        remaining = deadline - time.monotonic()
        need(remaining > 0, 'Dependency connection deadline exceeded')
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(min(15, remaining))
            sock.connect(address)
        except OSError:
            sock.close()
            continue
        except BaseException:
            sock.close()
            raise
        secure = None
        try:
            secure = context.wrap_socket(sock, server_hostname=host)
            conn = http.client.HTTPSConnection(host, context=context, timeout=min(15, remaining))
            conn.sock = secure
            return conn
        except BaseException:
            (secure if secure is not None else sock).close()
            raise
    raise GitHubActionsError('Reviewed dependency origin unavailable')


@contextmanager
def dependency_deadline(seconds):
    """Hard wall deadline for the isolated hosted producer's blocking I/O.

    Never borrow a pre-existing timer or silently disable this bound. The
    supported Linux producer is a dedicated main-thread process. Restore the
    previous handler even when a timeout or transport exception occurs.
    """
    need(seconds > 0 and threading.current_thread() is threading.main_thread()
         and hasattr(signal, 'setitimer') and signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0),
         'Dependency deadline unavailable or already owned')
    def expired(_signum, _frame):
        raise GitHubActionsError('Dependency staging deadline exceeded')
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def retrieve_dependency(item, hosts, destination, deadline):
    url = dependency_url(item['url'], hosts)
    deadline = min(deadline, time.monotonic() + DEPENDENCY_TIMEOUT)
    with dependency_deadline(deadline - time.monotonic()):
        conn = open_dependency_connection(url.netloc, deadline)
        try:
            conn.request('GET', url.path, headers={'Accept-Encoding': 'identity', 'Connection': 'close', 'User-Agent': 'devtool-reviewed-inputs/1'})
            with conn.getresponse() as response:
                encodings = response.headers.get_all('Content-Encoding', [])
                lengths = response.headers.get_all('Content-Length', [])
                transfers = response.headers.get_all('Transfer-Encoding', [])
                need(response.status == 200 and encodings in ([], ['identity'])
                     and transfers in ([], ['chunked']) and not (lengths and transfers),
                     'Dependency response refused: non-success, redirect or ambiguous encoding')
                need(not lengths or (len(lengths) == 1 and lengths[0].isascii() and lengths[0].isdecimal()
                                     and int(lengths[0]) == item['size']), 'Dependency response length differs from review')
                remaining = item['size']; sha = hashlib.sha256()
                with destination.open('xb') as output:
                    while remaining:
                        need(time.monotonic() < deadline, 'Dependency download deadline exceeded')
                        data = response.read1(min(65536, remaining))
                        need(data and len(data) <= remaining, 'Truncated or excessive dependency payload')
                        output.write(data); sha.update(data); remaining -= len(data)
                    need(time.monotonic() < deadline and not response.read1(1) and sha.hexdigest() == item['sha256'],
                         'Dependency content digest or size differs from review')
                destination.chmod(0o444)
        finally:
            conn.close()


def stage_dependencies(gate, destination):
    """Fresh private all-or-nothing staging; no archive extraction or execution."""
    profile = reviewed_build_inputs(gate)['dependency_profile']
    destination.mkdir(mode=0o755)
    deadline = time.monotonic() + STAGING_TIMEOUT
    try:
        for item in profile['files']:
            retrieve_dependency(item, profile['hosts'], destination / item['name'], deadline)
        with dependency_deadline(deadline - time.monotonic()):
            # Independently read back exact bytes and reject unexpected entries.
            need({p.name for p in destination.iterdir()} == {d['name'] for d in profile['files']},
                 'Unexpected staged dependency inventory')
            for item in profile['files']:
                path = destination / item['name']; info = path.lstat()
                need(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o444
                     and info.st_size == item['size'] and info.st_nlink == 1,
                     'Staged dependency identity differs')
                with path.open('rb') as stream:
                    sha = hashlib.sha256()
                    for block in iter(lambda: stream.read(65536), b''):
                        sha.update(block)
                need(sha.hexdigest() == item['sha256'], 'Staged dependency readback digest differs')
            destination.chmod(0o555)
    except BaseException:
        # Private directory owned by this invocation; do not reuse partial bytes.
        destination.chmod(0o700)
        shutil.rmtree(destination)
        raise


def selected_path(path, paths):
    return paths == ['*'] or any(path == selected or path.startswith(selected + '/') for selected in paths)


def build_environment(gate, commit, identity):
    row = reviewed_build_inputs(gate)
    result = {**CAPSULE_ENV, **row['environment']}
    if network_gate(gate):
        result['DEVTOOL_DEPENDENCIES'] = '/deps'
    if row['git_metadata'] == 'commit':
        need(match(SHA, commit) and match(SHA, identity), 'Missing exact Git metadata input')
        result.update(DEVTOOL_SOURCE_COMMIT=commit, DEVTOOL_SOURCE_TREE=identity)
    return result


def build_input_fingerprint(policy, gate, commit, identity, entries, recursive_digest, *, modules=()):
    """Canonical identity of the *actual* read-only capsule input projection.

    The complete recursive inventory is independently verified before this
    function is used. A selected tree or Gitlink binds all its descendants.
    Explicit file roles additionally identify reviewed lock/config/generated/
    patch/vendor inputs. The image digest binds every installed tool and
    baked-in dependency; measured probe outputs must match the reviewed pins.
    """
    row = reviewed_build_inputs(gate)
    need(match(SHA, commit) and match(SHA, identity) and match(HEX, recursive_digest), 'Missing verified build source identity')
    need(recursive_manifest_digest(policy['repository'], policy['repository_id'], identity, modules) == recursive_digest,
         'Build input recursive manifest differs')
    for name, expected in ((POLICY, policy['policy_git_blob']), (gate['workflow_path'], policy['workflow_git_blobs'][gate['id']])):
        need(name in entries and entries[name][:3] == ('100644', 'blob', expected), 'Build input policy or workflow object differs')
    if graph_gate(gate):
        for path, expected in gate['_workflow_graph']['workflow_blobs'].items():
            need(path in entries and entries[path][:3] == ('100644', 'blob', expected), 'Reviewed graph workflow object differs')
    paths = row['source_paths']
    if paths == ['*']:
        source = {'recursive_source_sha256': recursive_digest}
    else:
        need(all(path in entries for path in paths), 'Missing selected build source input')
        # Bind only selected objects. Each admitted root tree or Gitlink is a
        # complete object identity, not a path name or declared version.
        source = {'objects': [{'path': path, 'mode': entries[path][0], 'kind': entries[path][1], 'object': entries[path][2]}
                              for path in sorted(paths)],
                  'submodules': sorted((module for module in modules
                                        if selected_path(module['path'], paths)
                                        or any(path.startswith(module['path'] + '/') for path in paths)),
                                       key=lambda module: module['path'])}
    role_files = []
    for path, role in sorted(row['file_roles'].items()):
        need(path in entries and entries[path][0] in ('100644', '100755'), 'Missing regular reviewed build input file')
        role_files.append({'path': path, 'role': role, 'mode': entries[path][0], 'object': entries[path][2]})
    manifest = {'algorithm': fingerprint_algorithm(gate), 'repository': policy['repository'], 'repository_id': policy['repository_id'],
                'gate': gate['id'], 'gate_policy': gate, 'source': source, 'file_inputs': role_files,
                'environment': build_environment(gate, commit, identity), 'execution': {
                    'network': 'none', 'mount': '/src:readonly', 'root': 'readonly', 'user': '65534:65534',
                    'tmpfs': '/tmp:rw,nosuid,nodev,mode=1777', 'capabilities': 'none', 'security': 'no-new-privileges',
                    'platform': gate['scope'], 'image': gate['image'], 'image_id': gate['image_id'],
                    'argv': gate['argv'], 'workdir': '/src', 'toolchain_probes': row['toolchain_probes']}}
    if artifact_gate(gate):
        manifest['execution']['artifact_output'] = {'algorithm': ARTIFACT_ALGORITHM, 'transport': 'bounded-zip-stdout', 'files': reviewed_artifact_outputs(gate)}
    if network_gate(gate):
        manifest['execution']['dependencies'] = dependency_binding(gate)
        manifest['execution']['tmpfs'] += ',size=' + str(row['dependency_profile']['scratch_bytes'])
    fingerprint = digest(json.dumps(manifest, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode('ascii'))
    check_trust(policy, gate, manifest, fingerprint, commit, identity)
    return fingerprint


def provider_build_inputs(root, client, policy, gate, commit, identity):
    """Recompute both source and gate fingerprints from authenticated objects."""
    need(commit_identity(client, policy, commit)[0] == identity, 'Build input commit/tree binding differs')
    entries, modules = provider_recursive_inventory(root, client, policy, gate, identity)
    recursive_digest = recursive_manifest_digest(policy['repository'], policy['repository_id'], identity, modules)
    fingerprint = build_input_fingerprint(policy, gate, commit, identity, entries, recursive_digest, modules=modules)
    return recursive_digest, fingerprint


def verified_build_inputs(root, client, policy, gate, commit, identity):
    """Local execution and native provider verification must describe the same inputs."""
    entries = {}
    local_identity, modules = recursive_checkout(root, commit, gate, parent_repository=policy['repository'], inventory=entries)
    need(local_identity == identity, 'Local build input tree differs')
    recursive_digest = recursive_manifest_digest(policy['repository'], policy['repository_id'], identity, modules)
    fingerprint = build_input_fingerprint(policy, gate, commit, identity, entries, recursive_digest, modules=modules)
    need(provider_build_inputs(root, client, policy, gate, commit, identity) == (recursive_digest, fingerprint),
         'Provider and local build input fingerprints differ')
    return recursive_digest, fingerprint


def project_snapshot(destination, gate):
    """Remove excluded source from the actual mount, not just its fingerprint."""
    paths = reviewed_build_inputs(gate)['source_paths']
    if paths == ['*']:
        return
    def keep(name):
        return selected_path(name, paths) or any(path.startswith(name + '/') for path in paths)
    for folder, dirs, filenames in os.walk(destination, topdown=True, followlinks=False):
        parent = Path(folder)
        for name in dirs[:]:
            path = parent / name
            rel = path.relative_to(destination).as_posix()
            if not keep(rel):
                if path.is_symlink():
                    path.unlink()
                else:
                    shutil.rmtree(path)
                dirs.remove(name)
        for name in filenames:
            path = parent / name
            if not keep(path.relative_to(destination).as_posix()):
                path.unlink()
    fileset = set()
    directories = {''}
    links = {}
    for folder, dirs, filenames in os.walk(destination, topdown=False, followlinks=False):
        parent = Path(folder)
        for name in dirs + filenames:
            path = parent / name
            rel = path.relative_to(destination).as_posix()
            if path.is_symlink():
                links[rel] = os.readlink(path)
                fileset.add(rel)
            elif path.is_dir():
                directories.add(rel)
            else:
                fileset.add(rel)
        os.utime(parent, (0, 0))
    need(all(path in fileset or path in directories for path in paths), 'Selected build input absent from snapshot')
    validate_source_links(fileset, directories, links)


def github_slug(url, parent=None):
    """Resolve canonical GitHub HTTPS/SSH and Git-relative repository identities."""
    need(isinstance(url, str), 'Invalid submodule URL')
    prefix = 'https://github.com/'
    if url.startswith(prefix):
        value = url[len(prefix):]
    elif url.startswith('git@github.com:'):
        value = url[len('git@github.com:'):]
    elif url.startswith('ssh://git@github.com/'):
        value = url[len('ssh://git@github.com/'):]
    elif parent is not None and url.startswith(('../', './')):
        need(match(SLUG, parent) and re.fullmatch(r'(?:\.\.?/)+[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', url),
             'Unsafe relative submodule URL')
        value = posixpath.normpath(parent + '.git/' + url)
    else:
        raise GitHubActionsError('Unsupported submodule repository URL')
    value = value.removesuffix('.git')
    need(match(SLUG, value) and all(p not in ('.', '..') for p in value.split('/')),
         'Invalid submodule repository URL')
    return value.casefold()


def git_object_digest(kind, data):
    return hashlib.sha1(f'{kind} {len(data)}\0'.encode() + data).hexdigest()


def checked_blob(root, identity, size):
    need(match(SHA, identity) and type(size) is int and 0 <= size <= MAX_BYTES, 'Invalid recursive blob identity')
    data = recursive_git(root, 'cat-file', 'blob', identity)
    need(len(data) == size and git_object_digest('blob', data) == identity, 'Recursive blob content changed')
    return data


def verify_tree_inventory(identity, entries):
    """Reconstruct every Git tree from its complete flattened entry roster."""
    need(match(SHA, identity) and len(entries) <= MAX_ENTRIES * 2, 'Invalid recursive tree inventory')
    directories = {'': []}
    for name, (mode, kind, sha, _) in entries.items():
        source_path(name)
        need(match(SHA, sha) and (mode, kind) in {
            ('040000', 'tree'), ('100644', 'blob'), ('100755', 'blob'),
            ('120000', 'blob'), ('160000', 'commit')}, 'Unsupported recursive tree entry')
        if kind == 'tree':
            directories[name] = []
    for name, (mode, kind, sha, _) in entries.items():
        parent, _, leaf = name.rpartition('/')
        need(parent in directories, 'Incomplete recursive tree hierarchy')
        directories[parent].append((leaf.encode('utf-8'), mode, kind, sha))
    for name, children in directories.items():
        # Git sorts directory entries as though their names have a trailing slash.
        children.sort(key=lambda r: r[0] + (b'/' if r[2] == 'tree' else b''))
        data = b''.join(mode.lstrip('0').encode() + b' ' + leaf + b'\0' + bytes.fromhex(sha)
                        for leaf, mode, _, sha in children)
        expected = identity if not name else entries[name][2]
        need(git_object_digest('tree', data) == expected, 'Recursive tree object identity differs')


def local_tree_inventory(root, commit):
    need(match(SHA, commit), 'Invalid recursive commit')
    raw_commit = recursive_git(root, 'cat-file', 'commit', commit)
    need(git_object_digest('commit', raw_commit) == commit, 'Recursive commit object differs')
    identity = recursive_git(root, 'rev-parse', '--verify', commit + '^{tree}').decode('ascii').strip()
    need(match(SHA, identity) and raw_commit.startswith(b'tree ' + identity.encode() + b'\n'), 'Recursive commit tree differs')
    entries = {}
    raw = recursive_git(root, 'ls-tree', '-r', '-t', '-l', '-z', commit)
    for row in raw.split(b'\0'):
        if not row:
            continue
        info, filename = row.split(b'\t', 1)
        mode, kind, sha, size = info.decode('ascii').split()
        name = source_path(filename.decode('utf-8'))
        need(name not in entries and len(entries) < MAX_ENTRIES * 2, 'Duplicate or excessive recursive source entries')
        entries[name] = (mode, kind, sha, int(size) if kind == 'blob' else None)
    verify_tree_inventory(identity, entries)
    return identity, entries


def provider_tree_inventory(client, repository, identity):
    need(match(SHA, identity), 'Invalid provider tree identity')
    data = client._get(f'/repos/{repository}/git/trees/{identity}?recursive=1')
    need(data.get('sha') == identity and data.get('truncated') is False and isinstance(data.get('tree'), list)
         and len(data['tree']) <= MAX_ENTRIES * 2, 'Incomplete provider recursive tree')
    entries = {}
    for row in data['tree']:
        name = source_path(row['path'])
        need(name not in entries, 'Duplicate provider tree entry')
        entries[name] = (row['mode'], row['type'], row['sha'], row.get('size'))
    verify_tree_inventory(identity, entries)
    return entries


def module_urls(root, entries, read_blob, parent_repository):
    """Parse committed .gitmodules as Git config, not mutable checkout config."""
    links = {name: sha for name, (mode, kind, sha, _) in entries.items() if mode == '160000'}
    row = entries.get('.gitmodules')
    if row is None:
        need(not links, 'Gitlinks require committed .gitmodules')
        return {}
    mode, kind, identity, size = row
    need(mode == '100644' and kind == 'blob' and type(size) is int and 0 <= size <= 65536,
         'Unsafe committed .gitmodules')
    raw = read_blob(identity, size)
    need(len(raw) == size and git_object_digest('blob', raw) == identity, 'Committed .gitmodules identity differs')
    with tempfile.TemporaryDirectory(prefix='devtool-gitmodules-') as tmp:
        path = Path(tmp) / 'modules'
        path.write_bytes(raw)
        config = recursive_git(root, 'config', '--no-includes', '--file', str(path), '--null', '--list')
    sections = {}
    for item in config.split(b'\0'):
        if not item:
            continue
        key, value = item.decode('utf-8').split('\n', 1)
        need(key.startswith('submodule.') and '.' in key[len('submodule.'):], 'Unsupported .gitmodules entry')
        name, field = key[len('submodule.'):].rsplit('.', 1)
        need(name and field in ('path', 'url', 'branch', 'ignore', 'shallow', 'fetchrecursesubmodules', 'update'),
             'Unsupported .gitmodules option')
        section = sections.setdefault(name, {})
        need(field not in section and (field != 'update' or value == 'checkout'), 'Ambiguous or unsafe .gitmodules option')
        section[field] = value
    result = {}
    for section in sections.values():
        path = source_path(section.get('path'))
        need(path in links and path not in result and 'url' in section, 'Gitlink and .gitmodules roster differ')
        result[path] = github_slug(section['url'], parent_repository)
    need(set(result) == set(links), 'Gitlink and .gitmodules roster differ')
    return result


def reviewed_link(roster, full_path, slug, seen):
    need(full_path in roster and full_path not in seen and roster[full_path]['repository'].casefold() == slug,
         'Unreviewed recursive submodule repository or path')
    seen.add(full_path)
    return roster[full_path]


def recursive_manifest_digest(repository, repository_id, root_tree, modules):
    manifest = {'schema': 'devtool.recursive-source.v1', 'repository': repository,
                'repository_id': repository_id, 'tree': root_tree,
                'submodules': sorted(modules, key=lambda row: row['path'])}
    return digest(json.dumps(manifest, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii'))


def provider_recursive_inventory(root, client, policy, gate, root_tree):
    """Read authenticated Git objects without requiring a native submodule checkout."""
    roster = reviewed_submodules(gate)
    need(repository_matches(client._get('/repos/' + policy['repository']), policy), 'Recursive root repository identity differs')
    seen = set()
    modules = []
    inventory = {}
    file_count = 0
    entry_count = 0

    def visit(repository, identity, prefix, depth, ancestors):
        nonlocal file_count, entry_count
        need(depth <= MAX_DEPTH, 'Recursive submodule depth exceeds budget')
        entries = provider_tree_inventory(client, repository, identity)
        for path, entry in entries.items():
            full = source_path(prefix + path)
            need(full not in inventory, 'Duplicate recursive provider input path')
            inventory[full] = entry
        file_count += sum(row[1] != 'tree' for row in entries.values())
        entry_count += len(entries)
        need(file_count <= MAX_ENTRIES and entry_count <= MAX_ENTRIES * 2, 'Recursive source exceeds inventory budget')

        def read_blob(sha, size):
            row = client._get(f'/repos/{repository}/git/blobs/{sha}')
            need(row.get('sha') == sha and row.get('encoding') == 'base64' and row.get('size') == size
                 and isinstance(row.get('content'), str) and len(row['content']) <= 100000,
                 'Invalid provider .gitmodules blob')
            return base64.b64decode(row['content'].replace('\n', ''), validate=True)

        for path, slug in sorted(module_urls(root, entries, read_blob, repository).items()):
            full = prefix + path
            review = reviewed_link(roster, full, slug, seen)
            need(repository_matches(client._get('/repos/' + review['repository']), review), 'Submodule provider repository identity differs')
            commit = entries[path][2]
            child_tree, _ = commit_identity(client, review, commit)
            key = (review['repository_id'], commit)
            need(key not in ancestors, 'Recursive submodule cycle')
            modules.append({**review, 'commit': commit, 'tree': child_tree})
            visit(review['repository'], child_tree, full + '/', depth + 1, ancestors | {key})

    visit(policy['repository'], root_tree, '', 0, set())
    need(seen == set(roster), 'Reviewed submodule roster is incomplete or stale')
    return inventory, modules


def provider_recursive_digest(root, client, policy, gate, root_tree):
    _, modules = provider_recursive_inventory(root, client, policy, gate, root_tree)
    return recursive_manifest_digest(policy['repository'], policy['repository_id'], root_tree, modules)


def safe_checkout_path(root, name):
    parts = source_path(name).split('/')
    current = root
    for part in parts[:-1]:
        current = current / part
        need(stat.S_ISDIR(current.lstat().st_mode), 'Unsafe recursive checkout directory')
    return current / parts[-1]


def verify_module_index(root, entries):
    expected = {name: (mode, sha) for name, (mode, kind, sha, _) in entries.items() if kind != 'tree'}
    actual = {}
    for raw in recursive_git(root, 'ls-files', '--stage', '-z').split(b'\0'):
        if not raw:
            continue
        info, filename = raw.split(b'\t', 1)
        mode, sha, stage = info.decode('ascii').split()
        path = source_path(filename.decode('utf-8'))
        need(stage == '0' and path not in actual, 'Dirty or conflicted recursive index')
        actual[path] = (mode, sha)
    need(actual == expected, 'Dirty recursive submodule index')
    need(not recursive_git(root, 'ls-files', '--others', '-z'), 'Untracked or ignored recursive submodule input')


def read_checkout_file(path, size):
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_size == size, 'Missing or modified recursive checkout file')
    def signature(row):
        return (row.st_dev, row.st_ino, row.st_mode, row.st_size, row.st_mtime_ns, row.st_ctime_ns)
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        start = os.fstat(stream.fileno())
        need(stat.S_ISREG(start.st_mode) and signature(start) == signature(info), 'Recursive checkout file changed')
        content = stream.read(size + 1)
        end = os.fstat(stream.fileno())
    need(signature(start) == signature(end) == signature(path.lstat()) and len(content) == size,
         'Recursive checkout file changed during read')
    return content


def lfs_payload(data, path, budget):
    if not data.startswith(b'version https://git-lfs.github.com/spec/'):
        return None
    pointer = re.fullmatch(rb'version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize (0|[1-9][0-9]{0,11})\n', data)
    need(pointer is not None, 'Unsupported Git LFS pointer')
    size = int(pointer[2])
    need(size <= budget, 'Git LFS payload exceeds source budget')
    content = read_checkout_file(path, size)
    need(len(content) == size and digest(content) == pointer[1].decode('ascii'), 'Git LFS payload digest differs')
    return content


def validate_source_links(files, directories, links):
    """Admit in-tree relative symlinks; refuse traversal via another symlink."""
    for name, target in links.items():
        need(target and not target.startswith('/') and '\\' not in target
             and not any(ord(c) < 32 or ord(c) == 127 for c in target), 'Unsafe capsule symlink target')
        stack = name.split('/')[:-1]
        for component in target.split('/'):
            need('/'.join(stack) not in links, 'Capsule symlink traverses another symlink')
            if component in ('', '.'):
                continue
            if component == '..':
                need(stack, 'Capsule symlink escapes source root')
                stack.pop()
            else:
                need(component.casefold() != '.git', 'Capsule symlink refers to Git metadata')
                stack.append(component)
        target_path = '/'.join(stack)
        need(target_path not in links and (target_path in files or target_path in directories),
             'Capsule symlink target is not a verified source entry')


def recursive_checkout(root, commit, gate, *, parent_repository, destination=None, inventory=None):
    """Verify each checked-out submodule and export pinned object/LFS bytes only.

    No fetch, checkout, filter, archive attribute or submodule command is run.
    The caller compares this local inventory to independent provider evidence.
    """
    roster = reviewed_submodules(gate)
    need(match(SLUG, parent_repository), 'Missing recursive root repository identity')
    seen = set()
    modules = []
    exported = set()
    directories = {''}
    links = {}
    total = 0
    file_count = 0
    entry_count = 0
    if destination is not None:
        need(destination.is_dir() and not destination.is_symlink() and not any(destination.iterdir()),
             'Recursive capsule destination must be empty')

    def visit(repo, sha, repository, prefix, depth, ancestors):
        nonlocal total, file_count, entry_count
        need(depth <= MAX_DEPTH, 'Recursive submodule depth exceeds budget')
        if depth:
            metadata = (repo / '.git').lstat()
            need(stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode), 'Unsafe recursive Git metadata')
            need(Path(recursive_git(repo, 'rev-parse', '--show-toplevel').decode('utf-8').strip()).resolve() == repo.resolve()
                 and recursive_git(repo, 'rev-parse', 'HEAD').decode('ascii').strip() == sha, 'Missing or modified recursive submodule checkout')
        identity, entries = local_tree_inventory(repo, sha)
        if inventory is not None:
            for path, entry in entries.items():
                full = source_path(prefix + path)
                need(full not in inventory, 'Duplicate recursive local input path')
                inventory[full] = entry
        file_count += sum(row[1] != 'tree' for row in entries.values())
        entry_count += len(entries)
        need(file_count <= MAX_ENTRIES and entry_count <= MAX_ENTRIES * 2, 'Recursive source exceeds inventory budget')
        if depth:
            origin = recursive_git(repo, 'config', '--local', '--no-includes', '--null', '--get-all', 'remote.origin.url')
            values = origin.decode('utf-8').split('\0')
            need(len(values) == 2 and values[1] == '' and github_slug(values[0]) == repository.casefold(),
                 'Recursive submodule origin differs')
            effective = recursive_git(repo, 'remote', 'get-url', '--all', 'origin').decode('utf-8').splitlines()
            need(len(effective) == 1 and github_slug(effective[0]) == repository.casefold(), 'Effective recursive submodule origin differs')
            verify_module_index(repo, entries)
        urls = module_urls(repo, entries, lambda oid, size: checked_blob(repo, oid, size), repository)
        for name, (mode, kind, oid, size) in sorted(entries.items()):
            full = prefix + name
            source_path(full)
            if kind == 'tree':
                directories.add(full)
                continue
            if kind == 'commit':
                review = reviewed_link(roster, full, urls[name], seen)
                child = safe_checkout_path(repo, name)
                need(stat.S_ISDIR(child.lstat().st_mode) and (child / '.git').exists(), 'Missing recursive submodule checkout')
                key = (review['repository_id'], oid)
                need(key not in ancestors, 'Recursive submodule cycle')
                directories.add(full)
                child_tree = visit(child, oid, review['repository'], full + '/', depth + 1, ancestors | {key})
                modules.append({**review, 'commit': oid, 'tree': child_tree})
                continue
            need(full not in exported and full not in directories and type(size) is int and 0 <= size <= MAX_BYTES - total,
                 'Recursive source exceeds byte budget or has duplicate entries')
            raw = checked_blob(repo, oid, size)
            if mode == '120000':
                target = raw.decode('utf-8')
                links[full] = target
                if depth:
                    path = safe_checkout_path(repo, name)
                    need(path.is_symlink() and os.readlink(path).encode('utf-8') == raw, 'Dirty recursive submodule symlink')
                content = raw
            else:
                path = safe_checkout_path(repo, name) if depth or raw.startswith(b'version https://git-lfs.github.com/spec/') else None
                payload = lfs_payload(raw, path, MAX_BYTES - total) if path is not None else None
                content = raw if payload is None else payload
                if depth:
                    info = path.lstat()
                    need(stat.S_ISREG(info.st_mode) and info.st_size == len(content)
                         and bool(info.st_mode & stat.S_IXUSR) == (mode == '100755'), 'Dirty recursive submodule file or mode')
                    need(read_checkout_file(path, len(content)) == content, 'Dirty recursive submodule file bytes')
            total += len(content)
            need(total <= MAX_BYTES, 'Recursive source exceeds byte budget')
            exported.add(full)
            if destination is not None and mode != '120000':
                path = destination / full
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('xb') as stream:
                    stream.write(content)
                path.chmod(0o755 if mode == '100755' else 0o644)
                os.utime(path, (0, 0))
        if depth:
            verify_module_index(repo, entries)
            need(recursive_git(repo, 'rev-parse', 'HEAD').decode('ascii').strip() == sha, 'Recursive submodule checkout moved')
        return identity

    identity = visit(root, commit, parent_repository, '', 0, set())
    need(seen == set(roster) and exported, 'Reviewed submodule roster is incomplete or source is empty')
    validate_source_links(exported, directories, links)
    if destination is not None:
        for name in sorted(directories - {''}):
            (destination / name).mkdir(parents=True, exist_ok=True)
        for name, target in sorted(links.items()):
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(target)
            os.utime(path, (0, 0), follow_symlinks=False)
        for folder, _, _ in os.walk(destination, topdown=False):
            os.chmod(folder, 0o755)
            os.utime(folder, (0, 0))
    return identity, modules


def verified_recursive_checkout(root, source, client, policy, gate, identity):
    local_tree, modules = recursive_checkout(root, source, gate, parent_repository=policy['repository'])
    need(local_tree == identity, 'Recursive source root tree differs')
    local_digest = recursive_manifest_digest(policy['repository'], policy['repository_id'], local_tree, modules)
    need(provider_recursive_digest(root, client, policy, gate, identity) == local_digest,
         'Recursive source provider and checkout identities differ')
    return local_digest


def source_entries(root, commit):
    """Bound regular-file tree inventory for a reviewed capsule."""
    raw = git_bytes(root, 'ls-tree', '-r', '-l', '-z', commit)
    entries = {}; total = 0
    for row in raw.split(b'\0'):
        if not row:
            continue
        info, filename = row.split(b'\t', 1); mode, kind, identity, size = info.decode().split()
        name = filename.decode('utf-8'); parts = PurePosixPath(name).parts
        need(mode in ('100644', '100755') and kind == 'blob' and match(SHA, identity)
             and parts and name == '/'.join(parts) and not name.startswith('/') and all(p not in ('..', '.', '.git') for p in parts)
             and not any(ord(c) < 32 for c in name) and '\\' not in name and name not in entries, 'Unsupported capsule source entry')
        size = int(size); total += size
        need(total <= MAX_BYTES and len(entries) < 8192, 'Capsule source exceeds inventory budget')
        entries[name] = (mode, identity, size)
    need(entries, 'Empty capsule source')
    return entries


def source_snapshot(root, commit, destination, gate=None, *, recursive_policy=None, expected_digest=None):
    """Export the selected reviewed source contract, never an ambient checkout."""
    if gate is not None and recursive_gate(gate):
        need(isinstance(recursive_policy, dict) and match(SLUG, recursive_policy.get('repository'))
             and positive(recursive_policy.get('repository_id')) and match(HEX, expected_digest), 'Missing verified recursive snapshot binding')
        identity, modules = recursive_checkout(root, commit, gate, parent_repository=recursive_policy['repository'], destination=destination)
        need(recursive_manifest_digest(recursive_policy['repository'], recursive_policy['repository_id'], identity, modules) == expected_digest,
             'Recursive snapshot identity differs from provider evidence')
        if fingerprint_gate(gate):
            project_snapshot(destination, gate)
        return
    entries = source_entries(root, commit)
    archive_bytes = git_bytes(root, 'archive', '--format=tar', commit)
    need(len(archive_bytes) <= MAX_BYTES + 16 * 1024 * 1024, 'Oversized capsule source archive')
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode='r:') as archive:
        for item in archive:
            if item.isdir():
                continue
            name = item.name
            need(item.isfile() and name in entries and name not in seen, 'Unexpected capsule archive entry')
            mode, identity, size = entries[name]
            need(item.size == size, 'Capsule archive size changed')
            data = archive.extractfile(item).read(size + 1)
            need(hashlib.sha1(f'blob {size}\0'.encode() + data).hexdigest() == identity, 'Capsule archive content changed')
            path = destination / name; path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as file:
                file.write(data)
            path.chmod(0o755 if mode == '100755' else 0o644); os.utime(path, (0, 0)); seen.add(name)
    need(seen == entries.keys(), 'Capsule archive omitted tracked source')
    for folder, _, _ in os.walk(destination, topdown=False):
        os.chmod(folder, 0o755); os.utime(folder, (0, 0))


def capsule_image(gate):
    subprocess.run(['docker', 'pull', '--platform', gate['scope'], gate['image']], check=True, timeout=600)
    data = json.loads(subprocess.check_output(['docker', 'image', 'inspect', gate['image']], timeout=30))
    need(isinstance(data, list) and len(data) == 1, 'Capsule image identity unavailable')
    row = data[0]; image_id = row.get('Id')
    need(gate['image'] in row.get('RepoDigests', []) and row.get('Os') == 'linux' and row.get('Architecture') == 'amd64'
         and image_id == gate['image_id'] and not (row.get('Config') or {}).get('Volumes'), 'Capsule image digest, platform or volume contract differs')
    return image_id


def bounded_probe(args, timeout, *, limit=MAX_PROBE_OUTPUT):
    """Capture only bounded stdout; never retain raw probe output in receipts."""
    deadline = time.monotonic() + timeout
    result = bytearray()
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not ready.select(remaining):
                        raise subprocess.TimeoutExpired(args, timeout)
                    data = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(result)))
                    if not data:
                        break
                    result.extend(data)
                    need(len(result) <= limit, 'Build toolchain probe output exceeds limit' if limit == MAX_PROBE_OUTPUT else 'Capsule output exceeds reviewed limit')
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
            if code:
                raise subprocess.CalledProcessError(code, args)
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
    return bytes(result)


def run_capsule(source, cidfile, gate, image_id, argv, environment, *, capture=False, timeout=1800, dependencies=None, artifact_capture=False):
    scratch = '/tmp:rw,nosuid,nodev,mode=1777'
    if network_gate(gate):
        scratch += ',size=' + str(reviewed_build_inputs(gate)['dependency_profile']['scratch_bytes'])
    args = ['docker', 'run', '--rm', '--cidfile', str(cidfile), '--pull=never', '--platform', gate['scope'],
            '--network', 'none', '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--user', '65534:65534', '--tmpfs', scratch]
    for key, value in environment.items():
        args.extend(['--env', key + '=' + value])
    need(dependencies is None or network_gate(gate), 'Unexpected dependency mount')
    if network_gate(gate):
        need(capture or dependencies is not None, 'Missing verified dependency mount')
        need(all(p.is_absolute() and p.resolve() == p and not any(c in str(p) for c in ',\r\n')
                 for p in (source, dependencies) if p is not None), 'Unsafe network-profile mount path')
    if dependencies is not None:
        need(dependencies.is_dir() and not dependencies.is_symlink(), 'Unsafe dependency mount')
        args.extend(['--mount', f'type=bind,source={dependencies},target=/deps,readonly'])
    args.extend(['--mount', f'type=bind,source={source},target=/src,readonly', '--workdir', '/src', image_id, *argv])
    try:
        if artifact_capture:
            need(artifact_gate(gate) and not capture, 'Unreviewed artifact capture')
            return bounded_probe(args, timeout, limit=sum(row['max_bytes'] for row in reviewed_artifact_outputs(gate)) + 65536)
        if capture:
            return bounded_probe(args, timeout)
        subprocess.run(args, check=True, timeout=timeout)
    except BaseException:
        if cidfile.is_file() and not cidfile.is_symlink():
            container = cidfile.read_text().strip()
            if match(HEX, container):
                try:
                    subprocess.run(['docker', 'rm', '-f', container], check=False, timeout=30, capture_output=True)
                except (OSError, subprocess.SubprocessError):
                    pass
        raise


def verify_build_probes(root, commit, identity, gate, image_id, policy, recursive_digest):
    """Measure reviewed toolchain commands in the exact projected execution scope."""
    need(image_id == gate['image_id'], 'Build probe image differs')
    row = reviewed_build_inputs(gate)
    environment = build_environment(gate, commit, identity)
    with tempfile.TemporaryDirectory(prefix='devtool-build-probes-') as tmp:
        source = Path(tmp) / 'source'; source.mkdir()
        source_snapshot(root, commit, source, gate, recursive_policy=policy, expected_digest=recursive_digest)
        for index, probe in enumerate(row['toolchain_probes']):
            output = run_capsule(source, Path(tmp) / f'probe-{index}', gate, image_id, probe['argv'], environment,
                                 capture=True, timeout=120)
            need(len(output) <= MAX_PROBE_OUTPUT and digest(output) == probe['stdout_sha256'],
                 'Build toolchain probe differs from review')


def execute_capsule(root, commit, gate, image_id, *, recursive_policy=None, expected_digest=None, artifact_destination=None):
    with tempfile.TemporaryDirectory(prefix='devtool-source-capsule-') as tmp:
        source = Path(tmp) / 'source'; source.mkdir()
        source_snapshot(root, commit, source, gate, recursive_policy=recursive_policy, expected_digest=expected_digest)
        # The reviewed image must not rely on wall clock, kernel, host or other
        # ambient state. The policy cannot make an arbitrary test deterministic.
        environment = build_environment(gate, commit, tree(root, commit)) if fingerprint_gate(gate) else CAPSULE_ENV
        options = {}
        if network_gate(gate):
            dependencies = Path(tmp) / 'dependencies'
            stage_dependencies(gate, dependencies)
            options['dependencies'] = dependencies
        if artifact_gate(gate):
            need(artifact_destination is not None, 'Missing private artifact destination')
            data = run_capsule(source, Path(tmp) / 'container-id', gate, image_id, gate['argv'], environment, artifact_capture=True, **options)
            with ZipFile(io.BytesIO(data)) as archive:
                return read_output_archive(archive, gate, artifact_destination)
        run_capsule(source, Path(tmp) / 'container-id', gate, image_id, gate['argv'], environment, **options)


def reuse_candidate(root, client, policy, gate, *, base, source, identity, parents,
                    event, run, attempt, head, head_branch, pr_fields, image_id,
                    recursive_digest, fingerprint, destination=None, prospective=False):
    """One native admission route for hosted execution and read-only planning.

    Prospective calls cannot materialize artifacts or authorize a skip: they
    authenticate a potential origin before a current run exists. Hosted calls
    must bind the actual current execution, and revalidate before publication.
    """
    need(not prospective or (run is None and destination is None), 'Unsafe prospective reuse request')
    need(prospective or positive(run), 'Missing current execution identity')
    if partial_gate(gate) and gate['reuse_mode'] == 'fresh-only':
        return None, 'FRESH_ONLY', None
    if attempt != 1:
        return None, 'FRESH_RETRY', None
    slug = policy['repository']; branch = policy['base_branch']
    if event == 'push' and len(parents) == 2:
        candidates = client.commit_pull_requests(slug, source)
        need(isinstance(candidates, list) and len(candidates) == 1, 'Missing or ambiguous merge association',
             invalidation='EVIDENCE_MISSING' if candidates == [] else 'EVIDENCE_AMBIGUOUS')
        merge = merge_binding(client, policy, candidates[0]['number'], source)
        need(merge['base'] == base and merge['head'] == parents[1] and merge['tree'] == identity,
             'Hosted merge checkout differs', invalidation='IDENTITY_CHANGED')
        original = verify_original(client, policy, gate, merge, image_id, recursive_digest,
                                   root=root, fingerprint=fingerprint,
                                   **({'destination': destination} if artifact_gate(gate) else {}))
        need(client._get(f'/repos/{slug}/branches/{quote(branch, safe="")}')['commit']['sha'] == source,
             'Hosted target branch moved during proof', invalidation='IDENTITY_CHANGED')
        return original, None, merge
    if fingerprint_gate(gate) and (event == 'pull_request' or len(parents) == 1):
        if blob(root, base, HISTORY_POLICY) is not None:
            if not prospective:
                history_current_run(client, policy, gate, run, event, head, head_branch, pr_fields=pr_fields)
            original = verify_history(root, client, policy, gate, base, source, identity, image_id, fingerprint,
                                      **({'destination': destination} if artifact_gate(gate) else {}))
            return original, None, None
    return None, 'FRESH_ORIGINAL' if event == 'pull_request' else 'NO_ELIGIBLE_ORIGINAL', None


def hosted(root, gate_id, output, env, client, *, diagnostics=None):
    need(not Path(__file__).resolve().is_relative_to(root.resolve()), 'Source reuse producer must be installed outside candidate checkout')
    slug = env['GITHUB_REPOSITORY']; rid = int(env['GITHUB_REPOSITORY_ID']); source = env['GITHUB_SHA']
    need(match(SLUG, slug) and positive(rid) and match(SHA, source) and git(root, 'rev-parse', 'HEAD') == source, 'Hosted source checkout differs')
    event = env['GITHUB_EVENT_NAME']; run = int(env['GITHUB_RUN_ID']); attempt = int(env['GITHUB_RUN_ATTEMPT'])
    need(positive(run) and positive(attempt) and event in ('pull_request', 'push'), 'Unsupported source reuse event')
    need(env.get('RUNNER_OS') == 'Linux' and env.get('RUNNER_ARCH') == 'X64', 'Unsupported source reuse runner')
    event_path = Path(env['GITHUB_EVENT_PATH'])
    need(event_path.is_file() and event_path.stat().st_size <= 2 * 1024 * 1024, 'Invalid hosted event payload')
    payload = strict_json(event_path.read_bytes())
    need(output.name == 'source-reuse.json' and not output.exists() and not output.is_symlink(), 'Unsafe source reuse proof destination')
    original = None; pr_fields = {}; merge = None
    fresh_reason = 'FRESH_ORIGINAL' if event == 'pull_request' else 'NO_ELIGIBLE_ORIGINAL'
    identity = tree(root, source)
    if event == 'pull_request':
        pr = payload['pull_request']; branch = pr['base']['ref']; base = pr['base']['sha']; head = pr['head']['sha']
        pr_fields = {'pr_number': payload['number'], 'pr_base': base, 'pr_head': head}
        need(positive(pr_fields['pr_number']) and git(root, 'show', '-s', '--format=%P', source).split() == [base, head], 'PR tested checkout is not the exact synthetic merge')
    else:
        branch = env['GITHUB_REF'].removeprefix('refs/heads/'); parents = git(root, 'show', '-s', '--format=%P', source).split()
        need(env['GITHUB_REF'] == 'refs/heads/' + branch and parents, 'Unsupported push source')
        base = parents[0]
    policy = load_policy(root, base, source, slug, rid, branch)
    need(policy is not None, 'Source reuse gate has no reviewed policy')
    gate = next((g for g in policy['gates'] if g['id'] == gate_id), None)
    need(gate is not None and env.get('GITHUB_WORKFLOW_REF', '').split('@')[0] == slug + '/' + gate['workflow_path'], 'Unreviewed hosted source reuse workflow')
    if artifact_gate(gate):
        need(output.parent.name == 'source-reuse-output' and output.parent.parent.is_dir()
             and output.parent.parent.resolve() == output.parent.parent and not output.parent.exists()
             and not output.parent.is_symlink(), 'Unsafe artifact publication destination')
    else:
        need(output.parent.is_dir() and not output.parent.is_symlink(), 'Unsafe source reuse proof destination')
    with tempfile.TemporaryDirectory(prefix='devtool-artifact-evidence-') as tmp:
        staging = Path(tmp) / 'payload'; staging.mkdir(mode=0o700)
        if graph_gate(gate):
            node = graph_for_event(gate['_workflow_graph'], event)['nodes'][gate['_workflow_node']]
            need(env.get('GITHUB_JOB') == node['job_key'] and event in node['events'], 'Hosted graph job identity differs')
        need(repository_matches(client._get('/repos/' + slug), policy), 'Hosted repository identity differs')
        workflow_identity(client, policy, gate)
        if event == 'pull_request':
            need(repository_matches(pr['head']['repo'], policy) and repository_matches(pr['base']['repo'], policy), 'Foreign PR cannot produce source reuse evidence')
        recursive_digest = fingerprint = None
        if fingerprint_gate(gate):
            recursive_digest, fingerprint = verified_build_inputs(root, client, policy, gate, source, identity)
        elif recursive_gate(gate):
            recursive_digest = verified_recursive_checkout(root, source, client, policy, gate, identity)
        else:
            source_entries(root, source)
        check_trust(policy, gate, source, identity, recursive_digest, fingerprint, {'run_id':run,'run_attempt':attempt})
        image_id = capsule_image(gate)
        if fingerprint_gate(gate):
            verify_build_probes(root, source, identity, gate, image_id, policy, recursive_digest)
        try:
            original, fresh_reason, merge = reuse_candidate(
                root, client, policy, gate, base=base, source=source, identity=identity,
                parents=[base, head] if event == 'pull_request' else parents,
                event=event, run=run, attempt=attempt,
                head=head if event == 'pull_request' else source,
                head_branch=pr['head']['ref'] if event == 'pull_request' else branch,
                pr_fields=pr_fields, image_id=image_id, recursive_digest=recursive_digest,
                fingerprint=fingerprint, destination=staging if artifact_gate(gate) else None)
        except ERRORS as exc:
            original = None
            fresh_reason = invalidation_reason(exc)
            if artifact_gate(gate):
                shutil.rmtree(staging); staging.mkdir(mode=0o700)
        if original is None:
            check_trust(policy, gate, source, identity, recursive_digest, fingerprint, {'run_id':run,'run_attempt':attempt})
            if artifact_gate(gate):
                outputs = execute_capsule(root, source, gate, image_id, recursive_policy=policy, expected_digest=recursive_digest, artifact_destination=staging)
            elif recursive_gate(gate):
                execute_capsule(root, source, gate, image_id, recursive_policy=policy, expected_digest=recursive_digest)
            else:
                execute_capsule(root, source, gate, image_id)
        workflow_identity(client, policy, gate)
        need(git(root, 'rev-parse', 'HEAD') == source and tree(root, source) == identity, 'Hosted checkout moved during gate')
        if fingerprint_gate(gate):
            need(verified_build_inputs(root, client, policy, gate, source, identity) == (recursive_digest, fingerprint),
                 'Build input fingerprint changed during qualification')
        elif recursive_gate(gate):
            need(verified_recursive_checkout(root, source, client, policy, gate, identity) == recursive_digest, 'Recursive source changed during gate')
        if original is not None and 'historical_original' in original:
            need(verify_original(client, policy, gate, merge, image_id, recursive_digest, root=root, fingerprint=fingerprint) == original,
                 'Historical PR origin changed before publication', invalidation='EVIDENCE_CHANGED')
        if original is not None and 'historical_review_sha256' in original:
            history_current_run(client, policy, gate, run, event, head if event == 'pull_request' else source,
                                pr['head']['ref'] if event == 'pull_request' else branch, pr_fields=pr_fields)
            need(verify_history(root, client, policy, gate, base, source, identity, image_id, fingerprint) == original,
                 'Historical root changed before publication', invalidation='EVIDENCE_CHANGED')
        row = record_binding(policy, gate, source, identity, image_id, run, attempt, event, recursive_digest, fingerprint)
        row.update(mode='executed' if original is None else 'reused', **pr_fields)
        if original is not None:
            row['original'] = original
        if artifact_gate(gate):
            row['artifact_outputs'] = original['artifact_outputs'] if original is not None else outputs
        check_trust(policy, gate, row, graph_hash(row))
        if artifact_gate(gate):
            publish_output(staging, output, gate, row)
        else:
            need(not output.exists() and not output.is_symlink(), 'Source reuse proof already exists')
            _durable_record(output, row)
        if diagnostics is not None:
            diagnostics.update(schema=INVALIDATION_SCHEMA, gate=gate_id,
                               decision='REUSED_VERIFIED' if original is not None else 'FRESH_QUALIFIED',
                               reason=None if original is not None else fresh_reason,
                               dispatch_authorized=False)
        return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gate', required=True)
    parser.add_argument('--proof', required=True, type=Path)
    args = parser.parse_args()
    diagnostics = {}
    try:
        row = hosted(Path.cwd(), args.gate, args.proof, os.environ, GitHubActionsClient(os.environ['GH_TOKEN']),
                     diagnostics=diagnostics)
    except ERRORS as exc:
        print('SOURCE_REUSE_GATE_NOT_QUALIFIED')
        print(json.dumps({'schema': INVALIDATION_SCHEMA, 'decision': 'REFUSED',
                          'reason': invalidation_reason(exc), 'dispatch_authorized': False}, sort_keys=True))
        return 1
    print(json.dumps(diagnostics, sort_keys=True))
    if row['mode'] == 'reused':
        print('INPUT_EQUIVALENT_REUSED' if row['schema'] in (FINGERPRINT_SCHEMA, GRAPH_SCHEMA, PARTIAL_SCHEMA, NETWORK_SCHEMA, ARTIFACT_SCHEMA) else 'TREE_EQUIVALENT_REUSED')
    else:
        print('EXACT_COMMIT_SOURCE_EXECUTED')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
