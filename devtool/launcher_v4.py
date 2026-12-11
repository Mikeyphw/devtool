"""Shared Devtool Launcher v4 — data interpretation and native delegation only.

Invoke an independently qualified installation with Python -I -B. The package
and the separate native Git runtime require independent exact trust pins.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
from typing import Any

from . import launcher_v4_package as package
from . import execution_identity as correlation
from . import native_refusal as diagnostics
from . import notification_broker as notifications
from .host_capabilities import canonical_host_path, publish_atomic_noreplace
from .host_context import detect_host_context, display_home
from .native_runtime_preflight import attest_runtime, _regular_root, _git
from .native_source_identity import separate, runtime_inventory
from .launcher_v4_install import install, inspect as inspect_install, build as build_executable

VERSION=package.VERSION
NATIVE_SCHEMA='devtool.launcher-native.v1'
RESULT_SCHEMA='devtool.launcher-result.v1'
ACTIONS=('check','inventory','policy','capabilities','qualification','recovery-plan',
         'status','report','resume','apply','recover','adopt','deliver','ci','ci24','diagnose','lifecycle')
EXECUTION={'apply','recover','adopt','deliver','ci','ci24','lifecycle'}
SESSION_ACTIONS={'status','report','resume','deliver','ci','ci24'}
# Constant code only. No user/package strings are inserted into Python source.
NATIVE_BOOT=('import sys; sys.path.insert(0, sys.argv.pop(1)); '
             'from devtool.launcher_v4_native import main; raise SystemExit(main())')
MAX_RESULT=8*1024*1024


def state_root() -> Path:
    return canonical_host_path(Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')/'devtool/launcher-v4')


def _private(path: Path) -> Path:
    path=canonical_host_path(path)
    package.require('..' not in path.parts and not any(p.is_symlink() for p in (path,*path.parents))
                    and not str(path).startswith(('/sdcard/','/storage/','/mnt/media_rw/')), 'unsafe Launcher state path', code='STATE_UNSAFE_LAUNCHER_STATE_PATH')
    path.mkdir(parents=True,mode=0o700,exist_ok=True)
    info=path.stat()
    package.require(path.is_dir() and info.st_uid==os.geteuid() and not info.st_mode&0o077, 'Launcher state must be private', code='STATE_LAUNCHER_STATE_MUST_BE_PRIVATE')
    return path


def _secrets() -> tuple[str,...]:
    return tuple(sorted({v for k,v in os.environ.items() if len(v)>=4 and re.search(r'TOKEN|SECRET|PASSWORD|PRIVATE_KEY|AUTHORIZATION|CREDENTIAL',k,re.I)},key=len,reverse=True))


def redact(text: str, secrets: tuple[str,...]=()) -> str:
    for secret in secrets: text=text.replace(secret,'[REDACTED]')
    text=re.sub(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))','',text)
    text=re.sub(r'\b(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]{8,}\b','[REDACTED_TOKEN]',text)
    text=re.sub(r'(?i)\b(authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s,;]+',r'\1[REDACTED]',text)
    text=re.sub(r'(?i)(https?://)[^\s/@]+(?::[^\s/@]*)?@',r'\1[REDACTED]@',text)
    text=re.sub(r'(?i)\b([\w.-]*(?:token|secret|password|private_key|credential)[\w.-]*\s*[:=]\s*)["\']?[^\s,"\';}]+',r'\1[REDACTED]',text)
    return ''.join(c for c in text if c in '\n\t' or c.isprintable())


def _json_safe(value: Any, secrets: tuple[str,...]) -> Any:
    if isinstance(value,str): return redact(value,secrets)
    if isinstance(value,list): return [_json_safe(x,secrets) for x in value]
    if isinstance(value,dict):
        return {redact(k,secrets):('[REDACTED]' if re.search(r'(?i)^(token|secret|password|private_key|authorization|credential_value)$',k) else _json_safe(v,secrets)) for k,v in value.items()}
    return value


# Bounds apply to diagnostic details, not to the native process or its stream.
TRANSCRIPT_DIGEST_BYTES = 2 * 1024 * 1024
TRANSCRIPT_DIGEST_ROWS = 1024
TRANSCRIPT_STAGE_ROWS = 4096
# Only the fixed native live command labels may cross this log boundary. A
# project can print arbitrary lookalike markers; they are observations only.
TRANSCRIPT_STAGES = frozenset({
    'native-validate-overlay', 'native-push', 'native-pr', 'native-source-bound-ci',
    'native-saved-report', 'native-atomic-apply-and-commit',
})


class Transcript:
    """Bounded sanitized facts; never a second transaction or terminal log."""
    def __init__(self, root: Path, action: str, digest: str, *, tty: bool, identity=None):
        self.root=_private(root/'logs')
        fd,name=tempfile.mkstemp(prefix='invocation-',suffix='.jsonl',dir=self.root)
        self.path=Path(name);self.stream=os.fdopen(fd,'w',encoding='utf-8');self.incomplete=False
        self.tty=tty;self.closed=False;self.native_started=False;self.stream_finished=False
        self.package_verified=False;self.active_boundary=None
        self.digest_rows=0;self.digest_bytes=0;self.omitted_digest_rows=0
        self.stage_rows=0;self.omitted_stage_rows=0;self.oversized_lines=0
        self.unrecognized_markers=0;self.open_stages=[];self.unmatched_stages=0
        self.event('start',action=action,package_sha256=digest,coverage='native-terminal-boundary' if tty else 'classified-native-stream',
                   **({'execution_identity':correlation.validate(identity)} if identity is not None else {}))

    def event(self, kind: str, **facts) -> None:
        if self.incomplete: return
        try: self.stream.write(json.dumps({'event':kind,**facts},sort_keys=True,allow_nan=False)+'\n');self.stream.flush()
        except OSError: self.incomplete=True

    def boundary(self, stage: str, phase: str, **facts) -> None:
        # Callers use only fixed labels/typed facts, never exception text or argv.
        if phase=='BEGIN': self.active_boundary=stage
        elif self.active_boundary==stage: self.active_boundary=None
        self.event('launcher-stage',stage=stage,phase=phase,**facts)

    def failed_boundary(self, phase: str, fallback: str) -> None:
        self.boundary(self.active_boundary or fallback,phase)

    def captured(self, raw: bytes) -> None:
        # Chunk digests are optional bounded details. Stage recognition continues
        # even after that budget has been exhausted. The relay owns the total.
        if self.digest_rows<TRANSCRIPT_DIGEST_ROWS and self.digest_bytes+len(raw)<=TRANSCRIPT_DIGEST_BYTES:
            self.event('native-output',bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
            self.digest_rows+=1;self.digest_bytes+=len(raw)
        else:
            self.omitted_digest_rows+=1
        for line in raw.split(b'\n'):
            line=line.removesuffix(b'\r')
            match=re.fullmatch(rb'LAUNCHER_NATIVE_(BEGIN|END) stage=([a-z0-9-]{1,100})(?: rc=([0-9]{1,3}))?',line)
            if not match:
                if line.startswith((b'LAUNCHER_NATIVE_BEGIN',b'LAUNCHER_NATIVE_END')): self.unrecognized_markers+=1
                continue
            phase=match[1].decode();stage=match[2].decode();rc=int(match[3]) if match[3] else None
            if stage not in TRANSCRIPT_STAGES or (phase=='BEGIN')!=(rc is None):
                self.unrecognized_markers+=1
                continue
            if self.stage_rows>=TRANSCRIPT_STAGE_ROWS:
                self.omitted_stage_rows+=1
                continue
            self.stage_rows+=1
            if phase=='BEGIN': self.open_stages.append(stage)
            elif self.open_stages and self.open_stages[-1]==stage: self.open_stages.pop()
            else: self.unmatched_stages+=1
            self.event('native-stage',phase=phase,stage=stage,exit=rc)

    def coverage(self, result: dict) -> dict:
        reasons=[]
        if self.native_started:
            if self.tty: reasons.append('native-terminal-not-captured')
            elif not self.stream_finished: reasons.append('native-stream-not-complete')
            if not result.get('native_result_verified'): reasons.append('native-result-unverified')
        if result.get('signal_received') or result.get('error_type')=='KeyboardInterrupt': reasons.append('operator-interrupted')
        if self.oversized_lines: reasons.append('oversized-lines-omitted')
        if self.omitted_stage_rows: reasons.append('stage-record-budget-exhausted')
        if self.unrecognized_markers: reasons.append('unrecognized-stage-markers')
        if self.open_stages or self.unmatched_stages: reasons.append('unpaired-stage-markers')
        if self.incomplete: reasons.append('transcript-write-failed')
        # This describes classified observations, never raw-output completeness
        # or proof that every native stage ran or succeeded.
        return {'status':'degraded' if reasons else 'complete',
                'scope':'launcher-boundary' if not self.native_started else ('native-terminal-boundary' if self.tty else 'classified-native-stream'),
                'native_started':self.native_started,'native_stream_complete':self.stream_finished,
                'package_verified':self.package_verified,
                'stage_records':self.stage_rows,'omitted_stage_records':self.omitted_stage_rows,
                'unrecognized_markers':self.unrecognized_markers,'oversized_lines':self.oversized_lines,
                'unpaired_markers':len(self.open_stages)+self.unmatched_stages,
                'omitted_chunk_digests':self.omitted_digest_rows,'reasons':reasons}

    def close(self, result: dict) -> None:
        result['transcript_coverage']=self.coverage(result)
        self.event('coverage',**result['transcript_coverage'])
        diagnostic=diagnostics.result_diagnostic(result)
        if diagnostic is not None:
            self.event('diagnostic',**diagnostic)
        if isinstance(result.get('notification'),dict):
            self.event('notification',**result['notification'])
        self.event('finish',exit_code=result['exit_code'],native_result_verified=result.get('native_result_verified',False))
        self.closed=True
        try: self.stream.flush();os.fsync(self.stream.fileno())
        finally: self.stream.close()
        if self.incomplete: raise OSError('transcript incomplete')
        # Keep a sanitized receipt, not raw native evidence or a session journal.
        # Publish only a complete, fsynced receipt; never overwrite a receipt
        # or expose a partially written JSON file to read-only discovery.
        receipt=self.path.with_suffix('.receipt.json')
        fd,name=tempfile.mkstemp(prefix='.receipt-',dir=self.root)
        staged=Path(name)
        try:
            with os.fdopen(fd,'w',encoding='utf-8') as f:
                f.write(json.dumps(_json_safe(result,_secrets()),sort_keys=True,allow_nan=False)+'\n');f.flush();os.fsync(f.fileno())
            publish_atomic_noreplace(staged,receipt)
        finally: staged.unlink(missing_ok=True)


def _open_transcript(args, identity):
    root=state_root()
    # Validate separation BEFORE creating a directory, including a missing
    # preparation target. Refusals must not dirty a target or runtime.
    paths=[args.repo,args.runtime,getattr(args,'primary',None)]
    package.require(all(path is None or separate(root,path) for path in paths),
                    'Launcher log state overlaps source', code='STATE_LAUNCHER_LOG_STATE_OVERLAPS_SOURCE')
    tty=not args.json and all(x.isatty() for x in (sys.stdin,sys.stdout,sys.stderr))
    return Transcript(root,args.action,args.sha256,tty=tty,identity=identity)


def _close_transcript(transcript, result):
    result['transcript']=str(transcript.path)
    try: transcript.close(result)
    except (OSError,ValueError,TypeError):
        result['transcript_incomplete']=True
        coverage=result.setdefault('transcript_coverage',transcript.coverage(result))
        coverage['status']='degraded'
        if 'transcript-write-failed' not in coverage['reasons']: coverage['reasons'].append('transcript-write-failed')
    if result['exit_code'] and not result.get('transcript_incomplete'):
        try: print('Optional manual copy (review first): termux-clipboard-set < '+_display_shell_path(transcript.path),file=sys.stderr)
        except OSError: pass


def _display_shell_path(path: Path) -> str:
    """Keep a displayed manual command executable under Zsh (unquoted ~)."""
    raw = str(path)
    shown = display_home(raw)
    if shown != raw and shown.startswith('~/'):
        return '~/' + shlex.quote(shown[2:])
    if shown == '~' and raw != shown:
        return '~'
    return shlex.quote(raw)


def _startup(data: dict, action: str) -> None:
    entry=data['selected']; current=data['current']; source=data['source']
    milestone=next(e['milestone'] for e in data['registry'] if e['id']==entry)
    title=next(x['title'] for x in data['roadmap']['milestones'] if x['id']==milestone)
    rows=[f"{data['project']} · {data['roadmap']['id']} {data['roadmap']['revision']}",
          f"{milestone} · {title}", f"{action} · {entry}"+(' (historical)' if entry!=current else ''),
          f"{source['repository']} · {source['branch']}",f"Source {source['source_sha'][:12]} · tree {source['source_tree'][:12]}"]
    rows.extend(('> ' if item['id']==milestone else '  ')+item['id']+' · '+item['title'] for item in data['roadmap']['milestones'])
    rows=[display_home(redact(row,_secrets())) for row in rows]
    if sys.stderr.isatty() and 'NO_COLOR' not in os.environ:
        try:
            from rich.console import Console
            from rich.text import Text
            console=Console(stderr=True,highlight=False)
            for i,row in enumerate(rows): console.print(Text(row,style='bold cyan' if i==0 else 'default'),overflow='fold')
            sys.stderr.flush()
            return
        except ImportError: pass
    try: width=max(20,os.get_terminal_size(sys.stderr.fileno()).columns)
    except (OSError,ValueError): width=80
    for row in rows:
        for line in textwrap.wrap(row,width=width) or ['']: print(line,file=sys.stderr)
    sys.stderr.flush()


def _completion_rows(result: dict) -> list[tuple[str, str]]:
    """Bounded human projection of an actual result; never a second verdict.

    Only fixed labels, constrained identifiers and typed exit codes are used.
    Unknown fields, provider messages, credentials and paths are never rendered.
    The native receipt and machine transport are unchanged.
    """
    rc = result.get('exit_code')
    action = result.get('action')
    action = action if action in ACTIONS or action == 'inspect' else 'operation'
    verified = (result.get('schema') == NATIVE_SCHEMA or
                result.get('native_result_verified') is True)
    native = result if result.get('schema') == NATIVE_SCHEMA else result.get('native')
    native = native if isinstance(native, dict) else {}
    data = native.get('data')
    data = data if isinstance(data, dict) else {}
    rows = [('Devtool · ' + action, 'bold cyan')]
    if type(rc) is int:
        rows.append((f'Exit {rc} · ' + ('command completed' if rc == 0 else 'command did not complete successfully'),
                     'green' if rc == 0 else 'bold red'))
    else:
        rows.append(('Exit unavailable', 'yellow'))
    if action in EXECUTION or action in SESSION_ACTIONS:
        rows.append(('Native result: ' + ('available' if verified else 'unverified; inspect retained receipts'),
                     'default' if verified else 'yellow'))
    diagnostic=diagnostics.result_diagnostic(result)
    if diagnostic is not None:
        rows.append(('Refusal: '+diagnostic['stage']+'/'+diagnostic['code'], 'yellow'))
        rows.append((diagnostic['remediation'], 'default'))
    if not verified:
        data = {}
    session = data.get('session')
    if not isinstance(session, dict) and action in SESSION_ACTIONS:
        session = data
    if isinstance(session, dict) and session.get('schema') == 'devtool.delivery-session.v1':
        applied = session.get('native_apply')
        applied = applied if isinstance(applied, dict) else {}
        if (session.get('source_binding') == 'matching' and applied.get('state') == 'COMMITTED'
                and applied.get('transaction_status') == 'completed'
                and applied.get('validation_status') in ('ok', 'passed', 'success')
                and applied.get('commit') == session.get('head_sha')):
            head = session.get('head_sha')
            if isinstance(head, str) and re.fullmatch(r'[0-9a-f]{40}', head):
                rows.append(('Native commit: ' + head[:12], 'default'))
        reviewed = session.get('reviewed_merge')
        if isinstance(reviewed, dict) and session.get('source_binding') == 'matching' and reviewed.get('merge_commit') == session.get('head_sha'):
            head = session.get('head_sha')
            if isinstance(head, str) and re.fullmatch(r'[0-9a-f]{40}', head):
                rows.append(('Reviewed merge: ' + head[:12], 'default'))
        sid = session.get('id')
        if isinstance(sid, str) and re.fullmatch(r'[0-9a-f]{32}', sid):
            rows.append(('Session: ' + sid, 'default'))
        rows.append(('Remote: ' + ('verified by native session' if session.get('remote_verified') is True
                                  else 'not verified'), 'default'))
    observed = data.get('observation')
    observed = observed if isinstance(observed, dict) else data
    if action in EXECUTION or action in SESSION_ACTIONS:
        required = observed.get('required_ci_exit')
        if type(required) is int and observed.get('required_ci_selected') is not False:
            rows.append(('Required CI: ' + ('native success' if required == 0 else f'not qualified (exit {required})'),
                         'green' if required == 0 else 'yellow'))
        else:
            rows.append(('Required CI: not observed in this result', 'default'))
        proof = observed if action == 'ci24' else observed.get('ci24')
        if (isinstance(proof, dict) and proof.get('state') == 'PASS_CI24_VERIFIED'
                and proof.get('ci_verified') is True and proof.get('qualification_complete') is True
                and proof.get('qualification_scope') == 'exact-source'
                and isinstance(proof.get('source_sha'), str) and re.fullmatch(r'[0-9a-f]{40}', proof['source_sha'])
                and proof.get('tested_source_sha') == proof['source_sha']
                and type(proof.get('run_id')) is int and proof['run_id'] > 0
                and (not isinstance(session, dict) or session.get('schema') != 'devtool.delivery-session.v1'
                     or proof['source_sha'] == session.get('head_sha'))
                and (action == 'ci24' or observed.get('ci24_exit') == 0) and rc == 0):
            rows.append(('CI24: exact-source native verification PASS', 'green'))
        else:
            rows.append(('CI24: not verified in this result', 'default'))
        guarded = observed.get('merge_after_ci')
        if isinstance(guarded, dict):
            state = guarded.get('state')
            if state in ('MERGE_PLAN_REVIEW_REQUIRED', 'MERGE_RECONCILIATION_REQUIRED',
                         'MERGED_POSTMERGE_VERIFIED', 'MERGED_POSTMERGE_PENDING',
                         'MERGE_CI_NOT_QUALIFIED', 'MERGE_PLAN_UNAVAILABLE'):
                rows.append(('Guarded merge: '+state, 'default'))
            plan = guarded.get('plan') or {}
            digest = plan.get('plan_sha256') if isinstance(plan, dict) else None
            if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest):
                rows.append(('Review exact merge plan SHA-256: '+digest, 'yellow'))
                rows.append(('Inspect complete structured plan; head guarded, base race remains.', 'yellow'))
        rows.append(('Device / release: not qualified', 'default'))
    if result.get('recovery_required') is True or data.get('recovery_required') is True:
        rows.append(('Recovery: inspect original native receipts; do not replay.', 'yellow'))
    return rows


def _render_completion(result: dict) -> None:
    """Best-effort stderr only, after receipt creation and terminal restoration."""
    try:
        rows = _completion_rows(result)
        color = (sys.stderr.isatty() and 'NO_COLOR' not in os.environ
                 and os.environ.get('CLICOLOR') != '0' and os.environ.get('TERM') != 'dumb'
                 and os.environ.get('DEVTOOL_EXECUTION_PRESENTATION') != 'plain'
                 and os.environ.get('DEVTOOL_RICH_LIVE') != '0')
        if color:
            try:
                from rich.console import Console
                from rich.text import Text
                console = Console(stderr=True, highlight=False)
                # Start on a clean line even after a foreground terminal restore.
                console.print()
                for row, style in rows:
                    console.print(Text(row, style=style), overflow='fold')
                sys.stderr.flush()
                return
            except ImportError:
                pass
        try:
            width = max(20, os.get_terminal_size(sys.stderr.fileno()).columns)
        except (OSError, ValueError):
            width = 80
        print('\n' + '\n'.join(line for row, _ in rows for line in textwrap.wrap(row, width=width)),
              file=sys.stderr, flush=True)
    except Exception:
        # A closed output stream or unavailable renderer cannot rewrite a receipt,
        # change native exit status, or authorize another operation.
        pass


def _native_env(repo: Path, runtime: Path, cache: Path) -> dict:
    env={k:v for k,v in os.environ.items() if not k.startswith('GIT_') and not k.startswith('PYTHON')}
    env.update(GIT_NO_REPLACE_OBJECTS='1',GIT_TERMINAL_PROMPT='0',GIT_OPTIONAL_LOCKS='0',
               PYTHONDONTWRITEBYTECODE='1',PYTHONPYCACHEPREFIX=str(cache),PYTHONSAFEPATH='1')
    # Preserve existing canonical native state; never invent a new session root.
    native_path=Path(env.get('DEVTOOL_XDG_DIR') or Path(env.get('XDG_STATE_HOME') or Path.home()/'.local/state')/'devtool/launcher-native').expanduser()
    package.require(native_path.is_absolute(),'native state root must be absolute', code='NATIVE_STATE_UNSAFE')
    native=canonical_host_path(native_path)
    package.require(separate(native,repo) and separate(native,runtime) and not any(p.is_symlink() for p in (native,*native.parents)), 'unsafe native state root', code='NATIVE_STATE_UNSAFE')
    env['DEVTOOL_XDG_DIR']=str(native)
    return env


def _authorize(args, p: package.Package) -> tuple[dict, bytes|None]:
    selected=p.entry(args.entry)['id']; action=args.action
    package.validate_merge_after_ci(args)
    if p.protocol == package.MERGE_SCHEMA:
        package.require(action not in ('recover','adopt','apply'), 'reviewed merge uses lifecycle, not overlay mutation routes', code='AUTH_REVIEWED_MERGE_USES_LIFECYCLE_NOT_OVERLAY_MUTATION_ROUTES')
    package.require(action not in EXECUTION or selected==p.current,'historical registry entry is read-only', code='AUTH_HISTORICAL_REGISTRY_ENTRY_IS_READ_ONLY')
    package.require(action!='apply' or args.approve_apply,'explicit --approve-apply required', code='APPLY_APPROVAL_REQUIRED')
    package.require(action!='deliver' or args.approve_remote,'explicit --approve-remote required', code='REMOTE_APPROVAL_REQUIRED')
    package.require(action=='lifecycle' or (action in ('recover','adopt'))==args.approve_recovery,
                    'explicit --approve-recovery required only for native recovery/adoption',
                    code='RECOVERY_APPROVAL_REQUIRED' if action=='recover' else 'ADOPTION_APPROVAL_REQUIRED' if action=='adopt' else 'AUTH_EXPLICIT_APPROVE_RECOVERY_REQUIRED_ONLY_FOR_NATIVE_RECOVERY_ADOPTION')
    explicit_artifact=bool(args.recovery_artifact and args.recovery_sha256)
    package.require(bool(args.recovery_artifact)==bool(args.recovery_sha256) and (not explicit_artifact or action in ('recover','adopt')),'invalid original artifact binding', code='AUTH_INVALID_ORIGINAL_ARTIFACT_BINDING')
    package.require(action not in ('recover','adopt') or explicit_artifact or p.protocol==package.PROJECT_SCHEMA,'original native artifact and independent digest required', code='AUTH_ORIGINAL_NATIVE_ARTIFACT_AND_INDEPENDENT_DIGEST_REQUIRED')
    package.require(bool(args.preallocation_proof)==bool(args.preallocation_sha256) and (args.preallocation_proof is None or action=='recover'),'invalid preallocation proof route', code='AUTH_INVALID_PREALLOCATION_PROOF_ROUTE')
    if args.recovery_artifact: package.pinned_read(args.recovery_artifact,args.recovery_sha256,limit=package.MAX_NATIVE_RECOVERY_ARCHIVE_BYTES)
    if args.preallocation_proof: package.pinned_read(args.preallocation_proof,args.preallocation_sha256,limit=1024*1024)
    package.require(not args.approve_apply or action in ('apply','lifecycle'),'unexpected apply approval', code='AUTH_UNEXPECTED_APPLY_APPROVAL')
    package.require(not args.approve_remote or action in ('apply','deliver','lifecycle'),'unexpected remote approval', code='AUTH_UNEXPECTED_REMOTE_APPROVAL')
    package.require(not args.ci24 or (action in ('apply','deliver','lifecycle') and args.approve_remote),'CI24 continuation requires approved delivery', code='AUTH_CI24_CONTINUATION_REQUIRES_APPROVED_DELIVERY')
    package.require((action in SESSION_ACTIONS)==(args.session_id is not None),'exact session id required only on session routes', code='SESSION_ROUTE_ID_REQUIRED')
    if args.session_id is not None: package.token(args.session_id,re.compile(r'[a-f0-9]{32}\Z'),'session id')
    package.require(1<=args.checks<=60 and 1<=args.ci24_checks<=960 and 1<=args.interval<=120,'polling bounds refused', code='AUTH_POLLING_BOUNDS_REFUSED')
    previous=None
    if action in ('apply','lifecycle') and p.kind=='cumulative':
        package.require(args.approve_transition and args.predecessor is not None,'explicit cumulative transition and exact predecessor required', code='AUTH_EXPLICIT_CUMULATIVE_TRANSITION_AND_EXACT_PREDECESSOR_REQUIRED')
        previous=package.pinned_read(args.predecessor,p.previous)
        package.verify_transition(package.load_bytes(previous,p.previous),p)
    else: package.require(not args.approve_transition and args.predecessor is None,'unexpected transition approval', code='AUTH_UNEXPECTED_TRANSITION_APPROVAL')
    if action in ('diagnose','lifecycle'):
        package.require(p.protocol in (package.PROJECT_SCHEMA,package.MERGE_SCHEMA),'lifecycle requires reviewed declarative package; legacy routes remain available', code='AUTH_LIFECYCLE_REQUIRES_REVIEWED_DECLARATIVE_PACKAGE_LEGACY_ROUTES_REMAIN_AVAILABLE')
        package.require(action=='lifecycle' or not getattr(args,'approve_prepare',False),'read-only diagnosis cannot prepare', code='AUTH_READ_ONLY_DIAGNOSIS_CANNOT_PREPARE')
        package.require(not getattr(args,'approve_prepare',False) or getattr(args,'primary',None) is not None,'preparation requires explicit primary repository', code='AUTH_PREPARATION_REQUIRES_EXPLICIT_PRIMARY_REPOSITORY')
    m,_=p.merge(selected) if p.protocol==package.MERGE_SCHEMA else p.native(selected)
    return m,previous


def _notification_text(args, result: dict, invocation: dict | None) -> str:
    """Bounded labels from independently read-back result fields, never raw output."""
    rc=result['exit_code']
    verified=result.get('native_result_verified') is True
    diagnostic=diagnostics.result_diagnostic(result)
    parts=['Devtool '+args.action+': '+('exit '+str(rc) if rc else 'command completed' if verified else 'result unverified')]
    if diagnostic is not None:
        parts.append(diagnostic['stage']+' / '+diagnostic['code'])
    if verified:
        data=result.get('native',{}).get('data',{})
        session=data.get('session',{})
        if isinstance(session,dict):
            repository=session.get('repository')
            if isinstance(repository,str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}',repository):
                parts.append(repository)
            sid=session.get('id')
            if isinstance(sid,str) and re.fullmatch(r'[0-9a-f]{32,64}',sid):
                parts.append('session '+sid[:12])
        observed=data.get('observation',data)
        if isinstance(observed,dict):
            if type(observed.get('required_ci_exit')) is int:
                parts.append('required CI exit '+str(observed['required_ci_exit']))
            proof=observed if args.action=='ci24' else observed.get('ci24')
            if isinstance(proof,dict) and proof.get('state')=='PASS_CI24_VERIFIED' and proof.get('qualification_complete') is True and proof.get('qualification_scope')=='exact-source' and rc==0:
                parts.append('CI24 evidence verified')
            elif args.action=='ci24' or observed.get('ci24_selected') is True:
                parts.append('CI24 not verified')
            if data.get('remote_requested') is False or (args.action in ('apply','lifecycle') and not getattr(args,'approve_remote',False)):
                parts.append('local only; hosted CI not established')
    if invocation is not None:
        key=invocation.get('correlation_id')
        if isinstance(key,str) and re.fullmatch(r'[0-9a-f]{32,64}',key):
            parts.append('run '+key[:12])
    return redact(' · '.join(parts),_secrets()).replace('\n',' ').replace('\t',' ')[:450]


def _notify(args, result: dict, invocation: dict | None) -> None:
    """Explicit --notify owns the final toast, not qualification or device proof."""
    if not getattr(args, 'notify', False) or args.action not in EXECUTION:
        return
    result['notification_submitted']=False
    try:
        if not detect_host_context().termux:
            result['notification']={'schema':notifications.SCHEMA,'state':'not-android'}
            return
        # The Launcher never writes notification state in a target or runtime.
        root=state_root()/'notifications-v1'
        if not all(path is None or separate(root,path) for path in (args.repo,args.runtime,getattr(args,'primary',None))):
            result['notification']={'schema':notifications.SCHEMA,'state':'state-unavailable'}
            return
        rc=result['exit_code']
        verified=result.get('native_result_verified') is True
        diagnostic=diagnostics.result_diagnostic(result)
        needs_action=diagnostic is not None and diagnostic.get('required_approval') is not None
        event='requires_action' if needs_action else 'failed' if rc else 'success' if verified else 'requires_action'
        level,enabled,_=notifications.user_event_policy(event,status=event,requires_action=event=='requires_action')
        del level
        text=_notification_text(args,result,invocation)
        # Exact correlation is used if present, including the pre-native boundary.
        key=notifications.identity(invocation.get('correlation_id') if invocation else None)
        result['notification']=notifications.dispatch(key,'launcher-completion',android=True,root=root,should_emit=enabled,
            channels={'toasts':lambda: notifications.run_helper(['termux-toast','-s',text],backend='termux-toast')}, android_text={'text':text})
        result['notification_submitted']=result['notification']['channels']['toasts']['state'] in {'submitted','acknowledged'}
    except (Exception,SystemExit):
        result['notification']={'schema':notifications.SCHEMA,'state':'notification-unavailable'}


def _read_result(path: Path, args, process_rc: int) -> dict:
    package.require(path.is_file() and not path.is_symlink() and path.stat().st_size<=MAX_RESULT,'native machine result unavailable', code='NATIVE_RESULT_UNVERIFIED')
    # Native result has a bounded independent schema, and is created in a private
    # directory by the independently attested native runtime.
    raw=path.read_bytes()
    value=json.loads(raw.decode('utf-8'),object_pairs_hook=_unique_pairs,parse_constant=_bad_constant)
    package.obj(value,{'schema','action','package_sha256','exit_code','ok','data','release_qualified','device_qualified'},'native result')
    package.require(value['schema']==NATIVE_SCHEMA and value['action']==args.action and value['package_sha256']==args.sha256
                    and type(value['exit_code']) is int and value['exit_code']==process_rc
                    and value['ok'] is (process_rc==0) and isinstance(value['data'],dict)
                    and value['release_qualified'] is False and value['device_qualified'] is False,'native result binding mismatch', code='NATIVE_RESULT_UNVERIFIED')
    if 'diagnostic' in value['data']:
        package.require(process_rc!=0 and diagnostics.verified_projection(value['data']['diagnostic']) is not None,
                        'native result binding mismatch',code='NATIVE_RESULT_UNVERIFIED')
    return value


def _unique_pairs(items):
    result={}
    for k,v in items:
        package.require(k not in result,'duplicate native JSON key', code='NATIVE_RESULT_UNVERIFIED');result[k]=v
    return result


def _bad_constant(_): raise package.PackageError('nonfinite native JSON', code='NATIVE_RESULT_UNVERIFIED')


class NativeSignals:
    """Keep native work owned until exit; never start a competing cancel engine.

    A captured child has a dedicated process group; relay explicit signals
    once to that group. A real terminal already directs job-control signals
    to its foreground native group. For a parent-only signal in terminal
    mode, retain ownership and wait, rather than double-signal or kill a
    different foreground job. Native detached workers retain their own
    recovery/lease authority; never enumerate or kill them here.
    """
    def __init__(self, *, tty: bool):
        self.tty=tty;self.child=None;self.received=None;self.forwarded=False;self.previous={};self.finalizing=False

    def _forward(self):
        if self.tty or self.forwarded or self.received is None or self.child is None:
            return
        # Before wait/reap, this is our own dedicated process group, never a
        # group obtained from an untrusted PID file or external journal.
        self.forwarded=True
        if self.child.returncode is None:
            try: os.killpg(self.child.pid,self.received)
            except ProcessLookupError: pass

    def _signal(self, signum, _frame):
        if not self.finalizing and self.received is None:
            self.received=signum;self._forward()

    def __enter__(self):
        for signum in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP):
            self.previous[signum]=signal.signal(signum,self._signal)
        return self

    def attach(self, child):
        self.child=child;self._forward()

    def detach(self):
        self.child=None

    def finish(self):
        # Once the native child exited and the result was read, preserve the
        # actual terminal receipt even if a later signal arrives while saving.
        self.finalizing=True

    def __exit__(self,*_):
        self.child=None
        for signum,handler in self.previous.items(): signal.signal(signum,handler)


def _relay_tty(argv: list[str], *, cwd: Path, env: dict, signals: NativeSignals, transcript: Transcript|None=None) -> int:
    # Native and terminal share the actual foreground group. The frontend
    # never takes an input lease, creates a second PTY or changes termios.
    with subprocess.Popen(argv,cwd=cwd,env=env) as child:
        if transcript: transcript.native_started=True
        signals.attach(child)
        try:return child.wait()
        finally:signals.detach()


def _relay_capture(argv: list[str], *, cwd: Path, env: dict, transcript: Transcript|None,
                   signals: NativeSignals) -> int:
    # No artificial timeout kills a viable native transaction. Native stages
    # own their own timeouts. The frontend is not a second process supervisor.
    with subprocess.Popen(argv,cwd=cwd,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True) as child:
        if transcript: transcript.native_started=True
        signals.attach(child)
        assert child.stdout is not None
        secrets=_secrets()
        digest=hashlib.sha256();total=0;omitting=False
        while chunk:=child.stdout.readline(65537):
            digest.update(chunk);total+=len(chunk)
            complete=chunk.endswith(b'\n')
            if omitting:
                if complete: omitting=False
                continue
            if not complete and len(chunk)>=65537:
                omitting=True
                if transcript: transcript.oversized_lines+=1
                try: print('[oversized native output line omitted]',file=sys.stderr,flush=True)
                except OSError: pass
                continue
            text=redact(chunk.decode('utf-8',errors='replace'),secrets)
            try: print(text,end='' if text.endswith('\n') else '\n',file=sys.stderr,flush=True)
            except OSError: pass
            if transcript: transcript.captured(chunk)
        if transcript:
            transcript.stream_finished=True
            transcript.event('native-stream-total',bytes=total,sha256=digest.hexdigest())
        try:return child.wait()
        finally:signals.detach()


def run_native(args, p: package.Package, raw: bytes, *, transcript=None, invocation=None) -> dict:
    if invocation is None: invocation=correlation.launcher_identity(p.digest)
    if transcript: transcript.boundary('authorization','BEGIN')
    m,previous=_authorize(args,p)
    if transcript:
        transcript.boundary('authorization','END',exit=0)
        transcript.boundary('runtime-preflight','BEGIN')
    runtime=_regular_root(args.runtime,'native runtime')
    if args.action in ('diagnose','lifecycle') and not args.repo.exists():
        repo=canonical_host_path(args.repo)
        package.require(getattr(args,'primary',None) is not None and not any(x.is_symlink() for x in (repo,*repo.parents)), 'missing target requires safe explicit primary repository', code='PRIMARY_REQUIRED')
        primary=_regular_root(args.primary,'primary')
        package.require(separate(repo,primary) and separate(primary,runtime),'primary, target and runtime must be separate', code='RUNTIME_PRIMARY_TARGET_AND_RUNTIME_MUST_BE_SEPARATE')
    else:
        repo=_regular_root(args.repo,'target')
    package.require(separate(repo,runtime),'runtime and target overlap', code='RUNTIME_AND_TARGET_OVERLAP')
    package.token(args.runtime_commit,package.GIT,'authorized runtime commit');package.token(args.runtime_tree,package.GIT,'authorized runtime tree')
    attested=attest_runtime(runtime,m['devtool']['runtime_compatibility'],mutation=args.action in EXECUTION)
    package.require(attested.commit==args.runtime_commit and attested.tree==args.runtime_tree,'authorized runtime commit/tree mismatch', code='RUNTIME_PIN_MISMATCH')
    blobs=runtime_inventory(runtime,attested.commit,mutation=args.action in EXECUTION)
    if getattr(args,'merge_after_ci',False):
        package.require('devtool/delivery_merge_after_ci.py' in blobs,
                        'Pinned runtime lacks guarded merge continuation; no fallback', code='RUNTIME_PINNED_RUNTIME_LACKS_GUARDED_MERGE_CONTINUATION_NO_FALLBACK')
    package.require('devtool/launcher_v4_native.py' in blobs and 'devtool/launcher_v4_package.py' in blobs,'native v4 interface unavailable; no fallback/repin', code='RUNTIME_INTERFACE_MISSING')
    if p.protocol==package.MERGE_SCHEMA:
        package.require('devtool/launcher_v4_merge.py' in blobs and 'devtool/native_merge_delivery.py' in blobs,
                        'native reviewed merge interface unavailable; no fallback', code='RUNTIME_NATIVE_REVIEWED_MERGE_INTERFACE_UNAVAILABLE_NO_FALLBACK')
        package.require("MERGE_SCHEMA = 'devtool.launcher-reviewed-merge.v1'" in
                        _git(runtime,'show',attested.commit+':devtool/launcher_v4_package.py'),
                        'native reviewed merge protocol unavailable; no fallback', code='RUNTIME_NATIVE_REVIEWED_MERGE_PROTOCOL_UNAVAILABLE_NO_FALLBACK')
        if m['binding']['schema']==package.MERGE_SUCCESSOR_SCHEMA:
            package.require('devtool/reviewed_merge_successor.py' in blobs and 'devtool/reviewed_successor_push.py' in blobs and
                            'MERGE_SUCCESSOR_SCHEMA = '+repr(package.MERGE_SUCCESSOR_SCHEMA) in
                            _git(runtime,'show',attested.commit+':devtool/launcher_v4_package.py'),
                            'native reviewed successor protocol unavailable; no fallback', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    else:
        _, payload = p.native(args.entry)
        payload_bytes = sum(map(len,payload.values()))
        if 'deletion_contract' in m:
            package.require_deletion_runtime(_git(runtime,'show',attested.commit+':devtool/launcher_v4_package.py'))
        if len(m['inventory']) > 48 or payload_bytes > 6 * 1024 * 1024:
            package.require_inventory_runtime(_git(runtime, 'show', attested.commit+':devtool/launcher_v4_package.py'), len(m['inventory']), payload_bytes)
    if args.action in ('diagnose','lifecycle'):
        package.require('devtool/launcher_v4_lifecycle.py' in blobs,'runtime does not support lifecycle v1; no silent upgrade', code='RUNTIME_INTERFACE_MISSING')
    if p.protocol==package.PROJECT_SCHEMA:
        package.require('devtool/launcher_v4_recovery.py' in blobs and 'devtool/launcher_v4_author.py' in blobs,'native declarative package interface unavailable; no fallback', code='RUNTIME_INTERFACE_MISSING')
        if p.profile(args.entry).get('schema')==package.FORWARD_SCHEMA:
            package.require('devtool/launcher_v4_author.py' in blobs and 'devtool/launcher_v4_migrate.py' in blobs,
                            'native forward recipe interface unavailable; no silent upgrade', code='RUNTIME_INTERFACE_MISSING')
            # Version negotiation must precede every native mutating route.
            # A 4.3 runtime has the same filenames but cannot interpret v3.
            package.require_forward_runtime(_git(runtime,'show',attested.commit+':devtool/launcher_v4_package.py'))
        elif p.profile(args.entry).get('schema')==package.RECIPE_SCHEMA:
            package.require('devtool/launcher_v4_migrate.py' in blobs,'native recipe interface unavailable; no silent upgrade', code='RUNTIME_INTERFACE_MISSING')
    if transcript: transcript.boundary('runtime-preflight','END',exit=0)
    supported_identity='devtool/execution_identity.py' in blobs
    tty=not args.json and sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()
    if not args.json: _startup(p.summary(args.entry),args.action)
    if transcript is None and args.action in EXECUTION:
        transcript=_open_transcript(args,invocation)
        transcript.package_verified=True
    result={'schema':RESULT_SCHEMA,'action':args.action,'package_sha256':p.digest,'exit_code':2,
            'ok':False,'native_result_verified':False,'release_qualified':False,'device_qualified':False,
            'execution_identity':invocation,'native_correlation_verified':False}
    with NativeSignals(tty=tty) as signals:
        try:
            if transcript: transcript.boundary('native-setup','BEGIN')
            with tempfile.TemporaryDirectory(prefix='devtool-v4-') as temp:
                tmp=Path(temp); frozen=tmp/'package.zip';frozen.write_bytes(raw);result_file=tmp/'result.json';cache=tmp/'cache'
                env=_native_env(repo,runtime,cache)
                # Exactly one toast owner for an explicitly requested final alert.
                # Keep native notification/HUD channels independent.
                if getattr(args,'notify',False) and args.action in EXECUTION and detect_host_context().termux:
                    env['DEVTOOL_TOASTS']='off'
                argv=[sys.executable,'-I','-B','-X','pycache_prefix='+str(cache),'-c',NATIVE_BOOT,str(runtime),
                      args.action,'--package',str(frozen),'--sha256',p.digest,'--repo',str(repo),'--runtime',str(runtime),
                      '--runtime-commit',attested.commit,'--runtime-tree',attested.tree,'--result',str(result_file),
                      '--entry',p.entry(args.entry)['id'],'--checks',str(args.checks),'--interval',str(args.interval),'--ci24-checks',str(args.ci24_checks)]
                for name in ('approve_apply','approve_remote','ci24','approve_transition','approve_recovery'):
                    if getattr(args,name): argv.append('--'+name.replace('_','-'))
                for name in ('merge_after_ci','approve_merge','acknowledge_base_race'):
                    if getattr(args,name,False): argv.append('--'+name.replace('_','-'))
                if getattr(args,'expected_plan',None) is not None: argv+=['--expected-plan',args.expected_plan]
                if args.action in ('diagnose','lifecycle'):
                    if args.primary is not None: argv+=['--primary',str(args.primary.absolute())]
                    if args.approve_prepare: argv.append('--approve-prepare')
                if args.session_id: argv+=['--session-id',args.session_id]
                if args.recovery_artifact: argv+=['--recovery-artifact',str(args.recovery_artifact.absolute()),'--recovery-sha256',args.recovery_sha256]
                if args.preallocation_proof: argv+=['--preallocation-proof',str(args.preallocation_proof.absolute()),'--preallocation-sha256',args.preallocation_sha256]
                if previous is not None:
                    pred=tmp/'predecessor.zip';pred.write_bytes(previous);argv+=['--predecessor',str(pred)]
                env.pop(correlation.ENV,None)
                with ExitStack() as stack:
                    linked=False
                    if supported_identity:
                        try:
                            stack.enter_context(correlation.handoff(env,'launcher',invocation))
                            linked=True
                        except (OSError,ValueError):
                            env.pop(correlation.ENV,None)
                    if transcript:
                        transcript.boundary('native-setup','END',exit=0)
                        transcript.boundary('native-dispatch','BEGIN')
                    rc=(_relay_tty(argv,cwd=runtime,env=env,signals=signals,transcript=transcript) if tty else _relay_capture(argv,cwd=runtime,env=env,transcript=transcript,signals=signals))
                rc=rc if rc>=0 else 128-rc
                result['process_exit']=rc
                if transcript:
                    transcript.boundary('native-dispatch','END',exit=rc)
                    transcript.boundary('native-readback','BEGIN')
                try:
                    native=_read_result(result_file,args,rc)
                except (OSError,ValueError,TypeError,RecursionError) as exc:
                    result.update(exit_code=rc or 2,error_type=type(exc).__name__,recovery_required=args.action in EXECUTION,
                                  **package.refusal_details(exc,'native-readback'))
                    result.update(diagnostics.fields('NATIVE_RESULT_UNVERIFIED'))
                    print(package.refusal_line(result),file=sys.stderr)
                    if transcript: transcript.boundary('native-readback','REFUSED')
                else:
                    result.update(exit_code=rc,ok=rc==0,native_result_verified=True,native=native)
                    diagnostic=diagnostics.result_diagnostic(result)
                    if diagnostic is not None:
                        result.update(diagnostics.fields(diagnostic['code'],causes=diagnostic['causes']))
                    if transcript: transcript.boundary('native-readback','END',exit=0)
                    # Correlation is an observation, not a replacement native exit
                    # or mutation proof. Historical runtimes stay explicitly unlinked.
                    try:
                        seen=correlation.validate(native['data'].get('execution_identity'))
                        result['native_correlation_verified']=(linked and all(seen.get(k)==v for k,v in invocation.items()))
                    except ValueError:
                        pass
        except KeyboardInterrupt:
            if transcript: transcript.failed_boundary('INTERRUPTED','native-boundary')
            result.update(exit_code=130,error_type='KeyboardInterrupt',recovery_required=args.action in EXECUTION,
                          **diagnostics.fields('NATIVE_EXECUTION_INTERRUPTED'))
        except (OSError,ValueError,RuntimeError,TypeError) as exc:
            if transcript: transcript.failed_boundary('REFUSED','native-boundary')
            result.update(error_type=type(exc).__name__,recovery_required=args.action in EXECUTION,
                          **package.refusal_details(exc,'native-boundary'))
            print(package.refusal_line(result),file=sys.stderr)
        signals.finish()
        if signals.received is not None:
            result.update(exit_code=128+signals.received,ok=False,signal_received=signals.received,
                          recovery_required=args.action in EXECUTION)
            if not result.get('native_result_verified') or result.get('native',{}).get('exit_code') != result['exit_code']:
                result.update(diagnostics.fields('NATIVE_EXECUTION_INTERRUPTED'))
            if transcript: transcript.event('operator-signal',number=signals.received,forwarded=signals.forwarded)
        _notify(args,result,invocation)
        if transcript: _close_transcript(transcript,result)
        return result


def parser() -> argparse.ArgumentParser:
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--version',action='version',version=VERSION)
    sub=p.add_subparsers(dest='action',required=True)
    view=sub.add_parser('inspect',help='Read pinned data without executing native code')
    view.add_argument('--package',type=Path,required=True);view.add_argument('--sha256',required=True);view.add_argument('--entry');view.add_argument('--json',action='store_true')
    for action in ACTIONS:
        q=sub.add_parser(action)
        q.add_argument('--package',type=Path,required=True);q.add_argument('--sha256',required=True);q.add_argument('--entry')
        q.add_argument('--repo',type=Path,required=True);q.add_argument('--runtime',type=Path,required=True)
        q.add_argument('--runtime-commit',required=True);q.add_argument('--runtime-tree',required=True)
        package.merge_after_ci_options(q)
        q.add_argument('--session-id');q.add_argument('--approve-apply',action='store_true');q.add_argument('--approve-remote',action='store_true')
        q.add_argument('--ci24',action='store_true');q.add_argument('--checks',type=int,default=25);q.add_argument('--interval',type=int,default=8);q.add_argument('--ci24-checks',type=int,default=960)
        q.add_argument('--predecessor',type=Path);q.add_argument('--approve-transition',action='store_true');q.add_argument('--notify',action='store_true');q.add_argument('--json',action='store_true')
        q.add_argument('--approve-recovery',action='store_true');q.add_argument('--recovery-artifact',type=Path);q.add_argument('--recovery-sha256')
        q.add_argument('--preallocation-proof',type=Path);q.add_argument('--preallocation-sha256')
        if action in ('diagnose','lifecycle'):
            q.add_argument('--primary',type=Path);q.add_argument('--approve-prepare',action='store_true')
    q=sub.add_parser('build-shared',help='Deterministic shared executable builder; no installation or qualification')
    q.add_argument('--source',type=Path,required=True);q.add_argument('--output',type=Path,required=True)
    for operation in ('install','rollback','recover-install','cleanup-install','installation-status'):
        q=sub.add_parser(operation);q.add_argument('--root',type=Path,default=state_root()/'installation')
        if operation!='installation-status':
            q.add_argument('--expected-current',required=True,help='Exact current SHA-256, or none for an empty installation')
            q.add_argument('--yes',action='store_true')
        if operation=='install': q.add_argument('--artifact',type=Path,required=True);q.add_argument('--sha256',required=True)
        if operation=='cleanup-install': q.add_argument('--sha256',required=True)
    return p


def main(argv=None) -> int:
    argv=list(sys.argv[1:] if argv is None else argv)
    # Preserve the original flag-only v4 apply verb. Positional apply invokes
    # the new native lifecycle; all trust pins and approvals remain explicit.
    if len(argv)>1 and argv[0]=='apply' and not argv[1].startswith('-'):
        argv=['lifecycle','--package',argv[1],*argv[2:]]
    elif len(argv)>1 and argv[0]=='diagnose' and not argv[1].startswith('-'):
        argv=['diagnose','--package',argv[1],*argv[2:]]
    args=parser().parse_args(argv)
    transcript=None;invocation=None
    try:
        if args.action=='build-shared':
            raw=build_executable(args.source)
            fd=os.open(args.output,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
            with os.fdopen(fd,'wb') as stream: stream.write(raw);stream.flush();os.fsync(stream.fileno())
            package.require(args.output.read_bytes()==raw,'shared executable readback failed', code='INSTALL_SHARED_EXECUTABLE_READBACK_FAILED')
            result={'schema':RESULT_SCHEMA,'action':args.action,'sha256':package.sha(raw),'size':len(raw),'qualified':False,'exit_code':0}
        elif args.action in ('install','rollback','recover-install','cleanup-install','installation-status'):
            if args.action=='installation-status': data=inspect_install(args.root)
            else:
                data=install(args.root,artifact=getattr(args,'artifact',None),digest=getattr(args,'sha256',None),
                             expected_current=None if args.expected_current=='none' else args.expected_current,approved=args.yes,
                             operation={'recover-install':'recover','cleanup-install':'cleanup'}.get(args.action,args.action))
            result={'schema':RESULT_SCHEMA,'action':args.action,'data':data,'exit_code':0,'release_qualified':False}
        else:
            if args.action in EXECUTION and package.SHA.fullmatch(args.sha256):
                invocation=correlation.launcher_identity(args.sha256)
                transcript=_open_transcript(args,invocation)
                transcript.boundary('package-validation','BEGIN')
            raw=package.pinned_read(args.package,args.sha256);p=package.load_bytes(raw,args.sha256)
            if transcript:
                transcript.package_verified=True
                transcript.boundary('package-validation','END',exit=0)
            if args.action=='inspect':
                data=p.summary(args.entry)
                if not args.json: _startup(data,args.action)
                result={'schema':RESULT_SCHEMA,'action':args.action,'data':data,'exit_code':0}
            else: result=run_native(args,p,raw,transcript=transcript,invocation=invocation)
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,RecursionError,KeyboardInterrupt) as exc:
        # No untrusted data or raw exception content is copied into the receipt.
        interrupted=isinstance(exc,KeyboardInterrupt)
        details=package.refusal_details(exc,'launcher-preflight')
        print(package.refusal_line(details),file=sys.stderr)
        result={'schema':RESULT_SCHEMA,'action':args.action,'error_type':type(exc).__name__,'exit_code':130 if interrupted else 2,'release_qualified':False,**details}
        if args.action in EXECUTION:
            result.update(native_result_verified=False,device_qualified=False,ok=False)
            if invocation is not None: result.update(package_sha256=args.sha256,execution_identity=invocation,native_correlation_verified=False)
            _notify(args,result,invocation)
            if transcript is not None and not transcript.closed:
                transcript.failed_boundary('INTERRUPTED' if interrupted else 'REFUSED','launcher-preflight')
                _close_transcript(transcript,result)
            elif transcript is None:
                result['transcript_coverage']={'status':'unavailable','scope':'launcher-boundary','native_started':False,'reasons':['invalid-pin-or-unsafe-log-state']}
    # The native runtime owns the interactive completion summary. In captured
    # human mode or preflight refusal, this frontend renders the available result.
    # Never insert a second stdout record: the immutable outer parser requires it.
    if (not getattr(args, 'json', False) and args.action in (*ACTIONS, 'inspect')
            and (not result.get('native_result_verified')
                 or not all(x.isatty() for x in (sys.stdin, sys.stdout, sys.stderr)))):
        _render_completion(result)
    print(json.dumps(_json_safe(result,_secrets()),sort_keys=True,allow_nan=False),flush=True)
    return result['exit_code']


if __name__=='__main__':
    raise SystemExit(main())
