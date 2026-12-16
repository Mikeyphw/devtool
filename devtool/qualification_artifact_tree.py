"""Bounded native artifact stream. Parse reviewed USTAR bytes, never extract them.

The archive is workload output, not a trusted filesystem or a toolchain pin.
Normalized file bytes and metadata become explicit graph inputs. No links,
special files, extended tar metadata, or implicit executable permissions.
"""
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path
import stat
import tempfile
import re
import tarfile

from . import qualification_effective_inputs as e
from . import local_source_qualification as q

FORMAT = 'ustar-tree-v1'
SCHEMA = 'devtool.native-artifact-tree.v1'
CAS_FORMAT = 'ustar-cas-v1'
CAS_SCHEMA = 'devtool.native-artifact-cas.v1'
CAS_MAX_ARCHIVE = 32 * 1024**2
CAS_MAX_ENTRIES = 1024
CAS_MAX_STORE = 512 * 1024**2
CAS_MAX_OBJECTS = 4096
HEX = re.compile(r'[0-9a-f]{64}\Z')
MAX_ARCHIVE = 1024 * 1024
MAX_ENTRIES = 128
NAME = re.compile(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\Z')


def decode(raw):
    e.need(type(raw) is bytes and 1024 <= len(raw) <= MAX_ARCHIVE and len(raw) % 512 == 0,
           'ARTIFACT_TREE_SIZE')
    return _decode(io.BytesIO(raw), len(raw), MAX_ARCHIVE, MAX_ENTRIES)


def _decode(stream, size, max_archive, max_entries, sink=None):
    e.need(1024 <= size <= max_archive and size % 512 == 0, "ARTIFACT_TREE_SIZE")
    pos = 0
    entries = {}
    files = {}
    while pos + 512 <= size:
        header = stream.read(512)
        e.need(len(header) == 512, "ARTIFACT_TREE_TRUNCATED_OR_PADDING")
        pos += 512
        if not any(header):
            e.need(size-pos >= 512, 'ARTIFACT_TREE_TRAILER')
            while pos < size:
                block = stream.read(min(65536, size-pos))
                e.need(bool(block) and not any(block), 'ARTIFACT_TREE_TRAILER')
                pos += len(block)
            break
        e.need(header[257:265] == b'ustar\x0000' and header[156:157] in (b'0', b'5') and
               not any(header[157:257]) and not any(header[500:512]), 'ARTIFACT_TREE_UNSUPPORTED_HEADER')
        try:
            member = tarfile.TarInfo.frombuf(header, 'ascii', 'strict')
        except (tarfile.HeaderError, UnicodeError, ValueError) as exc:
            raise e.InputRefusal('ARTIFACT_TREE_INVALID_HEADER') from exc
        directory = member.isdir()
        # tarfile strips redundant trailing directory slashes and ignores
        # bytes after the first NUL. Reject aliases before normalization.
        fields = [header[:100], header[345:500]]
        names = [field.split(b'\0',1)[0] for field in fields]
        e.need(all(not any(field[len(name):]) for field,name in zip(fields,names)), 'ARTIFACT_TREE_INVALID_PATH_OR_ROSTER')
        raw_name = b'/'.join(part for part in (names[1],names[0]) if part)
        if directory and raw_name.endswith(b'/'):
            raw_name = raw_name[:-1]
        name = member.name
        e.need(raw_name == name.encode('ascii') and not raw_name.endswith(b'/'), 'ARTIFACT_TREE_INVALID_PATH_OR_ROSTER')
        e.need(NAME.fullmatch(name) is not None and len(name) <= 128 and e.path_name(name) == name and
               name not in entries and len(entries) < max_entries, 'ARTIFACT_TREE_INVALID_PATH_OR_ROSTER')
        e.need(0 <= member.size <= max_archive and (not directory or member.size == 0) and
               0 <= member.mode <= 0o777, 'ARTIFACT_TREE_UNSUPPORTED_METADATA')
        end = pos+member.size
        padded = (end+511)//512*512
        e.need(padded <= size, 'ARTIFACT_TREE_TRUNCATED_OR_PADDING')
        if directory:
            entries[name] = {'path':name,'kind':'directory','mode':'040755'}
        else:
            if sink is None:
                data = stream.read(member.size)
                e.need(len(data) == member.size, 'ARTIFACT_TREE_TRUNCATED_OR_PADDING')
                files[name] = data
                digest = hashlib.sha256(data).hexdigest()
            else:
                digest = sink(stream, member.size)
                files[name] = digest
            entries[name] = {'path':name,'kind':'file','mode':'100755' if member.mode & 0o111 else '100644',
                             'size':member.size,'sha256':digest}
        padding = stream.read(padded-end)
        e.need(len(padding) == padded-end and not any(padding), 'ARTIFACT_TREE_TRUNCATED_OR_PADDING')
        pos = padded
    else:
        raise e.InputRefusal('ARTIFACT_TREE_TRAILER')
    e.need(bool(files), 'ARTIFACT_TREE_EMPTY')
    # Require explicit directories; order is irrelevant. Never materialize a
    # file at a path that is also an ancestor, even with reversed tar order.
    for name in entries:
        parts = name.split('/')
        e.need(all(entries.get('/'.join(parts[:i]), {}).get('kind') == 'directory'
                   for i in range(1,len(parts))), 'ARTIFACT_TREE_PARENT_CONFLICT')
    manifest = {'schema':SCHEMA,'entries':[entries[k] for k in sorted(entries)]}
    return manifest, files


def _cas(store, *, create=False):
    e.need(store is not None, 'ARTIFACT_CAS_STORE_REQUIRED')
    root = q.private(Path(store)) / 'artifact-cas-v1'
    if create and not root.exists() and not root.is_symlink():
        q.private(root, create=True)
        q.sync_dir(root.parent)
    return q.private(root)


def _object(root, digest, size, *, materialize=False, target=None):
    e.need(type(digest) is str and HEX.fullmatch(digest) and type(size) is int and 0 <= size <= CAS_MAX_ARCHIVE,
           'ARTIFACT_CAS_OBJECT_IDENTITY')
    path = root / digest
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        e.need(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_uid == os.getuid() and
               stat.S_IMODE(before.st_mode) == 0o400 and before.st_size == size, 'ARTIFACT_CAS_UNSAFE_OBJECT')
        h = hashlib.sha256(); remaining = size; data = bytearray() if materialize else None
        while remaining:
            block = stream.read(min(remaining, 65536))
            e.need(bool(block), 'ARTIFACT_CAS_OBJECT_CHANGED')
            h.update(block); remaining -= len(block)
            if materialize: data.extend(block)
            if target is not None: target.write(block)
        e.need(not stream.read(1) and h.hexdigest() == digest and q.signature(before) == q.signature(os.fstat(stream.fileno())) == q.signature(path.lstat()),
               'ARTIFACT_CAS_OBJECT_CHANGED')
        return bytes(data) if materialize else None


def ingest(store, stream, size):
    """Caller holds graph store lease. Publish immutable objects before receipts.

    An interrupted or invalid archive can leave unreferenced objects; these
    never grant credit and are retained within the bounded store until an
    explicit reference-aware collection. No cross-store trust is inferred.
    """
    e.need(type(size) is int and 1024 <= size <= CAS_MAX_ARCHIVE and size % 512 == 0, 'ARTIFACT_TREE_SIZE')
    root = _cas(store, create=True)
    total = count = 0
    for path in root.iterdir():
        st = path.lstat()
        if re.fullmatch(r'\.pending-[a-z0-9_]{8}', path.name):
            e.need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid(), 'ARTIFACT_CAS_UNSAFE_STAGING')
            path.unlink(); continue
        e.need(HEX.fullmatch(path.name) and stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and
               st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o400 and st.st_size <= CAS_MAX_ARCHIVE,
               'ARTIFACT_CAS_UNSAFE_ROSTER')
        total += st.st_size; count += 1
        e.need(total <= CAS_MAX_STORE and count <= CAS_MAX_OBJECTS, 'ARTIFACT_CAS_STORE_LIMIT')
    q.sync_dir(root)
    def sink(source, length):
        nonlocal total, count
        fd, name = tempfile.mkstemp(prefix='.pending-', dir=root)
        try:
            with os.fdopen(fd, 'wb') as target:
                h = hashlib.sha256(); remaining = length
                while remaining:
                    block = source.read(min(remaining, 65536))
                    e.need(bool(block), 'ARTIFACT_TREE_TRUNCATED_OR_PADDING')
                    h.update(block); target.write(block); remaining -= len(block)
                digest = h.hexdigest()
                target.flush(); os.fchmod(target.fileno(), 0o400); os.fsync(target.fileno())
            dest = root / digest
            if dest.exists() or dest.is_symlink():
                _object(root, digest, length)
            else:
                e.need(total + length <= CAS_MAX_STORE and count < CAS_MAX_OBJECTS, 'ARTIFACT_CAS_STORE_LIMIT')
                q.rename_noreplace(name, dest); q.sync_dir(root)
                total += length; count += 1
            return digest
        finally:
            if os.path.lexists(name): os.unlink(name)
    manifest, _ = _decode(stream, size, CAS_MAX_ARCHIVE, CAS_MAX_ENTRIES, sink)
    e.need(not stream.read(1), 'ARTIFACT_TREE_TRAILER')
    manifest['schema'] = CAS_SCHEMA
    verify_cas(store, manifest)
    return manifest


def verify_cas(store, manifest, *, materialize=False, budget=CAS_MAX_ARCHIVE, selection=None, streaming=False):
    root = _cas(store)
    e.need(type(manifest) is dict and set(manifest) == {'schema','entries'} and manifest['schema'] == CAS_SCHEMA and
           type(manifest['entries']) is list and 0 < len(manifest['entries']) <= CAS_MAX_ENTRIES, 'ARTIFACT_CAS_MANIFEST')
    entries = {}; files = {}; total = selected_total = 0
    for row in manifest['entries']:
        e.need(type(row) is dict and type(row.get('path')) is str, 'ARTIFACT_CAS_MANIFEST')
        name = row['path']
        e.need(NAME.fullmatch(name) and len(name) <= 128 and e.path_name(name) == name and
               name not in entries and (not entries or name > next(reversed(entries))), 'ARTIFACT_CAS_MANIFEST')
        if row.get('kind') == 'directory':
            e.need(set(row) == {'path','kind','mode'} and row['mode'] == '040755', 'ARTIFACT_CAS_MANIFEST')
        else:
            e.need(set(row) == {'path','kind','mode','size','sha256'} and row['kind'] == 'file' and
                   row['mode'] in ('100644','100755') and type(row['size']) is int and 0 <= row['size'] <= CAS_MAX_ARCHIVE,
                   'ARTIFACT_CAS_MANIFEST')
            total += row['size']
            e.need(total <= CAS_MAX_ARCHIVE and type(row['sha256']) is str and HEX.fullmatch(row['sha256']), 'ARTIFACT_CAS_MANIFEST')
            selected = selection is None or name in selection
            if selected:
                selected_total += row['size']
                e.need(selected_total <= budget, 'ARTIFACT_CAS_MATERIAL_LIMIT')
            data = _object(root, row['sha256'], row['size'], materialize=materialize and selected)
            if selected:
                files[name] = ObjectRef(root, row['sha256'], row['size']) if streaming else data
        entries[name] = row
    e.need(any(r['kind'] == 'file' for r in entries.values()), 'ARTIFACT_TREE_EMPTY')
    e.need(selection is None or set(files) == set(selection), 'ARTIFACT_PROJECTION_MISSING_FILE')
    for name in entries:
        parts = name.split('/')
        e.need(all(entries.get('/'.join(parts[:i]), {}).get('kind') == 'directory' for i in range(1,len(parts))),
               'ARTIFACT_TREE_PARENT_CONFLICT')
    return files


@dataclass(frozen=True)
class ObjectRef:
    """Internal, already verified descriptor; never accepted from review JSON."""
    root: Path
    sha256: str
    size: int

    def __len__(self):
        return self.size


def material_digest(value):
    return value.sha256 if type(value) is ObjectRef else hashlib.sha256(value).hexdigest()


def write_material(output, value):
    if type(value) is ObjectRef:
        _object(q.private(value.root), value.sha256, value.size, target=output)
    else:
        output.write(value)


def staged_digest(path):
    """Stream a single-link staged file without following a substituted symlink."""
    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        e.need(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_size <= q.MAX_BYTES,
               'ARTIFACT_UNSAFE_STAGED_FILE')
        h = hashlib.sha256(); remaining = before.st_size
        while remaining:
            block = stream.read(min(remaining, 65536))
            e.need(bool(block), 'ARTIFACT_STAGED_FILE_CHANGED')
            h.update(block); remaining -= len(block)
        after = os.fstat(stream.fileno()); current = path.lstat()
        e.need(not stream.read(1) and after.st_nlink == current.st_nlink == 1 and
               q.signature(before) == q.signature(after) == q.signature(current), 'ARTIFACT_STAGED_FILE_CHANGED')
        return h.hexdigest(), before.st_size


def projection_model(review):
    spec = review.get('artifact_projection', {})
    e.need(type(spec) is dict and set(spec) <= set(review['requires']), 'ARTIFACT_PROJECTION_ROSTER')
    for paths in spec.values():
        e.need(type(paths) is list and len(paths) <= CAS_MAX_ENTRIES and
               all(type(p) is str and len(p) <= 128 and NAME.fullmatch(p) and e.path_name(p) == p for p in paths) and
               paths == sorted(set(paths)), 'ARTIFACT_PROJECTION_PATHS')
    return spec


def slots(name, proof, *, store=None, budget=CAS_MAX_ARCHIVE, selection=None, streaming=False):
    prefix = 'prerequisite/'+name+'/'
    raw = bytes.fromhex(proof['output'])
    result = {prefix+'identity': e.canonical({k:proof[k] for k in ('material_sha256','receipt_sha256')}),
              prefix+'output': raw}
    e.need(selection is None or 'artifact_tree' in proof, 'ARTIFACT_PROJECTION_NOT_TREE')
    if 'artifact_tree' in proof:
        manifest = proof['artifact_tree']
        # Retain the full producer manifest and origin as provenance. Only
        # selected file contents enter the downstream namespace and byte cap.
        result[prefix+'artifact-manifest'] = e.canonical(manifest)
        available = budget - sum(map(len, result.values()))
        if manifest.get('schema') == CAS_SCHEMA:
            e.need(raw == e.canonical(manifest), 'ARTIFACT_TREE_EVIDENCE_CHANGED')
            files = verify_cas(store, manifest, materialize=not streaming, budget=available,
                               selection=selection, streaming=streaming)
        else:
            # Legacy output embeds the full tar; filtering file slots alone
            # would still disclose unselected content via /output.
            e.need(selection is None, 'ARTIFACT_PROJECTION_REQUIRES_CAS')
            actual, files = decode(raw)
            e.need(manifest == actual, 'ARTIFACT_TREE_EVIDENCE_CHANGED')
        result.update({prefix+'artifacts/'+k:v for k,v in files.items()})
    e.need(sum(map(len,result.values())) <= budget, 'ARTIFACT_CAS_MATERIAL_LIMIT')
    return result


def _references(store, leases):
    """Mark all local history, including uncredited native execution receipts.

    The store lease excludes publishers. Scope/journal leases also exclude
    surviving workers and comparisons. Never traverse workload-controlled
    rootfs trees or trust a mutable refcount/cache.
    """
    from . import qualification_guest_gate as guest
    marked = {}
    manifests = set()

    def visit(value):
        if type(value) is dict:
            if value.get('schema') == CAS_SCHEMA:
                pin = e.digest(value)
                if pin not in manifests:
                    verify_cas(store, value)
                    for row in value['entries']:
                        if row['kind'] == 'file':
                            old = marked.setdefault(row['sha256'], row['size'])
                            e.need(old == row['size'], 'ARTIFACT_CAS_REFERENCE_CONFLICT')
                    manifests.add(pin)
                return
            if value.get('schema') == 'devtool.independent-combined-graph-comparison.v1':
                # The independent graph has its own store and local history.
                visit(value['optimized']); return
            for child in value.values(): visit(child)
        elif type(value) is list:
            for child in value: visit(child)

    for scope in sorted(store.iterdir()):
        if scope.name in ('campaign.lock', 'artifact-cas-v1'):
            continue
        e.need(HEX.fullmatch(scope.name), 'ARTIFACT_CAS_UNKNOWN_STORE_ENTRY')
        leases.enter_context(q.lock(q.private(scope)))
        history, _ = guest._history(scope)
        for intent, result in history:
            visit(intent); visit(result)
            directory = scope / f"attempt-{intent['sequence']:06d}"
            verdict = directory / 'mismatch.json'
            if verdict.exists() or verdict.is_symlink():
                visit(guest.check_seal(q.load(verdict)))
            journal = directory / 'namespace-journal'
            if not journal.exists() and not journal.is_symlink():
                continue
            leases.enter_context(q.lock(q.private(journal)))
            runs = sorted(p for p in journal.iterdir() if p.name.startswith('run-'))
            e.need(len(runs) <= q.MAX_ATTEMPTS, 'ARTIFACT_CAS_JOURNAL_ROSTER')
            for index, run in enumerate(runs, 1):
                e.need(run.name == f'run-{index:06d}', 'ARTIFACT_CAS_JOURNAL_ROSTER')
                q.private(run)
                record = q.load(run/'intent.json')
                e.need(record['sequence'] == index and record['binding']['commit'] == intent['commit'] and
                       record['binding']['tree'] == intent['tree'], 'ARTIFACT_CAS_JOURNAL_BINDING')
                published = run/'execution.json'
                if published.exists() or published.is_symlink():
                    evidence = guest.check_seal(q.load(published)); receipt = evidence['receipt']
                    e.need(evidence['intent_sha256'] == e.digest(record) and
                           receipt['receipt_sha256'] == e.digest({k:v for k,v in receipt.items() if k != 'receipt_sha256'}) and
                           receipt['source'] == intent['commit'] and receipt['tree'] == intent['tree'] and
                           receipt['review_sha256'] == record['binding']['review'], 'ARTIFACT_CAS_JOURNAL_BINDING')
                    if 'artifact_tree' in receipt:
                        manifest = receipt['artifact_tree']
                        if manifest.get('schema') == CAS_SCHEMA:
                            e.need(bytes.fromhex(receipt['output']) == e.canonical(manifest), 'ARTIFACT_CAS_JOURNAL_BINDING')
                    visit(receipt)
    return marked


def collect(store, *, apply=False):
    """Conservative mark/sweep, dry-run by default. Recompute on every retry.

    All validation completes before deletion; each unlink is durable and
    affects only an unreferenced object. SIGKILL cannot leave a partially
    applied reference-count update or a stale deletion plan to replay.
    """
    store = q.private(Path(store))
    e.need(type(apply) is bool, 'ARTIFACT_CAS_GC_MODE')
    with ExitStack() as leases:
        leases.enter_context(q.lock(store))
        root = _cas(store)
        marked = _references(store, leases)
        candidates = []; pending = []; total = 0; count = 0
        for path in sorted(root.iterdir()):
            st = path.lstat()
            e.need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid(), 'ARTIFACT_CAS_UNSAFE_ROSTER')
            if re.fullmatch(r'\.pending-[a-z0-9_]{8}', path.name):
                e.need(st.st_size <= CAS_MAX_ARCHIVE and stat.S_IMODE(st.st_mode) in (0o600, 0o400), 'ARTIFACT_CAS_UNSAFE_STAGING')
                pending.append((path, st)); continue
            e.need(HEX.fullmatch(path.name) and stat.S_IMODE(st.st_mode) == 0o400 and st.st_size <= CAS_MAX_ARCHIVE,
                   'ARTIFACT_CAS_UNSAFE_ROSTER')
            count += 1; total += st.st_size
            e.need(count <= CAS_MAX_OBJECTS and total <= CAS_MAX_STORE, 'ARTIFACT_CAS_STORE_LIMIT')
            if path.name not in marked:
                _object(root, path.name, st.st_size)
                candidates.append((path, st))
        removed = candidates + pending
        # Reobserve all candidate identities before the first mutation.
        e.need(all(q.signature(path.lstat()) == q.signature(st) for path, st in removed), 'ARTIFACT_CAS_OBJECT_CHANGED')
        if apply:
            for path, st in removed:
                e.need(q.signature(path.lstat()) == q.signature(st), 'ARTIFACT_CAS_OBJECT_CHANGED')
                path.unlink(); q.sync_dir(root)
        return {'schema':'devtool.native-artifact-cas-gc.v1', 'applied':apply,
                'retained_objects':len(marked), 'unreferenced_objects':[p.name for p,_ in candidates],
                'abandoned_staging':[p.name for p,_ in pending], 'reclaimable_bytes':sum(st.st_size for _,st in removed)}


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Inspect or collect unreferenced private qualification CAS objects')
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--apply', action='store_true', help='Delete only verified unreferenced objects and abandoned staging')
    args = parser.parse_args()
    try:
        print(e.canonical(collect(args.store, apply=args.apply)).decode(), end='')
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(1, 'CAS collection refused: '+str(exc)+'\n')


if __name__ == '__main__':
    main()
