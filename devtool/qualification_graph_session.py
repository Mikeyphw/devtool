"""Reviewed local graph adapter for persistent operational validation sessions.

The request is independently SHA-256 pinned; the session ID selects a single
in-flight graph, never a historical native qualification from another session.
A successful command describes only the reviewed local graph, not CI or release.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import signal
import json
from pathlib import Path
import subprocess
import sys

from . import qualification_effective_inputs as e
from . import qualification_guest_gate as guest
from . import qualification_selective_invalidation as graph
from . import local_source_qualification as q
from .models import CommandSpec
from .native_source_identity import git_bytes

SCHEMA = 'devtool.local-graph-session-request.v1'
PHASE = 'qualification-graph'


def request(root, path, pin):
    value = q.load(Path(path).absolute(), pin)
    fields = {'schema', 'base', 'target', 'store', 'node', 'plan', 'graph_review',
              'graph_pin', 'reviews', 'external', 'lanes', 'fresh'}
    e.need(type(value) is dict and fields <= set(value) <= fields | {'independent_store'} and value['schema'] == SCHEMA and
           type(value['fresh']) is bool and type(value['lanes']) is list and type(value['external']) is dict and
           all(type(value[k]) is str and Path(value[k]).is_absolute() for k in ('store', 'node')),
           'INVALID_GRAPH_SESSION_REQUEST')
    if 'independent_store' in value:
        e.need(type(value['independent_store']) is str and Path(value['independent_store']).is_absolute(),
               'INVALID_INDEPENDENT_COMPARISON_STORE')
        _, primary = guest._store(root, value['store'])
        _, independent = guest._store(root, value['independent_store'])
        e.need(not primary.is_relative_to(independent) and not independent.is_relative_to(primary) and
               not primary.samefile(independent), 'INDEPENDENT_COMPARISON_STORE_OVERLAP')
    policy = value['graph_review']
    graph._graph_review(policy, value['graph_pin'], policy['previous_gates'], policy['gates'],
                        value['reviews'], value['lanes'])
    e.need(git_bytes(root, 'rev-parse', 'HEAD', offline=True).decode().strip() == value['target'] and
           not git_bytes(root, 'status', '--porcelain', '--untracked-files=no', offline=True).strip(),
           'GRAPH_SESSION_EXACT_SOURCE_REQUIRED')
    current = graph.plan(root, value['base'], value['target'], policy['previous_gates'], policy['gates'],
                         lanes=value['lanes'])
    e.need(current == value['plan'] and current['plan_sha256'] == policy['plan_sha256'], 'INVALIDATION_PLAN_CHANGED')
    external = {}
    total = 0
    for gid, slots in value['external'].items():
        e.need(gid in value['reviews'] and type(slots) is dict, 'GRAPH_EXTERNAL_ROSTER_MISMATCH')
        external[gid] = {}
        for name, data in slots.items():
            e.need(type(data) is str and len(data) <= 2 * guest.vm.MAX_INPUT, 'INVALID_EXTERNAL_INPUT')
            raw = bytes.fromhex(data)
            e.need(raw.hex() == data, 'INVALID_EXTERNAL_INPUT')
            total += len(raw)
            e.need(total <= guest.vm.MAX_INPUT, 'INPUT_LIMIT')
            external[gid][name] = raw
    return value, external


def spec(root, path, pin):
    path = Path(path).absolute()
    request(root, path, pin)
    return CommandSpec(PHASE, [sys.executable, '-B', '-m', 'devtool.qualification_graph_session',
                               '--repo', str(Path(root).resolve()), '--request', str(path), '--sha256', pin],
                       cwd=str(Path(root).resolve()), metadata={
                           'validation_phase_name': PHASE, 'validation_check_id': PHASE,
                           'validation_scope': 'reviewed-local-graph', 'validation_required': True,
                           'qualification_graph_session': True, 'qualification_graph_request_sha256': pin,
                           'reuse_disabled': True, 'reuse_disabled_reason': 'native-graph-fresh-per-session',
                       })


def bind_session(specification, session_id):
    """Keep one session-bound argv across scheduler attempts and saved plans."""
    if not specification.metadata.get('qualification_graph_session') or not session_id:
        return
    argv = specification.argv
    if '--session-id' in argv:
        e.need(argv[-2:] == ['--session-id', session_id] and argv.count('--session-id') == 1,
               'GRAPH_SESSION_ID_CHANGED')
    else:
        argv.extend(['--session-id', session_id])


def execute(root, path, pin, session_id):
    e.need(bool(session_id), 'GRAPH_SESSION_ID_REQUIRED')
    value, external = request(root, path, pin)
    policy = value['graph_review']
    execute_graph = graph.execute_local_graph
    stores = [value['store']]
    if 'independent_store' in value:
        execute_graph = graph.compare_local_graph
        stores.append(value['independent_store'])
    report = execute_graph(root, *stores, value['plan'], value['base'], value['target'],
                                       policy['previous_gates'], policy['gates'], policy, value['graph_pin'],
                                       value['reviews'], node=value['node'], external=external,
                                       lanes=value['lanes'], fresh=value['fresh'], resume_id=session_id)
    # A source mutation during execution cannot become operational session credit.
    request(root, path, pin)
    return report


def _bind_live_owner():
    """Operational graph dies with its exact scheduler, even on SIGKILL."""
    pid = os.environ.pop('DEVTOOL_GRAPH_OWNER_PID', None)
    token = os.environ.pop('DEVTOOL_GRAPH_OWNER_START', None)
    if pid is None and token is None:
        return
    from .process_identity import process_start_token
    if not (pid and pid.isdecimal() and token and sys.platform.startswith('linux')):
        raise q.Refusal('GRAPH_OWNER_BINDING_UNAVAILABLE')
    owner = int(pid)
    # Register first, then recheck identity to close the parent-exit race.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, int(signal.SIGTERM), 0, 0, 0) != 0:
        raise q.Refusal('GRAPH_OWNER_BINDING_UNAVAILABLE')
    if os.getppid() != owner or process_start_token(owner) != token:
        raise q.Refusal('GRAPH_OWNER_INTERRUPTED')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--request', type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--session-id', required=True)
    args = parser.parse_args(argv)
    try:
        _bind_live_owner()
        result = execute(args.repo, args.request, args.sha256, args.session_id)
        print(json.dumps(result, sort_keys=True))
        return 0 if result['local_coverage_complete'] else 2
    except guest.ERRORS + (subprocess.SubprocessError,) as exc:
        if isinstance(exc, q.Refusal) and (str(exc) in ('CAMPAIGN_BUSY', 'GRAPH_OWNER_INTERRUPTED') or str(exc).startswith(('OCI_RECOVERY_PENDING:', 'NATIVE_BUILD_CGROUP_RECOVERY_PENDING:'))):
            print(json.dumps({'schema': SCHEMA, 'state': 'INTERRUPTED',
                              'local_coverage_complete': False, 'reason': str(exc)}, sort_keys=True))
            return 130
        print(json.dumps({'schema': SCHEMA, 'state': 'REFUSED', 'local_coverage_complete': False,
                          'reason': guest._reason(exc)}, sort_keys=True))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
