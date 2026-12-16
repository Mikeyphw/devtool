"""QRE40 input closure and integration planning over immutable Git objects.

Static discovery is advisory. Only an execution backend that enforces its
entire accessible input boundary can use a projection as equivalence proof.
"""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from .native_source_identity import git_bytes
from .native_runtime_preflight import NativePreflightError

SCHEMA = 'devtool.effective-input-plan.v1'
SHA = re.compile(r'[0-9a-f]{40}\Z')
ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z')
MAX_FILES = 8192
MAX_BYTES = 128 * 1024 * 1024
SHARED_NAMES = {'conftest.py', 'pytest.ini', 'pyproject.toml', 'setup.cfg', 'setup.py',
                'tox.ini', 'package.json', 'package-lock.json', 'npm-shrinkwrap.json',
                'pnpm-lock.yaml', 'yarn.lock', 'Cargo.toml', 'Cargo.lock', 'go.mod', 'go.sum',
                'Makefile', 'Dockerfile', 'gradle.properties', 'settings.gradle', 'settings.gradle.kts',
                'build.gradle', 'build.gradle.kts', 'gradle.lockfile', 'uv.lock', 'poetry.lock',
                'Pipfile', 'Pipfile.lock', '.gitattributes', '.gitmodules'}


class InputRefusal(ValueError):
    pass


def need(ok, reason):
    if not ok:
        raise InputRefusal(reason)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode('ascii')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def runtime_boundary(adapter, *, material, abi=None):
    """Common input-boundary record; never an independent admission proof.

    Native inputs may be measured without proving their closure. Only the
    reviewed guest executor enforces the complete accessible namespace.
    """
    need(type(material) is dict and all(type(k) is str and type(v) is str and
         re.fullmatch(r'[a-f0-9]{64}', v) for k, v in material.items()), 'RUNTIME_MATERIAL_SCHEMA')
    if adapter == 'deterministic-guest':
        need(abi in ('devtool-integer-v1', 'wasi-preview1-ro-v1', 'python-closed-source-v1', 'javascript-closed-commonjs-v1'), 'RUNTIME_ABI_UNSUPPORTED')
        boundary = 'closed-virtual-inputs'
        ambient = {'filesystem': 'virtual-read-only' if abi in ('wasi-preview1-ro-v1', 'python-closed-source-v1', 'javascript-closed-commonjs-v1') else 'denied',
                   'environment': 'empty', 'network': 'denied', 'clock': 'virtual',
                   'entropy': 'seeded', 'process': 'denied'}
        if abi in ('python-closed-source-v1', 'javascript-closed-commonjs-v1'):
            ambient['imports'] = 'closed-reviewed-module-map'
    else:
        need(adapter in ('oci', 'pytest-campaign', 'linux-native-build') and abi is None, 'RUNTIME_ADAPTER_UNSUPPORTED')
        boundary = 'fresh-only'
        ambient = {'filesystem': 'staged-and-runtime' if adapter == 'oci' else 'native',
                   'environment': 'reviewed-not-closed', 'network': 'requires-isolated-envelope' if adapter == 'oci' else 'unproven',
                   'clock': 'unproven', 'entropy': 'unproven', 'process': 'native'}
        if adapter == 'linux-native-build':
            ambient.update(filesystem='reviewed-readonly-root-private-scratch', environment='reviewed-explicit',
                           network='denied', process='private-pid-namespace')
    return {'schema': 'devtool.runtime-input-boundary.v1', 'adapter': adapter, 'abi': abi,
            'boundary': boundary, 'ambient': ambient, 'material': dict(sorted(material.items()))}


def path_name(path):
    need(type(path) is str and 0 < len(path.encode('utf-8')) <= 1024 and
         not any(ord(c) < 32 or ord(c) == 127 for c in path) and '\\' not in path and
         all(p and p not in ('.', '..') and p.casefold() != '.git' for p in path.split('/')), 'INVALID_INPUT_PATH')
    return path


def commit_tree(root, commit):
    need(type(commit) is str and SHA.fullmatch(commit), 'INVALID_COMMIT')
    data = git_bytes(root, 'cat-file', 'commit', commit, offline=True)
    need(hashlib.sha1(f'commit {len(data)}\0'.encode() + data).hexdigest() == commit, 'COMMIT_OBJECT_CHANGED')
    header = data.split(b'\n', 1)[0]
    need(header.startswith(b'tree ') and SHA.fullmatch(header[5:].decode('ascii')), 'INVALID_COMMIT_TREE')
    return header[5:].decode('ascii')


def inventory(root, commit):
    """Return a bounded tree inventory; unsupported entries remain visible."""
    root = Path(root).resolve(); tree = commit_tree(root, commit)
    raw = git_bytes(root, 'ls-tree', '-r', '-t', '-l', '-z', commit, offline=True)
    rows = {}; trees = {'': tree}; total = 0
    for record in raw.split(b'\0'):
        if not record:
            continue
        meta, filename = record.split(b'\t', 1)
        mode, kind, oid, size = meta.decode('ascii').split()
        name = path_name(filename.decode('utf-8'))
        need(name not in rows and name not in trees and SHA.fullmatch(oid) and len(rows)+len(trees) < MAX_FILES,
             'INVALID_TREE_ROSTER')
        if kind == 'tree':
            need(mode == '040000' and size == '-', 'INVALID_TREE_ENTRY')
            trees[name] = oid; continue
        need((kind == 'blob' and mode in ('100644', '100755', '120000') and size.isdecimal()) or
             (kind == 'commit' and mode == '160000' and size == '-'), 'UNSUPPORTED_TREE_ENTRY')
        size = int(size) if size != '-' else 0
        total += size; need(total <= MAX_BYTES, 'TREE_BYTE_LIMIT')
        rows[name] = {'mode': mode, 'kind': kind, 'oid': oid, 'size': size}
    _verify_tree_objects(root, trees, rows)
    return tree, rows


def _verify_tree_objects(root, trees, rows):
    # Independently bind raw tree objects, not only ls-tree's textual output.
    # One batch invocation avoids a Git process per tracked file.
    ids = sorted(set(trees.values()))
    batch = git_bytes(root, 'cat-file', '--batch', offline=True,
                      input_bytes=('\n'.join(ids)+'\n').encode('ascii'))
    need(len(batch) <= 32*1024*1024, 'TREE_OBJECT_BYTE_LIMIT')
    cursor = 0; contents = {}
    for oid in ids:
        end = batch.find(b'\n', cursor); need(end >= 0, 'TREE_OBJECT_MISSING')
        header = batch[cursor:end].split(); need(len(header)==3 and header[:2]==[oid.encode(),b'tree'] and header[2].isdigit(), 'TREE_OBJECT_MISSING')
        size = int(header[2]); cursor = end+1; data = batch[cursor:cursor+size]; cursor += size
        need(len(data)==size and batch[cursor:cursor+1]==b'\n' and
             hashlib.sha1(f'tree {size}\0'.encode()+data).hexdigest()==oid, 'TREE_OBJECT_CHANGED')
        cursor += 1; items = {}; pos = 0
        while pos < len(data):
            sep = data.find(b' ',pos); end = data.find(b'\0',sep+1)
            need(pos<sep<end and end+21<=len(data), 'TREE_OBJECT_FORMAT')
            mode = data[pos:sep].decode('ascii').zfill(6); name = data[sep+1:end].decode('utf-8')
            need('/' not in name and name==path_name(name) and name not in items and
                 mode in ('040000','100644','100755','120000','160000'), 'TREE_OBJECT_FORMAT')
            items[name] = (mode,data[end+1:end+21].hex()); pos=end+21
        contents[oid]=items
    need(cursor==len(batch), 'TREE_OBJECT_EXTRA_DATA')
    found=set(); found_trees={''}
    for parent, oid in trees.items():
        for name, (mode, child) in contents[oid].items():
            path=parent+'/'+name if parent else name
            if mode=='040000':
                need(trees.get(path)==child, 'TREE_INVENTORY_MISMATCH'); found_trees.add(path)
            else:
                row=rows.get(path); need(row is not None and row['mode']==mode and row['oid']==child, 'TREE_INVENTORY_MISMATCH')
                found.add(path)
    need(found==set(rows) and found_trees==set(trees), 'TREE_INVENTORY_MISMATCH')


def read_blob(root, row):
    need(row['kind'] == 'blob' and row['mode'] in ('100644', '100755'), 'NONREGULAR_INPUT')
    data = git_bytes(root, 'cat-file', 'blob', row['oid'], offline=True)
    need(len(data) == row['size'] and hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest() == row['oid'],
         'BLOB_OBJECT_CHANGED')
    return data


def select(rows, paths):
    need(type(paths) is list and 0 < len(paths) <= 256 and len(set(paths)) == len(paths), 'INVALID_INPUT_ROSTER')
    if paths == ['*']:
        return set(rows)
    for path in paths:
        path_name(path)
        need(any(n == path or n.startswith(path + '/') for n in rows), 'MISSING_SELECTED_INPUT')
    return {n for n in rows if any(n == p or n.startswith(p + '/') for p in paths)}


def _read_projection_blobs(root, rows, names):
    """Read immutable blobs in bounded batches; verify every returned object.

    This is local to one observation, not a historical evidence cache. The
    next projection still independently observes the repository and bytes.
    """
    by_oid = {}
    for name in sorted(names):
        row = rows[name]
        need(row['kind'] == 'blob' and row['mode'] in ('100644', '100755'), 'NONREGULAR_INPUT')
        oid, size = row['oid'], row['size']
        need(SHA.fullmatch(oid) and type(size) is int and 0 <= size <= MAX_BYTES, 'BLOB_OBJECT_CHANGED')
        need(oid not in by_oid or by_oid[oid] == size, 'BLOB_OBJECT_CHANGED')
        by_oid[oid] = size

    def read_batch(batch):
        raw = git_bytes(root, 'cat-file', '--batch', offline=True,
                        input_bytes=('\n'.join(batch)+'\n').encode('ascii'))
        pos = 0
        for oid in batch:
            size = by_oid[oid]
            header = f'{oid} blob {size}\n'.encode('ascii')
            need(raw.startswith(header, pos), 'BLOB_OBJECT_CHANGED')
            pos += len(header)
            data = raw[pos:pos+size]; pos += size
            need(len(data) == size and raw[pos:pos+1] == b'\n' and
                 hashlib.sha1(f'blob {size}\0'.encode()+data).hexdigest() == oid, 'BLOB_OBJECT_CHANGED')
            pos += 1
            yield oid, data
        need(pos == len(raw), 'BLOB_OBJECT_CHANGED')

    blobs = {}; batch = []; budget = 0
    for oid, size in by_oid.items():
        if batch and (len(batch) >= 256 or budget+size > 8*1024*1024):
            blobs.update(read_batch(batch)); batch = []; budget = 0
        batch.append(oid); budget += size
    if batch:
        blobs.update(read_batch(batch))
    return {name: blobs[rows[name]['oid']] for name in sorted(names)}


def _project_inventory(root, commit, tree, rows, paths, *, max_files=256, max_bytes=4*1024*1024):
    names = select(rows, paths)
    need(len(names) <= max_files and sum(rows[n]['size'] for n in names) <= max_bytes, 'PROJECTION_LIMIT')
    material = _read_projection_blobs(root, rows, names)
    manifest = [{'path': n, **rows[n], 'sha256': hashlib.sha256(material[n]).hexdigest()} for n in material]
    return {'commit': commit, 'tree': tree, 'inputs': manifest, 'projection_sha256': digest(manifest)}, material


def projection(root, commit, paths, *, max_files=256, max_bytes=4*1024*1024):
    """Materialize exactly the inputs a capability-limited guest can observe."""
    tree, rows = inventory(root, commit)
    return _project_inventory(root, commit, tree, rows, paths, max_files=max_files, max_bytes=max_bytes)


def changed_paths(before, after):
    return sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))


def _module_candidates(module, rows):
    if not module:
        return set()
    path = module.replace('.', '/')
    names = {path + '.py', path + '/__init__.py', 'src/' + path + '.py', 'src/' + path + '/__init__.py'}
    return names & set(rows)


def static_closure(root, rows, seeds):
    """Advisory import closure. Never a proof of complete runtime inputs."""
    selected = set(seeds)
    selected |= {p for p in rows if PurePosixPath(p).name in SHARED_NAMES or
                 PurePosixPath(p).name.startswith('requirements') or p.startswith('.github/workflows/') or
                 p.startswith('gradle/') or p.startswith('.github/actions/')}
    todo = list(selected); done = set(); unknown = set(); tools = set()
    while todo:
        path = todo.pop()
        if path in done:
            continue
        done.add(path); row = rows[path]
        if row['kind'] != 'blob' or row['mode'] not in ('100644', '100755'):
            unknown.add('NONREGULAR:' + path); continue
        if not path.endswith('.py'):
            if PurePosixPath(path).suffix in {'.js', '.mjs', '.ts', '.c', '.cpp', '.h', '.rs', '.go', '.kt', '.java', '.sh', '.zsh'}:
                unknown.add('NON_PYTHON_RUNTIME:' + path)
            continue
        if row['size'] > 1024*1024:
            unknown.add('STATIC_PARSE_LIMIT:' + path); continue
        try:
            node = ast.parse(read_blob(root, row), filename=path)
        except (SyntaxError, UnicodeError, ValueError, RecursionError):
            unknown.add('STATIC_PARSE_FAILED:' + path); continue
        imports = set()
        for item in ast.walk(node):
            if isinstance(item, ast.Import):
                imports.update(a.name for a in item.names)
            elif isinstance(item, ast.ImportFrom):
                if item.level:
                    package = list(PurePosixPath(path).parent.parts)
                    if item.level > len(package):
                        unknown.add('RELATIVE_IMPORT:' + path); continue
                    package = package[:len(package)-item.level+1]
                    module = '.'.join(package + ([item.module] if item.module else []))
                else:
                    module = item.module or ''
                imports.add(module); imports.update(module + '.' + a.name for a in item.names if a.name != '*')
            elif isinstance(item, ast.Call):
                func = item.func
                name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ''
                if name in {'import_module', '__import__', 'eval', 'exec', 'open', 'read_bytes', 'read_text',
                            'glob', 'rglob', 'getenv', 'getattr', 'load', 'loads'}:
                    unknown.add('DYNAMIC_INPUT:' + path)
                if name in {'run', 'Popen', 'check_call', 'check_output', 'call'}:
                    if item.args and isinstance(item.args[0], (ast.List, ast.Tuple)) and item.args[0].elts and isinstance(item.args[0].elts[0], ast.Constant) and type(item.args[0].elts[0].value) is str:
                        tools.add(item.args[0].elts[0].value)
                    else:
                        unknown.add('DYNAMIC_COMMAND:' + path)
        candidates = set()
        for mod in imports:
            pieces = mod.split('.')
            for n in range(1, len(pieces)+1):
                candidates |= _module_candidates('.'.join(pieces[:n]), rows)
        # Package initialization and applicable parent collection hooks execute too.
        for parent in PurePosixPath(path).parents:
            for filename in ('__init__.py', 'conftest.py'):
                name = str(parent / filename)
                if name in rows:
                    candidates.add(name)
        todo.extend(candidates - selected); selected |= candidates
    return {'paths': sorted(selected), 'tools': sorted(tools), 'unknown': sorted(unknown),
            'complete_runtime_equivalence': False}


def _ordered(gates):
    need(type(gates) is list and 0 < len(gates) <= 256, 'INVALID_GATE_ROSTER')
    result = {}
    for gate in gates:
        need(type(gate) is dict and set(gate) == {'id', 'paths', 'requires', 'resources', 'profile'} and
             type(gate['id']) is str and ID.fullmatch(gate['id']) and gate['id'] not in result and
             gate['profile'] in ('native', 'deterministic-guest') and
             all(type(gate[k]) is list and all(type(v) is str for v in gate[k]) and len(set(gate[k])) == len(gate[k])
                 for k in ('paths', 'requires', 'resources')), 'INVALID_GATE')
        result[gate['id']] = gate
    pending = set(result); ordered = []
    while pending:
        ready = sorted(g for g in pending if set(result[g]['requires']) <= set(ordered))
        need(ready, 'MISSING_OR_CYCLIC_GATE_DEPENDENCY')
        ordered.extend(ready); pending -= set(ready)
    return [result[g] for g in ordered]


def plan(root, base, target, gates, *, lanes=()):
    """Compare exact integrated source and detect cross-lane interactions.

    No result authorizes qualification reuse or workflow dispatch.
    """
    base_tree, old = inventory(root, base); target_tree, new = inventory(root, target)
    changed = set(changed_paths(old, new)); rows = []
    ordered = _ordered(gates); lane_changes = {}; conflicts = []
    need(len(lanes) <= 64, 'LANE_LIMIT')
    for lane in lanes:
        need(type(lane) is dict and set(lane) == {'id', 'base', 'head', 'resources'} and
             type(lane['id']) is str and ID.fullmatch(lane['id']) and lane['id'] not in lane_changes and
             lane['base'] == base and type(lane['resources']) is list and
             all(type(r) is str for r in lane['resources']), 'LANE_IDENTITY_MISMATCH')
        try:
            git_bytes(root, 'merge-base', '--is-ancestor', base, lane['head'], offline=True)
        except NativePreflightError as exc:
            raise InputRefusal('LANE_ANCESTRY_UNPROVEN') from exc
        _, head = inventory(root, lane['head']); affected = changed_paths(old, head)
        lane_changes[lane['id']] = {'head': lane['head'], 'changed': affected,
                                    'integration_changed': [p for p in affected if head.get(p) != new.get(p)],
                                    'resources': sorted(set(lane['resources']))}
    names = sorted(lane_changes)
    for i, left in enumerate(names):
        for right in names[i+1:]:
            a, b = lane_changes[left], lane_changes[right]
            paths = sorted(set(a['changed']) & set(b['changed'])); resources = sorted(set(a['resources']) & set(b['resources']))
            if paths or resources:
                conflicts.append({'lanes': [left, right], 'paths': paths, 'resources': resources})
    by_gate = {}
    for gate in ordered:
        gid = gate['id']
        current = static_closure(root, new, select(new, gate['paths'])) if gate['profile'] == 'native' else {
            'paths': sorted(select(new, gate['paths'])), 'tools': [], 'unknown': [], 'complete_runtime_equivalence': False}
        try:
            previous = static_closure(root, old, select(old, gate['paths'])) if gate['profile'] == 'native' else {'paths': sorted(select(old, gate['paths']))}
            previous_paths = previous['paths']
        except InputRefusal:
            previous_paths = []
        affected = sorted(changed & (set(current['paths']) | set(previous_paths)))
        roots = sorted(r for r in gate['requires'] if by_gate[r]['impact'] != 'UNCHANGED')
        impacted_lanes = sorted(l for l, v in lane_changes.items() if set(v['changed']) & (set(current['paths']) | set(previous_paths)))
        # A resource declaration is an explicit semantic interaction edge, not
        # a fingerprint of the resource's state. It therefore demands fresh
        # qualification even when the declared file projection is identical.
        resource_lanes = {l: sorted(set(gate['resources']) & set(v['resources']))
                          for l, v in lane_changes.items() if set(gate['resources']) & set(v['resources'])}
        impacted = bool(affected or roots or resource_lanes or any(lane_changes[l]['integration_changed'] for l in impacted_lanes))
        impact = 'CHANGED' if impacted else ('UNKNOWN' if gate['profile'] == 'native' or not previous_paths else 'UNCHANGED')
        row = {'id': gid, **current, 'impact': impact, 'changed_inputs': affected, 'affected_prerequisites': roots,
               'lanes': impacted_lanes, 'resource_lanes': resource_lanes, 'decision': 'EXECUTE', 'requires_exclusive_execution': True,
               'reason': 'AFFECTED_INPUTS' if impacted else 'RUNTIME_PROOF_REQUIRED'}
        by_gate[gid] = row; rows.append(row)
    report = {'schema': SCHEMA, 'base': base, 'base_tree': base_tree, 'target': target, 'target_tree': target_tree,
              'changed': sorted(changed), 'lanes': lane_changes, 'conflicts': conflicts, 'gates': rows,
              'qualified': False, 'skip_authorized': False, 'dispatch_authorized': False}
    return {**report, 'plan_sha256': digest(report)}


def preflight(root, plan_value, base, target, gates, lanes, review, preflight_review, preflight_pin):
    """Recompute the integrated plan before running existing real child probes.

    Inferred tool references do not authorize dependency installation or
    silently expand the reviewed roster. Missing local prerequisites refuse.
    """
    from . import qualification_campaign_recovery as recovery
    from . import qualification_dependency_preflight as dependency
    current = plan(root, base, target, gates, lanes=lanes)
    need(current == plan_value and review['post_commit'] == target and
         review['post_tree'] == current['target_tree'] and review['base_commit'] == base and
         review['base_tree'] == current['base_tree'], 'INTEGRATED_PLAN_CHANGED')
    derived = dependency.requirements(preflight_review['roster'])
    known = {name for kind, name in derived['local'] if kind == 'tool'} | {'git', 'python', 'python3'}
    local_tools = {tool for row in current['gates'] for tool in row['tools']}
    # A literal absolute path or unknown executable is still an external input.
    need(local_tools <= known, 'UNREVIEWED_DISCOVERED_TOOL')
    result = recovery.preflight(root, review, preflight_review, preflight_pin)
    need(plan(root, base, target, gates, lanes=lanes) == current, 'INTEGRATED_PLAN_CHANGED')
    return {'schema': SCHEMA, 'plan_sha256': current['plan_sha256'], 'preflight': result,
            'complete_runtime_equivalence': False, 'qualified': False}
