"""Exact consumer review and optional immutable installation integration."""
from __future__ import annotations

import json
import shutil
import pytest

from devtool import launcher_v4_carrier_author as a, launcher_v4_package as p
from devtool.launcher_v4_install import install, inspect, build, MODULES
from tests.test_tlo_m45_carrier_author import assets  # noqa: F401
from tests.test_launcher_v4_declarative import reference, runtime, git  # noqa: F401


@pytest.fixture
def reviewed(assets):
    data, shared, auth, scratch, _, _, repo, runtime = assets
    inner = a.build_inner(data, shared, auth, runtime, scratch)
    outer = a.build_outer(inner, p.sha(inner), auth, runtime, scratch)
    return outer, shared, auth, scratch, repo, runtime, git(repo, 'rev-parse', 'HEAD')


def review(case, **kw):
    raw, _, auth, scratch, repo, runtime, post = case
    return a.review_consumer(raw, p.sha(raw), auth, runtime, repo, post, scratch, **kw)


def test_exact_consumer_review_is_not_qualification(reviewed):
    raw, shared, auth, scratch, repo, runtime, post = reviewed
    report = review(reviewed)
    assert report['artifact_sha256'] == p.sha(raw)
    assert report['post_commit'] == post and report['post_tree'] == git(repo, 'rev-parse', 'HEAD^{tree}')
    assert report['shared_sha256'] == p.sha(shared)
    assert report['test_placement']['local_required'] == 1
    assert report['ci24_provider']['source'] == post
    assert report['ci24_provider']['status'] == 'UNREVIEWED'
    assert report['ci24_acceptance'] == 'NOT_OBSERVED'
    assert report['installation'] == {'status': 'NOT_REQUESTED', 'required': False}
    assert report['structural_only'] and not report['qualified'] and not report['published']
    assert not report['mutation_performed'] and not list(scratch.iterdir())
    assert not git(repo, 'status', '--porcelain') and not git(runtime, 'status', '--porcelain')


@pytest.mark.parametrize('drift', ['digest', 'post', 'origin', 'branch', 'dirty', 'engine'])
def test_consumer_drift_refuses_before_builder(reviewed, monkeypatch, drift):
    raw, _, auth, scratch, repo, runtime, post = reviewed
    digest = p.sha(raw)
    if drift == 'digest': digest = '0' * 64
    if drift == 'post': post = git(repo, 'rev-parse', 'HEAD^')
    if drift == 'origin': git(repo, 'remote', 'set-url', 'origin', 'https://github.com/example/foreign.git')
    if drift == 'branch': git(repo, 'switch', '-c', 'wrong')
    if drift == 'dirty': (repo / 'dirty').touch()
    if drift == 'engine':
        members = a._member_bytes(raw)
        members['__main__.py'] = b'bad'
        raw = p.archive_bytes(members); digest = p.sha(raw)
    monkeypatch.setattr(a, '_invoke', lambda *args: pytest.fail('drift must refuse before builder'))
    with pytest.raises((ValueError, RuntimeError)):
        a.review_consumer(raw, digest, auth, runtime, repo, post, scratch)


def test_optional_install_rollback_without_carrier_change(reviewed, tmp_path):
    raw, shared, auth, scratch, repo, runtime, post = reviewed
    root = tmp_path / 'installed'
    artifact = tmp_path / 'shared.pyz'; artifact.write_bytes(shared)
    first = install(root, artifact=artifact, digest=p.sha(shared), expected_current=None, approved=True)
    assert first['current'] == p.sha(shared)
    assert review(reviewed, installation=root)['installation']['status'] == 'SAME_EMBEDDED_BYTES'
    alternate = tmp_path / 'alternate'; (alternate / 'devtool').mkdir(parents=True)
    for name in MODULES:
        shutil.copyfile(runtime / 'devtool' / (name + '.py'), alternate / 'devtool' / (name + '.py'))
    with (alternate / 'devtool/launcher_v4.py').open('ab') as f:
        f.write(b'\n# independent test build\n')
    new = build(alternate); newpath = tmp_path / 'new.pyz'; newpath.write_bytes(new)
    install(root, artifact=newpath, digest=p.sha(new), expected_current=p.sha(shared), approved=True)
    before = inspect(root)
    report = review(reviewed, installation=root)
    assert report['installation']['status'] == 'OTHER_VERIFIED_BYTES'
    assert report['installation']['required'] is False and inspect(root) == before
    install(root, operation='rollback', expected_current=p.sha(new), approved=True)
    assert review(reviewed, installation=root)['installation']['status'] == 'SAME_EMBEDDED_BYTES'
    assert p.sha(raw) == report['artifact_sha256'] and git(repo, 'rev-parse', 'HEAD') == post
    assert artifact.read_bytes() == shared and newpath.read_bytes() == new


def test_cli_review_report_is_not_a_package(reviewed, assets, capsys):
    raw, _, auth, scratch, repo, runtime, post = reviewed
    _, _, _, _, baseline, showcase, _, _ = assets
    outer = scratch / 'consumer.pyz'; outer.write_bytes(raw)
    output = scratch / 'report.json'
    isolated = scratch.parent / 'review-scratch'; isolated.mkdir(mode=0o700)
    args = ['--baseline', str(baseline), '--baseline-sha256', auth.baseline_sha256,
            '--showcase', str(showcase), '--runtime', str(runtime), '--scratch', str(isolated),
            '--output', str(output), 'review', '--artifact', str(outer), '--artifact-sha256', p.sha(raw),
            '--repo', str(repo), '--post-commit', post]
    assert a.main(args) == 0
    report = json.loads(output.read_bytes()); envelope = json.loads(capsys.readouterr().out)
    assert not envelope['deterministic_rebuild'] and not envelope['qualified']
    assert report['schema'] == 'devtool.launcher-consumer-review.v1' and not report['qualified']
    assert a.main(args) == 2 and outer.read_bytes() == raw


def test_provider_drift_not_admission(reviewed, monkeypatch):
    from devtool import ci24_profiles
    monkeypatch.setattr(ci24_profiles, 'discover', lambda repo, post, slug: {
        'repository': slug, 'source': post, 'status': 'SOURCE_DRIFT', 'provider': 'historical'})
    report = review(reviewed)
    assert report['ci24_provider']['status'] == 'SOURCE_DRIFT'
    assert report['ci24_acceptance'] == 'NOT_OBSERVED' and not report['qualified']


def test_review_scratch_must_not_overlap_consumer(reviewed):
    raw, _, auth, _, repo, runtime, post = reviewed
    scratch = repo / '.git/review'; scratch.mkdir(mode=0o700)
    with pytest.raises(ValueError, match='scratch overlaps'):
        a.review_consumer(raw, p.sha(raw), auth, runtime, repo, post, scratch)
    assert not list(scratch.iterdir())


def test_pending_install_read_only(reviewed, tmp_path, monkeypatch):
    from devtool import launcher_v4_install as installer
    _, shared, _, _, _, _, _ = reviewed
    root = tmp_path / 'installed'; old = tmp_path / 'old.pyz'; old.write_bytes(shared)
    installer.install(root, artifact=old, digest=p.sha(shared), expected_current=None, approved=True)
    alternate = tmp_path / 'alternate'; (alternate / 'devtool').mkdir(parents=True)
    for name in MODULES:
        shutil.copyfile(reviewed[5] / 'devtool' / (name + '.py'), alternate / 'devtool' / (name + '.py'))
    with (alternate / 'devtool/launcher_v4.py').open('ab') as f:
        f.write(b'\n# separate build\n')
    new = build(alternate); newpath = tmp_path / 'new.pyz'; newpath.write_bytes(new)
    orig = installer._atomic
    def interrupt(path, raw):
        if path == root / 'current.pyz':
            raise OSError('controlled interruption')
        return orig(path, raw)
    with monkeypatch.context() as mp:
        mp.setattr(installer, '_atomic', interrupt)
        with pytest.raises(OSError, match='controlled interruption'):
            install(root, artifact=newpath, digest=p.sha(new), expected_current=p.sha(shared), approved=True)
    before = (root / 'install.json').read_bytes()
    report = review(reviewed, installation=root)
    assert report['installation']['status'] == 'RECOVERY_REQUIRED'
    assert not report['qualified'] and (root / 'install.json').read_bytes() == before
    assert installer.install(root, expected_current=p.sha(shared), operation='recover', approved=True)['current'] == p.sha(shared)
