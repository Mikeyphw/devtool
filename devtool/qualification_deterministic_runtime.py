"""Bounded deterministic qualification guest; not a historical admission authority.

Only reviewed integer WebAssembly and restricted Python/CommonJS source
profiles with explicitly virtual inputs are admitted. The controller
must establish a trusted Node/toolchain and host environment separately. A digest
is an identity, not an authentication signature or proof of historical execution.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path
import re
import subprocess
from typing import Mapping

from . import qualification_closed_python as closed_python
from . import qualification_resource_fence as resource_fence_module

SCHEMA = 'devtool.deterministic-runtime-receipt.v1'
MAX_MODULE = 1024 * 1024
MAX_INPUT = 4 * 1024 * 1024
MAX_FUEL = 1_000_000
MAX_OUTPUT = 65_536
NAME = re.compile(r'[A-Za-z0-9_./-]{1,128}\Z')
HEX = re.compile(r'[a-f0-9]{64}\Z')
DEFAULT_ABI = 'devtool-integer-v1'
FILE_ABI = 'wasi-preview1-ro-v1'
PYTHON_ABI = 'python-closed-source-v1'
JAVASCRIPT_ABI = 'javascript-closed-commonjs-v1'
SOURCE_ABIS = (PYTHON_ABI, JAVASCRIPT_ABI)
ABIS = (DEFAULT_ABI, FILE_ABI, *SOURCE_ABIS)
HOST_ENV = {'LANG': 'C', 'TZ': 'UTC', 'PATH': '/usr/bin:/bin'}
READ_FENCE_POLICY = 'linux-post-bootstrap-read-fence-v1'
NODE_ARGS = ('--max-old-space-size=128', '--expose-internals', '--input-type=commonjs', '-e')


class DeterministicRefusal(ValueError):
    """No reusable execution evidence is produced on a refusal."""


def _need(ok: bool, reason: str) -> None:
    if not ok:
        raise DeterministicRefusal(reason)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=True, allow_nan=False).encode('ascii')


def _stream_hash(stream) -> str:
    h = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        h.update(block)
    return h.hexdigest()


def _file_hash(path: Path) -> str:
    with path.open('rb') as stream:
        return _stream_hash(stream)


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _execute_backend(node, host, guard, request, expected_sha, timeout, *, fence=None):
    if fence is not None and 'read_fence' in fence:
        spec = fence['read_fence']
        host = b"'use strict';const READ_FENCE_SPEC="+_canonical({'path':spec['path'],'sha256':spec['sha256']})+b';\n'+host
    args = [str(node), *NODE_ARGS, host.decode('utf-8')]
    kwargs = dict(input=_canonical(request), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                  timeout=timeout, env=dict(HOST_ENV),
                  cwd='/', check=False)
    if not sys.platform.startswith('linux'):
        _need(fence is None, 'RESOURCE_FENCE_LINUX_REQUIRED')
        # Non-Linux fresh execution has no measured backend reuse authority.
        return subprocess.run(args, **kwargs)
    # Execute the verified open file, not a second pathname lookup. The
    # reviewed local owner/kernel/loader remain trusted; fstat and a posthash
    # also reject accidental in-place modification and replacement.
    fd = os.open(node, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(fd)
        _need(stat.S_ISREG(before.st_mode) and _stream_hash(stream) == expected_sha and
              _signature(os.fstat(fd)) == _signature(before), 'BACKEND_PIN_MISMATCH')
        parent_read, parent_write = os.pipe()
        try:
            executable = f'/proc/self/fd/{fd}'
            worker = args
            if fence is not None:
                executable, worker = '', [sys.executable, '-I', '-B', '-c', fence['source'].decode('utf-8'),
                                          fence['identity']['library'], fence['identity']['library_sha256'],
                                          *(['--strict-read-bootstrap'] if 'read_fence' in fence else []),
                                          f'/proc/self/fd/{fd}', *args]
            with subprocess.Popen([sys.executable, '-I', '-B', '-c', guard.decode('utf-8'), str(fd), str(parent_read),
                                   executable, *worker],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=kwargs['env'], cwd='/', pass_fds=(fd, parent_read),
                                  start_new_session=True) as child:
                os.close(parent_read); parent_read = None
                try:
                    stdout, stderr = child.communicate(kwargs['input'], timeout=timeout)
                finally:
                    os.close(parent_write); parent_write = None
                proc = subprocess.CompletedProcess(args, child.returncode, stdout, stderr)
        finally:
            if parent_read is not None: os.close(parent_read)
            if parent_write is not None: os.close(parent_write)
        stream.seek(0)
        _need(_stream_hash(stream) == expected_sha and _signature(os.fstat(fd)) == _signature(before) and
              _signature(node.stat()) == _signature(before), 'BACKEND_CHANGED')
        return proc


def _parser_identity():
    try:
        return {'python_source_lowerer_sha256': _file_hash(Path(closed_python.__file__)),
                'python_ast_sha256': _file_hash(Path(closed_python.ast.__file__))}
    except OSError as exc:
        raise DeterministicRefusal('PYTHON_PARSER_UNAVAILABLE') from exc


def javascript_import_model(mapping):
    _need(type(mapping) is dict and len(mapping) <= 128, 'JS_IMPORT_MAP_SCHEMA')
    for name, slot in mapping.items():
        _need(type(name) is str and type(slot) is str and NAME.fullmatch(name) and NAME.fullmatch(slot) and
              name != 'devtool' and all(p and p not in ('.', '..') for path in (name, slot) for p in path.split('/')),
              'JS_IMPORT_MAP_SCHEMA')
    return mapping


def _javascript_modules(inputs, aliases):
    modules = {path.removeprefix('source/javascript/'): path for path in inputs
               if path.startswith('source/javascript/') and path.endswith('.js')}
    if aliases is not None:
        for name, slot in javascript_import_model(aliases).items():
            _need(name not in modules, 'JS_MODULE_NAMESPACE_CONFLICT')
            _need(slot in inputs, 'JS_IMPORT_SLOT_UNDECLARED')
            modules[name] = slot
    return dict(sorted(modules.items()))


def _prepare(module: bytes, inputs: Mapping[str, bytes], seed: bytes,
             epoch_ns: int, fuel: int, abi: str = DEFAULT_ABI, python_imports=None, javascript_imports=None) -> dict:
    _need(type(module) is bytes and 8 <= len(module) <= MAX_MODULE, 'MODULE_LIMIT')
    _need(type(seed) is bytes and len(seed) == 32, 'SEED_LENGTH')
    _need(type(epoch_ns) is int and 0 <= epoch_ns < 10**18, 'BAD_EPOCH')
    _need(type(fuel) is int and 1 <= fuel <= MAX_FUEL, 'FUEL_LIMIT')
    _need(type(abi) is str and abi in ABIS, 'GUEST_ABI_UNSUPPORTED')
    _need(python_imports is None or abi == PYTHON_ABI, 'PYTHON_IMPORT_MAP_WRONG_ABI')
    _need(javascript_imports is None or abi == JAVASCRIPT_ABI, 'JS_IMPORT_MAP_WRONG_ABI')
    _need(len(inputs) <= 256, 'INPUT_COUNT')
    items = list(inputs.items())
    _need(all(type(k) is str and NAME.fullmatch(k) and type(v) is bytes
              for k, v in items), 'INPUT_SCHEMA')
    _need(sum(len(v) for _, v in items) <= MAX_INPUT, 'INPUT_LIMIT')
    if abi != DEFAULT_ABI:
        _need(all(all(part and part not in ('.', '..') for part in k.split('/'))
                  for k, _ in items), 'VIRTUAL_FILE_PATH')
        names = {k for k, _ in items}
        _need(all('/'.join(k.split('/')[:i]) not in names
                  for k in names for i in range(1, len(k.split('/')))), 'VIRTUAL_FILE_NAMESPACE_CONFLICT')
    request = {'abi': abi, 'module': module.hex(), 'inputs': [{'name': k, 'data': v.hex()}
                                               for k, v in sorted(items)],
               'seed': seed.hex(), 'epoch_ns': str(epoch_ns), 'fuel': fuel}
    if abi == PYTHON_ABI:
        parser_before = _parser_identity()
        try:
            request['programs'] = closed_python.programs(module, inputs, python_imports)
        except closed_python.SourceRefusal as exc:
            raise DeterministicRefusal(str(exc)) from exc
        _need(_parser_identity() == parser_before, 'PYTHON_PARSER_CHANGED')
        _need(len(_canonical(request['programs'])) <= 2 * 1024 * 1024, 'PYTHON_PROGRAM_LIMIT')
        _need(len(_canonical(request)) <= 11 * 1024 * 1024, 'REQUEST_SIZE')
    elif abi == JAVASCRIPT_ABI:
        _need(len(module) <= 65536, 'JS_SOURCE_LIMIT')
        request['modules'] = _javascript_modules(inputs, javascript_imports)
        _need(len(_canonical(request)) <= 11 * 1024 * 1024, 'REQUEST_SIZE')
    return request


def _backend(node: Path, expected_node_sha256: str) -> tuple[Path, bytes, bytes, dict]:
    _need(type(expected_node_sha256) is str and bool(HEX.fullmatch(expected_node_sha256)),
          'NODE_PIN_REQUIRED')
    try:
        node = node.resolve(strict=True)
        host = (Path(__file__).with_name('qualification_deterministic_guest.js').read_bytes() + b'\n' +
                Path(__file__).with_name('qualification_closed_javascript.js').read_bytes())
        guard = Path(__file__).with_name('qualification_worker_guard.py').read_bytes()
        interpreter = _file_hash(Path(sys.executable).resolve(strict=True))
        _need(node.is_file() and _file_hash(node) == expected_node_sha256, 'NODE_PIN_MISMATCH')
    except OSError as exc:
        raise DeterministicRefusal('BACKEND_UNAVAILABLE') from exc
    return node, host, guard, {'node_sha256': expected_node_sha256, 'host_sha256': _sha(host),
                        'controller_sha256': _sha(Path(__file__).read_bytes()),
                        'guard_sha256': _sha(guard), 'python_sha256': interpreter,
                        **_parser_identity(),
                        'python_version': sys.version,
                        'host_environment': dict(HOST_ENV), 'cwd': '/', 'node_flags': list(NODE_ARGS)}


def _validate_result(result: object, fuel: int) -> dict:
    _need(type(result) is dict and set(result) == {
        'schema', 'status', 'output', 'fuel_used', 'clock_reads', 'entropy_reads',
        'metered_sha256', 'engine'}, 'RESULT_SCHEMA')
    _need(result['schema'] == 'devtool.deterministic-guest-result.v1', 'RESULT_SCHEMA')
    _need(type(result['status']) is int and 0 <= result['status'] <= 255, 'RESULT_STATUS')
    _need(type(result['fuel_used']) is int and 0 < result['fuel_used'] <= fuel, 'RESULT_FUEL')
    for field in ('clock_reads', 'entropy_reads'):
        _need(type(result[field]) is int and 0 <= result[field] <= result['fuel_used'], 'RESULT_COUNTER')
    _need(type(result['output']) is str and len(result['output']) <= 2 * MAX_OUTPUT
          and re.fullmatch(r'(?:[0-9a-f]{2})*', result['output']) is not None, 'RESULT_OUTPUT')
    _need(type(result['metered_sha256']) is str and bool(HEX.fullmatch(result['metered_sha256'])),
          'METERED_IDENTITY')
    engine = result['engine']
    _need(type(engine) is dict and set(engine) == {'node', 'v8', 'arch', 'platform', 'runtime_sha256'}
          and all(type(engine[k]) is str and 0 < len(engine[k]) <= 128 for k in ('node', 'v8', 'arch', 'platform'))
          and (engine['runtime_sha256'] is None or type(engine['runtime_sha256']) is str and HEX.fullmatch(engine['runtime_sha256'])), 'ENGINE_IDENTITY')
    return result


def _read_fence_identity(spec):
    _need(type(spec) is dict and set(spec) == {'path', 'sha256'} and
          type(spec['path']) is str and type(spec['sha256']) is str and HEX.fullmatch(spec['sha256']),
          'READ_FENCE_PIN_REQUIRED')
    path = Path(spec['path'])
    try:
        _need(path.is_absolute() and path.resolve(strict=True) == path and path.is_file() and
              0 < path.stat().st_size <= 16*1024*1024 and _file_hash(path) == spec['sha256'], 'READ_FENCE_PIN_MISMATCH')
        source = Path(__file__).with_name('qualification_read_fence.c')
        return {'policy': READ_FENCE_POLICY, 'path': str(path), 'sha256': spec['sha256'],
                'source_sha256': _file_hash(source)}
    except OSError as exc:
        raise DeterministicRefusal('READ_FENCE_UNAVAILABLE') from exc


def execute(module: bytes, inputs: Mapping[str, bytes], *, node: Path,
            expected_node_sha256: str, seed: bytes, epoch_ns: int = 0,
            fuel: int = MAX_FUEL, timeout: float = 30, abi: str = DEFAULT_ABI, python_imports=None, javascript_imports=None,
            resource_fence: bool = False, read_fence=None) -> dict:
    """Execute a fresh guest with explicit ambient inputs and deterministic fuel.

    No reuse is authorized here. A host timeout, trap, unsupported opcode or
    capability violation refuses the execution rather than inventing a result.
    """
    parser_before = _parser_identity() if abi == PYTHON_ABI else None
    request = _prepare(module, inputs, seed, epoch_ns, fuel, abi, python_imports, javascript_imports)
    _need(type(timeout) in (int, float) and 0 < timeout <= 120, 'TIMEOUT_RANGE')
    node, host, guard, backend = _backend(Path(node), expected_node_sha256)
    _need(parser_before is None or all(backend[k] == v for k, v in parser_before.items()), 'PYTHON_PARSER_CHANGED')
    _need(type(resource_fence) is bool and (read_fence is None or resource_fence), 'RESOURCE_FENCE_POLICY')
    fence = None
    if resource_fence:
        try:
            source = Path(resource_fence_module.__file__).read_bytes()
            identity = resource_fence_module.identity()
            backend['resource_fence'] = {**identity, 'implementation_sha256': _sha(source)}
            fence = {'source': source, 'identity': identity}
            if read_fence is not None:
                backend['read_fence'] = _read_fence_identity(read_fence)
                fence['read_fence'] = backend['read_fence']
        except OSError as exc:
            raise DeterministicRefusal('RESOURCE_FENCE_UNAVAILABLE') from exc
    try:
        # The inspected host bytes are passed directly, not reopened by Node.
        proc = _execute_backend(node, host, guard, request, expected_node_sha256, timeout, fence=fence)
    except subprocess.TimeoutExpired as exc:
        raise DeterministicRefusal('HOST_TIMEOUT_NO_EVIDENCE') from exc
    except OSError as exc:
        raise DeterministicRefusal('BACKEND_EXECUTION_FAILED') from exc
    _need(_file_hash(node) == expected_node_sha256 and
          _file_hash(Path(sys.executable).resolve(strict=True)) == backend['python_sha256'], 'BACKEND_CHANGED')
    _need(parser_before is None or _parser_identity() == parser_before, 'PYTHON_PARSER_CHANGED')
    if fence is not None:
        _need(resource_fence_module.identity() == fence['identity'] and
              _file_hash(Path(resource_fence_module.__file__)) == backend['resource_fence']['implementation_sha256'],
              'RESOURCE_FENCE_CHANGED')
        if read_fence is not None:
            _need(_read_fence_identity(read_fence) == backend['read_fence'], 'READ_FENCE_CHANGED')
    _need(len(proc.stdout) <= 2 * MAX_OUTPUT + 8192, 'RESULT_SIZE')
    try:
        envelope = json.loads(proc.stdout)
    except (ValueError, UnicodeError) as exc:
        raise DeterministicRefusal('BACKEND_RESULT_INVALID') from exc
    if proc.returncode or type(envelope) is not dict or envelope.get('ok') is not True:
        reason = envelope.get('reason') if type(envelope) is dict else None
        raise DeterministicRefusal('GUEST_REFUSED:' + (reason if type(reason) is str else 'BACKEND_FAILED'))
    _need(set(envelope) == {'ok', 'result'}, 'RESULT_ENVELOPE')
    result = _validate_result(envelope['result'], fuel)
    body = {'schema': SCHEMA, 'request_sha256': _sha(_canonical(request)),
            'module_sha256': _sha(module), 'backend': backend, 'result': result,
            'qualification_passed': result['status'] == 0,
            'historical_reuse_authorized': False}
    return {**body, 'receipt_sha256': _sha(_canonical(body))}


def verify_fresh(receipt: dict, module: bytes, inputs: Mapping[str, bytes], **options) -> dict:
    """Independently execute the exact request and compare the entire receipt.

    A caller-supplied receipt digest alone can never establish execution provenance.
    This checks reproducibility, not authorization to omit a future gate.
    """
    _need(type(receipt) is dict and 'receipt_sha256' in receipt, 'RECEIPT_SCHEMA')
    body = {k: v for k, v in receipt.items() if k != 'receipt_sha256'}
    _need(receipt['receipt_sha256'] == _sha(_canonical(body)), 'RECEIPT_DIGEST')
    actual = execute(module, inputs, **options)
    _need(receipt == actual, 'DETERMINISTIC_REPLAY_MISMATCH')
    return actual


# Fixed integer guest: calls fuel, clock and entropy; returns success. It
# measures the same engine/host surface without executing the historical gate.
PROBE_MODULE = bytes.fromhex(
    '0061736d01000000010c036000006000017e6000017f02390307646576746f6f6c046675656c000007646576746f6f6c08636c6f636b5f6e73000107646576746f6f6c0b656e74726f70795f753332000203020102070b01077175616c69667900030a0e010c00100010011a10021a41000b')

def measure_backend(*, node: Path, expected_node_sha256: str, resource_fence: bool = False, read_fence=None) -> dict:
    result = execute(PROBE_MODULE, {}, node=node, expected_node_sha256=expected_node_sha256,
                     seed=b'\0'*32, fuel=100, timeout=30, resource_fence=resource_fence, read_fence=read_fence)
    _need(result['qualification_passed'] and result['result']['engine']['runtime_sha256'] is not None,
          'MEASURED_LINUX_BACKEND_REQUIRED')
    return {'backend': result['backend'], 'engine': result['result']['engine']}
