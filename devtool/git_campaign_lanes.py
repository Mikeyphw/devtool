"""QRE38-HF02: same-repository subject for the existing Git campaign store.

Capture already registered clean worktrees and completed native increments.
No apply, branch creation/reset, dispatch, qualification or acceptance authority.
A journaled private-ref CAS is independent of the native apply transaction.
Recovery observes refs; it never repeats a native mutation or a ref update.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from copy import deepcopy
import os
from pathlib import Path
import re
import stat
import subprocess
from uuid import uuid4

from . import git_campaign as campaign, host_file_lock, milestone_ledger as ledger
from . import native_runtime_preflight as preflight
from .native_repository import identity
from .native_source_identity import separate
from .repository_identity import build_repository_identity
from .single_run import SingleRunLock

SCHEMA = 2
LINKED_SCHEMA = 3
SUBJECT = 'same-repository'
LIMIT = 4 * 1024 * 1024
MAX_LANES = 64
MAX_GENERATIONS = 256
MAX_TRANSITIONS = 1024
ZERO = '0' * 40
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z')


def need(condition, message):
    if not condition:
        raise campaign.GitCampaignError(message)


def identifier(value):
    need(isinstance(value, str) and ID.fullmatch(value) and '..' not in value
         and not value.endswith(('.', '.lock')), 'Invalid exact campaign/lane id')
    return value


def fields(value, names):
    need(isinstance(value, dict) and set(value) == set(names.split()), 'Invalid lane record fields')


def pin(value):
    return campaign._digest(value)


def sealed(value):
    return {**value, 'digest': pin(value)}


def verified(value):
    need(isinstance(value, dict) and value.get('digest') == pin({k: v for k, v in value.items() if k != 'digest'}),
         'Campaign lane state digest mismatch')
    return value


def _git(root, *args, input_text=None, allowed=(0,)):
    env = preflight._git_env()
    env.update(GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='')
    try:
        result = subprocess.run([preflight._trusted_git_binary(), '-c', 'core.fsmonitor=false',
                                 '-c', 'core.hooksPath=/dev/null', '-C', str(root), *args],
                                env=env, input=input_text, capture_output=True, text=True,
                                encoding='utf-8', errors='surrogateescape', timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise campaign.GitCampaignError('Lane Git operation unavailable') from exc
    need(result.returncode in allowed, 'Lane Git operation refused: ' + ' '.join(args[:2]))
    return result.stdout if result.returncode == 0 else ''


def _path_safe(path):
    need(path.is_absolute() and not any(p.is_symlink() for p in (path, *path.parents)),
         'Unsafe campaign state path')
    return path


def _read(path, optional=False):
    _path_safe(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    except FileNotFoundError:
        if optional:
            return None
        raise campaign.GitCampaignError('Campaign record missing') from None
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        need(stat.S_ISREG(before.st_mode) and before.st_size <= LIMIT, 'Unsafe or oversized campaign record')
        raw = stream.read(LIMIT + 1)
        after = os.fstat(stream.fileno())
        need(len(raw) == before.st_size and (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
             (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'Campaign record changed during read')
    try:
        return verified(ledger.decode(raw))
    except ledger.LedgerError as exc:
        raise campaign.GitCampaignError('Malformed campaign record') from exc


def _sync_dir(path):
    if os.name == 'posix':
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write(path, value):
    _path_safe(path)
    raw = campaign._canonical(value).encode('utf-8') + b'\n'
    need(len(raw) <= LIMIT, 'Campaign state exceeds bounded retention; review before advancing')
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent = os.fstat(directory)
        need(parent.st_uid == os.geteuid() and not parent.st_mode & 0o022,
             'Campaign state directory is not privately controlled')
        temp = '.lane-' + uuid4().hex
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            owned = os.fstat(fd)

            def owns_temp():
                try:
                    current = os.stat(temp, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    return False
                return (stat.S_ISREG(current.st_mode) and current.st_nlink == 1 and
                        (current.st_dev, current.st_ino, current.st_uid) ==
                        (owned.st_dev, owned.st_ino, owned.st_uid))

            try:
                with os.fdopen(fd, 'wb', closefd=False) as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                need(owns_temp(), 'Campaign temporary state ownership changed')
                os.replace(temp, path.name, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            finally:
                # Only the exclusive file created by this invocation can be
                # cleaned. A substituted inode, symlink or foreign hardlink
                # is not ours. Keep the original fd alive through this check.
                if owns_temp():
                    os.unlink(temp, dir_fd=directory)
        finally:
            os.close(fd)
    finally:
        os.close(directory)


@contextmanager
def campaign_lock(cid):
    """Serialize state publication with legacy campaign creation in this store."""
    folder = _path_safe(campaign.campaign_root(cid).absolute())
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = _path_safe(folder / 'campaign.lock')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'r+') as stream:
        need(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), 'Unsafe campaign lock')
        host_file_lock.flock(stream.fileno(), host_file_lock.LOCK_EX | host_file_lock.LOCK_NB)
        try:
            yield
        finally:
            host_file_lock.flock(stream.fileno(), host_file_lock.LOCK_UN)


def _pending(cid):
    return campaign.campaign_root(cid) / 'lane-pending.json'


def _worktree(root, *, clean=True):
    # The canonical native identity rejects non-GitHub origins, dirty/hidden
    # index state, detached heads and unsafe checkout paths.
    source = identity(Path(root), clean=clean)
    root = Path(source['root'])
    repo = build_repository_identity(root)
    common = Path(_git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()).resolve(strict=True)
    admin = Path(_git(root, 'rev-parse', '--absolute-git-dir').strip()).resolve(strict=True)
    # Cross-check the shared identity helper against the native trusted Git
    # environment. Ambient GIT_DIR/GIT_WORK_TREE must not alias two clones.
    import hashlib
    common_stat = common.stat()
    common_pin = hashlib.sha256(f'{common_stat.st_dev}:{common_stat.st_ino}'.encode()).hexdigest()
    origin_pin = hashlib.sha256(_git(root, 'config', '--get', 'remote.origin.url').strip().encode()).hexdigest()
    need(common.is_dir() and repo.git_root == str(root) and repo.git_common_dir == str(common) and
         repo.git_common_fingerprint == common_pin and repo.git_remote_fingerprint == origin_pin,
         'Git common directory or remote identity differs from trusted Git')
    st = admin.stat()
    records = _git(root, 'worktree', 'list', '--porcelain', '-z').split('\0\0')
    expected = {'worktree ' + str(root), 'HEAD ' + source['source_sha'], 'branch refs/heads/' + source['branch']}
    matches = [row.split('\0') for row in records if ('worktree ' + str(root)) in row.split('\0')]
    need(len(matches) == 1 and expected <= set(matches[0]) and
         not any(x.startswith(('prunable', 'locked', 'bare', 'detached')) for x in matches[0]),
         'Worktree registration is missing, locked or ambiguous')
    return {**source, 'git_common_dir': str(common), 'common_fingerprint': repo.git_common_fingerprint,
            'remote_fingerprint': repo.git_remote_fingerprint, 'checkout_fingerprint': repo.fingerprint,
            'git_dir': str(admin), 'admin_fingerprint': pin([st.st_dev, st.st_ino])}


def _binding(row):
    return {k: v for k, v in row.items() if k not in ('source_sha', 'source_tree')}


def _same_repo(a, b):
    return all(a[k] == b[k] for k in ('repository', 'git_common_dir', 'common_fingerprint', 'remote_fingerprint'))


def _scope(value):
    fields(value, 'known reads writes resources')
    need(type(value['known']) is bool, 'Invalid scope knowledge flag')
    for key in ('reads', 'writes', 'resources'):
        rows = value[key]
        need(isinstance(rows, list) and len(rows) <= 512 and all(ledger.safe_path(x) for x in rows)
             and len(set(rows)) == len(rows), 'Unsafe or duplicate lane scope')
    need(value['known'] or not any(value[k] for k in ('reads', 'writes', 'resources')),
         'Unknown scope cannot claim proven inputs')
    return {**value, **{k: sorted(value[k]) for k in ('reads', 'writes', 'resources')}}


def _increments(milestones, value):
    """Explicit planned many-to-many mapping, never shared qualification credit.

    Native cumulative package milestone IDs stay unique and ordered. Distinct
    increment IDs can implement parts of one tracked roadmap requirement, or
    one increment can address several requirements. The approved plan binds
    the mapping; the actual receipt only establishes its native increment.
    """
    if value is None:
        value = [{'id': mid, 'native_milestone': mid, 'milestones': [mid]} for mid in milestones]
    need(isinstance(value, list) and 0 < len(value) < MAX_GENERATIONS, 'Invalid planned increment roster')
    ids, native_ids, covered = set(), set(), set()
    for row in value:
        fields(row, 'id native_milestone milestones')
        inc = identifier(row['id']); native = identifier(row['native_milestone'])
        mids = row['milestones']
        need(inc.casefold() not in ids and native.casefold() not in native_ids and
             isinstance(mids, list) and 0 < len(mids) <= 128 and len(set(mids)) == len(mids) and
             all(mid in milestones for mid in mids), 'Duplicate, foreign or invalid planned increment')
        ids.add(inc.casefold()); native_ids.add(native.casefold()); covered.update(mids)
    need(covered == set(milestones), 'Planned increments drop tracked milestone obligations')
    return deepcopy(value)


def plan(primary, campaign_id, lanes):
    """Read-only, exact reviewed ledger subset and existing worktree roster."""
    cid = identifier(campaign_id)
    base = _worktree(primary)
    roadmap = ledger.roadmap_plan(Path(base['root']), commit=base['source_sha'])
    need(isinstance(lanes, list) and 0 < len(lanes) <= MAX_LANES, 'Invalid lane inventory')
    definitions = roadmap['definitions']
    eligible = {x['id'] for x in roadmap['ready']} | {x['id'] for x in roadmap['blocked']}
    seen_ids, seen_roots, seen_branches, seen_milestones = set(), {base['root']}, {base['branch'].casefold()}, {}
    rows = []
    for item in lanes:
        need(isinstance(item, dict) and set(item) in ({'id', 'root', 'milestones', 'scope'},
              {'id', 'root', 'milestones', 'scope', 'increments'}), 'Invalid lane plan fields')
        lid = identifier(item['id'])
        work = _worktree(item['root'])
        need(lid.casefold() not in seen_ids and work['root'] not in seen_roots and
             work['branch'].casefold() not in seen_branches and _same_repo(base, work) and
             separate(Path(base['root']), Path(work['root'])) and all(separate(Path(r), Path(work['root'])) for r in seen_roots),
             'Duplicate, overlapping or foreign lane worktree')
        need((work['source_sha'], work['source_tree']) == (base['source_sha'], base['source_tree']), 'Lane is not at exact campaign base')
        mids = item['milestones']
        need(isinstance(mids, list) and 0 < len(mids) <= 128 and all(isinstance(m, str) and m in definitions and m in eligible for m in mids)
             and len(set(mids)) == len(mids), 'Unreviewed, settled, duplicate or missing lane milestone')
        explicit = 'increments' in item
        need(all(mid not in seen_milestones or explicit and seen_milestones[mid] for mid in mids),
             'Shared lane milestone requires explicit increment mappings in every lane')
        incs = _increments(mids, item.get('increments'))
        seen_ids.add(lid.casefold()); seen_roots.add(work['root']); seen_branches.add(work['branch'].casefold())
        seen_milestones.update({mid: explicit for mid in mids})
        rows.append({'id': lid, 'worktree': work, 'milestones': mids, 'scope': _scope(item['scope']),
                     'increments': incs, 'definitions': {m: definitions[m] for m in mids}})
    return sealed({'schema': 'devtool.git-campaign-lane-plan.v1', 'campaign_id': cid,
                   'primary': base, 'roadmap_sha256': roadmap['ledger_sha256'], 'roadmap_plan_sha256': roadmap['plan_sha256'],
                   'lanes': sorted(rows, key=lambda r: r['id']), 'dispatch_authorized': False,
                   'qualification_verified': False})


def _ref(cid, lid, suffix):
    return f'refs/devtool/campaigns/{identifier(cid)}/lanes/{identifier(lid)}/{suffix}'


def _refs(state):
    if state is None:
        return {}
    cid = identifier(state['campaign_id'])
    refs = {f'refs/devtool/campaigns/{cid}/primary/base': state['primary']['source_sha']}
    for lane in state['lanes']:
        lid = identifier(lane['id'])
        generations = lane['generations']
        need(0 < len(generations) <= MAX_GENERATIONS, 'Invalid lane generation roster')
        for i, g in enumerate(generations):
            verified(g)
            need(g['generation'] == i and g['lane_id'] == lid and g['campaign_id'] == cid and
                 (i == 0 or g['parent_digest'] == generations[i-1]['digest']), 'Lane generation lineage mismatch')
            refs[_ref(cid, lid, f'generations/{i}')] = g['commit']
        refs[_ref(cid, lid, 'base')] = generations[0]['commit']
        refs[_ref(cid, lid, 'tip')] = generations[-1]['commit']
    need(all(isinstance(x, str) and ledger.GIT.fullmatch(x) and x != ZERO for x in refs.values()), 'Invalid campaign Git object pin')
    return refs


def _actual_ref(root, ref):
    need(not _git(root, 'symbolic-ref', '-q', ref, allowed=(0, 1)), 'Symbolic private campaign ref refused')
    return _git(root, 'rev-parse', '--verify', '--quiet', ref, allowed=(0, 1)).strip() or ZERO


def _ref_match(root, refs):
    return all(_actual_ref(root, r) == v for r, v in refs.items())


def _validate_state(cid, value):
    verified(value)
    linked = value.get('schema_version') == LINKED_SCHEMA
    fields(value, 'schema_version kind subject_kind campaign_id primary roadmap_sha256 roadmap_plan_sha256 lanes revision previous_digest automatic_push digest'
           + (' predecessor_plan_sha256' if linked else ''))
    if linked:
        need(isinstance(value['predecessor_plan_sha256'], str) and ledger.SHA.fullmatch(value['predecessor_plan_sha256']),
             'Invalid linked campaign predecessor pin')
    need(value['schema_version'] in (SCHEMA, LINKED_SCHEMA) and value['kind'] == 'devtool.git-campaign' and
         value['subject_kind'] == SUBJECT and value['campaign_id'] == cid and value['automatic_push'] is False,
         'Not the exact same-repository campaign')
    need(type(value['revision']) is int and value['revision'] >= 0 and
         isinstance(value['lanes'], list) and 0 < len(value['lanes']) <= MAX_LANES,
         'Invalid campaign revision or lane inventory')
    seen = set()
    count = 0
    for lane in value['lanes']:
        fields(lane, 'id worktree milestones scope increments definitions generations')
        lid = identifier(lane['id'])
        need(lid.casefold() not in seen, 'Duplicate campaign lane identity')
        seen.add(lid.casefold())
        need(_same_repo(value['primary'], lane['worktree']) and
             lane['worktree']['source_sha'] == value['primary']['source_sha'] and
             lane['worktree']['source_tree'] == value['primary']['source_tree'], 'Lane base identity mismatch')
        _scope(lane['scope'])
        milestones, generations = lane['milestones'], lane['generations']
        need(isinstance(milestones, list) and 0 < len(milestones) <= 128 and
             len(milestones) == len(set(milestones)) and set(milestones) == set(lane['definitions']) and
             isinstance(generations, list) and 0 < len(generations) <= len(lane['increments']) + 1,
             'Invalid lane roadmap or generation roster')
        need(_increments(milestones, lane['increments']) == lane['increments'], 'Invalid retained increment mapping')
        count += len(generations) - 1
        for i, gen in enumerate(generations):
            fields(gen, 'campaign_id lane_id generation parent_digest commit tree milestone increment_id planned_milestones native changes digest')
            need(isinstance(gen['tree'], str) and ledger.GIT.fullmatch(gen['tree']), 'Invalid generation tree')
            if i == 0:
                need(gen['parent_digest'] == '' and gen['milestone'] is None and gen['increment_id'] is None and not gen['planned_milestones'] and gen['native'] is None and not gen['changes'] and
                     gen['commit'] == value['primary']['source_sha'] and gen['tree'] == value['primary']['source_tree'],
                     'Invalid base lane generation')
            else:
                fields(gen['native'], 'package_sha256 receipt execution_note_sha256 validation_run_ids')
                receipt = gen['native']['receipt']
                planned = lane['increments'][i - 1]
                need(gen['milestone'] == planned['native_milestone'] == receipt['milestone'] and
                     gen['increment_id'] == planned['id'] and gen['planned_milestones'] == planned['milestones'] and
                     gen['commit'] == receipt['commit'] and gen['tree'] == receipt['tree'] and
                     receipt['source_commit'] == generations[i - 1]['commit'], 'Lane native receipt lineage mismatch')
    need(count == value['revision'], 'Campaign revision does not equal retained increments')
    _refs(value)
    return value


def _state(cid, optional=False):
    value = _read(campaign.campaign_path(cid), optional)
    return None if value is None else _validate_state(cid, value)


def _validate_transition(old, new):
    _validate_state(new['campaign_id'], new)
    if old is None:
        need(new['revision'] == 0 and new['previous_digest'] == '', 'Invalid initial campaign transition')
        return
    need(new['revision'] == old['revision'] + 1 and new['previous_digest'] == old['digest'], 'Stale campaign transition')
    projection = deepcopy(new)
    added = [row for row, prior in zip(projection['lanes'], old['lanes'], strict=True)
             if row['generations'] != prior['generations']]
    need(len(added) == 1, 'Only one lane may advance per transition')
    added[0]['generations'].pop()
    projection.update(revision=old['revision'], previous_digest=old['previous_digest'], digest=old['digest'])
    need(projection == old, 'Campaign transition rewrites retained state')


def _verify_git_generations(root, state):
    for lane in state['lanes']:
        prior = None
        for gen in lane['generations']:
            need(_git(root, 'rev-parse', '--verify', gen['commit'] + '^{commit}').strip() == gen['commit'] and
                 _git(root, 'rev-parse', '--verify', gen['commit'] + '^{tree}').strip() == gen['tree'],
                 'Retained lane commit/tree missing or changed')
            if prior is not None:
                need(_git(root, 'rev-list', '--parents', '-n', '1', gen['commit']).strip() == gen['commit'] + ' ' + prior['commit'],
                     'Retained lane Git ancestry differs')
            prior = gen


def _archive(cid, journal):
    archive = _pending(cid).with_name('lane-transition-' + journal['digest'] + '.json')
    need(not archive.exists(), 'Transition already archived')
    os.replace(_pending(cid), archive)
    _sync_dir(archive.parent)


def _transition(root, old, new, *, checked_worktrees):
    cid = new['campaign_id']
    _validate_transition(old, new)
    _verify_git_generations(root, new)
    prior, later = _refs(old), _refs(new)
    before = {ref: prior.get(ref, ZERO) for ref in later}
    need(prior.keys() <= later.keys() and _ref_match(root, before), 'Private ref baseline changed')
    journal = sealed({'schema': 'devtool.git-campaign-lane-transition.v1', 'campaign_id': cid,
                      'transition_id': uuid4().hex, 'old': old, 'next': new})
    need(not _pending(cid).exists(), 'Pending lane transition requires reconciliation')
    need(sum(1 for _ in campaign.campaign_root(cid).glob('lane-transition-*.json')) < MAX_TRANSITIONS,
         'Campaign journal retention limit; reviewed continuation required')
    _write(_pending(cid), journal)
    # One Git ref transaction, including verifies of unchanged lane refs.
    commands = ['start']
    for work in checked_worktrees:
        ref = 'refs/heads/' + work['branch']
        need(_actual_ref(root, ref) == work['source_sha'], 'Branch drift before campaign ref update')
        commands.extend(['option no-deref', f'verify {ref} {work["source_sha"]}'])
    for ref, value in sorted(later.items()):
        commands.extend(['option no-deref', f'update {ref} {value} {before[ref]}' if value != before[ref]
                         else f'verify {ref} {value}'])
    commands.extend(['prepare', 'commit', ''])
    _git(root, 'update-ref', '--stdin', input_text='\n'.join(commands))
    need(_ref_match(root, later), 'Campaign ref readback differs; reconcile without replay')
    _write(campaign.campaign_path(cid), new)
    need(_state(cid) == new, 'Campaign state readback differs')
    _archive(cid, journal)
    return new


def _quiet_native(root):
    from .native_interruption import _inspect
    from .native_interfaces import execution_inventory
    overlay, pending = _inspect(root)
    run = execution_inventory(root)
    need(not overlay['active_transactions'] and not pending and run['validation_session_id'] is None and
         not run['reservations'] and all(x.get('status') in ('succeeded', 'failed', 'cancelled', 'blocked', 'skipped') for x in run['runs']),
         'Unresolved native state; reconcile before recording a lane')


def _native_lock(root):
    return SingleRunLock(Path(root), command='git-campaign-lane-checkpoint', run_id=uuid4().hex)


def start(primary, campaign_id, lanes, *, plan_sha256, approved=False):
    cid = identifier(campaign_id)
    need(approved is True, 'Explicit campaign registration approval required')
    initial = plan(primary, cid, lanes)
    need(initial['digest'] == plan_sha256, 'Lane plan digest changed')
    with campaign_lock(cid), ExitStack() as locks:
        from .git_campaign_successor import require_registration
        predecessor = require_registration(cid, initial)
        need(not campaign.campaign_path(cid).exists() and not _pending(cid).exists(), 'Campaign already exists or requires recovery')
        for root in sorted([initial['primary']['root'], *(x['worktree']['root'] for x in initial['lanes'])]):
            _quiet_native(Path(root))
            locks.enter_context(_native_lock(root))
        need(plan(primary, cid, lanes) == initial, 'Lane worktree or roadmap changed during registration')
        rows = []
        for lane in initial['lanes']:
            work = lane['worktree']
            gen = sealed({'campaign_id': cid, 'lane_id': lane['id'], 'generation': 0, 'parent_digest': '',
                          'commit': work['source_sha'], 'tree': work['source_tree'], 'milestone': None,
                          'increment_id': None, 'planned_milestones': [], 'native': None, 'changes': []})
            rows.append({**lane, 'generations': [gen]})
        result = sealed({'schema_version': LINKED_SCHEMA if predecessor else SCHEMA,
                         **({'predecessor_plan_sha256': predecessor['digest']} if predecessor else {}),
                         'kind': 'devtool.git-campaign', 'subject_kind': SUBJECT,
                         'campaign_id': cid, 'primary': initial['primary'], 'roadmap_sha256': initial['roadmap_sha256'],
                         'roadmap_plan_sha256': initial['roadmap_plan_sha256'], 'lanes': rows, 'revision': 0,
                         'previous_digest': '', 'automatic_push': False})
        return _transition(Path(initial['primary']['root']), None, result,
                           checked_worktrees=[initial['primary'], *(row['worktree'] for row in initial['lanes'])])


def _lane(state, lane_id):
    rows = [row for row in state['lanes'] if row['id'] == identifier(lane_id)]
    need(len(rows) == 1, 'Lane not registered')
    return rows[0]


def inspect(campaign_id):
    """Read-only source/refs observation, not acceptance or replay permission."""
    cid = identifier(campaign_id)
    journal = _read(_pending(cid), optional=True)
    from .git_campaign_successor import _read_link, _incoming, _outgoing
    incoming = _read_link(_incoming(cid)); outgoing = _read_link(_outgoing(cid))
    linkage = {**({'predecessor_plan': incoming} if incoming else {}),
               **({'successor_plan': outgoing} if outgoing else {})}
    pending = journal is not None
    state = _state(cid, optional=pending or incoming is not None)
    if state is None:
        return {**linkage, 'state': None, 'pending': True, 'journal_sha256': journal['digest'] if pending else None,
                'dispatch_authorized': False, 'acceptance_verified': False, 'replay_authorized': False}
    root = Path(state['primary']['root'])
    _verify_git_generations(root, state)
    actual = _worktree(root, clean=False)
    need(_binding(actual) == _binding(state['primary']), 'Primary checkout identity drift')
    rows = []
    for lane in state['lanes']:
        observed = _worktree(lane['worktree']['root'], clean=False)
        tip = lane['generations'][-1]
        rows.append({'id': lane['id'], 'generation': tip['generation'], 'commit': tip['commit'],
                     'checkout_matches': _binding(observed) == _binding(lane['worktree']),
                     'head_matches': observed['source_sha'] == tip['commit'], 'tree_matches': observed['source_tree'] == tip['tree']})
    return {**linkage, 'state': state, 'lanes': rows, 'refs_match': _ref_match(root, _refs(state)), 'pending': pending,
            'journal_sha256': journal['digest'] if pending else None, 'primary_matches': actual == state['primary'], 'dispatch_authorized': False, 'acceptance_verified': False,
            'replay_authorized': False}


def _changed_inventory(root, before, after):
    """Exact path, blob, mode and gitlink changes; renames stay delete/add."""
    raw = _git(root, 'diff', '--raw', '--no-abbrev', '--no-renames', '-z', before, after, '--')
    values = raw.rstrip('\0').split('\0') if raw else []
    need(len(values) % 2 == 0 and len(values) <= 8192, 'Invalid or oversized lane change inventory')
    result = []
    for meta, path in zip(values[::2], values[1::2], strict=True):
        parts = meta.removeprefix(':').split()
        need(len(parts) == 5 and ledger.safe_path(path) and
             all(re.fullmatch(r'[0-7]{6}', x) for x in parts[:2]) and
             all(ledger.GIT.fullmatch(x) for x in parts[2:4]) and parts[4] in ('A', 'D', 'M', 'T'),
             'Unreviewable Git lane change')
        result.append(dict(zip(('old_mode', 'new_mode', 'old_blob', 'new_blob', 'status'), parts, strict=True), path=path))
    return result


def checkpoint(campaign_id, lane_id, *, expected_revision, expected_generation, state_sha256,
               package_path, package_sha256, approved=False):
    """Record exactly one previously completed native apply; never execute it."""
    cid = identifier(campaign_id)
    need(approved is True, 'Explicit lane checkpoint approval required')
    with campaign_lock(cid):
        from . import git_campaign_execution as execution
        pending = _read(execution._pending(cid), optional=True)
        need(not pending or pending.get('schema') != execution.WAVE, 'Pending wave requires wave reconciliation')
        return _checkpoint_locked(cid, lane_id, expected_revision=expected_revision,
            expected_generation=expected_generation, state_sha256=state_sha256,
            package_path=package_path, package_sha256=package_sha256)


def _checkpoint_locked(cid, lane_id, *, expected_revision, expected_generation, state_sha256,
                       package_path, package_sha256):
    """Existing native receipt checkpoint, called under the campaign lock."""
    from . import launcher_v4_package as packages, launcher_v4_owner_adoption as adoption
    from .launcher_v4_cumulative import native_receipt
    from .delivery_session import inventory
    from .artifacts import load_history
    need(not _pending(cid).exists(), 'Pending lane transition requires reconciliation')
    old = _state(cid)
    from .git_campaign_integration import require_lane_advance
    require_lane_advance(cid, old)
    lane = _lane(old, lane_id)
    tip = lane['generations'][-1]
    need(old['digest'] == state_sha256 and type(expected_revision) is int and old['revision'] == expected_revision and
         type(expected_generation) is int and tip['generation'] == expected_generation, 'Stale lane generation or campaign revision')
    need(len(lane['generations']) < MAX_GENERATIONS, 'Lane generation retention limit')
    primary = Path(old['primary']['root']); root = Path(lane['worktree']['root'])
    need(_worktree(primary) == old['primary'], 'Primary base drift; review a new integration generation')
    work = _worktree(root)
    need(_binding(work) == _binding(lane['worktree']) and _same_repo(old['primary'], work), 'Lane checkout identity drift')
    need(work['source_sha'] != tip['commit'], 'No new lane increment; no replay')
    package = packages.load(Path(package_path), package_sha256)
    obs = adoption.observe(root, package)
    receipt = obs['receipt']
    index = tip['generation']
    need(index < len(lane['increments']), 'No next planned increment')
    planned = lane['increments'][index]
    need(receipt['milestone'] == planned['native_milestone'] and
         receipt['source_commit'] == tip['commit'] and receipt['commit'] == work['source_sha'] and
         receipt['tree'] == work['source_tree'], 'Native receipt not the exact next planned lane increment')
    need(_git(root, 'rev-list', '--parents', '-n', '1', receipt['commit']).strip() == receipt['commit'] + ' ' + tip['commit'],
         'Lane increment must be a direct child of the retained tip')
    for other in old['lanes']:
        for gen in other['generations'][1:]:
            need(all(gen['native']['receipt'][k] != receipt[k] for k in ('session_id', 'history_id', 'transaction_id', 'operation_id')),
                 'Native receipt identity already recorded in a campaign lane')
    changed = _changed_inventory(root, tip['commit'], receipt['commit'])
    if lane['scope']['known']:
        need(all(ledger.safe_path(path) and any(path == scope or path.startswith(scope + '/') for scope in lane['scope']['writes'])
                 for path in (item['path'] for item in changed)), 'Actual lane write exceeds claimed scope')
    with ExitStack() as locks:
        for current in sorted((root, primary)):
            _quiet_native(current)
            locks.enter_context(_native_lock(current))
        need(_worktree(primary) == old['primary'] and _worktree(root) == work, 'Source changed before checkpoint')
        need(native_receipt(root, package, adoption.expected_entry(package, work['source_sha']), inventory(root),
                            load_history(root, strict=True)) == receipt, 'Native receipt changed before checkpoint')
        note, runs = campaign._execution_note_identity(root, work['source_sha'])
        new = deepcopy(old); new.pop('digest')
        new['revision'] += 1; new['previous_digest'] = old['digest']
        _lane(new, lane_id)['generations'].append(sealed({'campaign_id': cid, 'lane_id': lane_id,
            'generation': index + 1, 'parent_digest': tip['digest'], 'commit': work['source_sha'], 'tree': work['source_tree'],
            'milestone': receipt['milestone'], 'increment_id': planned['id'], 'planned_milestones': planned['milestones'],
            'native': {'package_sha256': package_sha256, 'receipt': receipt,
                'execution_note_sha256': note, 'validation_run_ids': runs}, 'changes': changed}))
        return _transition(primary, old, sealed(new), checked_worktrees=[old['primary'], work])


def reconcile(campaign_id, *, journal_sha256, approved=False):
    """Finalize only an observed complete ref transaction, or archive no-effect intent."""
    cid = identifier(campaign_id)
    need(approved is True, 'Explicit lane reconciliation approval required')
    with campaign_lock(cid):
        journal = _read(_pending(cid))
        fields(journal, 'schema campaign_id transition_id old next digest')
        need(journal['schema'] == 'devtool.git-campaign-lane-transition.v1' and journal['campaign_id'] == cid and
             journal['digest'] == journal_sha256, 'Wrong lane reconciliation journal')
        new = verified(journal['next']); old = _state(cid, optional=True)
        from .git_campaign_successor import require_current
        require_current(cid, new)
        prior_state = journal['old']
        if prior_state is not None:
            _validate_state(cid, prior_state)
        _validate_transition(prior_state, new)
        need(new['campaign_id'] == cid and (old == prior_state or old == new), 'Unrelated campaign revision')
        root = Path(new['primary']['root'])
        need(_binding(_worktree(root, clean=False)) == _binding(new['primary']), 'Primary identity drift during recovery')
        _quiet_native(root)
        with _native_lock(root):
            _verify_git_generations(root, new)
            later = _refs(new)
            if _ref_match(root, later):
                if old != new:
                    _write(campaign.campaign_path(cid), new)
                need(_state(cid) == new, 'Recovered state readback mismatch')
                result = 'OBSERVED_COMMITTED_REFS'
            else:
                prior = _refs(prior_state)
                need(old == prior_state and
                     _ref_match(root, {ref: prior.get(ref, ZERO) for ref in later}),
                     'Mixed or divergent private refs; manual reconciliation required')
                result = 'OBSERVED_NO_REF_EFFECT'
            _archive(cid, journal)
            return {'status': result, 'journal_sha256': journal_sha256, 'replay_authorized': False,
                    'native_mutation_performed': False}
