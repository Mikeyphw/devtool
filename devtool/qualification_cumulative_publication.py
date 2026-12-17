"""QRE44: resume one exact cumulative candidate through existing delivery/CI.

Local lanes and historical planning are optional. Neither can waive a required
PR workflow. The PR's own complete CI24 run satisfies repository regression;
no manual dispatch is needed. No commit creation or merge is performed here.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import subprocess

from . import delivery_session as ds
from . import delivery_github as gh
from . import delivery_qualification as dq
from . import qualification_lane_scheduler as lanes
from . import qualification_history_adoption as history
from . import qualification_registry as registry
from . import local_source_qualification as q
from . import qualification_composite_admission as composite
from . import source_reuse as s
from .delivery_ci_policy import load_policy, POLICY_PATH
from .github_actions import GitHubActionsClient, GitHubActionsError, resolve_token
from .native_ci_observation import assert_same_run
from .native_runtime_preflight import _git as trusted_git, _git_env, _trusted_git_binary, _origin, NativePreflightError


def require(ok, message):
    if not ok:
        raise ds.DeliverySessionError(message)


def candidate(root, base, base_sha, head_sha, tree):
    root = Path(root).resolve(strict=True)
    item = ds.plan(root, base=base, base_sha=base_sha)
    require(trusted_git(root,'rev-parse','--show-toplevel') == str(root) and
            trusted_git(root,'rev-parse','HEAD') == item['head_sha'] and
            trusted_git(root,'symbolic-ref','--short','HEAD') == item['head'] and
            trusted_git(root,'rev-parse','--absolute-git-dir') == item['git_dir'],
            'Git worktree identity differs')
    for flags in (('--all',),('--push','--all')):
        urls=trusted_git(root,'remote','get-url',*flags,'origin').splitlines()
        require(len(urls)==1 and _origin(urls[0])==item['repository'].casefold(), 'GitHub origin fetch/push identity differs')
    require(item['head'] != base and s.match(s.SHA, base_sha) and s.match(s.SHA, head_sha)
            and s.match(s.SHA, tree) and item['head_sha'] == head_sha
            and trusted_git(root, 'rev-parse', head_sha+'^{tree}') == tree,
            'Cumulative candidate identity differs')
    require(trusted_git(root, 'merge-base', base_sha, head_sha) == base_sha and base_sha != head_sha,
            'Cumulative candidate does not descend from the pinned base')
    require(s.blob(root,base_sha,POLICY_PATH) is not None and s.blob(root,base_sha,POLICY_PATH) == s.blob(root,head_sha,POLICY_PATH),
            'Required workflow policy changed; use the native policy-review path')
    require(not trusted_git(root, 'status', '--porcelain=v1', '--untracked-files=all')
            and all(line[:1].isupper() and line[:1] != 'S' for line in trusted_git(root, 'ls-files', '-v').splitlines()),
            'Cumulative candidate worktree is dirty or has hidden index entries')
    return item


def _records(folder, item, state_root):
    from .xdg import state_roots
    roots = (folder,) if state_root is not None else tuple(r/'delivery'/'sessions' for r in state_roots())
    return ds._scoped_inventory_records(roots, item['repository'], item['head'], limit=ds._MAX_MATCHING_SESSIONS)


def start_or_resume(item, *, state_root=None):
    """Use the native session lock and journal; refuse competing histories."""
    folder = ds._state_root(state_root)
    with ds._locked(folder):
        records = _records(folder, item, state_root)
        if records:
            require(len(records) == 1, 'Multiple delivery journals for this branch; reconcile first')
            old = records[0]
            require(all(old.get(k) == item.get(k) for k in (
                'repo_root', 'git_dir', 'repository', 'head_repository', 'base_repository',
                'head', 'base', 'base_sha', 'head_sha', 'overlay')) and 'reviewed_merge' not in old,
                'Existing branch journal differs; use native successor reconciliation')
            return ds._public(old)
        record = ds._new_session_record(item)
        path = ds._path(folder, record['id'])
        require(not path.exists() and not path.is_symlink(), 'Session identity collision')
        ds._write(path, record)
        return ds._public(record)


def local_evidence(plan, item, tree):
    if plan is None:
        return {'state':'NOT_REQUESTED'}
    jobs, _, _ = lanes.prepare(plan)
    for root, review_path, pin, graph_path, *_ in jobs.values():
        review, *_ = composite._review(root, review_path, pin, graph_path)
        require(review['repository'].casefold() == item['repository'].casefold() and
                review['source'] == item['head_sha'] and review['source_tree'] == tree,
                'Publication lane does not qualify the cumulative candidate')
    result = lanes.execute(plan)
    require(set(result['lanes']) == set(jobs) and result['complete'], 'Cumulative local lanes incomplete')
    for row in result['lanes'].values():
        proof = row.get('report') or {}
        require(row['state'] == 'PASS' and proof.get('reviewed_coverage_complete') is True and
                proof.get('source') == item['head_sha'] and proof.get('source_tree') == tree and
                proof.get('repository','').casefold() == item['repository'].casefold(),
                'Cumulative lane evidence differs')
    return {'state':'VERIFIED','report':result}


def historical_plan(root, client, store, selection, item):
    if selection is None:
        return {'state':'NOT_REQUESTED'}
    # QRE34 currently reads the published branch context. Base history is useful
    # for planning, never evidence that the unpublished successor has passed.
    require(selection.get('repository','').casefold() == item['repository'].casefold() and
            selection.get('branch') == item['base'] and selection.get('review_head') == item['base_sha'],
            'Historical planning must select the exact published base')
    report = history.plan(root, client, store, selection)
    require(report['review_head'] == item['base_sha'] and report['qualification_conferred'] is False and
            report['skip_authorized'] is False, 'Invalid historical planning scope')
    return {'state':'BASE_HISTORY_ADVISORY','report':report}


def pr_ci24(client, item, live_pr, merge, policy, ci):
    """Reuse CI24 coverage reader for the exact policy-required PR run."""
    result = {'state':'NOT_VERIFIED','passed':False,'scope':'repository_regression'}
    try:
        workflow = client.workflow(item['repository'], dq._WORKFLOW_FILE)
        wid = policy.workflow_ids.get(dq._WORKFLOW_NAME)
        require(wid is not None and workflow.get('id') == wid and workflow.get('name') == dq._WORKFLOW_NAME
                and workflow.get('path') == dq._WORKFLOW_PATH and workflow.get('state') == 'active',
                'CI24 workflow identity differs')
        rows = [r for r in ci['runs'] if r.get('name') == dq._WORKFLOW_NAME]
        require(len(rows) == 1, 'CI24 required run missing or ambiguous')
        row = rows[0]; rid, attempt = row['id'], row['attempt']
        run = client.get_run(item['repository'], rid)
        require(type(attempt) is int and attempt > 0 and run.get('run_attempt') == attempt and
                run.get('event') == 'pull_request' and run.get('workflow_id') == wid and
                run.get('status') == 'completed' and run.get('conclusion') == 'success' and
                gh._ci_candidate(run, item, live_pr, merge) == row,
                'Current required CI24 run differs')
        # Only the exact head-bound workflow can supply this regression scope.
        # Devtool's CI24 PR path explicitly checks out the PR head (not merge).
        source = ds._git(Path(item['repo_root']), 'show', item['head_sha']+':'+dq._WORKFLOW_PATH)
        require(source == ds._git(Path(item['repo_root']), 'show', item['base_sha']+':'+dq._WORKFLOW_PATH) and
                'ref: ${{ github.event.pull_request.head.sha || github.sha }}' in source and
                '--shards 24 --artifacts artifacts --out out/summary' in source,
                'CI24 head checkout or aggregate contract changed')
        jobs = client.run_attempt_jobs(item['repository'], rid, attempt)
        result = dq._ci24_coverage(client, item, item['repository'], rid, attempt, workflow, jobs)
        assert_same_run(run, client.get_run(item['repository'], rid))
        return {**result,'event':'pull_request','manual_dispatch_required':False}
    except (ds.DeliverySessionError, GitHubActionsError, OSError, ValueError, TypeError, KeyError, AttributeError):
        return {'state':'PR_CI24_REVERIFICATION_BLOCKED','passed':False,'scope':'repository_regression'}


def reconcile(root, client, *, base, base_sha, head_sha, tree, publish=False,
              lane_plan=None, historical_selection=None, store=None, state_root=None,
              title='', body='', checks=1, auth='auto'):
    root = Path(root).resolve(strict=True)
    item = candidate(root, base, base_sha, head_sha, tree)
    require(gh._remote_head(client, item['repository'], base) == base_sha, 'Published base moved')
    policy = load_policy(root, expected_repository=item['repository'], expected_base=base)
    local = local_evidence(lane_plan, item, tree)
    historical = historical_plan(root, client, store, historical_selection, item)
    require(candidate(root, base, base_sha, head_sha, tree) == item and
            gh._remote_head(client, item['repository'], base) == base_sha and
            load_policy(root, expected_repository=item['repository'], expected_base=base) == policy,
            'Candidate or required policy changed during preparation')
    result = {'schema':'devtool.cumulative-publication.v1','repository':item['repository'],
              'head_sha':head_sha,'source_tree':tree,'base_sha':base_sha,'local':local,
              'history':historical,'required_workflows':policy.workflow_ids,
              'dispatch_performed':False,'merge_performed':False,'release_qualified':False}
    if not publish:
        # Plan does not start sessions or create remote objects.
        return {**result,'state':'PLANNED'}
    # Include closed PRs so a vanished or previously closed branch cannot
    # become permission to create another PR. Native PR handles open adoption.
    inventory = gh.pull_requests(client,item['repository'],item['head'],base,inventory_state='all')
    require(len(inventory)<=1 and all(gh._pr_match(r,item['repository'],item['head'],base,head_sha,base_sha=base_sha) is not None
                                   for r in inventory), 'Existing PR history conflicts; no publication')
    saved = start_or_resume(item,state_root=state_root); sid = saved['id']
    result['session_id'] = sid
    # Native mutation intents prevent replay after an ambiguous outcome.
    def exact_push(repo, branch):
        require(candidate(Path(repo),base,base_sha,head_sha,tree)==item and branch==item['head'],
                'Local source changed before native push')
        return subprocess.run([_trusted_git_binary(),'-c','push.followTags=false','-c','remote.origin.mirror=false',
                               '-C',repo,'push','--porcelain','--no-follow-tags','origin',head_sha+':refs/heads/'+branch],
                              capture_output=True,text=True,timeout=150,env=_git_env())
    push = gh.push(sid, yes=True, state_root=state_root, auth=auth, git_push=exact_push)
    require(push['state'] == 'PUSH_VERIFIED', 'Native push not verified')
    pr = gh.pr(sid, yes=True, title=title, body=body, state_root=state_root, client=client, auth=auth,
               all_state_history=True)
    require(pr['state'] == 'PR_VERIFIED', 'Native PR not verified')
    def guard():
        require(candidate(root, base, base_sha, head_sha, tree) == item and
                gh._remote_head(client,item['repository'],base) == base_sha and
                load_policy(root,expected_repository=item['repository'],expected_base=base) == policy,
                'Current source, base or policy changed')
    ci = gh.observe_ci(sid, required=policy.names, workflow_ids=policy.workflow_ids,
                      required_event='pull_request',policy_sha256=policy.sha256,policy_guard=guard,
                      strict_registration=True,client=client,state_root=state_root,checks=checks,auth=auth)
    result.update(push=push,pr=pr,ci=ci)
    saved = ds.status(sid,state_root=state_root)
    live, merge = dq._live_pr(client,saved)
    required = dq._required_ci(client,saved,live,merge)
    regression = pr_ci24(client,saved,live,merge,policy,ci) if required['passed'] else {'state':'REQUIRED_CI_PENDING','passed':False}
    if required['passed'] and regression['passed']:
        required = dq._required_ci(client,saved,live,merge)
    guard()
    require(dq._live_pr(client,saved)==(live,merge), 'PR changed during final qualification')
    result.update(required_delivery_ci=required,repository_regression=regression)
    return {**result,'state':'PREMERGE_CI_PASSED' if required['passed'] and regression['passed'] else 'PUBLISHED_HOSTED_PENDING_OR_FAILED'}


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--repo',type=Path,required=True); ap.add_argument('--base',default='main')
    for name in ('base-sha','head-sha','tree'):
        ap.add_argument('--'+name,required=True)
    ap.add_argument('--publish',action='store_true'); ap.add_argument('--title',default=''); ap.add_argument('--body',default='')
    ap.add_argument('--checks',type=int,default=1); ap.add_argument('--auth',choices=('auto','env','gh'),default='auto')
    for name in ('lanes','history'):
        ap.add_argument('--'+name,type=Path); ap.add_argument('--'+name+'-sha256')
    ap.add_argument('--registry',type=Path)
    a=ap.parse_args(argv)
    try:
        require(1<=a.checks<=60, 'Invalid CI polling budget')
        require(bool(a.lanes)==bool(a.lanes_sha256) and bool(a.history)==bool(a.history_sha256) and
                (a.registry is None or a.history is not None),'Provide pinned optional input files')
        token,_=resolve_token(a.auth); client=GitHubActionsClient(token)
        result=reconcile(a.repo,client,base=a.base,base_sha=a.base_sha,head_sha=a.head_sha,tree=a.tree,
                         publish=a.publish,title=a.title,body=a.body,checks=a.checks,auth=a.auth,
                         lane_plan=q.load(a.lanes.absolute(),a.lanes_sha256) if a.lanes else None,
                         historical_selection=q.load(a.history.absolute(),a.history_sha256) if a.history else None,
                         store=registry.Registry(a.registry) if a.registry else None)
        print(json.dumps(result,sort_keys=True)); return 0 if result['state'] in ('PLANNED','PREMERGE_CI_PASSED') else 3
    except KeyboardInterrupt:
        print(json.dumps({'state':'INTERRUPTED','reason':'Resume exact candidate; native mutation intents remain'})); return 130
    except (ds.DeliverySessionError,GitHubActionsError, NativePreflightError, OSError, ValueError, TypeError, KeyError, q.Refusal,
            lanes.scheduler.WorkflowScheduleError) + composite.guest.ERRORS + s.ERRORS as exc:
        print(json.dumps({'state':'REFUSED','reason':str(exc)})); return 2


if __name__=='__main__':
    signal.signal(signal.SIGTERM, lanes._interrupt)
    raise SystemExit(main())
