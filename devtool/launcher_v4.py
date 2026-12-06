"""Shared Devtool Launcher v4 — data interpretation and native delegation only.

Invoke an independently qualified installation with Python -I -B. The package
and the separate native Git runtime require independent exact trust pins.
"""
from __future__ import annotations

import argparse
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
from .host_capabilities import canonical_host_path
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
                    and not str(path).startswith(('/sdcard/','/storage/','/mnt/media_rw/')), 'unsafe Launcher state path')
    path.mkdir(parents=True,mode=0o700,exist_ok=True)
    info=path.stat()
    package.require(path.is_dir() and info.st_uid==os.geteuid() and not info.st_mode&0o077, 'Launcher state must be private')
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


class Transcript:
    """Sanitized invocation facts, not a replacement native transaction log.

    Native interactive output stays on the real terminal, so the frontend
    never steals input or owns a second Live display. For captured output log
    only classified native stage/exit markers, byte counts and digests; never
    persist arbitrary project stdout, which can contain unknown secrets.
    """
    def __init__(self, root: Path, action: str, digest: str, *, tty: bool):
        self.root=_private(root/'logs')
        fd,name=tempfile.mkstemp(prefix='invocation-',suffix='.jsonl',dir=self.root)
        self.path=Path(name);self.stream=os.fdopen(fd,'w',encoding='utf-8');self.incomplete=False
        self.event('start',action=action,package_sha256=digest,coverage='native-terminal-boundary' if tty else 'classified-native-stream')

    def event(self, kind: str, **facts) -> None:
        if self.incomplete: return
        try: self.stream.write(json.dumps({'event':kind,**facts},sort_keys=True,allow_nan=False)+'\n');self.stream.flush()
        except OSError: self.incomplete=True

    def captured(self, raw: bytes) -> None:
        self.event('native-output',bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
        for line in raw.splitlines():
            match=re.fullmatch(rb'LAUNCHER_NATIVE_(BEGIN|END) stage=([a-z0-9-]{1,100})(?: rc=([0-9]{1,3}))?',line)
            if match: self.event('native-stage',phase=match[1].decode(),stage=match[2].decode(),exit=int(match[3]) if match[3] else None)

    def close(self, result: dict) -> None:
        self.event('finish',exit_code=result['exit_code'],native_result_verified=result.get('native_result_verified',False))
        try: self.stream.flush();os.fsync(self.stream.fileno())
        finally: self.stream.close()
        if self.incomplete: raise OSError('transcript incomplete')
        # Keep a sanitized receipt, not raw native evidence or a session journal.
        with open(self.path.with_suffix('.receipt.json'),'x',encoding='utf-8',opener=_private_opener) as f:
            f.write(json.dumps(_json_safe(result,_secrets()),sort_keys=True,allow_nan=False)+'\n');f.flush();os.fsync(f.fileno())


def _private_opener(path,flags):
    return os.open(path,flags|getattr(os,'O_NOFOLLOW',0),0o600)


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
    package.require(native_path.is_absolute(),'native state root must be absolute')
    native=canonical_host_path(native_path)
    package.require(separate(native,repo) and separate(native,runtime) and not any(p.is_symlink() for p in (native,*native.parents)), 'unsafe native state root')
    env['DEVTOOL_XDG_DIR']=str(native)
    return env


def _authorize(args, p: package.Package) -> tuple[dict, bytes|None]:
    selected=p.entry(args.entry)['id']; action=args.action
    if p.protocol == package.MERGE_SCHEMA:
        package.require(action not in ('recover','adopt','apply'), 'reviewed merge uses lifecycle, not overlay mutation routes')
    package.require(action not in EXECUTION or selected==p.current,'historical registry entry is read-only')
    package.require(action!='apply' or args.approve_apply,'explicit --approve-apply required')
    package.require(action!='deliver' or args.approve_remote,'explicit --approve-remote required')
    package.require(action=='lifecycle' or (action in ('recover','adopt'))==args.approve_recovery,'explicit --approve-recovery required only for native recovery/adoption')
    explicit_artifact=bool(args.recovery_artifact and args.recovery_sha256)
    package.require(bool(args.recovery_artifact)==bool(args.recovery_sha256) and (not explicit_artifact or action in ('recover','adopt')),'invalid original artifact binding')
    package.require(action not in ('recover','adopt') or explicit_artifact or p.protocol==package.PROJECT_SCHEMA,'original native artifact and independent digest required')
    package.require(bool(args.preallocation_proof)==bool(args.preallocation_sha256) and (args.preallocation_proof is None or action=='recover'),'invalid preallocation proof route')
    if args.recovery_artifact: package.pinned_read(args.recovery_artifact,args.recovery_sha256,limit=package.MAX_NATIVE_RECOVERY_ARCHIVE_BYTES)
    if args.preallocation_proof: package.pinned_read(args.preallocation_proof,args.preallocation_sha256,limit=1024*1024)
    package.require(not args.approve_apply or action in ('apply','lifecycle'),'unexpected apply approval')
    package.require(not args.approve_remote or action in ('apply','deliver','lifecycle'),'unexpected remote approval')
    package.require(not args.ci24 or (action in ('apply','deliver','lifecycle') and args.approve_remote),'CI24 continuation requires approved delivery')
    package.require((action in SESSION_ACTIONS)==(args.session_id is not None),'exact session id required only on session routes')
    if args.session_id is not None: package.token(args.session_id,re.compile(r'[a-f0-9]{32}\Z'),'session id')
    package.require(1<=args.checks<=60 and 1<=args.ci24_checks<=960 and 1<=args.interval<=120,'polling bounds refused')
    previous=None
    if action in ('apply','lifecycle') and p.kind=='cumulative':
        package.require(args.approve_transition and args.predecessor is not None,'explicit cumulative transition and exact predecessor required')
        previous=package.pinned_read(args.predecessor,p.previous)
        package.verify_transition(package.load_bytes(previous,p.previous),p)
    else: package.require(not args.approve_transition and args.predecessor is None,'unexpected transition approval')
    if action in ('diagnose','lifecycle'):
        package.require(p.protocol in (package.PROJECT_SCHEMA,package.MERGE_SCHEMA),'lifecycle requires reviewed declarative package; legacy routes remain available')
        package.require(action=='lifecycle' or not getattr(args,'approve_prepare',False),'read-only diagnosis cannot prepare')
        package.require(not getattr(args,'approve_prepare',False) or getattr(args,'primary',None) is not None,'preparation requires explicit primary repository')
    m,_=p.merge(selected) if p.protocol==package.MERGE_SCHEMA else p.native(selected)
    return m,previous


def _notify(rc: int) -> bool:
    try:
        if not detect_host_context().termux: return False
        exe=shutil.which('termux-toast')
        if exe is None: return False
        return subprocess.run([exe,'-s','Devtool Launcher: completed' if rc==0 else f'Devtool Launcher: exit {rc}'],
                              stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                              check=False,timeout=10).returncode==0
    except (OSError,subprocess.SubprocessError): return False


def _read_result(path: Path, args, process_rc: int) -> dict:
    package.require(path.is_file() and not path.is_symlink() and path.stat().st_size<=MAX_RESULT,'native machine result unavailable')
    # Native result has a bounded independent schema, and is created in a private
    # directory by the independently attested native runtime.
    raw=path.read_bytes()
    value=json.loads(raw.decode('utf-8'),object_pairs_hook=_unique_pairs,parse_constant=_bad_constant)
    package.obj(value,{'schema','action','package_sha256','exit_code','ok','data','release_qualified','device_qualified'},'native result')
    package.require(value['schema']==NATIVE_SCHEMA and value['action']==args.action and value['package_sha256']==args.sha256
                    and type(value['exit_code']) is int and value['exit_code']==process_rc
                    and value['ok'] is (process_rc==0) and isinstance(value['data'],dict)
                    and value['release_qualified'] is False and value['device_qualified'] is False,'native result binding mismatch')
    return value


def _unique_pairs(items):
    result={}
    for k,v in items:
        package.require(k not in result,'duplicate native JSON key');result[k]=v
    return result


def _bad_constant(_): raise package.PackageError('nonfinite native JSON')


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


def _relay_tty(argv: list[str], *, cwd: Path, env: dict, signals: NativeSignals) -> int:
    # Native and terminal share the actual foreground group. The frontend
    # never takes an input lease, creates a second PTY or changes termios.
    with subprocess.Popen(argv,cwd=cwd,env=env) as child:
        signals.attach(child)
        try:return child.wait()
        finally:signals.detach()


def _relay_capture(argv: list[str], *, cwd: Path, env: dict, transcript: Transcript|None,
                   signals: NativeSignals) -> int:
    # No artificial timeout kills a viable native transaction. Native stages
    # own their own timeouts. The frontend is not a second process supervisor.
    with subprocess.Popen(argv,cwd=cwd,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True) as child:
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
                try: print('[oversized native output line omitted]',file=sys.stderr,flush=True)
                except OSError: pass
                continue
            text=redact(chunk.decode('utf-8',errors='replace'),secrets)
            try: print(text,end='' if text.endswith('\n') else '\n',file=sys.stderr,flush=True)
            except OSError: pass
            if transcript and total<=2*1024*1024: transcript.captured(chunk)
        if transcript: transcript.event('native-stream-total',bytes=total,sha256=digest.hexdigest())
        try:return child.wait()
        finally:signals.detach()


def run_native(args, p: package.Package, raw: bytes) -> dict:
    m,previous=_authorize(args,p)
    runtime=_regular_root(args.runtime,'native runtime')
    if args.action in ('diagnose','lifecycle') and not args.repo.exists():
        repo=canonical_host_path(args.repo)
        package.require(getattr(args,'primary',None) is not None and not any(x.is_symlink() for x in (repo,*repo.parents)), 'missing target requires safe explicit primary repository')
        primary=_regular_root(args.primary,'primary')
        package.require(separate(repo,primary) and separate(primary,runtime),'primary, target and runtime must be separate')
    else:
        repo=_regular_root(args.repo,'target')
    package.require(separate(repo,runtime),'runtime and target overlap')
    package.token(args.runtime_commit,package.GIT,'authorized runtime commit');package.token(args.runtime_tree,package.GIT,'authorized runtime tree')
    attested=attest_runtime(runtime,m['devtool']['runtime_compatibility'],mutation=args.action in EXECUTION)
    package.require(attested.commit==args.runtime_commit and attested.tree==args.runtime_tree,'authorized runtime commit/tree mismatch')
    blobs=runtime_inventory(runtime,attested.commit,mutation=args.action in EXECUTION)
    package.require('devtool/launcher_v4_native.py' in blobs and 'devtool/launcher_v4_package.py' in blobs,'native v4 interface unavailable; no fallback/repin')
    if p.protocol==package.MERGE_SCHEMA:
        package.require('devtool/launcher_v4_merge.py' in blobs and 'devtool/native_merge_delivery.py' in blobs,
                        'native reviewed merge interface unavailable; no fallback')
        package.require("MERGE_SCHEMA = 'devtool.launcher-reviewed-merge.v1'" in
                        _git(runtime,'show',attested.commit+':devtool/launcher_v4_package.py'),
                        'native reviewed merge protocol unavailable; no fallback')
    else:
        _, payload = p.native(args.entry)
        payload_bytes = sum(map(len,payload.values()))
        if 'deletion_contract' in m:
            package.require_deletion_runtime(_git(runtime,'show',attested.commit+':devtool/launcher_v4_package.py'))
        if len(m['inventory']) > 48 or payload_bytes > 6 * 1024 * 1024:
            package.require_inventory_runtime(_git(runtime, 'show', attested.commit+':devtool/launcher_v4_package.py'), len(m['inventory']), payload_bytes)
    if args.action in ('diagnose','lifecycle'):
        package.require('devtool/launcher_v4_lifecycle.py' in blobs,'runtime does not support lifecycle v1; no silent upgrade')
    if p.protocol==package.PROJECT_SCHEMA:
        package.require('devtool/launcher_v4_recovery.py' in blobs and 'devtool/launcher_v4_author.py' in blobs,'native declarative package interface unavailable; no fallback')
        if p.profile(args.entry).get('schema')==package.FORWARD_SCHEMA:
            package.require('devtool/launcher_v4_author.py' in blobs and 'devtool/launcher_v4_migrate.py' in blobs,
                            'native forward recipe interface unavailable; no silent upgrade')
            # Version negotiation must precede every native mutating route.
            # A 4.3 runtime has the same filenames but cannot interpret v3.
            package.require_forward_runtime(_git(runtime,'show',attested.commit+':devtool/launcher_v4_package.py'))
        elif p.profile(args.entry).get('schema')==package.RECIPE_SCHEMA:
            package.require('devtool/launcher_v4_migrate.py' in blobs,'native recipe interface unavailable; no silent upgrade')
    tty=not args.json and sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()
    if not args.json: _startup(p.summary(args.entry),args.action)
    transcript=None
    if args.action in EXECUTION:
        root=state_root();package.require(separate(root,repo) and separate(root,runtime),'Launcher log state overlaps source')
        transcript=Transcript(root,args.action,p.digest,tty=tty)
    result={'schema':RESULT_SCHEMA,'action':args.action,'package_sha256':p.digest,'exit_code':2,
            'ok':False,'native_result_verified':False,'release_qualified':False,'device_qualified':False}
    with NativeSignals(tty=tty) as signals:
        try:
            with tempfile.TemporaryDirectory(prefix='devtool-v4-') as temp:
                tmp=Path(temp); frozen=tmp/'package.zip';frozen.write_bytes(raw);result_file=tmp/'result.json';cache=tmp/'cache'
                env=_native_env(repo,runtime,cache)
                argv=[sys.executable,'-I','-B','-X','pycache_prefix='+str(cache),'-c',NATIVE_BOOT,str(runtime),
                      args.action,'--package',str(frozen),'--sha256',p.digest,'--repo',str(repo),'--runtime',str(runtime),
                      '--runtime-commit',attested.commit,'--runtime-tree',attested.tree,'--result',str(result_file),
                      '--entry',p.entry(args.entry)['id'],'--checks',str(args.checks),'--interval',str(args.interval),'--ci24-checks',str(args.ci24_checks)]
                for name in ('approve_apply','approve_remote','ci24','approve_transition','approve_recovery'):
                    if getattr(args,name): argv.append('--'+name.replace('_','-'))
                if args.action in ('diagnose','lifecycle'):
                    if args.primary is not None: argv+=['--primary',str(args.primary.absolute())]
                    if args.approve_prepare: argv.append('--approve-prepare')
                if args.session_id: argv+=['--session-id',args.session_id]
                if args.recovery_artifact: argv+=['--recovery-artifact',str(args.recovery_artifact.absolute()),'--recovery-sha256',args.recovery_sha256]
                if args.preallocation_proof: argv+=['--preallocation-proof',str(args.preallocation_proof.absolute()),'--preallocation-sha256',args.preallocation_sha256]
                if previous is not None:
                    pred=tmp/'predecessor.zip';pred.write_bytes(previous);argv+=['--predecessor',str(pred)]
                rc=(_relay_tty(argv,cwd=runtime,env=env,signals=signals) if tty else _relay_capture(argv,cwd=runtime,env=env,transcript=transcript,signals=signals))
                rc=rc if rc>=0 else 128-rc
                result['process_exit']=rc
                try:
                    native=_read_result(result_file,args,rc)
                except (OSError,ValueError,TypeError,RecursionError) as exc:
                    result.update(exit_code=rc or 2,error_type=type(exc).__name__,recovery_required=args.action in EXECUTION,
                                  **package.refusal_details(exc,'native-readback'))
                    result.update(refusal_code='NATIVE_RESULT_UNVERIFIED',remediation='Inspect retained native receipts before retrying.')
                    print(package.refusal_line(result),file=sys.stderr)
                else:
                    result.update(exit_code=rc,ok=rc==0,native_result_verified=True,native=native)
        except KeyboardInterrupt:
            result.update(exit_code=130,error_type='KeyboardInterrupt',recovery_required=args.action in EXECUTION)
        except (OSError,ValueError,RuntimeError,TypeError) as exc:
            result.update(error_type=type(exc).__name__,recovery_required=args.action in EXECUTION,
                          **package.refusal_details(exc,'native-boundary'))
            print(package.refusal_line(result),file=sys.stderr)
        signals.finish()
        if signals.received is not None:
            result.update(exit_code=128+signals.received,ok=False,signal_received=signals.received,
                          recovery_required=args.action in EXECUTION)
            if transcript: transcript.event('operator-signal',number=signals.received,forwarded=signals.forwarded)
        if args.notify and args.action in EXECUTION: result['notification_delivered']=_notify(result['exit_code'])
        if transcript:
            result['transcript']=str(transcript.path)
            try: transcript.close(result)
            except (OSError,ValueError,TypeError): result['transcript_incomplete']=True
            if result['exit_code'] and not result.get('transcript_incomplete'):
                print('Optional manual copy (review first): termux-clipboard-set < '+_display_shell_path(transcript.path),file=sys.stderr)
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
    try:
        if args.action=='build-shared':
            raw=build_executable(args.source)
            fd=os.open(args.output,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
            with os.fdopen(fd,'wb') as stream: stream.write(raw);stream.flush();os.fsync(stream.fileno())
            package.require(args.output.read_bytes()==raw,'shared executable readback failed')
            result={'schema':RESULT_SCHEMA,'action':args.action,'sha256':package.sha(raw),'size':len(raw),'qualified':False,'exit_code':0}
        elif args.action in ('install','rollback','recover-install','cleanup-install','installation-status'):
            if args.action=='installation-status': data=inspect_install(args.root)
            else:
                data=install(args.root,artifact=getattr(args,'artifact',None),digest=getattr(args,'sha256',None),
                             expected_current=None if args.expected_current=='none' else args.expected_current,approved=args.yes,
                             operation={'recover-install':'recover','cleanup-install':'cleanup'}.get(args.action,args.action))
            result={'schema':RESULT_SCHEMA,'action':args.action,'data':data,'exit_code':0,'release_qualified':False}
        else:
            raw=package.pinned_read(args.package,args.sha256);p=package.load_bytes(raw,args.sha256)
            if args.action=='inspect':
                data=p.summary(args.entry)
                if not args.json: _startup(data,args.action)
                result={'schema':RESULT_SCHEMA,'action':args.action,'data':data,'exit_code':0}
            else: result=run_native(args,p,raw)
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,RecursionError) as exc:
        # No untrusted data or raw exception content is copied into the receipt.
        details=package.refusal_details(exc,'launcher-preflight')
        print(package.refusal_line(details),file=sys.stderr)
        result={'schema':RESULT_SCHEMA,'action':args.action,'error_type':type(exc).__name__,'exit_code':2,'release_qualified':False,**details}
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
