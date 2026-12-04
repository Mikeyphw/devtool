"""Native v1 lifecycle composition of existing preparation/recovery/apply APIs.

No package code, state journal writes, new recovery engine or retry of a
completed operation. A missing proof or a live operation remains a refusal.
"""
from __future__ import annotations

from copy import copy
from pathlib import Path

from .launcher_v4_package import PROJECT_SCHEMA, require
from .native_repository import candidate_worktree, identity
from .native_runtime_preflight import _git, _regular_root
from .native_source_identity import separate
from .host_capabilities import canonical_host_path


def _child(args, action, **overrides):
    child=copy(args)
    child.action=action
    for name in ('approve_apply','approve_remote','approve_recovery','approve_prepare',
                 'ci24','approve_transition'):
        setattr(child,name,False)
    for name in ('session_id','predecessor','primary','recovery_artifact','recovery_sha256',
                 'preallocation_proof','preallocation_sha256'):
        setattr(child,name,None)
    for name,value in overrides.items(): setattr(child,name,value)
    return child


def operate(args, package):
    from . import launcher_v4_native as native
    from .launcher_v4_recovery import recover_package
    from .delivery_session import inventory
    entry=args.entry or package.current
    manifest,payload=package.native(entry)
    source=manifest['source'];post=package.entry(entry)['post_tree']
    require(package.protocol==PROJECT_SCHEMA and entry==package.current,
            'lifecycle requires current declarative package')
    require(not args.approve_prepare or (args.primary is not None and args.action=='lifecycle'),
            'preparation approval requires explicit primary repository')
    require(args.action=='lifecycle' or not any((args.approve_apply,args.approve_remote,args.approve_recovery,args.ci24)),
            'diagnosis must be read-only')
    require(not any((args.recovery_artifact,args.recovery_sha256,args.preallocation_proof,args.preallocation_sha256,args.session_id)),
            'lifecycle discovers native evidence; use exact legacy recovery route for explicit proof')
    runtime=_regular_root(args.runtime,'runtime')
    destination=canonical_host_path(args.repo)
    require(not any(p.is_symlink() for p in (destination,*destination.parents)) and separate(destination,runtime),
            'unsafe target or runtime overlap')
    primary=_regular_root(args.primary,'primary') if args.primary else None
    if primary is not None:
        require(separate(primary,destination) and separate(primary,runtime),'primary/target/runtime overlap')
        require(identity(primary,clean=False,branch_required=False)['repository'].casefold()==source['repository'].casefold(),
                'primary repository differs')
    exists=destination.exists()
    candidate_source=None
    if exists:
        destination=_regular_root(destination,'candidate')
        if primary is not None:
            require(_git(primary,'rev-parse','--path-format=absolute','--git-common-dir')==
                    _git(destination,'rev-parse','--path-format=absolute','--git-common-dir'),
                    'target not registered in primary repository')
        actual=native.current_source(destination,manifest,clean=False)
        require((actual['source_sha']==source['source_sha'] and actual['source_tree']==source['source_tree']) or
                (actual['source_tree']==post and _git(destination,'rev-list','--parents','-n','1','HEAD')==actual['source_sha']+' '+source['source_sha']),
                'candidate outside exact preimage/postimage; never reset or reapply')
        candidate_source=actual['source_sha']
        plan={'disposition':'EXISTING_CANDIDATE','mutation_performed':False}
        read_root=destination
    else:
        require(primary is not None,'missing target requires explicit primary repository')
        plan=candidate_worktree(primary,destination,source,approved=False)
        require(plan['disposition'].startswith('CREATE_'),'missing target preparation refused')
        read_root=primary
    # All package/source/dependency checks precede preparation and recovery.
    require(_git(read_root,'rev-parse',source['source_sha']+'^{tree}')==source['source_tree'],'base tree differs')
    native.prove_post_tree(read_root,manifest,payload,post)
    native.prove_history(read_root,package)
    placement=native.verify_profile_source(read_root,manifest,payload,package.profile(entry),dependencies=True)
    require(not(args.approve_remote and placement['hosted_modules'] and not args.ci24),
            'hosted deferral requires explicit CI24 observation')
    # Resolve recovery only via the native, source-bound recovery adapter.
    recovery=recover_package(destination,manifest,payload,post,approved=False) if exists else None
    from .ci24_profiles import discover, select, ICERAVEN
    from .ci24_historical import select as historical_select
    from .ci24_receiver import Profile as EvidenceProfile, validate_transition
    historical=None
    if args.ci24 and candidate_source is not None and candidate_source!=source['source_sha']:
        historical=historical_select(read_root,candidate_source,source['repository'])
    provider_source=candidate_source if historical is not None else source['source_sha']
    ci24=discover(read_root,provider_source,source['repository'])
    if args.ci24:
        require(ci24['status']=='REVIEWED_SOURCE','CI24 provider not verified; no delivery or deferral')
        provider=select(read_root,provider_source,source['repository'])
        if historical is None:
            from .ci24_historical import Profile as HistoricalProfile
            require(not isinstance(provider,HistoricalProfile),'historical review cannot authorize fresh apply')
            require(not set(payload).intersection(dict(provider.pins)), 'CI24 provider changes require separate review')
            if isinstance(provider,EvidenceProfile): validate_transition(read_root,source['source_sha'],provider,payload)
            if provider.id==ICERAVEN.id:
                require(not any(path.startswith('tests/') and path.endswith('.py') for path in payload),
                        'CI24 unittest roster changes require separate review')
    # Committed candidates have an exclusive continuation/adoption route.
    # Preview it only when native recovery has proved the checkout ready;
    # otherwise recovery owns the decision and the final route is rechecked.
    committed_route=None
    if exists and candidate_source!=source['source_sha'] and recovery and recovery.get('ready') is True:
        rows=[r for r in inventory(destination) if r.get('head_sha')==candidate_source]
        require(len(rows)<=1,'ambiguous existing native sessions')
        if rows:
            record=native.session_for(destination,package,entry,rows[0]['id'])
            committed_route={'operation':'continue','session_id':record['id'],'head_sha':candidate_source}
        else:
            from .launcher_v4_recovery import committed_artifact
            _,digest=committed_artifact(destination,manifest,payload,candidate_source)
            committed_route={'operation':'adopt','artifact_sha256':digest,'head_sha':candidate_source}
    from .launcher_v4_lifecycle_graph import build_plan, reviewed_ci_policy
    policy=reviewed_ci_policy(read_root,manifest,payload,required=args.approve_remote)
    graph=build_plan(args,package,manifest,post,destination,runtime,primary,plan,recovery,placement,ci24,policy,
                     candidate_source=candidate_source,committed_route=committed_route)
    diagnostic={'lifecycle_plan':graph.to_dict(),'ci24_provider':ci24,'preparation':plan,'recovery':recovery,'test_placement':placement,
                'runtime':{'commit':args.runtime_commit,'tree':args.runtime_tree},
                'package_protocol':package.protocol,'snapshot_only':args.action=='diagnose'}
    if args.action=='diagnose': return 0,diagnostic
    graph.preflight_permissions()
    # Attach only after graph admission; diagnosis and rejected permissions
    # remain read-only. Use the same existing EXO subscriber as CLI runs.
    from .native_lifecycle_events import LifecycleObservation
    from .launcher_contract_v3 import safe_env
    from .xdg import state_dir
    obs = LifecycleObservation(graph)
    try:
        env = safe_env(devtool_root=runtime, target_root=destination)
        root = state_dir(env)
        projection_root = Path(env.get('DEVTOOL_EXECUTION_PROJECTION_DIR') or env.get('DEVTOOL_EXEC_PROJECTION_DIR') or root/'execution').expanduser()
        history = Path(env.get('DEVTOOL_EXECUTION_HISTORY_DIR') or env.get('DEVTOOL_EXEC_HISTORY_DIR') or root/'history').expanduser()
        # Never write into a protected source root or follow a symlink.
        protected = tuple(p for p in (destination, runtime, primary) if p is not None)
        def safe_directory(path):
            return (path.is_absolute() and not any(p.is_symlink() for p in (path, *path.parents))
                    and all(separate(path, p) for p in protected))
        if safe_directory(projection_root) and safe_directory(history):
            from .core.execution_subscribers import ExecutionProjectionSubscriber
            obs.directory = projection_root / obs.run_id
            obs.subscriber = ExecutionProjectionSubscriber(store=obs.bus.execution_store, run_id=obs.run_id,
                                                            directory=obs.directory, history_directory=history)
        else:
            obs.degraded = True
    except Exception:
        obs.degraded = True
    from .lifecycle_live import lifecycle_display
    with lifecycle_display(obs), obs:
        for stage in ('startup','runtime','source','preparation-plan','postimage','validation-policy'):
            obs.observed(stage)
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
        complete(metadata={'head_sha':actual['source_sha']})
    if actual['source_sha']==source['source_sha']:
        graph.authorize('apply')
        with obs.boundary('apply') as complete:
            # Existing apply owns all preflight, writes and canonical receipts.
            rc,data=native.execute(_child(args,'apply',approve_apply=True),package)
            require(rc==0,'native apply incomplete; inspect original receipts')
            session=data['session'];diagnostic['operation']='applied'
            complete()
    else:
        require(actual['source_tree']==post and _git(destination,'rev-list','--parents','-n','1','HEAD')==actual['source_sha']+' '+source['source_sha'],
                'recovered commit outside exact postimage')
        rows=[r for r in inventory(destination) if r.get('head_sha')==actual['source_sha']]
        require(len(rows)<=1,'ambiguous existing native sessions')
        if rows:
            with obs.boundary('continue') as complete:
                session=native.session_for(destination,package,args.entry or package.current,rows[0]['id'])
                diagnostic['operation']='continued'
                complete()
        else:
            graph.authorize('adopt')
            with obs.boundary('adopt') as complete:
                rc,data=native.execute(_child(args,'adopt',approve_recovery=True),package)
                require(rc==0,'native adoption incomplete')
                session=data['session'];diagnostic['operation']='adopted'
                complete()
    diagnostic['session']=session
    diagnostic['operation_replayed']=False
    obs.session(session, applied=diagnostic['operation']=='applied')
    if args.approve_remote:
        graph.authorize('deliver')
        rc,data=native.execute(_child(args,'deliver',session_id=session['id'],approve_remote=True,ci24=args.ci24),package)
        return rc,{**diagnostic,**data}
    return 0,diagnostic
