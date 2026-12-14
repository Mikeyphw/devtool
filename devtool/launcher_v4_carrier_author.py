"""Private deterministic native carrier authoring using the pinned Showcase builder.

This is an author-side adapter, not another carrier, installer, qualifier, or
native executor. Inputs must be selected from independently verified authority.
Only the existing pinned validators and native behavioral tests may qualify a
candidate for delivery. No package or runtime code is imported by this module.
"""
from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, replace

from . import launcher_v4_package as p
from .launcher_contract_v3 import exclusive_write
from .launcher_runtime_compat import require_version
from .launcher_v4_install import build as build_shared, verify_build, MAX_LAUNCHER
from .native_runtime_preflight import attest_runtime, _git
from .native_source_identity import separate

BASELINE_SCHEMA = 'agent.ordenator.showcase-baseline.v1'
INNER_SCHEMA = 'agent.native-implementation-carrier.v1'
RESULT_SCHEMA = 'devtool.launcher-carrier-author-result.v1'
MUTABLE = {'manifest.json', 'payload/native.pyz'}
INNER_ROSTER = {'__main__.py', 'binding.json', 'launcher.pyz', 'payload.zip'}
MAX_SMALL = 2 * 1024 * 1024


def _pin(raw: bytes) -> dict:
    return {'sha256': p.sha(raw), 'size': len(raw)}


def _member_bytes(raw: bytes, expected: set[str] | None = None) -> dict[str, bytes]:
    """Independent bounded readback; the canonical builder owns format admission."""
    p.require(0 < len(raw) <= p.MAX_ARCHIVE, 'carrier archive size')
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        infos = z.infolist()
        names = [p.safe_name(i.orig_filename) for i in infos]
        p.require(0 < len(infos) <= 32 and len({x.casefold() for x in names}) == len(names)
                  and (expected is None or set(names) == expected), 'carrier member roster differs')
        p.require(sum(i.file_size for i in infos) <= p.MAX_ARCHIVE and not z.comment,
                  'carrier expansion or comment refused')
        for i, name in zip(infos, names):
            p.require(i.filename == name and not i.is_dir() and not (i.flag_bits & 1)
                      and stat.S_IFMT(i.external_attr >> 16) == stat.S_IFREG
                      and i.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
                      'unsafe carrier member')
        return {i.filename: z.read(i) for i in infos}


def _file_pin(row: dict, path: Path, *, limit: int = p.MAX_ARCHIVE) -> bytes:
    p.require(isinstance(row, dict) and type(row.get('size')) is int, 'invalid authority file pin')
    raw = p.pinned_read(path, row.get('sha256'), limit=limit)
    p.require(len(raw) == row['size'], 'authority file size differs')
    return raw


@dataclass(frozen=True)
class Authority:
    baseline_sha256: str
    builder: bytes
    foundation: bytes
    runner_sha256: str
    shared_sha256: str
    shared_size: int
    historical_shared_sha256: str
    merge_shared_sha256: str | None = None
    merge_shared_size: int = 0
    delete_shared_sha256: str | None = None
    delete_shared_size: int = 0
    default_lifecycle_approvals: bool = False
    eor_shared_sha256: str | None = None
    eor_shared_size: int = 0
    eor_reader_successors: tuple[tuple[str, int], ...] = ()

    def eor_readers(self) -> tuple[tuple[str, int], ...]:
        original = ((self.eor_shared_sha256, self.eor_shared_size),) if self.eor_shared_sha256 else ()
        return original + self.eor_reader_successors

    def admits_eor(self, shared: bytes) -> bool:
        digest = p.sha(shared)
        for admitted, size in self.eor_readers():
            if digest == admitted:
                p.require(len(shared) == size, 'EOR shared size differs')
                return True
        return False


def authority(baseline: Path, expected: str, showcase: Path, *, _lineage=()) -> Authority:
    """Read only the separately selected, authenticated baseline and pinned inputs.

    The caller resolves the canonical operating contract/companion chain. A
    digest copied from the input itself is not independent authority.
    """
    p.require(expected not in _lineage and len(_lineage) < 16, 'cyclic or excessive reviewed carrier lineage')
    raw = p.pinned_read(baseline, expected, limit=p.MAX_JSON)
    doc = p.strict_json(raw)
    p.require(doc.get('schema') == BASELINE_SCHEMA and doc.get('version') == '4.1.0'
              and doc.get('reference_only') is True, 'unsupported Showcase authority')

    def asset(row, limit=p.MAX_ARCHIVE):
        name = p.safe_name(row['file'])
        p.require('/' not in name, 'authority sibling must be a filename')
        return _file_pin(row, showcase / name, limit=limit)

    builder = asset(doc['builder'], MAX_SMALL)
    foundation = asset(doc['foundation'], MAX_SMALL)
    runner = asset(doc['runner'], MAX_SMALL)
    runner_version = doc.get('runner_version')
    # v1.144 admits only the exact locale engine pair, not a new runner or
    # a general exception to historical carrier compatibility.
    if 'android_resource_compatibility' in doc:
        locale = doc['android_resource_compatibility']
        p.require(expected == 'f582f400fabe666f32ba4be326e693499b34a2f267c6b502e3b34fd7e93e781a'
                  and isinstance(locale, dict)
                  and set(locale) == {'schema', 'previous_baseline', 'qualification'}
                  and locale['schema'] == 'agent.ordenator.android-locale-compatibility.v1',
                  'unreviewed Android locale authority')
        previous = locale['previous_baseline']
        previous_doc = p.strict_json(asset(previous, p.MAX_JSON))
        prior = authority(showcase / p.safe_name(previous['file']), previous['sha256'], showcase,
                          _lineage=(*_lineage, expected))
        changed = {'builder', 'foundation', 'android_resource_compatibility'}
        p.require({k: v for k, v in doc.items() if k not in changed} ==
                  {k: v for k, v in previous_doc.items() if k not in changed}
                  and runner_version == '4.1.13' and p.sha(runner) == prior.runner_sha256,
                  'Android locale historical authority changed')
        # The exact qualification archive is independently pinned by the
        # committed baseline. Its full behavioral verification belongs to
        # the pinned common qualifier, not this structural author.
        asset(locale['qualification'])
        return replace(prior, baseline_sha256=expected, builder=builder, foundation=foundation)
    # A new common runner may be admitted only by a separately authenticated
    # baseline and a complete, versioned successor receipt. Reuse the entire
    # verified predecessor authority; never infer approval semantics from a
    # version number, and never rebind historical readers or qualifications.
    successor = doc.get('successor_compatibility')
    if successor is not None:
        p.require(isinstance(successor, dict) and set(successor) == {
            'schema', 'protocol_major', 'approval_semantics', 'previous_baseline',
            'qualification', 'qualification_archive'}, 'invalid reviewed carrier successor')
        p.require(successor['schema'] == 'agent.ordenator.carrier-successor.v1'
                  and type(successor['protocol_major']) is int and successor['protocol_major'] == 1
                  and successor['approval_semantics'] == 'default-lifecycle-separate-merge-v1',
                  'unsupported reviewed carrier successor protocol')
        p.require(isinstance(runner_version, str) and re.fullmatch(r'4\.1\.(?:[0-9]+)', runner_version),
                  'unsupported runner version family')
        prev = successor['previous_baseline']
        previous_bytes = asset(prev, p.MAX_JSON)
        previous_doc = p.strict_json(previous_bytes)
        prior = authority(showcase / p.safe_name(prev['file']), prev['sha256'], showcase,
                          _lineage=(*_lineage, expected))
        p.require(prior.default_lifecycle_approvals and
                  isinstance(previous_doc.get('runner_version'), str) and
                  re.fullmatch(r'4\.1\.(?:[0-9]+)', previous_doc['runner_version']) and
                  int(runner_version.rsplit('.', 1)[1]) > int(previous_doc['runner_version'].rsplit('.', 1)[1]),
                  'reviewed carrier successor version or approval semantics differ')
        replaced = {'builder', 'foundation', 'runner', 'runner_version', 'qualification',
                    'runner_qualification', 'successor_compatibility'}
        # A new EOR reader may only be added by its separately pinned common
        # qualification. Once enrolled, its historical identity is immutable.
        new_eor = 'eor_compatibility' in doc and 'eor_compatibility' not in previous_doc
        if new_eor:
            replaced.add('eor_compatibility')
        old_readers = previous_doc.get('eor_reader_successors', [])
        readers = doc.get('eor_reader_successors', [])
        p.require(type(old_readers) is list and type(readers) is list
                  and readers[:len(old_readers)] == old_readers
                  and ('eor_reader_successors' not in previous_doc or 'eor_reader_successors' in doc)
                  and ('eor_reader_successors' not in doc or bool(readers))
                  and (not readers or (prior.eor_shared_sha256 is not None and not new_eor)),
                  'historical EOR reader successor roster changed')
        replaced.add('eor_reader_successors')
        p.require({k: v for k, v in doc.items() if k not in replaced} ==
                  {k: v for k, v in previous_doc.items() if k not in replaced},
                  'historical carrier authority changed')
        review = p.strict_json(asset(successor['qualification'], MAX_SMALL))
        p.require(set(review) == {'schema', 'status', 'protocol_major', 'approval_semantics',
                                 'runner_version', 'previous_baseline', 'assets', 'qualification_archive',
                                 'outer_protocol_unchanged', 'historical_profiles_unchanged'}
                  and review['schema'] == 'agent.ordenator.carrier-successor-qualification.v1'
                  and review['status'] == 'PASS'
                  and type(review['protocol_major']) is int and review['protocol_major'] == successor['protocol_major']
                  and review['approval_semantics'] == successor['approval_semantics']
                  and review['runner_version'] == runner_version
                  and review['previous_baseline'] == prev
                  and review['assets'] == {'builder': _pin(builder), 'foundation': _pin(foundation),
                                            'runner': _pin(runner)}
                  and review['outer_protocol_unchanged'] is True
                  and review['historical_profiles_unchanged'] is True
                  and review['qualification_archive'] == successor['qualification_archive'] == doc['runner_qualification']
                  and successor['qualification'] == doc['qualification'], 'reviewed carrier successor evidence differs')
        asset(successor['qualification_archive'])
        eor_hash, eor_size = prior.eor_shared_sha256, prior.eor_shared_size
        admitted = list(prior.eor_reader_successors)

        def admit_reader(row):
            profile = p.obj(row, {'schema', 'shared_file', 'runtime_commit',
                                                     'runtime_tree', 'qualification'}, 'EOR common compatibility')
            p.require(profile['schema'] == 'agent.ordenator.eor-carrier.v1', 'unsupported EOR common compatibility')
            shared = asset(profile['shared_file'], MAX_LAUNCHER)
            digest, size = p.sha(shared), len(shared)
            p.require(digest not in (prior.shared_sha256, prior.historical_shared_sha256,
                                     prior.merge_shared_sha256, prior.delete_shared_sha256, eor_hash,
                                     *(identity for identity, _ in admitted)) and
                      verify_build(shared)['version'] == '4.5.0', 'EOR shared reader differs')
            members = p.zip_members(shared)
            p.require({'devtool/execution_identity.py', 'devtool/native_refusal.py',
                       'devtool/notification_broker.py', 'devtool/android_live_hud.py'} <= set(members),
                      'EOR reader missing required forward modules')
            p.token(profile['runtime_commit'], p.GIT, 'EOR producer commit')
            p.token(profile['runtime_tree'], p.GIT, 'EOR producer tree')
            qualification = p.strict_json(asset(profile['qualification'], MAX_SMALL))
            p.require(qualification == {
                'schema': 'agent.ordenator.eor-carrier-qualification.v1', 'status': 'PASS',
                'previous_baseline': prev, 'assets': review['assets'], 'shared': _pin(shared),
                'runtime_commit': profile['runtime_commit'], 'runtime_tree': profile['runtime_tree'],
                'qualification_archive': successor['qualification_archive'],
                'historical_profiles_unchanged': True, 'outer_protocol_unchanged': True,
                'routes': ['standard', 'deletion', 'reviewed-merge'],
            }, 'EOR common qualification differs')
            return digest, size

        if new_eor:
            eor_hash, eor_size = admit_reader(doc['eor_compatibility'])
        for row in readers[len(old_readers):]:
            admitted.append(admit_reader(row))
        return Authority(expected, builder, foundation, p.sha(runner), prior.shared_sha256,
                         prior.shared_size, prior.historical_shared_sha256, prior.merge_shared_sha256,
                         prior.merge_shared_size, prior.delete_shared_sha256, prior.delete_shared_size,
                         prior.default_lifecycle_approvals, eor_hash, eor_size, tuple(admitted))
    p.require('eor_compatibility' not in doc and 'eor_reader_successors' not in doc,
              'EOR profile requires reviewed common successor')
    p.require(runner_version in (None, '4.1.0', '4.1.1', '4.1.2', '4.1.3', '4.1.4', '4.1.5'),
              'unreviewed runner approval semantics')
    defaults = runner_version in ('4.1.2', '4.1.3', '4.1.4', '4.1.5')
    p.require(not defaults or isinstance(doc.get('approval_compatibility'), dict)
              and doc['approval_compatibility'].get('outer_protocol_unchanged') is True,
              'runner approval compatibility missing')
    capacity = doc['capacity_compatibility']['shared_file']
    shared = asset(capacity, MAX_LAUNCHER)
    historical = p.token(doc['historical_native_shared_sha256'], p.SHA, 'historical shared pin')
    p.require(p.sha(shared) == doc['native_shared_sha256'] and p.sha(shared) != historical,
              'reviewed shared pair differs')
    # Never infer compatible authority from a version string or a matching basename.
    merge_shared = None
    if 'reviewed_merge_compatibility' in doc:
        row = doc['reviewed_merge_compatibility']
        merge_shared = asset(row['shared_file'], MAX_LAUNCHER)
        p.require(p.sha(merge_shared) not in (p.sha(shared), historical) and
                  verify_build(merge_shared)['version'] == '4.5.0', 'reviewed merge shared pair differs')
    delete_shared = None
    if 'deletion_compatibility' in doc:
        row = doc['deletion_compatibility']
        p.require(row['protocol'] == p.DELETE_CONTRACT and row['standard_protocol_unchanged'] is True,
                  'deletion common compatibility differs')
        delete_shared = asset(row['shared_file'], MAX_LAUNCHER)
        p.require(p.sha(delete_shared) not in (p.sha(shared), historical, p.sha(merge_shared) if merge_shared else None)
                  and verify_build(delete_shared)['version'] == '4.5.0', 'deletion shared pair differs')
        evidence = p.strict_json(asset(row['qualification'], MAX_SMALL))
        p.require(evidence.get('schema') == 'agent.ordenator.deletion-compatibility.v1'
                  and evidence.get('status') == 'PASS' and evidence.get('standard_protocol_unchanged') is True
                  and evidence.get('shared') == _pin(delete_shared)
                  and all(evidence.get(key) == row.get(key) for key in
                          ('runtime_commit', 'runtime_tree', 'runtime_inventory_sha256')),
                  'deletion compatibility evidence differs')
        if evidence.get('builder') != _pin(builder) or evidence.get('foundation') != _pin(foundation):
            # NLS-HF01 upgraded the common outer builder, reference and runner
            # while retaining the admitted deletion reader. Verify both ends of
            # that exact successor receipt; do not rewrite the historical proof
            # or infer compatibility merely from a newer version string.
            successor = doc.get('hf01_compatibility')
            p.require(isinstance(successor, dict), 'deletion compatibility successor missing')
            review = p.strict_json(asset(successor['qualification'], MAX_SMALL))
            previous = successor.get('previous')
            p.require(isinstance(previous, dict)
                      and review.get('schema') == 'agent.ordenator.hf01-compatibility.v1'
                      and review.get('status') == 'PASS'
                      and review.get('historical_profiles_unchanged') is True
                      and review.get('outer_protocol_unchanged') is True
                      and review.get('previous') == previous
                      and review.get('assets') == {'builder': _pin(builder), 'foundation': _pin(foundation),
                                                   'runner': _pin(runner)}
                      and review.get('qualification_archive') == doc.get('runner_qualification')
                      and all(key in successor and review.get(key) == successor[key] for key in
                              ('runtime_commit', 'runtime_tree', 'runtime_inventory_sha256', 'behavioral_scope')),
                      'deletion compatibility successor evidence differs')
            # The baseline points at both the old and new exact artifacts.
            # Verify old bytes as well as the recorded identities, before the
            # new builder may execute. The old shared reader never changes.
            p.require(evidence.get('builder') == _pin(asset(previous['builder'], MAX_SMALL))
                      and evidence.get('foundation') == _pin(asset(previous['foundation'], MAX_SMALL))
                      and evidence.get('runner') == _pin(asset(previous['runner'], MAX_SMALL))
                      and evidence.get('qualification_archive') == previous.get('runner_qualification'),
                      'deletion compatibility predecessor evidence differs')
            asset(previous['runner_qualification'])
            asset(doc['runner_qualification'])
    return Authority(expected, builder, foundation, p.sha(runner), p.sha(shared), len(shared), historical,
                     p.sha(merge_shared) if merge_shared else None, len(merge_shared) if merge_shared else 0,
                     p.sha(delete_shared) if delete_shared else None, len(delete_shared) if delete_shared else 0, defaults)


def _package(data: bytes, shared: bytes, auth: Authority, runtime: Path) -> tuple[p.Package, dict]:
    package = p.load_bytes(data, p.sha(data))
    p.require(package.protocol in (p.PROJECT_SCHEMA,p.MERGE_SCHEMA) and package.kind == 'standalone'
              and len(package.entries) == 1 and package.previous is None, 'standalone data v2 required')
    shared_hash = p.sha(shared)
    eor = auth.admits_eor(shared)
    deletes = False
    if package.protocol==p.MERGE_SCHEMA:
        descriptor,bundle=package.merge()
        manifest={**descriptor,'source':p.merge_source(descriptor['binding'])}
        payload={}
        p.require(eor or (auth.merge_shared_sha256 is not None and shared_hash==auth.merge_shared_sha256 and len(shared)==auth.merge_shared_size and verify_build(shared)['version']=='4.5.0'),'reviewed merge shared pair not admitted')
    else:
        manifest, payload = package.native()
        deletes = manifest.get('deletion_contract') == p.DELETE_CONTRACT
        if deletes:
            p.require(eor or (auth.delete_shared_sha256 is not None and shared_hash==auth.delete_shared_sha256
                      and len(shared)==auth.delete_shared_size), 'deletion-capable shared carrier requires separate common admission')
    pin = manifest['devtool']
    if package.protocol!=p.MERGE_SCHEMA and not deletes and not eor:
        p.require(shared_hash in (auth.shared_sha256, auth.historical_shared_sha256), 'unreviewed shared Launcher')
    expanded = shared_hash == auth.shared_sha256
    p.require(not expanded or len(shared) == auth.shared_size, 'shared size differs')
    build = verify_build(shared)
    p.require(build['version'] == ('4.5.0' if eor or package.protocol==p.MERGE_SCHEMA or deletes else '4.4.3' if expanded else '4.4.0'), 'shared version/pair mismatch')
    rt = attest_runtime(runtime, pin['runtime_compatibility'])
    p.require((rt.commit, rt.tree, rt.module_blob, rt.schema_blob) ==
              (pin['source_sha'], pin['source_tree'], pin['module_blob'], pin['schema_blob']),
              'exact carrier runtime differs')
    if eor:
        p.require(build_shared(runtime) == shared, 'EOR shared reader differs from attested runtime source')
    source = _git(runtime, 'show', rt.commit + ':devtool/launcher_v4_package.py')
    versions = re.findall(r"^VERSION = '([0-9]+\.[0-9]+\.[0-9]+)'$", source, re.M)
    p.require(len(versions) == 1, 'native Launcher version marker missing')
    require_version(versions[0], {'major': 4, 'minimum': build['version']})
    if package.protocol==p.MERGE_SCHEMA:
        p.require("MERGE_SCHEMA = 'devtool.launcher-reviewed-merge.v1'" in source, 'runtime reviewed merge protocol unavailable')
        if descriptor['binding']['schema']==p.MERGE_SUCCESSOR_SCHEMA:
            p.require('MERGE_SUCCESSOR_SCHEMA = '+repr(p.MERGE_SUCCESSOR_SCHEMA) in source and eor,
                      'runtime lacks independently admitted reviewed successor support')
        return package,manifest
    count = len(manifest['inventory'])
    payload_bytes = sum(map(len, payload.values()))
    if deletes:
        p.require_deletion_runtime(source)
    if not expanded and not deletes and not eor:
        p.require(count <= 48 and payload_bytes <= 6 * 1024 * 1024, 'historical shared capacity exceeded')
    p.require_inventory_runtime(source, count, payload_bytes)
    if package.profile().get('schema') == p.FORWARD_SCHEMA:
        p.require_forward_runtime(source)
    return package, manifest


def _eor_bootstrap(auth: Authority, shared: bytes) -> bytes:
    p.require(auth.admits_eor(shared), 'EOR common carrier not admitted')
    with zipfile.ZipFile(io.BytesIO(auth.builder)) as z:
        code = z.read('ordenator/native_carrier_eor.py')
    # The pinned builder derives successor entrypoints from the original
    # EOR entrypoint by substituting its single exact reader identity.
    original = auth.eor_shared_sha256.encode()
    p.require(code.count(original) == 1, 'EOR bootstrap original reader binding differs')
    return code.replace(original, p.sha(shared).encode())


def _inner(raw: bytes, data: bytes, shared: bytes, auth: Authority, package: p.Package, manifest: dict) -> None:
    members = _member_bytes(raw, INNER_ROSTER)
    p.require(members['payload.zip'] == data and members['launcher.pyz'] == shared, 'embedded data/shared bytes differ')
    eor = auth.admits_eor(shared)
    with zipfile.ZipFile(io.BytesIO(auth.builder)) as z:
        expected_code = z.read('ordenator/native_carrier_eor.py' if eor else 'ordenator/native_carrier.py')
    if eor:
        expected_code = _eor_bootstrap(auth, shared)
    elif package.protocol==p.MERGE_SCHEMA:
        expected_code = expected_code.replace(auth.shared_sha256.encode(), auth.merge_shared_sha256.encode())
    elif manifest.get('deletion_contract') == p.DELETE_CONTRACT:
        p.require(auth.delete_shared_sha256 is not None, 'deletion shared pair not admitted')
        expected_code = expected_code.replace(auth.shared_sha256.encode(), auth.delete_shared_sha256.encode())
    elif p.sha(shared) == auth.historical_shared_sha256:
        expected_code = expected_code.replace(auth.shared_sha256.encode(), auth.historical_shared_sha256.encode())
    p.require(members['__main__.py'] == expected_code, 'carrier bootstrap differs from reviewed builder')
    binding = {'schema': INNER_SCHEMA, 'entry': package.current, 'source': manifest['source'],
               'runtime': {'commit': manifest['devtool']['source_sha'], 'tree': manifest['devtool']['source_tree']},
               'post_tree': package.entry()['post_tree'],
               'members': {n: _pin(v) for n, v in members.items() if n != 'binding.json'}}
    p.require(p.strict_json(members['binding.json']) == binding, 'carrier source/runtime or member binding differs')


def _private_root(root: Path) -> Path:
    root = root.expanduser().absolute()
    p.require(root.is_dir() and not any(q.is_symlink() for q in (root, *root.parents))
              and root.resolve() == root and root.stat().st_uid == os.geteuid()
              and not root.stat().st_mode & 0o077, 'private authoring directory required')
    return root


def _stage(root: Path, name: str, raw: bytes) -> Path:
    path = root / name
    exclusive_write(path, raw)
    p.require(p.pinned_read(path, p.sha(raw)) == raw, 'private stage drift')
    return path


def _invoke(builder: Path, root: Path, *argv: str) -> dict:
    # A pinned, privately staged authoring tool, never package-supplied code.
    env = {**os.environ, 'TMPDIR': str(root), 'PYTHONDONTWRITEBYTECODE': '1'}
    proc = subprocess.run([sys.executable, '-I', '-B', str(builder), *argv], cwd=root,
                          env=env, capture_output=True, timeout=120, check=False)
    p.require(proc.returncode == 0, 'canonical builder refused or failed')
    return p.strict_json(proc.stdout)


def _read_output(path: Path, report: dict) -> bytes:
    return _file_pin(p.obj(report, {'sha256', 'size'}, 'builder output'), path)


def _twice(scratch: Path, auth: Authority, callback) -> bytes:
    results = []
    for _ in range(2):
        with tempfile.TemporaryDirectory(prefix='carrier-author-', dir=_private_root(scratch)) as directory:
            root = Path(directory)
            builder = _stage(root, 'builder.pyz', auth.builder)
            results.append(callback(root, builder))
    p.require(results[0] == results[1], 'independent deterministic rebuild differs')
    return results[0]


def build_inner(data: bytes, shared: bytes, auth: Authority, runtime: Path, scratch: Path) -> bytes:
    package, manifest = _package(data, shared, auth, runtime)

    def build(root, builder):
        data_path = _stage(root, 'payload.zip', data)
        shared_path = _stage(root, 'launcher.pyz', shared)
        output = root / 'inner.pyz'
        report = _invoke(builder, root, 'create-inner', '--data', str(data_path), '--data-sha256', p.sha(data),
                         '--shared', str(shared_path), '--output', str(output))
        result = _read_output(output, report)
        _inner(result, data, shared, auth, package, manifest)
        return result

    result = _twice(scratch, auth, build)
    _package(data, shared, auth, runtime)  # runtime must remain clean and exact
    return result


def build_outer(inner: bytes, inner_sha256: str, auth: Authority, runtime: Path, scratch: Path) -> bytes:
    """Derive a private outer candidate from the exact independently reviewed inner.

    The caller must complete the independent inner gate before this step for a
    standard delivery. This function verifies structural binding, not the gate.
    Final behavioral qualification is still mandatory and never inferred here.
    """
    p.require(p.sha(inner) == p.token(inner_sha256, p.SHA, 'independent inner pin'), 'inner digest differs')
    members = _member_bytes(inner, INNER_ROSTER)
    data, shared = members['payload.zip'], members['launcher.pyz']
    package, manifest = _package(data, shared, auth, runtime)
    _inner(inner, data, shared, auth, package, manifest)
    original = _member_bytes(auth.foundation)
    p.require(p.strict_json(original['manifest.json']).get('reference') is True,
              'immutable reference foundation required')

    def build(root, builder):
        foundation = _stage(root, 'foundation.pyz', auth.foundation)
        inner_path = _stage(root, 'inner.pyz', inner)
        output = root / 'outer.pyz'
        common = ('--foundation', str(foundation), '--foundation-sha256', p.sha(auth.foundation),
                  '--inner-sha256', inner_sha256)
        report = _invoke(builder, root, 'build', *common, '--inner', str(inner_path), '--output', str(output))
        result = _read_output(output, report)
        check = _invoke(builder, root, 'verify', *common, '--artifact', str(output), '--artifact-sha256', p.sha(result))
        p.require(check.get('schema') == 'agent.ordenator.authoring-verification.v1'
                  and check.get('artifact_sha256') == p.sha(result) and check.get('inner_sha256') == inner_sha256
                  and check.get('foundation_sha256') == p.sha(auth.foundation)
                  and check.get('structural_only') is True, 'builder verification receipt differs')
        actual = _member_bytes(result, set(original))
        p.require(actual['payload/native.pyz'] == inner and all(actual[n] == original[n] for n in original if n not in MUTABLE)
                  and p.strict_json(actual['manifest.json']).get('reference') is False, 'outer immutable engine or inner differs')
        p.require(p.pinned_read(foundation, p.sha(auth.foundation)) == auth.foundation, 'foundation changed')
        return result

    result = _twice(scratch, auth, build)
    _package(data, shared, auth, runtime)
    return result


def review_consumer(raw: bytes, expected_sha256: str, auth: Authority, runtime: Path,
                    repo: Path, post_commit: str, scratch: Path, *,
                    installation: Path | None = None) -> dict:
    """Read-only compatibility review of an independently selected existing carrier.

    Verify the exact immutable envelope, native source delta and test placement
    without executing a consumer package, rewriting history, installing an
    engine, or granting any native/hosted acceptance. CI24 applicability is
    a separate exact-post-source observation, not the data recipe's hosted
    test placement. Optional installed state is a snapshot, not a prerequisite.
    """
    from .launcher_v4_author import committed_delta
    from .launcher_v4_native import prove_post_tree, verify_profile_source
    from .native_repository import identity
    from .ci24_profiles import discover
    from .launcher_v4_install import inspect as inspect_installation

    p.require(p.sha(raw) == p.token(expected_sha256, p.SHA, 'independent outer pin'),
              'outer digest differs')
    p.require(separate(repo.resolve(), runtime.resolve()), 'consumer runtime overlaps project')
    scratch = _private_root(scratch)
    protected = [repo, runtime] + ([installation] if installation is not None else [])
    p.require(all(separate(scratch, path.resolve()) for path in protected),
              'consumer review scratch overlaps protected input')
    original = _member_bytes(auth.foundation)
    actual = _member_bytes(raw, set(original))
    p.require(all(actual[n] == original[n] for n in original if n not in MUTABLE)
              and p.strict_json(actual['manifest.json']).get('reference') is False,
              'non-delivery or changed outer foundation')
    inner = actual['payload/native.pyz']
    members = _member_bytes(inner, INNER_ROSTER)
    data, shared = members['payload.zip'], members['launcher.pyz']
    package, manifest = _package(data, shared, auth, runtime)
    _inner(inner, data, shared, auth, package, manifest)
    source = manifest['source']
    post = p.token(post_commit, p.GIT, 'independent consumer post commit')
    before = identity(repo, clean=True)
    p.require(before['repository'].casefold() == source['repository'].casefold()
              and before['branch'] == source['branch']
              and before['source_sha'] == post
              and before['source_tree'] == package.entry(package.current)['post_tree'],
              'reviewed consumer checkout differs')
    p.require(_git(repo, 'rev-parse', source['source_sha'] + '^{tree}') == source['source_tree'],
              'consumer base tree differs')
    if package.protocol==p.MERGE_SCHEMA:
        from .native_merge_delivery import verify_checkout, reviewed_bundle_objects
        descriptor,bundle=package.merge();verify_checkout(repo,descriptor['binding'])
        p.require(post==descriptor['binding']['merge_commit'],'consumer merge commit differs')
        with tempfile.TemporaryDirectory(prefix='merge-review-',dir=scratch) as directory:
            path=_stage(Path(directory),'source.bundle',bundle)
            with reviewed_bundle_objects(repo,descriptor['binding'],path,descriptor['bundle_sha256']) as isolated:
                from .partition_publication import require_runtime_reader
                require_runtime_reader(isolated,descriptor['binding'],runtime,descriptor['devtool']['source_sha'])
        placement={'status':'INDEPENDENT_SOURCE_QUALIFICATION_REQUIRED','hosted_acceptance':'PENDING'}
    else:
        inventory, payload = committed_delta(repo, source['source_sha'], post)
        _, expected_payload = package.native()
        p.require(inventory == manifest['inventory'] and payload == expected_payload,
                  'consumer exact committed delta differs')
        prove_post_tree(repo, manifest, payload, before['source_tree'])
        placement = verify_profile_source(repo, manifest, payload, package.profile(), dependencies=False)
    provider = discover(repo, post, source['repository'])
    p.require(provider.get('source') == post and provider.get('repository') == source['repository'],
              'CI24 provider observation differs')
    with tempfile.TemporaryDirectory(prefix='carrier-review-', dir=_private_root(scratch)) as directory:
        root = Path(directory)
        builder = _stage(root, 'builder.pyz', auth.builder)
        foundation = _stage(root, 'foundation.pyz', auth.foundation)
        artifact = _stage(root, 'outer.pyz', raw)
        check = _invoke(builder, root, 'verify', '--foundation', str(foundation),
                        '--foundation-sha256', p.sha(auth.foundation), '--inner-sha256', p.sha(inner),
                        '--artifact', str(artifact), '--artifact-sha256', expected_sha256)
        p.require(check.get('schema') == 'agent.ordenator.authoring-verification.v1'
                  and check.get('artifact_sha256') == expected_sha256
                  and check.get('inner_sha256') == p.sha(inner)
                  and check.get('foundation_sha256') == p.sha(auth.foundation)
                  and check.get('structural_only') is True, 'builder verification receipt differs')
    installed = {'status': 'NOT_REQUESTED', 'required': False}
    if installation is not None:
        # Native installer owns the journal and validates active/retained bytes.
        # Never invoke recovery or adoption during read-only review.
        state = inspect_installation(installation)
        installed = {'status': ('RECOVERY_REQUIRED' if state['pending'] is not None else
                                'SAME_EMBEDDED_BYTES' if state['active'] == p.sha(shared) else
                                'OTHER_VERIFIED_BYTES'),
                     'active_sha256': state['active'], 'snapshot_only': True, 'required': False}
    p.require(identity(repo, clean=True) == before, 'consumer checkout changed during review')
    _package(data, shared, auth, runtime)
    return {'schema': 'devtool.launcher-consumer-review.v1', 'artifact_sha256': expected_sha256,
            'inner_sha256': p.sha(inner), 'data_sha256': p.sha(data), 'shared_sha256': p.sha(shared),
            'source': source, 'post_commit': post, 'post_tree': before['source_tree'],
            'runtime': {'commit': manifest['devtool']['source_sha'], 'tree': manifest['devtool']['source_tree']},
            'test_placement': placement, 'ci24_provider': provider,
            'ci24_acceptance': 'NOT_OBSERVED', 'installation': installed,
            'structural_only': True, 'qualified': False, 'published': False, 'mutation_performed': False}


def guarded_invocation(artifact: Path, expected_sha256: str, auth: Authority, *,
                       action: str, approve_prepare: bool = False, approve_apply: bool = False,
                       approve_remote: bool = False, approve_recovery: bool = False, ci24: bool = False,
                       session_id: str | None = None, copy_output: bool = False,
                       json_mode: bool = False, downloads_dir: Path | None = None,
                       merge_after_ci: bool = False, approve_merge: bool = False,
                       expected_plan: str | None = None, acknowledge_base_race: bool = False,
                       notify: bool = False) -> str:
    """Render a private candidate command, not an approval or qualification.

    Only the reviewed runner's actual standard apply/continuation/inspection
    routes are authored here. The runner and native runtime retain enforcement.
    The external digest must come from independent exact-package evidence; a
    formatted command does not constitute that evidence. No execution occurs.
    """
    p.require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,159}\.pyz', artifact.name) is not None,
              'unsupported delivery basename')
    raw = p.pinned_read(artifact, expected_sha256)
    original = _member_bytes(auth.foundation)
    actual = _member_bytes(raw, set(original))
    p.require(all(actual[n] == original[n] for n in original if n not in MUTABLE)
              and p.strict_json(actual['manifest.json']).get('reference') is False,
              'non-delivery or changed outer foundation')
    p.require(action in ('run', 'deliver', 'status', 'doctor', 'inspect'), 'unsupported standard guard action')
    p.require(all(type(flag) is bool for flag in (approve_prepare, approve_apply, approve_remote, approve_recovery,
                                                  ci24, copy_output, json_mode, merge_after_ci, approve_merge,
                                                  acknowledge_base_race, notify)), 'explicit boolean selectors required')
    p.require(not (approve_prepare or approve_apply or approve_recovery) or action == 'run', 'apply/recovery approval not applicable')
    p.require(not approve_prepare or approve_apply, 'preparation requires apply approval')
    p.require(not approve_remote or action in ('run', 'deliver'), 'remote approval not applicable')
    p.require(not ci24 or approve_remote, 'CI24 requires remote approval')
    p.require(action != 'deliver' or approve_remote, 'delivery requires explicit remote approval')
    if action in ('deliver', 'status'):
        p.require(isinstance(session_id, str) and re.fullmatch(r'[0-9a-f]{32}', session_id) is not None,
                  'exact session identity required')
    else:
        p.require(session_id is None, 'session selector not applicable')
    if merge_after_ci or approve_merge or expected_plan is not None or acknowledge_base_race or notify:
        binding = p.strict_json(actual['manifest.json'])['binding']
        inner = _member_bytes(actual['payload/native.pyz'], INNER_ROSTER)
        p.require(binding.get('eor_profile') == 'eor-v1'
                  and auth.admits_eor(inner['launcher.pyz']), 'EOR common carrier not admitted')
        p.require(inner['__main__.py'] == _eor_bootstrap(auth, inner['launcher.pyz']),
                  'carrier bootstrap differs from reviewed builder')
        p.require(action in ('run', 'deliver'), 'EOR selectors not applicable')
        if merge_after_ci or approve_merge or expected_plan is not None or acknowledge_base_race:
            p.require(merge_after_ci and approve_remote and ci24, 'merge requires separate remote and CI24 selectors')
            p.require(not (approve_merge or expected_plan is not None or acknowledge_base_race) or
                      (approve_merge and acknowledge_base_race and isinstance(expected_plan, str) and
                       p.SHA.fullmatch(expected_plan)), 'exact independent merge approval required')
    # The pinned final shim admission accepts this exact short selector.
    args = [action, '--name', artifact.name, '--sha256', expected_sha256]
    if session_id is not None:
        args += ['--session-id', session_id]
    # Modern admitted runners grant applicable lifecycle permissions by
    # default. A false authoring decision is an explicit refusal, not omission.
    # Historical opt-in runner commands retain their original semantics.
    approvals = {'prepare': approve_prepare, 'apply': approve_apply,
                 'recovery': approve_recovery, 'remote': approve_remote}
    allowed = tuple(approvals) if action == 'run' else ('remote',) if action == 'deliver' else ()
    for name in allowed:
        if approvals[name]:
            args.append('--approve-' + name)
        elif auth.default_lifecycle_approvals:
            args.append('--no-approve-' + name)
    for flag, selected in (('--ci24', ci24), ('--json', json_mode), ('--copy-output', copy_output)):
        if selected:
            args.append(flag)
    for flag, selected in (('--merge-after-ci', merge_after_ci), ('--approve-merge', approve_merge),
                           ('--acknowledge-base-race', acknowledge_base_race), ('--notify', notify)):
        if selected:
            args.append(flag)
    if expected_plan is not None:
        args += ['--expected-plan', expected_plan]
    if downloads_dir is not None:
        p.require(downloads_dir.is_absolute() and not any(ord(c) < 32 for c in str(downloads_dir)),
                  'explicit absolute Downloads directory required')
        args += ['--downloads-dir', str(downloads_dir)]
    return 'python3 -I -B "$HOME/.local/bin/ordenator.pyz" ' + shlex.join(args)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--baseline', required=True, type=Path)
    parser.add_argument('--baseline-sha256', required=True)
    parser.add_argument('--showcase', required=True, type=Path)
    parser.add_argument('--runtime', required=True, type=Path)
    parser.add_argument('--scratch', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    sub = parser.add_subparsers(dest='action', required=True)
    inner = sub.add_parser('inner', allow_abbrev=False)
    inner.add_argument('--data', required=True, type=Path)
    inner.add_argument('--data-sha256', required=True)
    inner.add_argument('--shared', required=True, type=Path)
    inner.add_argument('--shared-sha256', required=True)
    outer = sub.add_parser('outer', allow_abbrev=False)
    outer.add_argument('--inner', required=True, type=Path)
    outer.add_argument('--inner-sha256', required=True)
    review = sub.add_parser('review', allow_abbrev=False)
    review.add_argument('--artifact', required=True, type=Path)
    review.add_argument('--artifact-sha256', required=True)
    review.add_argument('--repo', required=True, type=Path)
    review.add_argument('--post-commit', required=True)
    review.add_argument('--installation', type=Path)
    args = parser.parse_args(argv)
    try:
        scratch = _private_root(args.scratch)
        output = args.output.expanduser().absolute()
        _private_root(output.parent)
        protected_inputs = [args.runtime, args.showcase, args.baseline]
        if args.action == 'review':
            protected_inputs.extend([args.repo, args.artifact])
            if args.installation is not None:
                protected_inputs.append(args.installation)
        p.require(all(separate(location, protected.resolve())
                      for location in (scratch, output.resolve())
                      for protected in protected_inputs)
                  and not output.exists() and not output.is_symlink(),
                  'scratch/output overlaps protected input or output already exists')
        auth = authority(args.baseline, args.baseline_sha256, args.showcase)
        if args.action == 'inner':
            data = p.pinned_read(args.data, args.data_sha256)
            shared = p.pinned_read(args.shared, args.shared_sha256, limit=MAX_LAUNCHER)
            raw = build_inner(data, shared, auth, args.runtime, scratch)
        elif args.action == 'outer':
            raw = build_outer(p.pinned_read(args.inner, args.inner_sha256), args.inner_sha256, auth, args.runtime, scratch)
        else:
            report = review_consumer(p.pinned_read(args.artifact, args.artifact_sha256),
                                     args.artifact_sha256, auth, args.runtime, args.repo,
                                     args.post_commit, scratch, installation=args.installation)
            raw = p.canonical(report)
        exclusive_write(output, raw)
        p.require(p.pinned_read(output, p.sha(raw)) == raw, 'final candidate readback differs')
        print(json.dumps({'schema': RESULT_SCHEMA, 'stage': args.action, **_pin(raw),
                          'authority_sha256': auth.baseline_sha256, 'runner_sha256': auth.runner_sha256,
                          'deterministic_rebuild': args.action != 'review', 'structural_only': True,
                          'qualified': False, 'published': False}, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print('Carrier authoring refused: ' + type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
