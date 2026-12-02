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
    from .ci24_profiles import discover
    ci24=discover(read_root,source['source_sha'],source['repository'])
    if args.ci24:
        require(ci24['status']=='REVIEWED_SOURCE','CI24 provider not verified; no delivery or deferral')
        from .ci24_profiles import profile_for, ICERAVEN
        provider=profile_for(source['repository'])
        require(not set(payload).intersection(dict(provider.pins)), 'CI24 provider changes require separate review')
        if provider.id==ICERAVEN.id:
            require(not any(path.startswith('tests/') and path.endswith('.py') for path in payload),
                    'CI24 unittest roster changes require separate review')
    diagnostic={'ci24_provider':ci24,'preparation':plan,'recovery':recovery,'test_placement':placement,
                'runtime':{'commit':args.runtime_commit,'tree':args.runtime_tree},
                'package_protocol':package.protocol,'snapshot_only':args.action=='diagnose'}
    if args.action=='diagnose': return 0,diagnostic
    if not exists:
        require(args.approve_prepare and args.approve_apply,'missing worktree requires preparation and apply approvals')
        diagnostic['preparation']=candidate_worktree(primary,destination,source,approved=True)
        recovery=recover_package(destination,manifest,payload,post,approved=False)
    if recovery and recovery.get('ready') is not True:
        require(args.approve_recovery,'native interruption requires explicit recovery approval')
        diagnostic['recovery']=recover_package(destination,manifest,payload,post,approved=True)
    actual=native.current_source(destination,manifest,clean=True)
    if actual['source_sha']==source['source_sha']:
        require(args.approve_apply,'native apply requires explicit approval')
        # Existing apply still performs all native preflight and writes the
        # canonical transaction/session. No remote mutation is delegated here.
        rc,data=native.execute(_child(args,'apply',approve_apply=True),package)
        require(rc==0,'native apply incomplete; inspect original receipts')
        session=data['session'];diagnostic['operation']='applied'
    else:
        require(actual['source_tree']==post and _git(destination,'rev-list','--parents','-n','1','HEAD')==actual['source_sha']+' '+source['source_sha'],
                'recovered commit outside exact postimage')
        rows=[r for r in inventory(destination) if r.get('head_sha')==actual['source_sha']]
        require(len(rows)<=1,'ambiguous existing native sessions')
        if rows:
            session=native.session_for(destination,package,entry,rows[0]['id'])
            diagnostic['operation']='continued'
        else:
            require(args.approve_recovery,'committed operation requires explicit native adoption approval')
            rc,data=native.execute(_child(args,'adopt',approve_recovery=True),package)
            require(rc==0,'native adoption incomplete')
            session=data['session'];diagnostic['operation']='adopted'
    diagnostic['session']=session
    diagnostic['operation_replayed']=False
    if args.approve_remote:
        rc,data=native.execute(_child(args,'deliver',session_id=session['id'],approve_remote=True,ci24=args.ci24),package)
        return rc,{**diagnostic,**data}
    return 0,diagnostic
