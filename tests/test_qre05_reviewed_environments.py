"""QRE05: real staging bytes, HTTP parsing, native policy and evidence boundaries."""
from copy import deepcopy
import http.client
import io
import ipaddress
import socket
import ssl
import subprocess
import time

import pytest

from devtool import source_reuse as reuse
from test_eor13_source_reuse import IMAGE_ID
from test_qre02_build_inputs import inputs
from test_qre04_partial_qualification import all_runs, by_id, decisions, make

PAYLOAD = b'known dependency payload\x00\xff'
HOST = 'packages.example.org'
REAL_EXECUTE = reuse.execute_capsule


def profile(kind='python'):
    return {'profile': kind, 'hosts': [HOST], 'scratch_bytes': 512 * 1024 * 1024,
            'files': [{'name': 'dependency.whl', 'url': f'https://{HOST}/releases/dependency.whl',
                       'sha256': reuse.digest(PAYLOAD), 'size': len(PAYLOAD)}]}


def configure_gate(gate, kind='python'):
    gate['input_contract'] = reuse.NETWORK_CONTRACT
    gate['build_inputs']['dependency_profile'] = profile(kind)
    gate['build_inputs']['toolchain_probes'] = [
        {'name': name, 'argv': [name, '--version'], 'stdout_sha256': reuse.digest(b'fixture version')}
        for name in sorted(reuse.PROFILE_PROBES[kind])]
    return gate


def gate(kind='python'):
    return configure_gate({'build_inputs': inputs(), 'scope': 'linux/amd64'}, kind)


def network_policy(policy):
    configure_gate(by_id(policy)['unit'])


class ResponseSocket:
    def __init__(self, raw): self.raw = raw
    def makefile(self, *args, **kwargs): return io.BytesIO(self.raw)


class Connection:
    def __init__(self, payload=PAYLOAD, *, status='200 OK', headers=None):
        self.payload = payload; self.status = status
        self.headers = {'Content-Length': str(len(payload))} if headers is None else headers
        self.closed = False; self.requests = []

    def request(self, method, path, *, headers): self.requests.append((method, path, headers))

    def getresponse(self):
        raw = ('HTTP/1.1 ' + self.status + '\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in self.headers.items())
               + 'Connection: close\r\n\r\n').encode() + self.payload
        response = http.client.HTTPResponse(ResponseSocket(raw)); response.begin()
        return response

    def close(self): self.closed = True


def fake_download(monkeypatch, **kwargs):
    connections = []
    def connect(host, deadline):
        assert host == HOST and deadline > time.monotonic()
        conn = Connection(**kwargs); connections.append(conn); return conn
    monkeypatch.setattr(reuse, 'open_dependency_connection', connect)
    return connections


@pytest.mark.parametrize('kind', sorted(reuse.PROFILE_PROBES))
def test_reviewed_profiles_bind_toolchains_and_scratch(kind):
    g = gate(kind); binding = reuse.dependency_binding(g)
    assert binding['profile'] == kind and binding['count'] == 1 and binding['bytes'] == len(PAYLOAD)
    assert binding['manifest_sha256'] == reuse.graph_hash(profile(kind))
    assert binding['scratch_bytes'] == profile()['scratch_bytes'] and binding['execution_network'] == 'none'
    assert reuse.build_environment(g, 'a'*40, 'b'*40)['DEVTOOL_DEPENDENCIES'] == '/deps'
    g['build_inputs']['toolchain_probes'].pop()
    with pytest.raises(reuse.GitHubActionsError): reuse.reviewed_build_inputs(g)


@pytest.mark.parametrize('url', ['http://packages.example.org/a', 'https://evil.example.org/a', 'https://packages.example.org:443/a',
    'https://user@packages.example.org/a', 'https://packages.example.org/a?token=x', 'https://packages.example.org/a#frag',
    'https://packages.example.org/../a', 'https://packages.example.org/a//b', 'https://packages.example.org/%2e%2e/a',
    'https://packages.example.org/a\\b', 'https://packages.example.org/a\nb', 'https://packages.example.org/'])
def test_reject_unreviewed_urls(url):
    with pytest.raises(reuse.GitHubActionsError): reuse.dependency_url(url, [HOST])


@pytest.mark.parametrize('fault', ['unknown-profile', 'empty-hosts', 'duplicate-hosts', 'unused-host', 'ip-host',
    'empty-files', 'extra-field', 'bad-digest', 'size-bool', 'zero-size', 'huge-size', 'total-budget', 'traversal',
    'duplicate-file', 'unordered-file', 'missing-lock', 'ambient-env', 'scratch-bool', 'small-scratch', 'large-scratch'])
def test_reject_malformed_dependency_profiles(fault):
    g = gate(); row = g['build_inputs']['dependency_profile']; dep = row['files'][0]
    if fault == 'unknown-profile': row['profile'] = 'unknown'
    elif fault == 'empty-hosts': row['hosts'] = []
    elif fault == 'duplicate-hosts': row['hosts'] *= 2
    elif fault == 'unused-host': row['hosts'] = ['another.example.org', HOST]
    elif fault == 'ip-host': row['hosts'] = ['127.0.0.1']
    elif fault == 'empty-files': row['files'] = []
    elif fault == 'extra-field': dep['signature'] = 'unverified'
    elif fault == 'bad-digest': dep['sha256'] = 'not-a-hash'
    elif fault == 'size-bool': dep['size'] = True
    elif fault == 'zero-size': dep['size'] = 0
    elif fault == 'huge-size': dep['size'] = reuse.MAX_DEPENDENCY_BYTES + 1
    elif fault == 'total-budget': row['files'] = [{**dep, 'name': str(i), 'size': reuse.MAX_DEPENDENCY_BYTES} for i in range(5)]
    elif fault == 'traversal': dep['name'] = '../file'
    elif fault == 'duplicate-file': row['files'].append(deepcopy(dep))
    elif fault == 'unordered-file': row['files'].append({**dep, 'name': 'aaa'})
    elif fault == 'missing-lock': g['build_inputs']['file_roles'].pop('requirements.lock')
    elif fault == 'ambient-env': g['build_inputs']['environment']['HTTPS_PROXY'] = 'https://evil.example.org'
    elif fault == 'scratch-bool': row['scratch_bytes'] = True
    elif fault == 'small-scratch': row['scratch_bytes'] = 0
    elif fault == 'large-scratch': row['scratch_bytes'] = reuse.MAX_SCRATCH_BYTES + 1
    with pytest.raises(reuse.GitHubActionsError): reuse.reviewed_build_inputs(g)


@pytest.mark.parametrize('address', ['127.0.0.1', '169.254.169.254', '10.0.0.1', '192.168.1.2', '100.64.0.1',
    '224.1.1.1', '::1', '::ffff:8.8.8.8', 'fe80::1', 'fc00::1', '2001:db8::1'])
def test_private_or_special_dns_addresses_refused(monkeypatch, address):
    family = socket.AF_INET6 if ipaddress.ip_address(address).version == 6 else socket.AF_INET
    monkeypatch.setattr(reuse, 'resolve_dependency_addresses', lambda *a, **k: [(family, socket.SOCK_STREAM, 6, '', (address, 443) if family == socket.AF_INET else (address, 443, 0, 0))])
    with pytest.raises(reuse.GitHubActionsError, match='nonpublic'): reuse.public_dependency_addresses(HOST)


def test_public_dns_mixed_private_answer_fails_closed(monkeypatch):
    monkeypatch.setattr(reuse, 'resolve_dependency_addresses', lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 443))
        for ip in ('8.8.8.8', '127.0.0.1')])
    with pytest.raises(reuse.GitHubActionsError): reuse.public_dependency_addresses(HOST)


def test_tls_context_and_exact_tcp_address_without_proxy(monkeypatch):
    calls = []
    class Sock:
        def settimeout(self, value): calls.append(('timeout', value))
        def connect(self, addr): calls.append(('connect', addr))
        def close(self): calls.append(('close',))
    sock = Sock(); real = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    class Context:
        def load_verify_locations(self, **kw): real.load_verify_locations(**kw)
        def wrap_socket(self, raw, *, server_hostname):
            assert real.check_hostname and real.verify_mode == ssl.CERT_REQUIRED and raw is sock
            calls.append(('tls', server_hostname)); return sock
    monkeypatch.setattr(reuse, 'public_dependency_addresses', lambda host, timeout: [(socket.AF_INET, socket.SOCK_STREAM, 6, ('8.8.8.8', 443))])
    monkeypatch.setattr(socket, 'socket', lambda *a: sock)
    monkeypatch.setattr(ssl, 'SSLContext', lambda *a: Context())
    monkeypatch.setenv('HTTPS_PROXY', 'https://evil.example.org'); monkeypatch.setenv('SSL_CERT_FILE', '/nonexistent')
    connection = reuse.open_dependency_connection(HOST, time.monotonic()+10)
    assert connection.host == HOST and connection.sock is sock
    assert ('connect', ('8.8.8.8', 443)) in calls and ('tls', HOST) in calls
    connection.close()


def test_verified_stage_real_bytes_and_inventory(tmp_path, monkeypatch):
    connections = fake_download(monkeypatch); path = tmp_path/'deps'; reuse.stage_dependencies(gate(), path)
    assert (path/'dependency.whl').read_bytes() == PAYLOAD
    assert (path/'dependency.whl').stat().st_mode & 0o777 == 0o444 and path.stat().st_mode & 0o777 == 0o555
    assert connections[0].closed and len(connections[0].requests) == 1
    method, url, headers = connections[0].requests[0]
    assert (method, url) == ('GET', '/releases/dependency.whl')
    assert headers['Accept-Encoding'] == 'identity' and 'Authorization' not in headers


@pytest.mark.parametrize('response', [{'status': '302 Found', 'headers': {'Location': 'https://other.example.org/a'}},
    {'status': '401 Unauthorized'}, {'status': '404 Not Found'}, {'status': '206 Partial Content'},
    {'headers': {'Content-Length': '1000'}}, {'headers': {'Content-Encoding': 'gzip'}},
    {'payload': b'x'*len(PAYLOAD)}, {'payload': PAYLOAD[:-1], 'headers': {}}, {'payload': PAYLOAD+b'x', 'headers': {}}, {'payload': b'', 'headers': {}}])
def test_download_refusal_removes_all_staging(tmp_path, monkeypatch, response):
    connections = fake_download(monkeypatch, **response); path = tmp_path/'deps'
    with pytest.raises((reuse.GitHubActionsError, http.client.HTTPException)): reuse.stage_dependencies(gate(), path)
    assert not path.exists() and connections[0].closed


def test_existing_staging_never_reused_or_deleted(tmp_path):
    path = tmp_path/'deps'; path.mkdir(); sentinel = path/'preserve'; sentinel.write_text('original')
    with pytest.raises(FileExistsError): reuse.stage_dependencies(gate(), path)
    assert sentinel.read_text() == 'original'


def test_staging_readback_independently_rejects_tampered_file(tmp_path, monkeypatch):
    def broken(item, hosts, destination, deadline):
        destination.write_bytes(b'x'*len(PAYLOAD)); destination.chmod(0o444)
    monkeypatch.setattr(reuse, 'retrieve_dependency', broken); path = tmp_path/'deps'
    with pytest.raises(reuse.GitHubActionsError, match='readback digest'): reuse.stage_dependencies(gate(), path)
    assert not path.exists()


def test_staging_readback_rejects_symlink(tmp_path, monkeypatch):
    external = tmp_path/'outside'; external.write_bytes(PAYLOAD)
    def broken(item, hosts, destination, deadline): destination.symlink_to(external)
    monkeypatch.setattr(reuse, 'retrieve_dependency', broken)
    with pytest.raises(reuse.GitHubActionsError, match='identity differs'): reuse.stage_dependencies(gate(), tmp_path/'deps')
    assert external.read_bytes() == PAYLOAD


def test_capsule_mount_boundary_and_no_ambient_network(tmp_path, monkeypatch):
    src = tmp_path/'src'; src.mkdir(); deps = tmp_path/'deps'; deps.mkdir(); calls = []
    monkeypatch.setattr(subprocess, 'run', lambda args, **kw: calls.append((args, kw)))
    g = gate(); env = reuse.build_environment(g, 'a'*40, 'b'*40)
    reuse.run_capsule(src, tmp_path/'cid', g, IMAGE_ID, ['python', '--version'], env, dependencies=deps)
    args = calls[0][0]
    assert args[args.index('--network')+1] == 'none' and '--read-only' in args and '--pull=never' in args
    assert f'type=bind,source={deps},target=/deps,readonly' in args and f'type=bind,source={src},target=/src,readonly' in args
    assert '/tmp:rw,nosuid,nodev,mode=1777,size=536870912' in args
    assert 'DEVTOOL_DEPENDENCIES=/deps' in args and args[-3:] == [IMAGE_ID, 'python', '--version']
    with pytest.raises(reuse.GitHubActionsError): reuse.run_capsule(src, tmp_path/'cid', g, IMAGE_ID, ['python'], env)
    with pytest.raises(reuse.GitHubActionsError): reuse.run_capsule(src, tmp_path/'cid', {'scope': 'linux/amd64'}, IMAGE_ID, ['python'], {}, dependencies=deps)
    assert len(calls) == 1


def test_native_v6_receipts_fresh_and_reuse_without_download(make, monkeypatch):
    f = make(configure=network_policy); downloads = fake_download(monkeypatch); executions = []; old_execute = reuse.execute_capsule
    def execute(root, source, gate, image_id, **kw):
        return (REAL_EXECUTE if reuse.network_gate(gate) else old_execute)(root, source, gate, image_id, **kw)
    def capsule(source, cidfile, gate, image_id, argv, environment, *, dependencies=None, **kw):
        assert (dependencies/'dependency.whl').read_bytes() == PAYLOAD
        assert (source/'requirements.lock').is_file() and environment['DEVTOOL_DEPENDENCIES'] == '/deps'
        executions.append((gate['id'], argv))
    monkeypatch.setattr(reuse, 'execute_capsule', execute); monkeypatch.setattr(reuse, 'run_capsule', capsule)
    prior, target = all_runs(f)
    assert len(downloads) == len(executions) == 1
    assert prior['unit']['schema'] == target['unit']['schema'] == reuse.NETWORK_SCHEMA
    assert prior['unit']['fingerprint_algorithm'] == reuse.NETWORK_ALGORITHM
    assert prior['unit']['mode'] == 'executed' and target['unit']['mode'] == 'reused'
    assert prior['unit']['dependency_profile'] == target['unit']['dependency_profile'] == target['unit']['original']['dependency_profile']
    assert prior['unit']['build_input_sha256'] == target['unit']['build_input_sha256']
    assert target['integration']['schema'] == reuse.PARTIAL_SCHEMA
    result = f.observe(); assert result['qualified'] and decisions(result)['unit']['satisfied']
    assert result['gates'][0]['dependency_profile'] == target['unit']['dependency_profile'] and len(downloads) == 1


def test_failed_dependency_never_executes_or_publishes_receipt(make, monkeypatch):
    f = make(configure=network_policy); fake_download(monkeypatch, payload=b'x'*len(PAYLOAD))
    monkeypatch.setattr(reuse, 'execute_capsule', REAL_EXECUTE)
    def forbidden(*args, **kw): raise AssertionError('Capsule ran with unverified dependency')
    monkeypatch.setattr(reuse, 'run_capsule', forbidden)
    with pytest.raises(reuse.GitHubActionsError): f.host('unit', 'pull_request')
    assert not (f.tmp/'unit-pull_request'/'source-reuse.json').exists() and not f.api.artifacts


@pytest.mark.parametrize('field,value', [('schema', reuse.PARTIAL_SCHEMA), ('fingerprint_algorithm', reuse.FINGERPRINT_ALGORITHM),
    ('dependency_profile', {'manifest_sha256': '0'*64})])
def test_original_dependency_receipt_tampering_requires_fresh(make, field, value):
    f = make(configure=network_policy); old = f.host('unit', 'pull_request'); f.api.put_gate(f.gates['unit'], {**old, field: value})
    target = f.host('unit', 'push'); assert target['mode'] == 'executed' and f.calls[-1] == (f.target, 'unit')


def test_native_target_dependency_binding_tamper_isolated(make):
    f = make(configure=network_policy); _, target = all_runs(f)
    forged = deepcopy(target['unit']); forged['dependency_profile']['manifest_sha256'] = '0'*64; f.api.put_gate(f.gates['unit'], forged)
    result = f.observe(); assert not result['qualified'] and result['partial_qualification']['fresh_required'] == ['unit']
    assert decisions(result)['lint']['satisfied'] and decisions(result)['integration']['satisfied']


def test_every_dependency_field_and_profile_changes_fingerprint(make):
    f = make(configure=network_policy); g = f.gates['unit']
    baseline = reuse.provider_build_inputs(f.root, f.api, f.policy, g, f.target, f.tree)[1]
    for field, value in [('url', f'https://{HOST}/other/file.whl'), ('name', 'other.whl'), ('sha256', 'a'*64), ('size', len(PAYLOAD)+1)]:
        changed = deepcopy(g); changed['build_inputs']['dependency_profile']['files'][0][field] = value
        assert reuse.provider_build_inputs(f.root, f.api, f.policy, changed, f.target, f.tree)[1] != baseline
    changed = deepcopy(g); changed['build_inputs']['dependency_profile']['scratch_bytes'] += 1
    assert reuse.provider_build_inputs(f.root, f.api, f.policy, changed, f.target, f.tree)[1] != baseline


def test_old_contract_cannot_admit_new_dependency_profile():
    g = gate(); g['input_contract'] = reuse.FINGERPRINT_CONTRACT
    with pytest.raises(reuse.GitHubActionsError): reuse.reviewed_build_inputs(g)


def test_dependency_hard_deadline_interrupts_slow_dns(tmp_path, monkeypatch):
    import signal
    previous = signal.getsignal(signal.SIGALRM)
    monkeypatch.setattr(reuse, 'DEPENDENCY_TIMEOUT', 0.03)
    def stuck(*args): time.sleep(5); raise AssertionError('deadline did not fire')
    monkeypatch.setattr(reuse, 'open_dependency_connection', stuck)
    start = time.monotonic()
    with pytest.raises(reuse.GitHubActionsError, match='deadline exceeded'):
        reuse.stage_dependencies(gate(), tmp_path/'deps')
    assert time.monotonic()-start < 2 and not (tmp_path/'deps').exists()
    assert signal.getsignal(signal.SIGALRM) == previous and signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_deadline_does_not_override_active_owner():
    import signal
    signal.setitimer(signal.ITIMER_REAL, 20)
    try:
        with pytest.raises(reuse.GitHubActionsError, match='already owned'):
            with reuse.dependency_deadline(1): pytest.fail('borrowed timer')
        assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


@pytest.mark.parametrize('headers', [{'Content-Length': str(len(PAYLOAD)), 'Transfer-Encoding': 'chunked'},
    {'Content-Length': str(len(PAYLOAD)), 'content-length': str(len(PAYLOAD))},
    {'Transfer-Encoding': 'gzip'}, {'Content-Encoding': 'identity', 'content-encoding': 'identity'}])
def test_ambiguous_http_framing_rejected(tmp_path, monkeypatch, headers):
    fake_download(monkeypatch, headers=headers)
    with pytest.raises(reuse.GitHubActionsError): reuse.stage_dependencies(gate(), tmp_path/'deps')
    assert not (tmp_path/'deps').exists()


@pytest.mark.parametrize('address', ['64:ff9b::7f00:1', '2002:7f00:0001::1', '64:ff9b:1::1'])
def test_transition_addresses_rejected(monkeypatch, address):
    monkeypatch.setattr(reuse, 'resolve_dependency_addresses', lambda *a, **k: [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', (address, 443, 0, 0))])
    with pytest.raises(reuse.GitHubActionsError): reuse.public_dependency_addresses(HOST)


def test_bounded_real_resolver_rejects_loopback():
    # Real fixed child resolver, no external DNS/network or proxy.
    rows = reuse.resolve_dependency_addresses('localhost', 5)
    assert rows and all(ipaddress.ip_address(row[-1][0]).is_loopback for row in rows)
    with pytest.raises(reuse.GitHubActionsError, match='nonpublic'):
        reuse.public_dependency_addresses('localhost')


def test_real_local_tls_transfer_and_hostname_verification(tmp_path, monkeypatch):
    import shutil
    import threading
    from types import SimpleNamespace
    openssl = shutil.which('openssl')
    if not openssl:
        pytest.skip('openssl unavailable for local TLS fixture')
    cert = tmp_path/'cert.pem'; key = tmp_path/'key.pem'
    subprocess.run([openssl, 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes',
        '-subj', '/CN='+HOST, '-addext', 'subjectAltName=DNS:'+HOST, '-addext', 'basicConstraints=critical,CA:TRUE',
        '-keyout', str(key), '-out', str(cert), '-days', '1'], check=True, timeout=10, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); tls.load_cert_chain(cert, key)
    monkeypatch.setattr(ssl, 'get_default_verify_paths', lambda: SimpleNamespace(openssl_cafile=str(cert), openssl_capath=None))
    for expected_host, should_succeed in ((HOST, True), ('wrong.example.org', False)):
        listener = socket.socket(); listener.bind(('127.0.0.1', 0)); listener.listen(1); listener.settimeout(5)
        address = listener.getsockname(); observed = []; errors = []
        def serve():
            try:
                conn, _ = listener.accept()
                with conn, tls.wrap_socket(conn, server_side=True) as secure:
                    secure.settimeout(3); request = b''
                    while b'\r\n\r\n' not in request:
                        data = secure.recv(4096)
                        if not data: raise OSError('Incomplete TLS fixture request')
                        request += data
                    observed.append(request)
                    secure.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: '+str(len(PAYLOAD)).encode()+b'\r\nConnection: close\r\n\r\n'+PAYLOAD)
            except (OSError, ssl.SSLError) as exc: errors.append(exc)
            finally: listener.close()
        thread = threading.Thread(target=serve); thread.start()
        # The local TLS fixture intentionally substitutes only the checked-address
        # resolver; the separate public-address tests retain all production guards.
        monkeypatch.setattr(reuse, 'public_dependency_addresses', lambda host, timeout: [(socket.AF_INET, socket.SOCK_STREAM, 6, address)])
        dest = tmp_path/('ok' if should_succeed else 'wrong')
        item = {**profile()['files'][0], 'url': f'https://{expected_host}/releases/dependency.whl'}
        try:
            if should_succeed:
                reuse.retrieve_dependency(item, [expected_host], dest, time.monotonic()+5)
                assert dest.read_bytes() == PAYLOAD
            else:
                with pytest.raises(ssl.SSLCertVerificationError):
                    reuse.retrieve_dependency(item, [expected_host], dest, time.monotonic()+5)
                assert not dest.exists()
        finally:
            thread.join(6)
        assert not thread.is_alive()
        if should_succeed:
            assert not errors and b'GET /releases/dependency.whl HTTP/1.1' in observed[0] and b'Authorization:' not in observed[0]
        else: assert errors and not observed


def test_staged_wheel_consumed_by_real_offline_python_installer(tmp_path, monkeypatch):
    """Real package bytes and pip; this does not claim an OCI run."""
    import importlib.util
    import os
    import sys
    from zipfile import ZipFile
    if importlib.util.find_spec('pip') is None:
        pytest.skip('local pip unavailable')
    name = 'qre_example-1.0-py3-none-any.whl'
    info = 'qre_example-1.0.dist-info'
    files = {'qre_example.py': 'answer = 42\n', info+'/METADATA': 'Metadata-Version: 2.1\nName: qre-example\nVersion: 1.0\n',
             info+'/WHEEL': 'Wheel-Version: 1.0\nGenerator: QRE05-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n'}
    buffer = io.BytesIO()
    with ZipFile(buffer, 'w') as archive:
        for path, value in files.items(): archive.writestr(path, value)
        archive.writestr(info+'/RECORD', ''.join(path+',,\n' for path in [*files, info+'/RECORD']))
    payload = buffer.getvalue(); g = gate(); row = g['build_inputs']['dependency_profile']
    row['files'] = [{'name': name, 'url': f'https://{HOST}/releases/{name}', 'sha256': reuse.digest(payload), 'size': len(payload)}]
    fake_download(monkeypatch, payload=payload); deps = tmp_path/'deps'; reuse.stage_dependencies(g, deps)
    site = tmp_path/'site'; env = {**os.environ, 'PIP_CONFIG_FILE': os.devnull, 'PIP_NO_INDEX': '1', 'PIP_DISABLE_PIP_VERSION_CHECK': '1'}
    subprocess.run([sys.executable, '-I', '-B', '-m', 'pip', 'install', '--no-index', '--no-deps', '--no-build-isolation',
                    '--disable-pip-version-check', '--target', str(site), str(deps/name)], env=env, check=True, timeout=30, capture_output=True)
    result = subprocess.check_output([sys.executable, '-I', '-B', '-c',
                                     'import sys; sys.path.insert(0,sys.argv[1]); import qre_example; print(qre_example.answer)', str(site)], timeout=5)
    assert result == b'42\n' and reuse.digest((deps/name).read_bytes()) == row['files'][0]['sha256']


def test_partial_multifile_stage_failure_discards_verified_first_file(tmp_path, monkeypatch):
    g = gate(); row = g['build_inputs']['dependency_profile']; row['files'].append({**row['files'][0], 'name': 'second.whl'})
    calls = []
    def connect(host, deadline):
        calls.append(host)
        return Connection(payload=PAYLOAD if len(calls) == 1 else b'x'*len(PAYLOAD))
    monkeypatch.setattr(reuse, 'open_dependency_connection', connect)
    with pytest.raises(reuse.GitHubActionsError): reuse.stage_dependencies(g, tmp_path/'deps')
    assert len(calls) == 2 and not (tmp_path/'deps').exists()


def test_staging_refuses_unexpected_mode(tmp_path, monkeypatch):
    def broken(item, hosts, destination, deadline):
        destination.write_bytes(PAYLOAD); destination.chmod(0o755)
    monkeypatch.setattr(reuse, 'retrieve_dependency', broken)
    with pytest.raises(reuse.GitHubActionsError, match='identity differs'):
        reuse.stage_dependencies(gate(), tmp_path/'deps')


def test_mount_delimiter_refused_before_execution(tmp_path, monkeypatch):
    src = tmp_path/'source,readonly'; src.mkdir(); deps = tmp_path/'deps'; deps.mkdir()
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('Unsafe mount reached Docker'))
    with pytest.raises(reuse.GitHubActionsError, match='mount path'):
        reuse.run_capsule(src, tmp_path/'cid', gate(), IMAGE_ID, ['python'], {}, dependencies=deps)


def test_valid_chunked_transfer_exact_payload(tmp_path, monkeypatch):
    fake_download(monkeypatch, payload=(format(len(PAYLOAD), 'x').encode()+b'\r\n'+PAYLOAD+b'\r\n0\r\n\r\n'),
                  headers={'Transfer-Encoding': 'chunked'})
    reuse.stage_dependencies(gate(), tmp_path/'deps')
    assert (tmp_path/'deps'/'dependency.whl').read_bytes() == PAYLOAD
