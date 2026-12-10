"""Pinned private common successor qualification; no installed carrier mutation."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from devtool import launcher_v4_author as author
from devtool.launcher_v4_install import build
from devtool.native_refusal import fields
from test_launcher_v4_declarative import git, reference, runtime  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / 'tools/ordenator_eor18'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def invoke(archive, *args, env=None, rc=0, timeout=40):
    done = subprocess.run([sys.executable, '-I', '-B', str(archive), *map(str, args)],
                          env=env, capture_output=True, text=True, timeout=timeout)
    assert done.returncode == rc, (done.stdout, done.stderr)
    return done


@pytest.fixture(scope='module')
def assets(tmp_path_factory):
    authority = os.environ.get('DEVTOOL_EOR18_AUTHORITY')
    if authority is None:
        pytest.skip('EOR18 exact immutable authority assets required (explicit scoped qualification)')
    root = tmp_path_factory.mktemp('eor18-assets')
    shared = root / 'shared.pyz'
    shared.write_bytes(build(ROOT))
    outputs = [root / 'candidate', root / 'second']
    for output in outputs:
        proc = subprocess.run([sys.executable, str(TOOLS / 'build_candidate.py'), '--authority', authority,
                               '--shared', str(shared), '--output', str(output)],
                              capture_output=True, text=True, timeout=40)
        assert proc.returncode == 0, proc.stderr
    for name in ('runner.pyz', 'builder.pyz', 'foundation.pyz', 'candidate.json'):
        assert (outputs[0] / name).read_bytes() == (outputs[1] / name).read_bytes()
    receipt = json.loads((outputs[0] / 'candidate.json').read_text())
    assert receipt['admission'] == 'PENDING'
    return outputs[0], shared, Path(authority)


def test_exact_predecessor_reference_and_adapters(assets):
    candidate, _, authority = assets
    with zipfile.ZipFile(candidate / 'foundation.pyz') as new, zipfile.ZipFile(authority / 'showcase-v410-tmux-reference.pyz') as old:
        assert new.read('payload/native.pyz') == old.read('payload/native.pyz')
        assert new.read('ordenator/native_carrier.py') == old.read('ordenator/native_carrier.py')
        assert json.loads(new.read('manifest.json'))['binding'] == json.loads(old.read('manifest.json'))['binding']
    assert invoke(candidate / 'runner.pyz', '--version').stdout.strip() == '4.1.10'


@pytest.fixture
def carrier(assets, reference, runtime, tmp_path):
    candidate, shared, _ = assets
    repo, config = reference
    data = tmp_path / 'data.zip'
    data.write_bytes(author.author(repo, runtime, config))
    inner = tmp_path / 'inner.pyz'
    outer = tmp_path / 'Delivery.pyz'
    builder, foundation = (candidate / n for n in ('builder.pyz', 'foundation.pyz'))
    invoke(builder, 'create-inner', '--data', data, '--data-sha256', sha(data), '--shared', shared, '--output', inner)
    common = ['--foundation', foundation, '--foundation-sha256', sha(foundation), '--inner-sha256', sha(inner)]
    invoke(builder, 'build', *common, '--inner', inner, '--output', outer)
    verified = json.loads(invoke(builder, 'verify', *common, '--artifact', outer, '--artifact-sha256', sha(outer)).stdout)
    assert verified['structural_only'] is True and verified['binding']['eor_profile'] == 'eor-v1'
    git(repo, 'switch', 'main')
    git(repo, 'branch', '-f', config['branch'], config['base_commit'])
    target = tmp_path / 'target'
    git(repo, 'worktree', 'add', str(target), config['branch'])
    env = dict(os.environ, XDG_STATE_HOME=str(tmp_path / 'state'), XDG_DATA_HOME=str(tmp_path / 'local-data'),
               DEVTOOL_XDG_DIR=str(tmp_path / 'native-state'), TMPDIR=str(tmp_path))
    base = ['--primary', repo, '--repo', target, '--runtime', runtime, '--json']
    return candidate, outer, data, target, config, base, env


def test_real_runner_bound_native_refusal(carrier):
    candidate, outer, data, target, config, base, env = carrier
    result = invoke(candidate / 'runner.pyz', 'run', '--name', outer.name, '--sha256', sha(outer),
                    '--downloads-dir', outer.parent, '--no-approve-all', '--copy-output', *base, env=env, rc=2)
    row = json.loads(result.stdout)
    assert row['artifact_sha256'] == sha(outer)
    assert row['carrier_correlation_verified'] is True and row['native_durable_receipt_verified'] is True
    native = row['native']
    assert native['execution_identity'] == row['execution_identity']
    assert native['execution_identity']['carrier_sha256'] == sha(outer)
    assert native['execution_identity']['package_sha256'] == sha(data)
    assert native['exit_code'] == 2
    assert git(target, 'rev-parse', 'HEAD') == config['base_commit']
    assert json.loads(Path(row['report_path']).read_text())['execution_identity'] == native['execution_identity']


def test_runner_rejects_unbound_selectors(carrier):
    candidate, outer, _, target, config, base, env = carrier
    for extra in (('--approve-merge',), ('--merge-after-ci',),
                  ('--expected-plan', '0' * 64), ('--notify', '--notify')):
        invoke(candidate / 'runner.pyz', 'run', '--name', outer.name, '--sha256', sha(outer),
               '--downloads-dir', outer.parent, '--no-approve-all', *base, *extra, env=env, rc=2)
        assert git(target, 'rev-parse', 'HEAD') == config['base_commit']


def test_projection_strict_typed_records(assets):
    candidate, _, _ = assets
    example = fields('APPLY_APPROVAL_REQUIRED', causes=['MERGE_APPROVAL_REQUIRED'])
    channel = {'state': 'submitted', 'backend': 'termux-toast', 'recorded': False}
    notification = {'schema': 'devtool.notification-event.v1', 'event_id': 'a' * 64,
                    'channels': {'notifications': {'state': 'not-requested'}, 'toasts': channel}}
    payload = {**example, 'notification': notification}
    code = ('import sys,json;sys.path.insert(0,sys.argv[1]);'
            'from ordenator.bootstrap import project;print(json.dumps(project(json.loads(sys.stdin.read()))))')
    for archive in ('runner.pyz', 'foundation.pyz'):
        def project(value):
            proc = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(candidate / archive)],
                                  input=json.dumps(value), capture_output=True, text=True, timeout=10, check=True)
            return json.loads(proc.stdout)
        good = project(payload)
        assert good['diagnostic'] == example['diagnostic'] and good['notification'] == notification
        bad = project({**payload, 'refusal_code': 'MERGE_APPROVAL_REQUIRED'})
        assert 'refusal_code' not in bad and bad['diagnostic_projection'] == 'PARTIAL_OR_REDACTED'
        bad = project({**payload, 'diagnostic': {**example['diagnostic'], 'replay_authorized': True}})
        assert 'diagnostic' not in bad and 'refusal_code' not in bad
        bad = project({**payload, 'notification': {**notification, 'channels': {'notifications': channel, 'toasts': {'state': 'duplicate'}}}})
        assert 'notification' not in bad


def test_real_local_apply_and_continuation(carrier):
    candidate, outer, _, target, config, base, env = carrier
    command = ['run', '--name', outer.name, '--sha256', sha(outer), '--downloads-dir', outer.parent,
               '--no-approve-remote', '--no-approve-recovery', *base]
    first = json.loads(invoke(candidate / 'runner.pyz', *command, env=env, timeout=120).stdout)
    assert first['native_result_verified'] and first['carrier_correlation_verified'] and first['postimage_verified']
    assert git(target, 'rev-parse', 'HEAD^{tree}') == config['post_tree']
    head = git(target, 'rev-parse', 'HEAD')
    second = json.loads(invoke(candidate / 'runner.pyz', *command, env=env, timeout=120).stdout)
    assert second['native_result_verified'] and second['carrier_correlation_verified']
    a = first['native']['native']['data']; b = second['native']['native']['data']
    assert a['session']['id'] == b['session']['id'] and b['operation_replayed'] is False
    assert head == git(target, 'rev-parse', 'HEAD')
    assert a['session']['remote_verified'] is False


def test_real_tmux_job_correlation(carrier):
    import time
    candidate, outer, _, target, config, base, env = carrier
    tmux = Path(sys.prefix) / 'bin/tmux'
    if not tmux.is_file():
        pytest.skip('real trusted tmux binary required for explicit terminal qualification')
    # A private short socket root and actual PTY, with only the clipboard
    # endpoint substituted on this non-Android qualification host.
    helper = outer.parent / 'bin'; helper.mkdir()
    captured = outer.parent / 'copy.json'
    clip = helper / 'termux-clipboard-set'
    clip.write_text('#!/bin/sh\nset -C\ncat > "$EOR18_CLIPBOARD"\n')
    clip.chmod(0o700)
    env.update(PATH=str(helper) + os.pathsep + env['PATH'], EOR18_CLIPBOARD=str(captured), TERM='xterm-256color')
    args = ['run', '--name', outer.name, '--sha256', sha(outer), '--downloads-dir', outer.parent,
            '--no-approve-all', '--copy-output', '--tmux-detached', *[x for x in base if x != '--json']]
    result = invoke(candidate / 'runner.pyz', *args, env=env, rc=75)
    job = next(line.split()[-1] for line in result.stdout.splitlines() if line.startswith('ORDENATOR_TMUX_JOB '))
    directory = Path(env['XDG_STATE_HOME']) / 'ordenator/tmux' / job
    data = json.loads((directory / 'job.json').read_text())
    try:
        deadline = time.monotonic() + 45
        receipt = directory / 'completion/receipt.json'
        while not receipt.is_file() and time.monotonic() < deadline:
            time.sleep(.1)
        assert receipt.is_file()
        final = json.loads(receipt.read_text())
        assert final['exit_code'] == 2 and final['id'] == job
        assert final['job_sha256'] == sha(directory / 'job.json')
        assert final['runner_sha256'] == sha(candidate / 'runner.pyz')
        invoke(candidate / 'runner.pyz', '--tmux-status', job, env=env, rc=2)
        copy = json.loads(captured.read_text())
        assert copy['execution_identity']['carrier_job_id'] == job
        assert copy['execution_identity']['carrier_sha256'] == sha(outer)
        assert copy['result']['carrier_correlation_verified'] is True
        assert copy['primary_exit_code'] == 2
        assert git(target, 'rev-parse', 'HEAD') == config['base_commit']
    finally:
        # Only the disposable, uniquely bound test-created socket.
        subprocess.run([str(tmux), '-S', data['socket'], 'kill-server'], capture_output=True, timeout=10)


def test_private_reader_admission_and_guarded_render(assets, carrier, runtime):
    from dataclasses import replace
    from devtool import launcher_v4_carrier_author as a
    candidate, shared, authority_root = assets
    _, outer, data, _, _, _, _ = carrier
    baseline = authority_root / 'showcase-v4-baseline_cg.json'
    prior = a.authority(baseline, 'f7fd42ccc33317569fb165d363d16b6bd28a81cdce185d3804b72b5198ff5edd', authority_root)
    assert prior.eor_shared_sha256 is None
    with pytest.raises(ValueError, match='unreviewed shared Launcher'):
        a._package(data.read_bytes(), shared.read_bytes(), prior, runtime)
    # Test-only authority object, not published/admitted governance evidence.
    scoped = replace(prior, builder=(candidate / 'builder.pyz').read_bytes(),
                     foundation=(candidate / 'foundation.pyz').read_bytes(),
                     runner_sha256=sha(candidate / 'runner.pyz'), eor_shared_sha256=sha(shared),
                     eor_shared_size=shared.stat().st_size)
    pkg, manifest = a._package(data.read_bytes(), shared.read_bytes(), scoped, runtime)
    with zipfile.ZipFile(outer) as archive:
        inner = archive.read('payload/native.pyz')
    a._inner(inner, data.read_bytes(), shared.read_bytes(), scoped, pkg, manifest)
    command = a.guarded_invocation(outer, sha(outer), scoped, action='run', approve_remote=True,
                                   ci24=True, merge_after_ci=True, approve_merge=True,
                                   expected_plan='a' * 64, acknowledge_base_race=True, notify=True)
    assert '--merge-after-ci' in command and '--expected-plan ' + 'a' * 64 in command and '--notify' in command
    assert '--no-approve-apply' in command and '--no-approve-recovery' in command
    for kwargs in ({'approve_merge': True}, {'merge_after_ci': True}, {'expected_plan': 'a' * 64}):
        with pytest.raises(ValueError):
            a.guarded_invocation(outer, sha(outer), scoped, action='run', **kwargs)
    with pytest.raises(ValueError):
        a._package(data.read_bytes(), shared.read_bytes(), replace(scoped, eor_shared_size=1), runtime)
    # Execute syntax-only verification with the retained actual Zsh when available.
    zsh = Path(sys.prefix) / 'bin/zsh'
    if zsh.is_file():
        subprocess.run([str(zsh), '-f', '-n', '-c', command], check=True, timeout=10)


def test_native_index_bound_refusal_and_conflicting_carrier(carrier, monkeypatch):
    from devtool import log_index
    candidate, outer, _, _, _, base, env = carrier
    row = json.loads(invoke(candidate / 'runner.pyz', 'run', '--name', outer.name, '--sha256', sha(outer),
                            '--downloads-dir', outer.parent, '--no-approve-all', *base, env=env, rc=2).stdout)
    # Machine JSON requested: the real outer saves a bound durable refusal.
    report = Path(row['report_path'])
    for k, v in env.items():
        if k in ('XDG_STATE_HOME', 'DEVTOOL_XDG_DIR'):
            monkeypatch.setenv(k, v)
    monkeypatch.setenv('DEVTOOL_LOG_INDEX_STATE_HOME', env['XDG_STATE_HOME'])
    reader = log_index._Reader()
    native = Path(row['native']['transcript'])
    reader.launcher(native)
    found = reader.carrier_report(report)
    assert found is not None and found.state == 'launcher-receipt-linked'
    assert found.correlation_id == row['execution_identity']['correlation_id']
    value = json.loads(report.read_bytes())
    value['execution_identity']['carrier_sha256'] = '0' * 64
    report.write_text(json.dumps(value))
    assert reader.carrier_report(report).state == 'launcher-receipt-unlinked'


def test_additive_successor_receipt_requires_all_exact_pins(assets, tmp_path):
    from devtool import launcher_v4_carrier_author as a
    import shutil
    candidate, shared, authority = assets
    # Test-only successor of the exact, independently pinned historical chain.
    # The synthetic qualification receipt is deliberately confined to pytest.
    local = tmp_path / 'fixture-authority'
    shutil.copytree(authority, local)
    old = local / 'showcase-v4-baseline_cg.json'
    prior = json.loads(old.read_text())
    new = dict(prior)
    def write(name, raw):
        path = local / name; path.write_bytes(raw)
        return {'file': name, 'size': len(raw), 'sha256': sha(path)}
    def write_json(name, value):
        return write(name, json.dumps(value, sort_keys=True).encode())
    prev = {'file': old.name, 'size': old.stat().st_size, 'sha256': sha(old)}
    for kind in ('builder', 'foundation', 'runner'):
        new[kind] = write('fixture-eor-' + kind + '.pyz', (candidate / (kind + '.pyz')).read_bytes())
    new['runner_version'] = '4.1.10'
    archive = write('fixture-only-evidence.zip', b'pytest synthetic receipt, not qualification')
    new['runner_qualification'] = archive
    pins = {k: {n: new[k][n] for n in ('sha256', 'size')} for k in ('builder', 'foundation', 'runner')}
    review = {'schema': 'agent.ordenator.carrier-successor-qualification.v1', 'status': 'PASS',
              'protocol_major': 1, 'approval_semantics': 'default-lifecycle-separate-merge-v1',
              'runner_version': '4.1.10', 'previous_baseline': prev, 'assets': pins,
              'qualification_archive': archive, 'outer_protocol_unchanged': True, 'historical_profiles_unchanged': True}
    new['qualification'] = write_json('fixture-successor-review.json', review)
    new['successor_compatibility'] = {'schema': 'agent.ordenator.carrier-successor.v1', 'protocol_major': 1,
                                      'approval_semantics': review['approval_semantics'], 'previous_baseline': prev,
                                      'qualification': new['qualification'], 'qualification_archive': archive}
    shared_pin = write('fixture-eor-shared.pyz', shared.read_bytes())
    binding = {'schema': 'agent.ordenator.eor-carrier.v1', 'shared_file': shared_pin,
               'runtime_commit': 'a' * 40, 'runtime_tree': 'b' * 40}
    eor_review = {'schema': 'agent.ordenator.eor-carrier-qualification.v1', 'status': 'PASS',
                  'previous_baseline': prev, 'assets': pins,
                  'shared': {k: shared_pin[k] for k in ('sha256', 'size')},
                  'runtime_commit': binding['runtime_commit'], 'runtime_tree': binding['runtime_tree'],
                  'qualification_archive': archive, 'historical_profiles_unchanged': True,
                  'outer_protocol_unchanged': True, 'routes': ['standard', 'deletion', 'reviewed-merge']}
    for status in ('PENDING', 'PASS'):
        eor_review['status'] = status
        binding['qualification'] = write_json('fixture-eor-review.json', eor_review)
        new['eor_compatibility'] = binding
        reviewed = write_json('fixture-eor-baseline.json', new)
        if status == 'PENDING':
            with pytest.raises(ValueError, match='EOR common qualification differs'):
                a.authority(local / reviewed['file'], reviewed['sha256'], local)
        else:
            result = a.authority(local / reviewed['file'], reviewed['sha256'], local)
            assert result.eor_shared_sha256 == sha(shared)
    # Changing the old committed reader pin remains refused even with a matching new digest.
    new['native_shared_sha256'] = '0' * 64
    reviewed = write_json('fixture-eor-baseline.json', new)
    with pytest.raises(ValueError, match='historical carrier authority changed'):
        a.authority(local / reviewed['file'], reviewed['sha256'], local)


def test_common_candidate_deletion_and_merge_adapter_identity(assets, runtime, tmp_path):
    from devtool import launcher_v4_package as p
    from tests.test_nls02_native_deletion import candidate as deletion
    from tests.test_launcher_v4_reviewed_merge import data as merge_data
    candidate, shared, _ = assets
    # Actual deletion source and actual two-parent bundle; builder verification
    # only here. The native mutation regression remains a separate gate.
    root = tmp_path / 'delete'; root.mkdir()
    repo, config, _, _ = deletion(root, runtime)
    raw = author.author(repo, runtime, config)
    other = tmp_path / 'merge'; other.mkdir()
    git(other, 'init', '-b', 'main');git(other, 'config', 'user.email', 'test@example.invalid');git(other, 'config', 'user.name', 'Fixture')
    (other / 'base').write_text('base');git(other, 'add', '.');git(other, 'commit', '-m', 'base');git(other, 'branch', 'upstream')
    (other / 'local').write_text('local');git(other, 'add', '.');git(other, 'commit', '-m', 'local')
    base = git(other, 'rev-parse', 'HEAD');git(other, 'switch', 'upstream')
    (other / 'upstream').write_text('upstream');git(other, 'add', '.');git(other, 'commit', '-m', 'upstream')
    upstream = git(other, 'rev-parse', 'HEAD');git(other, 'switch', '-c', 'feature/merge', base)
    git(other, 'merge', '--no-ff', '-m', 'reviewed', upstream)
    binding = {'schema': 'devtool.reviewed-merge.v1', 'repository': 'example/fork', 'branch': 'feature/merge', 'base_branch': 'main',
               'base_commit': base, 'base_tree': git(other, 'rev-parse', base + '^{tree}'),
               'upstream_commit': upstream, 'upstream_tree': git(other, 'rev-parse', upstream + '^{tree}'),
               'merge_commit': git(other, 'rev-parse', 'HEAD'), 'merge_tree': git(other, 'rev-parse', 'HEAD^{tree}')}
    bundle = other / 'source.bundle';git(other, 'bundle', 'create', str(bundle), 'refs/heads/feature/merge', '^' + base)
    merged = p.build_data(merge_data(binding, bundle.read_bytes()), protocol=p.MERGE_SCHEMA)
    for name, payload, adapter in (('deletion', raw, 'standard-v1'), ('merge', merged, 'reviewed-merge-v1')):
        data = tmp_path / (name + '.zip');data.write_bytes(payload)
        inner = tmp_path / (name + '.pyz')
        invoke(candidate / 'builder.pyz', 'create-inner', '--data', data, '--data-sha256', sha(data), '--shared', shared, '--output', inner)
        outer = tmp_path / (name + '-outer.pyz');foundation = candidate / 'foundation.pyz'
        invoke(candidate / 'builder.pyz', 'build', '--foundation', foundation, '--foundation-sha256', sha(foundation),
               '--inner', inner, '--inner-sha256', sha(inner), '--output', outer)
        result = json.loads(invoke(outer, 'inspect', '--artifact-sha256', sha(outer), '--json').stdout)
        assert result['manifest']['binding']['adapter'] == adapter and result['manifest']['binding']['eor_profile'] == 'eor-v1'
        if name == 'merge':
            assert result['manifest']['binding']['reviewed_merge'] == binding
