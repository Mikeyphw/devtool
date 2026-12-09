#!/usr/bin/env python3
"""Reproduce private EOR18 common candidates, never publish/install or admit them."""
from pathlib import Path, PurePosixPath
import argparse
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import zipfile

PINS = {
    'runner': ('ordenator-runner-v4.1.9.pyz', '896df3ecc7da58ac7021d45ef1dd8103d3e945e31ebfd5fde2f87804a0fbcfc0'),
    'builder': ('showcase-v410-tmux-builder.pyz', 'ed2e6f9cc606d98842473f0e3d9f1279cc8b82ee23d5a3e3ec5443add8c0d8cc'),
    'foundation': ('showcase-v410-tmux-reference.pyz', '88afb42a586e69f62ba38fd629cc5c6fea550bc2771587d1ea4d72937f75b1f7'),
}
SHARED = 'afea3204f90e6e1a737ef269b6be1f53adddec739d56e5b67e21393e76ed7f21'
PORTABLE_SHARED = '2f1926887aad8d8ed583315d25eae2d1545e796e0228518c01f386c13f8db3a1'
INNER_MAIN = '885b61eaa2984b7e6f2d563e80302aa815a86005376b334f78f0af0f9ec66933'
PORTABLE_INNER_MAIN = 'b6f6716c26cd7bea11e9c82d224e4f3a2985387326c2880ce7189a98c3093aa6'
PATCH_SHA256 = '4dc074b3c5ca6e9bc52c9fb696fb2782d03a51c0ea50ed008c592d7212fd8d0d'
MODULES = ('execution_identity.py', 'process_identity.py', 'native_refusal.py')


def pin(raw):
    return {'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}


def read_pinned(path, expected):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 64 * 1024 * 1024:
            raise ValueError('unsafe candidate input')
        raw = stream.read(info.st_size + 1)
    if len(raw) != info.st_size or pin(raw)['sha256'] != expected:
        raise ValueError('candidate input differs from pinned predecessor')
    return raw


def inventory(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        infos = archive.infolist()
        names = [x.filename for x in infos]
        if (len(names) != len(set(names)) or len(names) > 4096 or
                sum(x.file_size for x in infos) > 64 * 1024 * 1024 or any(
                    x.is_dir() or x.orig_filename != x.filename or
                    PurePosixPath(x.filename).is_absolute() or
                    any(p in ('', '.', '..') for p in x.filename.split('/')) or
                    '\\' in x.filename or stat.S_IFMT(x.external_attr >> 16) not in (0, stat.S_IFREG)
                    for x in infos)):
            raise ValueError('unsafe pinned archive inventory')
        return {name: archive.read(name) for name in names}


def pack(members):
    target = io.BytesIO()
    with zipfile.ZipFile(target, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, raw in sorted(members.items()):
            row = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            row.create_system = 3
            row.external_attr = (stat.S_IFREG | 0o644) << 16
            row.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(row, raw, compresslevel=9)
    return target.getvalue()


def build(authority, shared, output):
    output = output.absolute()
    if output.exists() or any(p.is_symlink() for p in output.parents):
        raise ValueError('fresh private candidate directory required')
    inputs = {k: inventory(read_pinned(authority / name, digest)) for k, (name, digest) in PINS.items()}
    # The exact historical recipe remains reproducible; the unpublished EOR19
    # portability successor is a separately pinned shared reader, not a
    # general digest substitution mechanism or a committed admission.
    with shared.open('rb') as stream:
        selected = pin(stream.read(2 * 1024 * 1024 + 1))['sha256']
    if selected not in (SHARED, PORTABLE_SHARED):
        raise ValueError('unreviewed private shared reader')
    native = inventory(read_pinned(shared, selected))
    with tempfile.TemporaryDirectory(prefix='eor18-common-') as scratch:
        root = Path(scratch)
        for kind in ('runner', 'builder'):
            for name, raw in inputs[kind].items():
                path = root / kind / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
        patch_raw = read_pinned(Path(__file__).with_name('common.patch').resolve(), PATCH_SHA256)
        if selected == PORTABLE_SHARED:
            if patch_raw.count(SHARED.encode()) != 4 or patch_raw.count(INNER_MAIN.encode()) != 1:
                raise ValueError('private reader pin inventory differs')
            patch_raw = patch_raw.replace(SHARED.encode(), PORTABLE_SHARED.encode()).replace(
                INNER_MAIN.encode(), PORTABLE_INNER_MAIN.encode())
        patch = root / 'common.patch'
        patch.write_bytes(patch_raw)
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null')
        for flags in (['--check'], []):
            subprocess.run(['git', 'apply', *flags, '--whitespace=nowarn', str(patch)], cwd=root,
                           env=env, check=True, timeout=30)
        result = {}
        for kind in ('runner', 'builder'):
            for name in MODULES:
                (root / kind / 'ordenator' / name).write_bytes(native['devtool/' + name])
            rows = {str(p.relative_to(root / kind)): p.read_bytes() for p in (root / kind).rglob('*') if p.is_file()}
            for name, raw in rows.items():
                if name.endswith('.py'):
                    compile(raw, name, 'exec')
            result[kind] = pack(rows)
        original = inputs['foundation']
        engine = {name: raw for name, raw in inventory(result['builder']).items() if name.startswith('ordenator/')}
        engine['__main__.py'] = original['__main__.py']
        inner = original['payload/native.pyz']
        manifest = json.loads(original['manifest.json'])
        manifest['engine'] = {name: pin(raw) for name, raw in sorted(engine.items())}
        result['foundation'] = pack({**engine, 'payload/native.pyz': inner,
                                     'manifest.json': (json.dumps(manifest, sort_keys=True, separators=(',', ':')) + '\n').encode()})
        # Independent candidate decoder must accept the exact preserved reference.
        check = root / 'check.pyz'
        check.write_bytes(result['foundation'])
        subprocess.run([sys.executable, '-I', '-B', str(check), 'inspect', '--artifact-sha256',
                        pin(result['foundation'])['sha256'], '--json'], check=True, capture_output=True, timeout=30)
    output.mkdir(mode=0o700)
    for kind, raw in result.items():
        with (output / (kind + '.pyz')).open('xb') as stream:
            stream.write(raw)
    receipt = {'schema': 'agent.ordenator.eor-private-candidate.v1', 'admission': 'PENDING',
               'shared_sha256': selected, 'predecessors': PINS, 'assets': {k: pin(v) for k, v in result.items()},
               'patch_sha256': pin(patch_raw)['sha256']}
    (output / 'candidate.json').write_text(json.dumps(receipt, sort_keys=True, indent=2) + '\n')
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--authority', required=True, type=Path)
    parser.add_argument('--shared', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(build(args.authority, args.shared, args.output), sort_keys=True))
