"""Canonical `delivery session` adapter: Devtool owns GitHub orchestration."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from .delivery_session import DeliverySessionError, plan, start, status, resume, report
from .delivery_rich import NativeRichMonitor, MonitorDetached
from .native_refusal_transport import record_exception, record_code


def _c2_operator_view(payload: dict, args: Any) -> bool:
    # The same read-only C2 projection is rendered in plain CLI/Rich/Textual.
    from .operator_rich import render_operator
    return render_operator('operator_status',payload,args=args)


def _browse_saved_session(payload: dict, root: Path, args: Any) -> bool:
    from .m6_operation_view import browse_session
    return browse_session(payload, root, args=args)


def _monitor_read_adapters(monitor, repository: str, auth_mode: str) -> None:
    """Lazy, capability-scoped reads; the native App provider owns token renewal."""
    from .github_actions import GitHubActionsClient, resolve_token
    from .delivery_remote_logs import fetch_selected_run_logs
    from .workspace_actions import workspace_client, run_jobs, job_logs
    clients = {}

    def client(capability):
        if auth_mode == 'app':
            if capability not in clients:
                if capability == 'actions_read':
                    clients[capability] = workspace_client(repository, auth_mode)
                else:
                    from .github_app import make_app_client
                    clients[capability] = make_app_client(repository, capability)
            return clients[capability]
        if capability == 'actions_read':
            return workspace_client(repository, auth_mode)
        token, _ = resolve_token(auth_mode)
        return GitHubActionsClient(token)

    def selected(run):
        return {**run, 'run_attempt': run.get('attempt', run.get('run_attempt'))}

    monitor.log_fetcher = lambda run: fetch_selected_run_logs(client('checks_read'), repository, run)
    monitor.run_fetcher = lambda run: run_jobs(client('actions_read'), repository, selected(run))
    monitor.job_log_fetcher = lambda run, job: job_logs(client('actions_read'), repository, selected(run), job)['log_lines']


def _print_source_qualification(source_reuse):
    """Preserve historical gate lines and distinguish evidence from satisfaction."""
    partial = (source_reuse.get('partial_qualification') or {}).get('gates', [])
    decisions = {row['gate']: row for row in partial}
    invalidation = source_reuse.get('invalidation') or {}
    actions = {row['gate']: row for row in invalidation.get('gates', [])}
    if invalidation.get('decision') == 'REFUSED':
        print('  Source qualification refused: ' + invalidation['reason'], flush=True)
    for gate in source_reuse.get('gates', []):
        print(f"Source gate {gate['gate']}: {gate['state']}", flush=True)
        row = decisions.get(gate['gate'])
        if row is not None:
            satisfaction = 'SATISFIED' if row['satisfied'] else 'NOT SATISFIED'
            print(f"  {row['decision']} · {satisfaction} ({row['reason']})", flush=True)
            if row['blocked_by']:
                print('  Qualification prerequisites pending: ' + ', '.join(row['blocked_by']), flush=True)
        action = actions.get(gate['gate'])
        if action is not None and action['reason']:
            print('  Fresh evidence required: ' + action['reason'], flush=True)
        if action is not None and action['blocked_by_root']:
            print('  Unsatisfied root obligations: ' + ', '.join(action['blocked_by_root']), flush=True)


def run_delivery_command(args: Any) -> int:
    operation = str(getattr(args, 'delivery_session_command', '') or '')
    root = Path(str(getattr(args, 'repo', None) or Path.cwd())).expanduser().resolve(strict=False)
    rich_monitor = None
    try:
        if operation in ('plan', 'start'):
            options = {'base':str(getattr(args,'base','main') or 'main'),
                       'head':getattr(args,'head',None),
                       'base_repository':getattr(args,'base_repo',None),
                       'head_repository':getattr(args,'head_repo',None),
                       'base_sha':getattr(args,'base_sha',None),
                       'overlay':Path(args.overlay) if getattr(args,'overlay',None) else None}
            payload = plan(root,**options) if operation=='plan' else start(root,**options)
        elif operation in ('status','resume','report'):
            identity = str(getattr(args,'delivery_id','') or '')
            action = {'status':status,'resume':resume,'report':report}[operation]
            payload = action(identity)
            if operation == 'report' and getattr(args,'regression_request_id',None):
                from .delivery_qualification import qualify
                payload['qualification'] = qualify(identity, request_id=args.regression_request_id,
                                                   auth=str(getattr(args,'auth','auto') or 'auto'))
            if Path(payload['repo_root']).resolve() != root:
                raise DeliverySessionError('Session belongs to another repository/worktree')
            # C2: a single read-only operator projection, with legacy raw
            # session fields retained for machine clients and receipt readers.
            from .operator_status import project_delivery_status
            payload['operator_status'] = project_delivery_status(
                payload, qualification=payload.get('qualification'))
        elif operation in ('merge-plan','merge','merge-status','postmerge'):
            from .delivery_pr_merge import run
            identity = str(getattr(args,'delivery_id','') or '')
            machine = bool(getattr(args,'json',False) or getattr(args,'_devtool_json',False))
            payload = run(operation, identity, root,
                          approved=getattr(args,'approve_merge',False),
                          expected_plan=getattr(args,'expected_plan',None),
                          acknowledge_base_race=getattr(args,'acknowledge_base_race',False),
                          display=operation in ('merge', 'postmerge') and not machine, durable=True)
        elif operation in ('push','pr','ci'):
            from .delivery_github import push, pr, observe_ci
            identity = str(getattr(args,'delivery_id','') or '')
            bound = status(identity)
            if Path(bound['repo_root']).resolve() != root:
                raise DeliverySessionError('Session belongs to another repository/worktree')
            if operation == 'push':
                payload = push(identity,yes=bool(getattr(args,'yes',False)),
                               auth=str(getattr(args,'auth','auto') or 'auto'))
            elif operation == 'pr':
                payload = pr(identity,yes=bool(getattr(args,'yes',False)),
                             title=str(getattr(args,'title','') or ''),
                             body=str(getattr(args,'body','') or ''),
                             auth=str(getattr(args,'auth','auto') or 'auto'),
                             recovery_intent_id=str(getattr(args,'recover_intent','') or ''),
                             prior_process_finished=bool(getattr(args,'prior_process_finished',False)),
                             acknowledge_original_request=bool(getattr(args,'acknowledge_original_request',False)))
            else:
                from .delivery_ci_policy import (load_policy, check_requested,
                                                 assert_observation)
                repo_name = str(bound['base_repository'])
                base_branch = str(bound['base'])
                fork_delivery = repo_name.casefold() != str(bound['head_repository']).casefold()
                client_for_policy = None
                if fork_delivery:
                    from .github_actions import GitHubActionsClient, resolve_token
                    from .delivery_ci_policy import load_upstream_policy
                    auth_mode=str(getattr(args,'auth','auto') or 'auto')
                    if auth_mode=='app':
                        from .github_app import make_app_client
                        client_for_policy=make_app_client(repo_name,'checks_read')
                    else:
                        token,_=resolve_token(auth_mode)
                        client_for_policy=GitHubActionsClient(token)
                    policy, base_at_start = load_upstream_policy(
                        client_for_policy,expected_repository=repo_name,
                        expected_base=base_branch,expected_base_sha=bound.get('base_sha'))
                else:
                    policy = load_policy(root, expected_repository=repo_name,
                                         expected_base=base_branch)
                check_requested(tuple(getattr(args,'require_workflow',[]) or ()), policy)
                def guard() -> None:
                    if fork_delivery:
                        again,base_now = load_upstream_policy(
                            client_for_policy, expected_repository=repo_name,
                            expected_base=base_branch,expected_base_sha=base_at_start)
                    else:
                        again = load_policy(root, expected_repository=repo_name,
                                            expected_base=base_branch)
                    if again.sha256 != policy.sha256:
                        raise DeliverySessionError('Committed CI policy changed during observation')
                rich_monitor = NativeRichMonitor(kind='ci',
                    enabled=False if bool(getattr(args,'json',False) or
                                          getattr(args,'_devtool_json',False)) else None)
                if rich_monitor.enabled:
                    _monitor_read_adapters(rich_monitor,repo_name,str(getattr(args,'auth','auto') or 'auto'))
                # Once-only M7 GET/read probe. Never promote a CI verdict from
                # credential metadata; failure only affects the evidence pane.
                credential_health = None
                if rich_monitor.enabled and str(getattr(args, 'auth', 'auto')) == 'app':
                    try:
                        from .m7_credentials import inspect_app
                        health = inspect_app(repo_name, probe=True)
                        from .m6_credential_evidence import capture
                        credential_health = capture(health, repository=repo_name,
                                                    source_sha=bound['head_sha'], session_id=identity)
                    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
                        # An unavailable diagnostic never changes native CI authorization.
                        credential_health = None
                def progress(s:dict[str,Any])->None:
                    if rich_monitor.enabled:
                        # Reuse identities from the *already read* native
                        # delivery session; never perform a second provider GET.
                        view=dict(s)
                        view.pop('credential_health', None)
                        view['repository']=repo_name
                        for display,canonical in (('repository','repository'),
                                                  ('branch','head'),
                                                  ('source_sha','head_sha'),
                                                  ('session_id','id')):
                            if display not in view and bound.get(canonical) is not None:
                                view[display]=bound[canonical]
                        # The observer has already durably recorded this poll.
                        # Re-read only that local journal, never poll GitHub a
                        # second time or project a stale initial snapshot as live.
                        view['event_stream_state'] = 'UNVERIFIED'
                        view_health = None
                        try:
                            current = status(identity, inspect_git=False)
                            if all(current.get(k) == bound.get(k) for k in
                                   ('id', 'repo_root', 'head_sha', 'head', 'base', 'base_repository')):
                                stream = current.get('event_stream')
                                if isinstance(stream, dict) and stream.get('source_sha') == bound.get('head_sha'):
                                    events = stream.get('events')
                                    if isinstance(events, list) and len(events) <= 160:
                                        view['events'] = events
                                        view['event_stream_state'] = 'JOURNAL_READBACK'
                                from .m6_credential_evidence import bound as bound_health
                                saved_ci = current.get('ci')
                                if (isinstance(saved_ci, dict) and saved_ci.get('source_sha') == bound['head_sha']
                                        and saved_ci.get('poll') == s.get('poll')):
                                    view_health = bound_health(saved_ci.get('credential_health'),
                                        repository=repo_name, source_sha=bound['head_sha'], session_id=identity)
                        except (DeliverySessionError, OSError, ValueError):
                            # Presentation failure does not change a native CI verdict.
                            pass
                        if view_health is not None:
                            view['credential_health'] = view_health
                        rich_monitor.observe(view)
                        return
                    if bool(getattr(args,'json',False) or getattr(args,'_devtool_json',False)):
                        return
                    print(f"DEVTOOL_DELIVERY_CI_CHECK poll={s['poll']} state={s['state']} "
                          f"matched={len(s['runs'])} missing={len(s['missing'])} "
                          f"policy={policy.sha256[:12]}",flush=True)
                    for row in (s.get('diagnosis') or {}).get('matrix', []):
                        print(f"  run={row['id']} attempt={row['attempt']} "
                              f"workflow={row['name']} status={row['status']} "
                              f"conclusion={row['conclusion']} {row['url']}", flush=True)
                with rich_monitor:
                    payload = observe_ci(identity,required=policy.names,
                                         workflow_ids=policy.workflow_ids, required_event="pull_request",
                                         policy_sha256=policy.sha256,policy_guard=guard,
                                         strict_registration=True,
                                         checks=int(getattr(args,'checks',1)),
                                         interval=float(getattr(args,'interval',5)),
                                         auth=str(getattr(args,'auth','auto') or 'auto'),
                                         progress=progress,
                                         credential_health=credential_health,
                                         sleep=rich_monitor.wait_interval)
                    rich_monitor.review_failed()
                guard()
                assert_observation(payload, policy)
        else:
            raise DeliverySessionError('Unsupported delivery session command')
    except MonitorDetached as exc:
        record_code('NATIVE_EXECUTION_INTERRUPTED')
        print(f'Devtool delivery: {exc}',file=sys.stderr,flush=True)
        return 2
    except (DeliverySessionError, OSError, ValueError) as exc:
        record_exception(exc)
        print(f'Devtool delivery: {exc}',file=sys.stderr,flush=True)
        return 2
    except Exception as exc:
        from .github_actions import GitHubActionsError
        from .github_app import GitHubAppError
        if isinstance(exc,(GitHubActionsError,GitHubAppError)):
            record_exception(exc)
            print(f'Devtool delivery: GitHub observation failed ({exc})',file=sys.stderr,flush=True)
            return 2
        raise
    if operation == 'ci' and (payload.get('state') != 'REQUIRED_CHECKS_PASSED' or payload.get('checks_qualified') is not True):
        record_code('REQUIRED_CI_CHECKS_FAILED' if payload.get('state') == 'CHECKS_FAILED' else 'REQUIRED_CI_OBSERVATION_PENDING' if payload.get('state') in ('CHECKS_RUNNING','WAITING_REGISTRATION','CHECKS_EVIDENCE_PENDING') else 'REQUIRED_CI_EVIDENCE_UNAVAILABLE')
    if operation in ('merge-plan', 'merge', 'merge-status', 'postmerge'):
        from .delivery_merge_result import merge_exit, publish_merge_result
        publish_merge_result(operation, root, payload, merge_exit(operation, payload))
    if bool(getattr(args,'json',False) or getattr(args,'_devtool_json',False)):
        print(json.dumps(payload,indent=2,sort_keys=True,ensure_ascii=False))
    elif operation in ('status','resume','report') and _browse_saved_session(payload, root, args):
        pass
    elif operation in ('status','resume','report') and _c2_operator_view(
            payload['operator_status'], args):
        pass
    elif operation in ('merge-plan','merge','merge-status','postmerge'):
        print('Devtool native PR merge: '+payload['state'], flush=True)
        print('Session: '+payload['session_id']+' · PR '+str(payload['number']), flush=True)
        if payload.get('plan_sha256'):
            print('Exact merge plan SHA-256: '+payload['plan_sha256'], flush=True)
            print('Expected head guarded; atomic base guard unavailable.', flush=True)
        if payload.get('merge'):
            print('Verified merge commit: '+payload['merge']['merge_commit'], flush=True)
        if operation == 'postmerge':
            print('Postmerge push policy: '+('QUALIFIED' if payload.get('postmerge_policy_qualified') is True else 'PENDING'), flush=True)
            _print_source_qualification(payload.get('source_reuse') or {})
            if payload.get('merge'):
                try:
                    from .qualification_efficiency import source_report, display_details
                    for key, value in display_details(source_report(payload)).items():
                        print('QRE ' + key.removeprefix('efficiency_') + ': ' + value, flush=True)
                except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                    print('QRE efficiency: telemetry unavailable', flush=True)
        print('Release qualification: NOT PERFORMED', flush=True)
    elif operation in ('push','pr','ci'):
        print(f'Devtool delivery {operation}: {payload["state"]}',flush=True)
        if operation == 'ci' and rich_monitor is not None and rich_monitor.enabled:
            print('Session: '+identity+' · source-bound native CI receipt retained',flush=True)
            print('Release qualification: NOT PERFORMED',flush=True)
            return 0 if (payload.get('state') == 'REQUIRED_CHECKS_PASSED' and
                         payload.get('checks_qualified') is True) else (1 if payload.get('state') == 'CHECKS_FAILED' else 2)
        if payload.get('state')=='PR_RECONCILIATION_REQUIRED':
            print('Original intent: '+str(payload.get('intent_id')),flush=True)
            print('No PR write replayed; explicit bounded successor only after exact all-state inventory reconciliation.',flush=True)
        if payload.get('url'):
            print('PR: '+payload['url'],flush=True)
        for run in payload.get('runs',[]):
            print(f"  {run['name']}: {run['conclusion'] or run['status']} {run['url']}",flush=True)
        for missing in payload.get('missing',[]):
            print(f'  Waiting registration: {missing}',flush=True)
        registration = payload.get('registration') or {}
        if registration:
            print(f"  Registrar: event={registration.get('event')} "
                  f"deadline={registration.get('deadline_at')} "
                  f"scanned={registration.get('run_count')}",flush=True)
            for name in registration.get('ambiguous',[]):
                print(f'  Ambiguous concurrent run: {name}',flush=True)
            for name in registration.get('not_expected',[]):
                print(f'  Trigger excludes required workflow: {name}',flush=True)
            for name in registration.get('indeterminate',[]):
                print(f'  Conditional trigger needs explicit proof: {name}',flush=True)
        evidence = payload.get('exact_run_evidence') or {}
        for issue in evidence.get('issues', []):
            print(f"  Evidence pending: {issue['workflow']} — {issue['reason']}", flush=True)
        for item in payload.get('failures', []):
            for job in item.get('detailed_jobs', []):
                print(f"  Failed job: {job.get('job', '-')}: {job.get('classification', '-')} {job.get('url', '')}",flush=True)
                for step in job.get('steps', []):
                    print(f"    Step: {step.get('name', '-')} — {step.get('conclusion', '-')}",flush=True)
        diagnosis = payload.get('diagnosis') or {}
        if diagnosis:
            print(f"  S5 CI verdict: {diagnosis.get('classification', 'unknown')} " 
                  f"aggregate={diagnosis.get('aggregate', 'unverified')}", flush=True)
            for failed in diagnosis.get('failures', []):
                print(f"  Diagnostic: {failed.get('classification', 'unclassified')} "
                      f"run={failed.get('run_id')} attempt={failed.get('attempt')}", flush=True)
                for job in failed.get('jobs', []):
                    print(f"    Job: {job.get('name', '-')}: {job.get('classification', '-')}", flush=True)
                    for excerpt in job.get('excerpt', []):
                        print('      Evidence: ' + excerpt, flush=True)
        print('Release qualification: NOT PERFORMED',flush=True)
    elif operation in ('status','resume','report'):
        from .operator_status import render_status_text
        print(render_status_text(payload['operator_status']),flush=True)
        if operation == 'report' and isinstance(payload.get('receipt'),dict):
            print(payload['human_report'],flush=True)
    else:
        print(f'Devtool delivery: {operation} — {payload["stage"]}',flush=True)
        print('Source: '+payload['head_sha'],flush=True)
        if payload.get('id'):
            print('Session: '+payload['id'],flush=True)
        if payload.get('disposition'):
            print(f'Next: {payload["disposition"]} — {payload["next_action"]}',flush=True)
        if operation == 'report' and isinstance(payload.get('ci'),dict):
            diagnosis = payload['ci'].get('diagnosis') or {}
            print(f"CI diagnostics: {diagnosis.get('classification', 'not-observed')} "
                  f"aggregate={diagnosis.get('aggregate', 'unverified')}", flush=True)
            print(f"Report run identities: {len(diagnosis.get('matrix', []))}", flush=True)
        print('Release qualification: NOT PERFORMED — not verified',flush=True)
    if operation in ('merge-plan', 'merge', 'merge-status', 'postmerge'):
        return merge_exit(operation, payload)
    if operation=='ci':
        if payload['state']=='CHECKS_FAILED':
            return 1
        # An observed-only or unrecognized state is never a CI success.
        if payload['state']!='REQUIRED_CHECKS_PASSED' or payload.get('checks_qualified') is not True:
            return 2
    if operation in ('push','pr') and (payload['state'].endswith('REQUIRES_APPROVAL') or payload['state']=='PR_RECONCILIATION_REQUIRED'):
        return 2
    return 0


def run_adoption_command(args: Any) -> int:
    """S7 P02 canonical entrypoint for P01's source-bound adoption engine.

    Never calls remote providers, applies an overlay, or modifies a consumer
    worktree. Scaffold writes only a new, exact-tree-bound artifact outside it.
    """
    import subprocess
    from .delivery_adoption import AdoptionError, audit_consumer, scaffold_overlay

    op = str(getattr(args, "delivery_adoption_command", "") or "")
    repo_value = str(getattr(args, "repo", None) or Path.cwd())
    try:
        repo = Path(repo_value).expanduser()
        if op == "audit":
            result = audit_consumer(repo)
        elif op == "scaffold":
            result = scaffold_overlay(
                repo, Path(str(args.payload)).expanduser(),
                Path(str(args.plan)).expanduser(),
                Path(str(args.output)).expanduser(),
                expected_head=str(args.expected_head),
            )
        else:
            raise AdoptionError("Unsupported canonical adoption operation")
    except AdoptionError as exc:
        record_exception(exc)
        print("Devtool adoption: " + str(exc), file=sys.stderr, flush=True)
        return 2
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        # Do not echo arbitrary provider/file content or command-line secrets.
        print("Devtool adoption: local filesystem or Git inspection unavailable ("+
              type(exc).__name__+")", file=sys.stderr, flush=True)
        return 2
    if bool(getattr(args, "json", False) or getattr(args, "_devtool_json", False)):
        print(json.dumps(result, sort_keys=True, indent=2, ensure_ascii=False))
    elif op == "audit":
        print("Devtool adoption: READ_ONLY_AUDIT", flush=True)
        print("Consumer: " + result["repository"] + " " + result["source_sha"], flush=True)
        print("Worktree: " + ("clean" if result["worktree_clean"] else "dirty"), flush=True)
        print("Candidate duplicate launchers: " + str(len(result["candidate_duplicate_launchers"])), flush=True)
        print("Qualification: NOT PERFORMED", flush=True)
    else:
        print("Devtool adoption: SCAFFOLD_CREATED_NOT_APPLIED", flush=True)
        print("Consumer: " + result["repository"] + " " + result["source_sha"], flush=True)
        print("Artifact: " + result["output"], flush=True)
        print("SHA-256: " + result["sha256"], flush=True)
        print("Qualification: NOT PERFORMED", flush=True)
    return 0
