"""Private shared Launcher installation, independent of all native state.

A write-ahead install journal reconciles only exact old/new executable bytes.
The current executable is atomically replaced; the previous version is kept.
No data package can invoke installation or choose an upgrade source.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Any

from .host_capabilities import canonical_host_path
from .launcher_v4_package import (SHA, VERSION, PackageError, archive_bytes, canonical, obj,
                                  pinned_read, require, sha, strict_json, token, zip_members)
from .launcher_runtime_compat import parse_version

INSTALL_SCHEMA = 'devtool.launcher-install.v1'
BUILD_SCHEMA = 'devtool.launcher-build.v1'
BOOT = b'from devtool.launcher_v4 import main\nraise SystemExit(main())\n'
MODULES = ('__init__','launcher_v4','launcher_v4_package','launcher_v4_install',
           'launcher_runtime_compat','launcher_validation_contract',
           'native_runtime_preflight','native_source_identity','host_capabilities',
           'host_context','process_identity','execution_identity','native_refusal',
           'notification_broker','notification_controls','notification_policy','global_config','xdg','android_live_hud')
BUILD_FILES = {'__main__.py',*('devtool/'+name+'.py' for name in MODULES)}
MAX_LAUNCHER = 2*1024*1024
# Stable interpreter-invoked bootstrap. Hold a shared install lock across the
# immutable executable invocation; updates use a separately trusted archive.
STABLE_BOOT = b"import fcntl, hashlib, json, os, pathlib, re, stat, sys\nroot = pathlib.Path(__file__).absolute().parent\ntry:\n    if sys.argv[1:2] in ([x] for x in ('install','rollback','recover-install','cleanup-install')):\n        raise ValueError('use separately trusted executable for upgrades')\n    def private(path):\n        st=path.lstat()\n        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or st.st_nlink!=1 or st.st_mode&0o077:\n            raise ValueError('unsafe installed member')\n        return st\n    if root.is_symlink() or root.stat().st_uid!=os.geteuid() or root.stat().st_mode&0o077:\n        raise ValueError('unsafe installation root')\n    fd=os.open(root/'install.lock',os.O_RDONLY|os.O_NOFOLLOW)\n    private(root/'install.lock')\n    fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)\n    journal=root/'install.json'\n    if private(journal).st_size>65536: raise ValueError('journal limit')\n    state=json.loads(journal.read_text())\n    digest=state['current']\n    if state['schema']!='devtool.launcher-install.v1' or state['pending'] is not None or not isinstance(digest,str) or not re.fullmatch('[0-9a-f]{64}',digest) or digest not in state['owned']:\n        raise ValueError('installation requires recovery')\n    version=root/'versions'/(digest+'.pyz')\n    for path in (version,root/'current.pyz'):\n        if private(path).st_size>2097152 or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:\n            raise ValueError('installed digest differs')\n    os.set_inheritable(fd,True)\n    os.execv(sys.executable,[sys.executable,'-I','-B',str(version),*sys.argv[1:]])\nexcept (OSError,ValueError,KeyError,TypeError):\n    print('Installed Launcher refused; use independently trusted installer/recovery.',file=sys.stderr)\n    raise SystemExit(2)\n"


def build(root: Path) -> bytes:
    """Build deterministic shared executable from reviewed source, never a project package."""
    members={'__main__.py':BOOT}
    for name in MODULES:
        path=root/'devtool'/(name+'.py')
        require(path.is_file() and not path.is_symlink(), 'missing build module', code='INSTALL_MISSING_BUILD_MODULE')
        members['devtool/'+name+'.py']=path.read_bytes()
    manifest={'schema':BUILD_SCHEMA,'version':VERSION,
              'members':{k:sha(v) for k,v in members.items()}}
    raw=archive_bytes({**members,'launcher-build.json':canonical(manifest)})
    verify_build(raw)
    return raw


def verify_build(raw: bytes) -> dict:
    require(len(raw)<=MAX_LAUNCHER,'shared executable exceeds bound', code='INSTALL_SHARED_EXECUTABLE_EXCEEDS_BOUND')
    members=zip_members(raw)
    files=set(members)-{'launcher-build.json'}
    broker_members={'devtool/'+name+'.py' for name in ('notification_broker','notification_controls','notification_policy','global_config','xdg')}
    pre_alert=BUILD_FILES-{'devtool/android_live_hud.py'}
    pre_broker=pre_alert-broker_members
    pre_diagnostic=pre_broker-{'devtool/native_refusal.py'}
    legacy=pre_diagnostic-{'devtool/execution_identity.py'}
    require(files in (BUILD_FILES,pre_alert,pre_broker,pre_diagnostic,legacy) and members.get('__main__.py')==BOOT,'unexpected shared executable inventory', code='INSTALL_UNEXPECTED_SHARED_EXECUTABLE_INVENTORY')
    require(files!=legacy or b'from . import execution_identity' not in members['devtool/launcher_v4.py'], 'shared identity module missing', code='INSTALL_SHARED_IDENTITY_MODULE_MISSING')
    require(files not in (pre_diagnostic,legacy) or not any(b'from .native_refusal import' in members[name] or b'from . import native_refusal' in members[name] for name in files),
            'shared module integrity mismatch',code='INSTALL_SHARED_MODULE_INTEGRITY_MISMATCH')
    require(files in (BUILD_FILES,pre_alert) or b'from . import notification_broker' not in members['devtool/launcher_v4.py'],
            'shared module integrity mismatch',code='INSTALL_SHARED_MODULE_INTEGRITY_MISMATCH')
    require(files==BUILD_FILES or b'from .android_live_hud import terminal_alert' not in members.get('devtool/notification_broker.py',b''),
            'shared module integrity mismatch',code='INSTALL_SHARED_MODULE_INTEGRITY_MISMATCH')
    manifest=obj(strict_json(members['launcher-build.json']),{'schema','version','members'},'shared build')
    require(manifest['schema']==BUILD_SCHEMA and parse_version(manifest['version'])[0]==4,'unsupported shared Launcher version', code='INSTALL_UNSUPPORTED_SHARED_LAUNCHER_VERSION')
    require(isinstance(manifest['members'],dict) and set(manifest['members'])==files,'shared build manifest mismatch', code='INSTALL_SHARED_BUILD_MANIFEST_MISMATCH')
    for name in files:
        require(sha(members[name])==token(manifest['members'][name],SHA,'module digest'),'shared module integrity mismatch', code='INSTALL_SHARED_MODULE_INTEGRITY_MISMATCH')
        compile(members[name],name,'exec')
    return manifest


def _fsync_dir(path: Path) -> None:
    fd=os.open(path,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
    try: os.fsync(fd)
    finally: os.close(fd)


def _regular(path: Path) -> os.stat_result:
    st=path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid==os.geteuid() and st.st_nlink==1 and not st.st_mode&0o077,'unowned or unsafe installation member', code='INSTALL_UNOWNED_OR_UNSAFE_INSTALLATION_MEMBER')
    return st


def _atomic(path: Path, data: bytes) -> None:
    if path.exists() or path.is_symlink(): _regular(path)
    fd,name=tempfile.mkstemp(prefix='.stage-',dir=path.parent)
    tmp=Path(name)
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(data);stream.flush();os.fsync(stream.fileno())
        require(tmp.read_bytes()==data,'staged installation digest mismatch', code='INSTALL_STAGED_INSTALLATION_DIGEST_MISMATCH')
        os.replace(tmp,path);_fsync_dir(path.parent)
        require(path.read_bytes()==data,'installation readback mismatch', code='INSTALL_INSTALLATION_READBACK_MISMATCH')
    finally:
        tmp.unlink(missing_ok=True)


def _directory(root: Path, *, create: bool) -> Path:
    root=canonical_host_path(root)
    require('..' not in root.parts and not any(p.is_symlink() for p in (root,*root.parents))
            and not str(root).startswith(('/sdcard/','/storage/','/mnt/media_rw/')), 'unsafe shared installation root', code='INSTALL_UNSAFE_SHARED_INSTALLATION_ROOT')
    if create:
        root.mkdir(mode=0o700,parents=True,exist_ok=True)
    require(root.is_dir() and root.stat().st_uid==os.geteuid() and not root.stat().st_mode&0o077,'installation root must be private and owned', code='INSTALL_INSTALLATION_ROOT_MUST_BE_PRIVATE_AND_OWNED')
    return root


@contextmanager
def _lock(root: Path):
    path=root/'install.lock'
    fd=os.open(path,os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0),0o600)
    try:
        st=os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_uid==os.geteuid() and st.st_nlink==1 and not st.st_mode&0o077,'unsafe installation lock', code='INSTALL_UNSAFE_INSTALLATION_LOCK')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally: os.close(fd)


def _state(root: Path) -> dict:
    path=root/'install.json'
    if not path.exists() and not path.is_symlink():
        require(not (root/'current.pyz').exists() and not (root/'current.pyz').is_symlink(),'existing unmanaged Launcher refused', code='INSTALL_EXISTING_UNMANAGED_LAUNCHER_REFUSED')
        return {'schema':INSTALL_SCHEMA,'current':None,'previous':None,'owned':[],'pending':None}
    _regular(path)
    require(path.stat().st_size<=64*1024,'installation journal size limit', code='INSTALL_INSTALLATION_JOURNAL_SIZE_LIMIT')
    state=obj(strict_json(path.read_bytes()),{'schema','current','previous','owned','pending'},'installation journal')
    require(state['schema']==INSTALL_SCHEMA and isinstance(state['owned'],list) and len(state['owned'])<=128 and len(set(state['owned']))==len(state['owned']),'invalid installation journal', code='INSTALL_INVALID_INSTALLATION_JOURNAL')
    for digest in state['owned']: token(digest,SHA,'owned executable')
    for field in ('current','previous'):
        require(state[field] is None or state[field] in state['owned'],'unowned active executable', code='INSTALL_UNOWNED_ACTIVE_EXECUTABLE')
    require(state['current'] is not None or state['previous'] is None,'invalid initial install history', code='INSTALL_INVALID_INITIAL_INSTALL_HISTORY')
    if state['pending'] is not None:
        pending=obj(state['pending'],{'old','new'},'install transition')
        require(pending['old']==state['current'] and pending['new'] in state['owned'] and pending['new']!=pending['old'],'invalid pending transition', code='INSTALL_INVALID_PENDING_TRANSITION')
    return state


def _saved(root: Path, digest: str) -> bytes:
    path=root/'versions'/(token(digest,SHA,'saved executable')+'.pyz')
    _regular(path)
    raw=pinned_read(path,digest,limit=MAX_LAUNCHER);verify_build(raw);return raw


def _active(root: Path, state: dict) -> str | None:
    path=root/'current.pyz'
    if not path.exists() and not path.is_symlink(): return None
    _regular(path)
    candidates={state['current']}
    if state['pending'] is not None: candidates.add(state['pending']['new'])
    for digest in candidates-{None}:
        try: raw=pinned_read(path,digest,limit=MAX_LAUNCHER)
        except PackageError: continue
        require(raw==_saved(root,digest),'active executable differs from immutable copy', code='INSTALL_ACTIVE_EXECUTABLE_DIFFERS_FROM_IMMUTABLE_COPY')
        return digest
    raise PackageError('active executable is not a known exact installation version', code='INSTALL_ACTIVE_EXECUTABLE_IS_NOT_A_KNOWN_EXACT_INSTALLATION_VERSION')


def _write_state(root: Path, state: dict) -> None:
    _atomic(root/'install.json',canonical(state))


def _recover(root: Path, state: dict) -> dict:
    active=_active(root,state)
    pending=state['pending']
    if pending is None:
        require(active==state['current'],'active installation drift', code='INSTALL_ACTIVE_INSTALLATION_DRIFT')
        return state
    require(active in (pending['old'],pending['new']),'interrupted installation unknown', code='INSTALL_INTERRUPTED_INSTALLATION_UNKNOWN')
    if active==pending['new']:
        state={**state,'current':active,'previous':pending['old'],'pending':None}
    else: state={**state,'pending':None}
    _write_state(root,state)
    return state


def inspect(root: Path) -> dict:
    root=_directory(root,create=False)
    state=_state(root);active=_active(root,state)
    _regular(root/'launch.py');require((root/'launch.py').read_bytes()==STABLE_BOOT,'installed bootstrap drift', code='INSTALL_INSTALLED_BOOTSTRAP_DRIFT')
    require(active==state['current'] or state['pending'] is not None,'installation state drift', code='INSTALL_INSTALLATION_STATE_DRIFT')
    return {**state,'active':active,'executable':str(root/'launch.py'),'snapshot_only':True}


def install(root: Path, *, artifact: Path|None=None, digest: str|None=None,
            expected_current: str|None, approved: bool, operation: str='install') -> dict:
    require(approved and operation in ('install','rollback','recover','cleanup'),'explicit shared installation approval required', code='INSTALL_APPROVAL_REQUIRED')
    if expected_current is not None: token(expected_current,SHA,'expected installed version')
    raw=None
    if operation=='install':
        require(artifact is not None and digest is not None,'independently pinned executable required', code='INSTALL_INDEPENDENTLY_PINNED_EXECUTABLE_REQUIRED')
        raw=pinned_read(artifact,digest,limit=MAX_LAUNCHER);verify_build(raw)
    elif operation=='cleanup': token(digest,SHA,'explicit cleanup version')
    else: require(artifact is None and digest is None,'unexpected executable input', code='INSTALL_UNEXPECTED_EXECUTABLE_INPUT')
    root=_directory(root,create=operation=='install')
    with _lock(root):
        state=_state(root)
        require(state['current']==expected_current,'installed version advanced or unexpected', code='INSTALL_INSTALLED_VERSION_ADVANCED_OR_UNEXPECTED')
        stub=root/'launch.py'
        if stub.exists() or stub.is_symlink():
            _regular(stub);require(stub.read_bytes()==STABLE_BOOT,'unowned or changed stable bootstrap', code='INSTALL_UNOWNED_OR_CHANGED_STABLE_BOOTSTRAP')
        else:
            require(operation=='install' and state['current'] is None,'stable bootstrap missing', code='INSTALL_STABLE_BOOTSTRAP_MISSING')
            _atomic(stub,STABLE_BOOT)
        if operation=='recover': return _recover(root,state)
        require(state['pending'] is None,'interrupted install; use explicit recovery', code='INSTALL_INTERRUPTED_INSTALL_USE_EXPLICIT_RECOVERY')
        require(_active(root,state)==state['current'],'active installation drift', code='INSTALL_ACTIVE_INSTALLATION_DRIFT')
        versions=_directory(root/'versions',create=operation=='install')
        if operation=='cleanup':
            require(digest in state['owned'] and digest not in (state['current'],state['previous']),'cleanup would remove unowned or protected version', code='INSTALL_CLEANUP_WOULD_REMOVE_UNOWNED_OR_PROTECTED_VERSION')
            _saved(root,digest)
            # Unregister first. A crash can leave a harmless unowned exact copy;
            # never silently delete it or treat it as an active executable.
            new={**state,'owned':[x for x in state['owned'] if x!=digest]}
            _write_state(root,new);(versions/(digest+'.pyz')).unlink();_fsync_dir(versions)
            return new
        if operation=='rollback':
            digest=state['previous'];require(digest is not None,'no retained previous Launcher', code='INSTALL_NO_RETAINED_PREVIOUS_LAUNCHER')
            raw=_saved(root,digest)
        assert raw is not None and digest is not None
        if digest==state['current']: return state
        target=versions/(digest+'.pyz')
        if digest in state['owned']:
            require(_saved(root,digest)==raw,'retained executable differs', code='INSTALL_RETAINED_EXECUTABLE_DIFFERS')
        else:
            require(len(state['owned'])<128,'retained install history limit', code='INSTALL_RETAINED_INSTALL_HISTORY_LIMIT')
            if target.exists() or target.is_symlink():
                # Crash between immutable version publication and journal write.
                # Adopt only the exact independently re-approved bytes, never overwrite.
                require(_saved(root,digest)==raw,'unregistered executable differs', code='INSTALL_UNREGISTERED_EXECUTABLE_DIFFERS')
            else: _atomic(target,raw)
            state={**state,'owned':[*state['owned'],digest]}
        pending={**state,'pending':{'old':state['current'],'new':digest}}
        _write_state(root,pending)
        _atomic(root/'current.pyz',raw)
        return _recover(root,pending)


def installed_main() -> int:
    """Enter the immutable installed executable, not this wheel's bundled code."""
    from .launcher_v4 import state_root
    try:
        root=_directory(state_root()/'installation',create=False)
        stub=root/'launch.py'
        _regular(stub)
        require(stub.read_bytes()==STABLE_BOOT,'installed bootstrap drift', code='INSTALL_INSTALLED_BOOTSTRAP_DRIFT')
        # The stable bootstrap obtains the existing shared install lock and
        # verifies the active executable and retained immutable copy itself.
        os.execv(sys.executable,[sys.executable,'-I','-B',str(stub),*sys.argv[1:]])
    except (OSError,ValueError,RuntimeError):
        print('Installed Launcher unavailable or unverified; use a separately trusted installer.',file=sys.stderr)
        return 2
