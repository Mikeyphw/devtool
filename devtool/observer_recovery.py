"""Native proof for interrupted, observation-only delivery CI RUNs.

Only the native CLI records dispatch semantics. A session being resumable, a
matching top-level command, or an ambient RUN id alone proves nothing. The
recovery caller must still authorize the exact plan under the native locks.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import subprocess

from . import delivery_session as ds
from .execution_identity import command_digest, validate as validate_identity
from .native_repository import identity
from .native_refusal import ClassifiedRefusal
from .preallocation_recovery import _no_other_effects

SCHEMA = 'devtool.ci-observer-dispatch.v1'
HEX32 = re.compile(r'[0-9a-f]{32}\Z')
HEX64 = re.compile(r'[0-9a-f]{64}\Z')
CI_STATES = {"OBSERVED_ONLY", "WAITING_REGISTRATION", "CHECKS_RUNNING", "CHECKS_FAILED",
             "REQUIRED_CHECKS_PASSED", "BLOCKED_AMBIGUOUS", "CHECKS_EVIDENCE_PENDING",
             "REGISTRATION_TIMED_OUT", "BLOCKED_CONDITIONAL", "BLOCKED_TRIGGER",
             "DISPATCH_UNCORRELATED", "BRANCH_RULES_UNVERIFIED", "REGISTRATION_PROVIDER_UNAVAILABLE"}
TERMINAL = {'succeeded', 'failed', 'cancelled', 'blocked', 'skipped', 'interrupted'}
# Exact reviewed cumulative producer identities. The pre-EOR07 producer did
# not retain runtime provenance; it is deliberately not admitted by argv hash.
REVIEWED_LEGACY = {
    'dcfb4cea914884ef31f246e4bf83a684fe4b69ed': ('0544e3e1b84dc3f96fa41880cf68b133a787cbd4',
        '4b7c60c799e366dc2d538f73f27804d09950fc06864c8bfabf6c6845c0a627f3'),
    '1a6e157fa14c95e2a84640f5584835648d2185f3': ('2bfcc22a1061226d0f5d3dd6bf78b379b7fe8b48',
        'fb7034b2b8cfc9307740c80e525b13860361185d3f971fd882bc12348e96ab32'),
    '48b54540fd466800be16fc3ef360bd32b30000a1': ('dea0b1e2bd7614fcc59dc6eba0ed7009a6b642f7',
        'fb7034b2b8cfc9307740c80e525b13860361185d3f971fd882bc12348e96ab32'),
    '9d523818c066fc70cfb08a9de94124c496e3a987': ('cff3e5d1ef84709e2125484ee71c486bca7df64b',
        'fb7034b2b8cfc9307740c80e525b13860361185d3f971fd882bc12348e96ab32'),
    '9bee703b667f6aa0aaa1e75bdc0003233d193308': ('1d057d5e56e93546fca198782480481988c317e7',
        'a08598b9ef09406dbcccd680443b0aca400840286c564809a012b64af8ef3882'),
    '8a8c5144f747c76fd09a6cbc49f6688a3966bb8e': ('cb651a7397b212447ef22798620943222f04369b',
        'a08598b9ef09406dbcccd680443b0aca400840286c564809a012b64af8ef3882'),
    '69d7cfdb4ab91b977a7e7b6f5bd3c707756cb31d': ('f5b290fa5fc8086e633b9b9ce460ee3988e5ef92',
        'a08598b9ef09406dbcccd680443b0aca400840286c564809a012b64af8ef3882'),
    '9e4d8d30eda4ef35fc7b32a5a087d1ba71e093c2': ('2e46121ba0c512a55348d94185e47f78dcb9da69',
        'cebd9ec20625d8e9a177981c8f47aeb2394d0be5ffbb1f4e57860ba32be630ef'),
    # PR 87 merge: native CLI dispatch and Launcher CI argv reviewed at this
    # exact producer. Admission is NOT proof of the particular interrupted RUN.
    '043904c40434879f2ab319a9ee578b33261d0392': ('9cb89578f70d07e33db94e6b47c36789b1612715',
        '0534f0dd10f7dc46d89235b721230d6af98c5a22d605d3859824ed71d9f01c9d'),
}


class ObserverRefusal(ClassifiedRefusal, ValueError):
    pass


def need(condition, code):
    if not condition:
        raise ObserverRefusal(code, code=code)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=False).encode()).hexdigest()


def semantic(argv):
    # Matches the original CLI serialization (default ensure_ascii=True).
    return hashlib.sha256(json.dumps({'command': 'delivery', 'argv': argv},
        sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:32]


def timestamp(value):
    need(isinstance(value, str) and len(value) <= 80, 'OBSERVER_TIMESTAMP_UNPROVEN')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    need(result.tzinfo is not None, 'OBSERVER_TIMESTAMP_UNPROVEN')
    return result


def directory_pin(folder):
    ds._directory(folder, create=False)
    st = folder.stat()
    return digest({'path': str(folder.resolve(strict=True)), 'device': st.st_dev, 'inode': st.st_ino})


def snapshot(repo, sid, dispatched_at):
    """Read a canonical journal and authenticate its *local* prior evidence.

    No provider call, state creation, or promotion of CI qualification.
    """
    need(isinstance(sid, str) and HEX32.fullmatch(sid), 'OBSERVER_SESSION_ID_UNPROVEN')
    folder = ds._state_root(identity=sid)
    location = directory_pin(folder)
    record = ds._read(ds._path(folder, sid))
    current = identity(repo, clean=True)
    status = ds._status_record(record)
    need(record['repo_root'] == str(repo) and current['repository'].casefold() == record['repository'].casefold()
         and current['branch'] == record['head'] and current['source_sha'] == record['head_sha']
         and status['source_binding'] == 'matching' and record['head'] != record['base']
         and status['resumable'] is True and record['remote_verified'] is True
         and record['release_qualified'] is False, 'OBSERVER_SESSION_SOURCE_OR_INTENTS_UNPROVEN')
    need(record.get('head_repository', record['repository']).casefold() == record['repository'].casefold(),
         'OBSERVER_SESSION_SOURCE_OR_INTENTS_UNPROVEN')
    at = timestamp(dispatched_at)
    need(timestamp(record['created_at']) <= at, 'OBSERVER_SESSION_CREATED_AFTER_DISPATCH')
    pr = record.get('pr')
    base_repo = record.get('base_repository', record['repository'])
    head_repo = record.get('head_repository', record['repository'])
    need(isinstance(pr, dict) and type(pr.get('number')) is int and pr['number'] > 0
         and all(pr.get(k) == record[k] for k in ('head', 'base', 'head_sha'))
         and pr.get('base_repository', base_repo) == base_repo
         and pr.get('head_repository', head_repo) == head_repo
         and pr.get('url') == f"https://github.com/{base_repo}/pull/{pr['number']}"
         and (not record.get('base_sha') or pr.get('base_sha') == record['base_sha']),
         'OBSERVER_PR_UNPROVEN')
    push_key = hashlib.sha256(f"{record['repository']}:refs/heads/{record['head']}:{record['head_sha']}".encode()).hexdigest()
    pr_key = hashlib.sha256(hashlib.sha256(
        f"{base_repo}:{record['base']}:{head_repo}:{record['head']}:{record['head_sha']}".encode()).hexdigest().encode()).hexdigest()
    expected = {'push': (push_key, {'head_sha': record['head_sha']}),
                'pr_create': (pr_key, {'head_sha': record['head_sha'], 'pr_number': pr['number']})}
    intents = record['intents']
    # Recovered intent pairs are accepted only by the existing native terminal
    # validator, with a single exact confirmed successor for each operation.
    need(ds._intents_terminal_and_valid(intents) and all(x.get('operation') in expected for x in intents),
         'OBSERVER_MUTATION_INTENTS_UNPROVEN')
    events = record['events']
    need(len(events) <= 1024 and all(isinstance(e, dict) and isinstance(e.get('kind'), str) for e in events),
         'OBSERVER_EVENT_ROSTER_UNPROVEN')
    for operation, (key, proof) in expected.items():
        rows = [x for x in intents if x.get('operation') == operation]
        if operation == 'pr_create' and not rows:
            # Native PR reconciliation can independently observe an existing
            # PR without issuing a POST or recording a creation intent. The
            # native journal still binds its full PR identity above; require
            # its durable pre-dispatch observation event, not a synthetic
            # mutation intent. A real creation intent never takes this route.
            observed = [e for e in events if e['kind'] == 'pr_observed']
            need(bool(observed) and all(type(e.get('number')) is int
                 and e['number'] == pr['number']
                 and timestamp(record['created_at']) <= timestamp(e.get('at')) <= at
                 for e in observed), 'OBSERVER_PR_OBSERVATION_UNPROVEN')
            # Do not accept a missing mutation journal when the event stream
            # says that a PR creation mutation actually occurred.
            need(not any(e.get('operation') == 'pr_create' for e in events),
                 'OBSERVER_MUTATION_INTENTS_UNPROVEN')
            continue
        confirmed = [x for x in rows if x.get('state') == 'confirmed']
        need(len(confirmed) == 1 and all(x.get('key_sha256') == key for x in rows),
             'OBSERVER_MUTATION_INTENTS_UNPROVEN')
        item = confirmed[0]
        need(item.get('evidence') == proof and timestamp(item.get('confirmed_at')) <= at
             and any(e.get('kind') == 'mutation_confirmed' and e.get('operation') == operation
                     and e.get('intent_id') == item['id'] and timestamp(e.get('at')) <= at for e in events),
             'OBSERVER_MUTATION_EVIDENCE_UNPROVEN')
    need(all(timestamp(e.get('at')) <= at or e['kind'] == 'ci_observed' for e in events),
         'OBSERVER_NON_OBSERVATION_CHANGED')
    ci = record.get('ci')
    if ci is not None:
        need(isinstance(ci, dict) and ci.get('source_sha') == record['head_sha']
             and isinstance(ci.get('state'), str) and ci['state'] in CI_STATES
             and type(ci.get('checks_qualified')) is bool
             and ci['checks_qualified'] == (ci['state'] == 'REQUIRED_CHECKS_PASSED')
             and isinstance(ci.get('runs'), list) and len(ci['runs']) <= 100
             and isinstance(ci.get('required'), list) and len(ci['required']) <= 25,
             'OBSERVER_CI_SNAPSHOT_UNPROVEN')
    stable = {k: v for k, v in record.items() if k not in ('ci', 'events', 'updated_at', 'integrity_sha256')}
    stable['events'] = [e for e in events if e['kind'] != 'ci_observed']
    need(directory_pin(ds._state_root(identity=sid)) == location, 'OBSERVER_SESSION_LOCATION_CHANGED')
    return {'session_id': sid, 'source': current, 'git_dir': record['git_dir'],
            'session_location_sha256': location,
            'non_observation_sha256': digest(stable), 'session_sha256': record['integrity_sha256'],
            'pr_number': pr['number'], 'ci_state': ci.get('state') if ci else None}


def dispatch_binding(args, row):
    """Only a parsed native CI observer may create this typed dispatch proof.

    Unavailable evidence must not prevent ordinary CI observation. It simply
    cannot grant future recovery eligibility.
    """
    if (getattr(args, 'command', None) != 'delivery' or getattr(args, 'delivery_command', None) != 'session'
            or getattr(args, 'delivery_session_command', None) != 'ci' or row.get('invocation_source') != 'cli'):
        return None
    try:
        result = snapshot(Path(row['repo_root']), getattr(args, 'delivery_id', None), row['dispatched_at'])
        return {'schema': SCHEMA, 'route': 'delivery/session/ci', 'effect': 'observation-only',
                'run_id': row['run_id'], 'operation_id': row['operation_id'],
                'session_id': result['session_id'], 'source': result['source'],
                'git_dir': result['git_dir'], 'non_observation_sha256': result['non_observation_sha256'],
                'session_location_sha256': result['session_location_sha256'],
                'dispatch_session_sha256': result['session_sha256'], 'dispatched_at': row['dispatched_at']}
    except (ValueError, RuntimeError, OSError, TypeError, KeyError, AttributeError, OverflowError, subprocess.SubprocessError):
        return None


def _legacy_session(repo, row):
    # The historical Launcher used exactly this bounded argv grammar. Do not
    # enumerate arbitrary arguments or accept a user-supplied producer claim.
    value = row.get('execution_identity')
    need(isinstance(value, dict), 'OBSERVER_LEGACY_PRODUCER_UNPROVEN')
    try:
        data = validate_identity({k: v for k, v in value.items() if k not in ('command_sha256', 'native_stage')})
    except (ValueError, TypeError, KeyError) as exc:
        raise ObserverRefusal('OBSERVER_LEGACY_PRODUCER_UNPROVEN', code='OBSERVER_LEGACY_PRODUCER_UNPROVEN') from exc
    need(value.get('native_stage') == 'native-source-bound-ci' and 'launcher_invocation_id' in data
         and REVIEWED_LEGACY.get(data.get('runtime_commit')) == (data.get('runtime_tree'), data.get('cli_sha256'))
         and isinstance(value.get('command_sha256'), str) and HEX64.fullmatch(value['command_sha256']),
         'OBSERVER_LEGACY_PRODUCER_UNPROVEN')
    sessions = ds.inventory(repo)
    current = identity(repo, clean=True)
    candidates = [s for s in sessions if s.get('head_sha') == current['source_sha']]
    need(len(candidates) == 1 and candidates[0].get('repo_root') == str(repo), 'OBSERVER_LEGACY_SESSION_AMBIGUOUS')
    sid = candidates[0]['id']
    prefix = ['--host', '--repo', str(repo), '--no-clipboard', 'delivery', 'session', 'ci', '--id', sid]
    for checks in range(1, 61):
        for interval in range(1, 121):
            argv = prefix + ['--checks', str(checks), '--interval', str(interval)]
            if semantic(argv) == row['operation_id'] and command_digest(argv) == value['command_sha256']:
                return sid, data['runtime_commit']
    raise ObserverRefusal('OBSERVER_LEGACY_COMMAND_UNPROVEN', code='OBSERVER_LEGACY_COMMAND_UNPROVEN')


def observe(repo, catalog, row):
    """Return bounded evidence only; the caller owns reservation and CAS."""
    need(row.get('command_id') == 'delivery' and row.get('invocation_source') == 'cli'
         and row.get('status') == 'running' and row.get('dispatch_state') == 'dispatched'
         and row.get('repo_root') == str(repo) and row.get('transaction_intents') == []
         and isinstance(row.get('operation_id'), str) and HEX32.fullmatch(row['operation_id'])
         and isinstance(row.get('owner_process_start'), str) and row['owner_process_start'].isdigit()
         and 'exit_code' not in row and 'finished_at' not in row,
         'OBSERVER_RUN_UNPROVEN')
    rid = row['run_id']
    need(len(catalog.runs) <= 10000 and all(rid == key or other.get('status') in TERMINAL
         for key, other in catalog.runs.items()), 'OBSERVER_COMPETING_RUN')
    need(not any(r.run_id == rid for rows in (catalog.attachments, catalog.references, catalog.streams, catalog.events)
                 for r in rows.values()) and not any(rid in (r.parent_run_id, r.child_run_id)
                 for r in catalog.relations.values()), 'OBSERVER_RUN_RELATED_EFFECT')
    _no_other_effects(repo, rid)
    binding = row.get('observation_binding')
    if 'observation_binding' in row:
        need(isinstance(binding, dict) and set(binding) == {'schema', 'route', 'effect', 'run_id', 'operation_id',
             'session_id', 'source', 'git_dir', 'non_observation_sha256', 'session_location_sha256',
             'dispatch_session_sha256', 'dispatched_at'}
             and binding['schema'] == SCHEMA and binding['route'] == 'delivery/session/ci'
             and binding['effect'] == 'observation-only' and binding['run_id'] == rid
             and binding['operation_id'] == row['operation_id'] and binding['dispatched_at'] == row['dispatched_at']
             and isinstance(binding['dispatch_session_sha256'], str) and HEX64.fullmatch(binding['dispatch_session_sha256']),
             'OBSERVER_TYPED_BINDING_UNPROVEN')
        result = snapshot(repo, binding['session_id'], row['dispatched_at'])
        need(all(binding[k] == result[k] for k in ('source', 'git_dir', 'non_observation_sha256', 'session_location_sha256')),
             'OBSERVER_DISPATCH_BINDING_DRIFT')
        producer = 'typed-native-dispatch-v1'
    else:
        sid, producer = _legacy_session(repo, row)
        result = snapshot(repo, sid, row['dispatched_at'])
    return {**result, 'effect': 'interrupted-observation-only', 'producer': producer,
            'catalog_sha256': digest(catalog.to_dict(include_private_paths=True)),
            'exit_code_known': False, 'acceptance_inferred': False, 'replay_authorized': False}
