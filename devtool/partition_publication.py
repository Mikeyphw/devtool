"""Prior-base admission for the partition ledger reader and public source.

A candidate, package and enrollment marker cannot approve the reader that
validates them. The independently reviewed policy must already exist in the
exact target base; the native delivery route separately observes that base on
its provider. These observations never grant CI, publication or merge approval.
"""
from __future__ import annotations

from importlib.resources import files
from pathlib import Path

from . import milestone_ledger as ledger, milestone_partitions as parts, milestone_roadmap as roadmap
from .native_source_identity import git_bytes

POLICY = 'docs/qualification-history/partition-publication-policy.json'
SCHEMA = 'devtool.partition-publication-policy.v1'
DECISION = 'devtool.partition-publication-observation.v1'
READER = 'native-partition-ledger-v1'
MAX_HISTORY = 256
# The shared carrier is unchanged; native runtime attestation remains mandatory.
# Pin the reader and all directly relevant publication/identity gate modules.
READER_FILES = (
    'milestone_ledger.py', 'milestone_roadmap.py', 'milestone_partitions.py',
    'partition_publication.py', 'native_source_identity.py', 'native_runtime_preflight.py',
    'native_merge_delivery.py', 'reviewed_merge_successor.py', 'delivery_session.py',
    'delivery_github.py', 'delivery_pr_merge.py', 'launcher_v4_package.py',
    'launcher_v4_merge.py', 'launcher_v4_author.py', 'launcher_v4_carrier_author.py',
    'core_cli_schema.json',
)
need = ledger.need


MAX_READER_FILE = 8 * 1024 * 1024


def _reader_inventory(read):
    roster = {}
    for name in READER_FILES:
        raw = read(name)
        need(isinstance(raw, bytes) and 0 < len(raw) <= MAX_READER_FILE,
             'Partition reader module missing or oversized')
        roster[name] = ledger.digest(raw)
    return roadmap.pin({'schema': 'devtool.partition-reader-inventory.v1', 'files': roster})


def reader_sha256():
    package = files('devtool')
    return _reader_inventory(lambda name: package.joinpath(name).read_bytes())


def _runtime_file(runtime, commit, name):
    path = 'devtool/'+name
    raw = git_bytes(runtime, 'ls-tree', '-z', commit, '--', path, offline=True)
    meta, sep, actual = raw.rstrip(b'\0').partition(b'\t')
    fields = meta.split()
    need(raw.count(b'\0') == 1 and sep and actual == path.encode() and len(fields) == 3 and
         fields[:2] == [b'100644', b'blob'], 'Selected runtime partition reader module missing or unsafe')
    blob = fields[2].decode('ascii')
    need(0 < int(_git(runtime, 'cat-file', '-s', blob)) <= MAX_READER_FILE,
         'Selected runtime partition reader module exceeds bound')
    return git_bytes(runtime, 'cat-file', 'blob', blob, offline=True)


def require_runtime_reader(root, binding, runtime, commit):
    """Bind the selected, separately attested runtime to the approved reader.

    Inspect Git blobs; never import candidate-controlled code. Shared Launcher
    wire/schema admission and native runtime attestation remain independent.
    """
    from .launcher_v4_package import merge_binding
    root, runtime = Path(root), Path(runtime)
    m = merge_binding(binding)
    if not applicable(root, m['base_commit'], m['merge_commit']):
        return None
    policy = _policy(root, m['base_commit'], m['merge_commit'], m['repository'], m['base_branch'])
    expected = ledger.decode(policy)['reader_sha256']
    observed = _reader_inventory(lambda name: _runtime_file(runtime, commit, name))
    need(observed == expected, 'Selected runtime partition reader differs from independently reviewed policy')
    return observed


def _git(root, *args):
    return git_bytes(Path(root), *args, offline=True).decode('utf-8').strip()


def _parents(root, commit):
    raw = _git(root, 'cat-file', '-p', commit).split('\n\n', 1)[0].splitlines()
    need(raw and raw[0].startswith('tree '), 'Partition publication requires an exact commit object')
    return [line[7:] for line in raw if line.startswith('parent ')]


def _safe_graph(root):
    need(_git(root, 'rev-parse', '--is-shallow-repository') == 'false', 'Shallow partition publication history refused')
    grafts = Path(_git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'info/grafts'))
    need(not grafts.exists() and not grafts.is_symlink(), 'Grafted partition publication history refused')
    need(not _git(root, 'for-each-ref', '--format=%(refname)', 'refs/replace'), 'Replacement partition publication history refused')


def _historical(root, commit):
    return bool(parts.tree_files(Path(root), commit) or _git(root, 'log', '--full-history', '-1', '--format=%H', commit,
                                                             '--', parts.PREFIX.rstrip('/')))


def applicable(root, base, head):
    """Strict source-object binding for reviewed native publication routes."""
    _safe_graph(root)
    return _historical(root, head) or bool(base and _historical(root, base))


def _local_base_available(root, base):
    # Git's batch protocol distinguishes a genuinely absent object from a
    # failed inventory command. Never convert a command failure or noncommit
    # object into a negative enrollment observation.
    need(isinstance(base, str) and ledger.GIT.fullmatch(base), 'Invalid partition publication base identity')
    raw = git_bytes(root, 'cat-file', '--batch-check=%(objectname) %(objecttype)',
                    offline=True, input_bytes=(base + '\n').encode('ascii'))
    if raw == (base + ' missing\n').encode('ascii'):
        return False
    need(raw == (base + ' commit\n').encode('ascii'), 'Partition publication base is not an exact commit')
    return True


def _session_applicable(root, base, head):
    """A missing pinned object is unknown, never a negative enrollment proof.

    Legacy unpinned sessions retain their source-side checks. A pinned base,
    including an upstream fork base, must be available with complete history.
    """
    _safe_graph(root)
    if _historical(root, head):
        return True
    if base is not None:
        need(_local_base_available(root, base),
             'Partition history requires exact local prior base; obtain the pinned base commit and complete history')
        return _historical(root, base)
    need(not _git(root, 'log', '--all', '--full-history', '-1', '--format=%H',
                  '--', parts.PREFIX.rstrip('/')), 'Partition history requires exact local prior base')
    return False


def _policy(root, base, head, repository, branch):
    old = ledger.git_file(root, base, POLICY)
    need(old is not None and len(old) <= 65536, 'Independent prior-base partition reader policy required')
    need(ledger.git_file(root, head, POLICY) == old, 'Partition reader policy changed in candidate')
    value = ledger.decode(old)
    ledger.fields(value, 'schema repository base_branch reader reader_sha256 review_reference')
    need(value['schema'] == SCHEMA and value['repository'] == repository and
         value['base_branch'] == branch and value['reader'] == READER and
         value['reader_sha256'] == reader_sha256() and ledger.text(value['review_reference']),
         'Unreviewed partition reader or publication identity')
    return old


def _append(root, parent, commit):
    old = parts.tree_files(root, parent)
    new = parts.tree_files(root, commit)
    need(old and new, 'Partition history removed or enrollment transition not independently reviewed')
    def candidate(path, *, optional=False):
        raw = ledger.git_file(root, commit, path)
        need(raw is not None or optional, 'Required partition publication source missing')
        return raw
    return parts.append_review(root, base=parent, head=commit,
        old_raw=ledger.git_file(root, parent, ledger.LEDGER), new_raw=ledger.git_file(root, commit, ledger.LEDGER),
        old_files=old, new_files=new, candidate=candidate, commit_paths=None, committed=True, payload=None)


def _history(root, base, head, policy, *, merges):
    """Check actual commit transitions, not just the final partition projection."""
    if head == base:
        return
    git_bytes(root, 'merge-base', '--is-ancestor', base, head, offline=True)
    commits = _git(root, 'rev-list', '--topo-order', '--reverse', f'--max-count={MAX_HISTORY+1}',
                   head, '^'+base).splitlines()
    need(0 < len(commits) <= MAX_HISTORY, 'Partition publication history exceeds review bound')
    seen = {base}
    for commit in commits:
        parents = _parents(root, commit)
        need(len(parents) in (1, 2) and all(x in seen for x in parents),
             'Unreviewed partition publication ancestry')
        need(ledger.git_file(root, commit, POLICY) == policy, 'Partition reader policy drift within history')
        if len(parents) == 1:
            _append(root, parents[0], commit)
        else:
            need(merges, 'Partitioned merge requires reviewed merge publication route')
            a, b, c = (parts.tree_files(root, x) for x in (*parents, commit))
            extra = set(c) - (set(a) | set(b))
            parts.merge_review(root, *parents, commit, require_new_record=bool(extra), publication_reviewed=True)
        seen.add(commit)
    need(head in seen, 'Incomplete partition publication history')


def _decision(root, base, head, policy, mode, result):
    return {**result, 'schema': DECISION, 'source_continuity': True, 'partitioned': True,
            'base_commit': base, 'head_commit': head, 'head_tree': _git(root, 'rev-parse', head+'^{tree}'),
            'reader_sha256': reader_sha256(), 'policy_sha256': ledger.digest(policy), 'mode': mode,
            'acceptance_verified': False, 'qualification_verified': False, 'publication_authorized': False}


def reviewed_merge(root, binding):
    """Admit only the exact native two-parent source under a prior-base policy."""
    from .launcher_v4_package import merge_binding, MERGE_SUCCESSOR_SCHEMA
    root = Path(root)
    m = merge_binding(binding)
    base, upstream, head = (m[x+'_commit'] for x in ('base', 'upstream', 'merge'))
    if not any(applicable(root, None, x) for x in (base, upstream, head)):
        return None
    _safe_graph(root)
    need(_parents(root, head) == [base, upstream], 'Partition publication merge parent order differs')
    for name in ('base', 'upstream', 'merge'):
        need(_git(root, 'rev-parse', m[name+'_commit']+'^{tree}') == m[name+'_tree'],
             'Partition publication tree binding differs')
    policy = _policy(root, base, head, m['repository'], m['base_branch'])
    common = _git(root, 'merge-base', '--all', base, upstream).splitlines()
    need(len(common) == 1 and ledger.git_file(root, common[0], POLICY) == policy,
         'Partition reader policy must predate both publication lanes')
    need(parts.tree_files(root, common[0]), 'Partition publication requires prior reviewed enrollment')
    _history(root, common[0], base, policy, merges=True)
    _history(root, common[0], upstream, policy, merges=True)
    successor = m['schema'] == MERGE_SUCCESSOR_SCHEMA
    result = parts.merge_review(root, base, upstream, head, require_new_record=successor,
                                publication_reviewed=True)
    need(result is not None, 'Partition publication history missing')
    if not successor:
        need(set(parts.pins(parts.tree_files(root, head))) - set(parts.pins(parts.tree_files(root, base))),
             'Partition publication must include new source evidence')
    return _decision(root, base, head, policy, 'REVIEWED_SUCCESSOR' if successor else 'REVIEWED_MERGE', result)


def session_review(record, *, observed_base_sha=None):
    """Native mutation gate. Ordinary private apply/session creation is unchanged."""
    root = Path(record['repo_root'])
    base, head = record.get('base_sha'), record['head_sha']
    if observed_base_sha is not None:
        need(base in (None, observed_base_sha), 'Partition publication provider base differs from pinned base')
    # A fresh provider tip may prove a legacy base, but cannot create a
    # missing independent partition pin or authorize enrollment.
    effective_base = observed_base_sha if observed_base_sha is not None else base
    if not _session_applicable(root, effective_base, head):
        return None
    need(isinstance(base, str) and ledger.GIT.fullmatch(base) and base != head and
         record.get('base_repository', record['repository']) == record['repository'],
         'Partition publication requires exact same-repository prior base')
    need(_local_base_available(root, base), 'Partition history requires exact local prior base')
    if record.get('reviewed_merge') is not None:
        m = record['reviewed_merge']
        need(m['base_commit'] == base and m['merge_commit'] == head and m['repository'] == record['repository'] and
             m['base_branch'] == record['base'] and m['branch'] == record['head'],
             'Partition publication session identity differs')
        return reviewed_merge(root, m)
    _safe_graph(root)
    policy = _policy(root, base, head, record['repository'], record['base'])
    if not parts.tree_files(root, base):
        need(_parents(root, head) == [base] and set(parts.tree_files(root, head)) == {parts.MARKER} and
             _git(root, 'rev-parse', 'HEAD') == head, 'Partition enrollment must be a separate native successor')
        result = ledger.check(root, base=base, committed=True)
        need(result and result.get('partitioned') is True, 'Partition enrollment not verified')
        return _decision(root, base, head, policy, 'ENROLLMENT', result)
    _history(root, base, head, policy, merges=False)
    result = ledger.roadmap_plan(root, commit=head)
    need(result.get('partitioned') is True, 'Partition publication removed enrollment')
    return _decision(root, base, head, policy, 'LINEAR_APPEND', {'ledger_sha256': result['ledger_sha256']})
