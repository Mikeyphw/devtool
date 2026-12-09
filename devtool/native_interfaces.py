"""Versioned native read/control interface for delivery frontends.

Routes project existing canonical authorities; no competing lifecycle state.
Observe commands never dispatch, repair, install, or create Git worktrees.
"""
from __future__ import annotations

from .native_refusal import NativeValueRefusal, NativeStateRefusal

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any

SCHEMA = 'devtool.native-interface.v1'


def execution_inventory(repo: Path) -> dict[str, Any]:
    from .core_runtime import private_run_root
    from .run_store import RunCatalog
    from .reservations import active_reservations
    from .validation_sessions import load_active_session
    catalog = RunCatalog.open(private_run_root(repo), create=False)
    # Do not return command arguments, journal paths, secrets, or log contents.
    if len(catalog.runs) > 10000:
        raise NativeValueRefusal('RUN inventory exceeds bounded interface limit', code='NATIVE_RUN_INVENTORY_EXCEEDS_BOUNDED_INTERFACE_LIMIT')
    rows = [{'run_id': identity, **{key: value.get(key) for key in ('status','dispatch_state',
                    'transaction_id','created_at','completed_at','exit_code') if key in value}}
            for identity, value in catalog.runs.items()]
    session = load_active_session(repo)
    return {'runs': rows, 'reservations': [
        {'source': row.source, 'id': row.reservation_id, 'status': row.status,
         'paths_known': row.paths_known, 'run_id': row.run_id, 'transaction_id': row.transaction_id}
        for row in active_reservations(repo)],
        'validation_session_id': session.session_id if session else None,
        'snapshot_only': True}


def bound_session(repo: Path, sid: str, *, receipt: bool = False) -> dict[str, Any]:
    from .delivery_session import status, report
    from .native_repository import identity
    source = identity(repo, clean=False)
    result = report(sid) if receipt else status(sid)
    if (Path(result['repo_root']).resolve() != repo or
            result['repository'].casefold() != source['repository'].casefold() or
            result['head'] != source['branch']):
        raise NativeValueRefusal('Delivery session repository/worktree binding mismatch', code='SESSION_DELIVERY_SESSION_REPOSITORY_WORKTREE_BINDING_MISMATCH')
    return result


def _id(value: str) -> str:
    if not re.fullmatch(r'[a-f0-9]{32}',value):
        raise NativeValueRefusal('Exact native identity required', code='SESSION_EXACT_NATIVE_IDENTITY_REQUIRED')
    return value


def _file(value: Path) -> dict:
    if value.is_symlink() or not value.is_file() or value.stat().st_size > 1024*1024:
        raise NativeValueRefusal('Expected bounded regular JSON input', code='NATIVE_EXPECTED_BOUNDED_REGULAR_JSON_INPUT')
    def pairs(items):
        result = {}
        for key, val in items:
            if key in result:
                raise NativeValueRefusal('Duplicate JSON key', code='NATIVE_DUPLICATE_JSON_KEY')
            result[key] = val
        return result
    result = json.loads(value.read_text(encoding='utf-8'), object_pairs_hook=pairs,
                        parse_constant=lambda x: (_ for _ in ()).throw(ValueError('Nonfinite JSON'))) 
    if not isinstance(result,dict):
        raise NativeValueRefusal('Expected JSON object', code='NATIVE_EXPECTED_JSON_OBJECT')
    return result


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--repo', type=Path, required=True)
    routes = p.add_subparsers(dest='action', required=True)
    for name in ('inventory','qualification','identity','sessions','overlay-recovery'):
        routes.add_parser(name)
    capabilities = routes.add_parser('capabilities')
    capabilities.add_argument('--probe-dir',type=Path)
    runtime = routes.add_parser('runtime')
    runtime.add_argument('--runtime',type=Path,required=True)
    runtime.add_argument('--minimum',required=True)
    runtime.add_argument('--major',type=int,required=True)
    runtime.add_argument('--expected-commit', required=True)
    runtime.add_argument('--expected-tree', required=True)
    prep = routes.add_parser('prepare')
    prep.add_argument('--pins',type=Path,required=True)
    prep.add_argument('--apply',action='store_true')
    prep.add_argument('--yes',action='store_true')
    candidate=routes.add_parser('candidate')
    candidate.add_argument('--pins',type=Path,required=True)
    candidate.add_argument('--destination',type=Path,required=True)
    candidate.add_argument('--apply',action='store_true')
    candidate.add_argument('--yes',action='store_true')
    for name in ('session','receipt'):
        item = routes.add_parser(name); item.add_argument('--id',required=True)
    recovery = routes.add_parser('recovery-plan'); recovery.add_argument('--run-id',required=True)
    recover = routes.add_parser('recover-interruption'); recover.add_argument('--yes',action='store_true')
    recover.add_argument('--manifest-sha256',action='append',default=[])
    recover.add_argument('--result-tree',default='')
    recover.add_argument('--preallocation-proof',type=Path)
    recover.add_argument('--expected-run-id')
    recover.add_argument('--expected-plan-sha256')
    policy = routes.add_parser('policy'); policy.add_argument('--base',default='main')
    policy.add_argument('--manifest',type=Path)
    args = p.parse_args(argv)
    try:
        from .native_runtime_preflight import _regular_root, _safe_git_root, attest_runtime
        from .native_repository import identity, prepare_plan, fast_forward
        root = _regular_root(args.repo,'repository'); _safe_git_root(root)
        if args.action == 'identity':
            data = identity(root,clean=False)
        elif args.action == 'runtime':
            from .native_source_identity import separate
            if not separate(root,args.runtime):
                raise NativeValueRefusal('Runtime and target overlap', code='NATIVE_RUNTIME_AND_TARGET_OVERLAP')
            attested = attest_runtime(args.runtime,{'minimum':args.minimum,'major':args.major})
            if attested.commit != args.expected_commit or attested.tree != args.expected_tree:
                raise NativeValueRefusal('Runtime does not match explicit authorized commit/tree', code='NATIVE_RUNTIME_DOES_NOT_MATCH_EXPLICIT_AUTHORIZED_COMMIT_TREE')
            from .host_capabilities import observe
            data = {**attested.as_dict(), 'protocol': SCHEMA, 'host_capabilities': observe()}
        elif args.action in ('prepare','candidate'):
            pins = _file(args.pins)
            if set(pins) != {'repository','branch','source_sha','source_tree'} or not all(isinstance(v,str) for v in pins.values()):
                raise NativeValueRefusal('Invalid native repository pins', code='NATIVE_INVALID_NATIVE_REPOSITORY_PINS')
            if args.action=='candidate':
                from .native_repository import candidate_worktree
                if args.apply != args.yes:
                    raise NativeValueRefusal('Explicit candidate preparation requires --apply --yes', code='NATIVE_EXPLICIT_CANDIDATE_PREPARATION_REQUIRES_APPLY_YES')
                data=candidate_worktree(root,args.destination.expanduser().absolute(),pins,approved=args.apply)
            elif args.apply:
                if not args.yes:
                    raise NativeValueRefusal('Explicit native preparation approval required', code='NATIVE_EXPLICIT_NATIVE_PREPARATION_APPROVAL_REQUIRED')
                data = fast_forward(root,pins,approved=True)
            else:
                if args.yes:
                    raise NativeValueRefusal('--yes requires --apply', code='NATIVE_YES_REQUIRES_APPLY')
                data = prepare_plan(root,pins)
        elif args.action == 'capabilities':
            from .host_capabilities import observe, probe_publication
            data = observe()
            if args.probe_dir is not None:
                data['publication_probe'] = probe_publication(args.probe_dir)
        elif args.action == 'inventory':
            data = execution_inventory(root)
        elif args.action == 'sessions':
            from .delivery_session import inventory
            data = {'sessions': inventory(root), 'snapshot_only': True}
        elif args.action == 'overlay-recovery':
            from .overlay.recovery import overlay_recovery_plan
            data = overlay_recovery_plan(root)
        elif args.action == 'qualification':
            from .qualification_workflows import qualify_status
            data = qualify_status(root)
        elif args.action in ('session','receipt'):
            data = bound_session(root,_id(args.id),receipt=args.action=='receipt')
        elif args.action == 'recovery-plan':
            from .run_recovery import plan
            data = plan(root,_id(args.run_id))
        elif args.action == 'recover-interruption':
            from .native_interruption import recover
            data = recover(root,approved=args.yes,manifests=tuple(args.manifest_sha256),result_tree=args.result_tree,
                           preallocation=_file(args.preallocation_proof) if args.preallocation_proof else None,
                           expected_run_id=args.expected_run_id, expected_plan_sha256=args.expected_plan_sha256)
        elif args.action == 'policy':
            from .delivery_ci_policy import load_policy, DeliveryCIPolicyError
            from .native_validation_plan import normalize
            source = identity(root,clean=False)
            try:
                ci = load_policy(root,expected_repository=source['repository'],expected_base=args.base).receipt()
            except DeliveryCIPolicyError as exc:
                from .launcher_v4_package import refusal_details
                details=refusal_details(exc,'required-ci-preflight')
                ci = {'status':'UNVERIFIED','reason':details['remediation'],'release_qualified':False,**details}
            data = {'source_sha':source['source_sha'],'required_ci':ci,
                    'validation': normalize(_file(args.manifest)).to_dict() if args.manifest else None}
        else:
            raise NativeValueRefusal('Unsupported interface route', code='NATIVE_UNSUPPORTED_INTERFACE_ROUTE')
        print(json.dumps({'schema':SCHEMA,'ok':True,'action':args.action,'data':data},sort_keys=True,allow_nan=False))
        return 0
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,KeyboardInterrupt) as exc:
        # Exclude subprocess output and untrusted input contents from diagnostics.
        from .launcher_v4_package import refusal_details
        error_type = 'ValueError' if type(exc) is NativeValueRefusal else 'RuntimeError' if type(exc) is NativeStateRefusal else type(exc).__name__
        error = {'schema':SCHEMA,'ok':False,'action':args.action,'error_type':error_type,
                 **refusal_details(exc,'native-preflight')}
        from .preallocation_recovery import PreallocationRefusal
        if isinstance(exc, PreallocationRefusal) and exc.diagnostic_code:
            error['error_code'] = exc.diagnostic_code
        print(json.dumps(error,sort_keys=True))
        return 130 if isinstance(exc,KeyboardInterrupt) else 2


if __name__ == '__main__':
    raise SystemExit(main())
