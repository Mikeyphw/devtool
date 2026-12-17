"""Small multi-lane qualification driver; existing readers own all evidence.

Run with python -m devtool.qualification_lane_scheduler PLAN --sha256 PIN.
No hosted check omission or publication is authorized by this driver.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import subprocess
import sys
from threading import Event, Lock
from pathlib import Path
import re
import signal

from . import qualification_composite_admission as composite
from . import local_source_qualification as q
from . import workflow_scheduler as scheduler
from .process_identity import process_start_token

_WORKER = """import signal, sys
from devtool.qualification_graph_session import _bind_live_owner
from devtool.qualification_composite_admission import main
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
_bind_live_owner()
raise SystemExit(main(sys.argv[1:]))
"""


def _path(value):
    q.require(isinstance(value, str) and Path(value).is_absolute(), 'ABSOLUTE_LANE_PATH_REQUIRED')
    return Path(value).resolve(strict=True)


def _overlap(a, b):
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def prepare(plan):
    q.require(type(plan) is dict and set(plan) == {'lanes', 'max_parallel'} and
              type(plan['max_parallel']) is int and 1 <= plan['max_parallel'] <= 8 and
              type(plan['lanes']) is list and 0 < len(plan['lanes']) <= 128, 'INVALID_LANE_PLAN')
    jobs = {}; nodes = []; aliases = {}; identities = {}
    for row in plan['lanes']:
        q.require(type(row) is dict and set(row) == {'id','depends_on','repo','review','review_sha256','graph','session'} and
                  all(isinstance(row[k], str) and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', row[k]) for k in ('id','session')) and
                  type(row['depends_on']) is list and all(isinstance(d,str) for d in row['depends_on']) and
                  len(set(row['depends_on'])) == len(row['depends_on']) and row['id'] not in jobs, 'INVALID_LANE')
        key = row['id']; root, review_path, graph_path = map(_path, (row['repo'],row['review'],row['graph']))
        review, request, _, required = composite._review(root, review_path, row['review_sha256'], graph_path)
        stores = tuple(_path(request[k]) for k in ('store','independent_store') if k in request)
        # Only closed local guest graphs have a known scheduler scope. Native
        # and external adapters retain exclusive execution, even across repos.
        closed = all(scope == 'local-source' for scope, _ in required)
        identity = (str(root), row['review_sha256'], review['graph_request_sha256'], row['session'])
        jobs[key] = (root, review_path, row['review_sha256'], graph_path, row['session'], stores, closed)
        # Dependencies are checked before crediting a shared execution. The
        # original DAG remains intact, even when several lanes need one session.
        alias_key = identity
        if closed and alias_key in identities:
            aliases[key] = identities[alias_key]
        else:
            identities[alias_key] = key
        nodes.append(scheduler.WorkflowScheduleNode(key=key,target=str(root),workflow='qualification',runner='local',action='qualify',
                     job_scope='',job_target='',job_local_name='',job_key=key,depends_on=tuple(row['depends_on']),
                     spec_indexes=(),spec_names=(),reads=(),writes=(),writes_known=closed,read_only=False,
                     resource_class='normal',global_reservations=tuple(sorted({r for gate in request['graph_review']['gates'] for r in gate['resources']})),scope_reason='external or native scope unknown'))
    # Reuse the existing wave planner. Canonical filesystem overlap is encoded
    # as pair reservations rather than repository-relative string heuristics.
    reservations = {n.key: list(n.global_reservations) for n in nodes}
    for i, left in enumerate(nodes):
        for right in nodes[i+1:]:
            a,b = jobs[left.key],jobs[right.key]
            if any(_overlap(x,y) for x in a[5] for y in b[5]):
                q.require(a[:5] == b[:5], 'SHARED_STORE_REQUIRES_EXACT_SESSION')
            if any(_overlap(x,y) for x in a[5] for y in (*b[5],b[0])) or any(_overlap(x,a[0]) for x in b[5]):
                token = f'@lane-conflict-{i}-{right.key}'
                reservations[left.key].append(token); reservations[right.key].append(token)
    nodes = [replace(n,global_reservations=tuple(reservations[n.key])) for n in nodes]
    waves,_ = scheduler.build_safe_schedule_waves(nodes,parallel_requested=plan['max_parallel']>1,max_parallel_nodes=plan['max_parallel'])
    return jobs, aliases, waves


def execute(plan):
    jobs, aliases, waves = prepare(plan)
    results = {}
    dependencies = {row['id']: row['depends_on'] for row in plan['lanes']}
    active = set(); guard = Lock(); cancelled = Event()
    def run(key):
        root, review, pin, graph, session, _, _ = jobs[key]
        try:
            env = {**os.environ, 'DEVTOOL_GRAPH_OWNER_PID':str(os.getpid()),
                   'DEVTOOL_GRAPH_OWNER_START':str(process_start_token(os.getpid()))}
            with guard:
                if cancelled.is_set():
                    return {'state':'INTERRUPTED'}
                proc = subprocess.Popen([sys.executable,'-B','-c',_WORKER,'--repo',str(root),
                                         '--review',str(review),'--review-sha256',pin,
                                         '--graph-request',str(graph),'--session-id',session],
                                        env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
                active.add(proc)
            try:
                stdout, stderr = proc.communicate()
            finally:
                with guard:
                    active.discard(proc)
            if proc.returncode not in (0,3):
                return {'state':'INTERRUPTED' if proc.returncode in (-15,-2,130) else 'REFUSED',
                        'reason':stderr.decode(errors='replace')[-2000:]}
            report = q.parse(stdout)
            q.require(report['review_sha256']==pin and report['session_id']==session and
                      report['reviewed_coverage_complete']==(proc.returncode==0), 'LANE_RESULT_BINDING_CHANGED')
            return {'state':'PASS' if proc.returncode==0 else 'INCOMPLETE','report':report}
        except composite.guest.ERRORS + composite.hosted.s.ERRORS as exc:
            return {'state':'REFUSED','reason':str(exc)}
    with ThreadPoolExecutor(max_workers=plan['max_parallel']) as pool:
        try:
            for wave in waves:
                pending = {}
                for key in wave.nodes:
                    if any(results[d]['state']!='PASS' for d in dependencies[key]):
                        results[key]={'state':'BLOCKED_DEPENDENCY'}
                    else:
                        # Even an exact alias reopens the native session: a
                        # prerequisite or intervening lane may have invalidated
                        # its evidence since the first result. The graph journal
                        # reuses completed payloads without trusting old stdout.
                        pending[key]=pool.submit(run,key)
                for key,future in pending.items():
                    result=future.result()
                    origin=aliases.get(key)
                    if (origin in results and result['state']=='PASS' and
                            results[origin]['state']=='PASS' and
                            results[origin]['report']==result['report']):
                        result['shared_execution']=origin
                    results[key]=result
        except KeyboardInterrupt:
            cancelled.set()
            with guard:
                for proc in active:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
            raise
    return {'lanes':results,'waves':[w.as_dict() for w in waves],
            'complete':all(r['state']=='PASS' for r in results.values()),'hosted_omission_authorized':False}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan',type=Path); parser.add_argument('--sha256',required=True)
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args(argv)
    try:
        plan=q.load(args.plan.absolute(),args.sha256)
        if args.dry_run:
            _,aliases,waves=prepare(plan)
            print(json.dumps({'aliases':aliases,'waves':[w.as_dict() for w in waves]},sort_keys=True)); return 0
        report=execute(plan); print(json.dumps(report,sort_keys=True)); return 0 if report['complete'] else 2
    except KeyboardInterrupt:
        print(json.dumps({'state':'INTERRUPTED','reason':'Resume the same plan and session IDs'})); return 130
    except composite.guest.ERRORS + composite.hosted.s.ERRORS + (scheduler.WorkflowScheduleError,) as exc:
        print(json.dumps({'state':'REFUSED','reason':str(exc)})); return 2


def _interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__=='__main__':
    # SIGTERM is common when a hosted runner or terminal cancels a command.
    # Use the same active-controller cleanup as Ctrl-C. SIGKILL remains
    # covered by the native parent-death binding.
    signal.signal(signal.SIGTERM, _interrupt)
    raise SystemExit(main())
