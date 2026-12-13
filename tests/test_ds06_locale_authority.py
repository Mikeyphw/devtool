"""DS06 exact common-engine authority and immutable history regression."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from devtool.launcher_v4_carrier_author import authority


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_unreviewed_locale_record_refused(tmp_path):
    doc = {'schema': 'agent.ordenator.showcase-baseline.v1', 'version': '4.1.0',
           'reference_only': True, 'runner_version': '4.1.13'}
    for key in ('builder', 'foundation', 'runner'):
        asset = tmp_path / (key + '.pyz')
        asset.write_bytes(key.encode())
        doc[key] = {'file': asset.name, 'sha256': digest(asset), 'size': asset.stat().st_size}
    doc['android_resource_compatibility'] = {'schema': 'agent.ordenator.android-locale-compatibility.v1',
                                             'previous_baseline': {}, 'qualification': {}}
    path = tmp_path / 'baseline.json'
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match='unreviewed Android locale authority'):
        authority(path, digest(path), tmp_path)


def test_exact_committed_locale_authority():
    location = os.environ.get('DEVTOOL_DS06_AUTHORITY')
    if not location:
        pytest.skip('requires explicitly selected immutable common authority')
    root = Path(location)
    current = root / 'showcase-v4-baseline_cg.json'
    previous = root / 'V1143_showcase-v4-baseline_cg.json'
    old = authority(previous, '71b20c8368d8e5aaf2c9dcf6a3f8adad17762d91273332550947a4f77cb8985a', root)
    new = authority(current, 'f582f400fabe666f32ba4be326e693499b34a2f267c6b502e3b34fd7e93e781a', root)
    assert new.eor_readers() == old.eor_readers()
    assert new.runner_sha256 == old.runner_sha256
    assert new.default_lifecycle_approvals == old.default_lifecycle_approvals
    assert new.builder != old.builder and new.foundation != old.foundation
    assert new.shared_sha256 == old.shared_sha256
    assert new.merge_shared_sha256 == old.merge_shared_sha256
    assert new.delete_shared_sha256 == old.delete_shared_sha256
