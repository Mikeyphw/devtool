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
from . import launcher_v4_cost as cost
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


def _affected(root: Path, post: str, changed: set[str], test_paths: set[str], production: set[str], *, production_root="devtool") -> set[str]:
    changed_modules={_module_name(p) for p in changed if p in production or (p.startswith(production_root+'/') and p.endswith('.py'))}
    deps={}
    for path in sorted(production|test_paths):
        try:deps[path]=_imports(ci.blob(root,post,path),path)
        except (SyntaxError,UnicodeError) as exc:
            raise package.PackageError('unreviewed Python discovery shape: '+path, code='VALIDATION_UNREVIEWED_PYTHON_DISCOVERY_SHAPE') from exc
    # Transitive production importers are affected, not just direct test imports.
    seen=set(changed_modules)
    while True:
        old=len(seen)
        for path in production:
            if deps[path]&seen:seen.add(_module_name(path))
        if len(seen)==old:break
    return {p for p in test_paths if deps[p]&seen or p in changed}


def _review_node(root: Path, post: str, selector: str, tests: set[str], *, payload=None) -> None:
    """Validate finite static pytest selectors against the committed postimage.

    A function selector includes all of its parametrizations. Dynamic names,
    collection plugins, arbitrary flags and implicit module expansion are not
    admitted by this targeted authoring route. Pytest still owns discovery.
    """
    package.require(isinstance(selector,str) and len(selector)<=220
                    and package.TEST_NODE.fullmatch(selector) and '::' in selector,
                    'targeted placement requires exact pytest function or method selectors', code='VALIDATION_TARGETED_PLACEMENT_REQUIRES_EXACT_PYTEST_FUNCTION_OR_METHOD_SELECTORS')
    path,*parts=selector.split('::')
    package.require(path in tests,'mandatory test module missing or unsupported', code='VALIDATION_MANDATORY_TEST_MODULE_MISSING_OR_UNSUPPORTED')
    try:
        tree=ast.parse(payload[path] if payload is not None and path in payload else ci.blob(root,post,path),filename=path)
    except (SyntaxError,UnicodeError) as exc:
        raise package.PackageError('unreviewed targeted discovery shape: '+path, code='VALIDATION_UNREVIEWED_TARGETED_DISCOVERY_SHAPE') from exc
    body=tree.body
    if len(parts)==2:
        classes=[node for node in body if isinstance(node,ast.ClassDef) and node.name==parts[0]]
        package.require(len(classes)==1,'targeted test class missing or ambiguous', code='VALIDATION_TARGETED_TEST_CLASS_MISSING_OR_AMBIGUOUS')
        body=classes[0].body
    functions=[node for node in body if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name==parts[-1]]
    package.require(parts[-1].startswith('test_') and len(functions)==1,
                    'targeted test function missing or ambiguous', code='VALIDATION_TARGETED_TEST_FUNCTION_MISSING_OR_AMBIGUOUS')


def _dotcli_provider(root, source, repository):
    from .ci24_receiver import Profile
    provider=ci.select(root,source,repository)
    package.require(repository.casefold()=='mikeyphw/dotcli' and isinstance(provider,Profile)
                    and provider.policy['inventory']=={'root':'tests','pattern':'test_*.py','roster':'config/ci24-pytest-roster.json'}
                    and provider.policy['routes']['pull_request'] is not None,
                    'DotCLI hosted provider not independently reviewed', code='CI24_PROVIDER_UNVERIFIED')
    return provider


def verify_dotcli_placement(root,source,repository,profile,payload,deleted,*,manifest=None):
    """Require the owner-admitted receiver and complete prospective CI24 roster."""
    from .ci24_receiver import validate_transition
    from .github_actions import GitHubActionsError
    try:
        provider=_dotcli_provider(root,source,repository)
        if manifest is None:
            roster=validate_transition(root,source,provider,payload,deleted=deleted)
        else:
            from .ci24_producer_transition import verify_package
            roster,_=verify_package(root,manifest,payload,provider,deleted)
    except GitHubActionsError as exc:
        raise package.PackageError('DotCLI CI24 review or prospective inventory refused', code='CI24_PROVIDER_UNVERIFIED') from exc
    package.require(set(profile['hosted_pytest'])==set(roster),
                    'DotCLI hosted roster must equal the complete reviewed postimage inventory', code='VALIDATION_ROSTER_MISSING')
    for selector in profile['local_pytest']:
        _review_node(root,source,selector,set(roster),payload=payload)


def plan(root: Path, base: str, post: str, *, mandatory: list[str], local_budget: int,
         dependencies: list[str]|None=None, targeted: bool=False,
         reasons: dict[str,str]|None=None, optional: list[str]|None=None,
         timing_review: bytes|None=None, timing_review_sha256: str|None=None,
         termux_environment_sha256: str|None=None, time_budget_ms: int|None=None,
         budget_exception: str|None=None) -> dict:
    package.token(base,package.GIT,'base');package.token(post,package.GIT,'post')
    actual=identity(root,clean=True)
    package.require(actual['source_sha']==post and _git(root,'rev-list','--parents','-n','1',post)==post+' '+base,
                    'planner needs one reviewed clean direct-child postimage', code='VALIDATION_PLANNER_NEEDS_ONE_REVIEWED_CLEAN_DIRECT_CHILD_POSTIMAGE')
    dotcli=actual['repository'].casefold()=='mikeyphw/dotcli'
    if dotcli:
        package.require(targeted,'DotCLI placement requires targeted local selectors', code='VALIDATION_TARGETED_PLACEMENT_REQUIRES_EXACT_PYTEST_FUNCTION_OR_METHOD_SELECTORS')
        provider=_dotcli_provider(root,base,actual['repository'])
        from .launcher_v4_author import committed_delta
        inventory,payload=committed_delta(root,base,post)
        from .ci24_producer_transition import validate
        prospective,staged=validate(root,base,provider,payload,deleted={row['path'] for row in inventory if row['action']=='delete'},tree=actual['source_tree'])
        if not staged:
            successor=_dotcli_provider(root,post,actual['repository'])
            package.require(provider.binding()==successor.binding() and prospective==successor.roster,'CI24 provider roster differs', code='VALIDATION_ROSTER_MISSING')
    else:
        provider=ci.profile_for(actual['repository'])
        package.require(provider.id==ci.DEVTOOL.id,'no reviewed pytest placement provider; explicit local validation needed', code='VALIDATION_NO_REVIEWED_PYTEST_PLACEMENT_PROVIDER_EXPLICIT_LOCAL_VALIDATION_NEEDED')
        ci.bind(root,base,provider);ci.bind(root,post,provider)
    provider_id=package.DOTCLI_CI24_PROVIDER if dotcli else provider.id
    package.require(type(local_budget) is int and 1<=local_budget<=128,'local budget outside finite contract', code='VALIDATION_LOCAL_BUDGET_OUTSIDE_FINITE_CONTRACT')
    package.require(isinstance(mandatory,list) and mandatory and all(isinstance(n,str) for n in mandatory)
                    and len(mandatory)==len(set(mandatory)),
                    'explicit reviewed mandatory regression roster required', code='VALIDATION_EXPLICIT_REVIEWED_MANDATORY_REGRESSION_ROSTER_REQUIRED')
    production_root='dotcli' if dotcli else 'devtool'
    rows=ci.tree_entries(root,post,production_root,'tests')
    tests={p for p,r in rows.items() if p.startswith('tests/') and Path(p).name.startswith('test_') and p.endswith('.py') and r[0] in ('100644','100755') and r[1]=='blob'}
    prod={p for p,r in rows.items() if p.startswith(production_root+'/') and p.endswith('.py') and r[0] in ('100644','100755') and r[1]=='blob'}
    if dotcli:
        package.require(tests==set(prospective),'CI24 provider roster differs', code='VALIDATION_ROSTER_MISSING')
    changed=set(x.decode('utf-8') for x in git_bytes(root,'diff-tree','--no-commit-id','--no-renames','--name-only','-r','-z',base,post).split(b'\0') if x)
    package.require(bool(changed),'empty changed scope', code='VALIDATION_EMPTY_CHANGED_SCOPE')
    duration_requested = any(v is not None for v in (optional, timing_review, timing_review_sha256,
                                                        termux_environment_sha256, time_budget_ms, budget_exception))
    package.require(not duration_requested or (targeted and timing_review is not None
                    and timing_review_sha256 is not None and termux_environment_sha256 is not None),
                    'duration planning requires targeted placement and independently pinned timing review and environment',
                    code='VALIDATION_DURATION_REVIEW_REQUIRED')
    cost_report = None
    if targeted:
        optional = [] if optional is None else optional
        package.require(isinstance(optional,list) and all(isinstance(n,str) for n in optional)
                        and len(optional)<=1024 and len(optional)==len(set(optional)) and not set(mandatory)&set(optional),
                        'optional selectors must be distinct from mandatory local selectors', code='VALIDATION_DURATION_OPTIONAL_ROSTER_INVALID')
        candidates = set(mandatory)|set(optional)
        package.require(isinstance(reasons,dict) and set(reasons)==candidates
                        and all(isinstance(v,str) and 0<len(v.strip())<=240
                                and all(c.isprintable() for c in v) for v in reasons.values()),
                        'every targeted selector requires an explicit bounded local reason', code='VALIDATION_EVERY_TARGETED_SELECTOR_REQUIRES_AN_EXPLICIT_BOUNDED_LOCAL_REASON')
        for selector in sorted(candidates):
            _review_node(root,post,selector,tests)
        local=set(mandatory)
        package.require(len(local)<=local_budget,'mandatory selectors exceed local budget; review, never drop them', code='VALIDATION_MANDATORY_SELECTORS_EXCEED_LOCAL_BUDGET_REVIEW_NEVER_DROP_THEM')
        if duration_requested:
            local, cost_report = cost.select(raw=timing_review, reviewed_sha256=timing_review_sha256,
                repository=actual['repository'], base=base, post=post, tree=actual['source_tree'],
                environment_sha256=termux_environment_sha256, mandatory=set(mandatory), optional=set(optional),
                local_budget=local_budget, time_budget_ms=cost.DEFAULT_BUDGET_MS if time_budget_ms is None else time_budget_ms,
                exception=budget_exception)
        # CI24 owns the complete module roster, including modules from which
        # a safety-critical node is selected locally. Budget is a ceiling, not
        # a quota. Never promote a whole module just because it changed.
        hosted=tests
    else:
        package.require(reasons is None,'local reasons require targeted placement', code='VALIDATION_LOCAL_REASONS_REQUIRE_TARGETED_PLACEMENT')
        package.require(all(p in tests for p in mandatory),'mandatory module missing or unsupported', code='VALIDATION_MANDATORY_MODULE_MISSING_OR_UNSUPPORTED')
        local=set(mandatory)|(changed&tests)
        package.require(len(local)<=local_budget,'mandatory changed tests exceed local budget; review, never drop them', code='VALIDATION_MANDATORY_CHANGED_TESTS_EXCEED_LOCAL_BUDGET_REVIEW_NEVER_DROP_THEM')
        # Legacy module-budget mode retains the existing scheduling policy.
        affected=_affected(root,post,changed,tests,prod,production_root=production_root)
        ordered=sorted(affected-local,key=lambda p:(rows[p][3],p))
        local.update(ordered[:local_budget-len(local)])
        hosted=tests-local
    if targeted:
        affected=_affected(root,post,changed,tests,prod,production_root=production_root)
    package.require(hosted and len(hosted)<=1024,'hosted roster outside reviewed package capacity', code='VALIDATION_HOSTED_ROSTER_OUTSIDE_REVIEWED_PACKAGE_CAPACITY')
    profile={'schema':package.PROFILE_SCHEMA,'dependencies':dependencies or ['pytest'],
             'local_pytest':sorted(local),'hosted_pytest':sorted(hosted),'hosted_provider':provider_id}
    # The existing native package validator remains the owner of exact argv.
    changes=[{'path':p,'action':('delete' if p not in ci.tree_entries(root,post,p) else
                                  'modify' if p in ci.tree_entries(root,base,p) else 'add')} for p in sorted(changed)]
    validation=package.validation_profile(profile,actual['repository'],changes)
    result={'schema':'devtool.launcher-test-placement.v1','source_sha':base,'post_sha':post,'post_tree':actual['source_tree'],
            'provider':provider_id,'local_budget':local_budget,'affected_modules':sorted(affected),
            'mandatory_modules':sorted({x.split('::')[0] for x in mandatory}|(changed&tests)),
            'module_count':len(tests),
            'selection_proxy':'explicit reviewed selectors, no automatic expansion' if targeted else 'committed blob size, not measured duration',
            'profile':profile,'native_validation':validation,
            'hosted_acceptance':'PENDING','release_qualified':False}
    if targeted:
        result.update(selection_mode='targeted',local_selector_count=len(local),hosted_module_count=len(hosted),
                      local_reasons={key:reasons[key] for key in sorted(local)},
                      hosted_workflow=provider.workflow_for('pull_request') if dotcli else provider.workflow_for(),
                      local_argv=validation['validation']['tests'][0]['command'])
    if cost_report is not None:
        result.update(selection_mode='duration-aware-targeted',
                      selection_proxy='independently pinned reviewed duration upper bounds',
                      duration_plan=cost_report,
                      candidate_reasons={key:reasons[key] for key in sorted(candidates)})
    return result


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--repo',required=True,type=Path);p.add_argument('--base',required=True);p.add_argument('--post',required=True)
    p.add_argument('--mandatory',required=True,action='append');p.add_argument('--local-budget',required=True,type=int)
    p.add_argument('--dependency',action='append')
    p.add_argument('--targeted',action='store_true',help='Use only reviewed exact node selectors; CI24 retains full module coverage')
    p.add_argument('--local-reason',action='append',nargs=2,metavar=('SELECTOR','REASON'))
    p.add_argument('--optional',action='append',help='Reviewed optional exact selector; may be placed in CI24')
    p.add_argument('--timing-review',type=Path,help='Reviewed bounded Termux timing input JSON')
    p.add_argument('--timing-review-sha256',help='Independent digest of the timing review')
    p.add_argument('--termux-environment-sha256',help='Independent reviewed Termux environment identity')
    p.add_argument('--time-budget-ms',type=int,help='Planning ceiling in milliseconds (default 60000); never a timeout')
    p.add_argument('--budget-exception',help='Explicit reason to retain required local tests with unknown or excessive cost')
    a=p.parse_args(argv)
    try:
        reasons=dict(a.local_reason) if a.local_reason is not None else None
        package.require(a.local_reason is None or len(reasons)==len(a.local_reason),'duplicate local selector reason', code='VALIDATION_DUPLICATE_LOCAL_SELECTOR_REASON')
        timing = cost.read_review(a.timing_review,a.timing_review_sha256) if a.timing_review is not None else None
        print(json.dumps(plan(a.repo,a.base,a.post,mandatory=a.mandatory,local_budget=a.local_budget,
            dependencies=a.dependency,targeted=a.targeted,reasons=reasons,optional=a.optional,
            timing_review=timing,timing_review_sha256=a.timing_review_sha256,
            termux_environment_sha256=a.termux_environment_sha256,time_budget_ms=a.time_budget_ms,
            budget_exception=a.budget_exception),sort_keys=True))
        return 0
    except (OSError,ValueError,RuntimeError,KeyError,TypeError) as e:
        print('TEST_PLACEMENT_REFUSED: '+str(e),file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
