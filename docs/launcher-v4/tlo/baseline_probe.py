#!/usr/bin/env python3
"""Read-only M30 baseline characterization; not an acceptance test for defects.

Run against the exact merged source recorded in M30, not against a successor.
Provider observations are the existing controlled test fixture, never live GitHub.
"""
from __future__ import annotations
import argparse
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import pty
import runpy
import subprocess
import sys
import tempfile
from types import SimpleNamespace

BASE = 'd76ed0c5f5a6cce87eea9a2642102f5ad81341cc'
TREE = '9cd3ce08aa6f05c7f87cc4f05f3e52e3eb56e761'
HF01 = 'bd9dd2dccc3a80022b8253715a25e7ff867336380321659032af9f3d2dc04749'
SHARED = '8116aecb2928c89e0a1108aaadd76a25453e5b9a17f83a9836b49e0ad82c7444'

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def git(root, *args):
    return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,required=True)
    parser.add_argument('--shared',type=Path,required=True)
    parser.add_argument('--data',type=Path,required=True)
    args=parser.parse_args();root=args.source.resolve()
    if git(root,'rev-parse','HEAD')!=BASE or git(root,'rev-parse','HEAD^{tree}')!=TREE or git(root,'diff','HEAD','--','devtool','tests'):
        raise SystemExit('Refused: exact baseline code required')
    if sha(args.shared)!=SHARED or sha(args.data)!=HF01:
        raise SystemExit('Refused: unpinned reference package')
    sys.path.insert(0,str(root))
    from devtool.posix_input import read_key
    from devtool.m6_live import OverlayLiveProjection
    from rich.console import Console
    import tty
    sequences={'up':b'\x1b[A','down':b'\x1b[B','right':b'\x1b[C','left':b'\x1b[D',
               'ss3_right':b'\x1bOC','shift_up':b'\x1b[1;2A','ctrl_down':b'\x1b[1;5B',
               'unknown_csi':b'\x1b[9~','enter':b'\r'}
    decoded={}
    for label,raw in sequences.items():
        master,slave=pty.openpty()
        try:
            tty.setraw(slave);os.write(master,raw);decoded[label]=read_key(slave,.5)
        finally:
            os.close(slave);os.close(master)
    f=runpy.run_path(str(root/'tests/test_m6_live.py'))
    monitor,client,calls=f['_drill_fixture']()
    before=monitor.focus;monitor.key('down');after=monitor.focus
    stages=f['_drill_render'](monitor)
    monitor.key('enter');monitor._consume_drill_fetch();first=len(calls)
    monitor.key('enter');monitor.key('down');depth_before=monitor._drill_page;step_before=monitor._drill_step
    detail=f['_drill_render'](monitor)
    monitor.observe(copy.deepcopy(f['_DRILL_SNAP']));second=len(calls)
    monitor.key('r');monitor._consume_drill_fetch()
    depth_after=monitor._drill_page;step_after=monitor._drill_step
    # Test the existing overlay stage callbacks without claiming a native transaction.
    console=Console(file=io.StringIO(),width=52,height=24,color_system=None,force_terminal=False)
    ov=OverlayLiveProjection(source={'repository':'fixture/fixture'},enabled=True,console=console)
    for n in range(8):
        ov.stage('preflight',f'phase_{n}')
        ov.stage('preflight',f'phase_{n}',SimpleNamespace(returncode=0,skipped=False,metadata={}))
    console.print(ov._render());overlay_text=console.file.getvalue()
    # Human route, not --json: actual published executable and exact data bytes.
    with tempfile.TemporaryDirectory(prefix='tlo-m30-inspect-') as state:
        env={**os.environ,'XDG_STATE_HOME':state,'NO_COLOR':'1'}
        q=subprocess.run([sys.executable,'-I','-B',str(args.shared.resolve()),'inspect','--package',str(args.data.resolve()),'--sha256',HF01],env=env,capture_output=True,text=True,check=False,timeout=20)
        footer=json.loads(q.stdout)
    result={'source':BASE,'tree':TREE,'fixture_scope':'Linux PTY and controlled provider; no device/native remote acceptance',
            'input':decoded,'forced_focus':{'before':before,'after':after},'detail_refresh':{'initial_reads':first,'after_observe_reads':second,'after_manual_reads':len(calls),'before_page':depth_before,'after_page':depth_after,'before_step':step_before,'after_step':step_after},
            'stages_render':stages,'detail_render':detail,'overlay':{'stage_count':len(ov.stages),'unique_names':len({r['name'] for r in ov.stages}),'rows':list(ov.stages),'render':overlay_text,'latest_visible':'phase_7' in overlay_text},
            'launcher_human_inspect':{'rc':q.returncode,'stdout_is_json':isinstance(footer,dict),'stderr':q.stderr,'schema':footer.get('schema'),'source':footer.get('data',{}).get('source_sha')},
            'defects_observed':{'TLO-02':decoded['right']=='\x1b' and decoded['left']=='\x1b' and decoded['shift_up']=='\x1b','TLO-03':before=='overview' and after=='stages','TLO-05':first==second==3,'TLO-06':depth_before=='steps' and depth_after=='jobs' and step_before==1 and step_after==0,'TLO-08':len(ov.stages)==16,'TLO-09':'phase_7' not in overlay_text,'TLO-21':q.returncode==0 and isinstance(footer,dict)}}
    print(json.dumps(result,indent=2,sort_keys=True))
    return 0 if all(result['defects_observed'].values()) else 1

if __name__=='__main__':
    raise SystemExit(main())
