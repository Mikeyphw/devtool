"""Native GA-05 fork review and preparation. No independent delivery engine.

An enrolled fork relationship is read evidence, not a write grant. All remote
writes continue through the existing native delivery journal and scoped App
transport; this module only supplies an exact, rechecked source binding.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import quote

from . import native_runtime_preflight as git
from . import github_installations as installations
from . import github_relationships as relationships
from . import github_app as app
from .native_repository import identity, candidate_worktree
from .delivery_session import DeliverySessionError
from .native_source_identity import git_bytes
from .launcher_v4_package import canonical, pinned_read, strict_json

SCHEMA = 'devtool.ga05.fork-review.v1'
RESOLUTION_SCHEMA = 'devtool.ga05.fork-review.v2'
_SHA = re.compile(r'[0-9a-f]{40}\Z')
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')
_MAX_PATHS = 8192


class ForkRefused(DeliverySessionError):
    """Fixed, nonsecret refusal codes. Never append provider bodies or Git output."""


def require(ok, reason):
    if not ok:
        raise ForkRefused('GA05_' + reason)


def _digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _sha(value):
    require(isinstance(value, str) and _SHA.fullmatch(value), 'EXACT_COMMIT_OR_TREE_REQUIRED')
    return value


def _positive(value):
    require(type(value) is int and value > 0, 'NUMERIC_ID_REQUIRED')
    return value


def _branch(value):
    value = installations._branch(value)
    require(all(part and not part.startswith('.') and not part.endswith('.lock')
                for part in value.split('/')) and not value.endswith('.') and value != '@',
            'BRANCH_UNSAFE')
    return value


def _snapshot(row):
    fields = {'repository', 'repository_id', 'owner_id', 'installation_id', 'app_id',
              'role', 'branch', 'commit', 'tree', 'protected', 'default_branch'}
    require(isinstance(row, dict) and set(row) == fields, 'BRANCH_BINDING_INVALID')
    app._repository(row['repository'])
    _positive(row['repository_id']); _positive(row['owner_id'])
    require(row['role'] in ('base', 'head', 'public'), 'ROLE_INVALID')
    if row['role'] == 'public':
        require(row['installation_id'] is None and row['app_id'] is None, 'PUBLIC_ROLE_ELEVATED')
    else:
        _positive(row['installation_id']); _positive(row['app_id'])
    _branch(row['branch']); _branch(row['default_branch'])
    _sha(row['commit']); _sha(row['tree'])
    require(type(row['protected']) is bool, 'PROTECTION_UNVERIFIED')
    return dict(row)


def normalize(review):
    keys = {'schema', 'mode', 'registry_path', 'registry_sha256', 'fork', 'upstream', 'feature'}
    require(isinstance(review, dict) and review.get('schema') in (SCHEMA, RESOLUTION_SCHEMA),
            'REVIEW_SCHEMA_INVALID')
    if review['schema'] == RESOLUTION_SCHEMA:
        keys.add('resolution_paths')
    require(set(review) == keys, 'REVIEW_SCHEMA_INVALID')
    require(review['mode'] in ('sync', 'contribute'), 'MODE_INVALID')
    path = review['registry_path']
    require(isinstance(path, str) and 0 < len(path) <= 4096 and Path(path).is_absolute()
            and all(c.isprintable() for c in path), 'POLICY_PATH_INVALID')
    require(isinstance(review['registry_sha256'], str) and _DIGEST.fullmatch(review['registry_sha256']),
            'POLICY_DIGEST_INVALID')
    fork = _snapshot(review['fork']); upstream = _snapshot(review['upstream'])
    require(fork['repository_id'] != upstream['repository_id'] and
            fork['repository'].casefold() != upstream['repository'].casefold(), 'FORK_PARENT_AMBIGUOUS')
    if review['mode'] == 'sync':
        require(fork['role'] == 'base', 'FORK_BASE_APP_REQUIRED')
    else:
        require(fork['role'] == 'head' and upstream['role'] == 'base',
                'CONTRIBUTION_REQUIRES_DISTINCT_HEAD_AND_BASE_APP_ROLES')
    feature = review['feature']
    require(isinstance(feature, dict) and set(feature) == {'branch', 'commit', 'tree'}, 'FEATURE_BINDING_INVALID')
    _branch(feature['branch']); _sha(feature['commit']); _sha(feature['tree'])
    require(feature['branch'] not in ('main', 'master', fork['branch'], upstream['branch'],
                                     fork['default_branch'], upstream['default_branch']), 'PROTECTED_TARGET_NOT_FEATURE')
    if review['schema'] == RESOLUTION_SCHEMA:
        paths = review['resolution_paths']
        require(review['mode'] == 'sync' and isinstance(paths, list) and 0 < len(paths) <= _MAX_PATHS
                and all(isinstance(p, str) and 0 < len(p) <= 4096 and all(c.isprintable() for c in p)
                        and all(part not in ('', '.', '..') for part in p.split('/')) for p in paths)
                and paths == sorted(set(paths)), 'RESOLUTION_PATHS_INVALID')
    return {**review, 'fork': fork, 'upstream': upstream, 'feature': dict(feature)}


def _credential_match(access, row):
    """Do not accept a newly issued credential for a recreated repo/installation."""
    require(access.repository.casefold() == row['repository'].casefold() and
            access.repository_id == row['repository_id'] and access.installation_id == row['installation_id']
            and access.app_id == row['app_id'], 'APP_CREDENTIAL_IDENTITY_DRIFT')


def verify_client(client, row):
    """M4 is still the credential issuer. Only its scoped receipt is accepted."""
    require(callable(getattr(client, 'app_receipt', None)), 'SCOPED_APP_CLIENT_REQUIRED')
    access = client.app_receipt()
    require(access.get('mode') == 'app' and
            str(access.get('repository', '')).casefold() == row['repository'].casefold() and
            all(access.get(k) == row[k] for k in ('repository_id', 'installation_id', 'app_id')),
            'APP_CLIENT_IDENTITY_DRIFT')


def target_policy(client, review):
    """The reviewed protected target, never candidate policy bytes, owns CI."""
    from .delivery_ci_policy import load_upstream_policy
    base = target(normalize(review))
    def check_identity():
        row = client._get('/repos/' + base['repository'])
        require(isinstance(row, dict) and type(row.get('id')) is int
                and row['id'] == base['repository_id']
                and str(row.get('full_name','')).casefold() == base['repository'].casefold()
                and type((row.get('owner') or {}).get('id')) is int
                and row['owner']['id'] == base['owner_id'], 'CI_TARGET_REPOSITORY_DRIFT')
    check_identity()
    policy, source = load_upstream_policy(client, expected_repository=base['repository'],
                    expected_base=base['branch'], expected_base_sha=base['commit'])
    check_identity()
    return policy, source


def verify_pr_identity(review, row):
    r = normalize(review)
    require(isinstance(row, dict) and
            type(((row.get('head') or {}).get('repo') or {}).get('id')) is int and
            type(((row.get('base') or {}).get('repo') or {}).get('id')) is int and
            ((row.get('head') or {}).get('repo') or {}).get('id') == r['fork']['repository_id'] and
            ((row.get('base') or {}).get('repo') or {}).get('id') == target(r)['repository_id'],
            'PR_NUMERIC_REPOSITORY_IDENTITY_DIFFERS')


def _live_branch(registry, repository, branch):
    node = registry.node(repository)
    ref = _branch(branch)
    if node.role == 'public':
        http = installations.AnonymousGitHubMetadata()
        observed = installations.observe_public_upstream(node.repository, http=http)
        def read(path):
            return http.request('GET', path)
    else:
        observed = installations.observe_installed(node.repository, role=node.role)
        access = app.AppInstallationProvider.from_environment(role=node.role).issue(node.repository, 'repository_read')
        _credential_match(access, observed.receipt())
        http = app._ProviderHTTP()
        def read(path):
            return http.request('GET', path, access.token)
    relationships.assert_observation(registry, observed)
    path = '/repos/' + node.repository
    encoded = quote(ref, safe='')
    def branch_info():
        value = read(path + '/branches/' + encoded)
        require(isinstance(value, dict) and value.get('name') == ref and
                type(value.get('protected')) is bool, 'REMOTE_BRANCH_UNVERIFIED')
        return _sha((value.get('commit') or {}).get('sha')), value['protected']
    head, protected = branch_info()
    # The ordinary commit endpoint also works for the existing public-only
    # metadata reader. Tree identity is checked against the actual Git object.
    commit = read(path + '/commits/' + head)
    require(commit.get('sha') == head, 'REMOTE_COMMIT_IDENTITY_DRIFT')
    tree = _sha(((commit.get('commit') or {}).get('tree') or {}).get('sha'))
    require(branch_info() == (head, protected), 'REMOTE_BRANCH_CHANGED_DURING_OBSERVATION')
    row = {k: getattr(observed, k) for k in ('repository', 'repository_id', 'owner_id',
                                             'installation_id', 'app_id', 'role', 'default_branch')}
    return observed, _snapshot({**row, 'branch': ref, 'commit': head, 'tree': tree, 'protected': protected})


def _observe_pair(registry, fork, fork_branch, upstream, upstream_branch):
    f, fref = _live_branch(registry, fork, fork_branch)
    u, uref = _live_branch(registry, upstream, upstream_branch)
    relationships.assert_relation(registry, 'fork_of', f, u)
    require(registry.source_sha == fref['commit'], 'POLICY_FORK_SOURCE_DRIFT')
    return fref, uref


def _graph(root):
    require(git._git(root, 'rev-parse', '--is-shallow-repository') == 'false', 'SHALLOW_HISTORY_REFUSED')
    graft = Path(git._git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'info/grafts'))
    require(not graft.exists() and not graft.is_symlink(), 'GRAFTED_HISTORY_REFUSED')
    require(not git._git(root, 'for-each-ref', '--format=%(refname)', 'refs/replace'), 'REPLACE_REFS_REFUSED')


def _tree(root, commit):
    _sha(commit)
    require(git._git(root, 'cat-file', '-t', commit) == 'commit', 'COMMIT_OBJECT_REQUIRED')
    return _sha(git._git(root, 'rev-parse', commit + '^{tree}'))


def _ancestor(root, older, newer):
    out = subprocess.run([git._trusted_git_binary(), '-C', str(root), 'merge-base', '--is-ancestor', older, newer],
                         env=git._git_env(), capture_output=True, timeout=30)
    require(out.returncode in (0, 1), 'ANCESTRY_UNAVAILABLE')
    return out.returncode == 0


def _changes(root, base, tip):
    raw = git_bytes(root, 'diff-tree', '--no-commit-id', '-r', '--no-renames', '--name-status', '-z', base, tip)
    require(len(raw) <= 4 * 1024 * 1024, 'CHANGE_ROSTER_EXCEEDS_BOUND')
    parts = raw.split(b'\0')[:-1]
    require(len(parts) % 2 == 0 and len(parts) // 2 <= _MAX_PATHS, 'CHANGE_ROSTER_INVALID')
    result = []
    for index in range(0, len(parts), 2):
        kind = parts[index].decode('ascii')
        name = os.fsdecode(parts[index + 1])
        require(kind in ('A', 'D', 'M', 'T') and 0 < len(name) <= 4096 and
                all(c.isprintable() for c in name), 'CHANGE_PATH_NOT_DISPLAY_SAFE')
        result.append({'path': name, 'status': kind})
    return result


def _preview(root, fork, upstream, *, candidate=None):
    """Real merge-tree in a disposable object store; never writes target objects."""
    objects = Path(git._git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'objects'))
    require(objects.is_dir() and not objects.is_symlink() and not any(c in str(objects) for c in '\r\n'),
            'OBJECT_STORE_UNSAFE')
    with tempfile.TemporaryDirectory(prefix='devtool-ga05-preview-') as name:
        scratch = Path(name) / 'merge.git'; scratch.mkdir()
        env = {**git._git_env(), 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull}
        def run(*args):
            return subprocess.run([git._trusted_git_binary(), '-C', str(scratch), *args], env=env,
                                  capture_output=True, timeout=90)
        require(run('init', '--bare', '--template=').returncode == 0, 'PREVIEW_INIT_FAILED')
        (scratch / 'objects/info/alternates').write_text(str(objects) + '\n', encoding='utf-8')
        result = run('merge-tree', '--write-tree', '--name-only', '--no-messages', '-z', fork, upstream)
        require(result.returncode in (0, 1) and len(result.stdout) <= 4 * 1024 * 1024,
                'MERGE_PREVIEW_UNAVAILABLE')
        fields = result.stdout.split(b'\0')
        tree = _sha(fields[0].decode('ascii').strip())
        conflicts = [os.fsdecode(x) for x in fields[1:] if x]
        require(len(conflicts) <= _MAX_PATHS and all(0 < len(x) <= 4096 and all(c.isprintable() for c in x)
                                                   for x in conflicts), 'CONFLICT_ROSTER_INVALID')
        require((result.returncode == 0) == (not conflicts), 'MERGE_PREVIEW_AMBIGUOUS')
        preview = {'state': 'CLEAN' if not conflicts else 'CONFLICTS', 'tree': tree if not conflicts else None,
                   'conflicts': sorted(set(conflicts))}
        if candidate is not None:
            # The scratch auto-merge tree contains all non-conflicting results
            # and conflict placeholders. Compare its *full* tree with the
            # reviewed candidate, not only the two parent identities.
            deviations = _changes(scratch, tree, candidate)
            def conflict_related(path):
                return any(path == c or path.startswith(c + '/') or c.startswith(path + '/')
                           for c in conflicts)
            preview['extra_resolution_paths'] = sorted(row['path'] for row in deviations
                                                       if not conflict_related(row['path']))
        return preview


def _analysis(root, fork, upstream):
    _graph(root)
    for row in (fork, upstream):
        require(_tree(root, row['commit']) == row['tree'], 'LOCAL_REMOTE_TREE_DIFFERS')
    left, right = fork['commit'], upstream['commit']
    bases = git._git(root, 'merge-base', '--all', left, right).splitlines()
    require(len(bases) == 1, 'COMMON_ANCESTRY_AMBIGUOUS')
    base = _sha(bases[0])
    counts = git._git(root, 'rev-list', '--left-right', '--count', left + '...' + right).split()
    require(len(counts) == 2 and all(x.isdigit() for x in counts), 'DIVERGENCE_UNVERIFIED')
    ahead, behind = map(int, counts)
    fpaths, upaths = _changes(root, base, left), _changes(root, base, right)
    disposition = 'DIVERGED' if ahead and behind else 'AHEAD' if ahead else 'BEHIND' if behind else 'CURRENT'
    return {'merge_base': base, 'ahead': ahead, 'behind': behind, 'disposition': disposition,
            'fork_changes': fpaths, 'upstream_changes': upaths,
            'overlap': sorted({r['path'] for r in fpaths} & {r['path'] for r in upaths}),
            'merge_preview': _preview(root, left, right) if disposition == 'DIVERGED' else None}


def merge_binding(review):
    r = normalize(review)
    if r['mode'] != 'sync' or r['feature']['commit'] == r['upstream']['commit']:
        return None
    f, u, h = r['fork'], r['upstream'], r['feature']
    return {'schema': 'devtool.reviewed-merge.v1', 'repository': f['repository'], 'branch': h['branch'],
            'base_branch': f['branch'], 'base_commit': f['commit'], 'base_tree': f['tree'],
            'upstream_commit': u['commit'], 'upstream_tree': u['tree'],
            'merge_commit': h['commit'], 'merge_tree': h['tree']}


def _verify_candidate(root, review):
    r = normalize(review); f, u, h = r['fork'], r['upstream'], r['feature']
    _graph(root)
    for row in (f, u, h):
        require(_tree(root, row['commit']) == row['tree'], 'CANDIDATE_TREE_DRIFT')
    require(h['commit'] != f['commit'] if r['mode'] == 'sync' else h['commit'] != u['commit'],
            'NOTHING_TO_DELIVER')
    if r['mode'] == 'sync':
        require(not _ancestor(root, u['commit'], f['commit']), 'ALREADY_CONTAINS_UPSTREAM')
        if h['commit'] == u['commit']:
            require(_ancestor(root, f['commit'], u['commit']), 'FAST_FORWARD_WOULD_LOSE_FORK_COMMITS')
        else:
            from .native_merge_delivery import verify_objects
            verify_objects(root, merge_binding(r))
            resolution = _preview(root, f['commit'], u['commit'], candidate=h['commit'])
            require(resolution['extra_resolution_paths'] == r.get('resolution_paths', []),
                    'UNREVIEWED_RESOLUTION_PATHS')
        if h['commit'] == u['commit']:
            require(not r.get('resolution_paths'), 'UNREVIEWED_RESOLUTION_PATHS')
    else:
        # A reviewed contribution may be a subset/cherry-pick on the upstream
        # base. It must contain that exact base; no automatic rebase is done.
        require(_ancestor(root, u['commit'], h['commit']), 'CONTRIBUTION_MUST_INCLUDE_REVIEWED_UPSTREAM_BASE')
    return r


def _source_pair(root, *, registry_path, registry_sha256, upstream=None, fork_branch=None, upstream_branch=None):
    """Resolve exact enrolled branch pair; no write or worktree mutation."""
    root = Path(root); source = identity(root, clean=True)
    registry = relationships.load_registry(registry_path, expected_sha256=registry_sha256,
                                           expected_source_sha=source['source_sha'])
    if upstream is None:
        parents = [edge.target for edge in registry.edges if edge.kind == 'fork_of' and
                   edge.source.casefold() == source['repository'].casefold()]
        require(len(parents) == 1, 'EXPLICIT_UNAMBIGUOUS_UPSTREAM_REQUIRED')
        upstream = parents[0]
    inferred_default = upstream_branch is None
    if inferred_default:
        node = registry.node(upstream)
        observed = (installations.observe_public_upstream(node.repository) if node.role == 'public'
                    else installations.observe_installed(node.repository, role=node.role))
        relationships.assert_observation(registry, observed)
        upstream_branch = observed.default_branch
    fork, upstream = _observe_pair(registry, source['repository'], _branch(fork_branch or source['branch']), upstream, _branch(upstream_branch))
    require(not inferred_default or upstream['branch'] == upstream['default_branch'], 'UPSTREAM_DEFAULT_BRANCH_DRIFT')
    require(source['branch'] == fork['branch'] and source['source_sha'] == fork['commit'] and
            source['source_tree'] == fork['tree'], 'FORK_CHECKOUT_NOT_EXACT_REMOTE_TIP')
    return source, registry, fork, upstream


def fetch_upstream(root, *, approved, **options):
    """Read-scoped HTTPS fetch into scratch, then append-only verified objects.

    The original index, branches, remotes and worktree remain unchanged. No
    upstream ref is imported into the owner repository and no remote write
    is possible. An unavailable/advanced upstream requires a new observation.
    """
    require(approved is True, 'FETCH_APPROVAL_REQUIRED')
    root = Path(root)
    source, registry, fork, upstream = _source_pair(root, **options)
    _graph(root)
    def still_current():
        return (identity(root, clean=True) == source and _observe_pair(registry, fork['repository'], fork['branch'],
                upstream['repository'], upstream['branch']) == (fork, upstream))
    try:
        existing = _tree(root, upstream['commit'])
    except git.NativePreflightError:
        existing = None
    if existing is not None:
        require(existing == upstream['tree'] and still_current(), 'FETCH_SOURCE_DRIFT')
        _analysis(root, fork, upstream)
        return {'state':'OBJECTS_ALREADY_AVAILABLE','upstream':upstream,'mutation_performed':False,'remote_mutation':False}
    objects = Path(git._git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'objects'))
    require(objects.is_dir() and not objects.is_symlink() and not any(c in str(objects) for c in '\r\n'), 'OBJECT_STORE_UNSAFE')
    from .launcher_v4_package import MAX_ARCHIVE
    from .single_run import SingleRunLock
    from uuid import uuid4
    with tempfile.TemporaryDirectory(prefix='devtool-ga05-fetch-') as directory:
        scratch=Path(directory)/'upstream.git';scratch.mkdir()
        env=app._git_isolated_environment()
        def local(*args, timeout=30):
            result=subprocess.run([git._trusted_git_binary(),'-c','core.hooksPath=/dev/null','-c','credential.helper=',
                    '-c','http.followRedirects=false','-c','fetch.recurseSubmodules=false','-C',str(scratch),*args],
                    env=env,capture_output=True,text=True,timeout=timeout)
            require(result.returncode==0,'UPSTREAM_OBJECT_FETCH_UNAVAILABLE')
            return result.stdout.strip()
        local('init','--bare','--template=')
        (scratch/'objects/info/alternates').write_text(str(objects)+'\n',encoding='utf-8')
        ref='refs/remotes/origin/'+upstream['branch']
        local('remote','add','--no-tags','-t',upstream['branch'],'origin','https://github.com/'+upstream['repository']+'.git')
        local('config','fetch.recurseSubmodules','false')
        if upstream['role']=='public':
            # No configured credential helpers, redirects, or local protocols.
            local('fetch','--prune','origin',timeout=180)
        else:
            access=app.AppInstallationProvider.from_environment(role=upstream['role']).issue(upstream['repository'],'repository_read')
            _credential_match(access,upstream)
            fetched=app.run_git_authenticated(scratch,['fetch','--prune','origin'],access,timeout=180)
            require(fetched.returncode==0,'UPSTREAM_OBJECT_FETCH_UNAVAILABLE')
        require(local('rev-parse',ref)==upstream['commit'] and _tree(scratch,upstream['commit'])==upstream['tree'],
                'FETCHED_UPSTREAM_IDENTITY_DRIFT')
        _analysis(scratch,fork,upstream)
        bundle=Path(directory)/'upstream.bundle'
        local('bundle','create',str(bundle),ref,'^'+fork['commit'],timeout=180)
        require(0<bundle.stat().st_size<=MAX_ARCHIVE,'UPSTREAM_INCREMENT_EXCEEDS_IMPORT_BOUND')
        expected=upstream['commit']+' '+ref
        require(local('bundle','list-heads',str(bundle))==expected,'FETCH_BUNDLE_REF_DRIFT')
        with SingleRunLock(root,command='ga05-upstream-object-import',run_id=uuid4().hex):
            require(still_current(),'FETCH_SOURCE_DRIFT')
            git._git(root,'bundle','verify',str(bundle),timeout=90)
            require(git._git(root,'bundle','unbundle',str(bundle),timeout=180)==expected,'UPSTREAM_IMPORT_REF_DRIFT')
            require(_tree(root,upstream['commit'])==upstream['tree'] and identity(root,clean=True)==source,
                    'UPSTREAM_IMPORT_IDENTITY_DRIFT')
    return {'state':'OBJECTS_IMPORTED','upstream':upstream,'mutation_performed':True,'remote_mutation':False}


def inspect(root, *, registry_path, registry_sha256, upstream=None, fork_branch=None, upstream_branch=None,
            feature_branch, mode='sync', candidate=None, resolution_paths=()):
    """Read only: exact enrolled remote identities, graph, changes and review candidate."""
    source, registry, fork, upstream = _source_pair(root, registry_path=registry_path,registry_sha256=registry_sha256,
                        upstream=upstream,fork_branch=fork_branch,upstream_branch=upstream_branch)
    root=Path(root)
    require(mode in ('sync', 'contribute'), 'MODE_INVALID')
    _branch(feature_branch)
    require(feature_branch not in ('main', 'master', fork['branch'], upstream['branch'],
                                   fork['default_branch'], upstream['default_branch']), 'PROTECTED_TARGET_NOT_FEATURE')
    report = _analysis(root, fork, upstream)
    if candidate is None:
        if mode == 'sync' and report['disposition'] == 'BEHIND':
            candidate = upstream['commit']
        if mode == 'contribute' and report['disposition'] == 'AHEAD':
            candidate = fork['commit']
    review = None; candidate_changes = []
    require(not resolution_paths or candidate is not None, 'REVIEWED_CANDIDATE_REQUIRED')
    if candidate is not None:
        resolution = ({'resolution_paths': sorted(resolution_paths)} if resolution_paths else {})
        review = _verify_candidate(root, {'schema': RESOLUTION_SCHEMA if resolution else SCHEMA, 'mode': mode,
            **resolution,
            'registry_path': registry.path, 'registry_sha256': registry.sha256, 'fork': fork, 'upstream': upstream,
            'feature': {'branch': feature_branch, 'commit': _sha(candidate), 'tree': _tree(root, candidate)}})
        target = fork if mode == 'sync' else upstream
        candidate_changes = _changes(root, target['commit'], candidate)
    hosted = None
    if review is not None:
        from .ci24_profiles import discover
        hosted = discover(root, candidate, fork['repository'])
        # A provider declaration is a capability observation, not a receipt.
        hosted = {k: hosted[k] for k in ('repository','source','status','provider')}
        hosted['acceptance'] = 'PENDING'
    require(identity(root, clean=True) == source and _observe_pair(registry, fork['repository'], fork['branch'],
            upstream['repository'], upstream['branch']) == (fork, upstream), 'SOURCE_CHANGED_DURING_REVIEW')
    return {'schema': 'devtool.ga05.fork-plan.v1', 'fork': fork, 'upstream': upstream, **report,
            'review': review, 'review_sha256': _digest(review) if review else None,
            'candidate_changes': candidate_changes, 'ci24_provider': hosted, 'read_only': True, 'write_authorized': False,
            'hosted_acceptance': 'PENDING', 'device_qualified': False, 'release_qualified': False}


def load_review(path, digest):
    value = normalize(strict_json(pinned_read(Path(path), digest, limit=128 * 1024)))
    return value


def recheck(review):
    try:
        r = normalize(review); f, u = r['fork'], r['upstream']
        registry = relationships.load_registry(r['registry_path'], expected_sha256=r['registry_sha256'],
                                               expected_source_sha=f['commit'])
        require(_observe_pair(registry, f['repository'], f['branch'], u['repository'], u['branch']) == (f, u),
                'REMOTE_REVIEW_DRIFT')
        return r
    except ForkRefused:
        raise
    except (RuntimeError, ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError):
        raise ForkRefused('GA05_REMOTE_REVIEW_UNAVAILABLE') from None


def prepare(root, destination, review, *, approved):
    require(approved is True, 'PREPARE_APPROVAL_REQUIRED')
    r = recheck(review); f, h = r['fork'], r['feature']
    root = Path(root); current = identity(root, clean=True)
    require(current['repository'].casefold() == f['repository'].casefold() and current['branch'] == f['branch'] and
            current['source_sha'] == f['commit'] and current['source_tree'] == f['tree'], 'ORIGINAL_FORK_SOURCE_DRIFT')
    _verify_candidate(root, r)
    def source_guard():
        require(identity(root, clean=True) == current, 'ORIGINAL_FORK_SOURCE_DRIFT')
        recheck(r)
    result = candidate_worktree(root, Path(destination), {'repository': f['repository'], 'branch': h['branch'],
                                         'source_sha': h['commit'], 'source_tree': h['tree']}, approved=True,
                                source_guard=source_guard)
    require(result['disposition'] == 'MATCHING', 'CANDIDATE_REQUIRES_RECONCILIATION')
    verify_checkout(destination, r)
    return {**result, 'review_sha256': _digest(r), 'remote_mutation': False}


def target(review):
    return review['fork'] if review['mode'] == 'sync' else review['upstream']


def verify_checkout(root, review):
    r = _verify_candidate(Path(root), review); current = identity(Path(root), clean=True)
    h, f = r['feature'], r['fork']
    require(current['repository'].casefold() == f['repository'].casefold() and current['branch'] == h['branch'] and
            current['source_sha'] == h['commit'] and current['source_tree'] == h['tree'], 'FEATURE_WORKTREE_DRIFT')
    return current


def verify_session(record, review, *, remote=False):
    r = normalize(review); h, f, base = r['feature'], r['fork'], target(r)
    require(record['repository'].casefold() == record['head_repository'].casefold() == f['repository'].casefold() and
            record['base_repository'].casefold() == base['repository'].casefold() and
            (record['head'], record['head_sha'], record['base'], record['base_sha']) ==
            (h['branch'], h['commit'], base['branch'], base['commit']) and
            record.get('reviewed_merge') == merge_binding(r), 'NATIVE_SESSION_BINDING_DRIFT')
    verify_checkout(record['repo_root'], r)
    if remote:
        recheck(r)
    return r


def start(root, review, *, approved, state_root=None):
    require(approved is True, 'SESSION_APPROVAL_REQUIRED')
    r = recheck(review); base = target(r); h = r['feature']
    verify_checkout(root, r)
    from .delivery_session import start as native_start
    return native_start(Path(root), base=base['branch'], head=h['branch'], base_sha=base['commit'],
                        head_repository=r['fork']['repository'], base_repository=base['repository'],
                        reviewed_merge=merge_binding(r), fork_review=r, state_root=state_root)


def render_plan(report):
    f, u = report['fork'], report['upstream']
    rows = [f"Fork: {f['repository']} {f['branch']} {f['commit']} protected={f['protected']}",
            f"Upstream: {u['repository']} {u['branch']} {u['commit']} protected={u['protected']}",
            f"Divergence: {report['disposition']} (+{report['ahead']} / -{report['behind']})",
            f"Changed paths: fork {len(report['fork_changes'])}, upstream {len(report['upstream_changes'])}"]
    # The human preview must expose actual changed paths, not just counts.
    # Keep terminal output bounded; the complete inventory remains in JSON.
    for title, key in (('Fork changes', 'fork_changes'), ('Upstream changes', 'upstream_changes'),
                       ('Candidate changes', 'candidate_changes')):
        values = report[key]
        if values:
            rows.append(title + ':')
            rows.extend('  ' + v['status'] + ' ' + v['path'] for v in values[:40])
            if len(values) > 40:
                rows.append(f'  ... {len(values)-40} more; use --json for the full inventory')
    overlap = report['overlap']
    if overlap:
        rows.append('Overlapping paths: ' + ', '.join(overlap[:20]))
        if len(overlap) > 20:
            rows.append(f'  ... {len(overlap)-20} more; use --json')
    preview = report['merge_preview']
    if preview:
        rows.append('Merge preview: ' + preview['state'])
        rows.extend('Conflict: ' + p for p in preview['conflicts'][:40])
        if len(preview['conflicts']) > 40:
            rows.append(f'  ... {len(preview["conflicts"])-40} more; use --json')
    review = report.get('review') or {}
    if review.get('resolution_paths'):
        rows.append('Explicitly reviewed extra resolution paths: ' + ', '.join(review['resolution_paths'][:20]))
    rows.append('Reviewed candidate: ' + (report['review_sha256'] or 'not selected'))
    if report.get('ci24_provider'):
        rows.append('CI24 provider: ' + report['ci24_provider']['status'] + '; acceptance PENDING')
    rows.append('No remote write authorized; CI24, device and release acceptance pending.')
    return '\n'.join(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation', required=True)
    plan = sub.add_parser('plan', help='Observe enrolled fork and exact branch divergence')
    plan.add_argument('--repo', type=Path, required=True)
    plan.add_argument('--policy', type=Path, required=True)
    plan.add_argument('--sha256', required=True)
    plan.add_argument('--upstream', help='Explicit enrolled parent; otherwise require unique fork_of relationship')
    plan.add_argument('--fork-branch', help='Defaults to exact current named fork branch')
    plan.add_argument('--upstream-branch', help='Defaults to verified upstream default branch')
    plan.add_argument('--feature-branch', required=True)
    plan.add_argument('--mode', choices=('sync', 'contribute'), default='sync')
    plan.add_argument('--candidate')
    plan.add_argument('--resolution-path', action='append', default=[],
                      help='Explicit exact additional changed path outside merge conflicts (repeatable)')
    format_group = plan.add_mutually_exclusive_group()
    format_group.add_argument('--json', action='store_true')
    format_group.add_argument('--review-only', action='store_true', help='Emit exact canonical candidate review bytes')
    fetch = sub.add_parser('fetch', help='Import missing exact upstream objects without changing refs or checkout')
    fetch.add_argument('--repo',type=Path,required=True)
    fetch.add_argument('--policy',type=Path,required=True)
    fetch.add_argument('--sha256',required=True)
    fetch.add_argument('--upstream')
    fetch.add_argument('--fork-branch')
    fetch.add_argument('--upstream-branch')
    fetch.add_argument('--approve-fetch',action='store_true')
    for operation in ('prepare', 'start'):
        p = sub.add_parser(operation)
        p.add_argument('--repo', type=Path, required=True)
        p.add_argument('--review', type=Path, required=True)
        p.add_argument('--sha256', required=True)
        p.add_argument('--approve-' + ('prepare' if operation == 'prepare' else 'session'), action='store_true')
        if operation == 'prepare':
            p.add_argument('--worktree', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.operation == 'plan':
            report = inspect(args.repo, registry_path=args.policy, registry_sha256=args.sha256,
                             upstream=args.upstream, fork_branch=args.fork_branch, upstream_branch=args.upstream_branch,
                             feature_branch=args.feature_branch, mode=args.mode, candidate=args.candidate,
                             resolution_paths=args.resolution_path)
            if args.review_only:
                require(report['review'] is not None, 'REVIEWED_CANDIDATE_REQUIRED')
                print(canonical(report['review']).decode('ascii'), end='')
            else:
                print(json.dumps(report, sort_keys=True) if args.json else render_plan(report))
        elif args.operation == 'fetch':
            print(json.dumps(fetch_upstream(args.repo,approved=args.approve_fetch,registry_path=args.policy,
                       registry_sha256=args.sha256,upstream=args.upstream,fork_branch=args.fork_branch,
                       upstream_branch=args.upstream_branch),sort_keys=True))
        else:
            r = load_review(args.review, args.sha256)
            report = (prepare(args.repo, args.worktree, r, approved=args.approve_prepare) if args.operation == 'prepare'
                      else start(args.repo, r, approved=args.approve_session))
            print(json.dumps(report, sort_keys=True))
        return 0
    except (ForkRefused, relationships.RelationshipRefused, installations.InstallationIdentityRefused,
            app.GitHubAppError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        # Only our fixed refusal codes may be emitted; lower-level Git and
        # provider errors can contain untrusted paths, refs, or credentials.
        print(json.dumps({'schema': 'devtool.ga05.refusal.v1', 'status': 'BLOCKED',
                          'reason': str(exc) if isinstance(exc, ForkRefused) else 'GA05_NATIVE_OR_PROVIDER_UNVERIFIED',
                          'remote_mutation': False}, sort_keys=True))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
