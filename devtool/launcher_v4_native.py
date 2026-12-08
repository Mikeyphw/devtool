"""Native adapter for the shared Launcher. All mutations use existing engines.

Only the trusted native runtime executes this module. Package configuration
never selects commands, credentials, state roots, execution environment or code.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import os
import subprocess
import tempfile
import zipfile

from . import launcher_contract_v3 as v3
from .launcher_v4_package import (GIT, SHA, INTERFACE, Package, PackageError,
                                  load, require, token, pinned_read, sha, strict_json,
                                  PROJECT_SCHEMA, MERGE_SCHEMA, CI24_PROVIDER, CI24_BLOBS,
                                  MissingValidationDependencies, refusal_details, refusal_line)
from .native_runtime_preflight import attest_runtime, _git, _git_env, _trusted_git_binary
from .launcher_validation_contract import deletion_paths, MAX_NATIVE_FILE_BYTES
from .native_source_identity import separate
from .launcher_validation_contract import MAX_NATIVE_RECOVERY_ARCHIVE_BYTES
from .native_repository import identity
from .native_interfaces import bound_session, execution_inventory

PROTOCOL = 'devtool.launcher-native.v1'
ACTIONS = ('check','inventory','policy','capabilities','qualification','recovery-plan',
           'status','report','resume','apply','recover','adopt','deliver','ci','ci24','diagnose','lifecycle')
SESSION_ACTIONS = {'status','report','resume','deliver','ci','ci24'}
MUTATING = {'apply','recover','adopt','deliver','ci','ci24','lifecycle'}


def session_for(repo: Path, package: Package, entry: str, sid: str) -> dict:
    require(isinstance(sid,str) and len(sid)==32 and all(c in '0123456789abcdef' for c in sid), 'exact session id required')
    record = bound_session(repo,sid)
    m,payload = package.native(entry)
    source = m['source']; commit = token(record.get('head_sha'),GIT,'session commit')
    applied = record.get('native_apply') or {}
    require(record.get('repository') == source['repository'] and record.get('head') == source['branch']
            and record.get('base') == m['delivery']['base'] and record.get('base_repository') == source['repository']
            and record.get('head_repository') == source['repository'] and applied.get('commit') == commit
            and applied.get('source_tree') == source['source_tree'] and applied.get('state') == 'COMMITTED'
            and applied.get('transaction_status') == 'completed' and applied.get('validation_status') in ('ok','passed','success'),
            'session does not bind reviewed native operation')
    require(_git(repo,'rev-parse',commit+'^') == source['source_sha']
            and _git(repo,'rev-parse',commit+'^{tree}') == package.entry(entry)['post_tree'], 'session source or postimage differs')
    overlay = record.get('overlay') or {}
    require(applied.get('artifact_sha256') == overlay.get('sha256'), 'native overlay identity mismatch')
    verify_native_artifact(Path(overlay['path']),overlay['sha256'],m,payload)
    return record


def verify_native_artifact(path: Path, digest: str, m: dict, payload: dict[str,bytes]) -> dict:
    """Bind an original native artifact to the reviewed package before recovery.

    Native recovery/adoption still independently verifies actual transaction
    ownership, artifact integrity, scope and committed history.
    """
    raw=pinned_read(path,digest,limit=MAX_NATIVE_RECOVERY_ARCHIVE_BYTES)
    import io
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names=z.namelist()
        require(len(names)==len(set(names)) and set(names)==set(payload)|{'.devtool-artifact.json'}, 'native artifact inventory differs')
        require(z.getinfo('.devtool-artifact.json').file_size<=1024*1024,'native metadata size limit')
        meta=strict_json(z.read('.devtool-artifact.json'));source=m['source']
        require(meta.get('base_commit')==source['source_sha'] and meta.get('base_tree')==source['source_tree'], 'native artifact base differs')
        repo=meta.get('repository') or {}
        require(v3.canonical_remote(repo['remote']).casefold()==source['repository'].casefold() and repo.get('branch')==source['branch']
                and repo.get('enforce_branch') is True and repo.get('enforce_remote') is True and meta.get('base_contract_mode')=='exact-tree','native artifact repository scope differs')
        require(meta.get('apply')=={'atomic':True,'conflict_policy':'fail','requires_clean_worktree':True},'native apply policy differs')
        inventory=meta.get('inventory') or {}; entries=inventory.get('entries')
        require(meta.get('schema_version')==2 and meta.get('type')=='overlay' and inventory.get('format')==1
                and isinstance(entries,list) and len(entries)==len(m['inventory']), 'native artifact change roster differs')
        for native, reviewed in zip(entries, m['inventory']):
            name=reviewed['path'];action=reviewed['action']
            require(isinstance(native,dict) and native.get('path')==name and native.get('action')==action,
                    'native artifact change actions or bytes differ')
            if action=='delete':
                require(set(native)=={'path','action','source_sha256','source_mode'}
                        and native['source_sha256']==reviewed['source_sha256']
                        and native['source_mode']==reviewed['source_mode']
                        and (meta.get('source_sha256') or {}).get(name)==reviewed['source_sha256']
                        and name in (meta.get('expected_post_sha256') or {})
                        and meta['expected_post_sha256'][name] is None,
                        'native artifact deletion preimage or postimage differs')
            else:
                require(native.get('size')==len(payload[name]) and native.get('sha256')==reviewed['payload_sha256'],
                        'native artifact change actions or bytes differ')
        require(meta.get('touched_paths')==[x['path'] for x in m['inventory']], 'native artifact touched paths differ')
        for name,data in payload.items():
            require(z.getinfo(name).file_size==len(data) and z.read(name)==data, 'native artifact payload differs')
        for field in ('validation','preflight','finalize'):
            require(meta.get(field)==m['plan'].get(field), 'native artifact policy differs')
    return meta



def derive_post_tree(repo: Path, manifest: dict, payload: dict[str,bytes]) -> str:
    """Derive exact Git postimage without touching target objects/index/worktree."""
    source=manifest['source']['source_sha']
    alternate=Path(_git(repo,'rev-parse','--path-format=absolute','--git-path','objects'))
    require(alternate.is_dir() and os.pathsep not in str(alternate),'isolated Git object store unavailable')
    with tempfile.TemporaryDirectory(prefix='devtool-v4-tree-') as scratch:
        temp=Path(scratch);objects=temp/'objects';objects.mkdir()
        env=_git_env();env.update(GIT_OBJECT_DIRECTORY=str(objects),GIT_ALTERNATE_OBJECT_DIRECTORIES=str(alternate),GIT_INDEX_FILE=str(temp/'index'))
        def isolated(*args, data=None):
            proc=subprocess.run([_trusted_git_binary(),'-c','core.fsmonitor=false','-c','core.hooksPath=/dev/null','--literal-pathspecs','-C',str(repo),*args],input=data,capture_output=True,env=env,timeout=40)
            require(proc.returncode==0,'isolated Git postimage proof refused')
            return proc.stdout
        isolated('read-tree',source)
        for item in manifest['inventory']:
            name=item['path'];before=isolated('ls-tree','-z',source,'--',name)
            if item['action'] in ('modify','delete'):
                require(before.count(b'\0')==1,'ambiguous source path')
                metadata,path=before.rstrip(b'\0').split(b'\t',1); mode,kind,blob=metadata.decode('ascii').split()
                require(path.decode('ascii')==name and kind=='blob' and mode in ('100644','100755') and blob==item['source_blob_sha'],'source mode or blob differs')
                if item['action']=='delete':
                    require(name not in payload and mode==item['source_mode'] and int(isolated('cat-file','-s',blob))<=MAX_NATIVE_FILE_BYTES, 'deletion mode, size or payload differs')
                    require(sha(isolated('cat-file','blob',blob))==item['source_sha256'], 'deletion preimage digest differs')
                    isolated('update-index','--force-remove','--',name)
                    continue
            else:
                require(not before,'add path already exists');mode='100644'
            blob=isolated('hash-object','-w','--stdin',data=payload[name]).decode().strip()
            isolated('update-index','--add','--cacheinfo',mode+','+blob+','+name)
        return token(isolated('write-tree').decode().strip(),GIT,'derived postimage tree')


def prove_post_tree(repo: Path, manifest: dict, payload: dict[str,bytes], expected: str) -> None:
    require(derive_post_tree(repo,manifest,payload)==expected,
            'reviewed postimage tree differs; no mutation performed')


def prove_history(repo: Path, package: Package) -> None:
    """A cumulative data transition proves actual source ancestry, not CI reuse."""
    for old,new in zip(package.entries,package.entries[1:]):
        before,_=package.native(old['id']);after,_=package.native(new['id'])
        start=before['source']['source_sha'];end=after['source']['source_sha']
        require(_git(repo,'rev-parse',start+'^{tree}')==before['source']['source_tree']
                and _git(repo,'rev-parse',end+'^{tree}')==old['post_tree'],'historic source tree differs')
        rows=_git(repo,'rev-list','--ancestry-path','--max-count=257',start+'..'+end).splitlines()
        require(0<len(rows)<=256,'historic ancestry unavailable or exceeds bound')
        matches=[]
        for commit in rows:
            parents=_git(repo,'show','-s','--format=%P',commit).split()
            if parents==[start] and _git(repo,'rev-parse',commit+'^{tree}')==old['post_tree']:
                matches.append(commit)
        require(len(matches)==1,'historic postimage ancestry ambiguous or unproven')


def verify_remote_session(repo: Path, sid: str) -> None:
    record=bound_session(repo,sid);pr=record.get('pr') or {}
    require(record.get('remote_verified') is True and pr.get('head_sha')==record['head_sha']
            and pr.get('head')==record['head'] and pr.get('base')==record['base']
            and pr.get('base_repository')==record['base_repository'] and pr.get('head_repository')==record['head_repository']
            and type(pr.get('number')) is int and pr['number']>0,'native remote source/PR not verified; reconcile, never replay')

def current_source(repo: Path, m: dict, *, clean: bool) -> dict:
    found=identity(repo,clean=clean)
    require(found['repository'].casefold()==m['source']['repository'].casefold() and found['branch']==m['source']['branch'], 'repository or branch mismatch')
    return found


_CI_STATES = frozenset({
    'OBSERVED_ONLY','WAITING_REGISTRATION','CHECKS_RUNNING','CHECKS_FAILED',
    'REQUIRED_CHECKS_PASSED','BLOCKED_AMBIGUOUS','CHECKS_EVIDENCE_PENDING',
    'REGISTRATION_TIMED_OUT','BLOCKED_CONDITIONAL','BLOCKED_TRIGGER',
    'DISPATCH_UNCORRELATED','BRANCH_RULES_UNVERIFIED','REGISTRATION_PROVIDER_UNAVAILABLE',
})


def _ci_failure_snapshot(repo: Path, sid: str, policy: dict) -> dict | None:
    """Read only the bound journal; never return provider prose, paths or tokens."""
    import re
    try:
        row = bound_session(repo, sid)
        pr = row.get('pr') or {}
        head = row.get('head_sha')
        number = pr.get('number')
        repository = row.get('repository')
        if (row.get('id') != sid or not re.fullmatch(r'[0-9a-f]{32}', sid)
                or row.get('source_binding') != 'matching'
                or not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}', head)
                or not isinstance(repository, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository)
                or row.get('remote_verified') is not True
                or type(number) is not int or number < 1 or pr.get('head_sha') != head
                or any(pr.get(k) != row.get(k) for k in ('head','base','head_repository','base_repository'))):
            return None
        # Keep identity even when the child never produced an observation.
        session = {'id': sid, 'head_sha': head, 'repository': repository,
                   'pr': {'number': number, 'head_sha': head}}
        from datetime import datetime
        updated = datetime.fromisoformat(row['updated_at'].replace('Z', '+00:00'))
        if updated.tzinfo is None:
            return None
        count = row.get('events_count')
        if type(count) is not int or count < 0:
            return None
        # Preserve the journal count even if the earlier CI projection is absent
        # or invalid. A later CI snapshot must prove a new durable event.
        snapshot = {'session': session, 'event': None, 'ci': None,
                    'updated': updated, 'events_count': count}
        ci = row.get('ci')
        digest = policy.get('policy_sha256')
        names = [x.get('name') for x in policy.get('required_workflows', [])]
        if (not isinstance(ci, dict) or not isinstance(digest, str)
                or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or ci.get('source_sha') != head or ci.get('policy_sha256') != digest
                or ci.get('state') not in _CI_STATES or not names
                or set(ci.get('required', [])) != set(names)):
            return snapshot
        stream = row.get('event_stream') or {}
        if stream.get('source_sha') != head:
            return snapshot
        events = stream.get('events', [])
        last = next((e for e in reversed(events) if e.get('kind') == 'ci_observed'), None)
        if not last or last.get('source_sha') != head or last.get('state') != ci['state']:
            return snapshot
        # An event timestamp and durable journal count distinguish newly saved
        # evidence from a stale pass or observation from a prior invocation.
        at = datetime.fromisoformat(last['at'].replace('Z', '+00:00'))
        if at.tzinfo is None or at > updated or count < 1:
            return snapshot
        snapshot['event'] = (at, count)
        snapshot['ci'] = {'state': ci['state'], 'source_sha': head}
        return snapshot
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError):
        # Diagnostics are subordinate to the original child exit.
        return None


def _observe_required_ci(repo: Path, runtime: Path, sid: str, policy: dict, args) -> int:
    before = _ci_failure_snapshot(repo, sid, policy)
    try:
        return v3.observe_delivery_ci(repo, runtime, sid, checks=args.checks, interval=args.interval)
    except v3.NativeCommandRefused as exc:
        after = _ci_failure_snapshot(repo, sid, policy)
        observation = {'state': 'OBSERVATION_UNAVAILABLE', 'required_ci_selected': True,
                       'required_ci_exit': exc.returncode if exc.returncode >= 0 else 128-exc.returncode,
                       'ci24_selected': bool(getattr(args, 'ci24', False)), 'checks_qualified': False}
        details = {'observation': observation}
        if before is not None:
            details['session'] = before['session']
        if (before is not None and after is not None and before['session'] == after['session']
                and after['ci'] is not None and after['event'] is not None
                and after['event'][0] > before['updated']
                and after['updated'] > before['updated']
                and after['events_count'] > before['events_count']):
            observation['state'] = 'BOUND_CI_OBSERVED'
            observation['ci'] = after['ci']
        # A failed child cannot establish qualification, including when a
        # newly recorded CI pass precedes a later receipt/report failure.
        exc.hosted_observation = details
        raise


def _watch(repo: Path, runtime: Path, m: dict, sid: str, args) -> tuple[int,dict]:
    from .native_lifecycle_events import boundary, active_observation, required_ci_metadata, ci24_metadata
    policy=v3.required_ci_preflight(repo,runtime,m)
    if policy is None:
        required_rc=3
    else:
        with boundary('required-ci') as complete:
            required_rc=_observe_required_ci(repo,runtime,sid,policy,args)
            metadata={'session_id':sid, 'provider_observation':True}
            if active_observation() is not None:
                try:
                    metadata=required_ci_metadata(bound_session(repo,sid),sid)
                except (ValueError, RuntimeError, OSError):
                    active_observation().degraded=True
            complete(status='succeeded' if required_rc==0 else 'blocked', rc=required_rc,metadata=metadata)
    data={'required_ci_exit':required_rc,'required_ci_selected':policy is not None,'ci24_selected':args.ci24}
    if args.ci24:
        with boundary('ci24') as complete:
            # Preserve the M6 parent frame; the native tracker owns all reads.
            ci24_rc, receipt = _ci24(repo,sid,args)
            metadata=ci24_metadata(receipt,sid)
            complete(status='succeeded' if ci24_rc==0 else 'blocked',rc=ci24_rc,metadata=metadata)
        data.update(ci24_exit=ci24_rc,ci24=receipt)
        return required_rc or ci24_rc,data
    return required_rc,data


def _ci24(repo: Path, sid: str, args) -> tuple[int,dict]:
    from .qualification_workflows import ci24_track
    record=bound_session(repo,sid)
    pr=record.get('pr') or {}; number=pr.get('number')
    head=record['head_sha']
    require(record.get('source_binding')=='matching' and type(number) is int and number>0
            and pr.get('head_sha')==head, 'CI24 requires exact native PR evidence')
    before=identity(repo,clean=True)
    require(before['source_sha']==head and before['branch']==record['head']
            and before['repository'].casefold()==record['repository'].casefold(),
            'CI24 native session source drift')
    from .lifecycle_live import ci24_display
    with ci24_display(repository=record['repository'], source_sha=head, pr_number=number, session_id=sid):
        result=ci24_track(repo,approved=False,pr_number=number,checks=args.ci24_checks,interval=args.interval)
        after_record=bound_session(repo,sid)
        after_pr=after_record.get('pr') or {}
        require(identity(repo,clean=True)==before and after_record.get('source_binding')=='matching'
                and after_record.get('head_sha')==head and after_record.get('head')==record['head']
                and after_record.get('repository')==record['repository']
                and after_pr.get('number')==number and after_pr.get('head_sha')==head,
                'CI24 native session source drift during observation')
        require(result.get('source_sha')==head and result.get('pr_number')==number
                and str(result.get('repository') or '').casefold()==record['repository'].casefold()
                and result.get('event')=='pull_request', 'CI24 receipt does not bind native PR source')
        if result.get('ci_verified') is True:
            require(result.get('state')=='PASS_CI24_VERIFIED' and result.get('qualification_scope')=='exact-source'
                    and result.get('tested_source_sha')==head and type(result.get('run_id')) is int
                    and result['run_id']>0 and result.get('qualification_complete') is True,
                    'CI24 receipt lacks exact native qualification')
        return (0 if result.get('ci_verified') is True else 3), result


def verify_validation_dependencies(profile: dict) -> None:
    """Check executable test prerequisites only when a new apply is required."""
    from .host_capabilities import probe_validation_python
    observation=probe_validation_python(profile['dependencies'])
    require(not observation['broken'], 'required local validation Python dependency import failed')
    if observation['missing']:
        raise MissingValidationDependencies(observation['missing'])


def verify_profile_source(repo: Path, manifest: dict, payload: dict[str,bytes], profile: dict,
                          *, dependencies: bool = True) -> dict:
    """Review selected paths and the fixed hosted provider before native apply.

    A package cannot supply its own workflow, skip flags or dependency install.
    The existing full CI24 runner collects every test module independently.
    """
    source=manifest['source']['source_sha']
    from . import launcher_v4_package as contract
    deleted=deletion_paths(manifest)
    if profile.get('schema')==contract.FORWARD_SCHEMA:
        repository=manifest['source']['repository']
        require(manifest['plan']==contract.validation_profile(profile,repository,manifest['plan']['changes']),
                'forward validation contract differs')
        if profile['recipe'] is not None:
            baseline={'schema':contract.RECIPE_SCHEMA,'recipe':profile['recipe'],'dependencies':[],
                      'local_pytest':[],'hosted_pytest':[],'hosted_provider':'none'}
            # Verify baseline's own input roster using the exact source, but
            # let the combined profile own changed-test coverage.
            baseline_manifest={**manifest,'plan':contract.validation_profile(baseline,repository,[])}
            verify_profile_source(repo,baseline_manifest,payload,baseline,dependencies=False)
        for path in profile['local_unittest']:
            require(path not in deleted, 'declared unittest module deleted from reviewed postimage')
            if path not in payload:
                result=_git(repo,'ls-tree',source,'--',path).splitlines()
                require(len(result)==1 and result[0].split('\t',1)[-1]==path
                        and result[0].split()[0] in ('100644','100755')
                        and result[0].split()[1]=='blob','declared unittest module missing from reviewed postimage')
        if dependencies:
            verify_validation_dependencies(profile)
        return {'local_required':len(manifest['plan']['validation']['tests']),
                'hosted_modules':0,'hosted_provider':'none','hosted_acceptance':'NOT_APPLICABLE'}
    if profile.get('schema')==contract.RECIPE_SCHEMA:
        repository=manifest['source']['repository']
        require(manifest['plan']==contract.validation_profile(profile,repository,manifest['plan']['changes']),
                'recipe validation contract differs')
        scripts,discovery=contract.recipe_requirements(profile,repository)
        # Read only exact source objects and the reviewed postimage delta.
        # Git output uses NUL delimiters to avoid quoting/path confusion.
        from .launcher_v4_author import _git_bytes
        def regular_paths(root):
            raw=_git_bytes(repo,'ls-tree','-r','-z',source,'--',root,limit=8*1024*1024)
            result=set()
            for row in raw.split(b'\0'):
                if not row: continue
                meta,name=row.split(b'\t',1);mode,kind,_=meta.decode('ascii').split()
                if mode in ('100644','100755') and kind=='blob':
                    result.add(name.decode('utf-8'))
            return result-deleted
        for script in scripts:
            require(script in payload or script in regular_paths(script),'required recipe script absent')
        for root,pattern in discovery:
            require(any(contract.recipe_covered(path,[(root,pattern)]) for path in regular_paths(root)|set(payload)),
                    'required recipe discovery roster empty')
        if dependencies:
            verify_validation_dependencies(profile)
        return {'local_required':len(contract.recipe_tests(profile,repository)),
                'hosted_modules':0,'hosted_provider':'none','hosted_acceptance':'NOT_APPLICABLE'}
    modules={x.split('::')[0] for x in profile['local_pytest']}|set(profile['hosted_pytest'])
    # A complete hosted roster can contain hundreds of modules. Read one
    # immutable tree, rather than spawning one Git process per unchanged file.
    unchanged=modules-set(payload)
    bulk=None
    if len(unchanged)>=16:
        from .launcher_v4_author import _git_bytes
        raw=_git_bytes(repo,'ls-tree','-r','-z',source,'--','tests',limit=8*1024*1024)
        bulk=set();seen=set()
        for row in raw.split(b'\0'):
            if not row: continue
            metadata,name=row.split(b'\t',1)
            mode,kind,_=metadata.decode('ascii').split()
            path=name.decode('utf-8')
            require(path not in seen,'ambiguous committed test inventory')
            seen.add(path)
            if kind=='blob' and mode in ('100644','100755'):
                bulk.add(path)
    for path in sorted(modules):
        require(path not in deleted, 'declared test module deleted from reviewed postimage')
        if path not in payload:
            if bulk is not None:
                require(path in bulk,'declared test module missing from reviewed postimage')
            else:
                result=_git(repo,'ls-tree',source,'--',path).splitlines()
                require(len(result)==1 and result[0].split('\t',1)[-1]==path
                        and result[0].split()[0] in ('100644','100755')
                        and result[0].split()[1]=='blob','declared test module missing from reviewed postimage')
    if profile['hosted_provider']==CI24_PROVIDER:
        require(manifest['source']['repository'].casefold()=='mikeyphw/devtool','hosted provider repository differs')
        for path,blob in CI24_BLOBS.items():
            require(path not in payload and path not in deleted and _git(repo,'rev-parse',source+':'+path)==blob,
                    'reviewed hosted provider source differs; no deferral allowed')
    if dependencies:
        verify_validation_dependencies(profile)
    local=profile['local_pytest']
    # Profile v1 is unchanged: these are selector counts, never claims about
    # pytest case counts or hosted acceptance. Keep the full hosted roster in
    # the bound package, not the terminal/clipboard result.
    return {'local_required':len(local),'hosted_modules':len(profile['hosted_pytest']),
            'hosted_provider':profile['hosted_provider'],'hosted_acceptance':'PENDING' if profile['hosted_pytest'] else 'NOT_APPLICABLE',
            'local_selectors':list(local),'local_argv':list(manifest['plan']['validation']['tests'][0]['command']),
            'local_selection_unit':'pytest selector (parameterized cases may expand)',
            'local_reasons':{selector:('reviewed exact local regression' if '::' in selector else 'reviewed full local module')
                             for selector in local},
            'hosted_roster_sha256':sha(contract.canonical(profile['hosted_pytest']))}


def execute(args, package: Package) -> tuple[int,dict]:
    if package.protocol == MERGE_SCHEMA:
        from .launcher_v4_merge import execute_merge
        return execute_merge(args,package)
    repo=args.repo; runtime=args.runtime; entry=args.entry or package.current
    m,payload=package.native(entry)
    v3.verify_manifest(m)
    action=args.action
    require(action in ACTIONS,'unknown native route')
    require(action in ('diagnose','lifecycle') or not (getattr(args,'primary',None) or getattr(args,'approve_prepare',False)),'unexpected preparation route')
    require(action not in MUTATING or entry==package.current,'historical operation cannot mutate')
    require(action!='apply' or args.approve_apply,'explicit native apply approval required')
    require(action!='deliver' or args.approve_remote,'explicit remote approval required')
    require(action=='lifecycle' or (action in ('recover','adopt')) == args.approve_recovery,'explicit native recovery/adoption approval required only for recovery routes')
    explicit_artifact=bool(args.recovery_artifact and args.recovery_sha256)
    require(bool(args.recovery_artifact)==bool(args.recovery_sha256) and (not explicit_artifact or action in ('recover','adopt')),'invalid original artifact binding')
    require(action not in ('recover','adopt') or explicit_artifact or package.protocol==PROJECT_SCHEMA,'original native artifact and independent digest required')
    require(bool(args.preallocation_proof)==bool(args.preallocation_sha256) and (args.preallocation_proof is None or action=='recover'),'invalid preallocation proof route')
    require(not args.approve_remote or action in ('apply','deliver','lifecycle'),'remote approval is not valid on this route')
    require(not args.approve_apply or action in ('apply','lifecycle'),'apply approval is not valid on this route')
    require(not args.ci24 or (action in ('apply','deliver','lifecycle') and args.approve_remote),'CI24 continuation requires remote delivery approval')
    require(action not in SESSION_ACTIONS or args.session_id,'exact native session id required')
    require(action in SESSION_ACTIONS or args.session_id is None,'unexpected session id')
    require(1<=args.checks<=60 and 1<=args.interval<=120 and 1<=args.ci24_checks<=960,'invalid polling bounds')
    require(separate(repo,runtime),'native runtime overlaps target')
    attested=attest_runtime(runtime,m['devtool']['runtime_compatibility'],mutation=action in MUTATING)
    require(attested.commit==args.runtime_commit and attested.tree==args.runtime_tree,'authorized native runtime changed')
    if 'deletion_contract' in m:
        from .launcher_v4_package import require_deletion_runtime
        require_deletion_runtime(_git(runtime,'show',attested.commit+':devtool/launcher_v4_package.py'))
    provenance=m['devtool']
    require(_git(runtime,'rev-parse',provenance['source_sha']+'^{tree}')==provenance['source_tree']
            and _git(runtime,'rev-parse',provenance['source_sha']+':devtool/launcher_contract_v3.py')==provenance['module_blob']
            and _git(runtime,'rev-parse',provenance['source_sha']+':devtool/core_cli_schema.json')==provenance['schema_blob'], 'original runtime provenance differs')
    if action in ('diagnose','lifecycle'):
        from .launcher_v4_lifecycle import operate
        return operate(args,package)
    actual=current_source(repo,m,clean=(action in MUTATING and action!='recover') or action=='check')
    profile=package.profile(entry)
    if profile is not None and action in ('check','apply','policy'):
        placement=verify_profile_source(repo,m,payload,profile,dependencies=action!='policy')
        require(not (action=='apply' and args.approve_remote and profile['hosted_provider']==CI24_PROVIDER and not args.ci24),'deferred tests require explicit CI24 tracking on approved delivery')
    else: placement=None
    if action=='check':
        v3.check_source(repo,m);prove_post_tree(repo,m,payload,package.entry(entry)['post_tree']);v3.runtime_probe(repo,runtime,m)
        from .native_validation_plan import normalize
        return 0,{'source':actual,'runtime':attested.as_dict(),'validation':normalize(m['plan']).to_dict(),'snapshot_only':True,**({'test_placement':placement} if placement is not None else {})}
    if action=='inventory': return 0,execution_inventory(repo)
    if action=='capabilities':
        from .host_capabilities import observe
        return 0,observe()
    if action=='qualification':
        from .qualification_workflows import qualify_status
        return 0,qualify_status(repo)
    if action=='recovery-plan' and package.protocol==PROJECT_SCHEMA:
        prove_post_tree(repo,m,payload,package.entry(entry)['post_tree']);prove_history(repo,package)
        from .launcher_v4_recovery import recover_package
        return 0,recover_package(repo,m,payload,package.entry(entry)['post_tree'],approved=False)
    if action=='recovery-plan':
        from .overlay.recovery import overlay_recovery_plan
        return 0,overlay_recovery_plan(repo)
    if action=='policy':
        from .delivery_ci_policy import load_policy, DeliveryCIPolicyError
        from .native_validation_plan import normalize
        try: ci=load_policy(repo,expected_repository=m['source']['repository'],expected_base=m['delivery']['base']).receipt()
        except DeliveryCIPolicyError: ci={'status':'UNVERIFIED','release_qualified':False}
        return 0,{'required_ci':ci,'validation':normalize(m['plan']).to_dict(),'source':actual,**({'test_placement':placement} if placement is not None else {})}
    if action in ('recover','adopt'):
        post=package.entry(entry)['post_tree'];source=m['source']
        require(actual['source_tree'] in (source['source_tree'],post),'worktree outside reviewed recovery scope')
        prove_post_tree(repo,m,payload,post);prove_history(repo,package)
        if action=='recover' and not explicit_artifact:
            require(args.preallocation_proof is None,'automatic discovery does not accept caller proof override')
            from .launcher_v4_recovery import recover_package
            return 0,recover_package(repo,m,payload,post,approved=True)
        if action=='adopt' and not explicit_artifact:
            from .launcher_v4_recovery import committed_artifact
            args.recovery_artifact,args.recovery_sha256=committed_artifact(repo,m,payload,actual['source_sha'])
        meta=verify_native_artifact(args.recovery_artifact,args.recovery_sha256,m,payload)
        if action=='recover':
            from .native_interruption import recover,manifest_scope
            proof=strict_json(pinned_read(args.preallocation_proof,args.preallocation_sha256,limit=1024*1024)) if args.preallocation_proof else None
            return 0,recover(repo,approved=True,manifests=(manifest_scope(meta),),result_tree=post,preallocation=proof)
        require(actual['source_tree']==post and _git(repo,'rev-parse','HEAD^')==source['source_sha'],'reviewed committed postimage not present')
        from .delivery_session import inventory
        existing=[row for row in inventory(repo) if row.get('head_sha')==actual['source_sha']]
        require(len(existing)<=1,'ambiguous native committed sessions; preserve for recovery')
        if existing:
            record=session_for(repo,package,entry,existing[0]['id'])
            require(record['overlay']['sha256']==args.recovery_sha256,'existing session belongs to another artifact')
            return 0,{'session':record,'adopted':False,'operation_replayed':False}
        adopted=v3.native_adopt_committed(repo,runtime,args.recovery_artifact,actual['source_sha'],base=m['delivery']['base'])
        return 0,{'session':session_for(repo,package,entry,adopted['id']),'adopted':True,'operation_replayed':False}
    historical=None
    if args.ci24 and action in ('apply','deliver'):
        source=m['source'];post=package.entry(entry)['post_tree']
        # Refuse unsupported or drifted CI24 before any native apply or remote
        # push. The lifecycle route uses the same reviewed provider admission.
        from . import ci24_profiles as providers
        from .ci24_historical import Profile as HistoricalProfile, select as historical_select
        from .ci24_receiver import Profile as EvidenceProfile, validate_transition
        historical=historical_select(repo,actual['source_sha'],m['source']['repository']) if action=='deliver' else None
        if historical is not None:
            require(actual['source_tree']==post and _git(repo,'rev-parse','HEAD^')==source['source_sha'],
                    'historical observation requires the exact already-committed package postimage')
            providers.bind(repo,actual['source_sha'],historical)
        else:
            provider=providers.select(repo,m['source']['source_sha'],m['source']['repository'])
            require(not isinstance(provider,HistoricalProfile),'historical review cannot authorize fresh apply')
            providers.bind(repo,m['source']['source_sha'],provider)
            deleted=deletion_paths(m)
            changed=set(payload)|deleted
            require(not changed.intersection(dict(provider.pins)), 'CI24 producer changes require separate review')
            if isinstance(provider,EvidenceProfile):
                validate_transition(repo,m['source']['source_sha'],provider,payload,**({'deleted':deleted} if deleted else {}))
            if provider.id==providers.ICERAVEN.id:
                require(not any(path.startswith('tests/') and path.endswith('.py') for path in changed),
                        'CI24 unittest roster changes require separate review')
            if action=='deliver': providers.bind(repo,actual['source_sha'],provider)
    if action=='apply':
        v3.check_source(repo,m)
        prove_post_tree(repo,m,payload,package.entry(entry)['post_tree'])
        prove_history(repo,package)
        if args.approve_remote: v3.required_ci_preflight(repo,runtime,m)
        from .launcher_v4_failure import run_snapshot, observe_failed_apply
        before=run_snapshot(repo)
        try:
            rc=v3.apply_package(repo,runtime,m,{'payload/'+k:v for k,v in payload.items()},False)
        except v3.NativeCommandRefused as exc:
            exc.apply_failure=observe_failed_apply(repo,m,payload,before=before,fresh=True)
            raise
        require(rc==0,'native apply did not complete')
        from .delivery_session import inventory
        head=identity(repo,clean=False)['source_sha']
        require(_git(repo,'rev-parse','HEAD^{tree}')==package.entry(entry)['post_tree'], 'native postimage differs; recover original transaction, do not replay')
        rows=[row for row in inventory(repo) if row.get('head_sha')==head and row.get('native_apply',{}).get('commit')==head]
        require(len(rows)==1,'native session identity unavailable or ambiguous; do not replay')
        sid=rows[0]['id']; record=session_for(repo,package,entry,sid)
        if args.approve_remote:
            v3.push_pr(repo,runtime,m,sid)
            verify_remote_session(repo,sid)
            rc,observed=_watch(repo,runtime,m,sid,args)
            return rc,{'session':session_for(repo,package,entry,sid),'observation':observed}
        return 0,{'session':record,'remote_requested':False}
    record=session_for(repo,package,entry,args.session_id)
    if action=='status': return 0,record
    if action=='report': return 0,bound_session(repo,args.session_id,receipt=True)
    if action=='resume':
        from .delivery_session import resume
        return 0,resume(args.session_id)
    require(record.get('source_binding')=='matching' and actual['source_sha']==record['head_sha'],'native session source drift')
    v3.runtime_probe(repo,runtime,m)
    if action=='deliver':
        require(profile is None or profile['hosted_provider']!=CI24_PROVIDER or args.ci24,'deferred tests require explicit CI24 tracking on approved delivery')
        from .native_lifecycle_events import boundary
        with boundary('remote-policy') as complete:
            policy = v3.required_ci_preflight(repo,runtime,m)
            complete(metadata={'policy_present':policy is not None})
        with boundary('deliver') as complete:
            if historical is None:
                v3.push_pr(repo,runtime,m,args.session_id)
            verify_remote_session(repo,args.session_id)
            if historical is not None:
                require((record.get('pr') or {}).get('number')==historical.review['pr_number'], 'historical observation requires the exact original native PR session')
            complete(metadata={'session_id':args.session_id,'head_sha':record['head_sha']})
        rc,observed=_watch(repo,runtime,m,args.session_id,args)
        return rc,{'session':session_for(repo,package,entry,args.session_id),'observation':observed}
    if action=='ci24': return _ci24(repo,args.session_id,args)
    if action=='ci':
        policy=v3.required_ci_preflight(repo,runtime,m)
        rc=3 if policy is None else _observe_required_ci(repo,runtime,args.session_id,policy,args)
        return rc,{'session':session_for(repo,package,entry,args.session_id),'required_ci_exit':rc}
    raise PackageError('unknown native route')


def parser() -> argparse.ArgumentParser:
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=ACTIONS);p.add_argument('--package',type=Path,required=True)
    p.add_argument('--sha256',required=True);p.add_argument('--entry');p.add_argument('--repo',type=Path,required=True)
    p.add_argument('--runtime',type=Path,required=True);p.add_argument('--runtime-commit',required=True);p.add_argument('--runtime-tree',required=True)
    p.add_argument('--session-id');p.add_argument('--approve-apply',action='store_true');p.add_argument('--approve-remote',action='store_true')
    p.add_argument('--ci24',action='store_true');p.add_argument('--checks',type=int,default=25);p.add_argument('--interval',type=int,default=8)
    p.add_argument('--ci24-checks',type=int,default=960);p.add_argument('--predecessor',type=Path)
    p.add_argument('--approve-transition',action='store_true');p.add_argument('--result',type=Path,required=True)
    p.add_argument('--approve-recovery',action='store_true');p.add_argument('--recovery-artifact',type=Path);p.add_argument('--recovery-sha256')
    p.add_argument('--preallocation-proof',type=Path);p.add_argument('--preallocation-sha256')
    p.add_argument('--primary',type=Path);p.add_argument('--approve-prepare',action='store_true')
    return p


def main(argv=None) -> int:
    args=parser().parse_args(argv)
    data={};rc=2
    try:
        package=load(args.package,args.sha256)
        if args.action in ('apply','lifecycle') and package.kind=='cumulative':
            from .launcher_v4_package import verify_transition
            require(args.approve_transition and args.predecessor is not None,'explicit cumulative predecessor required')
            verify_transition(load(args.predecessor,package.previous),package)
        else: require(not args.approve_transition and args.predecessor is None,'unexpected transition approval')
        rc,data=execute(args,package)
    except v3.NativeCommandRefused as exc:
        rc=exc.returncode if exc.returncode>=0 else 128-exc.returncode
        data={'error_type':'NativeCommandRefused','native_exit':rc,'recovery_required':True,
              **refusal_details(exc,'native-child')}
        data.update(refusal_code='NATIVE_CHILD_FAILED', remediation='Inspect the original native child receipt before retrying.')
        if getattr(exc,'apply_failure',None) is not None:
            data['apply_failure']=exc.apply_failure
        if getattr(exc,'hosted_observation',None) is not None:
            data.update(exc.hosted_observation)
        if getattr(exc,'execution_ref',None) is not None: data['execution_ref']=exc.execution_ref
        print(refusal_line(data),file=sys.stderr)
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        data={'error_type':type(exc).__name__,'recovery_required':args.action in MUTATING,
              **refusal_details(exc,'native-preflight')}
        if getattr(exc,'execution_ref',None) is not None: data['execution_ref']=exc.execution_ref
        print(refusal_line(data),file=sys.stderr)
    result={'schema':PROTOCOL,'action':args.action,'package_sha256':args.sha256,'exit_code':rc,
            'ok':rc==0,'data':data,'release_qualified':False,'device_qualified':False}
    # Caller owns an isolated private temporary directory. No state journal is written.
    with args.result.open('xb') as f:
        f.write((json.dumps(result,sort_keys=True,allow_nan=False)+'\n').encode())
    # The separately attested runtime owns terminal presentation even when the
    # enclosing carrier uses an older, immutable shared Launcher. In JSON mode
    # the parent deliberately captures the child, so this branch is not selected.
    if all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        try:
            from .launcher_v4 import _render_completion
            _render_completion(result)
        except Exception:
            # Presentation cannot change the already written native result.
            pass
    return rc


if __name__=='__main__':
    raise SystemExit(main())
