"""Adopt a *current* repository after loss of a historical recovery journal.

This is not restoration. The separate journal never satisfies the historical
backup, deletion, credential or merge gates. It authorizes only explicitly
reviewed Actions activation and scoped PR CI observation/retriggering.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse

import yaml

from . import credentials, engine as rr, external_dependencies, qualification as ci

SCHEMA = 'devtool.recovery.adoption.v1'
REVIEW = 'devtool.recovery.adoption-review.v1'
DEFAULT_ROOT = Path.home() / '.local/share/devtool/recovery-adoption'
SHA = re.compile(r'[0-9a-f]{40}\Z')
DIGEST = re.compile(r'[0-9a-f]{64}\Z')
WORKFLOW = re.compile(r'\.github/workflows/[^/\\]+\.ya?ml\Z')
SECRET = re.compile(r"\bsecrets\s*(?:\.\s*([A-Za-z_][A-Za-z0-9_]*)|\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\])", re.I)
SECRET_CONTEXT = re.compile(r'\bsecrets\b', re.I)


def _digest(value):
    return hashlib.sha256(rr.json_bytes(value)).hexdigest()


def _shape(value, fields, label):
    rr.require(isinstance(value, dict) and set(value) == set(fields.split()),
               'invalid adoption ' + label)


def _repository(repo, repository_id):
    rr.require(isinstance(repo, str) and rr.REPO_RE.fullmatch(repo) and
               all(x not in ('.', '..') for x in repo.split('/')) and
               type(repository_id) is int and repository_id > 0,
               'exact repository slug and positive repository ID required')
    info = rr.repo_info(repo)
    rr.require(isinstance(info, dict) and info.get('full_name') == repo and
               info.get('id') == repository_id and
               (info.get('permissions') or {}).get('admin') is True,
               'current repository identity or administrator permission differs')
    actor = rr.api('user').get('login')
    rr.require(isinstance(actor, str) and bool(actor), 'authenticated actor unavailable')
    rr.require(not external_dependencies.applies(repo),
               'repository requires dedicated federation recovery evidence; adoption unsupported')
    return info, actor


def _actions(repo):
    raw = rr.api(f'repos/{repo}/actions/permissions')
    rr.require(isinstance(raw, dict) and type(raw.get('enabled')) is bool and
               ('sha_pinning_required' not in raw or type(raw['sha_pinning_required']) is bool),
               'Actions permission observation incomplete')
    return {k: raw[k] for k in ('enabled', 'allowed_actions', 'sha_pinning_required') if k in raw}


def _configuration(repo, info):
    # Never persist provider variable values, webhook configuration or raw bodies.
    config = rr.capture_configuration(repo, info)
    protection = config['branch_protections'].get(info['default_branch'])
    rr.require(isinstance(protection, dict),
               'classic default-branch protection required for adoption; ruleset-only unsupported')
    checks = protection.get('required_status_checks') or {}
    rr.require(checks.get('strict') is True and bool(checks.get('contexts') or checks.get('checks')) and
               (protection.get('enforce_admins') or {}).get('enabled') is True,
               'strict required checks and administrator branch protection required')
    names = rr.safety.secret_requirements(config)
    high_risk = set(credentials.secret_candidates(config))
    for row in config['organization'].get('selected', []):
        kind = row.get('kind')
        if kind not in ('actions-secrets', 'dependabot-secrets', 'codespaces-secrets'):
            continue
        name = row.get('name')
        rr.require(isinstance(name, str) and credentials.SAFE_NAME.fullmatch(name),
                   'invalid selected organization secret inventory name')
        names.append(('organization-' + kind, '', name))
        if credentials.HIGH_RISK.search(name) and name.upper() not in ('GITHUB_TOKEN', 'GH_TOKEN'):
            high_risk.add(name)
    names = sorted(set(names))
    rr.require(all(credentials.SAFE_NAME.fullmatch(n) for _, _, n in names),
               'invalid secret inventory name')
    return {'configuration_sha256': _digest(config),
            'protection_sha256': _digest(rr._protection_identity(protection)),
            'secret_names': [list(x) for x in names],
            'high_risk_names': sorted(high_risk),
            'organization_bindings': config['organization']['status']}


def _pr(repo, repository_id, number, refs, *, allow_closed=False):
    pr = ci._current_pr(repo, number)
    identity = ci._identity(pr)
    rr.require(pr.get('merged_at') is None and
               pr.get('state') in (('open', 'closed') if allow_closed else ('open',)) and
               identity['head_repo_id'] == repository_id and
               (pr['base'].get('repo') or {}).get('id') == repository_id and
               refs.get('refs/heads/' + identity['head_ref']) == identity['head_sha'] and
               refs.get('refs/heads/' + identity['base_ref']) == identity['base_sha'],
               'adoption requires a same-repository, exact-ref unmerged pull request')
    return pr, identity


class _UniqueLoader(yaml.BaseLoader):
    """Reject duplicate YAML mapping keys rather than guessing workflow identity."""


def _mapping(loader, node):
    result = {}
    for key, value in node.value:
        k = loader.construct_object(key)
        rr.require(isinstance(k, str) and k not in result, 'ambiguous workflow YAML mapping')
        result[k] = loader.construct_object(value)
    return result


_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _blob(mirror, commit, path):
    rows = rr.run(['git', '--git-dir', mirror, 'ls-tree', commit, '--', path]).stdout.splitlines()
    rr.require(len(rows) == 1, 'workflow source absent at reviewed commit')
    meta, sep, name = rows[0].partition('\t')
    bits = meta.split()
    rr.require(sep and name == path and len(bits) == 3 and bits[0] in ('100644', '100755') and
               bits[1] == 'blob' and SHA.fullmatch(bits[2]), 'unsafe workflow source object')
    size = rr.run(['git', '--git-dir', mirror, 'cat-file', '-s', bits[2]]).stdout.strip()
    rr.require(size.isdigit() and int(size) <= rr.safety.FILE_LIMIT, 'workflow source too large')
    raw = rr.run(['git', '--git-dir', mirror, 'cat-file', 'blob', bits[2]]).stdout
    try:
        workflow = yaml.load(raw, Loader=_UniqueLoader)
    except yaml.YAMLError:
        raise rr.Refused('workflow YAML could not be reviewed') from None
    rr.require(isinstance(workflow, dict) and isinstance(workflow.get('name'), str),
               'explicit workflow name required')
    return bits[2], workflow


def _registry(repo):
    rows = rr.collect(f'repos/{repo}/actions/workflows', key='workflows', strict_count=True)
    rr.require(all(isinstance(w, dict) and type(w.get('id')) is int and w['id'] > 0 and
                   isinstance(w.get('name'), str) and isinstance(w.get('path'), str) and
                   WORKFLOW.fullmatch(w['path']) and isinstance(w.get('state'), str) for w in rows),
               'invalid current workflow registry')
    rr.require(len({w['id'] for w in rows}) == len(rows) and
               len({w['path'] for w in rows}) == len(rows), 'ambiguous workflow registry')
    return sorted([{k: w[k] for k in ('id', 'name', 'path', 'state')} for w in rows], key=lambda w: w['id'])


def _read_git_file(mirror, commit, path, limit):
    tree = rr.run(['git', '--git-dir', mirror, 'ls-tree', commit, '--', path]).stdout.splitlines()
    rr.require(len(tree) == 1, 'reviewed Git file absent')
    metadata, sep, name = tree[0].partition('\t')
    bits = metadata.split()
    rr.require(sep and name == path and len(bits) == 3 and bits[0] in ('100644', '100755') and
               bits[1] == 'blob' and SHA.fullmatch(bits[2]), 'reviewed Git file must be a regular blob')
    size = rr.run(['git', '--git-dir', mirror, 'cat-file', '-s', bits[2]]).stdout.strip()
    rr.require(size.isdigit() and int(size) <= limit, 'reviewed Git file exceeds size bound')
    result = subprocess.run(['git', '--git-dir', str(mirror), 'cat-file', 'blob', bits[2]],
                            capture_output=True, timeout=40, check=False)
    rr.require(result.returncode == 0 and len(result.stdout) == int(size), 'reviewed Git blob could not be read')
    return result.stdout


def _reopened_eligible(source, base_ref):
    """Conservative event selection: never close a PR on an unproved trigger.

    GitHub's default PR activity types include reopened.  Path-filter and
    nonliteral branch-glob selection require provider-specific review; this
    route can still observe CI without mutating the PR in those cases.
    """
    event = source['on']
    if isinstance(event, (str, list)):
        return True
    config = event.get('pull_request')
    if config is None or isinstance(config, str) and config in ('', 'null', 'Null', 'NULL', '~'):
        return True
    if not isinstance(config, dict) or set(config) - {'types', 'branches', 'branches-ignore'}:
        return False
    if 'types' in config and (not isinstance(config['types'], list) or 'reopened' not in config['types']):
        return False
    if 'branches' in config and 'branches-ignore' in config:
        return False
    for key in ('branches', 'branches-ignore'):
        if key not in config:
            continue
        rows = config[key]
        if not isinstance(rows, list) or not rows or not all(
                isinstance(row, str) and re.fullmatch(r'[A-Za-z0-9._/-]+', row) for row in rows):
            return False
        if (base_ref in rows) != (key == 'branches'):
            return False
    return True


def _static_job_policy(source):
    """Only a complete static job roster can justify conditional skips.

    Matrix/dynamic names and called workflows cannot be reconstructed from a
    shallow YAML review; those workflows retain the all-jobs-success rule.
    A skip is never a claim that the corresponding job executed successfully.
    """
    jobs = source.get('jobs')
    if not isinstance(jobs, dict) or not jobs:
        return None
    required, conditional = set(), set()
    for job_id, job in jobs.items():
        if not isinstance(job, dict) or 'uses' in job or 'strategy' in job:
            return None
        name = job.get('name', job_id)
        if (not isinstance(name, str) or not name.strip() or len(name) > 200 or
                '${{' in name or name in required or name in conditional):
            return None
        if 'if' in job:
            if not isinstance(job['if'], str) or not job['if'].strip():
                return None
            conditional.add(name)
        else:
            required.add(name)
    if not required:
        return None
    return {'required': sorted(required), 'conditional': sorted(conditional)}


def _unique_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            rr.require(key not in result, 'duplicate adoption JSON key')
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=unique)


def _workflow_mapping(repo, pr, mirror, registry):
    names, _, policy_sha, old_ids = ci._required_workflows({'repo': repo}, pr, ())
    # This route requires an existing committed policy; it cannot invent a CI roster.
    rr.require(policy_sha and set(names) == set(old_ids), 'committed exact required-CI policy required')
    policy_path = 'config/delivery-required-ci.json'
    # Bind the provider's policy bytes to the independently cloned Git object.
    policy_raw = _read_git_file(mirror, pr['base']['sha'], policy_path, 128 * 1024)
    rr.require(hashlib.sha256(policy_raw).hexdigest() == policy_sha,
               'required-CI policy API bytes differ from exact Git source')
    head_policy_raw = _read_git_file(mirror, pr['head']['sha'], policy_path, 128 * 1024)
    entries = []
    for name in names:
        candidates = [w for w in registry if w['name'] == name]
        rr.require(len(candidates) == 1 and candidates[0]['state'] == 'active',
                   'required workflow missing, inactive or ambiguous')
        wf = candidates[0]
        old = old_ids[name]
        rr.require(old == wf['id'] or not any(w['id'] == old for w in registry),
                   'old workflow ID belongs to another current registration')
        base_blob, base_source = _blob(mirror, pr['base']['sha'], wf['path'])
        head_blob, head_source = _blob(mirror, pr['head']['sha'], wf['path'])
        for source in (base_source, head_source):
            event = source.get('on')
            rr.require(source['name'] == name and
                       (event == 'pull_request' or isinstance(event, (dict, list)) and 'pull_request' in event),
                       'workflow name or pull_request trigger differs at reviewed source')
        for sha, blob in ((pr['base']['sha'], base_blob), (pr['head']['sha'], head_blob)):
            obj = rr.api(f'repos/{repo}/contents/{urllib.parse.quote(wf["path"], safe="/")}?ref={sha}')
            rr.require(obj.get('type') == 'file' and obj.get('path') == wf['path'] and obj.get('sha') == blob,
                       'workflow Git object and API source disagree')
        base_jobs, head_jobs = _static_job_policy(base_source), _static_job_policy(head_source)
        entries.append({'name': name, 'path': wf['path'], 'id': wf['id'],
                        'policy_workflow_id': old, 'base_source_blob': base_blob,
                        'head_source_blob': head_blob,
                        'retrigger_eligible': all(_reopened_eligible(source, pr['base']['ref'])
                                                  for source in (base_source, head_source)),
                        'job_policy': base_jobs if base_blob == head_blob and base_jobs == head_jobs else None})
    base_policy = _unique_json(policy_raw)
    migrated = {**base_policy, 'required_workflows': [{'name': w['name'], 'workflow_id': w['id']} for w in entries]}
    rr.require(_unique_json(head_policy_raw) in (base_policy, migrated),
               'PR head CI policy contains unreviewed changes; migration cannot replace them')
    return policy_sha, hashlib.sha256(head_policy_raw).hexdigest(), entries


def _source_review(mirror, repo, refs):
    audit = rr.safety.scan_dependencies(mirror, repo, refs, rr.run)
    rr.require(not audit['scan_gaps'], 'branch-tip dependency scan incomplete')
    names = set(audit['referenced_secret_names'])
    # Scan all reachable branch/tag tip workflow text, including bracket syntax.
    # Dynamic indexing and whole-context/inherited uses need explicit review.
    contexts = []
    cache = {}
    for ref, sha in sorted(refs.items()):
        rows = rr.run(['git', '--git-dir', mirror, 'ls-tree', '-r', '-z', sha, '--', '.github/workflows']).stdout
        for row in rows.split('\0'):
            if not row:
                continue
            meta, sep, path = row.partition('\t')
            bits = meta.split()
            rr.require(sep and len(bits) == 3 and bits[0] in ('100644', '100755') and bits[1] == 'blob',
                       'unsafe workflow tree entry')
            if not WORKFLOW.fullmatch(path):
                continue
            oid = bits[2]
            if oid not in cache:
                size = rr.run(['git', '--git-dir', mirror, 'cat-file', '-s', oid]).stdout.strip()
                rr.require(size.isdigit() and int(size) <= rr.safety.FILE_LIMIT and len(cache) < rr.safety.MAX_FILES,
                           'workflow dependency scan exceeds bound')
                raw = rr.run(['git', '--git-dir', mirror, 'cat-file', 'blob', oid]).stdout
                rr.require('\0' not in raw, 'non-text workflow source')
                found = {m[1] or m[2] for m in SECRET.finditer(raw)}
                dynamic = []
                for expr in re.finditer(r'\$\{\{(.*?)\}\}', raw, re.S):
                    if SECRET_CONTEXT.search(SECRET.sub('', expr[1])):
                        dynamic.append(raw.count('\n', 0, expr.start()) + 1)
                for index, line in enumerate(raw.splitlines(), 1):
                    if re.match(r"^\s*secrets\s*:\s*['\"]?inherit['\"]?\s*(?:#.*)?$", line):
                        dynamic.append(index)
                cache[oid] = (found, sorted(set(dynamic)))
            found, dynamic = cache[oid]
            names.update(found)
            if dynamic:
                contexts.append({'ref': ref, 'path': path, 'blob': oid, 'lines': dynamic})
            rr.require(len(contexts) <= rr.safety.MAX_FINDINGS, 'workflow dependency review exceeds bound')
    return {'source_names': sorted({n.upper() for n in names} - {'GITHUB_TOKEN', 'GH_TOKEN'}),
            'dynamic_contexts': contexts, 'scanned_text_blobs': audit['scanned_text_blobs'],
            'scope': 'static branch/tag-tip review; external/inbound and dynamic behavior not exhaustively discoverable'}


def _refs(repo):
    refs = rr.live_refs(repo)
    rr.require(isinstance(refs, dict) and 0 < len(refs) <= 1000 and
               all(isinstance(k, str) and k.startswith(('refs/heads/', 'refs/tags/')) and
                   isinstance(v, str) and SHA.fullmatch(v) for k, v in refs.items()),
               'current ref inventory missing or exceeds adoption bound')
    return refs


def _mirror(repo, refs, path):
    rr.run(['git', 'clone', '--mirror', rr.remote_url(repo), path], timeout=2400)
    rr.require(rr.refs_from_git(path) == refs, 'current refs changed during mirror capture')
    rr.run(['git', '--git-dir', path, 'fsck', '--full', '--no-reflogs'], timeout=1600)


def _observe(repo, repository_id, number, mirror, refs):
    info, actor = _repository(repo, repository_id)
    pr, identity = _pr(repo, repository_id, number, refs)
    rr.require(identity['base_ref'] == info['default_branch'], 'PR must target current default branch')
    registry = _registry(repo)
    policy_sha, head_policy_sha, workflows = _workflow_mapping(repo, pr, mirror, registry)
    result = {'repository': repo, 'repository_id': repository_id, 'actor': actor,
              'refs': refs, 'pr': identity, 'draft': pr.get('draft') is True,
              'configuration': _configuration(repo, info), 'actions': _actions(repo),
              'registry': registry, 'policy_sha256': policy_sha, 'head_policy_sha256': head_policy_sha, 'workflows': workflows,
              'source_review': _source_review(mirror, repo, refs)}
    rr.require(_refs(repo) == refs, 'current refs changed during observation')
    _repository(repo, repository_id)
    return result


def _template(binding):
    repo = binding['repository']
    return {'schema': REVIEW, 'binding': binding,
            'actions_policy': {'enabled': True, 'allowed_actions': None,
                               **({'sha_pinning_required': binding['actions']['sha_pinning_required']}
                                  if 'sha_pinning_required' in binding['actions'] else {})},
            'credential_policy': {'schema': 1, 'repository': repo, 'credentials': []},
            'reviewed_source_only': [], 'reviewed_noncredential': [],
            'external_dependencies_reviewed': False, 'dynamic_contexts_reviewed': False,
            'accept_local_only_risk': False}


def plan(repo, repository_id, number):
    _repository(repo, repository_id)
    rr.require(type(number) is int and number > 0, 'positive PR number required')
    refs = _refs(repo)
    with tempfile.TemporaryDirectory(prefix='devtool-adoption-plan-') as tmp:
        mirror = Path(tmp) / 'source.git'
        _mirror(repo, refs, mirror)
        return _template(_observe(repo, repository_id, number, mirror, refs))


def _validate_review(review, binding):
    _shape(review, 'schema binding actions_policy credential_policy reviewed_source_only reviewed_noncredential external_dependencies_reviewed dynamic_contexts_reviewed accept_local_only_risk', 'review')
    rr.require(review['schema'] == REVIEW and review['binding'] == binding,
               'reviewed current repository/source/permissions differ; create a fresh plan')
    rr.require(review['external_dependencies_reviewed'] is True and
               review['accept_local_only_risk'] is True and
               type(review['dynamic_contexts_reviewed']) is bool and
               (not binding['source_review']['dynamic_contexts'] or review['dynamic_contexts_reviewed'] is True),
               'explicit external/dynamic dependency review and same-filesystem backup risk approval required')
    desired = review['actions_policy']
    fields = {'enabled', 'allowed_actions'} | ({'sha_pinning_required'} if 'sha_pinning_required' in binding['actions'] else set())
    rr.require(isinstance(desired, dict) and set(desired) == fields and desired['enabled'] is True and
               desired['allowed_actions'] in ('all', 'local_only') and
               ('sha_pinning_required' not in fields or type(desired['sha_pinning_required']) is bool),
               'explicit supported Actions policy required; selected-action allowlists need separate recovery')
    current = binding['actions']
    rr.require(current.get('sha_pinning_required') is not True or desired.get('sha_pinning_required') is True,
               'review cannot weaken existing SHA-pinning policy')
    rr.require(current.get('allowed_actions') in (None, desired['allowed_actions']),
               'review cannot change a known existing action allowlist')
    rr.require(not current['enabled'] or current == desired,
               'already-enabled Actions policy must exactly match reviewed policy')
    policy = credentials._verify_policy(review['credential_policy'], binding['repository'])
    credential_names = {x['name'].upper() for x in policy['credentials']}
    rr.require(len(credential_names) == len(policy['credentials']), 'case-insensitive duplicate credential dependency')
    scope = binding['configuration']
    present = {row[2].upper() for row in scope['secret_names']}
    sources = {x.upper() for x in binding['source_review']['source_names']}
    high = {x.upper() for x in scope['high_risk_names']}
    def reviewed(key):
        rows = review[key]
        rr.require(isinstance(rows, list) and all(isinstance(x, str) and credentials.SAFE_NAME.fullmatch(x) for x in rows)
                   and len(rows) == len({x.upper() for x in rows}), 'invalid reviewed secret name list')
        return {x.upper() for x in rows}
    source_only = reviewed('reviewed_source_only')
    noncredential = reviewed('reviewed_noncredential')
    rr.require(source_only <= sources - present and noncredential <= (sources | present) - high and
               not any(credentials.HIGH_RISK.search(n) for n in noncredential) and
               not (source_only & noncredential or source_only & credential_names or noncredential & credential_names),
               'invalid classification: observed authorization credentials cannot be excluded')
    rr.require(high <= credential_names and sources <= credential_names | source_only | noncredential,
               'undeclared external credential or unreviewed source secret name')
    for item in policy['credentials']:
        if item['kind'] != 'fine_grained_pat':
            continue
        # An observed deployed secret is not a standalone PAT. GitHub cannot
        # prove the value stored under its name equals the token used to probe.
        # The native PAT verifier fails closed for declared deployed hosts.
        deployed = [(app, env) for app, env, name in scope['secret_names']
                    if name.upper() == item['name'].upper()]
        if deployed:
            rr.require(all(app == 'actions' and not env for app, env in deployed),
                       'deployed PAT in scoped secret inventory needs separate native value proof')
            rr.require(binding['repository'] in item.get('secret_hosts', []),
                       'deployed PAT must declare its observed repository secret host; standalone proof refused')
    return policy


def _read_review(path, sha):
    rr.require(isinstance(sha, str) and DIGEST.fullmatch(sha) and path.is_file() and
               not path.is_symlink() and path.stat().st_size <= 8 * 1024 * 1024, 'review file or SHA-256 invalid')
    raw = path.read_bytes()
    rr.require(hashlib.sha256(raw).hexdigest() == sha, 'review SHA-256 differs')
    return _unique_json(raw)


def _manifest(root):
    return {name: {'sha256': rr.sha256(root / name), 'bytes': (root / name).stat().st_size}
            for name in ('source.bundle', 'review.json')}


def _verify_pair(session, state):
    rr.require(state['schema'] == SCHEMA and state['session_id'] == session.name, 'adoption journal identity differs')
    for name in ('primary', 'secondary'):
        root = session / name
        rr.require(root.is_dir() and not root.is_symlink() and
                   set(p.name for p in root.iterdir()) == {'source.bundle', 'review.json'} and
                   all(p.is_file() and not p.is_symlink() for p in root.iterdir()), 'unsafe or incomplete adoption backup')
        rr.require(_manifest(root) == state['backup_manifest'], 'adoption backup SHA-256 or size differs')
    review = rr.read_json(session / 'primary/review.json')
    rr.require(_digest(review) == state['review_sha256'], 'adoption review anchor differs')
    binding = review['binding']
    rr.require(state['repo'] == binding['repository'] and state['created_new_id'] == binding['repository_id'],
               'adoption journal repository binding differs')
    return review


def _state(session):
    state = rr.read_json(session / 'state.json')
    rr.require(isinstance(state, dict) and state.get('schema') == SCHEMA and
               state.get('session_id') == session.name and state.get('stage') in ('prepared', 'activation-intent', 'actions-enabled'),
               'not an adoption session or invalid stage')
    return state


def _require_missing_historical_journal(repo, repository_id):
    """Prefer a recoverable canonical historical session over current adoption.

    Custom/externally retained journals are not discoverable by this bounded
    local check; the owner still explicitly selects the adoption route.
    Do not manufacture or modify an original recovery journal.
    """
    parent = rr.DEFAULT_ROOT / repo.lower().replace('/', '--')
    if not parent.exists() and not parent.is_symlink():
        return
    rr.require(parent.is_dir() and not parent.is_symlink(),
               'historical recovery root unsafe; inspect original recovery before adoption')
    for path in parent.iterdir():
        if path.name == '.lock' and path.is_file() and not path.is_symlink():
            continue
        rr.require(path.is_dir() and not path.is_symlink(),
                   'historical recovery material exists; review original session before adoption')
        try:
            historical = rr.load_state(path)
        except (rr.Refused, OSError, ValueError, KeyError, TypeError, AttributeError):
            raise rr.Refused('historical recovery material exists with unreadable journal; review original session before adoption') from None
        rr.require(historical['repo'].casefold() == repo.casefold(),
                   'historical recovery repository identity inconsistent')
        ids = (historical.get('original_repo_id'), historical.get('created_new_id'))
        rr.require(historical.get('stage') in ('done', 'done-with-action-required') and
                   all(type(value) is int and value > 0 and value != repository_id for value in ids),
                   'historical recovery session may still apply; use original recovery before adoption')


def prepare(repo, repository_id, number, review_path, review_sha, acknowledgement, *, root=DEFAULT_ROOT):
    _repository(repo, repository_id)
    rr.require(type(number) is int and number > 0, 'positive PR number required')
    rr.require(acknowledgement == f'{repo}@{repository_id}', 'adoption approval must match OWNER/REPO@ID')
    review = _read_review(review_path, review_sha)
    refs = _refs(repo)
    historical_root = rr.DEFAULT_ROOT.expanduser().resolve()
    candidate_root = root.expanduser().resolve()
    rr.require(candidate_root != historical_root and historical_root not in candidate_root.parents,
               'adoption journal root must be outside the historical recovery namespace')
    target_root = rr.safe_root(root)
    # A distinct namespace and schema can never be used for historical restore.
    session = target_root / (repo.lower().replace('/', '--') + f'-{repository_id}-pr{number}-' + review_sha[:16])
    with rr.locked(target_root):
        if session.exists():
            with rr.locked(session):
                state = _state(session)
                rr.require(state['input_review_sha256'] == review_sha, 'existing adoption session differs')
                _verify_pair(session, state)
                return session
        _require_missing_historical_journal(repo, repository_id)
        with tempfile.TemporaryDirectory(prefix='.prepare-', dir=target_root) as tmp:
            stage = Path(tmp) / 'session'
            stage.mkdir(mode=0o700)
            primary = stage / 'primary'
            primary.mkdir(mode=0o700)
            mirror = Path(tmp) / 'mirror.git'
            _mirror(repo, refs, mirror)
            binding = _observe(repo, repository_id, number, mirror, refs)
            policy = _validate_review(review, binding)
            external_inventory = external_dependencies.observe(policy, expected_target_id=repository_id, probe_token=False)
            rr.run(['git', '--git-dir', mirror, 'bundle', 'create', primary / 'source.bundle', '--branches', '--tags'], timeout=2400)
            rr.write_json(primary / 'review.json', review)
            shutil.copytree(primary, stage / 'secondary')
            manifest = _manifest(primary)
            for name in ('primary', 'secondary'):
                verified = Path(tmp) / (name + '.git')
                rr.run(['git', 'clone', '--mirror', stage / name / 'source.bundle', verified], timeout=2400)
                rr.require(rr.refs_from_git(verified) == refs, 'adoption Git bundle ref verification differs')
                rr.run(['git', '--git-dir', verified, 'fsck', '--full', '--no-reflogs'], timeout=1600)
                rr.require(_manifest(stage / name) == manifest, 'adoption backup copy differs')
            rr.require(_refs(repo) == refs, 'current refs changed during preparation')
            state = {'schema': SCHEMA, 'session_id': session.name, 'repo': repo,
                     'created_new_id': repository_id, 'stage': 'prepared', 'backup_manifest': manifest,
                     'review_sha256': _digest(review), 'input_review_sha256': review_sha,
                     'external_inventory': external_inventory,
                     'historical_restoration_verified': False, 'release_qualified': False,
                     'backup_scope': 'current Git heads/tags and reviewed metadata only; same filesystem; no historical/LFS/secret-value archive'}
            rr.save_state(stage, state)
            for directory in (stage / 'primary', stage / 'secondary', stage):
                for member in directory.iterdir():
                    if member.is_file():
                        with member.open('rb') as handle:
                            os.fsync(handle.fileno())
                fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            os.rename(stage, session)
            fd = os.open(target_root, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    return session


def _check_live(state, review, *, allow_closed=False):
    b = review['binding']
    info, actor = _repository(state['repo'], state['created_new_id'])
    rr.require(actor == b['actor'] and info['default_branch'] == b['pr']['base_ref'] and
               _refs(state['repo']) == b['refs'], 'current repository actor, default or refs drifted')
    pr, identity = _pr(state['repo'], state['created_new_id'], b['pr']['number'], b['refs'], allow_closed=allow_closed)
    rr.require(identity == b['pr'] and (pr.get('draft') is True) == b['draft'] and
               _configuration(state['repo'], info) == b['configuration'] and _registry(state['repo']) == b['registry'],
               'current PR, configuration, protection or workflow registry drifted')
    return pr


def _credential_diagnostic(item, result):
    """Preserve useful native refusal categories without exposing token data."""
    if result['status'] == 'verified':
        return None
    diagnostic = result.get('diagnostic')
    if isinstance(diagnostic, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,80}', diagnostic):
        return diagnostic
    if item['kind'] == 'fine_grained_pat':
        if not os.environ.get(item['token_env']):
            return 'MISSING_PAT_ENV'
        if not item.get('probe'):
            return 'PROTECTED_PAT_PROBE_REQUIRED'
        if item.get('secret_hosts') and result.get('reason') == (
                'PAT authorization proved, but stored Actions secret value cannot be read or equated to this token'):
            return 'DEPLOYED_PAT_VALUE_UNVERIFIED'
        return 'PAT_AUTHORIZATION_UNVERIFIED'
    if any(row.get('status') == 'missing-installation-access' for row in result.get('repositories', [])):
        return 'INSTALLATION_REPOSITORY_NOT_SELECTED'
    return 'APP_AUTHORIZATION_UNVERIFIED'


def _verify_credentials(state, policy):
    # Do not let the ordinary read connector impersonate the write credential.
    admin = credentials._admin_observation(state['repo'], state['created_new_id'])
    rows = []
    observed = external_dependencies.observe(policy, expected_target_id=state['created_new_id'],
                                             prior=state['external_inventory'], probe_token=False)
    rr.require(observed == state['external_inventory'], 'external credential inventory drifted; fresh review required')
    for item in policy['credentials']:
        result = (credentials._app_verify(item, state['repo'], apply=False) if item['kind'] == 'github_app'
                  else credentials._pat_verify(item, source='replacement', provision=False))
        diagnostic = _credential_diagnostic(item, result)
        rows.append({'name': item['name'], 'kind': item['kind'], 'status': result['status'],
                     **({'diagnostic': diagnostic} if diagnostic else {})})
    current = external_dependencies.observe(policy, expected_target_id=state['created_new_id'],
                                            prior=state['external_inventory'], probe_token=False)
    rr.require(current == state['external_inventory'], 'external credential inventory drifted during probe')
    return {'admin': admin, 'credentials': rows,
            'verified': all(r['status'] == 'verified' for r in rows),
            'secret_values_verified': False}


def _report(session, state, review, entries=None):
    b = review['binding']
    result = {'schema': SCHEMA, 'session': str(session), 'repository': state['repo'],
              'repository_id': state['created_new_id'], 'stage': state['stage'],
              'historical_restoration_verified': False, 'backup_scope': state['backup_scope'],
              'release_qualified': False, 'device_qualified': False,
              'credentials': state.get('credential_observation'), 'pr': b['pr'],
              'workflow_mapping': b['workflows'], 'policy_sha256': b['policy_sha256'],
              'head_policy_sha256': b['head_policy_sha256'],
              'committed_policy_migration_required': any(w['id'] != w['policy_workflow_id'] for w in b['workflows']),
              'proposed_ci_policy': {'schema_version': 1, 'repository': state['repo'],
                  'base_branch': b['pr']['base_ref'], 'event': 'pull_request', 'release_qualification': 'separate',
                  'required_workflows': [{'name': w['name'], 'workflow_id': w['id']} for w in b['workflows']]},
              'hosted_ci': entries, 'scoped_ci_verified': bool(entries) and all(e['verified_success'] for e in entries),
              'branch_protection_qualification': 'reviewed-configuration-only',
              'merge_authorized': False}
    rr.write_json(session / 'adoption-report.json', result)
    return result


def status(session):
    with rr.locked(session):
        state = _state(session)
        review = _verify_pair(session, state)
        # Status is a local observation, not a fresh provider/CI verdict.
        return {'schema': SCHEMA, 'session': str(session), 'repository': state['repo'],
                'repository_id': state['created_new_id'], 'stage': state['stage'],
                'backup_verified': True, 'review_sha256': state['review_sha256'],
                'pr': review['binding']['pr'], 'live_verified': False,
                'credentials': state.get('credential_observation'),
                'report_path': str(session / 'adoption-report.json') if (session / 'adoption-report.json').is_file() else None,
                'historical_restoration_verified': False, 'release_qualified': False}


def _repository_lock(repo, repository_id):
    rr.require(isinstance(repo, str) and rr.REPO_RE.fullmatch(repo) and
               all(part not in ('.', '..') for part in repo.split('/')) and
               type(repository_id) is int and repository_id > 0, 'invalid adoption lock identity')
    # Use the canonical namespace even when sessions use custom roots. Two
    # reviewed sessions must not race the same provider write on this host.
    root = rr.safe_root(DEFAULT_ROOT)
    lock_root = rr.safe_root(root / '.repository-locks')
    return rr.locked(rr.safe_root(lock_root / (repo.lower().replace('/', '--') + f'-{repository_id}')))


def _watch_progress(watch, stage, entries=None):
    """Keep stdout machine-readable; emit only fixed stage names and counts."""
    if not watch:
        return
    message = 'Recovery adoption: ' + stage
    if entries is not None:
        total = len(entries)
        passed = sum(e['verified_success'] for e in entries)
        failed = sum(e.get('terminal_nonpassing_verified', False) for e in entries)
        message += f' | {passed}/{total} verified, {failed} terminal nonpassing, {total-passed-failed} pending/unverified'
    print(message, file=sys.stderr, flush=True)


def continue_session(session, *, ack_actions=None, ack_retrigger=None, watch=False, timeout_seconds=1800):
    rr.require(60 <= timeout_seconds <= 7200, 'CI watch timeout must be 60–7200 seconds')
    _watch_progress(watch, 'verifying journal and backup pair')
    with rr.locked(session), ExitStack() as locks:
        state = _state(session)
        review = _verify_pair(session, state)
        locks.enter_context(_repository_lock(state['repo'], state['created_new_id']))
        b = review['binding']
        policy = _validate_review(review, b)
        repo = state['repo']
        rr.require(ack_actions is None or ack_actions == f'{repo}@{state["created_new_id"]}', 'Actions approval must match OWNER/REPO@ID')
        rr.require(ack_retrigger is None or ack_retrigger == f'{repo}#{b["pr"]["number"]}', 'PR approval must match OWNER/REPO#NUMBER')
        _watch_progress(watch, 'checking live repository and reviewed source')
        pr = _check_live(state, review, allow_closed=bool(state.get('pr_ci_retriggers')))
        record = state.get('pr_ci_retriggers', {}).get(str(pr['number']))
        if ack_retrigger and not (record and (pr['state'] == 'closed' or record.get('phase') in ('closed', 'reopened'))):
            # Check before either Actions activation or PR mutation. Existing
            # interrupted close/reopen operations still recover on their exact
            # recorded identity, even if their original review predates HF01.
            rr.require(all(w.get('retrigger_eligible') is True for w in b['workflows']),
                       'PR retrigger not proved for every workflow; review reopened event/filters or observe only')
        observed = _actions(repo)
        desired = review['actions_policy']
        if state['stage'] == 'prepared':
            rr.require(observed == b['actions'], 'Actions policy changed outside adoption')
        elif state['stage'] == 'activation-intent':
            rr.require(observed in (b['actions'], desired), 'uncertain Actions activation or policy drift')
        else:
            rr.require(observed == desired, 'Actions policy changed after activation')
        _watch_progress(watch, 'verifying credentials and administrator identity')
        proof = _verify_credentials(state, policy)
        rr.require(proof['admin']['login'] == b['actor'], 'credential actor differs from adoption review')
        state['credential_observation'] = proof
        rr.save_state(session, state)
        rr.require(proof['verified'], 'external credential authorization unverified; inspect adoption status and credential prerequisites')
        if observed != desired:
            if ack_actions is None:
                rr.require(ack_retrigger is None, 'PR retrigger requires Actions activation first')
                return _report(session, state, review)
            _require_missing_historical_journal(repo, state['created_new_id'])
            _check_live(state, review, allow_closed=False)
            rr.require(_actions(repo) == observed, 'Actions policy drift before activation')
            # Persist intent before any remote write; lost response is reconciled by readback.
            state['stage'] = 'activation-intent'
            rr.save_state(session, state)
            _watch_progress(watch, 'activating reviewed Actions policy')
            rr.api(f'repos/{repo}/actions/permissions', method='PUT', payload=desired)
        rr.require(_actions(repo) == desired, 'Actions activation readback differs')
        _watch_progress(watch, 'Actions policy verified')
        state['stage'] = 'actions-enabled'
        rr.save_state(session, state)
        pr = _check_live(state, review, allow_closed=bool(state.get('pr_ci_retriggers')))
        expected = b['workflows']
        record = state.get('pr_ci_retriggers', {}).get(str(pr['number']))
        if ack_retrigger:
            if not record:
                _require_missing_historical_journal(repo, state['created_new_id'])
                entries = ci._evaluate(state, pr, expected, require_exact_base=True)
                rr.require(not all(e['verified_success'] for e in entries), 'required CI already passed; no retrigger needed')
            _watch_progress(watch, 'reconciling approved PR retrigger')
            record = ci._retrigger(session, state, pr, expected, ack_retrigger)
        elif record and record['phase'] != 'reopened':
            raise rr.Refused('interrupted PR retrigger requires exact renewed acknowledgement')
        deadline = time.monotonic() + timeout_seconds
        while True:
            _watch_progress(watch, 'observing exact PR workflow attempts')
            pr = _check_live(state, review)
            rr.require(_actions(repo) == desired, 'Actions policy drift during CI observation')
            entries = ci._evaluate(state, pr, expected, not_before=record['started_at'] if record else None,
                                   require_exact_base=True,
                                   progress=(lambda index, total: _watch_progress(True, f'checking workflow {index}/{total}')) if watch else None)
            _check_live(state, review)
            rr.require(_actions(repo) == desired, 'Actions policy drift during CI observation')
            result = _report(session, state, review, entries)
            _watch_progress(watch, 'CI observation', entries)
            if result['scoped_ci_verified'] or not watch:
                return result
            if any(e.get('terminal_nonpassing_verified') for e in entries):
                _watch_progress(watch, 'required CI did not qualify; stopping without replay')
                return result
            if time.monotonic() >= deadline:
                _watch_progress(watch, 'CI watch deadline reached')
                return result
            time.sleep(min(15, max(0, deadline-time.monotonic())))


def run_native(args):
    mode = args.mode
    if mode in ('plan', 'prepare'):
        rr.require(args.repo and args.repository_id and args.pr and not args.session and
                   not (args.ack_enable_actions or args.ack_retrigger or args.watch),
                   'plan/prepare require explicit repository, repository ID and PR; no remote approval')
        if mode == 'plan':
            rr.require(not (args.review or args.review_sha256 or args.ack_adopt or args.adoption_root), 'plan does not accept approval or a journal destination')
            result = plan(args.repo, args.repository_id, args.pr)
        else:
            rr.require(args.review and args.review_sha256 and args.ack_adopt, 'prepare requires reviewed file, SHA-256 and approval')
            session = prepare(args.repo, args.repository_id, args.pr, Path(args.review), args.review_sha256,
                              args.ack_adopt, root=Path(args.adoption_root).expanduser() if args.adoption_root else DEFAULT_ROOT)
            result = status(session)
    else:
        rr.require(args.session and not any((args.repo, args.repository_id, args.pr, args.review,
                                           args.review_sha256, args.ack_adopt, args.adoption_root)),
                   'status/continue require only an existing adoption session and appropriate approval flags')
        session = Path(args.session).expanduser().absolute()
        if mode == 'status':
            rr.require(not (args.ack_enable_actions or args.ack_retrigger or args.watch), 'status is local/read-only')
            result = status(session)
        else:
            result = continue_session(session, ack_actions=args.ack_enable_actions, ack_retrigger=args.ack_retrigger,
                                      watch=args.watch, timeout_seconds=args.timeout_seconds)
    print(json.dumps(result, sort_keys=True))
    return 1 if mode == 'continue' and args.watch and not result.get('scoped_ci_verified') else 0
