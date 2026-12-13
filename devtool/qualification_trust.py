"""QRE16: deny-only qualification trust. No cached PASS or privileged authority.

Reviewed committed policies and explicit owner-local denials are independent of
historical registry observations. Registry provenance only expands exclusions;
missing index entries can never establish trust or replace native verification.
"""
from __future__ import annotations

import argparse
from collections import defaultdict, deque
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
import sys

POLICY = 'config/qualification-trust-denials.json'
SCHEMA = 'devtool.qualification-trust-denials.v1'
RULE_SCHEMA = 'devtool.qualification-trust-denial.v1'
REASONS = frozenset({'DEPENDENCY_COMPROMISED', 'PROVENANCE_REVOKED',
                     'ENVIRONMENT_VULNERABLE', 'UNTRUSTED_PR', 'POLICY_CHANGED',
                     'EVIDENCE_CORRUPT', 'PRODUCER_COMPROMISED'})
MAX_RULES = 2048
MAX_OBSERVATIONS = 4096
MAX_GRAPH_BYTES = 64 * 1024 * 1024
DIGEST = re.compile(r'[a-f0-9]{40}|[a-f0-9]{64}')
RUN = re.compile(r'[1-9][0-9]{0,19}:[1-9][0-9]{0,19}')


def require(ok, message='Invalid qualification trust policy'):
    if not ok:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def parse(raw):
    from .source_reuse import strict_json
    return strict_json(raw)


def rule(value):
    require(isinstance(value, dict) and set(value) == {'kind', 'value', 'reason'})
    kind, key, reason = value['kind'], value['value'], value['reason']
    require(isinstance(key, str) and kind in ('digest', 'run_attempt') and reason in REASONS)
    require((DIGEST if kind == 'digest' else RUN).fullmatch(key) is not None)
    return value


def policy(raw, repository_id):
    require(type(repository_id) is int and repository_id > 0 and isinstance(raw, bytes) and len(raw) <= 65536)
    value = parse(raw)
    require(isinstance(value, dict) and set(value) == {'schema', 'repository_id', 'denials'}
            and value['schema'] == SCHEMA and type(value['repository_id']) is int and value['repository_id'] == repository_id)
    rows = value['denials']; require(isinstance(rows, list) and len(rows) <= MAX_RULES)
    keys = [(rule(r)['kind'], r['value'], r['reason']) for r in rows]
    require(keys == sorted(set(keys)), 'Trust denials must be unique and canonical')
    return rows


@dataclass(frozen=True)
class Reviewed:
    denials: tuple
    sha256: str | None


def reviewed_source(root, base, head, repository_id):
    from . import source_reuse as s
    old, new = s.blob(root, base, POLICY), s.blob(root, head, POLICY)
    s.need(old == new, 'Qualification trust policy requires independent prior-base review', invalidation='POLICY_CHANGED')
    return Reviewed((), None) if old is None else Reviewed(tuple(policy(old, repository_id)), s.digest(old))


def reviewed_ci24(root, source, profile):
    from . import source_reuse as s
    raw = s.blob(root, source, POLICY)
    pin = getattr(profile, 'review', {}).get('producers', {}).get(POLICY)
    s.need((raw is None and pin is None) or (raw is not None and s.digest(raw) == pin),
           'Qualification trust policy must be independently pinned by CI24 review', invalidation='POLICY_CHANGED')
    return Reviewed((), None) if raw is None else Reviewed(tuple(policy(raw, profile.policy['repository_id'])), s.digest(raw))


def _private(path, directory=False):
    st = path.lstat()
    require((stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode))
            and st.st_uid == os.geteuid() and not st.st_mode & 0o077
            and (directory or st.st_nlink == 1), 'Unsafe private trust storage')


def _read(path):
    _private(path)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        st = os.fstat(stream.fileno()); current = path.lstat()
        require((st.st_dev, st.st_ino) == (current.st_dev, current.st_ino) and st.st_size <= 4096)
        raw = stream.read(4097); after = os.fstat(stream.fileno())
        require(len(raw) == st.st_size and (st.st_size, st.st_mtime_ns, st.st_ctime_ns) == (after.st_size, after.st_mtime_ns, after.st_ctime_ns))
    return raw


def _roots():
    from .xdg import state_roots
    return tuple(p / 'qualification-trust-v1' for p in state_roots())


def local_rules(repository_id):
    """Explicit owner trust decisions; legacy advisory registry revokes stay advisory."""
    require(type(repository_id) is int and repository_id > 0)
    rows = {}
    for folder in _roots():
        if not folder.exists() and not folder.is_symlink():
            continue
        require(folder.resolve(strict=True) == folder, 'Unsafe trust directory')
        _private(folder, True)
        for item in folder.iterdir():
            require(re.fullmatch(r'[a-f0-9]{64}\.json', item.name) is not None, 'Incomplete or unknown trust journal; reconcile before reuse')
            data = parse(_read(item))
            require(isinstance(data, dict) and set(data) == {'schema', 'repository_id', 'denial'}
                    and data['schema'] == RULE_SCHEMA and type(data['repository_id']) is int and data['repository_id'] > 0)
            checked = rule(data['denial'])
            require(item.stem == digest(data), 'Trust journal digest differs')
            rows[item.stem] = (data['repository_id'], checked)
            require(len(rows) <= MAX_RULES, 'Trust journal exceeds bounds')
    return [r for _, (repo, r) in sorted(rows.items()) if repo == repository_id]


def deny(repository_id, row):
    """Owner-explicit immutable exclusion. No remote or qualification authority."""
    from .storage_layout import ensure_private_storage_dir
    from .qualification_reservations import output_lock
    from .actions_dispatch import _durable_record
    require(type(repository_id) is int and repository_id > 0)
    data = {'schema': RULE_SCHEMA, 'repository_id': repository_id, 'denial': rule(row)}
    folder = _roots()[0]; ensure_private_storage_dir(folder)
    destination = folder / (digest(data) + '.json')
    # Serialize all trust writes; readers refuse unknown incomplete journals.
    with output_lock(folder / 'trust-write'):
        local_rules(repository_id)
        existed = destination.exists()
        if existed:
            require(parse(_read(destination)) == data, 'Existing denial differs')
        else:
            require(sum(1 for _ in folder.iterdir()) < MAX_RULES, 'Trust journal exceeds bounds')
            _durable_record(destination, data)
            require(parse(_read(destination)) == data)
    return {'id': destination.stem, 'inserted': not existed, 'qualification_conferred': False, 'dispatch_authorized': False}


def tokens(*values):
    """Exact content/object digests and correlated attempts, not substring matches."""
    found = set()
    def visit(node, depth=0):
        require(depth <= 48, 'Trust evidence nesting exceeds bounds')
        if isinstance(node, dict):
            rid, attempt = node.get('run_id'), node.get('run_attempt', node.get('attempt'))
            if type(rid) is int and rid > 0 and type(attempt) is int and attempt > 0:
                found.add(('run_attempt', f'{rid}:{attempt}'))
            for k, v in node.items():
                if k not in ('_trust_denials', 'denials'):
                    visit(v, depth + 1)
        elif isinstance(node, (list, tuple)):
            for v in node:
                visit(v, depth + 1)
        elif isinstance(node, str):
            key = node.rsplit('@sha256:', 1)[-1].removeprefix('sha256:')
            if DIGEST.fullmatch(key):
                found.add(('digest', key))
        require(len(found) <= 100000, 'Trust evidence identity budget exceeded')
    for v in values:
        visit(v)
    return found


def edges(observation_id, observation):
    """Directional native provenance only. An aggregate does not taint siblings.

    A gate's current artifact depends on its own native proof and origin, and
    a signed release depends on its own preparation. The enclosing receipt
    depends on all its evidence, never the converse.
    """
    native = observation['native_receipt']
    aliases = tokens(observation_id, observation['native_receipt_sha256'])
    yield aliases, aliases
    yield tokens(native, observation.get('artifact_observations', []), observation.get('verifier_code_sha256'), observation.get('trust_edges', [])), aliases
    def walk(node):
        if isinstance(node, dict):
            if 'original' in node or 'historical_original' in node or 'origin' in node or ('gate' in node and 'artifact_sha256' in node):
                # Exclude origin fields from output selection. Provenance is
                # directional even when an unrelated sibling shares an aggregate.
                outputs = tokens(*(node.get(k) for k in ('artifact_sha256', 'archive_sha256', 'native_proof_sha256', 'receipt_sha256', 'artifact_outputs')))
                if outputs:
                    yield tokens(node) - outputs, outputs
            # The protocol-v2 archive names bind run, attempt and shard.
            # Associate each original with only its independently verified
            # current archive, never all siblings or the workflow conclusion.
            provenance = node.get('shard_provenance')
            archives = node.get('artifact_archive_sha256')
            rid, attempt = node.get('run_id'), node.get('run_attempt')
            if isinstance(provenance, dict) and isinstance(archives, dict) and type(rid) is int and type(attempt) is int:
                for shard, proof in provenance.items():
                    if re.fullmatch(r'(?:[1-9]|1[0-9]|2[0-4])', shard) and isinstance(proof, dict):
                        output = tokens(archives.get(f'ci24-v2-{rid}-{attempt}-shard-{shard}'))
                        yield tokens(proof, {'run_id':rid, 'run_attempt':attempt}) - output, output
            if isinstance(node.get('preparation'), dict) and isinstance(node.get('signed_release'), dict):
                signed = node['signed_release']
                outputs = tokens(node.get('signed_sha256'), signed.get('archive_sha256'), signed.get('release', {}).get('sha256'))
                if outputs:
                    yield tokens(node['preparation']) | (tokens(signed) - outputs), outputs
            for value in node.values():
                yield from walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from walk(value)
    yield from walk(native)
    for link in observation.get('trust_edges', []):
        require(isinstance(link, dict) and set(link) == {'inputs', 'outputs'})
        require(all(isinstance(link[k], list) and all(isinstance(v, str) and DIGEST.fullmatch(v) for v in link[k])
                    and link[k] == sorted(set(link[k])) for k in ('inputs','outputs')))
        inputs, outputs = tokens(link['inputs']), tokens(link['outputs'])
        require(len(inputs) <= 100000 and len(outputs) <= 4096)
        yield inputs - outputs, outputs


def closure(rows, observations):
    """Bounded monotone transitive invalidation across independently retained observations."""
    require(len(rows) <= 2*MAX_RULES, 'Trust policy exceeds bounds')
    roots = {(rule(row)['kind'], row['value']) for row in rows}
    graph = defaultdict(set); count = 0
    for oid, observation in observations:
        for inputs, outputs in edges(oid, observation):
            for item in inputs:
                graph[item].update(outputs)
                count += len(outputs)
                require(count <= 500000, 'Trust dependency graph exceeds bounds')
    denied = set(roots); queue = deque(roots)
    while queue:
        for output in graph.get(queue.popleft(), ()):
            if output not in denied:
                denied.add(output); queue.append(output)
    return denied


def _observations(repository_id):
    from .qualification_registry import Registry, MAX_BYTES
    from .xdg import state_roots
    seen = set(); count = size = 0
    for root in state_roots():
        folder = root / 'qualification-evidence'
        dbpath = folder / 'qualification-evidence-v1.sqlite3'
        if not dbpath.exists() and not dbpath.is_symlink():
            continue
        registry = Registry(folder)
        with registry.transaction() as db:
            require(not db.execute('SELECT 1 FROM observations WHERE length(raw)>? LIMIT 1', (MAX_BYTES,)).fetchone())
            for oid, raw in db.execute('SELECT id,raw FROM observations ORDER BY id'):
                count += 1; size += len(raw)
                require(count <= MAX_OBSERVATIONS and size <= MAX_GRAPH_BYTES, 'Trust registry scan exceeds bounds')
                value, _ = registry._read(db, oid, raw)
                if value['repository_id'] == repository_id and oid not in seen:
                    seen.add(oid); yield oid, value


def guard(repository_id, *evidence, reviewed=()):
    """Live deny-only boundary. Existing independent native checks still required."""
    from . import source_reuse as s
    try:
        if isinstance(reviewed, Reviewed):
            evidence = (*evidence, reviewed.sha256)
            reviewed = reviewed.denials
        rows = [*reviewed, *local_rules(repository_id)]
        if not rows:
            return
        denied = closure(rows, _observations(repository_id))
        s.need(not (tokens(*evidence) & denied), 'Qualification evidence is revoked', invalidation='EVIDENCE_REVOKED')
    except s.ReuseInvalidation:
        raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as exc:
        raise s.ReuseInvalidation('TRUST_UNVERIFIABLE', 'Qualification trust state is unverifiable') from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository-id', required=True, type=int)
    parser.add_argument('--kind', required=True, choices=('digest', 'run_attempt'))
    parser.add_argument('--value', required=True)
    parser.add_argument('--reason', required=True, choices=sorted(REASONS))
    args = parser.parse_args(argv)
    try:
        result = deny(args.repository_id, {'kind': args.kind, 'value': args.value, 'reason': args.reason})
        print(json.dumps(result, sort_keys=True)); return 0
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        print('QUALIFICATION_TRUST_REFUSED', file=sys.stderr); return 2


if __name__ == '__main__':
    raise SystemExit(main())
