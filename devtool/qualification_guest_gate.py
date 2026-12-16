"""Local cross-tree qualification for an enforced deterministic guest boundary.

Only directly executed evidence in an owner-selected private store can be
retained. This is a local gate result, not a hosted/CI24 or release receipt.
The local owner, kernel, reviewed controller and measured engine are trusted.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile
import sys

from . import local_source_qualification as q
from . import qualification_deterministic_runtime as vm
from . import qualification_effective_inputs as inputs
from . import qualification_artifact_tree as artifacts

REVIEW = 'devtool.deterministic-gate-review.v1'
SCHEMA = 'devtool.local-deterministic-gate.v1'
MAX_ATTEMPTS = 10_000
HEX = re.compile(r'[a-f0-9]{64}\Z')


def need(ok, reason):
    if not ok:
        raise vm.DeterministicRefusal(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def seal(value):
    return {**value, 'sha256': inputs.digest(value)}


def check_seal(value):
    need(type(value) is dict and HEX.fullmatch(str(value.get('sha256', ''))) and
         inputs.digest({k: v for k, v in value.items() if k != 'sha256'}) == value['sha256'], 'EVIDENCE_DIGEST_CHANGED')
    return value


def review_model(review, review_pin):
    fields = {'schema', 'repository', 'repository_id', 'gate', 'module', 'paths', 'external',
              'virtual', 'seed', 'epoch_ns', 'fuel', 'runtime', 'requires'}
    need(type(review) is dict and fields <= set(review) <= fields | {'abi', 'python_imports', 'javascript_imports', 'artifact_projection'} and review['schema'] == REVIEW and
         HEX.fullmatch(str(review_pin)) and inputs.digest(review) == review_pin, 'GATE_REVIEW_PIN_REQUIRED')
    need(type(review['repository']) is str and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', review['repository']) and
         type(review['repository_id']) is int and review['repository_id'] > 0 and
         type(review['gate']) is str and inputs.ID.fullmatch(review['gate']), 'GATE_IDENTITY')
    need(review.get('abi', vm.DEFAULT_ABI) in vm.ABIS, 'GUEST_ABI_UNSUPPORTED')
    if 'python_imports' in review:
        need(review.get('abi') == vm.PYTHON_ABI, 'PYTHON_IMPORT_MAP_WRONG_ABI')
        try:
            vm.closed_python.import_model(review['python_imports'])
        except vm.closed_python.SourceRefusal as exc:
            raise vm.DeterministicRefusal(str(exc)) from exc
    if 'javascript_imports' in review:
        need(review.get('abi') == vm.JAVASCRIPT_ABI, 'JS_IMPORT_MAP_WRONG_ABI')
        vm.javascript_import_model(review['javascript_imports'])
    need(type(review['paths']) is list and type(review['external']) is dict and type(review['virtual']) is dict and
         type(review['requires']) is list and len(review['requires']) <= 128 and
         all(type(k) is str and inputs.ID.fullmatch(k) and k != review['gate'] for k in review['requires']) and
         len(set(review['requires'])) == len(review['requires']), 'GATE_DEPENDENCY_ROSTER')
    artifacts.projection_model(review)
    # A generated executable is opt-in and must name a direct, independently
    # reviewed producer in the graph. A committed module path remains the
    # default; no fallback to a checkout or arbitrary external bytes.
    module = review['module']
    if type(module) is str:
        inputs.path_name(module)
    else:
        need(type(module) is dict and {'prerequisite'} <= set(module) <= {'prerequisite', 'sha256', 'reproduced_by'} and
             type(module['prerequisite']) is str and module['prerequisite'] in review['requires'] and
             ('sha256' not in module or type(module['sha256']) is str and HEX.fullmatch(module['sha256'])),
             'GENERATED_MODULE_REVIEW_REQUIRED')
        if 'reproduced_by' in module:
            reference = module['reproduced_by']
            need(type(reference) is str and reference in review['requires'] and
                 reference != module['prerequisite'], 'BOOTSTRAP_REFERENCE_REVIEW_REQUIRED')
    need(type(review['seed']) is str and HEX.fullmatch(review['seed']), 'SEED_PIN_REQUIRED')
    need(type(review['runtime']) is dict and set(review['runtime']) == {'backend', 'engine'} and
         type(review['runtime']['backend']) is dict and type(review['runtime']['engine']) is dict and
         HEX.fullmatch(str(review['runtime']['backend'].get('node_sha256', ''))) and
         HEX.fullmatch(str(review['runtime']['engine'].get('runtime_sha256', ''))), 'RUNTIME_REVIEW_REQUIRED')
    _runtime_options(review['runtime'])
    return review


def _runtime_options(runtime):
    if 'resource_fence' not in runtime['backend']:
        need('read_fence' not in runtime['backend'], 'READ_FENCE_RESOURCE_FENCE_REQUIRED')
        return {}
    fence = runtime['backend']['resource_fence']
    need(type(fence) is dict and set(fence) == {'policy', 'library', 'library_sha256', 'implementation_sha256', 'kernel_release', 'machine'} and
         fence['policy'] == vm.resource_fence_module.POLICY and type(fence['library']) is str and
         Path(fence['library']).is_absolute() and all(type(fence[k]) is str and 0 < len(fence[k]) <= 256
             for k in ('kernel_release', 'machine')) and all(type(fence[k]) is str and HEX.fullmatch(fence[k])
             for k in ('library_sha256', 'implementation_sha256')), 'RESOURCE_FENCE_REVIEW_REQUIRED')
    options = {'resource_fence': True}
    if 'read_fence' in runtime['backend']:
        read = runtime['backend']['read_fence']
        need(type(read) is dict and set(read) == {'policy', 'path', 'sha256', 'source_sha256'} and
             read['policy'] == vm.READ_FENCE_POLICY and type(read['path']) is str and
             Path(read['path']).is_absolute() and all(type(read[k]) is str and HEX.fullmatch(read[k])
             for k in ('sha256', 'source_sha256')), 'READ_FENCE_REVIEW_REQUIRED')
        options['read_fence'] = {k: read[k] for k in ('path', 'sha256')}
    return options


def _repository(root, review):
    # Bind repository identity independently of the input projection. Only
    # ordinary GitHub remotes are supported; no remote access or checkout.
    from .native_source_identity import git_bytes
    remotes = git_bytes(root, 'remote', '-v', offline=True).decode().splitlines()
    slug = review['repository'].casefold()
    expected = {f'https://github.com/{slug}', f'git@github.com:{slug}', f'ssh://git@github.com/{slug}'}
    need(any(len(line.split()) == 3 and line.split()[1].removesuffix('.git').casefold() in expected
             for line in remotes), 'GATE_REPOSITORY_MISMATCH')


def _controller_identity():
    # A change in the trusted evidence/projection implementation is an input
    # change even if the Wasm host and the guest module are identical.
    directory = Path(__file__).parent
    modules = ('qualification_guest_gate.py', 'qualification_effective_inputs.py',
               'qualification_selective_invalidation.py', 'local_source_qualification.py',
               'native_source_identity.py', 'native_runtime_preflight.py',
               'qualification_worker_guard.py', 'qualification_deterministic_runtime.py',
               'qualification_closed_python.py', 'qualification_resource_fence.py', 'qualification_read_fence.c', 'qualification_artifact_tree.py')
    return {'modules': {name: sha((directory / name).read_bytes()) for name in modules},
            'python': sys.version, 'executable_sha256': vm._file_hash(Path(sys.executable).resolve())}


def prepare(root, commit, review, review_pin, external):
    review_model(review, review_pin)
    need(not review['requires'], 'STANDALONE_GATE_REQUIRED')
    return _prepare(root, commit, review, review_pin, external, {}, None)


def _prepare(root, commit, review, review_pin, external, prerequisites, contract, *, store=None):
    _repository(root, review)
    need(set(prerequisites) == set(review['requires']), 'PREREQUISITE_EVIDENCE_REQUIRED')
    tree, all_rows = inputs.inventory(root, commit)
    spec = review['module']
    if type(spec) is str:
        need(spec in all_rows, 'GUEST_MODULE_MISSING')
        module_identity = all_rows[spec]
        module = inputs.read_blob(root, module_identity)
    else:
        # The integrated graph supplies evidence under its store locks. The
        # module is the actual output of that successful producer, not a path
        # that can be reopened or an asserted artifact digest. The producer's
        # own review, input closure, runtime and output are bound by its proof.
        producer = spec['prerequisite']
        proof = prerequisites[producer]
        raw = proof['output']
        need(type(raw) is str and 16 <= len(raw) <= 2*min(vm.MAX_MODULE, vm.MAX_OUTPUT) and
             re.fullmatch(r'(?:[0-9a-f]{2})*', raw), 'GENERATED_MODULE_OUTPUT_INVALID')
        module = bytes.fromhex(raw)
        module_sha = sha(module)
        if review.get('abi', vm.DEFAULT_ABI) not in vm.SOURCE_ABIS:
            need(module.startswith(b'\x00asm\x01\x00\x00\x00'), 'GENERATED_MODULE_FORMAT')
        need('sha256' not in spec or module_sha == spec['sha256'], 'GENERATED_MODULE_PIN_CHANGED')
        module_identity = {'kind': 'prerequisite-output', 'producer': producer,
                           'sha256': module_sha, 'size': len(module),
                           'material_sha256': proof['material_sha256'], 'receipt_sha256': proof['receipt_sha256']}
        if 'reproduced_by' in spec:
            reference = prerequisites[spec['reproduced_by']]
            need(reference['output'] == raw, 'BOOTSTRAP_BINARY_MISMATCH')
            module_identity['reproduction'] = {
                'producer': spec['reproduced_by'], 'sha256': module_sha,
                'material_sha256': reference['material_sha256'],
                'receipt_sha256': reference['receipt_sha256']}
    material_meta, material = inputs._project_inventory(root, commit, tree, all_rows, review['paths'])
    need(type(external) is dict and set(external) == set(review['external']), 'EXTERNAL_INPUT_ROSTER_MISMATCH')
    slots = {'source/' + k: v for k, v in material.items()}
    for k, data in external.items():
        need(type(data) is bytes and type(k) is str and vm.NAME.fullmatch(k) and
             sha(data) == review['external'][k], 'EXTERNAL_INPUT_CHANGED')
        slots['external/' + k] = data
    for k, value in review['virtual'].items():
        need(type(k) is str and vm.NAME.fullmatch(k) and type(value) is str and
             len(value) <= 2*vm.MAX_INPUT and re.fullmatch(r'(?:[a-f0-9]{2})*', value) is not None, 'INVALID_VIRTUAL_INPUT')
        slots['virtual/' + k] = bytes.fromhex(value)
    for name, evidence in sorted(prerequisites.items()):
        # Evidence is derived under the store lock by the integrated executor,
        # never accepted from the public standalone gate interface.
        slots.update(artifacts.slots(name, evidence, store=store, budget=vm.MAX_INPUT-sum(map(len, slots.values())),
                                     selection=review.get('artifact_projection', {}).get(name)))
    opts = {'seed': bytes.fromhex(review['seed']), 'epoch_ns': review['epoch_ns'], 'fuel': review['fuel'],
            'abi': review.get('abi', vm.DEFAULT_ABI)}
    if 'python_imports' in review:
        opts['python_imports'] = review['python_imports']
    if 'javascript_imports' in review:
        opts['javascript_imports'] = review['javascript_imports']
    request = vm._prepare(module, slots, **opts)
    request_sha = sha(vm._canonical(request))
    opts.update(_runtime_options(review['runtime']))
    effective = {'review_sha256': review_pin, 'module': module_identity,
                 'projection_sha256': material_meta['projection_sha256'], 'request_sha256': request_sha,
                 'module_sha256': sha(module), 'fuel': review['fuel'],
                 'runtime': review['runtime'], 'controller': _controller_identity(),
                 'runtime_boundary': inputs.runtime_boundary('deterministic-guest',
                     abi=opts['abi'], material={k: sha(v) for k, v in slots.items()}),
                 'gate_contract': contract,
                 'prerequisite_origins': {name: evidence['origin_sha256'] for name, evidence in sorted(prerequisites.items())}}
    return {'commit': commit, 'tree': tree, 'effective_sha256': inputs.digest(effective),
            'effective': effective, 'projection': material_meta['inputs']}, module, slots, opts


def _write(path, value):
    """Create-only publication under the private store's held lock; no hardlinks."""
    need(not path.exists() and not path.is_symlink(), 'EVIDENCE_ALREADY_EXISTS')
    q.discard_unpublished(path.parent, (path.name,))
    q.publish(path, value)


def _scope(store, review):
    store = q.private(Path(store))
    key = inputs.digest({k: review[k] for k in ('repository', 'repository_id', 'gate')})
    scope = store / key
    # All callers hold the store lock; graph execution and revocation share it.
    if not scope.exists():
        q.private(scope, create=True)
    return q.private(scope)


def _history(scope):
    entries = sorted(p for p in scope.iterdir() if p.name.startswith('attempt-'))
    need(len(entries) <= MAX_ATTEMPTS, 'ATTEMPT_LIMIT')
    history = []
    prior = None
    for i, directory in enumerate(entries, 1):
        need(directory.name == f'attempt-{i:06d}', 'ATTEMPT_ROSTER_CHANGED')
        q.private(directory)
        intent = check_seal(q.load(directory / 'intent.json'))
        need(intent['sequence'] == i and intent['previous'] == prior and intent['schema'] == SCHEMA,
             'ATTEMPT_LINEAGE_CHANGED')
        result_path = directory / 'result.json'
        need(not result_path.is_symlink(), 'UNSAFE_ATTEMPT_RESULT')
        need(intent.get('effective_sha256') == inputs.digest(intent.get('effective')), 'ATTEMPT_EFFECTIVE_INPUT_CHANGED')
        result = check_seal(q.load(result_path)) if result_path.exists() else None
        if result is not None:
            need(result['intent_sha256'] == intent['sha256'] and result['schema'] == SCHEMA,
                 'ATTEMPT_RESULT_CHANGED')
        history.append((intent, result))
        prior = result['sha256'] if result is not None else intent['sha256']
    return history, prior


def _receipt(receipt, effective, runtime):
    need(type(receipt) is dict and set(receipt) == {'schema','request_sha256','module_sha256','backend','result',
                                                   'qualification_passed','historical_reuse_authorized','receipt_sha256'} and
         receipt.get('schema') == vm.SCHEMA and
         receipt.get('receipt_sha256') == sha(vm._canonical({k: v for k, v in receipt.items() if k != 'receipt_sha256'})) and
         receipt.get('request_sha256') == effective['request_sha256'] and
         receipt.get('module_sha256') == effective['module_sha256'] and
         receipt.get('backend') == runtime['backend'] and
         receipt.get('result', {}).get('engine') == runtime['engine'] and
         receipt.get('historical_reuse_authorized') is False, 'GUEST_RECEIPT_CHANGED')
    vm._validate_result(receipt['result'], effective['fuel'])
    need(receipt['qualification_passed'] is (receipt['result']['status'] == 0), 'GUEST_RESULT_CHANGED')
    return receipt


def _origin(history, fingerprint, runtime, scope):
    if not history:
        return None
    intent, result = history[-1]
    # Any newer attempt on this gate (even a different tree or policy) wins.
    if result is None or result.get('state') not in ('EXECUTED_PASS', 'RETAINED_PASS') or intent['effective_sha256'] != fingerprint:
        return None
    root = result
    root_intent = intent
    if result['state'] == 'RETAINED_PASS':
        matches = [(i, r) for i, r in history[:-1] if r is not None and r['sha256'] == result.get('origin_sha256')]
        need(len(matches) == 1, 'HISTORICAL_ORIGIN_MISSING')
        root_intent, root = matches[0]
        need(root['state'] == 'EXECUTED_PASS' and root_intent['effective_sha256'] == fingerprint,
             'HISTORICAL_ORIGIN_CHANGED')
        # Every intervening attempt must be an unbroken retention of that root.
        for i, r in history[root_intent['sequence']:]:
            need(r is not None and r.get('state') == 'RETAINED_PASS' and r.get('origin_sha256') == root['sha256'] and
                 i['effective_sha256'] == fingerprint, 'HISTORICAL_ATTEMPT_DRIFT')
    revoked = scope / ('revoked-' + root['sha256'] + '.json')
    if revoked.exists() or revoked.is_symlink():
        marker = check_seal(q.load(revoked))
        need(marker.get('origin_sha256') == root['sha256'], 'REVOCATION_CHANGED')
        return None
    _receipt(root['receipt'], root_intent['effective'], runtime)
    need(root['receipt']['qualification_passed'] is True, 'HISTORICAL_RESULT_FAILED')
    return root


def revoke(store, review, review_pin, origin_sha256):
    """Sticky local revocation; never erase historical evidence."""
    review_model(review, review_pin)
    need(HEX.fullmatch(str(origin_sha256)), 'INVALID_ORIGIN_PIN')
    store = q.private(Path(store).absolute())
    with q.lock(store):
        scope = _scope(store, review)
        with q.lock(scope):
            _revoke_locked(scope, origin_sha256)


def _revoke_locked(scope, origin_sha256):
    history, _ = _history(scope)
    need(any(r is not None and r['sha256'] == origin_sha256 and r['state'] == 'EXECUTED_PASS' for _, r in history),
         'UNKNOWN_ORIGIN')
    path = scope / ('revoked-' + origin_sha256 + '.json')
    if not path.exists(): _write(path, seal({'schema': SCHEMA, 'origin_sha256': origin_sha256}))
    else: check_seal(q.load(path))


def _store(root, store):
    root = Path(root).resolve(); store = q.private(Path(store).absolute())
    need(not store.is_relative_to(root) and not root.is_relative_to(store), 'STORE_MUST_BE_SEPARATE')
    return root, store


def _attempt(scope, history, prior, binding):
    # The cap bounds new work, not verification or completion of admitted work.
    need(len(history) < MAX_ATTEMPTS, 'ATTEMPT_LIMIT')
    directory = scope / f'attempt-{len(history)+1:06d}'
    intent = seal({'schema': SCHEMA, 'sequence': len(history)+1, 'previous': prior, **binding})
    # Publish the intent directory as a unit. An interruption before intent
    # publication must not leave an empty attempt that permanently poisons
    # recovery. No guest can start before the directory is durable.
    staged = Path(tempfile.mkdtemp(prefix='.pending-attempt-', dir=scope))
    try:
        q.private(staged)
        _write(staged / 'intent.json', intent)
        need(not directory.exists() and not directory.is_symlink(), 'EVIDENCE_ALREADY_EXISTS')
        q.rename_noreplace(staged, directory)
        q.sync_dir(scope)
    finally:
        if staged.exists():
            shutil.rmtree(staged)
    return directory, intent


def _result(intent):
    return {'schema': SCHEMA, 'intent_sha256': intent['sha256'], 'state': 'REFUSED',
            'receipt': None, 'origin_sha256': None, 'reason': None,
            'qualification_passed': False, 'hosted_qualified': False, 'release_qualified': False}


def _finish(directory, intent, result):
    result = seal(result)
    _write(directory / 'result.json', result)
    return {**result, 'source': intent['commit'], 'source_tree': intent['tree'],
            'effective_sha256': intent['effective_sha256'], 'sequence': intent['sequence']}


def _reason(exc):
    return str(exc) if isinstance(exc, (vm.DeterministicRefusal, inputs.InputRefusal, q.Refusal)) else type(exc).__name__


ERRORS = (vm.DeterministicRefusal, inputs.InputRefusal, q.Refusal, OSError, ValueError, TypeError, KeyError)


def _refused(store, review, review_pin, commit, tree, reason, *, state='REFUSED', graph_owner=None):
    """Persist a newer non-pass even if materialization failed before execution.

    Caller already verified the review/repository and holds the store lock.
    Never fabricate an effective input fingerprint for an unobserved request.
    """
    scope = _scope(store, review)
    history, prior = _history(scope)
    effective = {'review_sha256': review_pin, 'unobserved': True, 'reason': reason}
    binding = {'commit': commit, 'tree': tree, 'effective': effective,
               'effective_sha256': inputs.digest(effective), 'projection': []}
    if graph_owner is not None: binding['graph_owner'] = graph_owner
    directory, intent = _attempt(scope, history, prior, binding)
    return _finish(directory, intent, {**_result(intent), 'state': state, 'reason': reason})


def _run_locked(root, commit, store, review, review_pin, *, node, external, fresh,
                prerequisites, contract, capture_preparation_refusal=False, resume_sequence=None, graph_owner=None):
    review_model(review, review_pin)
    _repository(root, review)
    tree = inputs.commit_tree(root, commit)
    try:
        binding, module, slots, opts = _prepare(root, commit, review, review_pin, external, prerequisites, contract, store=store)
    except ERRORS as exc:
        if resume_sequence is not None:
            raise  # preserve the interrupted attempt, never replace its binding
        refusal = _refused(store, review, review_pin, commit, tree, _reason(exc), graph_owner=graph_owner)
        if capture_preparation_refusal:
            return refusal
        raise
    if graph_owner is not None: binding['graph_owner'] = graph_owner
    scope = _scope(store, review)
    node_pin = review['runtime']['backend']['node_sha256']
    history, prior = _history(scope)
    if resume_sequence is None and graph_owner is None and history:
        last, terminal = history[-1]
        # Standalone gates have no external resume ID. Only the latest
        # uncompleted, exact-source and exact-material standalone attempt
        # can be resumed; never adopt an attempt belonging to a graph.
        if terminal is None and 'graph_owner' not in last and all(
                last.get(k) == v for k, v in binding.items()):
            resume_sequence = last['sequence']
    if resume_sequence is None:
        directory, intent = _attempt(scope, history, prior, binding)
    else:
        need(bool(history), 'RESUME_GATE_ATTEMPT_MISSING')
        intent, terminal = history[-1]
        need(terminal is None and intent['sequence'] == resume_sequence and
             all(intent[k] == v for k, v in binding.items()), 'RESUME_GATE_BINDING_CHANGED')
        directory = scope / f'attempt-{resume_sequence:06d}'
        fresh = True
    result = _result(intent)
    try:
        need(vm.measure_backend(node=Path(node), expected_node_sha256=node_pin, **_runtime_options(review['runtime'])) == review['runtime'], 'RUNTIME_CHANGED')
        original = None if fresh else _origin(history, binding['effective_sha256'], review['runtime'], scope)
        if original is not None:
            result.update(state='RETAINED_PASS', qualification_passed=True, origin_sha256=original['sha256'])
        else:
            receipt = vm.execute(module, slots, node=Path(node), expected_node_sha256=node_pin, **opts)
            _receipt(receipt, binding['effective'], review['runtime'])
            result.update(state='EXECUTED_PASS' if receipt['qualification_passed'] else 'EXECUTED_FAIL',
                          qualification_passed=receipt['qualification_passed'], receipt=receipt)
        need(_prepare(root, commit, review, review_pin, external, prerequisites, contract, store=store)[0] ==
             {k: v for k, v in binding.items() if k != 'graph_owner'},
             'INPUTS_CHANGED_DURING_EXECUTION')
        need(vm.measure_backend(node=Path(node), expected_node_sha256=node_pin, **_runtime_options(review['runtime'])) == review['runtime'], 'RUNTIME_CHANGED')
    except ERRORS as exc:
        result.update(state='REFUSED', qualification_passed=False, receipt=None, origin_sha256=None,
                      reason=_reason(exc))
    return _finish(directory, intent, result)


def _dependency_evidence(store, review, result):
    """Read the actual latest direct/retained receipt, not caller assertions."""
    scope = _scope(store, review)
    history, _ = _history(scope)
    intent, latest = history[-1]
    need(latest is not None and latest['sha256'] == result['sha256'] and
         intent['effective_sha256'] == result['effective_sha256'] and intent['commit'] == result['source'] and
         intent['tree'] == result['source_tree'], 'PREREQUISITE_ATTEMPT_CHANGED')
    origin = _origin(history, intent['effective_sha256'], review['runtime'], scope)
    need(origin is not None, 'PREREQUISITE_NOT_PASSED')
    receipt = origin['receipt']
    # Attempt lineage is evidence, not ambient guest input. A fresh run of
    # identical material has the same material/receipt digests, but revocation
    # or replacement of its producer origin still invalidates downstream reuse.
    material = {k: v for k, v in intent['effective'].items() if k != 'prerequisite_origins'}
    return {'effective_sha256': intent['effective_sha256'], 'material_sha256': inputs.digest(material),
            'receipt_sha256': receipt['receipt_sha256'], 'origin_sha256': origin['sha256'],
            'output': receipt['result']['output']}


def run(root, commit, store, review, review_pin, *, node, external=None, fresh=False):
    """Execute or retain one standalone local gate. No hosted or aggregate credit."""
    root, store = _store(root, store)
    review_model(review, review_pin)
    need(not review['requires'], 'STANDALONE_GATE_REQUIRED')
    with q.lock(store), q.lock(_scope(store, review)):
        return _run_locked(root, commit, store, review, review_pin, node=node,
                           external={} if external is None else external, fresh=fresh,
                           prerequisites={}, contract=None)


def main(argv=None):
    """Explicitly reviewed local execution interface (not a CI skip command)."""
    import argparse
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    measure = sub.add_parser('measure-runtime')
    measure.add_argument('--node', type=Path, required=True)
    measure.add_argument('--node-sha256', required=True)
    measure.add_argument('--resource-fence', action='store_true')
    measure.add_argument('--read-fence', type=Path, help='Reviewed native read-fence helper')
    measure.add_argument('--read-fence-sha256')
    for action in ('run', 'revoke'):
        cmd = sub.add_parser(action)
        cmd.add_argument('--store', type=Path, required=True)
        cmd.add_argument('--review', type=Path, required=True)
        cmd.add_argument('--review-sha256', required=True)
        if action == 'run':
            cmd.add_argument('--repo', type=Path, required=True)
            cmd.add_argument('--commit', required=True)
            cmd.add_argument('--node', type=Path, required=True)
            cmd.add_argument('--input', action='append', default=[], metavar='NAME=FILE')
            cmd.add_argument('--fresh', action='store_true')
        else:
            cmd.add_argument('--origin-sha256', required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == 'measure-runtime':
            need((args.read_fence is None) == (args.read_fence_sha256 is None), 'READ_FENCE_PIN_REQUIRED')
            read_fence = None if args.read_fence is None else {'path': str(args.read_fence), 'sha256': args.read_fence_sha256}
            result = vm.measure_backend(node=args.node, expected_node_sha256=args.node_sha256,
                                        resource_fence=args.resource_fence, read_fence=read_fence)
        else:
            review = q.load(args.review)
            if args.action == 'revoke':
                revoke(args.store, review, args.review_sha256, args.origin_sha256)
                result = {'schema': SCHEMA, 'state': 'REVOKED', 'origin_sha256': args.origin_sha256}
            else:
                material = {}
                for item in args.input:
                    name, sep, filename = item.partition('=')
                    need(bool(sep) and name not in material, 'INVALID_EXTERNAL_INPUT_ARGUMENT')
                    path = Path(filename).absolute()
                    # q.read is no-follow and stable, and has its own evidence
                    # bound. Enforce the much smaller guest input limit too.
                    need(path.stat().st_size <= vm.MAX_INPUT, 'INPUT_LIMIT')
                    material[name] = q.read(path)
                    need(sum(len(v) for v in material.values()) <= vm.MAX_INPUT, 'INPUT_LIMIT')
                result = run(args.repo, args.commit, args.store, review, args.review_sha256,
                             node=args.node, external=material, fresh=args.fresh)
        print(json.dumps(result, sort_keys=True))
        return 2 if result.get('qualification_passed') is False else 0
    except (vm.DeterministicRefusal, inputs.InputRefusal, q.Refusal, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({'schema': SCHEMA, 'state': 'REFUSED', 'qualification_passed': False,
                          'reason': str(exc) if isinstance(exc, (vm.DeterministicRefusal, inputs.InputRefusal, q.Refusal)) else type(exc).__name__}, sort_keys=True))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
