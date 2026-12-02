#!/usr/bin/env python3
"""Read-only baseline source inventory for TLO M30, with exact Git bindings.

The symbol/call inventory is lexical; the accompanying reviewed route matrix
states actual execution boundaries. Dynamic dispatch is not inferred by AST.
"""
from __future__ import annotations
import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import subprocess
import zipfile

BASE='d76ed0c5f5a6cce87eea9a2642102f5ad81341cc'
TREE='9cd3ce08aa6f05c7f87cc4f05f3e52e3eb56e761'
V3='9e5de25f25574a58322be3eaa5196a9c508a2d16'
HIST='a58d55caf8458656c07c24308abd5b5b27a0d63c'
SHOW='3ecc818debac629c5498ca94ed33d2a56310d1e83119dd222cd8b99f49f42639'
SHARED='8116aecb2928c89e0a1108aaadd76a25453e5b9a17f83a9836b49e0ad82c7444'

PREFIXES=('launcher','m6','delivery','workflow','core/execution','hooks/','ci24','github_app','github_actions','m7','rich_progress','generic_progress','gradle_progress','npm_progress','dotnet_progress','execution_presentation','presentation_surfaces','actions_presentation','operator_','workspace_','rich_workspace','inline_live','posix_input','ui_core/','native_repository','native_runtime','native_source','artifact','runners','summary','qualification_workflows','cli','hud')
CALLS={'OverlayLiveProjection','NativeRichMonitor','InlineLive','KeyboardWorker','PosixInput','read_key','build_live_view','render_workspace','run_jobs','job_logs','run_workflow_specs','build_execution_plan_from_specs','build_safe_schedule_waves','build_workflow_specs','plan_selected_workflow','plan_workspace_targets','ExecutionPresentationController','select_execution_presentation','HookExecutionAdapter','ExecutionStore','ExecutionEvent','ExecutionProjectionSubscriber','canonical_execution_document','compact_event_document','legacy_execution_projection','ci24_track','ci24_resume','ci24_adopt_pr','observe_ci','candidate_worktree','recover_package','prove_post_tree','runtime_inventory','attest_runtime','native_adopt_committed','apply_package','apply_overlay','apply_overlay_bundle','apply_snapshot','run_artifact_tests','_artifact_lifecycle_progress','lifecycle_progress','_maybe_commit_after_apply','_complete_apply_transaction','_watch','_ci24','_relay_tty','_relay_capture','_startup','_presentation_boundary'}

def sha(data):return hashlib.sha256(data).hexdigest()
def git(root,*args):return subprocess.check_output(['git','-C',str(root),*args])
def sgit(root,*args):return git(root,*args).decode().strip()
def function_inventory(tree):
    return [{'name':x.name,'line':x.lineno,'end':x.end_lineno,'kind':type(x).__name__} for x in ast.walk(tree) if isinstance(x,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef))]
def call_label(node):
    return node.id if isinstance(node,ast.Name) else node.attr if isinstance(node,ast.Attribute) else ''
def describe(data):
    tree=ast.parse(data)
    return {'sha256':sha(data),'symbols':function_inventory(tree),'entrypoints':[{'line':n.lineno,'command':n.args[0].value} for n in ast.walk(tree) if isinstance(n,ast.Call) and call_label(n.func)=='add_parser' and n.args and isinstance(n.args[0],ast.Constant) and isinstance(n.args[0].value,str)]}
def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--source',type=Path,required=True);p.add_argument('--showcase',type=Path,required=True);p.add_argument('--shared',type=Path,required=True);a=p.parse_args();root=a.source.resolve()
    if sgit(root,'rev-parse','HEAD')!=BASE or sgit(root,'rev-parse','HEAD^{tree}')!=TREE:raise SystemExit('exact base required')
    if sha(a.showcase.read_bytes())!=SHOW or sha(a.shared.read_bytes())!=SHARED:raise SystemExit('historical archive pin mismatch')
    listing=git(root,'ls-tree','-r','-z',BASE);files={}
    for row in listing.split(b'\0'):
        if not row:continue
        meta,name=row.split(b'\t',1);mode,kind,blob=meta.decode().split();files[name.decode()]={'mode':mode,'kind':kind,'blob':blob}
    modules={};calls=[];test_modules={};skipped_nonpython=[]
    # Every tracked Python source is parsed, not just selected entrypoints.
    for name,f in sorted(files.items()):
        if f['kind']!='blob' or not name.endswith('.py') or not name.startswith(('devtool/','tests/')):continue
        data=(root/name).read_bytes()
        if sgit(root,'hash-object','--no-filters',str(root/name))!=f['blob']:raise SystemExit('working source drift: '+name)
        tree=ast.parse(data,filename=name)
        if name.startswith('devtool/'):
            relevant=name.removeprefix('devtool/').startswith(PREFIXES)
            if relevant:modules[name]={**f,**describe(data)}
            for node in ast.walk(tree):
                if isinstance(node,ast.Call) and (label:=call_label(node.func)) in CALLS:
                    calls.append({'path':name,'line':node.lineno,'symbol':label})
        elif name.startswith('tests/'):
            matches=sorted({call_label(x.func) for x in ast.walk(tree) if isinstance(x,ast.Call)} & CALLS)
            imports=sorted({x.module or '' for x in ast.walk(tree) if isinstance(x,ast.ImportFrom) and (x.module or '').startswith('devtool.') and (x.module or '').removeprefix('devtool.').replace('.','/').startswith(PREFIXES)})
            if matches or imports or re.search(r'(m6|launcher_v[34]|launcher_contract_v3|delivery_rich|artifact_lifecycle_ui|ci24|exo|workflow|rich_progress|execution_presentation|operator_rich)',name):
                test_modules[name]={**f,'sha256':sha(data),'symbols':[x for x in function_inventory(tree) if x['name'].startswith('test_')],'matching_calls':matches,'imports':imports}
    hist={}
    for rev,paths in ((V3,['devtool/launcher_contract_v3.py','devtool/launcher_validation_contract.py','devtool/launcher_runtime_compat.py']),(HIST,['devtool/rich_progress.py','devtool/generic_progress.py','devtool/gradle_progress.py','devtool/npm_progress.py','devtool/dotnet_progress.py','devtool/hud.py'])):
        hist[rev]={'tree':sgit(root,'rev-parse',rev+'^{tree}'),'files':{name:{'blob':sgit(root,'rev-parse',rev+':'+name),**describe(git(root,'show',rev+':'+name))} for name in paths}}
    def archive(path,prefix):
        with zipfile.ZipFile(path) as z:
            return {'sha256':sha(path.read_bytes()),'members':{n:describe(z.read(n)) for n in z.namelist() if n.endswith('.py') and (n=='__main__.py' or n.startswith(prefix))}}
    result={'schema':'devtool.tlo.m30.lexical-inventory.v1','repository':'Mikeyphw/devtool','source_commit':BASE,'source_tree':TREE,'scope':'tracked Python; explicit parser literals and selected calls; dynamic dispatch reviewed separately','modules':modules,'call_sites':calls,'test_modules':test_modules,'historical_sources':hist,'showcase':archive(a.showcase,'showcase/'),'shared_launcher':archive(a.shared,'devtool/'),'tracked_paths':len(files)}
    print(json.dumps(result,sort_keys=True,indent=2))
if __name__=='__main__':main()
