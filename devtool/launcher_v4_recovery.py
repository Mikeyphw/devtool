"""Scoped package recovery discovery inside the trusted native runtime.

Discover a retained scaffold from the native operation identity, not its name
alone. The native recovery engine owns every state mutation and rechecks the
original proof under its canonical locks. No RUN/catalog/journal is edited here.
"""
from __future__ import annotations

from pathlib import Path

from .launcher_v4_package import require, sha, GIT, token
from .launcher_v4_native import verify_native_artifact
from .native_interruption import recover, manifest_scope, _catalog, _inspect
from .native_repository import identity
from .preallocation_recovery import _read, _json, original_scaffold
from .run_recovery import plan
from .launcher_validation_contract import validation_execution_mode, MAX_NATIVE_RECOVERY_ARCHIVE_BYTES
from .host_capabilities import canonical_host_path


def _scaffold_for_run(repo: Path, manifest: dict, payload: dict[str,bytes], operation: str) -> tuple[Path,str,dict]:
    source=manifest['source']
    path=original_scaffold(repo,launcher_name=manifest['name'],source_sha=source['source_sha'],
                           commit_message=manifest['delivery']['commit_message'],
                           validation_mode=validation_execution_mode(manifest['plan']),operation_id=operation)
    raw=_read(path,MAX_NATIVE_RECOVERY_ARCHIVE_BYTES); digest=sha(raw)
    meta=verify_native_artifact(path,digest,manifest,payload)
    from .artifacts import validate_artifact
    require(validate_artifact(repo,path,check_source_state=False).ok and _read(path,MAX_NATIVE_RECOVERY_ARCHIVE_BYTES)==raw,
            'original native scaffold integrity refused')
    return path,digest,meta


def _receipt_pins(repo: Path, catalog, rid: str) -> list[dict]:
    """Collect facts for existing native proof verification, not infer effects."""
    from .storage_layout import cleanup_receipt_read_dirs
    allowed={canonical_host_path(d) for d in cleanup_receipt_read_dirs(repo)}
    rows=[]
    for a in catalog.attachments.values():
        if a.run_id!=rid:continue
        path=Path(a.path); parent=canonical_host_path(path.parent)
        require(a.kind=='cleanup-receipt' and a.privacy=='private' and a.materialized
                and a.state in ('created','pinned') and a.remote_locator is None
                and parent in allowed and parent.resolve()==parent,'unreviewed RUN attachment')
        raw=_read(path,1024*1024)
        require(sha(raw)==a.sha256 and len(raw)==a.size,'cleanup receipt bytes differ')
        data=_json(raw); results=data.get('results')
        require(isinstance(results,list) and 0<len(results)<=256,'cleanup receipt result roster invalid')
        rows.append({'attachment_id':a.attachment_id,'sha256':a.sha256,
                     'receipt_id':data.get('receipt_id'),'result_count':len(results)})
        require(len(rows)<=16,'cleanup receipt roster exceeds bound')
    require(bool(rows),'cleanup receipt proof unavailable')
    return sorted(rows,key=lambda row:row['attachment_id'])


def recover_package(repo: Path, manifest: dict, payload: dict[str,bytes], post_tree: str, *, approved: bool=False) -> dict:
    repo=repo.resolve(strict=True); source=manifest['source']; token(post_tree,GIT,'postimage')
    current=identity(repo,clean=False)
    require(current['repository'].casefold()==source['repository'].casefold() and current['branch']==source['branch'],
            'recovery source repository or branch differs')
    # A staged or partially applied active transaction may have a dirty tree;
    # its native recovery preflight owns rollback. A different committed HEAD
    # is not a valid starting point, even if it happens to have the same tree.
    if current['source_sha']!=source['source_sha']:
        from .native_runtime_preflight import _git
        require(current['source_tree']==post_tree and _git(repo,'rev-list','--parents','-n','1','HEAD')==current['source_sha']+' '+source['source_sha'],
                'recovery source outside exact reviewed ancestry')
    else: require(current['source_tree']==source['source_tree'],'recovery preimage differs')
    overlay,pending=_inspect(repo)
    require(len(pending)<=1,'multiple unresolved RUNs; preserve all for native review')
    if not pending:
        require(not overlay['active_transactions'],'unbound native transaction')
        identity(repo,clean=True)
        result=recover(repo,approved=False)
        require(result.get('ready') is True and result.get('action')=='none','native state still requires review')
        return {**result,'replay_authorized':False,'original_state_preserved':True}
    observed=pending[0]; rid=observed['run_id'];catalog=_catalog(repo); row=catalog.runs[rid]
    require(observed['owner']=='dead' and row.get('command_id')=='apply' and row.get('repo_root')==str(repo)
            and not observed['relations'],'foreign or live native RUN')
    archive,digest,meta=_scaffold_for_run(repo,manifest,payload,observed['operation_id'])
    scope=manifest_scope(meta); proof=None
    if observed['classification']=='review_required' and observed['dispatch_state']=='dispatched' and not observed['transaction_intents']:
        require(current['source_sha']==source['source_sha'],'preallocation recovery needs original exact base')
        identity(repo,clean=True)
        proof={'schema':'devtool.preallocation-binding.v1','run_id':rid,'record_sha256':observed['record_sha256'],
               'operation_id':observed['operation_id'],**source,'launcher_name':manifest['name'],
               'manifest_scope':scope,'commit_message':manifest['delivery']['commit_message'],
               'validation_mode':validation_execution_mode(manifest['plan']),'cleanup':_receipt_pins(repo,catalog,rid)}
        checked=plan(repo,rid,preallocation=proof)
        require(checked.get('retirement_eligible') is True and checked.get('classification')=='verified_preallocation_interruption'
                and checked.get('native_effect') is None and checked.get('replay_authorized') is False,
                checked.get('refusal_code') or 'native preallocation evidence refused')
    if observed.get('native_effect') and observed['native_effect'].get('effect')=='committed':
        require(observed['native_effect'].get('commit')==current['source_sha'] and current['source_tree']==post_tree,
                'terminal committed RUN outside reviewed postimage')
    # All state mutation remains in native_interruption.recover(). The proof
    # and manifest scope are recomputed by native authority before retirement.
    reviewed=plan(repo,rid,preallocation=proof) if proof is not None else observed
    binding={'expected_run_id':rid,'expected_plan_sha256':reviewed['plan_sha256']}
    preview=recover(repo,approved=False,manifests=(scope,),result_tree=post_tree,preallocation=proof,**binding)
    bound=preview.get('run_id')==rid or preview.get('run_ids')==[rid]
    require(bound and preview.get('mutation_performed') is False,'native recovery preview does not bind original RUN')
    if not approved:
        return {**preview,'artifact_sha256':digest,'run_id':rid,'replay_authorized':False}
    result=recover(repo,approved=True,manifests=(scope,),result_tree=post_tree,preallocation=proof,**binding)
    require(result.get('ready') is True and result.get('replay_authorized') is False
            and all(a.get('run_id')==rid for a in result.get('actions',[])),'native recovery result differs')
    final=recover(repo,approved=False)
    require(final.get('ready') is True and final.get('action')=='none','native recovery remains unresolved')
    after=identity(repo,clean=True)
    require(after['branch']==source['branch'] and after['repository'].casefold()==source['repository'].casefold(),
            'native recovery changed repository binding')
    if after['source_sha']==source['source_sha']:
        require(after['source_tree']==source['source_tree'],'recovered base tree differs'); next_action='apply'
    else:
        from .native_runtime_preflight import _git
        require(after['source_tree']==post_tree and _git(repo,'rev-list','--parents','-n','1','HEAD')==after['source_sha']+' '+source['source_sha'],
                'recovered commit differs'); next_action='adopt'
    return {**result,'artifact_sha256':digest,'run_id':rid,'next_action':next_action}


def committed_artifact(repo: Path, manifest: dict, payload: dict[str,bytes], commit: str) -> tuple[Path,str]:
    """Select one exact native history artifact; actual adoption remains native."""
    from .artifacts import load_history
    token(commit,GIT,'committed source'); rows=load_history(repo,strict=True)
    require(len(rows)<=10000,'native history exceeds bounded discovery')
    matches=[r for r in rows if r.get('commit_hash')==commit and r.get('status')=='ok'
             and r.get('validation_status') in ('ok','passed','success')]
    require(len(matches)==1,'exact committed native history missing or ambiguous')
    row=matches[0]; path=Path(row['artifact']);digest=row['sha256']
    verify_native_artifact(path,digest,manifest,payload)
    return path,digest
