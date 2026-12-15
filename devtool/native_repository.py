"""Native repository identity, explicit fast-forward and worktree preparation.

No branch reset, checkout replacement, or implicit mutation on observation.
"""
from __future__ import annotations

from .native_refusal import ClassifiedRefusal

from pathlib import Path
import subprocess
from typing import Callable, Any
from uuid import uuid4

from . import native_runtime_preflight as preflight
from .native_source_identity import separate
from .host_capabilities import canonical_host_path
from .single_run import SingleRunLock
from .transaction_worktree import preserve_private_checkout_executables


class PreparationError(ClassifiedRefusal, RuntimeError):
    pass


def _git(root: Path, *args: str, timeout: int = 30) -> str:
    return preflight._git(root, *args, timeout=timeout)


def identity(root: Path, *, clean: bool = True, branch_required: bool = True,
             remote_parser: Callable[[str], str] = preflight._origin) -> dict[str, str]:
    root = preflight._regular_root(root, 'repository')
    preflight._safe_git_root(root)
    branch = _git(root, 'branch', '--show-current')
    if branch_required and not branch:
        raise PreparationError('DETACHED_TARGET_BRANCH_REFUSED stage=git-branch', code='DETACHED_TARGET_BRANCH_REFUSED')
    result = {'repository': remote_parser(_git(root, 'remote', 'get-url', '--all', 'origin')),
              'branch': branch if branch_required else '',
              'source_sha': preflight._sha(_git(root, 'rev-parse', 'HEAD'), 'HEAD'),
              'source_tree': preflight._sha(_git(root, 'rev-parse', 'HEAD^{tree}'), 'TREE'),
              'root': str(root)}
    if remote_parser(_git(root, 'remote', 'get-url', '--push', '--all', 'origin')) != result['repository']:
        raise PreparationError('ORIGIN_FETCH_PUSH_IDENTITY_MISMATCH', code='ORIGIN_FETCH_PUSH_IDENTITY_MISMATCH')
    if clean:
        if _git(root, 'status', '--porcelain', '--untracked-files=all'):
            raise PreparationError('DIRTY_WORKTREE_REFUSED; no reset performed', code='DIRTY_WORKTREE_REFUSED')
        if any(line[:1].islower() or line.startswith('S ') for line in _git(root, 'ls-files', '-v').splitlines()):
            raise PreparationError('HIDDEN_INDEX_FLAGS_REFUSED; no index changes performed', code='HIDDEN_INDEX_FLAGS_REFUSED')
    return result


def _ancestor(root: Path, older: str, newer: str) -> bool:
    return subprocess.run([preflight._trusted_git_binary(), '-C', str(root),
        'merge-base', '--is-ancestor', older, newer], env=preflight._git_env(),
        capture_output=True, timeout=20, check=False).returncode == 0


def prepare_plan(root: Path, pinned: dict[str, str], *,
                 observe: Callable[..., dict] = identity) -> dict[str, Any]:
    current = observe(root, clean=True)
    for key in ('source_sha', 'source_tree'):
        preflight._sha(pinned[key], key)
    branch = pinned['branch']
    _git(root, 'check-ref-format', 'refs/heads/'+branch)
    if current['repository'].casefold() != pinned['repository'].casefold() or current['branch'] != pinned['branch']:
        raise PreparationError('AUTO_FF_WRONG_ORIGIN_OR_BRANCH', code='AUTO_FF_WRONG_ORIGIN_OR_BRANCH')
    expected = pinned['source_sha']
    if current['source_sha'] == expected:
        if current['source_tree'] != pinned['source_tree']:
            raise PreparationError('AUTO_FF_SAME_HEAD_TREE_MISMATCH', code='AUTO_FF_SAME_HEAD_TREE_MISMATCH')
        disposition = 'MATCHING'
    elif _ancestor(root, expected, current['source_sha']):
        if _git(root, 'rev-parse', expected+'^{tree}') != pinned['source_tree']:
            raise PreparationError('AUTO_FF_PINNED_TREE_MISMATCH', code='AUTO_FF_PINNED_TREE_MISMATCH')
        disposition = 'ALREADY_ADVANCED_NO_REPLAY'
    else:
        try:
            tree = _git(root, 'rev-parse', expected+'^{tree}')
        except preflight.NativePreflightError:
            disposition = 'FETCH_REQUIRED'
        else:
            if tree != pinned['source_tree']:
                raise PreparationError('AUTO_FF_PINNED_TREE_MISMATCH', code='AUTO_FF_PINNED_TREE_MISMATCH')
            disposition = 'FAST_FORWARD_POSSIBLE' if _ancestor(root, current['source_sha'], expected) else 'DIVERGED_OR_UNPROVEN'
    return {'current': current, 'expected': dict(pinned), 'disposition': disposition,
            'mutation_performed': False}


def fast_forward(root: Path, pinned: dict[str, str], *, approved: bool,
                 observe: Callable[..., dict] = identity) -> dict[str, Any]:
    plan = prepare_plan(root, pinned, observe=observe)
    if plan['disposition'] == 'MATCHING':
        return plan
    if not approved:
        raise PreparationError('AUTO_FF_DISABLED', code='AUTO_FF_DISABLED')
    if plan['disposition'] in ('ALREADY_ADVANCED_NO_REPLAY', 'DIVERGED_OR_UNPROVEN'):
        raise PreparationError('AUTO_FF_'+plan['disposition'], code='AUTO_FF_UNSAFE_DISPOSITION')
    with SingleRunLock(root, command='native-repository-prepare', run_id=uuid4().hex):
        if prepare_plan(root, pinned, observe=observe) != plan:
            raise PreparationError('AUTO_FF_SOURCE_RACE', code='AUTO_FF_SOURCE_RACE')
        _git(root, 'fetch', '--no-tags', '--no-recurse-submodules', 'origin',
             'refs/heads/'+pinned['branch'], timeout=100)
        expected = pinned['source_sha']
        if _git(root, 'rev-parse', 'FETCH_HEAD') != expected:
            raise PreparationError('AUTO_FF_REMOTE_NOT_PINNED', code='AUTO_FF_REMOTE_NOT_PINNED')
        if _git(root, 'rev-parse', expected+'^{tree}') != pinned['source_tree']:
            raise PreparationError('AUTO_FF_PINNED_TREE_MISMATCH', code='AUTO_FF_PINNED_TREE_MISMATCH')
        if not _ancestor(root, plan['current']['source_sha'], expected):
            raise PreparationError('AUTO_FF_DIVERGED_OR_UNPROVEN', code='AUTO_FF_DIVERGED_OR_UNPROVEN')
        if observe(root, clean=True) != plan['current']:
            raise PreparationError('AUTO_FF_SOURCE_RACE', code='AUTO_FF_SOURCE_RACE')
        _git(root, 'merge', '--ff-only', expected, timeout=70)
        current = observe(root, clean=True)
        if (current['repository'].casefold() != pinned['repository'].casefold() or
            any(current[k] != pinned[k] for k in ('source_sha','source_tree','branch'))):
            raise PreparationError('AUTO_FF_RESULT_UNVERIFIED', code='AUTO_FF_RESULT_UNVERIFIED')
    return {**plan, 'current': current, 'disposition': 'MATCHING', 'mutation_performed': True}


def detached_worktree(root: Path, destination: Path, commit: str, tree: str, *,
                      target: Path, allow_fetch: bool = False,
                      observe: Callable[..., dict] = identity) -> None:
    root=preflight._regular_root(root,'runtime source')
    destination=canonical_host_path(destination)
    preflight._sha(commit, 'runtime commit'); preflight._sha(tree, 'runtime tree')
    if not separate(destination, target) or not separate(destination, root):
        raise PreparationError('RUNTIME_TARGET_OVERLAP', code='RUNTIME_TARGET_OVERLAP')
    if destination.exists() or destination.is_symlink() or any(p.is_symlink() for p in destination.parents):
        raise PreparationError('RUNTIME_DESTINATION_EXISTS_OR_ALIAS', code='RUNTIME_DESTINATION_EXISTS_OR_ALIAS')
    with SingleRunLock(root, command='native-runtime-prepare', run_id=uuid4().hex):
        preflight._safe_git_root(root)
        preflight._clean(root)
        try:
            actual_tree = _git(root, 'rev-parse', commit+'^{tree}')
        except preflight.NativePreflightError:
            if not allow_fetch:
                raise PreparationError('PINNED_RUNTIME_OBJECT_MISSING_AUTO_FETCH_DISABLED', code='PINNED_RUNTIME_OBJECT_MISSING_AUTO_FETCH_DISABLED') from None
            if observe(root, clean=True, branch_required=False)['repository'].casefold() != 'mikeyphw/devtool':
                raise PreparationError('RUNTIME_ORIGIN_MISMATCH', code='RUNTIME_ORIGIN_MISMATCH')
            _git(root, 'fetch', '--no-tags', '--no-recurse-submodules', 'origin', 'refs/heads/main', timeout=100)
            if not _ancestor(root, commit, _git(root, 'rev-parse', 'FETCH_HEAD')):
                raise PreparationError('PINNED_RUNTIME_REMOTE_MAIN_DRIFT', code='PINNED_RUNTIME_REMOTE_MAIN_DRIFT')
            actual_tree = _git(root, 'rev-parse', commit+'^{tree}')
        if actual_tree != tree:
            raise PreparationError('RUNTIME_PINNED_TREE_MISMATCH', code='RUNTIME_PINNED_TREE_MISMATCH')
        _git(root, 'worktree', 'add', '--detach', str(destination), commit, timeout=90)
        preserve_private_checkout_executables(destination)
        if (_git(destination, 'rev-parse', 'HEAD') != commit or
            _git(destination, 'rev-parse', 'HEAD^{tree}') != tree or
            _git(destination, 'branch', '--show-current')):
            raise PreparationError('RUNTIME_WORKTREE_RESULT_UNVERIFIED', code='RUNTIME_WORKTREE_RESULT_UNVERIFIED')


def candidate_worktree(root: Path, destination: Path, pinned: dict[str,str], *, approved: bool,
                       reservation_run_id: str | None = None) -> dict[str, Any]:
    """Create or inspect one separate named feature worktree, never switch/reset."""
    root=preflight._regular_root(root,'candidate source')
    destination=canonical_host_path(destination)
    actual=identity(root,clean=False,branch_required=False)
    if actual['repository'].casefold()!=pinned['repository'].casefold():
        raise PreparationError('CANDIDATE_REPOSITORY_MISMATCH', code='CANDIDATE_REPOSITORY_MISMATCH')
    commit=preflight._sha(pinned['source_sha'],'candidate commit')
    tree=preflight._sha(pinned['source_tree'],'candidate tree')
    branch=pinned['branch'];_git(root,'check-ref-format','refs/heads/'+branch)
    if branch in ('main','master') or not separate(destination,root):
        raise PreparationError('CANDIDATE_NOT_SEPARATE_FEATURE_WORKTREE', code='CANDIDATE_NOT_SEPARATE_FEATURE_WORKTREE')
    if destination.is_symlink() or any(p.is_symlink() for p in destination.parents):
        raise PreparationError('CANDIDATE_PATH_ALIAS', code='CANDIDATE_PATH_ALIAS')
    def observe_candidate():
        from .native_source_identity import git_bytes
        rows=[dict(field.split(' ',1) for field in row.decode().split('\0') if ' ' in field)
              for row in git_bytes(root,'worktree','list','--porcelain','-z').split(b'\0\0') if row]
        owners=[Path(row['worktree']).resolve() for row in rows if row.get('branch')=='refs/heads/'+branch]
        if owners:
            if owners!=[destination.resolve()]:
                raise PreparationError('CANDIDATE_BRANCH_OCCUPIED', code='CANDIDATE_BRANCH_OCCUPIED')
            state=prepare_plan(destination,pinned)
            return {**state,'disposition':state['disposition'] if state['disposition']=='MATCHING' else 'EXISTING_CANDIDATE_REQUIRES_RECONCILIATION'}
        if destination.exists():
            raise PreparationError('UNREGISTERED_CANDIDATE_PATH', code='UNREGISTERED_CANDIDATE_PATH')
        if _git(root,'rev-parse',commit+'^{tree}')!=tree:
            raise PreparationError('CANDIDATE_PINNED_TREE_MISMATCH', code='CANDIDATE_PINNED_TREE_MISMATCH')
        refs=_git(root,'for-each-ref','--format=%(refname) %(objectname)','refs/heads/'+branch)
        exact=[r.split(' ',1)[1] for r in refs.splitlines() if r.startswith('refs/heads/'+branch+' ')]
        if exact and exact!=[commit]:
            raise PreparationError('UNREGISTERED_CANDIDATE_BRANCH_ADVANCED', code='UNREGISTERED_CANDIDATE_BRANCH_ADVANCED')
        return {'disposition':'CREATE_EXISTING_BRANCH' if exact else 'CREATE_FEATURE_BRANCH','mutation_performed':False,'expected':pinned}
    plan=observe_candidate()
    if not approved or not plan['disposition'].startswith('CREATE_'):
        return plan
    with SingleRunLock(root,command='native-candidate-prepare',run_id=reservation_run_id or uuid4().hex):
        if observe_candidate()!=plan:
            raise PreparationError('CANDIDATE_PREPARATION_RACE', code='CANDIDATE_PREPARATION_RACE')
        if not destination.parent.is_dir():
            raise PreparationError('CANDIDATE_PARENT_DIRECTORY_MISSING', code='CANDIDATE_PARENT_DIRECTORY_MISSING')
        args=['worktree','add']
        args+=([str(destination),branch] if plan['disposition']=='CREATE_EXISTING_BRANCH' else ['-b',branch,str(destination),commit])
        _git(root,*args,timeout=90)
        preserve_private_checkout_executables(destination)
        result=prepare_plan(destination,pinned)
        if result['disposition']!='MATCHING':
            raise PreparationError('CANDIDATE_RESULT_UNVERIFIED', code='CANDIDATE_RESULT_UNVERIFIED')
        return {**result,'mutation_performed':True}
