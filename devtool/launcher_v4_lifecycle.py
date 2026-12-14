"""Native v1 lifecycle composition of existing preparation/recovery/apply APIs.

No package code, state journal writes, new recovery engine or retry of a
completed operation. A missing proof or a live operation remains a refusal.
"""
from __future__ import annotations

from copy import copy
from pathlib import Path

from .launcher_v4_package import PROJECT_SCHEMA, require, validate_merge_after_ci
from .native_repository import candidate_worktree, identity
from .native_runtime_preflight import _git, _regular_root
from .native_source_identity import separate
from .host_capabilities import canonical_host_path
from .launcher_validation_contract import deletion_paths


def _child(args, action, **overrides):
    child=copy(args)
    child.action=action
    for name in ('approve_apply','approve_remote','approve_recovery','approve_prepare',
                 'ci24','approve_transition','merge_after_ci','approve_merge','acknowledge_base_race'):
        setattr(child,name,False)
    for name in ('session_id','predecessor','primary','recovery_artifact','recovery_sha256',
                 'preallocation_proof','preallocation_sha256','expected_plan'):
        setattr(child,name,None)
    for name,value in overrides.items(): setattr(child,name,value)
    return child


def operate(args, package):
    validate_merge_after_ci(args)
    from . import launcher_v4_native as native
    from .launcher_v4_recovery import recover_package
    from .delivery_session import inventory
    entry=args.entry or package.current
    manifest,payload=package.native(entry)
    source=manifest['source'];post=package.entry(entry)['post_tree']
    require(package.protocol==PROJECT_SCHEMA and entry==package.current,
            'lifecycle requires current declarative package', code='LIFECYCLE_REQUIRES_CURRENT_DECLARATIVE_PACKAGE')
    require(not args.approve_prepare or (args.primary is not None and args.action=='lifecycle'),
            'preparation approval requires explicit primary repository', code='AUTH_PREPARATION_APPROVAL_REQUIRES_EXPLICIT_PRIMARY_REPOSITORY')
    require(args.action=='lifecycle' or not any((args.approve_apply,args.approve_remote,args.approve_recovery,args.ci24)),
            'diagnosis must be read-only', code='AUTH_DIAGNOSIS_MUST_BE_READ_ONLY')
    require(not any((args.recovery_artifact,args.recovery_sha256,args.preallocation_proof,args.preallocation_sha256,args.session_id)),
            'lifecycle discovers native evidence; use exact legacy recovery route for explicit proof', code='RECOVERY_LIFECYCLE_DISCOVERS_NATIVE_EVIDENCE_USE_EXACT_LEGACY_RECOVERY_ROUTE_FOR')
    runtime=_regular_root(args.runtime,'runtime')
    destination=canonical_host_path(args.repo)
    require(not any(p.is_symlink() for p in (destination,*destination.parents)) and separate(destination,runtime),
            'unsafe target or runtime overlap', code='LIFECYCLE_UNSAFE_TARGET_OR_RUNTIME_OVERLAP')
    primary=_regular_root(args.primary,'primary') if args.primary else None
    if primary is not None:
        require(separate(primary,destination) and separate(primary,runtime),'primary/target/runtime overlap', code='LIFECYCLE_PRIMARY_TARGET_RUNTIME_OVERLAP')
        require(identity(primary,clean=False,branch_required=False)['repository'].casefold()==source['repository'].casefold(),
                'primary repository differs', code='PRIMARY_REPOSITORY_MISMATCH')
    exists=destination.exists()
    candidate_source=None
    if exists:
        destination=_regular_root(destination,'candidate')
        if primary is not None:
            require(_git(primary,'rev-parse','--path-format=absolute','--git-common-dir')==
                    _git(destination,'rev-parse','--path-format=absolute','--git-common-dir'),
                    'target not registered in primary repository', code='CANDIDATE_REGISTRATION_MISMATCH')
        actual=native.current_source(destination,manifest,clean=False)
        require((actual['source_sha']==source['source_sha'] and actual['source_tree']==source['source_tree']) or
                (actual['source_tree']==post and _git(destination,'rev-list','--parents','-n','1','HEAD')==actual['source_sha']+' '+source['source_sha']),
                'candidate outside exact preimage/postimage; never reset or reapply', code='CANDIDATE_SOURCE_MISMATCH')
        candidate_source=actual['source_sha']
        plan={'disposition':'EXISTING_CANDIDATE','mutation_performed':False}
        read_root=destination
    else:
        require(package.kind != 'cumulative',
                'cumulative continuation requires the original registered worktree and native receipts',
                code='HISTORY_CUMULATIVE_RECEIPT_REQUIRED')
        require(primary is not None,'missing target requires explicit primary repository', code='PRIMARY_REQUIRED')
        plan=candidate_worktree(primary,destination,source,approved=False)
        require(plan['disposition'].startswith('CREATE_'),'missing target preparation refused', code='LIFECYCLE_MISSING_TARGET_PREPARATION_REFUSED')
        read_root=primary
    # All package/source/dependency checks precede preparation and recovery.
    require(_git(read_root,'rev-parse',source['source_sha']+'^{tree}')==source['source_tree'],'base tree differs', code='SOURCE_TREE_MISMATCH')
    from .milestone_ledger import review_package
    # Historical preimages without enrollment remain admissible; no writes.
    milestone_review=review_package(read_root,manifest,payload)
    profile=package.profile(entry)
    placement=native.verify_profile_source(read_root,manifest,payload,profile,dependencies=False)
    require(not(args.approve_remote and placement['hosted_modules'] and not args.ci24),
            'hosted deferral requires explicit CI24 observation', code='CI24_OBSERVATION_REQUIRED')
    # A definite fresh application can fail cheaply before expensive post-tree
    # proof. An existing postimage must first be reconciled to a native receipt.
    preflight_probed=not exists or candidate_source==source['source_sha']
    if preflight_probed:
        native.verify_validation_dependencies(profile)
    native.prove_post_tree(read_root,manifest,payload,post)
    native.prove_history(read_root,package)
    # Resolve recovery only via the native, source-bound recovery adapter.
    failure=None
    if exists and args.action=='diagnose':
        from .launcher_v4_failure import observe_failed_apply
        failure=observe_failed_apply(destination,manifest,payload)
    try:
        recovery=recover_package(destination,manifest,payload,post,approved=False) if exists else None
    except (OSError,ValueError,RuntimeError):
        if args.action!='diagnose' or failure is None or failure.get('status')!='NATIVE_FAILURE_OBSERVED':
            raise
        # Historical cause and present recovery readiness are independent.
        return 2,{'apply_failure':failure,'preparation':plan,
                  'recovery':{'status':'BLOCKED','mutation_performed':False,'ready':False},
                  'snapshot_only':True,'runtime':{'commit':args.runtime_commit,'tree':args.runtime_tree}}
    from .ci24_profiles import discover, select, ICERAVEN
    from .ci24_historical import select as historical_select
    from .ci24_receiver import Profile as EvidenceProfile
    from .ci24_producer_transition import verify_package
    historical=None
    if args.ci24 and candidate_source is not None and candidate_source!=source['source_sha']:
        historical=historical_select(read_root,candidate_source,source['repository'])
    provider_source=candidate_source if historical is not None else source['source_sha']
    ci24=discover(read_root,provider_source,source['repository'])
    if args.ci24:
        require(ci24['status']=='REVIEWED_SOURCE','CI24 provider not verified; no delivery or deferral', code='CI24_PROVIDER_UNVERIFIED')
        provider=select(read_root,provider_source,source['repository'])
        if historical is None:
            from .ci24_historical import Profile as HistoricalProfile
            require(not isinstance(provider,HistoricalProfile),'historical review cannot authorize fresh apply', code='LIFECYCLE_HISTORICAL_REVIEW_CANNOT_AUTHORIZE_FRESH_APPLY')
            deleted=deletion_paths(manifest)
            changed=set(payload)|deleted
            if isinstance(provider,EvidenceProfile):
                verify_package(read_root,manifest,payload,provider,deleted,tree=post)
            else:
                require(not changed.intersection(dict(provider.pins)), 'CI24 provider changes require separate review', code='CI24_PROVIDER_DRIFT')
            if provider.id==ICERAVEN.id:
                require(not any(path.startswith('tests/') and path.endswith('.py') for path in changed),
                        'CI24 unittest roster changes require separate review', code='CI24_UNITTEST_ROSTER_CHANGES_REQUIRE_SEPARATE_REVIEW')
    # Committed candidates have an exclusive continuation/adoption route.
    # Preview it only when native recovery has proved the checkout ready;
    # otherwise recovery owns the decision and the final route is rechecked.
    committed_route=None
    cumulative=None
    if exists and recovery and recovery.get('ready') is True:
        from .launcher_v4_cumulative import verify_applied_prefix
        cumulative=verify_applied_prefix(destination,package)
    if exists and candidate_source!=source['source_sha'] and recovery and recovery.get('ready') is True:
        rows=[r for r in inventory(destination) if r.get('head_sha')==candidate_source]
        require(len(rows)<=1,'ambiguous existing native sessions', code='SESSION_AMBIGUOUS')
        if rows:
            record=native.session_for(destination,package,entry,rows[0]['id'])
            committed_route={'operation':'continue','session_id':record['id'],'head_sha':candidate_source}
        else:
            from .launcher_v4_recovery import committed_artifact
            _,digest=committed_artifact(destination,manifest,payload,candidate_source)
            committed_route={'operation':'adopt','artifact_sha256':digest,'head_sha':candidate_source}
    # Only an exact, clean, recovered committed operation may continue without
    # the test interpreter's dependencies. A fresh or ambiguous route retains
    # all existing dependency checks before preparation/recovery/mutation.
    reuse=committed_route is not None
    if not reuse and not preflight_probed:
        native.verify_validation_dependencies(profile)
    placement['local_execution']='existing-committed-receipt' if reuse else 'required-on-apply'
    if reuse:
        placement['committed_evidence']=committed_route
    from .launcher_v4_lifecycle_graph import build_plan, reviewed_ci_policy
    policy=reviewed_ci_policy(read_root,manifest,payload,required=args.approve_remote)
    require(not getattr(args,'merge_after_ci',False) or policy['status']=='REVIEWED_SOURCE',
              'Guarded merge requires committed required CI policy', code='LIFECYCLE_GUARDED_MERGE_REQUIRES_COMMITTED_REQUIRED_CI_POLICY')
    graph=build_plan(args,package,manifest,post,destination,runtime,primary,plan,recovery,placement,ci24,policy,
                     candidate_source=candidate_source,committed_route=committed_route)
    diagnostic={'lifecycle_plan':graph.to_dict(),'ci24_provider':ci24,'preparation':plan,'recovery':recovery,'test_placement':placement,
                'runtime':{'commit':args.runtime_commit,'tree':args.runtime_tree},
                'package_protocol':package.protocol,'snapshot_only':args.action=='diagnose'}
    if milestone_review is not None:
        diagnostic['milestone_ledger']=milestone_review
    if cumulative is not None:
        diagnostic['cumulative']=cumulative
    if args.action=='diagnose':
        if failure is not None: diagnostic['apply_failure']=failure
        return 0,diagnostic
    graph.preflight_permissions()
    # Attach only after graph admission; diagnosis and rejected permissions
    # remain read-only. Use the same existing EXO subscriber as CLI runs.
    from .native_lifecycle_events import lifecycle_observation
    obs = lifecycle_observation(graph, runtime, destination, primary)
    from .lifecycle_live import lifecycle_display, lifecycle_notice
    with lifecycle_display(obs), obs:
        for stage in ('startup','runtime','source','preparation-plan','postimage'):
            obs.observed(stage)
        obs.observed('validation-policy',metadata={'local_selector_count':placement['local_required'],
                     'hosted_module_count':placement['hosted_modules'],
                     'local_execution':placement['local_execution']})
        summary=('Validation: existing committed proof; no local test replay' if reuse else
                 f"Validation: {placement['local_required']} required local selector(s)/check(s) before commit")
        if placement['hosted_modules']:
            summary+=f"; {placement['hosted_modules']} hosted module(s), CI24 acceptance pending"
        if not lifecycle_notice(summary):
            import sys
            print(summary,file=sys.stderr,flush=True)
        if exists:
            obs.observed('recovery-plan')
        obs.observed('ci-policy', status='blocked' if policy['status']=='UNVERIFIED' else 'succeeded',
                     rc=2 if policy['status']=='UNVERIFIED' else 0,
                     metadata={'policy_status':policy['status'], 'provider_status':ci24['status']})
        rc, diagnostic = _execute_plan(args, package, manifest, payload, post, destination,
                                       primary, source, graph, diagnostic, recovery, exists, obs)
        obs.observed('reconcile', status='succeeded' if rc==0 else 'blocked', rc=rc)
        obs.finish(rc)
        diagnostic['execution_ref'] = obs.reference()
        return rc, diagnostic


def _execute_plan(args, package, manifest, payload, post, destination, primary, source, graph,
                  diagnostic, recovery, exists, obs):
    from . import launcher_v4_native as native
    from .launcher_v4_recovery import recover_package
    from .delivery_session import inventory
    if not exists:
        graph.authorize('prepare')
        with obs.boundary('prepare') as complete:
            diagnostic['preparation']=candidate_worktree(primary,destination,source,approved=True)
            complete()
        with obs.boundary('prepared-recovery-check') as complete:
            recovery=recover_package(destination,manifest,payload,post,approved=False)
            complete()
    if recovery and recovery.get('ready') is not True:
        graph.authorize('recover')
        with obs.boundary('recover') as complete:
            diagnostic['recovery']=recover_package(destination,manifest,payload,post,approved=True)
            ready=diagnostic['recovery'].get('ready') is True
            complete(status='succeeded' if ready else 'blocked', rc=0 if ready else 2,
                     metadata={'ready':ready, 'mutation_performed':diagnostic['recovery'].get('mutation_performed') is True})
    with obs.boundary('route') as complete:
        actual=native.current_source(destination,manifest,clean=True)
        graph.confirm_source(actual)
        from .launcher_v4_cumulative import verify_applied_prefix
        prefix=verify_applied_prefix(destination,package)
        if prefix is not None:
            diagnostic['cumulative']=prefix
        complete(metadata={'head_sha':actual['source_sha']})
    if actual['source_sha']==source['source_sha']:
        graph.authorize('apply')
        with obs.boundary('apply') as complete:
            # Existing apply owns all preflight, writes and canonical receipts.
            rc,data=native.execute(_child(args,'apply',approve_apply=True),package)
            require(rc==0,'native apply incomplete; inspect original receipts', code='APPLY_NATIVE_APPLY_INCOMPLETE_INSPECT_ORIGINAL_RECEIPTS')
            session=data['session'];diagnostic['operation']='applied'
            complete()
    else:
        require(actual['source_tree']==post and _git(destination,'rev-list','--parents','-n','1','HEAD')==actual['source_sha']+' '+source['source_sha'],
                'recovered commit outside exact postimage', code='RECOVERY_RECOVERED_COMMIT_OUTSIDE_EXACT_POSTIMAGE')
        rows=[r for r in inventory(destination) if r.get('head_sha')==actual['source_sha']]
        require(len(rows)<=1,'ambiguous existing native sessions', code='SESSION_AMBIGUOUS')
        if rows:
            with obs.boundary('continue') as complete:
                session=native.session_for(destination,package,args.entry or package.current,rows[0]['id'])
                diagnostic['operation']='continued'
                complete()
        else:
            graph.authorize('adopt')
            with obs.boundary('adopt') as complete:
                rc,data=native.execute(_child(args,'adopt',approve_recovery=True),package)
                require(rc==0,'native adoption incomplete', code='RECOVERY_NATIVE_ADOPTION_INCOMPLETE')
                session=data['session'];diagnostic['operation']='adopted'
                complete()
    diagnostic['session']=session
    diagnostic['operation_replayed']=False
    obs.session(session, applied=diagnostic['operation']=='applied')
    if args.approve_remote:
        graph.authorize('deliver')
        rc,data=native.execute(_child(args,'deliver',session_id=session['id'],approve_remote=True,ci24=args.ci24,
                                     merge_after_ci=getattr(args,'merge_after_ci',False),
                                     approve_merge=getattr(args,'approve_merge',False),
                                     acknowledge_base_race=getattr(args,'acknowledge_base_race',False),
                                     expected_plan=getattr(args,'expected_plan',None)),package)
        return rc,{**diagnostic,**data}
    return 0,diagnostic
