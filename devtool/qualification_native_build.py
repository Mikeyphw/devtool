"""Fresh-only native build adapter with real Linux namespace isolation.

Reviewed toolchain files are copied into a private read-only root, never a
host toolchain mount. No static dependency guess grants ambient access. The
only writable filesystem is a bounded private tmpfs. This is not a native
runtime equivalence certificate or a general hostile-code resource sandbox.
"""
from pathlib import Path
import hashlib
import os
import re
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from . import local_source_qualification as q
from . import qualification_effective_inputs as e
from . import qualification_guest_gate as guest
from . import qualification_runtime_envelope as envelope
from . import qualification_resource_fence as resource_fence
from . import qualification_native_build_launcher as launcher
from . import qualification_native_cgroup as cgroup
from . import qualification_artifact_tree as artifacts
from . import qualification_toolchain_attestation as trust

SCHEMA = 'devtool.linux-native-build-review.v1'
RECEIPT = 'devtool.linux-native-build-receipt.v1'
ADAPTER = 'linux-native-build'
MAX_TOOLCHAIN_BYTES = 512 * 1024**2
MAX_TOOLCHAIN_FILES = 2048
MAX_OUTPUT = 65536
RESERVED = {'src', 'deps', 'tmp', 'proc', 'sys', 'dev', 'run'}
FIXED_ENV = {'PATH': '/usr/bin:/bin', 'HOME': '/tmp', 'TMPDIR': '/tmp', 'LANG': 'C', 'LC_ALL': 'C', 'TZ': 'UTC'}


def runtime_identity():
    e.need(sys.platform.startswith('linux') and os.uname().machine == 'x86_64', 'NATIVE_BUILD_PLATFORM_UNQUALIFIED')
    # Never consult caller PATH for the privileged bootstrap.
    binary = Path('/usr/bin/unshare').resolve(strict=True)
    python = Path(sys.executable).resolve(strict=True)
    helper = Path(launcher.__file__).resolve(strict=True)
    return {'policy': launcher.POLICY, 'unshare': str(binary), 'unshare_sha256': q.file_hash(binary)[0],
            'python': str(python), 'python_sha256': q.file_hash(python)[0], 'python_version': sys.version,
            'launcher_sha256': q.file_hash(helper)[0], 'controller_sha256': q.file_hash(__file__)[0],
            'guard_sha256': q.file_hash(Path(q.RUNNER).with_name('qualification_worker_guard.py'))[0],
            'seccomp': resource_fence.identity(), 'cgroup_sha256':q.file_hash(cgroup.__file__)[0],
            'artifact_tree_sha256':q.file_hash(artifacts.__file__)[0],
            'attestation_sha256':q.file_hash(trust.__file__)[0]}


def execution_policy(review):
    value = review.get('execution_policy', {'threads':False,'scratch_executable':False,'aggregate':None})
    e.need(type(value) is dict and set(value)=={'threads','scratch_executable','aggregate'} and
           type(value['threads']) is bool and type(value['scratch_executable']) is bool,
           'NATIVE_BUILD_EXECUTION_POLICY')
    if value['aggregate'] is not None:
        cgroup.policy(value['aggregate'])
    return value


def review_model(review, pin):
    fields = {'schema', 'paths', 'external', 'argv', 'environment', 'toolchain', 'runtime', 'timeout'}
    e.need(type(review) is dict and fields <= set(review) <= fields | {'execution_policy', 'artifact_output', 'build_system', 'attestation', 'generated_entry', 'generated_tools', 'cwd'} and review['schema'] == SCHEMA and
           e.digest(review) == pin, 'NATIVE_BUILD_REVIEW_PIN_REQUIRED')
    e.need(type(review['paths']) is list and type(review['external']) is dict and
           type(review['environment']) is dict and len(review['environment']) <= 64 and
           type(review['argv']) is list and 0 < len(review['argv']) <= 128 and
           all(type(x) is str and 0 < len(x) <= 4096 and '\0' not in x for x in review['argv']) and
           review['argv'][0].startswith('/') and type(review['timeout']) is int and 0 < review['timeout'] <= 1800,
           'NATIVE_BUILD_REVIEW_SCHEMA')
    if 'cwd' in review:
        e.path_name(review['cwd'])
        e.need('build_system' not in review, 'NATIVE_BUILD_CWD_BUILD_SYSTEM_UNSUPPORTED')
    e.need(len(e.canonical({'argv':review['argv'],'environment':review['environment']})) <= 65536,
           'NATIVE_BUILD_ARGUMENT_LIMIT')
    for name, value in review['environment'].items():
        e.need(type(name) is str and re.fullmatch('[A-Z][A-Z0-9_]{0,63}', name) and
               name not in FIXED_ENV and not name.startswith(('LD_', 'DYLD_', 'GITHUB_', 'DOCKER_')) and
               not re.search('TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH|PRIVATE|SIGNING|PROXY', name) and
               name not in {'BASH_ENV', 'ENV', 'SHELLOPTS', 'SHELL'} and type(value) is str and
               len(value) <= 4096 and '\0' not in value and '\n' not in value, 'NATIVE_BUILD_ENVIRONMENT_UNREVIEWED')
    for name, digest in review['external'].items():
        e.path_name(name)
        e.need(name.split('/')[0] != 'prerequisite' and type(digest) is str and guest.HEX.fullmatch(digest),
               'NATIVE_BUILD_DEPENDENCY_PIN')
    chain = review['toolchain']
    e.need(type(chain) is dict and len(chain) <= MAX_TOOLCHAIN_FILES and
           (bool(chain) or 'generated_entry' in review), 'NATIVE_BUILD_TOOLCHAIN_ROSTER')
    for name, entry in chain.items():
        e.path_name(name)
        e.need(name.split('/')[0] not in RESERVED and type(entry) is dict and
               set(entry) == {'path', 'sha256', 'mode'} and type(entry['path']) is str and
               Path(entry['path']).is_absolute() and type(entry['sha256']) is str and
               guest.HEX.fullmatch(entry['sha256']) and entry['mode'] in ('100644', '100755'),
               'NATIVE_BUILD_TOOLCHAIN_PIN')
        e.need(not any('/'.join(name.split('/')[:i]) in chain for i in range(1, len(name.split('/')))),
               'NATIVE_BUILD_TOOLCHAIN_COLLISION')
    entry = chain.get(review['argv'][0][1:])
    generated = generated_model(review)
    if generated is None:
        e.need(entry is not None and entry['mode'] == '100755', 'NATIVE_BUILD_ENTRY_NOT_REVIEWED')
    generated_specs(review)
    trust.model(review)
    e.need(type(review['runtime']) is dict and review['runtime'].get('policy') == launcher.POLICY,
           'NATIVE_BUILD_RUNTIME_REVIEW_REQUIRED')
    execution_policy(review)
    e.need('build_system' not in review or review['build_system'] == launcher.CMAKE_NINJA, 'NATIVE_BUILD_SYSTEM_UNREVIEWED')
    e.need('artifact_output' not in review or review['artifact_output'] in (artifacts.FORMAT, artifacts.CAS_FORMAT), 'NATIVE_BUILD_ARTIFACT_OUTPUT_POLICY')
    return review


def reproduction_producers(spec):
    value = spec.get('reproduced_by', [])
    return [value] if type(value) is str else value


def _generated_spec(spec):
    e.need(type(spec) is dict and {'producer','path'} <= set(spec) <= {'producer','path','reproduced_by'} and
           type(spec['producer']) is str and e.ID.fullmatch(spec['producer']) and
           type(spec['path']) is str and e.path_name(spec['path']) == spec['path'], 'NATIVE_GENERATED_ENTRY_SCHEMA')
    if 'reproduced_by' in spec:
        peers = reproduction_producers(spec)
        e.need(type(peers) is list and 1 <= len(peers) <= 8 and
               all(type(k) is str and e.ID.fullmatch(k) and k != spec['producer'] for k in peers) and
               len(set(peers)) == len(peers), 'NATIVE_GENERATED_REPRODUCTION_SCHEMA')
    return spec


def generated_model(review):
    spec = review.get('generated_entry')
    if spec is None:
        e.need('generated_entry' not in review, 'NATIVE_GENERATED_ENTRY_SCHEMA')
        return None
    _generated_spec(spec)
    e.need('attestation' not in review, 'NATIVE_GENERATED_ENTRY_SCHEMA')
    e.need(review['argv'][0] == '/deps/'+generated_slot(spec), 'NATIVE_GENERATED_ENTRY_ARGV')
    return spec


def generated_specs(review):
    entry = generated_model(review)
    tools = review.get('generated_tools', [])
    e.need(type(tools) is list and len(tools) <= 16 and
           ('generated_tools' not in review or bool(tools)), 'NATIVE_GENERATED_TOOLS_SCHEMA')
    result = ([entry] if entry else []) + [_generated_spec(tool) for tool in tools]
    slots = [generated_slot(spec) for spec in result]
    e.need(len(set(slots)) == len(slots), 'NATIVE_GENERATED_TOOLS_DUPLICATE')
    return result


def generated_slot(spec):
    return 'prerequisite/'+spec['producer']+'/artifacts/'+spec['path']


def observe(review):
    e.need(runtime_identity() == review['runtime'], 'NATIVE_BUILD_RUNTIME_CHANGED')
    total = 0
    for entry in review['toolchain'].values():
        path = Path(entry['path'])
        e.need(path.resolve(strict=True) == path, 'NATIVE_BUILD_TOOLCHAIN_PATH_CHANGED')
        digest, count, _ = q.file_hash(path)
        total += count
        e.need(total <= MAX_TOOLCHAIN_BYTES and digest == entry['sha256'], 'NATIVE_BUILD_TOOLCHAIN_CHANGED')
    return review['runtime']


def _copy_toolchain(root, chain):
    total = 0
    for name, entry in sorted(chain.items()):
        source = Path(entry['path'])
        e.need(source.resolve(strict=True) == source, 'NATIVE_BUILD_TOOLCHAIN_PATH_CHANGED')
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        h = hashlib.sha256()
        with os.fdopen(fd, 'rb') as stream, path.open('xb') as output:
            before = os.fstat(stream.fileno())
            e.need(stat.S_ISREG(before.st_mode) and total + before.st_size <= MAX_TOOLCHAIN_BYTES,
                   'NATIVE_BUILD_TOOLCHAIN_LIMIT')
            count = 0
            for raw in iter(lambda: stream.read(1024**2), b''):
                count += len(raw)
                e.need(count <= before.st_size, 'NATIVE_BUILD_TOOLCHAIN_CHANGED')
                h.update(raw); output.write(raw)
            e.need(count == before.st_size and q.signature(before) == q.signature(os.fstat(stream.fileno())) and
                   h.hexdigest() == entry['sha256'], 'NATIVE_BUILD_TOOLCHAIN_CHANGED')
            output.flush(); os.fsync(output.fileno())
        total += count
        path.chmod(0o555 if entry['mode'] == '100755' else 0o444); os.utime(path, (0, 0))


def _stage(directory, review, projection, source, deps):
    root = directory / 'rootfs'
    root.mkdir(mode=0o755)
    _copy_toolchain(root, review['toolchain'])
    envelope._stage(root / 'src', source, {row['path']:row['mode'] for row in projection})
    executable = {generated_slot(spec):'100755' for spec in generated_specs(review)}
    e.need(set(executable) <= set(deps), 'NATIVE_GENERATED_ENTRY_REQUIRES_CAS')
    envelope._stage(root / 'deps', deps, executable)
    if 'cwd' in review:
        e.need((root / 'src' / review['cwd']).is_dir(), 'NATIVE_BUILD_CWD_NOT_PROJECTED')
    (root / 'tmp').mkdir(mode=0o700)
    if review.get('build_system') == launcher.CMAKE_NINJA:
        envelope._stage(root / 'dev', {'null': b''})
    for p in sorted([root, *[p for p in root.rglob('*') if p.is_dir()]], key=lambda x:-len(x.parts)):
        p.chmod(0o755); os.utime(p, (0, 0)); q.sync_dir(p)
    q.sync_dir(directory)
    return root


def _manifest(root, review, projection, inputs):
    rows = envelope.material_manifest(root)
    expected = {k:(v['sha256'], 0o555 if v['mode'] == '100755' else 0o444) for k,v in review['toolchain'].items()}
    expected.update({'src/'+r['path']:(r['sha256'], 0o555 if r['mode'] == '100755' else 0o444) for r in projection})
    executable = {generated_slot(spec) for spec in generated_specs(review)}
    e.need(executable <= set(inputs), 'NATIVE_GENERATED_ENTRY_REQUIRES_CAS')
    expected.update({'deps/'+k:(v, 0o555 if k in executable else 0o444) for k,v in inputs.items()})
    if review.get('build_system') == launcher.CMAKE_NINJA:
        expected['dev/null'] = (guest.sha(b''), 0o444)
    directories = {'', 'src', 'deps', 'tmp'}
    for path in expected:
        parts = path.split('/')
        directories.update('/'.join(parts[:i]) for i in range(1, len(parts)))
    e.need({r['path']:(r['sha256'],r['mode']) for r in rows if not r['directory']} == expected and
           {r['path'] for r in rows if r['directory']} == directories and
           all(r['mode'] == 0o755 for r in rows if r['directory']), 'NATIVE_BUILD_STAGED_MATERIAL_CHANGED')
    return rows


def _records(journal, binding, *, recover):
    records = []
    for index, directory in enumerate(sorted(journal.glob('run-*')), 1):
        e.need(directory.name == f'run-{index:06d}', 'NATIVE_BUILD_JOURNAL_ROSTER')
        q.private(directory)
        record = q.load(directory / 'intent.json')
        e.need(record == {'binding': binding, 'sequence': index}, 'NATIVE_BUILD_JOURNAL_BINDING_CHANGED')
        if recover:
            q.discard_unpublished(directory, ('execution.json',))
        published = directory / 'execution.json'
        if published.exists() or published.is_symlink():
            evidence = guest.check_seal(q.load(published))
            receipt = evidence['receipt']
            e.need(evidence['intent_sha256'] == e.digest(record) and receipt['receipt_sha256'] == e.digest(
                {k:v for k,v in receipt.items() if k != 'receipt_sha256'}) and
                receipt['source'] == binding['commit'] and receipt['tree'] == binding['tree'] and
                receipt['review_sha256'] == binding['review'], 'NATIVE_BUILD_PRIOR_EXECUTION_CHANGED')
        records.append((directory, record))
    e.need(len(records) <= q.MAX_ATTEMPTS, 'NATIVE_BUILD_ATTEMPT_LIMIT')
    return records


def _intent(journal, records, binding):
    index = len(records) + 1
    e.need(index <= q.MAX_ATTEMPTS, 'NATIVE_BUILD_ATTEMPT_LIMIT')
    stage = Path(tempfile.mkdtemp(prefix='.pending-run-', dir=journal)); stage.chmod(0o700)
    directory = journal / f'run-{index:06d}'
    record = {'binding': binding, 'sequence': index}
    try:
        q.publish(stage / 'intent.json', record); q.sync_dir(stage)
        q.rename_noreplace(stage, directory); q.sync_dir(journal)
    finally:
        if stage.exists(): shutil.rmtree(stage)
    return directory, record


def _binding(review, effective):
    return {'commit': effective['commit'], 'tree':effective['tree'], 'review':e.digest(review),
            'projection':effective['projection_sha256'], 'inputs':{**effective['external'], **effective['material']},
            'runtime':effective['native_runtime'], 'trust':effective.get('toolchain_trust'),
            'generated_entry':effective.get('generated_entry'),
            **({'generated_tools':effective['generated_tools']} if 'generated_tools' in effective else {})}


def output_limit(review):
    return {artifacts.FORMAT:artifacts.MAX_ARCHIVE, artifacts.CAS_FORMAT:artifacts.CAS_MAX_ARCHIVE}.get(review.get('artifact_output'), MAX_OUTPUT)


def _launch(root, review, lease, resource=None, *, store=None):
    runtime = review['runtime']
    spec = {'parent_namespaces':{n:os.readlink('/proc/self/ns/'+n) for n in launcher.NAMESPACES},
            'argv':review['argv'], 'environment':{**FIXED_ENV, **review['environment']},
            'build_system':review.get('build_system'), 'cwd':review.get('cwd', ''),
            **{k:v for k,v in execution_policy(review).items() if k!='aggregate'}}
    argv = ['--user','--map-root-user','--mount','--propagation','private','--pid','--fork','--kill-child',
            '--net','--ipc','--uts',runtime['python'],'-I','-B',str(Path(launcher.__file__).resolve()),
            str(root),runtime['seccomp']['library'],e.canonical(spec).decode('ascii')]
    binary = runtime['unshare']
    if resource is not None:
        argv = ['-I','-B',str(Path(launcher.__file__).resolve()),'--attach-cgroup',
                e.canonical(resource).decode('ascii'),binary,*argv]
        binary = runtime['python']
    cas = review.get('artifact_output') == artifacts.CAS_FORMAT
    errors = bytearray(); deadline = time.monotonic()+review['timeout']
    # Disk-backed spool, never a host-extracted archive. The worker only sees
    # its original stdout pipe; no CAS descriptor crosses the sandbox boundary.
    with tempfile.TemporaryFile(dir=root.parent) as result:
        with envelope._guarded_client(binary, argv, FIXED_ENV, lease, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            proc.stdin.close()
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout,selectors.EVENT_READ,True)
                sel.register(proc.stderr,selectors.EVENT_READ,False)
                while sel.get_map():
                    remaining = deadline-time.monotonic()
                    e.need(remaining>0 and bool(events := sel.select(remaining)), 'NATIVE_BUILD_TIMEOUT')
                    for event,_ in events:
                        raw = os.read(event.fd,65536)
                        if not raw: sel.unregister(event.fileobj); continue
                        if event.data:
                            e.need(result.tell()+len(raw) <= output_limit(review)+len(launcher.MARKER), 'NATIVE_BUILD_OUTPUT_LIMIT')
                            result.write(raw)
                        else:
                            errors.extend(raw)
                            e.need(len(errors) <= MAX_OUTPUT, 'NATIVE_BUILD_OUTPUT_LIMIT')
            code = proc.wait(timeout=max(0,deadline-time.monotonic()))
        size = result.tell(); result.seek(0)
        e.need(result.read(len(launcher.MARKER)) == launcher.MARKER,
               'NATIVE_BUILD_KERNEL_PROBE_REFUSED:' + bytes(errors[:1024]).decode('utf-8','replace'))
        if cas:
            # A failed process may emit a partial or hostile archive. Do not
            # store it or create a manifest that could be credited later.
            output = e.canonical(artifacts.ingest(store, result, size-len(launcher.MARKER))) if code == 0 else b''
        else:
            output = result.read()
        return code, output, bytes(errors)


def _recover_resources(directory, aggregate, *, completed=False):
    try:
        return cgroup.cleanup(directory, aggregate, completed=completed)
    except (e.InputRefusal, q.Refusal, OSError, ValueError, KeyError) as exc:
        # A completed cleanup with resource exhaustion is a terminal non-pass.
        # Any ambiguous cleanup remains resumable under the original lease.
        if str(exc) == 'NATIVE_BUILD_CGROUP_LIMIT_HIT_OR_UNVERIFIED':
            raise
        raise q.Refusal('NATIVE_BUILD_CGROUP_RECOVERY_PENDING:' + guest._reason(exc)) from exc


def execute(root, attempt, review, effective, projection, external, material, *, store=None):
    review_model(review, e.digest(review)); trust.require_effective(review,effective); observe(review)
    binding = _binding(review, effective)
    actual, source = e.projection(root, effective['commit'], review['paths'], max_files=e.MAX_FILES, max_bytes=e.MAX_BYTES)
    e.need(actual['inputs'] == projection and actual['tree'] == binding['tree'], 'NATIVE_BUILD_SOURCE_CHANGED')
    deps = {**external, **material}
    e.need(sum(len(v) for v in deps.values()) <= e.MAX_BYTES and
           {k:artifacts.material_digest(v) for k,v in deps.items()} == binding['inputs'], 'NATIVE_BUILD_INPUT_CHANGED')
    journal = attempt / 'namespace-journal'
    if not journal.exists(): q.private(journal, create=True)
    with q.lock(q.private(journal)) as lease:
        records = _records(journal, binding, recover=True)
        aggregate = execution_policy(review)['aggregate']
        if aggregate is not None:
            for previous, _ in records:
                _recover_resources(previous, aggregate)
            cgroup.parent(aggregate)
        # No unpublished native result can be adopted. An inherited guard
        # lease prevents staging a new attempt while an old worker is alive.
        directory, record = _intent(journal, records, binding)
        stage = _stage(directory, review, projection, source, deps)
        before = _manifest(stage, review, projection, binding['inputs'])
        resource_result = None
        if aggregate is None:
            code, output, errors = _launch(stage, review, lease, store=store)
        else:
            try:
                resource = cgroup.reserve(directory, aggregate)
                code, output, errors = _launch(stage, review, lease, resource, store=store)
            except BaseException:
                _recover_resources(directory, aggregate)
                raise
            resource_result = _recover_resources(directory, aggregate, completed=True)
        e.need(len(output) <= output_limit(review) and len(errors) <= MAX_OUTPUT and _manifest(stage, review, projection, binding['inputs']) == before,
               'NATIVE_BUILD_STAGED_MATERIAL_CHANGED')
        observe(review)
        e.need(e.projection(root,effective['commit'],review['paths'],max_files=e.MAX_FILES,max_bytes=e.MAX_BYTES)[0] == actual,
               'NATIVE_BUILD_SOURCE_CHANGED')
        receipt = {'schema':RECEIPT,'source':binding['commit'],'tree':binding['tree'],'review_sha256':binding['review'],
                   'projection_sha256':binding['projection'],'staged_sha256':e.digest(before),
                   'runtime_sha256':e.digest(binding['runtime']), 'kernel_probe_observed':True,
                   'exit_code':code,'output':output.hex(),'output_sha256':guest.sha(output),
                   'stderr':errors.hex(),'stderr_sha256':guest.sha(errors),'qualification_passed':code==0,
                   'historical_reuse_authorized':False,'hosted_qualified':False}
        if review.get('artifact_output') == artifacts.FORMAT and code == 0:
            receipt['artifact_tree'], _ = artifacts.decode(output)
        elif review.get('artifact_output') == artifacts.CAS_FORMAT and code == 0:
            import json
            receipt['artifact_tree'] = json.loads(output)
            artifacts.verify_cas(store, receipt['artifact_tree'])
        if binding['trust'] is not None: receipt['toolchain_trust'] = binding['trust']
        if binding['generated_entry'] is not None: receipt['generated_entry'] = binding['generated_entry']
        if 'generated_tools' in binding: receipt['generated_tools'] = binding['generated_tools']
        if resource_result is not None:
            receipt['aggregate_evidence_sha256'] = e.digest(resource_result)
        receipt['receipt_sha256'] = e.digest(receipt)
        q.publish(directory/'execution.json', guest.seal({'receipt':receipt,'intent_sha256':e.digest(record)}))
        return receipt


def verify_execution(attempt, review, receipt, effective, projection, *, store=None):
    trust.require_effective(review,effective)
    observe(review)
    binding = _binding(review, effective)
    with q.lock(q.private(attempt/'namespace-journal')):
        records = _records(attempt/'namespace-journal', binding, recover=False)
        e.need(bool(records), 'NATIVE_BUILD_EXECUTION_MISSING')
        directory, record = records[-1]
        evidence = guest.check_seal(q.load(directory/'execution.json'))
        e.need(evidence['receipt'] == receipt and evidence['intent_sha256'] == e.digest(record) and
               receipt['receipt_sha256'] == e.digest({k:v for k,v in receipt.items() if k!='receipt_sha256'}) and
               receipt['schema'] == RECEIPT and receipt['source'] == binding['commit'] and receipt['tree'] == binding['tree'] and
               receipt['review_sha256'] == binding['review'] and receipt['projection_sha256'] == binding['projection'] and
               receipt['runtime_sha256'] == e.digest(binding['runtime']) and
               'toolchain_authority' not in receipt and receipt.get('toolchain_trust') == binding['trust'] and receipt.get('generated_entry') == binding['generated_entry'] and
               receipt.get('generated_tools') == binding.get('generated_tools') and receipt['historical_reuse_authorized'] is False and
               receipt['hosted_qualified'] is False and receipt['kernel_probe_observed'] is True and
               receipt['qualification_passed'] == (receipt['exit_code'] == 0) and
               len(receipt['output']) <= 2*output_limit(review) and len(receipt['stderr']) <= 2*MAX_OUTPUT and
               receipt['output_sha256'] == guest.sha(bytes.fromhex(receipt['output'])) and
               receipt['stderr_sha256'] == guest.sha(bytes.fromhex(receipt['stderr'])) and
               e.digest(projection) == binding['projection'] and
               e.digest(_manifest(directory/'rootfs',review,projection,binding['inputs'])) == receipt['staged_sha256'],
               'NATIVE_BUILD_EXECUTION_EVIDENCE_CHANGED')
        if review.get('artifact_output') == artifacts.FORMAT and receipt['exit_code'] == 0:
            manifest, _ = artifacts.decode(bytes.fromhex(receipt['output']))
            e.need(receipt.get('artifact_tree') == manifest, 'NATIVE_BUILD_ARTIFACT_TREE_CHANGED')
        elif review.get('artifact_output') == artifacts.CAS_FORMAT and receipt['exit_code'] == 0:
            e.need(bytes.fromhex(receipt['output']) == e.canonical(receipt['artifact_tree']), 'NATIVE_BUILD_ARTIFACT_TREE_CHANGED')
            artifacts.verify_cas(store, receipt['artifact_tree'])
        else:
            e.need('artifact_tree' not in receipt, 'NATIVE_BUILD_ARTIFACT_TREE_UNREVIEWED')
        aggregate = execution_policy(review)['aggregate']
        if aggregate is not None:
            cgroup.verify(directory, aggregate, receipt.get('aggregate_evidence_sha256'))
        else:
            e.need('aggregate_evidence_sha256' not in receipt, 'NATIVE_BUILD_CGROUP_UNREVIEWED')
        return {'sequence':record['sequence'],'intent_sha256':e.digest(record),'execution_sha256':evidence['sha256']}
