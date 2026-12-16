"""Reconcile ordinary Git publication without native receipt or reuse authority."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from urllib.parse import quote

from . import source_reuse as s
from .qualification_impact import _commit

SCHEMA = 'devtool.published-source-reconciliation.v1'


def require(ok, reason):
    s.need(ok, reason, invalidation='IDENTITY_CHANGED')


def ancestor(root, left, right):
    # A failed ancestry query (including a missing/shallow object) is not proof.
    try:
        s.git_bytes(root, 'merge-base', '--is-ancestor', left, right, offline=True)
        return True
    except s.ERRORS:
        return False


def reconcile(root, client, repository, repository_id, *, branch, base_branch,
              planned_commit, planned_tree, predecessor, pr_number):
    """Read exact provider refs/objects twice; never mutate or authorize a skip."""
    root = Path(root).resolve()
    policy = {'repository': repository, 'repository_id': repository_id}
    out = {'schema': SCHEMA, **policy, 'pr_number': pr_number, 'branch': branch,
           'base_branch': base_branch, 'planned_commit': planned_commit,
           'planned_tree': planned_tree, 'predecessor': predecessor,
           'state': 'REFUSED', 'reason': None, 'preimage': None,
           'native_adopted': False, 'qualified': False, 'skip_authorized': False}
    try:
        require(s.match(s.SLUG, repository) and s.positive(repository_id) and s.positive(pr_number)
                and all(s.match(s.SHA, x) for x in (planned_commit, planned_tree, predecessor))
                and all(s.match(s.BRANCH, x) and '..' not in x for x in (branch, base_branch))
                and branch != base_branch, 'INVALID_BINDING')
        # Verify remote identity, rather than infer repository from commit content.
        remotes = s.git_bytes(root, 'remote', '-v', offline=True).decode().splitlines()
        expected = {f'https://github.com/{repository}', f'git@github.com:{repository}',
                    f'ssh://git@github.com/{repository}'}
        require(any(len(line.split()) == 3 and line.split()[1].removesuffix('.git').casefold()
                    in {u.casefold() for u in expected} for line in remotes), 'LOCAL_REPOSITORY_MISMATCH')
        # Planned candidate can be private: validate its local object, not a nonexistent provider record.
        raw = s.git_bytes(root, 'cat-file', 'commit', planned_commit, offline=True)
        headers = raw.split(b'\n\n', 1)[0].splitlines()
        require(s.git_object_digest('commit', raw) == planned_commit and
                headers[0] == b'tree ' + planned_tree.encode() and
                [x[7:].decode() for x in headers if x.startswith(b'parent ')] == [predecessor],
                'PLANNED_SOURCE_MISMATCH')
        _commit(root, client, policy, predecessor)

        def observe():
            require(s.repository_matches(client._get('/repos/' + repository), policy), 'REPOSITORY_MISMATCH')
            pr = client._get(f'/repos/{repository}/pulls/{pr_number}')
            head, base = pr.get('head') or {}, pr.get('base') or {}
            require(pr.get('number') == pr_number and head.get('ref') == branch and
                    base.get('ref') == base_branch and s.repository_matches(head.get('repo'), policy)
                    and s.repository_matches(base.get('repo'), policy), 'PR_ASSOCIATION_MISMATCH')
            head_sha, base_sha = head.get('sha'), base.get('sha')
            head_tree, parents = _commit(root, client, policy, head_sha)
            _commit(root, client, policy, base_sha)
            current = client._get(f'/repos/{repository}/branches/{quote(base_branch, safe="")}')['commit']['sha']
            current_tree, _ = _commit(root, client, policy, current)
            if pr.get('state') == 'open' and pr.get('merged') is False:
                require(client._get(f'/repos/{repository}/branches/{quote(branch, safe="")}')['commit']['sha'] == head_sha
                        and current == base_sha, 'BRANCH_MOVED')
                if head_sha == planned_commit:
                    state = 'UNCHANGED'
                elif head_tree == planned_tree and parents == [predecessor]:
                    state = 'EQUIVALENT_DIRECT_CHILD'
                else:
                    require(ancestor(root, planned_commit, head_sha), 'PUBLISHED_DIVERGENCE')
                    state = 'ADVANCED_KNOWN'
                preimage = {'commit': head_sha, 'tree': head_tree}
                merge = None
            else:
                require(pr.get('state') == 'closed' and pr.get('merged') is True, 'PR_NOT_ADOPTABLE')
                merge = pr.get('merge_commit_sha')
                _commit(root, client, policy, merge)
                require(head_sha == planned_commit or (head_tree == planned_tree and parents == [predecessor])
                        or ancestor(root, planned_commit, head_sha), 'PUBLISHED_DIVERGENCE')
                require(ancestor(root, head_sha, merge) and ancestor(root, merge, current), 'MERGE_INCLUSION_UNPROVEN')
                state = 'ALREADY_INTEGRATED'; preimage = {'commit': current, 'tree': current_tree}
            return {'state': state, 'preimage': preimage, 'head': head_sha, 'head_tree': head_tree,
                    'base': base_sha, 'current_base': current, 'merge': merge}
        first = observe()
        require(observe() == first, 'PROVIDER_OBSERVATION_CHANGED')
        # Refuse a dirty checkout or concealed modifications; never change it.
        require(not s.git_bytes(root, 'status', '--porcelain=v1', '-z', '--untracked-files=all', offline=True),
                'DIRTY_CHECKOUT')
        flags = s.git_bytes(root, 'ls-files', '-v', '-z', offline=True).split(b'\0')
        require(all(not row or row[:1] == b'H' for row in flags), 'HIDDEN_INDEX_STATE')
        out.update(first)
    except s.ERRORS as exc:
        out['reason'] = str(exc) if isinstance(exc, s.ReuseInvalidation) else type(exc).__name__
    out['observation_sha256'] = s.graph_hash(out)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--repository-id', type=int, required=True)
    for field in ('branch', 'base-branch', 'planned-commit', 'planned-tree', 'predecessor'):
        parser.add_argument('--' + field, required=True)
    parser.add_argument('--pr-number', type=int, required=True)
    args = vars(parser.parse_args(argv)); root = args.pop('repo')
    client = s.GitHubActionsClient(os.environ['GH_TOKEN'])
    result = reconcile(root, client, **args)
    print(json.dumps(result, sort_keys=True))
    return 2 if result['state'] == 'REFUSED' else 0


if __name__ == '__main__':
    raise SystemExit(main())
