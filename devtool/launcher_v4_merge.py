"""Reviewed-merge carrier lifecycle; native Git/session authorities remain sole writers."""
from __future__ import annotations

from pathlib import Path
import tempfile

from . import launcher_v4_package as p, launcher_contract_v3 as v3
from . import native_merge_delivery as merge, delivery_session as sessions
from . import reviewed_merge_successor as successor
from . import launcher_v4_native as native
from .native_runtime_preflight import attest_runtime, _git, _regular_root
from .native_repository import candidate_worktree, identity
from .native_source_identity import separate
from .native_interfaces import bound_session, execution_inventory
from .host_capabilities import canonical_host_path
from .launcher_v4_lifecycle_graph import reviewed_ci_policy, LifecyclePlan
from .core.execution_contract import NodeId
from .models import WorkflowStepRef
from .workflow_graph import ExecutionGraph, WorkflowNode


SESSION_ROUTES = {'status','report','resume','deliver','ci','ci24'}
MUTATION_ROUTES = {'lifecycle','deliver','ci','ci24'}
READ_ROUTES = {'diagnose','check','inventory','policy','capabilities','qualification','recovery-plan'}


def _authorization(args):
    p.validate_merge_after_ci(args)
    action=args.action
    p.require(action in SESSION_ROUTES|MUTATION_ROUTES|READ_ROUTES,'reviewed merge uses lifecycle, not overlay mutation routes', code='AUTH_REVIEWED_MERGE_USES_LIFECYCLE_NOT_OVERLAY_MUTATION_ROUTES')
    p.require((action in SESSION_ROUTES)==bool(args.session_id),'exact native session id required only on session routes', code='SESSION_ROUTE_ID_REQUIRED')
    p.require(not args.approve_apply or action=='lifecycle','unexpected apply approval', code='AUTH_UNEXPECTED_APPLY_APPROVAL')
    p.require(not args.approve_prepare or (action=='lifecycle' and args.approve_apply and args.primary is not None),'preparation requires apply and explicit primary', code='AUTH_PREPARATION_REQUIRES_APPLY_AND_EXPLICIT_PRIMARY')
    p.require(not args.approve_recovery or action=='lifecycle','unexpected recovery approval', code='AUTH_UNEXPECTED_RECOVERY_APPROVAL')
    p.require(not args.approve_remote or action in ('lifecycle','deliver'),'unexpected remote approval', code='AUTH_UNEXPECTED_REMOTE_APPROVAL')
    p.require(action!='deliver' or args.approve_remote,'explicit remote approval required', code='REMOTE_APPROVAL_REQUIRED')
    p.require(not args.ci24 or (args.approve_remote and action in ('lifecycle','deliver')),'CI24 continuation requires remote delivery approval', code='AUTH_CI24_CONTINUATION_REQUIRES_REMOTE_DELIVERY_APPROVAL')
    p.require(not any((args.recovery_artifact,args.recovery_sha256,args.preallocation_proof,args.preallocation_sha256,args.predecessor,args.approve_transition)),
              'overlay recovery and transitions cannot operate on reviewed merges', code='AUTH_OVERLAY_RECOVERY_AND_TRANSITIONS_CANNOT_OPERATE_ON_REVIEWED_MERGES')
    p.require(not args.primary or action in ('lifecycle','diagnose'),'unexpected primary repository', code='AUTH_UNEXPECTED_PRIMARY_REPOSITORY')
    p.require(1<=args.checks<=60 and 1<=args.interval<=120 and 1<=args.ci24_checks<=960,'invalid polling bounds', code='AUTH_INVALID_POLLING_BOUNDS')


def _manifest(descriptor):
    binding=descriptor['binding']
    # Projection for existing native delivery functions, not a v3 overlay manifest.
    return {'source':{**p.merge_source(binding),'source_sha':binding['merge_commit'],'source_tree':binding['merge_tree']},
            'devtool':descriptor['devtool'],'delivery':descriptor['delivery']}


def _pins(binding):
    return {'repository':binding['repository'],'branch':binding['branch'],
            'source_sha':binding['merge_commit'],'source_tree':binding['merge_tree']}


def _base(root,binding):
    actual=identity(root,clean=False,branch_required=False)
    p.require(actual['repository'].casefold()==binding['repository'].casefold(),'merge source origin differs', code='MERGE_SOURCE_ORIGIN_DIFFERS')
    p.require(_git(root,'rev-parse',binding['base_commit']+'^{tree}')==binding['base_tree'],'reviewed base tree differs', code='MERGE_REVIEWED_BASE_TREE_DIFFERS')
    # Local main and any known remote tracking ref cannot contradict the reviewed base.
    for ref in ('refs/heads/'+binding['base_branch'],'refs/remotes/origin/'+binding['base_branch']):
        rows=_git(root,'for-each-ref','--format=%(refname) %(objectname)',ref).splitlines()
        exact=[x.split(' ',1)[1] for x in rows if x.startswith(ref+' ')]
        p.require(not exact or exact==[binding['base_commit']],'reviewed merge base has advanced; no replay', code='MERGE_REVIEWED_MERGE_BASE_HAS_ADVANCED_NO_REPLAY')


def _session(repo,binding,sid,*,receipt=False):
    record=bound_session(repo,sid,receipt=receipt)
    if successor.selected(binding):
        current=successor.preview(repo,binding)
        p.require(current is not None and current['id']==sid,'session is not the exact reviewed successor generation', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    p.require(record.get('reviewed_merge')==binding and record.get('head_sha')==binding['merge_commit']
              and record.get('base_sha')==binding['base_commit'] and record.get('base')==binding['base_branch']
              and record.get('head')==binding['branch'] and record.get('overlay') is None
              and str(record.get('repository','')).casefold()==binding['repository'].casefold()
              and str(record.get('head_repository','')).casefold()==binding['repository'].casefold()
              and str(record.get('base_repository','')).casefold()==binding['repository'].casefold(),
              'session does not bind reviewed merge', code='SESSION_DOES_NOT_BIND_REVIEWED_MERGE')
    return record


def _session_preview(repo,binding):
    if successor.selected(binding):
        return successor.preview(repo,binding)
    rows=sessions.inventory(repo)
    p.require(len(rows)<=1,'ambiguous existing native sessions', code='SESSION_AMBIGUOUS')
    if rows:
        return _session(repo,binding,rows[0]['id'])
    sessions.plan(repo,base=binding['base_branch'],head=binding['branch'],base_sha=binding['base_commit'],reviewed_merge=binding)
    return None


def _provider(root,binding,requested):
    from .ci24_profiles import discover,select,bind
    from .ci24_historical import Profile as HistoricalProfile
    result=discover(root,binding['merge_commit'],binding['repository'])
    if requested:
        p.require(result['status']=='REVIEWED_SOURCE','CI24 provider not verified; no delivery or deferral', code='CI24_PROVIDER_UNVERIFIED')
        profile=select(root,binding['merge_commit'],binding['repository'])
        p.require(not isinstance(profile,HistoricalProfile),'historical observation cannot authorize fresh merge publication', code='CI24_HISTORICAL_OBSERVATION_CANNOT_AUTHORIZE_FRESH_MERGE_PUBLICATION')
        bind(root,binding['merge_commit'],profile)
    return result


def _graph(args,package,descriptor,*,missing,existing,policy,provider):
    b=descriptor['binding'];source=p.merge_source(b)
    binding={**source,'expected_post_tree':b['merge_tree'],'merge_commit':b['merge_commit'],
             'runtime_sha':args.runtime_commit,'runtime_tree':args.runtime_tree,'package_sha256':package.digest,
             'bundle_sha256':descriptor['bundle_sha256'],'package_protocol':package.protocol,
             'target_binding':p.sha(str(args.repo).encode())}
    root='merge-lifecycle-'+p.sha(p.canonical(binding))[:24]
    stages=[('startup',(),True,'launcher_v4.run_native'),('runtime',('startup',),True,'attest_runtime'),
            ('source',('runtime',),True,'native_merge_delivery.reviewed_bundle_objects'),
            ('ci-policy',('source',),True,'delivery_ci_policy/ci24_profiles'),
            ('prepare',('ci-policy',),missing,'native_merge_delivery.prepare'),
            ('route',('prepare',),True,'native_merge_delivery.verify_checkout'),
            ('continue',('route',),existing,'delivery_session.inventory'),
            ('session',('route','continue'),True,'delivery_session.start/status'),
            ('remote-policy',('session',),args.approve_remote,'delivery_ci_policy.load_policy'),
            ('deliver',('remote-policy',),args.approve_remote,'delivery_session.push/pr'),
            ('required-ci',('deliver',),args.approve_remote and policy['status']=='REVIEWED_SOURCE','delivery_session.ci'),
            ('ci24',('required-ci',),args.ci24,'qualification_workflows.ci24_track'),
            ('reconcile',('session','required-ci','ci24'),True,'native reviewed merge readback')]
    if getattr(args,'merge_after_ci',False):
        stages.insert(-1,('guarded-merge',('session','required-ci','ci24'),True,'delivery_merge_after_ci / delivery_pr_merge'))
        final=stages[-1];stages[-1]=(final[0],(*final[1],'guarded-merge'),*final[2:])
    ids={name:str(NodeId.dynamic(parent_id=root,kind='stage',key=name)) for name,*_ in stages}
    nodes=tuple(WorkflowNode(ids[name],root,'native-lifecycle',i,
                WorkflowStepRef(raw=name,kind='native-boundary',name=name,step_id=name),tuple(ids[d] for d in deps),
                {'authority':authority,'applicability':'selected' if selected else 'not-selected',
                 'scheduler_eligible':False,'parallel_eligible':False}) for i,(name,deps,selected,authority) in enumerate(stages))
    permissions={'preparation':args.approve_prepare,'application':args.approve_apply,'recovery':args.approve_recovery,'remote_delivery':args.approve_remote,'ci24_dispatch':False}
    if getattr(args,'merge_after_ci',False):
        permissions['guarded_merge_approval']=bool(getattr(args,'approve_merge',False))
    return LifecyclePlan(ExecutionGraph(root,'native-lifecycle',nodes),binding,permissions,
                         {'snapshot_only':args.action=='diagnose','recovery_required':not missing and not existing,'candidate_source':b['merge_commit'] if not missing else None,'preparation':('ADVANCE_REVIEWED_SUCCESSOR' if successor.selected(b) else 'CREATE_REVIEWED_MERGE') if missing else 'MATCHING',
                          'operation':'continue' if existing else 'admit-reviewed-successor' if successor.selected(b) else 'admit-reviewed-merge','remote_selected':args.approve_remote,
                          'ci24_observation_selected':args.ci24},
                         {'required_ci':policy,'ci24':provider,'source':'VERIFIED_PREFLIGHT','package':'VERIFIED_INPUT',
                          'native_local':'PENDING','owner_native':'PENDING','device':'PENDING','release':'PENDING'})


def _deliver(args,repo,runtime,manifest,binding,sid):
    from .native_lifecycle_events import boundary
    merge.verify_checkout(repo,binding)
    _base(repo,binding)
    _provider(repo,binding,args.ci24)
    v3.runtime_probe(repo,runtime,manifest)
    with boundary('remote-policy') as done:
        policy=v3.required_ci_preflight(repo,runtime,manifest)
        p.require(not getattr(args,'merge_after_ci',False) or policy is not None,
                  'Guarded merge requires committed required CI policy', code='MERGE_GUARDED_MERGE_REQUIRES_COMMITTED_REQUIRED_CI_POLICY')
        done(metadata={'policy_present':policy is not None})
    from .delivery_merge_after_ci import existing, resumed_observation, skip_delivery
    record=_session(repo,binding,sid)
    resumed=existing(repo,sid,args)
    if resumed is not None:
        rc,observation=resumed_observation(resumed)
        return rc,{'session':_session(repo,binding,sid),'observation':observation}
    with boundary('deliver') as done:
        if not skip_delivery(record,args):
            v3.push_pr(repo,runtime,manifest,sid)
        native.verify_remote_session(repo,sid)
        done(metadata={'session_id':sid,'head_sha':binding['merge_commit']})
    rc,observation=native._watch(repo,runtime,manifest,sid,args)
    return rc,{'session':_session(repo,binding,sid),'observation':observation}


def execute_merge(args,package):
    _authorization(args)
    descriptor,bundle=package.merge(args.entry); b=descriptor['binding'];manifest=_manifest(descriptor)
    action=args.action;runtime=_regular_root(args.runtime,'native runtime');repo=canonical_host_path(args.repo)
    p.require(separate(repo,runtime),'native runtime overlaps target', code='MERGE_NATIVE_RUNTIME_OVERLAPS_TARGET')
    attested=attest_runtime(runtime,descriptor['devtool']['runtime_compatibility'],mutation=action in MUTATION_ROUTES)
    p.require(attested.commit==args.runtime_commit and attested.tree==args.runtime_tree,'authorized native runtime changed', code='RUNTIME_PIN_MISMATCH')
    pin=descriptor['devtool']
    p.require(_git(runtime,'rev-parse',pin['source_sha']+'^{tree}')==pin['source_tree'] and
              _git(runtime,'rev-parse',pin['source_sha']+':devtool/launcher_contract_v3.py')==pin['module_blob'] and
              _git(runtime,'rev-parse',pin['source_sha']+':devtool/core_cli_schema.json')==pin['schema_blob'],'original runtime provenance differs', code='RUNTIME_PROVENANCE_MISMATCH')
    from .execution_identity import bind_runtime
    from .partition_publication import require_runtime_reader
    bind_runtime(attested)
    if action not in ('diagnose','lifecycle'):
        merge.verify_checkout(repo,b)
        require_runtime_reader(repo,b,runtime,attested.commit)
        if action=='inventory':return 0,execution_inventory(repo)
        if action=='capabilities':
            from .host_capabilities import observe
            return 0,observe()
        if action=='qualification':
            from .qualification_workflows import qualify_status
            return 0,qualify_status(repo)
        if action=='recovery-plan':return 0,{'reviewed_merge':b,'session':_session_preview(repo,b),'snapshot_only':True,'route':'lifecycle'}
        if action in ('check','policy'):
            policy=reviewed_ci_policy(repo,manifest,{},required=False)
            return 0,{'source':merge.verify_checkout(repo,b),'reviewed_merge':b,'required_ci':policy,'ci24_provider':_provider(repo,b,False),'snapshot_only':True}
        row=_session(repo,b,args.session_id,receipt=action=='report')
        if action in ('status','report'):return 0,row
        if action=='resume':return 0,sessions.resume(args.session_id)
        p.require(row.get('source_binding')=='matching','native merge session source drift', code='MERGE_NATIVE_MERGE_SESSION_SOURCE_DRIFT')
        if action=='deliver':return _deliver(args,repo,runtime,manifest,b,args.session_id)
        if action=='ci24':return native._ci24(repo,args.session_id,args)
        policy=v3.required_ci_preflight(repo,runtime,manifest)
        rc=3 if policy is None else native._observe_required_ci(repo,runtime,args.session_id,policy,args)
        return rc,{'session':_session(repo,b,args.session_id),'required_ci_exit':rc}
    missing=not repo.exists();primary=_regular_root(args.primary,'primary') if args.primary else None
    advancing=successor.selected(b)
    p.require(not advancing or not missing,'reviewed successor requires an existing registered predecessor worktree', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    p.require(not missing or primary is not None,'missing target requires explicit primary repository', code='PRIMARY_REQUIRED')
    if missing:
        p.require(repo.parent.is_dir(), 'missing target parent directory', code='MERGE_MISSING_TARGET_PARENT_DIRECTORY')
    if primary:
        p.require(separate(primary,repo) and separate(primary,runtime),'primary, target and runtime must be separate', code='MERGE_PRIMARY_TARGET_AND_RUNTIME_MUST_BE_SEPARATE')
    p.require(not any(x.is_symlink() for x in (repo,*repo.parents)),'unsafe merge worktree destination', code='MERGE_UNSAFE_MERGE_WORKTREE_DESTINATION')
    read_root=primary if missing else repo
    _base(read_root,b)
    if advancing:
        # Continuation can omit --primary after the exact successor is admitted.
        previous=successor.preview(repo,b)
        if previous is None:
            p.require(primary is not None,'reviewed successor requires explicit primary repository', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
        if primary is not None:
            predecessor_checkout=successor.checkout(primary,repo,b)
        else:
            merge.verify_checkout(repo,b);predecessor_checkout=False
        p.require(previous is None or not predecessor_checkout,'successor session exists at predecessor checkout', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    else:
        previous=None if missing else _session_preview(repo,b)
        if not missing and primary:
            p.require(candidate_worktree(primary,repo,_pins(b),approved=False)['disposition']=='MATCHING','existing merge worktree is not registered', code='MERGE_EXISTING_MERGE_WORKTREE_IS_NOT_REGISTERED')
    with tempfile.TemporaryDirectory(prefix='devtool-merge-carrier-') as temp:
        snapshot=Path(temp)/'source.bundle';snapshot.write_bytes(bundle)
        with merge.reviewed_bundle_objects(read_root,b,snapshot,descriptor['bundle_sha256']) as isolated:
            require_runtime_reader(isolated,b,runtime,attested.commit)
            policy=reviewed_ci_policy(isolated,manifest,{},required=args.approve_remote)
            p.require(not getattr(args,'merge_after_ci',False) or policy['status']=='REVIEWED_SOURCE',
                      'Guarded merge requires committed required CI policy', code='MERGE_GUARDED_MERGE_REQUIRES_COMMITTED_REQUIRED_CI_POLICY')
            provider=_provider(isolated,b,args.ci24)
        graph=_graph(args,package,descriptor,missing=missing or (advancing and previous is None),existing=previous is not None,policy=policy,provider=provider)
        data={'lifecycle_plan':graph.to_dict(),'package_protocol':package.protocol,'reviewed_merge':b,
              'bundle_sha256':descriptor['bundle_sha256'],'runtime':{'commit':args.runtime_commit,'tree':args.runtime_tree},
              'ci24_provider':provider,'preparation':{'disposition':'ADVANCE_REVIEWED_SUCCESSOR' if advancing and previous is None else 'CREATE_REVIEWED_MERGE' if missing else 'MATCHING','mutation_performed':False},
              'snapshot_only':action=='diagnose'}
        if action=='diagnose':return 0,data
        p.require(not advancing or previous is not None or (args.approve_prepare and args.approve_apply and args.approve_recovery),'reviewed successor requires preparation, apply and recovery approvals', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
        p.require(not missing or (args.approve_prepare and args.approve_apply),'missing worktree requires preparation and apply approvals', code='PREPARATION_APPROVAL_REQUIRED')
        p.require(previous is not None or args.approve_apply,'reviewed merge admission requires apply approval', code='MERGE_REVIEWED_MERGE_ADMISSION_REQUIRES_APPLY_APPROVAL')
        p.require(missing or previous is not None or args.approve_recovery,'existing merge without a session requires recovery approval', code='MERGE_EXISTING_MERGE_WITHOUT_A_SESSION_REQUIRES_RECOVERY_APPROVAL')
        # No overlay transaction, new commit, reset, or alternate session journal.
        from .native_lifecycle_events import lifecycle_observation
        from .lifecycle_live import lifecycle_display
        obs=lifecycle_observation(graph,runtime,repo,primary)
        with lifecycle_display(obs),obs:
            for stage in ('startup','runtime','source'):obs.observed(stage)
            obs.observed('ci-policy',status='blocked' if policy['status']=='UNVERIFIED' else 'succeeded',rc=2 if policy['status']=='UNVERIFIED' else 0)
            p.require(policy['status']!='UNVERIFIED','reviewed required CI policy refused before mutation', code='MERGE_REVIEWED_REQUIRED_CI_POLICY_REFUSED_BEFORE_MUTATION')
            admitted=None
            if advancing and previous is None:
                with obs.boundary('prepare') as done:
                    data['preparation']=successor.admit(primary,repo,b,snapshot,descriptor['bundle_sha256'],approved=True)
                    admitted=data['preparation']['session'];done()
            elif missing:
                with obs.boundary('prepare') as done:
                    data['preparation']=merge.prepare(primary,repo,b,snapshot,descriptor['bundle_sha256']);done()
            with obs.boundary('route') as done:
                merge.verify_checkout(repo,b);_base(repo,b);done(metadata={'head_sha':b['merge_commit']})
            if previous:
                with obs.boundary('continue') as done:
                    record=_session(repo,b,previous['id']);done(metadata={'session_id':record['id']})
                data['operation']='continued'
            elif admitted is not None:
                record=admitted;data['operation']='admitted-reviewed-successor'
            else:
                record=sessions.start(repo,base=b['base_branch'],head=b['branch'],base_sha=b['base_commit'],reviewed_merge=b)
                data['operation']='admitted-reviewed-merge'
            sid=record['id'];record=_session(repo,b,sid)
            obs.observed('session',metadata={'session_id':sid,'commit':b['merge_commit'],'reviewed_merge':True})
            data.update(session=record,operation_replayed=False,remote_requested=bool(args.approve_remote))
            rc=0
            if args.approve_remote:
                rc,remote=_deliver(args,repo,runtime,manifest,b,sid);data.update(remote)
            merge.verify_checkout(repo,b)
            obs.observed('reconcile',status='succeeded' if rc==0 else 'blocked',rc=rc)
            obs.finish(rc);data['execution_ref']=obs.reference()
            return rc,data
