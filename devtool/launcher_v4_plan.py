"""Source-bound finite local/hosted pytest placement for reviewed providers.

The author supplies mandatory local regressions and a finite optional local
budget. The planner never runs a test, installs dependencies or selects a
hosted workflow from package data. Every deferral must be covered by a reviewed
full-inventory provider at both source endpoints.
"""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import sys

from . import launcher_v4_package as package
from . import ci24_profiles as ci
from .native_source_identity import git_bytes
from .native_repository import identity
from .native_runtime_preflight import _git


def _module_name(path: str) -> str:
    return path[:-3].replace('/','.').removesuffix('.__init__')


def _imports(raw: bytes, path: str) -> set[str]:
    node=ast.parse(raw,filename=path);result=set()
    for n in ast.walk(node):
        if isinstance(n,ast.Import):
            result.update(a.name for a in n.names)
        elif isinstance(n,ast.ImportFrom):
            base=n.module or ''
            if n.level:
                parts=_module_name(path).split('.')
                # Relative imports are resolved against containing package.
                if not path.endswith('/__init__.py'):parts=parts[:-1]
                if n.level>len(parts):continue
                base='.'.join(parts[:len(parts)-n.level+1]+([base] if base else []))
            if base:
                result.add(base);result.update(base+'.'+a.name for a in n.names)
    return result


def _affected(root: Path, post: str, changed: set[str], test_paths: set[str], production: set[str]) -> set[str]:
    changed_modules={_module_name(p) for p in changed if p in production or (p.startswith('devtool/') and p.endswith('.py'))}
    deps={}
    for path in sorted(production|test_paths):
        try:deps[path]=_imports(ci.blob(root,post,path),path)
        except (SyntaxError,UnicodeError) as exc:
            raise package.PackageError('unreviewed Python discovery shape: '+path) from exc
    # Transitive production importers are affected, not just direct test imports.
    seen=set(changed_modules)
    while True:
        old=len(seen)
        for path in production:
            if deps[path]&seen:seen.add(_module_name(path))
        if len(seen)==old:break
    return {p for p in test_paths if deps[p]&seen or p in changed}


def plan(root: Path, base: str, post: str, *, mandatory: list[str], local_budget: int,
         dependencies: list[str]|None=None) -> dict:
    package.token(base,package.GIT,'base');package.token(post,package.GIT,'post')
    actual=identity(root,clean=True)
    package.require(actual['source_sha']==post and _git(root,'rev-list','--parents','-n','1',post)==post+' '+base,
                    'planner needs one reviewed clean direct-child postimage')
    provider=ci.profile_for(actual['repository'])
    package.require(provider.id==ci.DEVTOOL.id,'no reviewed pytest placement provider; explicit local validation needed')
    ci.bind(root,base,provider);ci.bind(root,post,provider)
    package.require(type(local_budget) is int and 1<=local_budget<=128,'local budget outside finite contract')
    package.require(isinstance(mandatory,list) and mandatory and len(mandatory)==len(set(mandatory)),
                    'explicit reviewed mandatory regression roster required')
    rows=ci.tree_entries(root,post,'devtool','tests')
    tests={p for p,r in rows.items() if p.startswith('tests/') and Path(p).name.startswith('test_') and p.endswith('.py') and r[0] in ('100644','100755') and r[1]=='blob'}
    prod={p for p,r in rows.items() if p.startswith('devtool/') and p.endswith('.py') and r[0] in ('100644','100755') and r[1]=='blob'}
    changed=set(x.decode('utf-8') for x in git_bytes(root,'diff-tree','--no-commit-id','--no-renames','--name-only','-r','-z',base,post).split(b'\0') if x)
    package.require(changed and all(p in tests for p in mandatory),'mandatory module missing or unsupported')
    local=set(mandatory)|(changed&tests)
    package.require(len(local)<=local_budget,'mandatory changed tests exceed local budget; review, never drop them')
    affected=_affected(root,post,changed,tests,prod)
    # Byte size is a deterministic scheduling proxy, not a claim of measured
    # duration. All unselected modules remain mandatory on verified hosted CI.
    ordered=sorted(affected-local,key=lambda p:(rows[p][3],p))
    local.update(ordered[:local_budget-len(local)])
    hosted=tests-local
    package.require(hosted and len(hosted)<=1024,'hosted roster outside reviewed package capacity')
    profile={'schema':package.PROFILE_SCHEMA,'dependencies':dependencies or ['pytest'],
             'local_pytest':sorted(local),'hosted_pytest':sorted(hosted),'hosted_provider':provider.id}
    # The existing native package validator remains the owner of exact argv.
    changes=[{'path':p,'action':('delete' if p not in ci.tree_entries(root,post,p) else
                                  'modify' if p in ci.tree_entries(root,base,p) else 'add')} for p in sorted(changed)]
    validation=package.validation_profile(profile,actual['repository'],changes)
    return {'schema':'devtool.launcher-test-placement.v1','source_sha':base,'post_sha':post,'post_tree':actual['source_tree'],
            'provider':provider.id,'local_budget':local_budget,'affected_modules':sorted(affected),
            'mandatory_modules':sorted(set(mandatory)|(changed&tests)),'module_count':len(tests),
            'selection_proxy':'committed blob size, not measured duration','profile':profile,'native_validation':validation,
            'hosted_acceptance':'PENDING','release_qualified':False}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--repo',required=True,type=Path);p.add_argument('--base',required=True);p.add_argument('--post',required=True)
    p.add_argument('--mandatory',required=True,action='append');p.add_argument('--local-budget',required=True,type=int)
    p.add_argument('--dependency',action='append')
    a=p.parse_args(argv)
    try:
        print(json.dumps(plan(a.repo,a.base,a.post,mandatory=a.mandatory,local_budget=a.local_budget,dependencies=a.dependency),sort_keys=True))
        return 0
    except (OSError,ValueError,RuntimeError,KeyError,TypeError) as e:
        print('TEST_PLACEMENT_REFUSED: '+str(e),file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
