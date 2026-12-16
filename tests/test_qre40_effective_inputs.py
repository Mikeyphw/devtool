"""Exact source and cross-lane input closure; native analysis stays advisory."""
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import qualification_effective_inputs as e
from devtool import qualification_selective_invalidation as i


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


def commit(root, label):
    git(root, 'add', '.'); git(root, 'commit', '-qm', label)
    return git(root, 'rev-parse', 'HEAD')


def gate(id, paths, *, requires=None, profile='native', resources=None):
    return {'id': id, 'paths': paths, 'requires': requires or [], 'profile': profile, 'resources': resources or []}


@pytest.fixture
def source(tmp_path):
    r = tmp_path / 'repo'; r.mkdir(); git(r, 'init', '-qb', 'main')
    git(r, 'config', 'user.name', 'Fixture'); git(r, 'config', 'user.email', 'fixture@example.invalid')
    for p, data in {'pkg/__init__.py':'', 'pkg/a.py':'from .shared import value\n', 'pkg/shared.py':'value=1\n',
                    'tests/test_a.py':'from pkg.a import value\nassert value == 1\n',
                    'tests/test_b.py':'import importlib\nimportlib.import_module("pkg.a")\n',
                    'pyproject.toml':'[project]\nname="fixture"\n', 'notes':'base'}.items():
        (r/p).parent.mkdir(parents=True, exist_ok=True); (r/p).write_text(data)
    return r, commit(r, 'base')


def test_transitive_static_inputs_and_unknown(source):
    r, base = source
    (r/'pkg/shared.py').write_text('value=2\n'); target = commit(r,'shared')
    out = e.plan(r, base, target, [gate('a',['tests/test_a.py']), gate('b',['tests/test_b.py'],requires=['a'])])
    a,b = out['gates']
    assert 'pkg/shared.py' in a['paths'] and 'pkg/__init__.py' in a['paths']
    assert 'pyproject.toml' in a['paths'] and a['changed_inputs'] == ['pkg/shared.py']
    assert b['affected_prerequisites'] == ['a'] and b['unknown'] and b['impact'] == 'CHANGED'
    assert not out['qualified'] and not out['skip_authorized']


def test_projection_never_uses_ambient_checkout(source):
    r, base = source
    before, data = e.projection(r,base,['pkg'])
    (r/'pkg/shared.py').write_text('dirty')
    assert e.projection(r,base,['pkg']) == (before,data)
    assert data['pkg/shared.py'] == b'value=1\n'
    (r/'pkg/symlink').symlink_to('/etc/passwd'); head = commit(r,'symlink')
    with pytest.raises(e.InputRefusal,match='NONREGULAR_INPUT'): e.projection(r,head,['pkg'])


def test_cross_lane_combined_behavior(source):
    r, base = source
    # Two independent changes pass against the common base but fail together.
    (r/'left.py').write_text('value=0\n'); (r/'right.py').write_text('value=0\n')
    (r/'gate.py').write_text('import left,right\nassert left.value + right.value <= 1\n')
    base = commit(r,'interaction fixture'); git(r,'checkout','-qb','left')
    (r/'left.py').write_text('value=1\n'); left = commit(r,'left')
    subprocess.run([sys.executable,'-B',str(r/'gate.py')],check=True,cwd=r)
    git(r,'checkout','-qb','right',base); (r/'right.py').write_text('value=1\n'); right=commit(r,'right')
    subprocess.run([sys.executable,'-B',str(r/'gate.py')],check=True,cwd=r)
    git(r,'merge','--no-ff','-qm','integrate',left); target=git(r,'rev-parse','HEAD')
    assert subprocess.run([sys.executable,'-B',str(r/'gate.py')],cwd=r,capture_output=True).returncode != 0
    lanes=[{'id':'left','base':base,'head':left,'resources':['shared']},{'id':'right','base':base,'head':right,'resources':['shared']}]
    out=e.plan(r,base,target,[gate('integration',['gate.py'])],lanes=lanes)
    assert out['gates'][0]['lanes']==['left','right'] and out['gates'][0]['impact']=='CHANGED'
    assert out['conflicts']==[{'lanes':['left','right'],'paths':[],'resources':['shared']}]


def test_roster_changes_and_dependency_propagation(source):
    r,base=source
    (r/'notes').write_text('changed'); target=commit(r,'outside')
    old=[gate('old',['pkg']),gate('stable',['tests/test_a.py'])]
    new=[gate('new',['pkg']),gate('stable',['tests/test_a.py'],requires=['new'])]
    out=i.plan(r,base,target,old,new)
    assert out['removed_obligations'][0]['id']=='old'
    assert out['local_gates'][0]['reasons']==['GATE_ADDED']
    assert 'PREREQUISITE_INVALIDATED' in out['local_gates'][1]['reasons']
    with pytest.raises(e.InputRefusal,match='MISSING_OR_CYCLIC_GATE_DEPENDENCY'):
        e.plan(r,base,target,[gate('a',['pkg'],requires=['b']),gate('b',['pkg'],requires=['a'])])


def test_integrated_resolution_change_is_not_lane_equivalence(source):
    r,base=source; git(r,'checkout','-qb','lane'); (r/'pkg/shared.py').write_text('value=2\n'); lane=commit(r,'lane')
    (r/'pkg/shared.py').write_text('value=3\n'); target=commit(r,'resolution')
    out=e.plan(r,base,target,[gate('a',['tests/test_a.py'])],lanes=[{'id':'lane','base':base,'head':lane,'resources':[]}])
    assert out['lanes']['lane']['integration_changed']==['pkg/shared.py']
    with pytest.raises(e.InputRefusal,match='LANE_IDENTITY_MISMATCH'):
        e.plan(r,base,target,[gate('a',['pkg'])],lanes=[{'id':'lane','base':lane,'head':lane,'resources':[]}])


def test_batched_projection_matches_individual_reads_and_deduplicates(source, monkeypatch):
    r, _ = source
    # Distinct paths/modes can have the same blob identity, including binary
    # data that resembles a batch response header or contains NUL/newlines.
    for i in range(40):
        (r/'pkg'/f'blob-{i}').write_bytes(b'\0\n' + bytes([i % 10]))
    (r/'pkg/blob-39').chmod(0o755)
    head = commit(r, 'many files')
    tree, rows = e.inventory(r, head)
    names = e.select(rows, ['pkg'])
    expected = {name: e.read_blob(r, rows[name]) for name in sorted(names)}
    original = e.git_bytes; calls = []
    def observe(root, *args, **kwargs):
        calls.append((args, kwargs))
        return original(root, *args, **kwargs)
    monkeypatch.setattr(e, 'git_bytes', observe)
    meta, result = e.projection(r, head, ['pkg'])
    assert result == expected and meta['tree'] == tree
    assert len(calls) == 4  # commit, ls-tree, tree batch, blob batch
    assert calls[-1][0] == ('cat-file', '--batch')
    assert len(calls[-1][1]['input_bytes'].splitlines()) == len({rows[n]['oid'] for n in names})
    assert {row['path']: row['mode'] for row in meta['inputs']}['pkg/blob-39'] == '100755'
    assert meta['projection_sha256'] == e.digest(meta['inputs'])


@pytest.mark.parametrize('damage', ['bytes', 'truncated', 'extra', 'header'])
def test_batched_projection_refuses_invalid_object_response(source, monkeypatch, damage):
    r, base = source
    tree, rows = e.inventory(r, base)
    original = e.git_bytes
    def corrupt(root, *args, **kwargs):
        raw = original(root, *args, **kwargs)
        if damage == 'bytes':
            at = raw.index(b'\n') + 1
            return raw[:at] + bytes([raw[at] ^ 1]) + raw[at+1:]
        if damage == 'truncated':
            return raw[:-1]
        if damage == 'extra':
            return raw + b'\n'
        return raw.replace(b' blob ', b' tree ', 1)
    monkeypatch.setattr(e, 'git_bytes', corrupt)
    with pytest.raises(e.InputRefusal, match='BLOB_OBJECT_CHANGED'):
        e._project_inventory(r, base, tree, rows, ['pkg/shared.py'])


def test_projection_batches_large_roster(source, monkeypatch):
    r, _ = source
    for i in range(300):
        (r/'pkg'/f'file-{i}').write_text(str(i))
    head = commit(r, 'large roster')
    tree, rows = e.inventory(r, head)
    original = e.git_bytes; batches = []
    def observe(root, *args, **kwargs):
        batches.append(len(kwargs['input_bytes'].splitlines()))
        return original(root, *args, **kwargs)
    monkeypatch.setattr(e, 'git_bytes', observe)
    _, data = e._project_inventory(r, head, tree, rows, ['pkg'], max_files=400)
    assert len(data) == 303 and len(batches) == 2 and max(batches) == 256
