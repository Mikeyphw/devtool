"""Separate committed push policy; never reinterpret required PR CI as push CI."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .delivery_session import DeliverySessionError
from .delivery_ci_policy import _validate
from .delivery_ci_registrar import _WORKFLOW_PATH
from .native_source_identity import git_bytes

POLICY_PATH = 'config/delivery-postmerge-ci.json'


def require(condition, message):
    if not condition:
        raise DeliverySessionError(message)


def _strict_workflow(raw):
    """Reject duplicate mappings/unsupported YAML before classifying triggers."""
    import yaml

    class UniqueLoader(yaml.SafeLoader):
        pass

    def mapping(loader, node):
        loader.flatten_mapping(node)
        out = {}
        for k, v in node.value:
            key = loader.construct_object(k)
            require(key not in out, 'Duplicate committed workflow key')
            out[key] = loader.construct_object(v)
        return out

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        result = yaml.load(raw, Loader=UniqueLoader)
    except (yaml.YAMLError, TypeError, ValueError, RecursionError) as exc:
        raise DeliverySessionError('Invalid committed postmerge workflow YAML') from exc
    require(isinstance(result, dict), 'Invalid committed workflow document')
    return result


def load_push_policy(root: Path, binding: dict, pr_policy, client):
    """Use exact feature tree (already independently equal to merged tree).

    Only explicit literal branch filters and absent push events are admitted.
    No guessed GitHub glob/path-filter/conditional-job semantics.
    """
    head = binding['head_sha']
    rows = git_bytes(root, 'ls-tree', '-z', head, '--', POLICY_PATH)
    if not rows:
        return None
    require(rows.count(b'\0') == 1 and rows.startswith(b'100644 blob ')
            and rows.endswith(b'\t'+POLICY_PATH.encode()+b'\0'), 'Unsafe committed postmerge policy')
    blob = rows.split(b'\t', 1)[0].split()[-1].decode('ascii')
    require(int(git_bytes(root, 'cat-file', '-s', blob)) <= 65536, 'Oversized postmerge policy')
    raw = git_bytes(root, 'cat-file', 'blob', blob)
    def unique(pairs):
        out = {}
        for k, v in pairs:
            require(k not in out, 'Duplicate postmerge policy key')
            out[k] = v
        return out
    data = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(data, dict) and set(data) == {'schema_version', 'repository', 'base_branch', 'event',
            'release_qualification', 'required_workflows', 'excluded_pr_workflows'}
            and data['event'] == 'push', 'Invalid separate postmerge policy')
    digest = hashlib.sha256(raw).hexdigest()
    # Reuse the strict roster/identity parser; its event is explicitly PR-only.
    included = _validate({k: v for k, v in {**data, 'event': 'pull_request'}.items()
                          if k != 'excluded_pr_workflows'}, expected_repository=binding['repository'],
                         expected_base=binding['base'], digest=digest)
    excluded = data['excluded_pr_workflows']
    require(isinstance(excluded, list) and all(isinstance(x, dict) and set(x) == {'name', 'workflow_id'}
            and isinstance(x['name'], str) and type(x['workflow_id']) is int and x['workflow_id'] > 0
            for x in excluded), 'Invalid excluded PR roster')
    exclusions = {x['name']: x['workflow_id'] for x in excluded}
    require(len(exclusions) == len(excluded) and not set(exclusions).intersection(included.names)
            and {**included.workflow_ids, **exclusions} == pr_policy.workflow_ids,
            'Postmerge policy must partition exact PR workflow roster')
    for name, wid in pr_policy.workflow_ids.items():
        wf = client.workflow(binding['repository'], str(wid))
        require(wf.get('id') == wid and wf.get('name') == name and wf.get('state') == 'active',
                'Postmerge workflow identity not active')
        path = wf.get('path') or ''
        require(isinstance(path, str) and _WORKFLOW_PATH.fullmatch(path), 'Invalid workflow path')
        # Bind to the immutable object, not a mutable working-tree YAML file.
        source_rows = git_bytes(root, 'ls-tree', '-z', head, '--', path)
        require(source_rows.count(b'\0') == 1 and source_rows.startswith(b'100644 blob ')
                and source_rows.endswith(b'\t'+path.encode()+b'\0'), 'Unsafe committed workflow source')
        source_blob = source_rows.split(b'\t', 1)[0].split()[-1].decode('ascii')
        require(int(git_bytes(root, 'cat-file', '-s', source_blob)) <= 512 * 1024, 'Oversized committed workflow')
        doc = _strict_workflow(git_bytes(root, 'cat-file', 'blob', source_blob))
        require(doc.get('name') == name, 'Postmerge workflow name drift')
        require(not ('on' in doc and True in doc), 'Ambiguous committed workflow trigger')
        triggers = doc.get('on', doc.get(True))
        require(isinstance(triggers, dict), 'Unreviewed postmerge trigger shape')
        applies = False
        if 'push' in triggers:
            push = triggers['push']
            require(isinstance(push, dict) and set(push) == {'branches'}, 'Unreviewed postmerge push filter')
            branches = push['branches']
            require(isinstance(branches, list) and branches and all(isinstance(b, str) and b and
                    not any(ch in b for ch in '*?[]!+\\') for b in branches), 'Unreviewed postmerge branch filter')
            applies = binding['base'] in branches
        require(applies == (name in included.workflow_ids), 'Postmerge policy differs from committed triggers')
    require(git_bytes(root, 'rev-parse', 'HEAD').decode().strip() == head, 'Postmerge source changed')
    return {'sha256': digest, 'required': included.workflow_ids, 'excluded_pr_workflows': exclusions}
