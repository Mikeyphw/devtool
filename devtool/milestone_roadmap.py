"""Structured roadmap extension of the native milestone ledger (QRE38-HF01).

The append-only v1 source/defect records remain authoritative historical
inventory. These events are reviewed planning metadata, not lifecycle or
qualification receipts. Never dispatch work or infer acceptance from a plan.
"""
from __future__ import annotations

from collections import defaultdict, deque
import hashlib
import json

from . import milestone_ledger as ledger

SCHEMA = 'devtool.milestone-ledger.v2'
PLAN_SCHEMA = 'devtool.milestone-roadmap-plan.v1'
REVIEW_SCHEMA = 'devtool.milestone-roadmap-review.v1'
ARCHIVES = ledger.HISTORICAL_REGRESSION_PREFIX + 'ledgers/'
PROOFS = ledger.HISTORICAL_REGRESSION_PREFIX + 'roadmap/'
MAX_EVENTS = 4096
MAX_ROWS = 2000
MAX_REQUIREMENTS = 128
MAX_DEPENDENCIES = 128
PRIORITY = {'CRITICAL': 0, 'HIGH': 1, 'NORMAL': 2, 'LOW': 3}
STATES = {
    'IMPLEMENTATION': {'SOURCE_COMPLETE', 'PARTIAL'},
    'INTEGRATION': {'INTEGRATED'},
    'QUALIFICATION': {'QUALIFIED'},
    'EXTERNAL_ACCEPTANCE': {'ACCEPTED'},
    'ADVISORY': {'PREFERENCE'},
}
EVENT_FIELDS = {
    'DEFINE': 'definition',
    'AMEND': 'definition previous_sha256 retired_dependencies',
    'ALIAS': 'alias',
    'SUPERSEDE': 'replacement',
    'OBSERVE': 'observation evidence',
    'CREDIT': 'requirement provider_milestone provider_requirement evidence',
}

need = ledger.need
fields = ledger.fields
identifier = ledger.identifier
text = ledger.text


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                      allow_nan=False).encode('ascii')


def sha(value):
    return isinstance(value, str) and ledger.SHA.fullmatch(value) is not None


def pin(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def legacy_path(migration):
    return ARCHIVES + migration['legacy_sha256'] + '.json'


def proof_path(digest, suffix):
    return PROOFS + digest + suffix


def ref(value, suffix):
    fields(value, 'path sha256')
    need(sha(value['sha256']) and value['path'] == proof_path(value['sha256'], suffix),
         'roadmap proof must have an immutable content-addressed path')


def migration_subject(migration):
    return {key: value for key, value in migration.items() if key != 'review'}


def event_subject(event):
    return {key: value for key, value in event.items() if key != 'review'}


def _migration(value, records):
    fields(value, 'legacy_sha256 legacy_record_count review')
    need(sha(value['legacy_sha256']) and type(value['legacy_record_count']) is int and
         0 < value['legacy_record_count'] < len(records), 'invalid v1 migration inventory')
    ref(value['review'], '.json')


def _edge_key(edge):
    return edge['target_type'], edge['target'], edge['kind']


def _edges(values):
    need(isinstance(values, list) and len(values) <= MAX_DEPENDENCIES, 'invalid roadmap dependency inventory')
    result = {}
    for edge in values:
        fields(edge, 'target_type target kind state reason')
        need(isinstance(edge['target_type'], str) and edge['target_type'] in ('MILESTONE', 'EXTERNAL') and
             identifier(edge['target']) and isinstance(edge['kind'], str) and edge['kind'] in STATES and
             isinstance(edge['state'], str) and edge['state'] in STATES[edge['kind']] and text(edge['reason']),
             'invalid typed roadmap dependency')
        key = _edge_key(edge)
        need(key not in result, 'duplicate roadmap dependency')
        result[key] = edge
    return result


def _definition(value):
    fields(value, 'family priority owner_order requirements dependencies')
    need(identifier(value['family']) and isinstance(value['priority'], str) and value['priority'] in PRIORITY and
         type(value['owner_order']) is int and 0 <= value['owner_order'] <= 1_000_000,
         'invalid roadmap family, priority or order')
    requirements = value['requirements']
    need(isinstance(requirements, list) and 0 < len(requirements) <= MAX_REQUIREMENTS,
         'missing or oversized roadmap requirement inventory')
    ids = set()
    for req in requirements:
        fields(req, 'id source')
        need(identifier(req['id']) and req['id'] not in ids, 'duplicate or invalid requirement identity')
        ref(req['source'], '.source.txt')
        ids.add(req['id'])
    _edges(value['dependencies'])


def _reqs(definition):
    return {row['id']: row['source']['sha256'] for row in definition['requirements']}


def _supersession_coverage(old, new):
    previous, replacement = _reqs(old), _reqs(new)
    need(all(replacement.get(key) == value for key, value in previous.items()),
         'supersession drops or changes a requirement')
    def required(definition):
        return {key: edge['state'] for key, edge in _edges(definition['dependencies']).items()
                if edge['kind'] != 'ADVISORY'}
    successor = required(new)
    for key, state in required(old).items():
        # A stronger source prerequisite is safe; a weaker one is not.
        need(successor.get(key) == state or
             (key[2] == 'IMPLEMENTATION' and state == 'PARTIAL' and successor.get(key) == 'SOURCE_COMPLETE'),
             'supersession drops or weakens a prerequisite')


def _graph(definitions, roster, superseded):
    """Validate every hard edge including supersession, without recursion."""
    edges = {key: set() for key in roster}
    for key, definition in definitions.items():
        for edge in definition['dependencies']:
            target = edge['target']
            if edge['target_type'] == 'MILESTONE':
                need(target in roster and target != key, 'missing or self-referential milestone prerequisite')
                if edge['kind'] != 'ADVISORY':
                    edges[key].add(target)
    for key, replacement in superseded.items():
        edges[key].add(replacement)
        _supersession_coverage(definitions[key], definitions[replacement])
    followers = defaultdict(set)
    for key, targets in edges.items():
        for target in targets:
            followers[target].add(key)
    pending = deque(key for key, targets in edges.items() if not targets)
    count = 0
    while pending:
        key = pending.popleft()
        count += 1
        for follower in followers[key]:
            edges[follower].remove(key)
            if not edges[follower]:
                pending.append(follower)
    need(count == len(roster), 'cyclic required roadmap dependencies or supersession')


def _resolve(target, superseded):
    while target in superseded:
        target = superseded[target]
    return target


def evaluate(doc):
    """Strictly replay structured events; return a deterministic derived model.

    The model is not a second ledger. No filesystem or receipt authority is
    consulted here; callers must separately verify referenced immutable bytes.
    """
    records = doc['records']
    roster = {row['id']: row for row in records[-1]['roadmap']}
    need(len(roster) <= MAX_ROWS, 'oversized roadmap roster')
    if doc['schema'] == ledger.SCHEMA:
        return dict(roster=roster, definitions={}, aliases={}, superseded={}, observations=[], credits=[])
    _migration(doc['migration'], records)
    # Inspection and merge admission also replay historical source continuity;
    # a v2 document must not rely on having passed an earlier writer's gate.
    start = doc['migration']['legacy_record_count']
    prior = records[start - 1]
    for record in records[start:]:
        current = {row['id']: row for row in record['roadmap']}
        need(all(row['id'] in current and current[row['id']]['name'] == row['name']
                 for row in prior['roadmap']), 'structured roadmap history removed or renamed')
        unresolved = {row['id'] for row in prior['issues']
                      if row['state'] in ('OPEN', 'DEFERRED', 'SOURCE_FIXED_PENDING_ACCEPTANCE')}
        need(unresolved <= {row['id'] for row in record['issues']}, 'structured roadmap unresolved issue dropped')
        prior = record
    events = doc['roadmap_events']
    need(isinstance(events, list) and 0 < len(events) <= MAX_EVENTS, 'invalid roadmap event inventory')
    record_index = {row['milestone']: i for i, row in enumerate(records)}
    definitions, aliases, superseded = {}, {}, {}
    observations, credits = [], []
    event_ids = set()
    last_index = doc['migration']['legacy_record_count'] - 1
    for event in events:
        need(isinstance(event, dict) and isinstance(event.get('kind'), str) and event['kind'] in EVENT_FIELDS,
             'invalid roadmap event kind')
        kind = event['kind']
        fields(event, 'id kind record milestone review reason ' + EVENT_FIELDS[kind])
        need(identifier(event['id']) and event['id'] not in event_ids and identifier(event['record']) and
             event['record'] in record_index and identifier(event['milestone']) and text(event['reason']),
             'duplicate or invalid roadmap event identity')
        event_ids.add(event['id'])
        index = record_index[event['record']]
        need(index >= doc['migration']['legacy_record_count'] and index >= last_index,
             'roadmap event not anchored to a chronological native append')
        last_index = index
        at_record = {row['id']: row for row in records[index]['roadmap']}
        milestone = event['milestone']
        need(milestone in at_record and milestone in roster, 'roadmap event target missing from its native record')
        ref(event['review'], '.json')
        if kind in ('DEFINE', 'AMEND'):
            definition = event['definition']
            _definition(definition)
            need(milestone not in superseded, 'cannot amend a superseded milestone')
            for edge in definition['dependencies']:
                need(edge['target_type'] != 'MILESTONE' or edge['target'] in at_record,
                     'prerequisite missing from anchored roadmap')
            if kind == 'DEFINE':
                need(milestone not in definitions, 'milestone definition already exists')
            else:
                need(milestone in definitions and event['previous_sha256'] == pin(definitions[milestone]),
                     'stale or missing roadmap amendment predecessor')
                previous = definitions[milestone]
                need(set(_reqs(previous)) <= set(_reqs(definition)), 'amendment drops requirement identity')
                need(previous['family'] == definition['family'], 'amendment changes roadmap family')
                old_edges = _edges(previous['dependencies'])
                new_edges = _edges(definition['dependencies'])
                retired = _edges(event['retired_dependencies'])
                # Changing a required state or rationale is a retirement plus
                # replacement, not an invisible change to the historical edge.
                changed = {k: e for k, e in old_edges.items() if new_edges.get(k) != e}
                need(retired == changed, 'amendment lacks exact retired dependency inventory')
            definitions[milestone] = definition
        elif kind == 'ALIAS':
            alias = event['alias']
            need(identifier(alias) and alias not in roster and alias not in aliases and
                 milestone in definitions, 'ambiguous alias or undefined alias target')
            aliases[alias] = milestone
        elif kind == 'SUPERSEDE':
            replacement = event['replacement']
            need(identifier(replacement) and replacement in at_record and replacement != milestone and
                 milestone in definitions and replacement in definitions and milestone not in superseded,
                 'invalid roadmap supersession')
            need(at_record[milestone]['implementation'] == 'SUPERSEDED', 'supersession not recorded in native roadmap')
            _supersession_coverage(definitions[milestone], definitions[replacement])
            superseded[milestone] = replacement
        elif kind == 'OBSERVE':
            need(milestone in definitions and isinstance(event['observation'], str) and
                 event['observation'] in ('NOTE', 'PENDING_EXTERNAL', 'BLOCKED', 'STALE', 'REGRESSED'),
                 'unsupported roadmap observation or acceptance claim')
            ref(event['evidence'], '.source.txt')
            observations.append(event)
        elif kind == 'CREDIT':
            provider = event['provider_milestone']
            need(identifier(provider) and provider != milestone and provider in at_record and
                 provider in definitions and milestone in definitions and identifier(event['requirement']) and
                 identifier(event['provider_requirement']), 'invalid shared requirement credit identity')
            a = _reqs(definitions[milestone]).get(event['requirement'])
            b = _reqs(definitions[provider]).get(event['provider_requirement'])
            need(a is not None and a == b, 'shared credit requires matching exact requirement bytes')
            ref(event['evidence'], '.source.txt')
            need(any(row['path'] == event['evidence']['path'] and row['sha256'] == event['evidence']['sha256']
                     for row in records[index]['regression']), 'shared credit lacks native source evidence reference')
            credits.append(dict(event=event, requirement_sha256=a))
    # Historical superseded v1 entries remain historical. A new v2 transition
    # to SUPERSEDED must have an explicit reviewed replacement and preserve it.
    legacy_roster = {row['id']: row for row in records[doc['migration']['legacy_record_count'] - 1]['roadmap']}
    for key, row in roster.items():
        old = legacy_roster.get(key, {})
        if row['implementation'] == 'SUPERSEDED' and old.get('implementation') != 'SUPERSEDED':
            need(key in superseded, 'unreviewed roadmap supersession')
    need(all(roster[key]['implementation'] == 'SUPERSEDED' for key in superseded),
         'superseded milestone reactivated without supported transition')
    _graph(definitions, roster, superseded)
    return dict(roster=roster, definitions=definitions, aliases=aliases, superseded=superseded,
                observations=observations, credits=credits)


def _verify_ref(value, read):
    raw = read(value['path'])
    need(raw is not None and ledger.digest(raw) == value['sha256'], 'roadmap proof missing or changed')
    return raw


def _verify_review(value, subject, read):
    doc = ledger.decode(_verify_ref(value, read))
    fields(doc, 'schema subject_sha256 review_reference rationale')
    need(doc['schema'] == REVIEW_SCHEMA and doc['subject_sha256'] == pin(subject) and
         text(doc['review_reference']) and text(doc['rationale']), 'review reference does not bind exact roadmap change')
    # This is an integrity check, not an independent approval or trust grant.


def verify(doc, read):
    """Check immutable source/review references against the selected Git view."""
    if doc['schema'] == ledger.SCHEMA:
        return
    migration = doc['migration']
    raw = read(legacy_path(migration))
    need(raw is not None and ledger.digest(raw) == migration['legacy_sha256'], 'exact v1 ledger archive missing or changed')
    old = ledger.parse(raw)
    count = migration['legacy_record_count']
    need(old['schema'] == ledger.SCHEMA and len(old['records']) == count and
         old['records'] == doc['records'][:count], 'v1 migration changed historical records')
    _verify_review(migration['review'], migration_subject(migration), read)
    for event in doc['roadmap_events']:
        _verify_review(event['review'], event_subject(event), read)
        if event['kind'] in ('DEFINE', 'AMEND'):
            for req in event['definition']['requirements']:
                _verify_ref(req['source'], read)
        if event['kind'] in ('OBSERVE', 'CREDIT'):
            _verify_ref(event['evidence'], read)


def check_transition(old, new, old_raw, read):
    if new['schema'] == ledger.SCHEMA:
        need(old is None or old['schema'] == ledger.SCHEMA, 'structured roadmap downgrade refused')
        return
    need(old is not None, 'v2 migration requires an enrolled v1 ledger')
    if old['schema'] == ledger.SCHEMA:
        migration = new['migration']
        need(migration['legacy_sha256'] == ledger.digest(old_raw) and
             migration['legacy_record_count'] == len(old['records']), 'migration must bind exact reviewed v1 preimage')
    else:
        need(new['migration'] == old['migration'], 'structured roadmap migration history changed')
        events = old['roadmap_events']
        need(new['roadmap_events'][:len(events)] == events, 'structured roadmap history removed or rewritten')
        previous_ids = {row['milestone'] for row in old['records']}
        need(all(event['record'] not in previous_ids for event in new['roadmap_events'][len(events):]),
             'new roadmap event must bind a new native record')
    verify(new, read)


def check_merge(base, upstream, new, read):
    """Preserve both parents' structured histories; refuse conflicts for review.

    Does not create merges or authorize a lane integration (QRE38-HF04).
    """
    structured = [parent for parent in (base, upstream) if parent and parent['schema'] == SCHEMA]
    if structured:
        need(new['schema'] == SCHEMA, 'reviewed successor drops structured roadmap')
        by_id = {event['id']: event for event in new['roadmap_events']}
        positions = {event['id']: i for i, event in enumerate(new['roadmap_events'])}
        for parent in structured:
            need(parent['migration'] == new['migration'], 'conflicting structured roadmap migrations')
            events = parent['roadmap_events']
            need(all(by_id.get(event['id']) == event for event in events), 'reviewed successor drops or changes roadmap event')
            indexes = [positions[event['id']] for event in events]
            need(indexes == sorted(indexes), 'reviewed successor reorders roadmap events')
        if base and base['schema'] == SCHEMA:
            n = len(base['roadmap_events'])
            need(new['roadmap_events'][:n] == base['roadmap_events'], 'reviewed successor changes base roadmap history')
    elif new['schema'] == SCHEMA:
        # Do not accept a migration invented during a merge as an independently
        # reviewed parent. First use the ordinary single-predecessor gate.
        need(False, 'structured migration must be reviewed before successor integration')
    verify(new, read)


def project(doc, *, effective=None):
    model = evaluate(doc)
    roster, definitions, superseded = model['roster'], model['definitions'], model['superseded']
    if effective is not None:
        # Only the native partition verifier supplies this derived roster.
        # The anchored definition/event history is still evaluated above.
        roster = {row['id']: row for row in effective['roadmap']}
        need(roster.keys() == model['roster'].keys(), 'Partition projection changes roster')
    ready, blocked, settled = [], [], []
    for key, row in roster.items():
        definition = definitions.get(key)
        if row['implementation'] in ('SOURCE_COMPLETE', 'SUPERSEDED'):
            settled.append({'id': key, 'source': row['implementation'], 'acceptance': 'PENDING'})
            continue
        reasons, advisory = [], []
        if definition is None:
            reasons.append({'code': 'UNREVIEWED_LEGACY_DEPENDENCIES'})
        else:
            for edge in definition['dependencies']:
                if edge['kind'] == 'ADVISORY':
                    advisory.append(edge)
                    continue
                if edge['target_type'] == 'EXTERNAL':
                    reasons.append({'code': 'EXTERNAL_PREREQUISITE_UNOBSERVED', 'dependency': edge})
                    continue
                target = _resolve(edge['target'], superseded)
                state = roster[target]['implementation']
                if edge['kind'] != 'IMPLEMENTATION':
                    reasons.append({'code': 'INDEPENDENT_RECEIPT_REQUIRED', 'dependency': edge, 'resolved_target': target})
                elif target not in definitions:
                    reasons.append({'code': 'UNREVIEWED_PREREQUISITE', 'dependency': edge, 'resolved_target': target})
                elif not (state == 'SOURCE_COMPLETE' or edge['state'] == 'PARTIAL' and state == 'PARTIAL'):
                    reasons.append({'code': 'SOURCE_PREREQUISITE_NOT_MET', 'dependency': edge, 'resolved_target': target})
        item = {'id': key, 'source': row['implementation'], 'acceptance': 'PENDING', 'advisory': advisory}
        if reasons:
            blocked.append(dict(item, reasons=reasons))
        else:
            ready.append(item)
    ready.sort(key=lambda row: (PRIORITY[definitions[row['id']]['priority']], definitions[row['id']]['owner_order'], row['id']))
    # Keep original v1 next only as historical context; never read null as done.
    credits = []
    for credit in model['credits']:
        event, original = credit['event'], credit['requirement_sha256']
        current = (_reqs(definitions[event['milestone']]).get(event['requirement']),
                   _reqs(definitions[event['provider_milestone']]).get(event['provider_requirement']))
        credits.append({'id': event['id'], 'source_link_current': current == (original, original),
                        'qualification_verified': False})
    return {'schema': PLAN_SCHEMA, 'legacy_next': doc['records'][-1]['next'],
            'next': ready[0]['id'] if len(ready) == 1 else None,
            'ready': ready, 'blocked': sorted(blocked, key=lambda row: row['id']),
            'settled': sorted(settled, key=lambda row: row['id']),
            'aliases': dict(sorted(model['aliases'].items())), 'superseded': dict(sorted(superseded.items())),
            'definitions': {key: {'sha256': pin(value), **value} for key, value in sorted(definitions.items())},
            'observations': model['observations'], 'shared_credit': credits,
            'acceptance_verified': False, 'dispatch_authorized': False, 'qualification_verified': False}
