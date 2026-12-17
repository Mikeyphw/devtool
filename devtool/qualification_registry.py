"""QRE13 native evidence index. Historical observations are never admission proof.

Only fixed native observation routes can record evidence. Local lookups are
advisory, even when an earlier native verifier returned a positive decision.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys

from . import source_reuse as s
from . import qualification_composition as composition
from . import qualification_workflows as q
from . import release_reuse as release
from . import qualification_trust as trust
from . import delivery_pr_merge as merge
from .launcher_v4_package import pinned_read

SCHEMA = 'devtool.qualification-registry-observation.v1'
MAX_BYTES = 8 * 1024 * 1024
MAX_FACETS = 20000
MAX_RESULTS = 1000
KINDS = ('composition', 'postmerge', 'ci24', 'release', 'source-history')
# Explicit native field names only. Nested paths preserve the original scope,
# e.g. current run versus original run and target versus tested source.
DIGEST_FIELDS = frozenset({'sha256', 'source_sha', 'target_sha', 'tested_source_sha',
    'head_sha', 'base_sha', 'source_tree', 'merge_commit', 'recursive_source_sha256',
    'build_input_sha256', 'target_build_input_sha256', 'fingerprint', 'policy_sha256',
    'source_policy_sha256', 'trust_policy_sha256', 'qualification_policy_sha256',
    'ci24_policy_sha256', 'producer_sha256', 'producer_fingerprint', 'artifact_sha256',
    'archive_sha256', 'signed_sha256', 'native_evidence_sha256', 'native_proof_sha256',
    'qualification_sha256', 'exact_push_sha256', 'workflow_job_inventory_sha256',
    'workflow_run_identity_sha256', 'selection_sha256', 'manifest_sha256',
    'inventory_sha256', 'dependency_sha256', 'dependency_profile_sha256', 'native_receipt_sha256',
    'verifier_code_sha256', 'native_release_sha256', 'producer_digest', 'roster_sha256',
    'workflow_sha256', 'workflow_graph_sha256', 'artifact_contract_sha256', 'dependency_profile_sha256',
    'historical_commit', 'historical_review_sha256', 'historical_lineage_sha256', 'intervening_evidence_sha256'})
NUMERIC_FIELDS = frozenset({'repository_id', 'workflow_id', 'run_id', 'run_attempt',
    'attempt', 'job_id', 'artifact_id', 'shard', 'pr_number'})
LABEL_FIELDS = frozenset({'schema', 'gate', 'state', 'decision', 'reason', 'status',
    'event', 'historical_event', 'workflow_conclusion', 'conclusion', 'provider', 'qualification_scope',
    'expires_at', 'repository', 'branch', 'reuse_mode', 'fingerprint_algorithm',
    'artifact_name', 'mode', 'kind', 'availability', 'native_decision', 'artifact_expires_at', 'blocked_by_root', 'blocked_by', 'blocked_by_dependencies', 'fresh_required', 'qualification_needs'})
REASONS = ('EVIDENCE_REVOKED', 'EVIDENCE_CORRUPT', 'EVIDENCE_EXPIRED', 'POLICY_CHANGED', 'PRODUCER_COMPROMISED')


class RegistryError(ValueError):
    pass


def need(value, message='Registry evidence invalid'):
    if not value:
        raise RegistryError(message)


def canonical(value):
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()
    need(len(raw) <= MAX_BYTES, 'Registry receipt exceeds bounds')
    return raw


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def timestamp(value):
    need(isinstance(value, str))
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    need(result.tzinfo is not None)
    return result.astimezone(timezone.utc)


def checked_id(value):
    need(s.positive(value)); return value


def identity(value, pattern):
    need(s.match(pattern, value)); return value


def facets(value):
    """Typed, path-qualified search projection; retained native bytes are primary."""
    found = set()
    def emit(key, val, path):
        found.add((key, str(val), path)); need(len(found) <= MAX_FACETS)
    def walk(node, path='', depth=0):
        need(depth <= 40, 'Registry nesting exceeds bounds')
        if isinstance(node, dict):
            for key, val in node.items():
                p = path + '/' + key.replace('~', '~0').replace('/', '~1')
                need(len(p) <= 4096)
                if key in DIGEST_FIELDS and isinstance(val, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', val):
                    emit(key, val, p)
                elif key in NUMERIC_FIELDS and s.positive(val):
                    emit(key, val, p)
                elif key in LABEL_FIELDS and isinstance(val, str) and 0 < len(val) <= 512 and all(ord(c) >= 32 for c in val):
                    emit(key, val.casefold() if key == 'repository' else val, p)
                elif key in ('blocked_by_root', 'blocked_by', 'blocked_by_dependencies', 'fresh_required', 'qualification_needs') and isinstance(val, list):
                    for item in val:
                        if s.match(s.GATE, item):
                            emit(key, item, p)
                if key == 'artifact_archive_sha256' and isinstance(val, dict):
                    for name, sha in val.items():
                        if s.match(s.HEX, sha):
                            emit('archive_sha256', sha, p+'/'+name)
                walk(val, p, depth+1)
        elif isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, path+'/'+str(i), depth+1)
    walk(value)
    return sorted(found)


def _artifact_refs(native):
    """Explicit artifact pairs from native proof rows, including original rows."""
    pairs = set()
    def walk(node):
        if isinstance(node, dict):
            aid = node.get('artifact_id')
            sha = node.get('artifact_sha256', node.get('archive_sha256', node.get('sha256')))
            if s.positive(aid) and s.match(s.HEX, sha):
                pairs.add((aid, sha, node.get('run_id'), node.get('run_attempt'), node.get('tested_source_sha') if node.get('event')=='push' else None, node.get('workflow_run_identity_sha256')))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(native)
    return pairs


def artifact_observations(client, slug, native, kind, selector):
    refs = _artifact_refs(native)
    campaigns = []
    if kind == 'composition':
        campaigns.append(native['ci24'])
    elif kind == 'ci24':
        campaigns.append({**native['verification'], 'run_id':native['run_id']})
    elif kind == 'release':
        refs.add((selector['artifact_id'], native['signed_release']['archive_sha256'], selector['run_id'], selector['run_attempt'], native['preparation']['target_sha'], None))
    for row in campaigns:
        archives = row.get('artifact_archive_sha256')
        if archives:
            catalog = client.run_artifacts(slug, row['run_id'])
            selected = [a for a in catalog if a.get('name') in archives]
            need(len(selected) == len(archives) and len({a['name'] for a in selected}) == len(archives))
            refs.update((checked_id(a['id']), archives[a['name']], row['run_id'], row.get('run_attempt'), native.get('target_sha') if kind=='composition' else native['result']['source_sha'], None) for a in selected)
    need(len(refs) <= 512, 'Artifact inventory exceeds bounds')
    grouped = {}
    for aid, sha, run, attempt, source, run_identity in refs:
        expected = grouped.setdefault(aid, [sha, set(), set(), set(), set()])
        need(expected[0] == sha, 'Ambiguous artifact digest')
        if run is not None:
            expected[1].add(checked_id(run))
        if attempt is not None:
            expected[2].add(checked_id(attempt))
        if source is not None:
            expected[3].add(identity(source,s.SHA))
        if run_identity is not None:
            expected[4].add(identity(run_identity,s.HEX))
    observed = []
    for aid, (sha, runs, attempts, sources, run_identities) in sorted(grouped.items()):
        need(len(runs) <= 1 and len(attempts) <= 1 and len(sources)<=1 and len(run_identities)<=1, 'Ambiguous artifact provenance')
        artifact = client.get_artifact(slug, aid)
        s.check_artifact_deadline(artifact)
        need(artifact.get('id') == aid and s._digest(artifact.get('digest')) == sha, 'Artifact evidence drift')
        parent = artifact.get('workflow_run') or {}
        run = checked_id(parent.get('id'))
        need(not runs or run in runs, 'Artifact run drift')
        remote = client.get_run(slug,run)
        need(remote.get('id') == run and s.positive(remote.get('run_attempt')) and (not attempts or remote['run_attempt'] in attempts), 'Artifact attempt drift')
        need(not run_identities or s.graph_hash(composition._run_identity(remote)) in run_identities, 'Artifact workflow drift')
        meta = s._metadata(artifact,slug,remote,exact_id=aid)
        need(not sources or meta['head_sha'] in sources, 'Artifact source drift')
        deadline = meta.get('expires_at')
        if deadline is not None:
            timestamp(deadline)
        observed.append({'artifact_id':aid, 'archive_sha256':sha, 'expires_at':deadline,
                         'availability':'OBSERVED_AVAILABLE','run_id':run,'run_attempt':meta['run_attempt'],
                         'source_sha':meta['head_sha'],'artifact_name':meta['name']})
    return observed


def trust_edges(kind, root, ci_root, client, selector, native, slug, rid, source):
    """Retain reviewed inputs for derived outputs, not caller-provided trust."""
    links = []
    def link(inputs, outputs):
        a, b = ({v for k,v in trust.tokens(value) if k=='digest'} for value in (inputs, outputs))
        if a-b and b:
            links.append({'inputs':sorted(a-b),'outputs':sorted(b)})
    reviewed = None; rows = []
    if kind == 'composition':
        binding, proof = composition.native_merge(root,client,selector['id'])
        policy, reviewed = composition.load_policy(root,binding,proof)
        need(proof['merge_commit']==source and policy['sha256']==native['policy_sha256']
             and reviewed['sha256']==native['source_policy_sha256'], 'Composition trust binding drift')
        rows = native['source_evidence']
    elif kind == 'postmerge' and native.get('source_reuse',{}).get('policy_sha256'):
        reviewed = s.load_policy(root,native['base_sha'],native['head_sha'],slug,rid,native['base'])
        need(reviewed is not None and reviewed['sha256']==native['source_reuse']['policy_sha256'])
        rows = native['source_reuse']['gates']
    elif kind == 'source-history':
        link([native['rule'],native['reader_sha256'],native['historical_trust_policy_sha256'],
              native['current_trust_policy_sha256']],
             [native['native_receipt_sha256'],native['native_evidence']['artifact_sha256']])
    elif kind == 'release':
        policy = release.load_policy(root,selector['policy'])
        _, proof, reviewed, _, _, _ = release.qualification_context(root,client,policy)
        need(proof['merge_commit']==source and reviewed['sha256']==native['preparation']['qualification_policy_sha256'])
        rows = [native['preparation']['build_evidence']]
    if reviewed is not None:
        gates = {g['id']:g for g in reviewed['gates']}
        for row in rows:
            if row.get('state') in ('EXACT_COMMIT_QUALIFIED','INPUT_EQUIVALENT_REUSED','TREE_EQUIVALENT_REUSED'):
                link([gates[row['gate']],reviewed['sha256'],reviewed.get('_trust_policy_sha256')],
                     [row.get('artifact_sha256'),row.get('artifact_outputs'),row.get('native_proof_sha256')])
    if kind == 'ci24' or (kind=='composition' and native['ci24']['satisfied']):
        from . import ci24_profiles, ci24_shard_reuse
        ci_root = root if kind=='ci24' else Path(ci_root).resolve(strict=True)
        profile = ci24_profiles.select(ci_root,source,slug)
        if not hasattr(profile,'review'):
            return links
        cfg = ci24_shard_reuse.config(ci_root,source,profile)
        ci = native['ci24'] if kind=='composition' else native['verification']
        provenance = ci.get('shard_provenance',{})
        if cfg is not None and provenance:
            for shard, row in provenance.items():
                fingerprint, _, selected, _ = ci24_shard_reuse.inputs(ci_root,source,profile,int(shard))
                run = ci if 'run_id' in ci else selector
                name = f"ci24-v2-{run['run_id']}-{run['run_attempt']}-shard-{shard}"
                link([cfg,profile.binding(),selected,fingerprint,row], [ci.get('artifact_archive_sha256',{}).get(name),row.get('receipt_sha256')])
    return links


def observe(kind, root, client, selector, *, ci_root=None):
    """Fixed native routes, not a caller-provided PASS or imported projection."""
    need(kind in KINDS and isinstance(selector, dict)); root = Path(root).resolve(strict=True)
    if kind in ('composition', 'postmerge'):
        identity(selector.get('id'), re.compile(r'[a-f0-9]{32}\Z'))
    if kind == 'composition':
        need(set(selector) == {'id', 'selection'} and ci_root is not None)
        native = composition.compose(root, Path(ci_root).resolve(strict=True), client, selector['id'], selector['selection'])
        slug, rid, source, tree = (native[k] for k in ('repository','repository_id','target_sha','source_tree'))
        decision = native['status']
    elif kind == 'postmerge':
        need(set(selector) == {'id'})
        native = merge.run('postmerge', selector['id'], root, client=client, approved=False, durable=False, display=False)
        need(native.get('schema') == 'devtool.delivery-pr-merge.v1')
        slug, source, tree = native['repository'], native['merge']['merge_commit'], native['source_tree']
        rid = native['merge']['repository_id']
        decision = 'NATIVE_QUALIFIED' if native.get('postmerge_policy_qualified') is True else 'NATIVE_NOT_QUALIFIED'
    elif kind == 'source-history':
        from . import qualification_policy_evolution as evolution
        from . import qualification_history_adoption as adoption
        native = evolution.read_source(root,client,selector)
        need(native['native_receipt']['mode']=='executed', 'Historical registry requires a direct original')
        slug, rid = selector['repository'], selector['repository_id']
        source, tree = adoption.anchor(root,client,selector,selector)
        decision = 'HISTORICAL_VERIFIED'
    elif kind == 'ci24':
        need(set(selector) == {'run_id','run_attempt'}); run = checked_id(selector['run_id']); attempt = checked_id(selector['run_attempt'])
        source, branch = q._identity(root); slug = q.resolve_repository('', root)
        selected_run=client.get_run(slug,run)
        need(selected_run.get('id')==run and selected_run.get('run_attempt')==attempt, 'CI24 attempt changed')
        if q._ci24_lookup(root, source, slug=slug, branch=branch, run_id=run) is None:
            q.ci24_adopt_run(root, run_id=run, client=client, slug=slug)
        result = q.ci24_resume(root, explicit_run_id=run, client=client, slug=slug)
        retained = q._ci24_lookup(root, source, slug=slug, branch=branch, run_id=run)
        need(retained is not None and retained.canonical and result['run_attempt'] == attempt
             and result['run_id']==run and result['source_sha']==source and result['repository']==slug
             and q._identity(root)==(source,branch)
             and retained.row.get('verification') == result.get('verification')
             and retained.row.get('last_observation') == result.get('last_observation'))
        tree = retained.slot['source_tree']; rid = retained.row['repository_id']
        need(result.get('ci_verified') is True and result.get('qualification_complete') is True
             and result.get('qualification_scope') == 'exact-source' and result.get('tested_source_sha') == source
             and retained.row.get('last_observation',{}).get('status') == 'VERIFIED')
        native = {'result':result, 'canonical_receipt':retained.row, 'verification':result['verification'], 'run_id':run}
        decision = 'NATIVE_QUALIFIED'
    else:
        need(set(selector) == {'policy','run_id','run_attempt','artifact_id'})
        for key in ('run_id','run_attempt','artifact_id'):
            checked_id(selector[key])
        native = release.verify(root, client, selector['policy'], selector['run_id'], selector['run_attempt'], selector['artifact_id'])
        need(native.get('schema') == release.FINAL and native.get('qualified_release') is True)
        prep = native['preparation']; slug, rid, source, tree = (prep[k] for k in ('repository','repository_id','target_sha','source_tree'))
        decision = 'NATIVE_QUALIFIED'
    identity(slug, s.SLUG); checked_id(rid); identity(source, s.SHA); identity(tree, s.SHA)
    provider = client.repository(slug)
    need(type(provider.get('id')) is int and provider.get('id') == rid and str(provider.get('full_name','')).casefold() == slug.casefold(), 'Repository identity drift')
    available = artifact_observations(client, slug, native, kind, selector)
    links = trust_edges(kind,root,ci_root,client,selector,native,slug,rid,source)
    if kind=='source-history':
        verifier_modules = (s,composition,q,release,merge,trust,evolution,adoption)
    else:
        verifier_modules = (s,composition,q,release,merge,trust)
    verifier_inventory = {mod.__name__:digest(files('devtool').joinpath(mod.__name__.rsplit('.',1)[-1]+'.py').read_bytes()) for mod in verifier_modules}
    if kind=='source-history':
        verifier_inventory['devtool.qualification_registry']=digest(files('devtool').joinpath('qualification_registry.py').read_bytes())
    if decision in ('COMPOSITE_QUALIFIED','NATIVE_QUALIFIED','HISTORICAL_VERIFIED'):
        trust.guard(rid,native,available,links,s.graph_hash(native))
    return {'schema':SCHEMA,'kind':kind,'repository':slug.casefold(),'repository_id':rid,'source_sha':source,
            'source_tree':tree,'native_decision':decision,'selector':selector,'native_receipt':native,
            'native_receipt_sha256':digest(canonical(native)),'artifact_observations':available,
            'verifier_code_sha256':s.graph_hash(verifier_inventory),
            'qualification_conferred':False, **({'trust_edges':links} if links else {})}


def _private(path, *, directory=False):
    info = path.lstat()
    need((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
         and info.st_uid == os.geteuid() and not info.st_mode & 0o077
         and (directory or info.st_nlink == 1), 'Registry storage is not private')


class Registry:
    """Private SQLite transactional index, no native receipt replacement.

    The primary key hashes the exact canonical observation. Journal recovery
    is delegated to SQLite, not an application replay. No mutable PASS field.
    """
    def __init__(self, directory):
        self.directory = Path(directory)
        need(self.directory.is_absolute() and self.directory.resolve(strict=True) == self.directory)
        _private(self.directory, directory=True)
        self.path = self.directory / 'qualification-evidence-v1.sqlite3'

    @contextmanager
    def transaction(self):
        # Only a private, caller-owned directory is supported. Refuse links
        # and unexpected existing sidecars, including interrupted journals
        # with unsafe modes. SQLite owns journal recovery under its lock.
        for suffix in ('','-journal','-wal','-shm'):
            path = Path(str(self.path)+suffix)
            if path.exists() or path.is_symlink():
                _private(path)
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os,'O_NOFOLLOW',0), 0o600)
        except FileExistsError:
            _private(self.path)
        else:
            os.close(fd)
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA synchronous=EXTRA')
            need(db.execute('PRAGMA synchronous').fetchone()[0]==3, 'Durable SQLite synchronization unavailable')
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                need(not db.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall())
                db.execute('CREATE TABLE observations (id TEXT PRIMARY KEY, raw BLOB NOT NULL, first_seen TEXT NOT NULL)')
                db.execute('CREATE TABLE facets (id TEXT REFERENCES observations(id), key TEXT, value TEXT, path TEXT, PRIMARY KEY(id,key,value,path))')
                db.execute('CREATE INDEX facet_lookup ON facets(key,value,id)')
                db.execute('CREATE TABLE revocations (id TEXT PRIMARY KEY, raw BLOB NOT NULL)')
                db.execute('PRAGMA user_version=1')
            else:
                need(version == 1, 'Unsupported registry schema; preserve historical database')
            objects=db.execute("SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
            need(objects==[('index','facet_lookup'),('table','facets'),('table','observations'),('table','revocations')], 'Unexpected registry schema objects')
            yield db
            db.commit()
        except BaseException:
            db.rollback(); raise
        finally:
            db.close()

    def _read(self, db, oid, raw):
        need(len(raw) <= MAX_BYTES and digest(raw) == oid, 'Registry observation digest mismatch')
        value = s.strict_json(raw)
        need(value.get('schema') == SCHEMA and canonical(value) == raw and value['qualification_conferred'] is False
             and digest(canonical(value['native_receipt'])) == value['native_receipt_sha256'])
        actual = db.execute('SELECT key,value,path FROM facets WHERE id=? ORDER BY key,value,path',(oid,)).fetchall()
        need(actual == facets(value), 'Registry search index differs from original receipt')
        return value, actual

    def record(self, kind, root, client, selector, *, ci_root=None):
        # No import of caller-provided PASS. Re-run the fixed native verifier.
        root = Path(root).resolve(strict=True)
        need(not self.directory.is_relative_to(root) and (ci_root is None or not self.directory.is_relative_to(Path(ci_root).resolve())))
        value = observe(kind,root,client,selector,ci_root=ci_root)
        raw = canonical(value); oid = digest(raw)
        with self.transaction() as db:
            existing = db.execute('SELECT raw FROM observations WHERE id=?',(oid,)).fetchone()
            if existing:
                self._read(db,oid,existing[0]); need(existing[0] == raw)
            else:
                db.execute('INSERT INTO observations VALUES (?,?,?)',(oid,raw,datetime.now(timezone.utc).isoformat()))
                db.executemany('INSERT INTO facets VALUES (?,?,?,?)',[(oid,*row) for row in facets(value)])
        return {'id':oid,'inserted':existing is None,'qualification_conferred':False,'native_decision':value['native_decision']}

    def revoke(self, repository_id, key, value, reason):
        checked_id(repository_id)
        need(key in {'observation_id','archive_sha256','artifact_sha256','sha256','policy_sha256','source_policy_sha256', 'native_receipt_sha256','producer_sha256','verifier_code_sha256','trust_policy_sha256'} and s.match(s.HEX,value) and reason in REASONS)
        row = {'schema':'devtool.qualification-registry-revocation.v1','repository_id':repository_id,'key':key,'value':value,'reason':reason}
        raw=canonical(row); rid=digest(raw)
        with self.transaction() as db:
            existing=db.execute('SELECT raw FROM revocations WHERE id=?',(rid,)).fetchone()
            if existing:
                need(existing[0] == raw)
            else:
                db.execute('INSERT INTO revocations VALUES (?,?)',(rid,raw))
        return {'id':rid,'inserted':existing is None,'qualification_conferred':False}

    def search(self, repository_id, filters=None, *, limit=100, after=None, bounded=False):
        checked_id(repository_id); filters=filters or {}
        need(type(limit) is int and 1 <= limit <= MAX_RESULTS and (after is None or s.match(s.HEX,after)))
        need(set(filters) <= DIGEST_FIELDS | NUMERIC_FIELDS | LABEL_FIELDS | {'native_receipt_sha256','observation_id'})
        need(all(isinstance(v,str) and 0 < len(v) <= 512 for v in filters.values()))
        matches=[]; page_bytes=0; more=False
        with self.transaction() as db:
            revocations=[]
            need(not db.execute('SELECT 1 FROM observations WHERE length(raw)>? LIMIT 1',(MAX_BYTES,)).fetchone(), 'Oversized registry observation')
            need(not db.execute('SELECT 1 FROM revocations WHERE length(raw)>? LIMIT 1',(MAX_BYTES,)).fetchone(), 'Oversized registry revocation')
            scanned = 0
            total = 0
            for rid, raw in db.execute('SELECT id,raw FROM revocations'):
                scanned += 1; total += len(raw)
                need(not bounded or (scanned <= trust.MAX_OBSERVATIONS and total <= trust.MAX_GRAPH_BYTES), 'Registry history scan exceeds bounds')
                need(digest(raw)==rid and len(raw)<=MAX_BYTES)
                r=s.strict_json(raw);need(canonical(r)==raw and r.get('schema')=='devtool.qualification-registry-revocation.v1')
                if r['repository_id']==repository_id:
                    revocations.append(r)
            trust_rules = trust.local_rules(repository_id)
            trust_denied = set()
            if trust_rules:
                def observations():
                    total = 0
                    for count, (oid, raw) in enumerate(db.execute('SELECT id,raw FROM observations ORDER BY id'), 1):
                        total += len(raw)
                        need(count <= trust.MAX_OBSERVATIONS and total <= trust.MAX_GRAPH_BYTES, 'Trust registry scan exceeds bounds')
                        row, _ = self._read(db, oid, raw)
                        if row['repository_id'] == repository_id:
                            yield oid, row
                trust_denied = trust.closure(trust_rules, observations())
            # Query the immutable primary records, not a possibly incomplete
            # secondary index; verify each candidate's full projection.
            for oid, raw, first_seen in db.execute('SELECT id,raw,first_seen FROM observations WHERE id>? ORDER BY id',(after or '',)):
                scanned += 1; total += len(raw)
                need(not bounded or (scanned <= trust.MAX_OBSERVATIONS and total <= trust.MAX_GRAPH_BYTES), 'Registry history scan exceeds bounds')
                timestamp(first_seen)
                row, index=self._read(db,oid,raw)
                if row['repository_id'] != repository_id:
                    continue
                values={(k,v) for k,v,_ in index} | {('observation_id',oid),('native_receipt_sha256',row['native_receipt_sha256'])}
                if not set(filters.items()) <= values:
                    continue
                # A revoked archive digest also matches its native artifact
                # digest or origin, regardless of the particular field name.
                hashes={v for _,v in values if s.match(s.HEX,v)}
                revoked=[r for r in revocations if (r['key'],r['value']) in values or (r['key']!='observation_id' and r['value'] in hashes)]
                trust_revoked = bool(trust.tokens(oid, row['native_receipt_sha256'], row['native_receipt'], row.get('artifact_observations', []), row.get('verifier_code_sha256')) & trust_denied)
                expired=any(a['expires_at'] is not None and timestamp(a['expires_at']) <= datetime.now(timezone.utc) for a in row['artifact_observations'])
                if len(matches)>=limit or (matches and page_bytes+len(raw)>MAX_BYTES):
                    more=True; break
                page_bytes+=len(raw)
                matches.append({'id':oid,'first_observed_at':first_seen,'matched_facets':[list(f) for f in index if (f[0],f[1]) in filters.items()], 'status':'REVOKED' if revoked or trust_revoked else 'EXPIRED' if expired else 'REVERIFY_REQUIRED',
                                'revocations':revoked, **({'trust_revoked':True} if trust_revoked else {}), 'observation':row,'qualification_conferred':False})
        return {'records':matches,'next_after':matches[-1]['id'] if more else None,'qualification_conferred':False}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry',type=Path,help='Explicit existing private directory; default is canonical Devtool XDG state')
    sub=parser.add_subparsers(dest='action',required=True)
    record=sub.add_parser('observe'); record.add_argument('--repo',type=Path,required=True)
    record.add_argument('--ci24-repo',type=Path); record.add_argument('--kind',choices=KINDS,required=True)
    record.add_argument('--selector',type=Path,required=True);record.add_argument('--selector-sha256',required=True)
    search=sub.add_parser('search');search.add_argument('--repository-id',type=int,required=True)
    search.add_argument('--filter',action='append',default=[]);search.add_argument('--limit',type=int,default=100);search.add_argument('--after')
    adopt=sub.add_parser('plan-history');adopt.add_argument('--repo',type=Path,required=True)
    adopt.add_argument('--selection',type=Path,required=True);adopt.add_argument('--selection-sha256',required=True)
    revoke=sub.add_parser('revoke');revoke.add_argument('--repository-id',type=int,required=True);revoke.add_argument('--key',required=True)
    revoke.add_argument('--value',required=True);revoke.add_argument('--reason',choices=REASONS,required=True)
    try:
        args=parser.parse_args(argv)
        path=args.registry
        if path is None:
            from .xdg import state_dir
            from .storage_layout import ensure_private_storage_dir
            path=state_dir()/'qualification-evidence'
            if args.action=='observe':
                need(not path.resolve().is_relative_to(args.repo.resolve()) and
                     (args.ci24_repo is None or not path.resolve().is_relative_to(args.ci24_repo.resolve())))
            if args.action!='plan-history':
                ensure_private_storage_dir(path)
        registry=None if args.action=='plan-history' and not path.exists() and not path.is_symlink() else Registry(path)
        if args.action=='observe':
            raw=s.strict_json(pinned_read(args.selector,args.selector_sha256,limit=65536))
            result=registry.record(args.kind,args.repo,merge._client('auto'),raw,ci_root=args.ci24_repo)
        elif args.action=='plan-history':
            from . import qualification_history_adoption as adoption
            raw=s.strict_json(pinned_read(args.selection,args.selection_sha256,limit=65536))
            result=adoption.plan(args.repo,merge._client('auto'),registry,raw)
        elif args.action=='search':
            pairs=[f.split('=',1) for f in args.filter]; filters=dict(pairs);need(len(filters)==len(pairs))
            result=registry.search(args.repository_id,filters,limit=args.limit,after=args.after)
        else:
            result=registry.revoke(args.repository_id,args.key,args.value,args.reason)
        print(json.dumps(result,sort_keys=True));return 0
    except s.ERRORS+(sqlite3.Error,RuntimeError,OverflowError,TypeError):
        print('QUALIFICATION_REGISTRY_REFUSED',file=sys.stderr);return 2


if __name__=='__main__':
    raise SystemExit(main())
