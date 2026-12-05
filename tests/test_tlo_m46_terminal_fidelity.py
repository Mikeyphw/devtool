"""M46: completion projection and real terminal/machine boundary."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pexpect
import pytest

from devtool import launcher_v4 as ui, launcher_v4_native as native
from devtool import launcher_v4_carrier_author as carrier, launcher_v4_package as p
from devtool.launcher_v4_author import author
from devtool.launcher_v4_install import build
from tests.test_tlo_m45_carrier_author import assets  # noqa: F401
from tests.test_launcher_v4_declarative import reference, runtime, git, target_for  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
HEAD = 'a' * 40
SESSION = 'b' * 32


def result(rc=0):
    return {'schema': native.PROTOCOL, 'action': 'lifecycle', 'exit_code': rc,
            'data': {'session': {'schema': 'devtool.delivery-session.v1', 'id': SESSION,
                                 'source_binding': 'matching', 'head_sha': HEAD,
                                 'native_apply': {'state': 'COMMITTED', 'commit': HEAD,
                                                  'transaction_status': 'completed', 'validation_status': 'ok'},
                                 'remote_verified': False}},
            'device_qualified': False, 'release_qualified': False}


def rows(value):
    return '\n'.join(row for row, _ in ui._completion_rows(value))


def test_summary_local_success_does_not_infer_external_acceptance():
    view = rows(result())
    assert 'Exit 0' in view and 'Native commit: ' + HEAD[:12] in view and SESSION in view
    assert 'Remote: not verified' in view and 'Required CI: not observed' in view
    assert 'CI24: not verified' in view and 'Device / release: not qualified' in view
    assert 'PASS' not in view


def test_summary_verified_ci24_only_with_exact_source():
    value = result()
    proof = {'source_sha': HEAD, 'tested_source_sha': HEAD, 'state': 'PASS_CI24_VERIFIED',
             'ci_verified': True, 'qualification_scope': 'exact-source',
             'qualification_complete': True, 'run_id': 42}
    value['data']['observation'] = {'required_ci_selected': True, 'required_ci_exit': 0,
                                   'ci24_selected': True, 'ci24_exit': 0, 'ci24': proof}
    assert 'CI24: exact-source native verification PASS' in rows(value)
    for patch in ({'tested_source_sha': 'f'*40}, {'ci_verified': False}, {'qualification_complete': False},
                  {'state': 'WAITING_REMOTE'}, {'qualification_scope': 'historical'}, {'run_id': True}):
        value['data']['observation']['ci24'] = {**proof, **patch}
        assert 'CI24: not verified' in rows(value)
    value['data']['observation']['ci24'] = {**proof, 'source_sha': 'f'*40, 'tested_source_sha': 'f'*40}
    assert 'CI24: not verified' in rows(value)


@pytest.mark.parametrize('rc',[2, 3, 7, 130, 143])
def test_refusal_preserves_exit_and_hides_unverified_payload(rc):
    value = {'schema': ui.RESULT_SCHEMA, 'action': 'lifecycle', 'exit_code': rc,
             'native_result_verified': False, 'native': result(), 'recovery_required': True,
             'error': '\x1b[31msecret ghp_fakedangeroussecret'}
    view = rows(value)
    assert f'Exit {rc}' in view and 'unverified' in view and 'do not replay' in view
    assert 'Native commit:' not in view and SESSION not in view and 'secret' not in view
    assert '\x1b' not in view


def test_plain_summary_stderr_only_and_broken_output_is_nonfatal(monkeypatch, capsys):
    monkeypatch.setenv('NO_COLOR','1')
    ui._render_completion(result())
    captured = capsys.readouterr()
    assert not captured.out and 'Devtool · lifecycle' in captured.err and '\x1b' not in captured.err
    class Broken:
        def isatty(self): return False
        def fileno(self): raise OSError('closed')
        def write(self, text): raise BrokenPipeError('closed')
        def flush(self): raise BrokenPipeError('closed')
    with monkeypatch.context() as mp:
        mp.setattr(sys, 'stderr', Broken())
        ui._render_completion(result(7))


def test_guard_exact_authoring_and_explicit_permissions(assets, tmp_path):
    data, shared, auth, scratch, _, _, _, rt = assets
    inner = carrier.build_inner(data, shared, auth, rt, scratch)
    outer = carrier.build_outer(inner, p.sha(inner), auth, rt, scratch)
    path = tmp_path/'Delivery.pyz'; path.write_bytes(outer)
    command = carrier.guarded_invocation(path, p.sha(outer), auth, action='run',
                                         approve_prepare=True, approve_apply=True, copy_output=True)
    argv = shlex.split(command)
    assert argv[:4] == ['python3','-I','-B','$HOME/.local/bin/ordenator.pyz']
    assert argv[4:] == ['run','--name','Delivery.pyz','--sha256',p.sha(outer),
                        '--approve-prepare','--approve-apply','--copy-output']
    continuation = carrier.guarded_invocation(path, p.sha(outer), auth, action='deliver',
                                               approve_remote=True, ci24=True, session_id=SESSION)
    assert '--session-id '+SESSION in continuation and '--ci24' in continuation
    assert '--approve-apply' not in continuation and '--copy-output' not in continuation and '--json' not in continuation
    for changes in ({'action':'deliver'}, {'action':'run','approve_prepare':True},
                    {'action':'run','ci24':True}, {'action':'status','session_id':'bad'},
                    {'action':'run','session_id':SESSION}, {'action':'inspect','approve_apply':True}):
        with pytest.raises(ValueError): carrier.guarded_invocation(path,p.sha(outer),auth,**changes)
    with pytest.raises(ValueError): carrier.guarded_invocation(path,'0'*64,auth,action='run')
    path.write_bytes(auth.foundation)
    with pytest.raises(ValueError): carrier.guarded_invocation(path,p.sha(auth.foundation),auth,action='inspect')


def test_real_shared_native_pty_summary_and_machine_continuation(reference, runtime, tmp_path):
    """Native commit in disposable source, actual child PTY, strict final JSON."""
    repo, config = reference
    raw = author(repo, runtime, config)
    archive = tmp_path/'native-data.zip'; archive.write_bytes(raw)
    executable = tmp_path/'source-built-launcher.pyz'; executable.write_bytes(build(ROOT))
    target = target_for(tmp_path,repo,config)
    env = {**os.environ, 'HOME':str(tmp_path), 'DEVTOOL_XDG_DIR':str(tmp_path/'native-state'),
           'XDG_STATE_HOME':str(tmp_path/'state'), 'XDG_DATA_HOME':str(tmp_path/'data'),
           'TERM':'xterm-256color', 'PATH':str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH']}
    for key in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES','DEVTOOL_RICH_LIVE','DEVTOOL_EXECUTION_PRESENTATION','DEVTOOL_JOB_UI'):
        env.pop(key,None)
    common=['--package',str(archive),'--sha256',p.sha(raw),'--repo',str(target),'--runtime',str(runtime),
            '--runtime-commit',config['runtime_commit'],'--runtime-tree',config['runtime_tree']]
    code = ('import sys,subprocess,termios\nfd=sys.stdin.fileno();before=termios.tcgetattr(fd)\n'
            'r=subprocess.run(sys.argv[1:]);assert termios.tcgetattr(fd)==before\nraise SystemExit(r.returncode)')
    command=[sys.executable,'-I','-B',str(executable),'apply',*common,'--approve-apply']
    child=pexpect.spawn(sys.executable,['-B','-c',code,*command],env=env,encoding=None,timeout=120,dimensions=(30,100))
    try:
        child.expect(pexpect.EOF); terminal=child.before;child.close()
        assert child.exitstatus==0,terminal[-12000:]
        final=json.loads([line.rstrip(b'\r') for line in terminal.split(b'\n') if line.strip()][-1])
        assert final['native_result_verified'] and final['exit_code']==0
        assert 'Devtool · apply'.encode() in terminal and b'Native commit:' in terminal
        assert b'CI24: not verified' in terminal and b'Device / release: not qualified' in terminal
        session=final['native']['data']['session'];head=git(target,'rev-parse','HEAD')
        assert head==session['head_sha'] and git(target,'rev-parse','HEAD^{tree}')==config['post_tree']
        follow=subprocess.run([sys.executable,'-I','-B',str(executable),'resume',*common,'--session-id',session['id'],'--json'],
                              env=env,capture_output=True,timeout=90)
        assert follow.returncode==0,follow.stderr[-8000:]
        assert len(follow.stdout.splitlines())==1 and 'Devtool · resume'.encode() not in follow.stderr
        assert json.loads(follow.stdout)['native']['data']['operation_replayed'] is False
        assert git(target,'rev-parse','HEAD')==head
    finally:
        if child.isalive(): child.close(force=True)
