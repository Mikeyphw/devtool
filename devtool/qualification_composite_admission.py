"""QRE43: reconcile an independently pinned obligation roster with actual gates.

Reuse the graph/session and hosted composition verifiers, not caller PASS JSON.
No authority to skip hosted workflows, merge, sign or release is conferred.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sys
import tempfile
from dataclasses import replace
import tomllib

from . import local_source_qualification as q
from . import qualification_effective_inputs as e
from . import qualification_graph_session as session
from . import qualification_guest_gate as guest
from . import qualification_composition as hosted
from . import qualification_native_build as native

REVIEW = 'devtool.composite-admission-review.v1'
SCHEMA = 'devtool.composite-admission.v1'
LOCAL = {'local-source', 'native'}
HOSTED = {'hosted-source', 'ci24'}
EXTERNAL = HOSTED | {'browser', 'emulator', 'device', 'signing', 'release', 'hosted-project'}


def requirement_id(kind, identity):
    name = 'derived-' + kind + '-' + identity if isinstance(identity,str) else ''
    return name if e.ID.fullmatch(name) else 'derived-' + kind + '-' + e.digest(identity)[:32]


def _reviewed_binary(binary, execution):
    chain = execution.get('toolchain', {})
    if binary.startswith('/'):
        return binary if chain.get(binary.lstrip('/'), {}).get('mode') == '100755' else ''
    if '/' in binary:
        return ''
    return next((p + '/' + binary for p in native.FIXED_ENV['PATH'].split(':')
                 if chain.get((p + '/' + binary).lstrip('/'), {}).get('mode') == '100755'), '')


def _command_matches(spec, execution, env, cwd=""):
    command = list(spec.command)
    if (not command or execution.get('cwd', '') != cwd or spec.selection_groups or spec.gradle_tasks or
            execution.get('paths') != ['*'] or 'generated_entry' in execution or 'generated_tools' in execution):
        return False
    argv = execution.get('argv', [])
    if not argv:
        return False
    binary = _reviewed_binary(command[0], execution)
    if not binary or not all(_reviewed_binary(tool, execution) for tool in spec.required_tools):
        return False
    if set(spec.required_capabilities) - {'linux', 'posix'}:
        return False
    declared_env = {**env, **dict(spec.env)}
    return (argv == [binary, *command[1:]] and
            all(native.FIXED_ENV.get(k) == v for k, v in declared_env.items() if k in native.FIXED_ENV) and
            execution.get('environment') == {k:v for k,v in declared_env.items() if k not in native.FIXED_ENV} and
            (spec.timeout_seconds is None or execution.get('timeout') == spec.timeout_seconds))


def _campaign_matches(spec, execution, env, cwd=''):
    """Only the original unfiltered pytest campaign contract is applicable.

    Do not equate a full partition campaign with arbitrary pytest options,
    selected groups, an explicit per-command timeout or a different environment.
    """
    command = list(spec.command)
    if (spec.runner != 'pytest' or len(command) != 3 or command[1:] != ['-m', 'pytest'] or
            execution.get('gate') != q.GATE or cwd or spec.cwd not in (None, '.', './') or
            spec.selection_groups or spec.gradle_tasks or spec.timeout_seconds is not None or
            env or spec.env or spec.required_tools or set(spec.required_capabilities) - {'linux', 'posix'}):
        return False
    binary = command[0]
    if not Path(binary).is_absolute():
        if '/' in binary:
            return False
        binary = shutil.which(binary, path=os.pathsep.join(execution['path']))
    return binary == execution['python']


def _external_scope(spec):
    # Explicit capabilities and typed declarations, not file extensions.
    capabilities = set(spec.required_capabilities) | {spec.runner}
    if 'emulator' in capabilities:
        return 'emulator'
    if (spec.requires_device or capabilities & {'device', 'android-device', 'instrumentation', 'android-instrumentation'} or
            any(task.rsplit(':', 1)[-1].lower().startswith(('connected', 'device')) for task in spec.gradle_tasks)):
        return 'device'
    if capabilities & {'browser', 'chromium', 'playwright'}:
        return 'browser'
    if capabilities & {'signing', 'release'}:
        return 'release' if 'release' in capabilities else 'signing'
    if (spec.requires_network or spec.gradle_tasks or spec.runner in ('gradle', 'android') or
            set(spec.required_capabilities) - {'linux', 'posix'}):
        return 'hosted-project'
    return None


def project_transition(root, request, target=''):
    """Bind changed committed configuration to the existing external review.

    A feature cannot silently retire a previously required declaration. The
    same review can explicitly acknowledge a configuration transition.
    """
    from .config import CONFIG_NAME
    if request['base'] == request['target']:
        return None
    identities = []
    for commit in (request['base'], request['target']):
        _, inventory = e.inventory(root, commit)
        row = inventory.get(CONFIG_NAME)
        if row is not None:
            e.need(row['kind'] == 'blob' and row['mode'] in ('100644', '100755'),
                   'COMPOSITE_PROJECT_CONFIG_INVALID')
        identities.append(row['oid'] if row else None)
    if identities[0] == identities[1]:
        return None
    return e.digest({'base': request['base'], 'target': request['target'],
                     'project_target': target, 'before': identities[0], 'after': identities[1]})


def derive(root, request, local, browser_row=None, project_target=""):
    """Return exact graph + required committed TestSpec obligations.

    The graph may cover additional explicitly reviewed gates. All required
    declared tests (and their dependencies) must be covered; no caller list of
    'applicable languages' can hide one. This bounded native bridge supports
    root-cwd explicit command TestSpecs. Other declarations remain a blocker,
    rather than treating a similarly named gate as proof.
    """
    from .config import (CONFIG_NAME, _parse_test_specs, _validate_repo_top_level_namespaces,
                         _load_named_targets, _default_target_name)
    from .workspace import load_workspace_config

    result = []
    for scope, gid in sorted(local):
        ref = {'scope': scope, 'gate': gid}
        result.append({'id': requirement_id('graph', ref), 'gates': [ref]})
    _, inventory = e.inventory(root, request['target'])
    if CONFIG_NAME not in inventory:
        e.need(not project_target, 'COMPOSITE_PROJECT_TARGET_UNKNOWN')
        return result
    raw = e.read_blob(root, inventory[CONFIG_NAME])
    # Use the same declaration parser as normal project execution, but read
    # immutable committed bytes rather than ambient user/global overrides.
    try:
        document = tomllib.loads(raw.decode('utf-8'))
        _validate_repo_top_level_namespaces(document, source=root / CONFIG_NAME)
        specs = _parse_test_specs(document, CONFIG_NAME)
    except (SystemExit, ValueError) as exc:
        raise e.InputRefusal('COMPOSITE_PROJECT_CONFIG_INVALID') from exc
    project = document.get('project', {})
    e.need(type(project) is dict, 'COMPOSITE_PROJECT_CONFIG_INVALID')
    env = document.get('env', {})
    e.need(type(env) is dict and all(type(k) is str for k in env), 'COMPOSITE_PROJECT_ENV_INVALID')
    env = {k: str(v) for k, v in env.items()}
    # Reuse canonical target resolution on committed configuration. No global
    # config, environment override, or ambiguous target is silently selected.
    try:
        targets = _load_named_targets(root, document.get('targets', {}), env)
        workspace = load_workspace_config(document.get('workspace'), targets,
                                          legacy_default_target=str(project.get('default_target', '')))
        target_name = _default_target_name(project, targets, workspace_default=workspace.default_target,
                                           requested=project_target, explicit_solution='', explicit_project='',
                                           allow_ambiguous=False)
    except (SystemExit, ValueError) as exc:
        raise e.InputRefusal('COMPOSITE_PROJECT_TARGET_INVALID') from exc
    e.need(not target_name or target_name in targets, 'COMPOSITE_PROJECT_TARGET_UNKNOWN')
    target = targets.get(target_name)
    if target:
        env = dict(target.env)
    # Use raw committed root declarations: canonical target paths are otherwise
    # resolved through the ambient checkout (including untracked symlinks).
    target_doc = document.get('targets', {}).get(target_name, {})
    project_root = target_doc.get('root') or project.get('root', '')
    if not project_root and project.get('runner', project.get('kind')) == 'command':
        project_root = '.'
    # Canonical Python discovery for a single, unambiguous committed root.
    # Complex workspace/auto-detection stays explicit rather than reading
    # generated or untracked markers from the operator's checkout.
    if not project_root and (target_doc.get('runner') or project.get('runner', project.get('kind'))) == 'python':
        markers = {'pyproject.toml','setup.py','setup.cfg','requirements.txt','Pipfile','uv.lock',
                   'poetry.lock','pdm.lock','tox.ini','noxfile.py','pytest.ini'}
        from .python_support import IGNORED_DIRECTORIES
        roots = {str(Path(name).parent) for name, row in inventory.items()
                 if Path(name).name in markers and row['mode'] in ('100644','100755') and
                 not set(Path(name).parts).intersection(IGNORED_DIRECTORIES)}
        if len(roots) == 1 and not (target_doc.get('build_target') or target_doc.get('cwd') or project.get('build_target')):
            project_root = roots.pop()

    def source_cwd(value):
        if value is None or value == '':
            return None
        e.need(type(value) is str and not Path(value).is_absolute(), 'COMPOSITE_PROJECT_ROOT_UNSUPPORTED')
        if value in ('.', './'):
            return ''
        value = value.removeprefix('./').rstrip('/')
        e.path_name(value)
        e.need(any(name.startswith(value + '/') for name in inventory), 'COMPOSITE_PROJECT_CWD_NOT_COMMITTED')
        return value

    root_cwd = source_cwd(project_root) == ''
    inventory_model = None

    def expand_selection(spec):
        nonlocal inventory_model
        if not spec.selection_groups:
            return spec
        e.need(spec.runner == 'pytest', 'COMPOSITE_PROJECT_SELECTION_UNSUPPORTED')
        from .test_inventory import compile_pytest_inventory, DEFAULT_INVENTORY_FILE
        if inventory_model is None:
            # Only the canonical inventory compiler's actual input roster is
            # staged, from verified Git blobs. Never inspect ambient test files.
            with tempfile.TemporaryDirectory(prefix='devtool-composite-inventory-') as directory:
                staged = Path(directory)
                for name, row in inventory.items():
                    basename = Path(name).name
                    if name != DEFAULT_INVENTORY_FILE and not (basename.endswith('.py') and
                            (basename.startswith('test_') or basename.endswith('_test.py'))):
                        continue
                    path = staged / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(e.read_blob(root, row))
                inventory_model = compile_pytest_inventory(staged)
        try:
            selection = inventory_model.select(groups=spec.selection_groups)
        except ValueError as exc:
            raise e.InputRefusal('COMPOSITE_PROJECT_SELECTION_INVALID:' + spec.id) from exc
        nodes = selection.resolved_pytest_nodes
        e.need(bool(nodes) and all(not n.startswith('-') and n.split('::', 1)[0] in inventory and
               inventory[n.split('::', 1)[0]]['mode'] in ('100644','100755') for n in nodes),
               'COMPOSITE_PROJECT_SELECTION_UNSUPPORTED')
        selected_checks = [row for row in inventory_model.specs if row.id in selection.resolved_check_ids]
        return replace(spec, command=(*spec.command, *nodes), selection_groups=(),
                       required_tools=tuple(sorted(set(spec.required_tools) | {v for row in selected_checks for v in row.required_tools})),
                       required_capabilities=tuple(sorted(set(spec.required_capabilities) | {v for row in selected_checks for v in row.required_capabilities})),
                       resources=tuple(sorted(set(spec.resources) | {v for row in selected_checks for v in row.resources})))
    contracts = {g['id']:g for g in request['graph_review']['gates']}
    selected = {}; visiting = set()

    def cover(tid):
        e.need(tid in specs and tid not in visiting, 'COMPOSITE_PROJECT_DEPENDENCY_INVALID')
        if tid in selected:
            return selected[tid]
        visiting.add(tid)
        original = specs[tid]
        spec = expand_selection(original)
        cwd = source_cwd(spec.cwd if spec.cwd is not None else project_root)
        if original.selection_groups:
            e.need(cwd == '', 'COMPOSITE_PROJECT_SELECTION_CWD_UNSUPPORTED')
        deps = [cover(dep) for dep in spec.dependencies]
        scope = _external_scope(spec)
        if scope:
            # Original external adapters must prove the exact command, not
            # simply the declared name. A pending external remains visible.
            key = (scope, requirement_id('external', tid))
            if scope == 'browser' and browser_row is not None:
                from . import standalone_js_qualification as js
                step = next(s for s in js.js_steps(browser_row) if s['id'] == 'javascript-tests')
                # The existing adapter is a specific reviewed browser harness,
                # not evidence for an arbitrary named UI test.
                if (list(spec.command) == step['argv'] and
                        (spec.cwd in ('.','./') or (spec.cwd is None and root_cwd)) and
                        not (env or spec.env or spec.selection_groups or spec.required_tools or spec.resources) and
                        set(spec.required_capabilities) <= {'browser', 'chromium', 'playwright'} and
                        (spec.timeout_seconds is None or spec.timeout_seconds == browser_row['timeout'])):
                    key = ('browser', 'javascript-tests')
        else:
            matches = []
            for gate_scope, gid in local:
                reviewed = request['reviews'][gid]
                if (gate_scope == 'native' and cwd is not None and
                        ((reviewed.get('adapter') == native.ADAPTER and _command_matches(spec, reviewed['execution'], env, cwd)) or
                         (reviewed.get('adapter') == 'pytest-campaign' and _campaign_matches(spec, reviewed['execution'], env, cwd)))):
                    if all(dep[0] in ('native', 'local-source') and dep[1] in contracts[gid]['requires'] for dep in deps) and set(spec.resources) <= set(contracts[gid]['resources']):
                        matches.append((gate_scope,gid))
            e.need(len(matches) == 1, 'COMPOSITE_PROJECT_TEST_UNCOVERED_OR_AMBIGUOUS:'+tid)
            key = matches[0]
        selected[tid] = key
        visiting.remove(tid)
        refs = [{'scope':s,'gate':g} for s,g in sorted(set([key,*deps]))]
        result.append({'id': requirement_id('test', tid), 'gates': refs})
        return key

    for tid, spec in sorted(specs.items()):
        if spec.required:
            cover(tid)
    return result


def _outside(root, path):
    path = Path(path).absolute()
    e.need(not path.resolve().is_relative_to(root), 'COMPOSITE_REVIEW_MUST_BE_EXTERNAL')
    return path


def _review(root, review_path, review_pin, graph_path):
    root = Path(root).resolve(strict=True)
    e.need(type(review_pin) is str and q.HEX.fullmatch(review_pin), 'COMPOSITE_REVIEW_PIN_REQUIRED')
    review = q.load(_outside(root, review_path), review_pin)
    fields = {'schema', 'repository', 'repository_id', 'source', 'source_tree',
              'graph_request_sha256', 'reader_sha256', 'requirements', 'hosted'}
    e.need(type(review) is dict and fields <= set(review) <= fields | {'derive_requirements', 'browser', 'release', 'project_target', 'project_transition_sha256', 'android_smoke', 'android_instrumentation'} and review['schema'] == REVIEW and
           type(review.get('derive_requirements', False)) is bool and
           type(review.get('project_target', '')) is str and
           (not ({'project_target', 'project_transition_sha256'} & set(review)) or review.get('derive_requirements') is True) and
           review['reader_sha256'] == q.file_hash(Path(__file__))[0] and
           type(review['graph_request_sha256']) is str and q.HEX.fullmatch(review['graph_request_sha256']),
           'COMPOSITE_REVIEW_CHANGED')
    request, _ = session.request(root, _outside(root, graph_path), review['graph_request_sha256'])
    policy = request['graph_review']
    e.need(review['repository'] == policy['repository'] and
           type(review['repository_id']) is int and review['repository_id'] == policy['repository_id'] and
           review['source'] == request['target'] and review['source_tree'] == request['plan']['target_tree'],
           'COMPOSITE_SOURCE_OR_REPOSITORY_CHANGED')
    e.need('independent_store' in request or request['fresh'], 'COMPOSITE_FRESH_OR_COMPARISON_REQUIRED')
    # A gate may cover several obligations, but an identical execution cannot
    # be invented under different identifiers to count as two independent gates.
    local = {}
    identities = set()
    for gate in e._ordered(policy['gates']):
        gid = gate['id']; reviewed = request['reviews'][gid]
        identity = e.digest({'contract': {k:v for k,v in gate.items() if k != 'id'},
                             'review': {k:v for k,v in reviewed.items() if k != 'gate'}})
        e.need(identity not in identities, 'COMPOSITE_DUPLICATE_EXECUTION')
        identities.add(identity)
        scope = 'local-source' if gate['profile'] == 'deterministic-guest' else 'native'
        adapter = reviewed.get('abi', guest.vm.DEFAULT_ABI) if scope == 'local-source' else reviewed['adapter']
        local[(scope, gid)] = {'execution_profile': adapter, 'gate_review_sha256': policy['reviews'][gid],
                               'execution_identity_sha256': identity}
    cfg = review['hosted']
    if cfg is not None:
        e.need(type(cfg) is dict and set(cfg) == {'repo','ci24_repo','session','selection','selection_sha256'} and
               all(type(cfg[k]) is str for k in cfg) and all(Path(cfg[k]).is_absolute() for k in ('repo','ci24_repo','selection')) and
               q.HEX.fullmatch(cfg['selection_sha256']), 'COMPOSITE_HOSTED_BINDING')
    browser_row = None
    browser = review.get('browser')
    if browser is not None:
        from . import standalone_js_qualification as js
        e.need(type(browser) is dict and set(browser) == {'review','review_sha256','output','qualifier'} and
               all(type(v) is str for v in browser.values()) and q.HEX.fullmatch(browser['review_sha256']) and
               all(Path(browser[k]).is_absolute() for k in ('review','output','qualifier')), 'COMPOSITE_BROWSER_BINDING')
        _outside(root,browser['output'])
        _outside(root,browser['qualifier'])
        browser_row = js.review_model(q.load(_outside(root,browser['review']),browser['review_sha256']))
        e.need(browser_row['repository'] == review['repository'] and browser_row['post_commit'] == review['source'] and
               browser_row['post_tree'] == review['source_tree'] and browser_row['base_commit'] == request['base'] and
               browser_row['mode'] == 'dotcli-browser', 'COMPOSITE_BROWSER_SOURCE_OR_SCOPE_CHANGED')
    requirements = review['requirements']
    e.need(type(requirements) is list, 'COMPOSITE_REQUIREMENT_ROSTER')
    if review.get('derive_requirements'):
        transition = project_transition(root, request, review.get('project_target', ''))
        e.need(review.get('project_transition_sha256') == transition,
               'COMPOSITE_PROJECT_TRANSITION_REVIEW_REQUIRED' + (':'+transition if transition else ''))
        derived = derive(root, request, local, browser_row, review.get('project_target', ''))
        requirements = [*requirements, *derived]
        # Evidence selectors are not an obligation inventory. Read the prior
        # policy itself, then let the original hosted verifier revalidate it.
        cfg = review['hosted']
        if cfg is not None:
            e.need(type(cfg) is dict and {'repo','selection','selection_sha256'} <= set(cfg), 'COMPOSITE_HOSTED_BINDING')
            selection = q.load(_outside(root,cfg['selection']), cfg['selection_sha256'])
            e.need(selection['repository'] == review['repository'] and selection['repository_id'] == review['repository_id'] and
                   selection['target_sha'] == review['source'] and e.SHA.fullmatch(selection['base_sha']), 'COMPOSITE_HOSTED_BINDING')
            raw = hosted.s.blob(Path(cfg['repo']), selection['base_sha'], hosted.POLICY)
            e.need(raw is not None and q.digest(raw) == selection['policy_sha256'], 'COMPOSITE_HOSTED_POLICY_CHANGED')
            policy_doc = q.parse(raw)
            e.need(policy_doc['schema'] == hosted.POLICY_SCHEMA and policy_doc['repository'] == review['repository'] and
                   policy_doc['repository_id'] == review['repository_id'] and type(policy_doc['gate_events']) is dict,
                   'COMPOSITE_HOSTED_POLICY_CHANGED')
            refs = [{'scope':'hosted-source','gate':gid} for gid in sorted(policy_doc['gate_events'])]
            refs.append({'scope':'ci24','gate':'ci24'})
            requirements.append({'id':requirement_id('hosted',refs),'gates':refs})
        review = {**review, 'requirements':requirements}
    e.need(0 < len(requirements) <= 512, 'COMPOSITE_REQUIREMENT_ROSTER')
    required = set(); ids = set()
    for row in requirements:
        e.need(type(row) is dict and set(row) == {'id', 'gates'} and type(row['id']) is str and
               e.ID.fullmatch(row['id']) and row['id'] not in ids and type(row['gates']) is list and
               0 < len(row['gates']) <= 256, 'COMPOSITE_REQUIREMENT_ROSTER')
        ids.add(row['id']); keys = []
        for ref in row['gates']:
            e.need(type(ref) is dict and set(ref) == {'scope','gate'} and type(ref['scope']) is str and
                   ref['scope'] in LOCAL | EXTERNAL and type(ref['gate']) is str and e.ID.fullmatch(ref['gate']) and
                   (ref['scope'] != 'ci24' or ref['gate'] == 'ci24'), 'COMPOSITE_GATE_REFERENCE')
            keys.append((ref['scope'], ref['gate']))
        e.need(len(keys) == len(set(keys)), 'COMPOSITE_OVERLAPPING_REQUIREMENT')
        required.update(keys)
    e.need({key for key in required if key[0] in LOCAL} == set(local), 'COMPOSITE_LOCAL_ROSTER_MISMATCH')
    config = review['hosted']
    if config is not None:
        e.need(type(config) is dict and set(config) == {'repo','ci24_repo','session','selection','selection_sha256'} and
               all(type(config[k]) is str for k in config) and Path(config['repo']).is_absolute() and
               Path(config['ci24_repo']).is_absolute() and
               Path(config['selection']).is_absolute() and q.HEX.fullmatch(config['selection_sha256']) and
               ('ci24','ci24') in required,
               'COMPOSITE_HOSTED_BINDING')
        # The exact selection is verified again by the original hosted reader.
        q.load(_outside(root, config['selection']), config['selection_sha256'])
    if browser_row is not None:
        e.need(('browser','javascript-tests') in required, 'COMPOSITE_BROWSER_BINDING')
    release = review.get('release')
    if release is not None:
        from . import actions_release
        e.need(type(release) is dict and set(release) == {'policy','policy_sha256','run_id','artifact_id','member'} and
               type(release['policy']) is str and Path(release['policy']).is_absolute() and
               type(release['policy_sha256']) is str and q.HEX.fullmatch(release['policy_sha256']) and
               type(release['member']) is str and all(type(release[k]) is int and release[k] > 0 for k in ('run_id','artifact_id')) and
               bool({('signing','android-package'),('release','android-package')} & required), 'COMPOSITE_RELEASE_BINDING')
        release_policy = actions_release.release_policy(root,str(_outside(root,release['policy'])))
        e.need(release_policy['_policy_sha256'] == release['policy_sha256'] and
               release_policy['repository'] == review['repository'] and release_policy['source_sha'] == review['source'],
               'COMPOSITE_RELEASE_POLICY_OR_SOURCE_CHANGED')
    if review.get('android_smoke') is not None:
        scope, _, _, _ = _android_smoke_inputs(root, review)
        e.need((scope, 'mmrl-r37-debug-smoke') in required, 'COMPOSITE_ANDROID_SMOKE_BINDING')
    if review.get('android_instrumentation') is not None:
        from . import qualification_android_receipt as android_receipt
        cfg, _, _, _ = android_receipt.inputs(root, review)
        e.need((cfg['scope'], android_receipt.GATE) in required, 'COMPOSITE_ANDROID_RECEIPT_BINDING')
    return review, request, local, required


def _android_smoke_inputs(root, review):
    from . import actions_r37_mmrl_device as android
    cfg = review['android_smoke']
    fields = {'scope', 'plan', 'plan_sha256', 'report', 'report_sha256',
              'instrumentation', 'instrumentation_sha256'}
    e.need(type(cfg) is dict and set(cfg) == fields and all(type(v) is str for v in cfg.values()) and
           cfg['scope'] in ('device', 'emulator') and review['repository'] == android.REPO,
           'COMPOSITE_ANDROID_SMOKE_BINDING')
    items = []
    for name in ('plan', 'report', 'instrumentation'):
        e.need(Path(cfg[name]).is_absolute() and q.HEX.fullmatch(cfg[name+'_sha256']),
               'COMPOSITE_ANDROID_SMOKE_BINDING')
        items.append(q.load(_outside(root, cfg[name]), cfg[name+'_sha256']))
    plan, report, instrumentation = items
    e.need(all(type(item) is dict for item in items), 'COMPOSITE_ANDROID_SMOKE_BINDING')
    android._check_keys(plan)
    e.need(plan['source_sha'] == review['source'], 'COMPOSITE_ANDROID_SMOKE_SOURCE_CHANGED')
    return cfg['scope'], plan, report, instrumentation


def _local_rows(report, request, local):
    guest.check_seal(report)
    comparison = 'independent_store' in request
    e.need(report['schema'] == (session.graph.COMPARISON if comparison else session.graph.GRAPH_RESULT),
           'COMPOSITE_GRAPH_SCHEMA')
    optimized = report['optimized'] if comparison else report
    baseline = report['independent'] if comparison else None
    for side in (optimized, baseline) if comparison else (optimized,):
        guest.check_seal(side)
        e.need(side['source'] == request['target'] and side['source_tree'] == request['plan']['target_tree'] and
               side['plan_sha256'] == request['plan']['plan_sha256'] and side['graph_review_sha256'] == request['graph_pin'],
               'COMPOSITE_GRAPH_BINDING_CHANGED')
        e.need(len(side['gates']) == len(local) and {r['id'] for r in side['gates']} == {key[1] for key in local},
               'COMPOSITE_GRAPH_ROSTER_CHANGED')
    outcomes = {row['id']:row for row in optimized['gates']}
    observed = {row['id']:row for row in report['comparison']} if comparison else {}
    if comparison:
        e.need(len(report['comparison']) == len(local) and set(observed) == set(outcomes), 'COMPOSITE_COMPARISON_ROSTER')
    rows = {}; completed = set()
    contracts = {gate['id']: gate for gate in request['graph_review']['gates']}
    for key, identity in local.items():
        gid = key[1]; row = outcomes[gid]; state = row['result']['state']; proof = row['direct_evidence']
        if comparison:
            observation = observed[gid]
            agreed = observation['state'] in ('MATCH','NATIVE_EQUIVALENCE_UNPROVEN') and observation['independent_state'] == 'EXECUTED_PASS'
        else:
            agreed = state == 'EXECUTED_PASS'
        blocked = [dep for dep in contracts[gid]['requires'] if dep not in completed]
        passed = bool(not blocked and row['qualification_credit'] and proof and agreed and
                      (state == 'EXECUTED_PASS' or (state == 'RETAINED_PASS' and comparison and
                       observation['state'] == 'MATCH' and observation['closed_dependency_closure'])))
        if passed:
            completed.add(gid)
        rows[key] = {'scope':key[0], 'gate':gid, **identity, 'satisfied':passed, 'blocked_by':blocked,
                     'state': ('REUSED_VERIFIED' if state == 'RETAINED_PASS' else 'FRESH_VERIFIED') if passed else 'FRESH_REQUIRED',
                     'execution_state':state, 'evidence':proof}
    return rows


def execute(root, review_path, review_pin, graph_path, session_id, *, client=None):
    """Execute/reverify original evidence, then count each reviewed gate once."""
    root = Path(root).resolve(strict=True)
    review, request, local, required = _review(root, review_path, review_pin, graph_path)
    report = session.execute(root, graph_path, review['graph_request_sha256'], session_id)
    rows = _local_rows(report, request, local)
    hosted_report = None
    browser_report = None
    release_report = None
    android_smoke_report = None
    android_instrumentation_report = None
    for scope, gid in sorted(required - set(local)):
        rows[(scope,gid)] = {'scope':scope,'gate':gid,'satisfied':False,'state':'PENDING_EXTERNAL'}
    if review['hosted'] is not None:
        cfg = review['hosted']
        selection = q.load(_outside(root,cfg['selection']), cfg['selection_sha256'])
        provider = client if client is not None else hosted.merge_api._client('auto')
        hosted_report = hosted.compose(Path(cfg['repo']).resolve(strict=True), Path(cfg['ci24_repo']).resolve(strict=True),
                                       provider, cfg['session'], selection)
        e.need(hosted_report['repository'] == review['repository'] and hosted_report['repository_id'] == review['repository_id'] and
               hosted_report['target_sha'] == review['source'] and hosted_report['source_tree'] == review['source_tree'],
               'COMPOSITE_HOSTED_SOURCE_CHANGED')
        expected = {gid for scope,gid in required if scope == 'hosted-source'}
        decisions = hosted_report['source_obligations']['gates']
        e.need(len(decisions) == len(expected) and {row['gate'] for row in decisions} == expected,
               'COMPOSITE_HOSTED_ROSTER_CHANGED')
        for row in decisions:
            rows[('hosted-source',row['gate'])].update(satisfied=row['satisfied'], state=row['decision'])
        rows[('ci24','ci24')].update(satisfied=hosted_report['ci24']['satisfied'],state=hosted_report['ci24']['decision'])
        # Hosted verification can be lengthy. Recheck the exact local session,
        # including material, revocation and runtime, before composing credit.
        e.need(session.execute(root,graph_path,review['graph_request_sha256'],session_id) == report,
               'COMPOSITE_LOCAL_EVIDENCE_CHANGED')
    if review.get('browser') is not None:
        from . import standalone_js_qualification as js
        cfg = review['browser']
        row = q.load(_outside(root,cfg['review']),cfg['review_sha256'])
        browser_report = js.verify(root, _outside(root,cfg['output']),row,cfg['review_sha256'],_outside(root,cfg['qualifier']))
        e.need(browser_report['status'] == 'COMPLETE_JS_EVIDENCE' and
               browser_report['review_sha256'] == cfg['review_sha256'], 'COMPOSITE_BROWSER_EVIDENCE_INCOMPLETE')
        rows[('browser','javascript-tests')].update(satisfied=True,state='BROWSER_VERIFIED',evidence=browser_report)
        e.need(session.execute(root,graph_path,review['graph_request_sha256'],session_id) == report,
               'COMPOSITE_LOCAL_EVIDENCE_CHANGED')
    if review.get('release') is not None:
        from . import actions_release
        cfg = review['release']
        provider = client if client is not None else hosted.merge_api._client('auto')
        identity = {'repository':review['repository'],'repository_id':review['repository_id']}
        def verify_identity():
            e.need(hosted.s.repository_matches(provider._get('/repos/'+review['repository']),identity) and
                   hosted.s.commit_identity(provider,identity,review['source'])[0] == review['source_tree'],
                   'COMPOSITE_RELEASE_SOURCE_CHANGED')
        verify_identity()
        policy = actions_release.release_policy(root,str(_outside(root,cfg['policy'])))
        e.need(policy['_policy_sha256'] == cfg['policy_sha256'], 'COMPOSITE_RELEASE_POLICY_OR_SOURCE_CHANGED')
        # Use the already pinned, parsed policy in the original verifier.
        release_report = actions_release._verify_release(provider,review['repository'],root,
            run_id=cfg['run_id'],artifact_id=cfg['artifact_id'],policy=policy,member=cfg['member'])
        e.need(release_report['qualified_release'] is True and release_report['repository'] == review['repository'] and
               release_report['source_sha'] == review['source'] and release_report['policy_sha256'] == cfg['policy_sha256'] and
               release_report['run_id'] == cfg['run_id'] and release_report['artifact_id'] == cfg['artifact_id'],
               'COMPOSITE_RELEASE_EVIDENCE_INCOMPLETE')
        verify_identity()
        for key in {('signing','android-package'),('release','android-package')} & required:
            rows[key].update(satisfied=True,state='RELEASE_PACKAGE_VERIFIED',evidence=release_report)
        e.need(session.execute(root,graph_path,review['graph_request_sha256'],session_id) == report,
               'COMPOSITE_LOCAL_EVIDENCE_CHANGED')
    if review.get('android_smoke') is not None:
        from . import actions_r37_mmrl_device as android
        scope, plan, observed, instrumentation = _android_smoke_inputs(root, review)
        provider = client if client is not None else hosted.merge_api._client('auto')
        identity = {'repository': review['repository'], 'repository_id': review['repository_id']}
        def verify_identity():
            e.need(hosted.s.repository_matches(provider._get('/repos/'+review['repository']), identity) and
                   hosted.s.commit_identity(provider, identity, review['source'])[0] == review['source_tree'],
                   'COMPOSITE_ANDROID_SMOKE_SOURCE_CHANGED')
        verify_identity()
        android_smoke_report = android.verify_reviewed_smoke(provider, root, plan, observed, instrumentation, scope=scope)
        verify_identity()
        rows[(scope, 'mmrl-r37-debug-smoke')].update(satisfied=True, state='REVIEWED_DEBUG_SMOKE',
                                                    evidence=android_smoke_report)
        e.need(session.execute(root,graph_path,review['graph_request_sha256'],session_id) == report,
               'COMPOSITE_LOCAL_EVIDENCE_CHANGED')
    if review.get('android_instrumentation') is not None:
        from . import qualification_android_receipt as android_receipt
        provider = client if client is not None else hosted.merge_api._client('auto')
        identity = {'repository':review['repository'],'repository_id':review['repository_id']}
        def verify_identity():
            e.need(hosted.s.repository_matches(provider._get('/repos/'+review['repository']),identity) and
                   hosted.s.commit_identity(provider,identity,review['source'])[0] == review['source_tree'],
                   'COMPOSITE_ANDROID_RECEIPT_SOURCE_CHANGED')
        verify_identity()
        android_instrumentation_report = android_receipt.verify(root,review,provider)
        verify_identity()
        rows[(android_instrumentation_report['scope'],android_receipt.GATE)].update(
            satisfied=True,state='REVIEWED_SOURCE_BOUND_INSTRUMENTATION',evidence=android_instrumentation_report)
        e.need(session.execute(root,graph_path,review['graph_request_sha256'],session_id) == report,
               'COMPOSITE_LOCAL_EVIDENCE_CHANGED')
    e.need(_review(root, review_path, review_pin, graph_path) == (review,request,local,required), 'COMPOSITE_REVIEW_CHANGED')
    obligations = [{'id':row['id'],'gates':row['gates'],
                    'satisfied':all(rows[(ref['scope'],ref['gate'])]['satisfied'] for ref in row['gates'])}
                   for row in sorted(review['requirements'],key=lambda row:row['id'])]
    complete = all(row['satisfied'] for row in obligations)
    return guest.seal({'schema':SCHEMA,'repository':review['repository'],'repository_id':review['repository_id'],
                       'source':review['source'],'source_tree':review['source_tree'],'review_sha256':review_pin,
                       'graph_request_sha256':review['graph_request_sha256'],'session_id':session_id,
                       'gates':[rows[key] for key in sorted(rows)],'requirements':obligations,
                       'status':'REVIEWED_COVERAGE_COMPLETE' if complete else 'QUALIFICATION_INCOMPLETE',
                       'reviewed_coverage_complete':complete,'local_report':report,'hosted_report':hosted_report,
                       **({'browser_report':browser_report} if review.get('browser') is not None else {}),
                       **({'release_report':release_report} if review.get('release') is not None else {}),
                       **({'android_smoke_report':android_smoke_report} if review.get('android_smoke') is not None else {}),
                       **({'android_instrumentation_report':android_instrumentation_report} if review.get('android_instrumentation') is not None else {}),
                       'skip_authorized':False,'dispatch_authorized':False,'merge_authorized':False,'release_authorized':False})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('repo','review','graph-request'):
        parser.add_argument('--'+key, type=Path, required=True)
    for key in ('review-sha256','session-id'):
        parser.add_argument('--'+key, required=True)
    args = parser.parse_args(argv)
    try:
        result = execute(args.repo,args.review,args.review_sha256,args.graph_request,args.session_id)
        print(q.canonical(result).decode(),end='')
        return 0 if result['reviewed_coverage_complete'] else 3
    except guest.ERRORS + hosted.s.ERRORS as exc:
        reason = str(exc) if isinstance(exc, (e.InputRefusal,q.Refusal)) else type(exc).__name__
        print('COMPOSITE_ADMISSION_REFUSED:'+reason,file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
