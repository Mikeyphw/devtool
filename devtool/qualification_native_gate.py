"""Fresh native graph gates using the existing OCI and partition engines.

The native lane never retains historical qualification across graph runs.
Partition checkpoints preserve exact-source evidence for recovery; they are
not deterministic certificates. Native pytest output is a coverage summary,
not an arbitrary build artifact. OCI stdout is the bounded artifact channel.
"""
from pathlib import Path
import os
import re
import shutil
import stat
import subprocess
import tempfile

from . import qualification_effective_inputs as e
from . import qualification_guest_gate as guest
from . import qualification_runtime_envelope as oci
from . import qualification_native_build as build
from . import qualification_artifact_tree as artifacts
from . import qualification_toolchain_attestation as trust
from . import qualification_campaign_recovery as recovery
from . import qualification_dependency_preflight as dependency
from . import local_source_qualification as q

REVIEW = 'devtool.native-graph-gate-review.v1'
SCHEMA = 'devtool.native-graph-gate-receipt.v1'


def review_model(review, pin):
    e.need(type(review) is dict and {'schema', 'repository', 'repository_id', 'gate', 'paths', 'requires', 'adapter', 'execution', 'preflight'} <= set(review) <= {'schema', 'repository', 'repository_id', 'gate', 'paths', 'requires', 'adapter', 'execution', 'preflight', 'artifact_projection'} and review['schema'] == REVIEW and
           e.digest(review) == pin, 'NATIVE_GRAPH_REVIEW_PIN_REQUIRED')
    e.need(type(review['repository_id']) is int and review['repository_id'] > 0 and
           type(review['repository']) is str and q.REPO.fullmatch(review['repository']) and
           type(review['gate']) is str and e.ID.fullmatch(review['gate']), 'NATIVE_GRAPH_IDENTITY')
    artifacts.projection_model(review)
    if review['adapter'] == 'oci':
        oci.review_model(review['execution'], e.digest(review['execution']))
        e.need(review['paths'] == review['execution']['paths'] and review['preflight'] is None,
               'NATIVE_OCI_SCOPE_MISMATCH')
    elif review['adapter'] == build.ADAPTER:
        build.review_model(review['execution'], e.digest(review['execution']))
        e.need(review['paths'] == review['execution']['paths'] and review['preflight'] is None,
               'NATIVE_BUILD_SCOPE_MISMATCH')
    elif review['adapter'] == 'pytest-campaign':
        execution = q.review_model(review['execution'])
        e.need(execution['repository'] == review['repository'], 'NATIVE_CAMPAIGN_REPOSITORY_MISMATCH')
        pre = review['preflight']
        recovery.preflight_model(pre, recovery.pin(pre))
        e.need(pre['review_sha256'] == recovery.pin(execution) and pre['schema'] == dependency.SCHEMA,
               'NATIVE_CAMPAIGN_PREFLIGHT_REQUIRED')
    else:
        raise e.InputRefusal('NATIVE_GRAPH_ADAPTER_UNSUPPORTED')
    return review


def materials(prerequisites, *, store=None, review=None):
    slots = {}
    for name, proof in sorted(prerequisites.items()):
        slots.update(artifacts.slots(name, proof, store=store, budget=e.MAX_BYTES-sum(map(len, slots.values())),
                                     selection=(review or {}).get('artifact_projection', {}).get(name),
                                     streaming=True))
    return slots


def binding(root, base, target, review, pin, external, prerequisites, contract, *, store=None):
    review_model(review, pin)
    guest._repository(root, review)
    e.need(set(prerequisites) == set(review['requires']), 'NATIVE_PREREQUISITE_ROSTER')
    tree = e.commit_tree(root, target)
    if review['adapter'] == 'pytest-campaign':
        native = review['execution']
        e.need(native['base_commit'] == base and native['base_tree'] == e.commit_tree(root, base) and
               native['post_commit'] == target and native['post_tree'] == tree and type(external) is dict and not external,
               'NATIVE_CAMPAIGN_SOURCE_OR_EXTERNAL_MISMATCH')
    else:
        expected = review['execution']['external']
        e.need(type(external) is dict and set(external) == set(expected) and all(
            type(v) is bytes and guest.sha(v) == expected[k] for k, v in external.items()), 'NATIVE_EXTERNAL_CHANGED')
    projection = None
    if review['adapter'] in ('oci', build.ADAPTER):
        projection, _ = e.projection(root, target, review['paths'], max_files=e.MAX_FILES, max_bytes=e.MAX_BYTES)
        e.need(projection['tree'] == tree, 'NATIVE_BUILD_SOURCE_CHANGED' if review['adapter'] == build.ADAPTER else 'NATIVE_OCI_SOURCE_CHANGED')
    slots = materials(prerequisites, store=store, review=review)
    material = {k: artifacts.material_digest(v) for k, v in slots.items()}
    effective = {'review_sha256': pin, 'adapter': review['adapter'], 'commit': target, 'tree': tree,
                 'contract': contract, 'external': {k: guest.sha(v) for k, v in external.items()},
                 'prerequisites': {k: {n: v for n, v in p.items() if n != 'output'} for k, p in prerequisites.items()},
                 'material': material,
                 'runtime_equivalence': False,
                 'runtime_boundary': e.runtime_boundary(review['adapter'], material={
                     **{'external/' + k: guest.sha(v) for k, v in external.items()},
                     **material})}
    if review['adapter'] == build.ADAPTER:
        execution = review['execution']
        attestation = trust.verify(execution, review['repository_id'])
        if attestation is not None: effective['toolchain_trust'] = attestation
        effective['native_runtime'] = build.observe(execution)
        generated = build.generated_model(execution)
        if generated is not None:
            effective['generated_entry'] = generated_binding(generated, prerequisites, slots)
        if 'generated_tools' in execution:
            effective['generated_tools'] = [generated_binding(spec, prerequisites, slots) for spec in execution['generated_tools']]
    if projection is not None: effective['projection_sha256'] = projection['projection_sha256']
    return {'commit': target, 'tree': tree, 'effective': effective, 'effective_sha256': e.digest(effective),
            'projection': projection['inputs'] if projection is not None else []}


def generated_binding(spec, prerequisites, slots):
    def origin(producer):
        e.need(producer in prerequisites, 'NATIVE_GENERATED_PRODUCER_REQUIRED')
        proof = prerequisites[producer]
        slot = build.generated_slot({**spec,'producer':producer})
        value = slots.get(slot)
        e.need(type(value) is artifacts.ObjectRef and value.size > 0,
               'NATIVE_GENERATED_ENTRY_REQUIRES_CAS')
        return {'producer':producer, 'path':spec['path'], 'sha256':value.sha256, 'size':value.size,
                'receipt_sha256':proof['receipt_sha256'], 'origin_sha256':proof['origin_sha256']}
    primary = origin(spec['producer'])
    if 'reproduced_by' in spec:
        others = [origin(producer) for producer in build.reproduction_producers(spec)]
        members = [primary, *others]
        e.need(all((primary['sha256'], primary['size']) == (other['sha256'], other['size']) for other in others) and
               len({member['origin_sha256'] for member in members}) == len(members), 'NATIVE_GENERATED_REPRODUCTION_MISMATCH')
        if type(spec['reproduced_by']) is str:
            primary['reproduction'] = others[0]
        else:
            primary['reproductions'] = others
    return primary


def _check_material(inputs, expected):
    q.private(inputs)
    expected_dirs = {parent.as_posix() for name in expected for parent in Path(name).parents if parent != Path('.')}
    files, dirs = {}, set()
    for path in inputs.rglob('*'):
        info = path.lstat(); name = path.relative_to(inputs).as_posix()
        e.need(info.st_uid == os.getuid(), 'NATIVE_GRAPH_MATERIAL_CHANGED')
        if stat.S_ISDIR(info.st_mode):
            e.need(stat.S_IMODE(info.st_mode) == 0o700, 'NATIVE_GRAPH_MATERIAL_CHANGED')
            dirs.add(name)
        else:
            e.need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o400,
                   'NATIVE_GRAPH_MATERIAL_CHANGED')
            files[name] = artifacts.staged_digest(path)[0]
    e.need(files == expected and dirs == expected_dirs, 'NATIVE_GRAPH_MATERIAL_CHANGED')


def _collection_origin(directory, epoch_pin, *, verify_only):
    """Recover only unadmitted collection attempts, preserving their paths.

    An interrupted collection has no plan and no admitted test partitions.
    A new collection gets a new directory, not a rewritten worker origin.
    A live orphan still holds its native lock and prevents this transition.
    """
    output = directory / 'campaign'
    markers = sorted(directory.glob('collection-retry-*.json'))
    e.need(len(markers) < q.MAX_ATTEMPTS, 'NATIVE_GRAPH_COLLECTION_LIMIT')
    previous = None
    def unadmitted(path):
        q.private(path)
        e.need(all(p.name in {'campaign.lock', 'collection', 'original-timeout'} and
                   not p.is_symlink() for p in path.iterdir()), 'NATIVE_GRAPH_COLLECTION_NOT_UNADMITTED')
    for index, marker in enumerate(markers, 1):
        record = guest.check_seal(q.load(marker))
        expected = {'sequence': index, 'epoch_sha256': epoch_pin, 'previous': previous,
                    'abandoned': output.name, 'next': f'campaign-recovery-{index:06d}'}
        e.need(marker.name == f'collection-retry-{index:06d}.json' and
               all(record[k] == v for k, v in expected.items()), 'NATIVE_GRAPH_COLLECTION_JOURNAL_CHANGED')
        with q.lock(q.private(output)):
            q.recover_publication(output)
            unadmitted(output)
        previous = record['sha256']
        output = directory / record['next']
    # Only the active generation can have a plan. The sealed marker must
    # precede any creation of the next generation.
    e.need(not output.is_symlink(), 'UNSAFE_DIRECTORY')
    if output.exists() and not (output / 'plan.json').exists():
        e.need(not verify_only, 'NATIVE_GRAPH_PLAN_MISSING')
        with q.lock(q.private(output)):
            q.recover_publication(output)
            unadmitted(output)
            index = len(markers) + 1
            e.need(index < q.MAX_ATTEMPTS, 'NATIVE_GRAPH_COLLECTION_LIMIT')
            next_name = f'campaign-recovery-{index:06d}'
            e.need(not (directory / next_name).exists() and not (directory / next_name).is_symlink(),
                   'NATIVE_GRAPH_COLLECTION_JOURNAL_CHANGED')
            guest._write(directory / f'collection-retry-{index:06d}.json', guest.seal({
                'sequence': index, 'epoch_sha256': epoch_pin, 'previous': previous,
                'abandoned': output.name, 'next': next_name}))
            output = directory / next_name
    return output


def _recover_input_staging(directory):
    """Remove only unpublished input copies under the owning graph leases.

    No worker is admitted before the input namespace and epoch are published.
    Refuse unexpected entries instead of following links or deleting evidence.
    """
    q.private(directory)
    abandoned = sorted(directory.glob('.graph-inputs-*'))
    for path in abandoned:
        e.need(re.fullmatch(r'\.graph-inputs-[a-z0-9_]{8}', path.name) is not None,
               'NATIVE_GRAPH_UNSAFE_INPUT_STAGING')
        q.private(path)
        for member in path.rglob('*'):
            info = member.lstat()
            e.need(info.st_uid == os.getuid() and (stat.S_ISDIR(info.st_mode) or
                   (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)),
                   'NATIVE_GRAPH_UNSAFE_INPUT_STAGING')
    for path in abandoned:
        shutil.rmtree(path)
        q.sync_dir(directory)


def _campaign(root, directory, review, slots, *, verify_only=False):
    original = review['execution']; q.current_environment(original)
    output = directory / 'campaign'; store = directory / 'checkpoints'
    if not store.exists(): q.private(store, create=True)
    q.private(store)
    # Stage immutable graph inputs outside the checkout. The native worker is
    # trusted local code, not sandboxed; recheck material after every invocation.
    inputs = directory / 'graph-inputs'
    material = {name: artifacts.material_digest(raw) for name, raw in slots.items()}
    epoch_path = directory / 'native-epoch.json'
    if epoch_path.exists():
        epoch = guest.check_seal(q.load(epoch_path))
        native = epoch['native_review']; pre = epoch['preflight_review']
        e.need(epoch['material'] == material and
               native['extra_inputs'] == [*original['extra_inputs'], str(inputs)] and
               all(native[k] == v for k, v in original.items() if k not in ('extra_inputs', 'environment_sha256')) and
               pre == {**review['preflight'], 'review_sha256': recovery.pin(native)}, 'NATIVE_GRAPH_EPOCH_CHANGED')
        q.current_environment(native)
    else:
        e.need(not verify_only, 'NATIVE_GRAPH_EPOCH_MISSING')
        # Publish the input namespace atomically; a crash before the epoch
        # record can only leave an unadmitted staging directory or a complete
        # input namespace. Never replace an already published namespace.
        e.need(not output.exists() and not (directory / 'native-plan.json').exists(),
               'NATIVE_GRAPH_EPOCH_MISSING')
        _recover_input_staging(directory)
        if not inputs.exists():
            staging = Path(tempfile.mkdtemp(prefix='.graph-inputs-', dir=directory))
            for name, raw in slots.items():
                path = staging / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('xb') as f:
                    artifacts.write_material(f, raw); f.flush()
                    os.fchmod(f.fileno(), 0o400); os.fsync(f.fileno())
            for path in sorted((p for p in staging.rglob('*') if p.is_dir()), key=lambda p: -len(p.parts)):
                path.chmod(0o700)
                q.sync_dir(path)
            q.sync_dir(staging)
            q.rename_noreplace(staging, inputs)
            q.sync_dir(directory)
        _check_material(inputs, material)
        native = {**original, 'extra_inputs': [*original['extra_inputs'], str(inputs)]}
        native['environment_sha256'] = recovery.pin(q.environment(native['python'], native['path'], native['extra_inputs']))
        pre = {**review['preflight'], 'review_sha256': recovery.pin(native)}
        guest._write(epoch_path, guest.seal({'native_review': native, 'preflight_review': pre, 'material': material}))
    def check_material():
        _check_material(inputs, material)
    check_material()
    rp = recovery.pin(native); pp = recovery.pin(pre)
    observed = recovery.preflight(root, native, pre, pp)
    probe = dependency.worker_check(pre, pp)
    def worker(repo, spec, env):
        check_material()
        result = probe(repo, spec, env)
        env['DEVTOOL_GRAPH_INPUTS'] = str(inputs)
        return {**result, 'graph_material_sha256': e.digest(material),
                'graph_inputs_path_sha256': guest.sha(str(inputs).encode())}
    plan_path = directory / 'native-plan.json'
    epoch_pin = guest.check_seal(q.load(epoch_path))['sha256']
    output = _collection_origin(directory, epoch_pin, verify_only=verify_only or plan_path.exists())
    if plan_path.exists():
        plan_record = guest.check_seal(q.load(plan_path))
        e.need(plan_record['epoch_sha256'] == epoch_pin and plan_record['origin'] == output.name,
               'NATIVE_GRAPH_EPOCH_CHANGED')
        plan_pin = plan_record['plan_sha256']
    else:
        e.need(not verify_only, 'NATIVE_GRAPH_PLAN_MISSING')
        if output.exists():
            # Recover only a fully published plan with no admitted partitions;
            # the independently verified plan still belongs to this epoch.
            with q.lock(q.private(output)):
                q.recover_publication(output)
                e.need((output / 'plan.json').is_file() and not any(output.glob('partition-*')),
                       'NATIVE_GRAPH_COLLECTION_INTERRUPTED')
                plan_pin = guest.sha(q.read(output / 'plan.json'))
                q.load_plan(root, output, native, rp, plan_pin)
                recovery.reviewed_worker_options(root, output, native, rp, plan_pin, pre, pp)
        else:
            created = q.create_plan(root, output, native, rp, worker_preflight=worker)
            plan_pin = created['plan_sha256']
        guest._write(plan_path, guest.seal({'plan_sha256': plan_pin,
                      'origin': output.name, 'epoch_sha256': epoch_pin}))
    with q.lock(q.private(output)):
        q.recover_publication(output)
        plan = q.load_plan(root, output, native, rp, plan_pin)
        recovery.reviewed_worker_options(root, output, native, rp, plan_pin, pre, pp)
        # Verify all durable snapshots before extending this exact epoch.
        # Only terminal worker evidence is immutable in an interrupted attempt.
        checkpoints = []
        previous = None
        for index, marker in enumerate(sorted(directory.glob('native-checkpoint-*.json')), 1):
            record = guest.check_seal(q.load(marker)); cp = record['checkpoint']
            e.need(marker.name == f'native-checkpoint-{index:06d}.json' and
                   record['sequence'] == index and record['previous'] == previous and
                   record['epoch_sha256'] == epoch_pin and record['plan_sha256'] == plan_pin and
                   cp not in checkpoints, 'NATIVE_GRAPH_CHECKPOINT_JOURNAL_CHANGED')
            previous = record['sha256']
            data, manifest = recovery.inspect_checkpoint(store, cp)
            e.need(manifest['review_sha256'] == rp and manifest['plan_sha256'] == plan_pin and
                   manifest['origin'] == str(output), 'NATIVE_GRAPH_CHECKPOINT_CHANGED')
            for name, info in manifest['members'].items():
                parent = str(Path(name).parent)
                if parent.startswith('partition-') and parent + '/receipt.json' not in manifest['members']:
                    continue
                e.need(recovery.stream_file(output / name) == info, 'NATIVE_GRAPH_CHECKPOINT_LIVE_CHANGED')
            checkpoints.append(cp)
    def save_checkpoint():
        nonlocal previous
        cp = recovery.checkpoint(root, output, store, native, rp, plan_pin,
                                 preflight_spec=pre, preflight_pin=pp)['sha256']
        if cp not in checkpoints:
            record = guest.seal({'checkpoint': cp, 'sequence': len(checkpoints)+1,
                                 'previous': previous, 'epoch_sha256': epoch_pin, 'plan_sha256': plan_pin})
            guest._write(directory / f'native-checkpoint-{len(checkpoints)+1:06d}.json', record)
            previous = record['sha256']
            checkpoints.append(cp)
    if not verify_only: save_checkpoint()
    for index in (() if verify_only else range(1, len(plan['groups']) + 1)):
        # q.run independently validates the exact epoch and skips verified
        # successful partitions. Existing retry admission permits only an
        # interrupted attempt or reviewed timeout without external review.
        try:
            q.run(root, output, native, rp, plan_pin, only=index, retry=True, worker_preflight=worker)
            check_material()
        finally:
            save_checkpoint()
    verified = q.verify(root, output, native, rp, plan_pin, worker_preflight=worker)
    recovery.reviewed_worker_options(root, output, native, rp, plan_pin, pre, pp)
    check_material(); q.current_environment(original)
    summary = {k: verified[k] for k in ('status', 'collected', 'covered', 'counts', 'partitions', 'completed')}
    return {'preflight': observed, 'native_review': native, 'native_review_sha256': rp,
            'preflight_review': pre, 'preflight_review_sha256': pp, 'material': material,
            'plan_sha256': plan_pin, 'checkpoints': checkpoints, 'summary': verified,
            'output': e.canonical(summary).hex(), 'qualification_passed': verified['status'] == 'COMPLETE_LOCAL_EVIDENCE'}


def _run_locked(root, base, target, store, review, pin, *, external, prerequisites, contract, resume_sequence=None, graph_owner=None):
    tree = e.commit_tree(root, target)
    try:
        bound = binding(root, base, target, review, pin, external, prerequisites, contract, store=store)
    except guest.ERRORS as exc:
        if resume_sequence is not None: raise
        return guest._refused(store, review, pin, target, tree, guest._reason(exc), graph_owner=graph_owner)
    if graph_owner is not None: bound['graph_owner'] = graph_owner
    scope = guest._scope(store, review); history, prior = guest._history(scope)
    if resume_sequence is None:
        directory, intent = guest._attempt(scope, history, prior, bound)
    else:
        e.need(bool(history), 'RESUME_GATE_ATTEMPT_MISSING')
        intent, terminal = history[-1]
        e.need(terminal is None and intent['sequence'] == resume_sequence and
               all(intent[k] == v for k, v in bound.items()), 'RESUME_GATE_BINDING_CHANGED')
        directory = scope / f'attempt-{resume_sequence:06d}'
    result = guest._result(intent)
    try:
        slots = materials(prerequisites, store=store, review=review)
        if review['adapter'] == 'oci':
            actual = oci.execute(root, target, review['execution'], e.digest(review['execution']), external=external,
                                 _graph_material=slots, _capture_output=True, _graph_attempt=directory)
        elif review['adapter'] == build.ADAPTER:
            actual = build.execute(root, directory, review['execution'], bound['effective'],
                                   bound['projection'], external, slots, store=store)
        else:
            actual = _campaign(root, directory, review, slots)
        e.need(binding(root, base, target, review, pin, external, prerequisites, contract, store=store) ==
               {k: v for k, v in bound.items() if k != 'graph_owner'},
               'NATIVE_GRAPH_BINDING_CHANGED')
        if review['adapter'] == 'oci':
            result['execution_proof'] = oci.verify_graph_execution(directory, review['execution'], actual, bound['effective'], bound['projection'])
        if review['adapter'] == build.ADAPTER:
            result['execution_proof'] = build.verify_execution(directory, review['execution'], actual, bound['effective'], bound['projection'], store=store)
        receipt = {'schema': SCHEMA, 'adapter': review['adapter'], 'effective_sha256': bound['effective_sha256'],
                   'actual': actual, 'output': actual['output'], 'qualification_passed': actual['qualification_passed'],
                   'historical_reuse_authorized': False}
        receipt['receipt_sha256'] = e.digest(receipt)
        result.update(state='EXECUTED_PASS' if receipt['qualification_passed'] else 'EXECUTED_FAIL',
                      qualification_passed=receipt['qualification_passed'], receipt=receipt)
    except guest.ERRORS + (subprocess.SubprocessError,) as exc:
        if isinstance(exc, q.Refusal) and (str(exc) == 'CAMPAIGN_BUSY' or str(exc).startswith(('OCI_RECOVERY_PENDING:', 'NATIVE_BUILD_CGROUP_RECOVERY_PENDING:'))):
            raise  # the inherited worker lock still owns this epoch
        result.update(reason=guest._reason(exc))
    return guest._finish(directory, intent, result)


def evidence(store, review, result):
    scope = guest._scope(store, review); history, _ = guest._history(scope)
    intent, latest = history[-1]
    e.need(latest is not None and latest['sha256'] == result['sha256'] and latest['state'] == 'EXECUTED_PASS' and
           intent['commit'] == result['source'] and intent['tree'] == result['source_tree'] and
           intent['effective_sha256'] == result['effective_sha256'], 'NATIVE_GRAPH_ATTEMPT_CHANGED')
    receipt = latest['receipt']
    e.need(receipt['schema'] == SCHEMA and receipt['adapter'] == review['adapter'] and
           receipt['effective_sha256'] == intent['effective_sha256'] and receipt['qualification_passed'] is True and
           receipt['historical_reuse_authorized'] is False and receipt['receipt_sha256'] == e.digest(
               {k: v for k, v in receipt.items() if k != 'receipt_sha256'}), 'NATIVE_GRAPH_RECEIPT_CHANGED')
    directory = scope / f"attempt-{intent['sequence']:06d}"
    actual = receipt['actual']
    e.need(actual['qualification_passed'] is True and actual['output'] == receipt['output'],
           'NATIVE_GRAPH_OUTPUT_CHANGED')
    if review['adapter'] == 'oci':
        e.need(actual['source'] == intent['commit'] and actual['tree'] == intent['tree'] and
               actual['review_sha256'] == e.digest(review['execution']) and actual['historical_reuse_authorized'] is False and
               actual['output_sha256'] == guest.sha(bytes.fromhex(actual['output'])) and
               actual['receipt_sha256'] == e.digest({k: v for k, v in actual.items() if k != 'receipt_sha256'}),
               'NATIVE_OCI_RECEIPT_CHANGED')
        e.need(oci.verify_graph_execution(directory, review['execution'], actual, intent['effective'], intent['projection']) ==
               latest.get('execution_proof'), 'NATIVE_OCI_EXECUTION_PROOF_CHANGED')
    if review['adapter'] == build.ADAPTER:
        e.need(intent['effective']['review_sha256'] == e.digest(review), 'NATIVE_GRAPH_REVIEW_CHANGED')
        e.need(trust.verify(review['execution'], review['repository_id']) == intent['effective'].get('toolchain_trust'),
               'TOOLCHAIN_ATTESTATION_EVIDENCE_CHANGED')
        e.need(build.verify_execution(directory, review['execution'], actual, intent['effective'], intent['projection'], store=store) ==
               latest.get('execution_proof'), 'NATIVE_BUILD_EXECUTION_PROOF_CHANGED')
    if review['adapter'] == 'pytest-campaign':
        e.need(actual['material'] == intent['effective']['material'], 'NATIVE_GRAPH_MATERIAL_CHANGED')
        inputs = directory / 'graph-inputs'
        _check_material(inputs, actual['material'])
        native = actual['native_review']; pre = actual['preflight_review']
        e.need(actual['native_review_sha256'] == recovery.pin(native) and
               actual['preflight_review_sha256'] == recovery.pin(pre) and
               native['extra_inputs'] == [*review['execution']['extra_inputs'], str(inputs)] and
               all(native[k] == v for k, v in review['execution'].items() if k not in ('extra_inputs', 'environment_sha256')) and
               pre == {**review['preflight'], 'review_sha256': actual['native_review_sha256']},
               'NATIVE_GRAPH_EPOCH_CHANGED')
        q.current_environment(native)
        for pin in actual['checkpoints']:
            data, manifest = recovery.inspect_checkpoint(directory / 'checkpoints', pin)
            e.need(manifest['review_sha256'] == actual['native_review_sha256'] and
                   manifest['plan_sha256'] == actual['plan_sha256'], 'NATIVE_GRAPH_CHECKPOINT_CHANGED')
            plan = q.load(data / 'plan.json', actual['plan_sha256'])
            for worker in recovery.worker_receipt_directories(data, plan):
                path = worker / 'receipt.json'
                if path.is_file():
                    proof = q.load(path)['dependency_preflight']
                    e.need(proof.get('graph_material_sha256') == e.digest(actual['material']) and
                           proof.get('graph_inputs_path_sha256') == guest.sha(str(inputs).encode()),
                           'NATIVE_GRAPH_WORKER_BINDING_CHANGED')
    proof = {'effective_sha256': intent['effective_sha256'], 'material_sha256': intent['effective_sha256'],
             'receipt_sha256': receipt['receipt_sha256'], 'origin_sha256': latest['sha256'], 'output': receipt['output']}
    if review['adapter'] == build.ADAPTER and 'artifact_tree' in actual:
        proof['artifact_tree'] = actual['artifact_tree']
    return proof


def verify_resumed(root, store, review, result, prerequisites):
    """Revalidate completed native evidence only inside its original graph run."""
    proof = evidence(store, review, result)
    if review['adapter'] == 'pytest-campaign':
        directory = guest._scope(store, review) / f"attempt-{result['sequence']:06d}"
        actual = _campaign(root, directory, review, materials(prerequisites, store=store, review=review), verify_only=True)
        original = result['receipt']['actual']
        e.need(actual['qualification_passed'] and all(actual[k] == original[k] for k in
               ('native_review', 'preflight_review', 'material', 'plan_sha256', 'checkpoints', 'summary', 'output')),
               'NATIVE_GRAPH_RESUME_EVIDENCE_CHANGED')
    return proof
