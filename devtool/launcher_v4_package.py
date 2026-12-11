"""Strict data-only Launcher v4 package; no extraction or executable bootstrap.

An expected archive digest is an independently supplied trust decision, never
obtained from the archive. Native plan commands remain inside the reviewed
native overlay contract; no package-defined launcher commands are interpreted.
"""
from __future__ import annotations

from .native_refusal import ClassifiedRefusal, typed_projection, fields, describe, verified_projection

from dataclasses import dataclass
import hashlib
from fnmatch import fnmatchcase
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import zipfile
from typing import Any

from .launcher_runtime_compat import require_version
from .launcher_validation_contract import DELETE_CONTRACT, validate_deletion_roster
from .launcher_validation_contract import verify_metadata_manifest, validation_execution_mode, MAX_NATIVE_CHANGES, MAX_NATIVE_FILE_BYTES, MAX_NATIVE_PAYLOAD_BYTES, MAX_NATIVE_RECOVERY_ARCHIVE_BYTES, MAX_TOTAL_HOOK_BYTES

VERSION = '4.5.0'
NATIVE_DELETE_CAPABILITY = 'devtool.launcher-delete.v1'
SCHEMA = 'devtool.launcher-data.v1'
PROJECT_SCHEMA = 'devtool.launcher-data.v2'
MERGE_SCHEMA = 'devtool.launcher-reviewed-merge.v1'
MERGE_BINDING_SCHEMA = 'devtool.reviewed-merge.v1'
MERGE_SUCCESSOR_SCHEMA = 'devtool.reviewed-merge-successor.v1'
MERGE_FIELDS = {'schema', 'repository', 'branch', 'base_branch', 'base_commit', 'base_tree',
                'upstream_commit', 'upstream_tree', 'merge_commit', 'merge_tree'}
PROFILE_SCHEMA = 'devtool.launcher-validation-profile.v1'
RECIPE_SCHEMA = 'devtool.launcher-validation-profile.v2'
FORWARD_SCHEMA = 'devtool.launcher-validation-profile.v3'
UNIT_MODULE = re.compile(r'(?:[A-Za-z_][A-Za-z0-9_]*/)+test[A-Za-z0-9_]*\.py\Z')
# Runtime-owned code, not an author-supplied Python command. Bind module import
# to its reviewed path and reject empty or entirely skipped test suites.
UNIT_BOOT = ("import importlib,pathlib,sys,unittest; p=pathlib.Path(sys.argv[1]); "
             "m=importlib.import_module('.'.join(p.with_suffix('').parts)); "
             "sys.exit(2) if pathlib.Path(m.__file__).resolve()!=p.resolve() else None; "
             "s=unittest.defaultTestLoader.loadTestsFromModule(m); "
             "r=unittest.TextTestRunner(verbosity=2).run(s); "
             "sys.exit(0 if r.wasSuccessful() and r.testsRun>len(r.skipped) else 1)")
# This is an audited provider, not a package-selected arbitrary workflow.
CI24_PROVIDER = 'devtool-ci24-v1'
DOTCLI_CI24_PROVIDER = 'dotcli-ci24-evidence-v2'
NATIVE_DOTCLI_PLACEMENT = 'devtool.dotcli-ci24-placement.v1'
HOSTED_PROVIDERS = {CI24_PROVIDER: 'mikeyphw/devtool', DOTCLI_CI24_PROVIDER: 'mikeyphw/dotcli'}
CI24_BLOBS = {
    '.github/workflows/devtool-full-repository-pytest.yml': '1144477afdfc3756ac3c24341cc4a49bff5b9fad',
    'tools/actions_full_pytest_ci.py': 'c66dbd309484e360f6d8825b8311c8ac27ca8119',
}
DEPENDENCIES = frozenset({'pytest','pexpect','cryptography','coverage','rich','textual'})
TEST_MODULE = re.compile(r'tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py\Z')
TEST_NODE = re.compile(r'tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py(?:::[A-Za-z_][A-Za-z0-9_]*){0,2}\Z')
INTERFACE = 'devtool.native-interface.v1'
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_MEMBER = 8 * 1024 * 1024
MAX_JSON = 1024 * 1024
MAX_MEMBERS = 2048
MAX_ENTRIES = 128
MAX_NATIVE_FILES = MAX_NATIVE_CHANGES
SHA = re.compile(r'[0-9a-f]{64}\Z')
GIT = re.compile(r'[0-9a-f]{40}\Z')
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z')
REPO = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z')
BRANCH = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.\-/]{0,119}\Z')


class PackageError(ClassifiedRefusal, ValueError):
    pass


def require(condition: bool, reason: str, *, code: str | None = None) -> None:
    if not condition:
        raise PackageError(reason, code=code)



class MissingValidationDependencies(PackageError):
    """Only reviewed dependency names, never arbitrary import failure text."""
    def __init__(self, names):
        names = tuple(sorted(set(names)))
        require(names and all(name in DEPENDENCIES for name in names),
                'invalid dependency refusal roster', code='PACKAGE_INVALID_DEPENDENCY_REFUSAL_ROSTER')
        self.names = names
        super().__init__('required local validation dependency missing: ' + ','.join(names), code='VALIDATION_DEPENDENCIES_MISSING')


# Reviewed, fixed messages and remedies. Never expose raw exception text, a
# traceback, a filename supplied by an archive, Git output, or environment data.
# The existing machine result schema remains additive and compatible with 4.4.0.
_REFUSALS = {
    'input SHA-256 or identity mismatch': ('PACKAGE_IDENTITY_MISMATCH', 'Verify the downloaded bytes against the independent SHA-256.'),
    'unsafe input or archive size': ('PACKAGE_INPUT_UNSAFE', 'Use a regular file of the reviewed size.'),
    'invalid or corrupt ZIP': ('PACKAGE_CORRUPT', 'Retrieve the exact qualified archive again.'),
    'authorized runtime commit/tree mismatch': ('RUNTIME_PIN_MISMATCH', 'Verify the exact runtime commit and tree; do not silently repin.'),
    'authorized native runtime changed': ('RUNTIME_PIN_MISMATCH', 'Verify the exact runtime commit and tree; do not silently repin.'),
    'original runtime provenance differs': ('RUNTIME_PROVENANCE_MISMATCH', 'Restore the reviewed runtime source objects.'),
    'native v4 interface unavailable; no fallback/repin': ('RUNTIME_INTERFACE_MISSING', 'Use a separately qualified compatible runtime.'),
    'runtime does not support lifecycle v1; no silent upgrade': ('RUNTIME_INTERFACE_MISSING', 'Use a separately qualified compatible runtime.'),
    'native declarative package interface unavailable; no fallback': ('RUNTIME_INTERFACE_MISSING', 'Use a separately qualified compatible runtime.'),
    'native forward recipe interface unavailable; no silent upgrade': ('RUNTIME_INTERFACE_MISSING', 'Use a separately qualified compatible runtime.'),
    'native recipe interface unavailable; no silent upgrade': ('RUNTIME_INTERFACE_MISSING', 'Use a separately qualified compatible runtime.'),
    'unsafe native state root': ('NATIVE_STATE_UNSAFE', 'Verify the private native state location and preserve its receipts.'),
    'native state root must be absolute': ('NATIVE_STATE_UNSAFE', 'Verify the private native state location and preserve its receipts.'),
    'primary repository differs': ('PRIMARY_REPOSITORY_MISMATCH', 'Select the exact primary repository for this package.'),
    'target not registered in primary repository': ('CANDIDATE_REGISTRATION_MISMATCH', 'Inspect registered worktrees; do not replace an existing checkout.'),
    'repository or branch mismatch': ('CANDIDATE_IDENTITY_MISMATCH', 'Inspect the candidate repository and branch; do not reset it.'),
    'candidate outside exact preimage/postimage; never reset or reapply': ('CANDIDATE_SOURCE_MISMATCH', 'Reconcile the retained candidate and native receipts; do not reset or reapply.'),
    'missing target requires explicit primary repository': ('PRIMARY_REQUIRED', 'Supply the reviewed primary repository for native preparation.'),
    'missing target requires safe explicit primary repository': ('PRIMARY_REQUIRED', 'Supply the reviewed primary repository and safe separate candidate path.'),
    'missing worktree requires preparation and apply approvals': ('PREPARATION_APPROVAL_REQUIRED', 'Explicit preparation and apply approvals are required.'),
    'native apply requires explicit approval': ('APPLY_APPROVAL_REQUIRED', 'Apply only with explicit owner approval.'),
    'native interruption requires explicit recovery approval': ('RECOVERY_APPROVAL_REQUIRED', 'Inspect the native recovery plan before authorizing recovery.'),
    'committed operation requires explicit native adoption approval': ('ADOPTION_APPROVAL_REQUIRED', 'Inspect the committed transaction before authorizing adoption.'),
    'ambiguous existing native sessions': ('SESSION_AMBIGUOUS', 'Reconcile the retained native sessions without replay.'),
    'base tree differs': ('SOURCE_TREE_MISMATCH', 'Verify the exact reviewed base commit and tree.'),
    'isolated Git postimage proof refused': ('POSTIMAGE_PROOF_REFUSED', 'Inspect Git object availability and the exact preimage; no reset is authorized.'),
    'reviewed postimage tree differs; no mutation performed': ('POSTIMAGE_TREE_MISMATCH', 'Requalify the exact payload and preimage.'),
    'required local validation Python unavailable': ('VALIDATION_PYTHON_UNAVAILABLE', 'Verify an executable python3 in the selected host environment.'),
    'required local validation Python probe failed': ('VALIDATION_PYTHON_PROBE_FAILED', 'Verify Python 3.11+ and its installed local validation environment.'),
    'required local validation Python dependency import failed': ('VALIDATION_DEPENDENCY_IMPORT_FAILED', 'Repair the reviewed local Python dependencies and diagnose again.'),
    'declared test module missing from reviewed postimage': ('VALIDATION_ROSTER_MISSING', 'Restore or requalify the exact required test roster.'),
    'declared unittest module missing from reviewed postimage': ('VALIDATION_ROSTER_MISSING', 'Restore or requalify the exact required test roster.'),
    'reviewed hosted provider source differs; no deferral allowed': ('HOSTED_PROVIDER_DRIFT', 'Review the pinned CI24 producer before deferring tests.'),
    'CI24 provider not verified; no delivery or deferral': ('CI24_PROVIDER_UNVERIFIED', 'Verify the repository-specific CI24 provider before delivery.'),
    'CI24 provider changes require separate review': ('CI24_PROVIDER_DRIFT', 'Review CI24 producer changes independently.'),
    'hosted deferral requires explicit CI24 observation': ('CI24_OBSERVATION_REQUIRED', 'Select applicable CI24 observation with approved delivery.'),
    'native result binding mismatch': ('NATIVE_RESULT_UNVERIFIED', 'Inspect retained native receipts before retrying.'),
    'native machine result unavailable': ('NATIVE_RESULT_UNVERIFIED', 'Inspect retained native receipts before retrying.'),
    'duplicate native JSON key': ('NATIVE_RESULT_UNVERIFIED', 'Inspect retained native receipts before retrying.'),
    'nonfinite native JSON': ('NATIVE_RESULT_UNVERIFIED', 'Inspect retained native receipts before retrying.'),
}
_PREPARATION_CODES = frozenset({
    'CANDIDATE_REPOSITORY_MISMATCH', 'CANDIDATE_NOT_SEPARATE_FEATURE_WORKTREE',
    'CANDIDATE_PATH_ALIAS', 'CANDIDATE_BRANCH_OCCUPIED', 'UNREGISTERED_CANDIDATE_PATH',
    'CANDIDATE_PINNED_TREE_MISMATCH', 'UNREGISTERED_CANDIDATE_BRANCH_ADVANCED',
    'CANDIDATE_PREPARATION_RACE', 'CANDIDATE_PARENT_DIRECTORY_MISSING',
    'CANDIDATE_RESULT_UNVERIFIED', 'ORIGIN_FETCH_PUSH_IDENTITY_MISMATCH',
    'DETACHED_TARGET_BRANCH_REFUSED stage=git-branch',
    'DIRTY_WORKTREE_REFUSED; no reset performed',
    'HIDDEN_INDEX_FLAGS_REFUSED; no index changes performed',
})
_PREALLOCATION_CODES = frozenset({
    'PREALLOCATION_ARTIFACT_HISTORY_EXISTS', 'PREALLOCATION_BINDING_INVALID',
    'PREALLOCATION_DUPLICATE_JSON', 'PREALLOCATION_EVIDENCE_UNREADABLE',
    'PREALLOCATION_FILE_CHANGED', 'PREALLOCATION_FILE_UNSAFE', 'PREALLOCATION_HISTORY_LIMIT',
    'PREALLOCATION_HISTORY_UNSAFE', 'PREALLOCATION_INVALID_JSON', 'PREALLOCATION_NONFINITE_JSON',
    'PREALLOCATION_ORIGINAL_SCAFFOLD_UNPROVEN', 'PREALLOCATION_PREIMAGE_MISMATCH',
    'PREALLOCATION_RECEIPT_BINDING_MISMATCH', 'PREALLOCATION_RECEIPT_BYTES_MISMATCH',
    'PREALLOCATION_RECEIPT_EFFECT_UNPROVEN', 'PREALLOCATION_RECEIPT_IDENTITY_MISMATCH',
    'PREALLOCATION_RECEIPT_ROSTER_INVALID', 'PREALLOCATION_RESERVATION_OR_VALIDATION_ACTIVE',
    'PREALLOCATION_RUN_BINDING_MISMATCH', 'PREALLOCATION_SCAFFOLD_BINDING_MISMATCH',
    'PREALLOCATION_SCAFFOLD_INVENTORY_INVALID', 'PREALLOCATION_SCAFFOLD_INVENTORY_LIMIT',
    'PREALLOCATION_SCAFFOLD_STORE_UNSAFE', 'PREALLOCATION_TRANSACTION_HISTORY_EXISTS',
    'PREALLOCATION_UNEXPECTED_ATTACHMENTS', 'PREALLOCATION_UNEXPECTED_RELATIONS',
})
# Fixed source function names, not a serialized traceback. The deepest reviewed
# boundary wins; generic helpers such as require() cannot obscure that stage.
_REFUSAL_STAGES = {
    ('launcher_v4_package', 'pinned_read'): 'package-integrity',
    ('launcher_v4_package', 'load_bytes'): 'package-validation',
    ('launcher_v4', '_authorize'): 'authorization',
    ('launcher_v4', '_native_env'): 'state-binding',
    ('launcher_v4', '_read_result'): 'native-readback',
    ('native_runtime_preflight', 'attest_runtime'): 'runtime-attestation',
    ('native_source_identity', 'runtime_inventory'): 'runtime-inventory',
    ('native_repository', 'candidate_worktree'): 'candidate-preparation',
    ('native_repository', 'observe_candidate'): 'candidate-preparation',
    ('native_repository', 'identity'): 'repository-identity',
    ('launcher_v4_lifecycle', 'operate'): 'lifecycle-preflight',
    ('launcher_v4_native', 'prove_post_tree'): 'postimage-proof',
    ('launcher_v4_native', 'prove_history'): 'history-proof',
    ('launcher_v4_native', 'verify_profile_source'): 'validation-preflight',
    ('launcher_v4_native', 'verify_validation_dependencies'): 'validation-preflight',
    ('host_capabilities', 'probe_validation_python'): 'validation-preflight',
    ('launcher_v4_native', 'session_for'): 'session-binding',
    ('launcher_v4_recovery', 'recover_package'): 'recovery',
    ('launcher_v4_native', '_watch'): 'hosted-observation',
    ('launcher_v4_native', '_ci24'): 'ci24-observation',
    ('launcher_contract_v3', 'runtime_probe'): 'runtime-probe',
    ('launcher_contract_v3', 'apply_package'): 'native-apply',
    ('launcher_contract_v3', 'push_pr'): 'remote-delivery',
    ('launcher_contract_v3', 'required_ci_preflight'): 'required-ci-preflight',
    ('launcher_v4_install', 'install'): 'installation',
}


def refusal_details(exc: Exception, default_stage: str) -> dict:
    """Bounded classification; unknown exceptions never become public text."""
    # The legacy subprocess adapter verifies its invocation-bound receipt
    # before attaching the projection; never parse child output or exception text.
    # The shared zipapp need not contain the legacy runtime module.
    import sys
    legacy = sys.modules.get(__package__ + '.launcher_contract_v3')
    native_child_type = getattr(legacy, 'NativeCommandRefused', ())
    if isinstance(exc, native_child_type):
        child = verified_projection(exc.child_diagnostic)
        if child is not None:
            causes = list(child['causes'])
            if child['code'] != 'NATIVE_CHILD_FAILED' and 'NATIVE_CHILD_FAILED' not in causes and len(causes) < 4:
                causes.append('NATIVE_CHILD_FAILED')
            return fields(child['code'], causes=causes)
    diagnostic = typed_projection(exc)
    if diagnostic is not None:
        extra = {'missing_dependencies': list(exc.names)} if isinstance(exc, MissingValidationDependencies) else {}
        return {**fields(diagnostic['code'], causes=diagnostic['causes']), **extra}
    if isinstance(exc, KeyboardInterrupt):
        return fields('NATIVE_EXECUTION_INTERRUPTED')
    # Historical exception producers retain the existing bounded aliases.
    # New source must use a typed origin, not this compatibility fallback.
    stage = default_stage
    tb = exc.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        module = frame.f_globals.get('__name__', '')
        if isinstance(module, str) and module.startswith('devtool.'):
            stage = _REFUSAL_STAGES.get((module.removeprefix('devtool.'), frame.f_code.co_name), stage)
        tb = tb.tb_next
    code, remedy = 'UNCLASSIFIED_REFUSAL', 'Inspect the exact native stage and retained receipts; do not retry blindly.'
    extra = {}
    if isinstance(exc, MissingValidationDependencies):
        code, remedy = 'VALIDATION_DEPENDENCIES_MISSING', 'Install the listed reviewed dependencies in the selected Python environment, then diagnose again.'
        extra['missing_dependencies'] = list(exc.names)
        stage = 'validation-preflight'
    elif isinstance(exc, (ValueError, RuntimeError)) and len(exc.args) == 1 and type(exc.args[0]) is str:
        msg = exc.args[0]
        if msg in _REFUSALS:
            code, remedy = _REFUSALS[msg]
        elif msg in _PREPARATION_CODES:
            code = msg.split()[0].rstrip(';')
            remedy = 'Inspect the native worktree preparation plan; preserve existing branches and checkout evidence.'
        elif msg in _PREALLOCATION_CODES:
            code, remedy = msg, 'Preserve the original RUN and receipts; reconcile through native recovery.'
            stage = 'recovery'
        elif msg == 'NATIVE_M2_REFUSED worktree dirty or contains untracked files':
            code, remedy = 'WORKTREE_DIRTY', 'Inspect the worktree changes; do not reset or remove them.'
        elif msg.startswith('NATIVE_M2_REFUSED ') and any(msg == 'NATIVE_M2_REFUSED '+label+' is missing or is a symlink' for label in ('runtime','native runtime','target','primary','repository','candidate','candidate source','runtime source')):
            code, remedy = 'WORKTREE_MISSING_OR_UNSAFE', 'Verify the exact selected worktree location and its ancestry.'
        elif msg.startswith(('Untracked runtime package entry: ', 'Nonregular runtime package entry: ', 'Runtime working bytes differ from committed blob: ')):
            code, remedy = 'RUNTIME_INVENTORY_MISMATCH', 'Verify committed runtime inventory without removing unknown files.'
            stage = 'runtime-inventory'
        elif msg.startswith('NATIVE_M2_REFUSED Git identity command refused: ') or msg == 'NATIVE_M2_REFUSED Git identity check failed':
            code, remedy = 'GIT_IDENTITY_REFUSED', 'Verify Git availability, worktree registration and required source objects.'
        elif msg == 'NATIVE_M2_REFUSED trusted Git executable unavailable in Python prefix or system directories':
            code, remedy = 'GIT_UNAVAILABLE', 'Install Git in the reviewed Python prefix or system environment.'
    result = {'refusal_code': code, 'refusal_stage': stage, 'remediation': remedy, **extra}
    if code == 'UNCLASSIFIED_REFUSAL':
        if isinstance(exc, TimeoutError):
            result['diagnostic'] = describe('NATIVE_EXECUTION_TIMED_OUT')
        elif isinstance(exc, OSError):
            result['diagnostic'] = describe('NATIVE_OS_OPERATION_FAILED')
        else:
            result['diagnostic'] = describe(code)
    return result


def refusal_line(details: dict) -> str:
    """Human-readable projection of internally classified refusal only."""
    deps = details.get('missing_dependencies', [])
    suffix = ' Missing: ' + ', '.join(deps) + '.' if deps else ''
    return (f"Launcher refused [{details['refusal_stage']}/{details['refusal_code']}]: "
            + details['remediation'] + suffix)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def token(value: Any, pattern: re.Pattern, label: str) -> str:
    require(isinstance(value, str) and pattern.fullmatch(value) is not None, 'invalid '+label, code='PACKAGE_INVALID_TYPED_PACKAGE_TOKEN')
    return value


def require_forward_runtime(source: str) -> None:
    """Check the independently attested runtime protocol, without importing it."""
    markers=re.findall(r"^VERSION = '([0-9]+\.[0-9]+\.[0-9]+)'$",source,re.M)
    require(len(markers)==1,'native Launcher protocol version unavailable', code='PACKAGE_NATIVE_LAUNCHER_PROTOCOL_VERSION_UNAVAILABLE')
    require_version(markers[0],{'major':4,'minimum':'4.4.0'})


def require_deletion_runtime(source: str) -> None:
    require(re.findall(r"^NATIVE_DELETE_CAPABILITY = '([^']+)'$", source, re.M) == [DELETE_CONTRACT],
            'native deletion capability unavailable; no fallback', code='PACKAGE_NATIVE_DELETION_CAPABILITY_UNAVAILABLE_NO_FALLBACK')


def require_dotcli_placement_runtime(source: str) -> None:
    """Refuse an older runtime even if its general v4 protocol is compatible."""
    require(re.findall(r"^NATIVE_DOTCLI_PLACEMENT = '([^']+)'$", source, re.M) == [NATIVE_DOTCLI_PLACEMENT],
            'native DotCLI placement capability unavailable', code='CI24_PROVIDER_UNVERIFIED')


def require_inventory_runtime(source: str, count: int, payload_bytes: int = 0) -> None:
    """Older attested runtimes may still consume their original capacity."""
    if count <= 48 and payload_bytes <= 6 * 1024 * 1024:
        return
    markers = re.findall(r"^VERSION = '([0-9]+\.[0-9]+\.[0-9]+)'$", source, re.M)
    require(len(markers) == 1, 'native inventory capability unavailable', code='PACKAGE_NATIVE_INVENTORY_CAPABILITY_UNAVAILABLE')
    require_version(markers[0], {'major': 4, 'minimum': '4.4.3' if payload_bytes > 6 * 1024 * 1024 else '4.4.2'})


def label(value: Any, maximum: int) -> str:
    require(isinstance(value, str) and 0 < len(value) <= maximum and value.strip() == value
            and all(c.isprintable() for c in value), 'invalid display text', code='PACKAGE_INVALID_DISPLAY_TEXT')
    return value


def obj(value: Any, keys: set[str], context: str) -> dict:
    require(isinstance(value, dict) and set(value) == keys, 'invalid '+context+' fields', code='PACKAGE_INVALID_PACKAGE_OBJECT_FIELDS')
    return value


def safe_name(value: Any) -> str:
    require(isinstance(value, str) and 0 < len(value) <= 300 and value.isascii()
            and '\\' not in value and all(32 < ord(c) < 127 for c in value)
            and not value.startswith('/') and PurePosixPath(value).as_posix() == value
            and not any(c.casefold() in ('', '.', '..', '.git') for c in value.split('/')),
            'unsafe archive path', code='PACKAGE_UNSAFE_ARCHIVE_PATH')
    return value


def strict_json(raw: bytes) -> dict:
    require(len(raw) <= MAX_JSON, 'JSON size limit', code='PACKAGE_JSON_SIZE_LIMIT')
    def pairs(items):
        out = {}
        for k, v in items:
            require(k not in out, 'duplicate JSON key', code='PACKAGE_DUPLICATE_JSON_KEY')
            out[k] = v
        return out
    def nonfinite(_):
        raise PackageError('nonfinite JSON', code='PACKAGE_NONFINITE_JSON')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=nonfinite)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise PackageError('malformed JSON', code='PACKAGE_MALFORMED_JSON') from exc
    require(isinstance(value, dict), 'JSON object required', code='PACKAGE_JSON_OBJECT_REQUIRED')
    return value


def canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)+'\n').encode()


def pinned_read(path: Path, expected: str, *, limit: int = MAX_ARCHIVE) -> bytes:
    token(expected, SHA, 'independent SHA-256')
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        first = os.fstat(stream.fileno())
        require(stat.S_ISREG(first.st_mode) and 0 < first.st_size <= limit, 'unsafe input or archive size', code='PACKAGE_INPUT_UNSAFE')
        raw = stream.read(first.st_size+1)
        last = os.fstat(stream.fileno())
    require(len(raw) == first.st_size and (first.st_dev, first.st_ino, first.st_size, first.st_mtime_ns, first.st_ctime_ns)
            == (last.st_dev, last.st_ino, last.st_size, last.st_mtime_ns, last.st_ctime_ns)
            and sha(raw) == expected, 'input SHA-256 or identity mismatch', code='PACKAGE_IDENTITY_MISMATCH')
    return raw


def zip_members(raw: bytes) -> dict[str, bytes]:
    require(22 < len(raw) <= MAX_ARCHIVE and raw.startswith(b'PK\x03\x04') and raw[-22:-18]==b'PK\x05\x06', 'invalid ZIP framing', code='PACKAGE_INVALID_ZIP_FRAMING')
    disk,central_disk,local_count,count,central_size,central_offset,comment=struct.unpack('<4H2IH',raw[-18:])
    require(disk==central_disk==comment==0 and local_count==count and 0<count<=MAX_MEMBERS
            and central_offset+central_size==len(raw)-22, 'noncanonical ZIP directory', code='PACKAGE_NONCANONICAL_ZIP_DIRECTORY')
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            require(not archive.comment, 'archive comment refused', code='PACKAGE_ARCHIVE_COMMENT_REFUSED')
            infos = archive.infolist()
            require(len(infos)==count and archive.start_dir==central_offset, 'archive member or directory limit', code='PACKAGE_ARCHIVE_MEMBER_OR_DIRECTORY_LIMIT')
            total = 0
            names = set()
            for info in infos:
                name = safe_name(info.orig_filename)
                require(name == info.filename and name.casefold() not in names, 'duplicate archive member', code='PACKAGE_DUPLICATE_ARCHIVE_MEMBER')
                names.add(name.casefold())
                mode = info.external_attr >> 16
                require(not info.is_dir() and stat.S_IFMT(mode) == stat.S_IFREG
                        and not (mode & 0o7111) and info.flag_bits in (0,0x800)
                        and info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED), 'unsafe archive entry', code='PACKAGE_UNSAFE_ARCHIVE_ENTRY')
                require(0 <= info.file_size <= MAX_MEMBER, 'archive member size limit', code='PACKAGE_ARCHIVE_MEMBER_SIZE_LIMIT')
                total += info.file_size
                require(total <= MAX_ARCHIVE, 'archive expansion limit', code='PACKAGE_ARCHIVE_EXPANSION_LIMIT')
            offset=0
            for info in sorted(infos,key=lambda i:i.header_offset):
                require(info.header_offset==offset and raw[offset:offset+4]==b'PK\x03\x04' and offset+30<=central_offset,'overlapping or undeclared local ZIP entries', code='PACKAGE_OVERLAPPING_OR_UNDECLARED_LOCAL_ZIP_ENTRIES')
                header=struct.unpack('<4s5H3I2H',raw[offset:offset+30])
                require(header[2]==info.flag_bits and header[3]==info.compress_type
                        and header[6]==info.CRC and header[7]==info.compress_size and header[8]==info.file_size,'local ZIP header differs', code='PACKAGE_LOCAL_ZIP_HEADER_DIFFERS')
                offset+=30+header[9]+header[10]+info.compress_size
                require(offset<=central_offset,'local ZIP entry exceeds directory', code='PACKAGE_LOCAL_ZIP_ENTRY_EXCEEDS_DIRECTORY')
            require(offset==central_offset,'undeclared ZIP bytes', code='PACKAGE_UNDECLARED_ZIP_BYTES')
            require(not any('/'.join(n.split('/')[:i]) in names for n in names for i in range(1,len(n.split('/')))), 'archive file/directory collision', code='PACKAGE_ARCHIVE_FILE_DIRECTORY_COLLISION')
            out = {}
            for info in infos:
                with archive.open(info) as source:
                    data = source.read(info.file_size+1)
                require(len(data) == info.file_size, 'archive member size mismatch', code='PACKAGE_ARCHIVE_MEMBER_SIZE_MISMATCH')
                out[info.filename] = data
            return out
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError, EOFError) as exc:
        raise PackageError('invalid or corrupt ZIP', code='PACKAGE_CORRUPT') from exc


def archive_bytes(members: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for path, data in sorted(members.items()):
            info = zipfile.ZipInfo(safe_name(path), (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            z.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return stream.getvalue()


def _branch(value):
    token(value, BRANCH, 'branch')
    require(not any(x in value for x in ('..', '//', '@{')) and all(x and not x.startswith('.') and not x.endswith(('.', '.lock')) for x in value.split('/')), 'unsafe branch', code='PACKAGE_UNSAFE_BRANCH')
    return value


def native_manifest(m: dict, payload: dict[str, bytes], repository: str) -> None:
    fields = {'schema','name','source','devtool','plan','inventory','delivery','limitations','artifact_metadata'}
    if isinstance(m, dict) and 'deletion_contract' in m:
        fields.add('deletion_contract')
    obj(m, fields, 'native manifest')
    require(m['schema'] == 'devtool.launcher-contract.v3', 'unsupported native manifest', code='PACKAGE_UNSUPPORTED_NATIVE_MANIFEST')
    token(m['name'], ID, 'native name')
    source = obj(m['source'], {'repository','branch','source_sha','source_tree'}, 'source')
    require(source['repository'] == repository, 'native repository mismatch', code='PACKAGE_NATIVE_REPOSITORY_MISMATCH')
    _branch(source['branch'])
    for k in ('source_sha','source_tree'):
        token(source[k], GIT, k)
    dev = obj(m['devtool'], {'repository','source_sha','source_tree','schema_blob','module_blob','runtime_compatibility','bootstrap_profile'}, 'native runtime provenance')
    require(dev['repository'] == 'Mikeyphw/devtool' and dev['bootstrap_profile'] == 'native-terminal-v1', 'native runtime profile mismatch', code='PACKAGE_NATIVE_RUNTIME_PROFILE_MISMATCH')
    for k in ('source_sha','source_tree','schema_blob','module_blob'):
        token(dev[k], GIT, k)
    requirement = obj(dev['runtime_compatibility'], {'major','minimum'}, 'native ABI')
    require(requirement['major'] == 3, 'unsupported native ABI', code='PACKAGE_UNSUPPORTED_NATIVE_ABI')
    require_version(requirement['minimum'], requirement)
    delivery = obj(m['delivery'], {'base','commit_message','pr_title','pr_body'}, 'delivery')
    require(_branch(delivery['base']) != source['branch'], 'base branch apply refused', code='PACKAGE_BASE_BRANCH_APPLY_REFUSED')
    label(delivery['commit_message'], 240); label(delivery['pr_title'], 160)
    require(isinstance(delivery['pr_body'], str) and len(delivery['pr_body']) <= 8000
            and all(c in '\n\t' or c.isprintable() for c in delivery['pr_body']), 'invalid PR body', code='PACKAGE_INVALID_PR_BODY')
    limitations = obj(m['limitations'], {'release_qualified','device_qualified','auto_merge_permitted','local_gradle_permitted'}, 'limitations')
    require(all(v is False for v in limitations.values()), 'package cannot confer authority', code='PACKAGE_CANNOT_CONFER_AUTHORITY')
    plan = m['plan']
    require(isinstance(plan, dict) and type(plan.get('schema_version')) is int and validation_execution_mode(plan) == 'full'
            and plan.get('validation', {}).get('required') is True
            and plan['validation'].get('rollback_on_failure') is True, 'new data packages require full rollback-safe native validation', code='PACKAGE_NEW_DATA_PACKAGES_REQUIRE_FULL_ROLLBACK_SAFE_NATIVE_VALIDATION')
    verify_metadata_manifest(plan, m['artifact_metadata'])
    require(isinstance(m['inventory'], list) and 0 < len(m['inventory']) <= MAX_NATIVE_FILES, 'native file count limit', code='PACKAGE_NATIVE_FILE_COUNT_LIMIT')
    expected, changes, seen = {}, [], set()
    for item in m['inventory']:
        fields = {'path','action','source_blob_sha','payload_sha256'}
        deleting = isinstance(item, dict) and item.get('action') == 'delete'
        if deleting:
            fields.update(('source_mode', 'source_sha256'))
        obj(item, fields, 'native inventory item')
        name = safe_name(item['path'])
        require(name not in ('manifest.json','__main__.py') and len(name) <= 220 and name not in seen, 'invalid native path', code='PACKAGE_INVALID_NATIVE_PATH')
        seen.add(name)
        require(item['action'] in ('add','modify','delete'), 'unsupported native action', code='PACKAGE_UNSUPPORTED_NATIVE_ACTION')
        if item['action'] in ('modify','delete'): token(item['source_blob_sha'], GIT, 'preimage')
        else: require(item['source_blob_sha'] == '', 'add preimage refused', code='PACKAGE_ADD_PREIMAGE_REFUSED')
        if deleting:
            require(item['source_mode'] in ('100644','100755') and item['payload_sha256'] == '', 'invalid deletion preimage or payload', code='PACKAGE_INVALID_DELETION_PREIMAGE_OR_PAYLOAD')
            token(item['source_sha256'], SHA, 'deletion source digest')
        else:
            expected[name] = token(item['payload_sha256'], SHA, 'payload hash')
        changes.append({'path':name,'action':item['action']})
    deletes = any(x['action']=='delete' for x in changes)
    require((m.get('deletion_contract') == DELETE_CONTRACT if deletes else 'deletion_contract' not in m), 'invalid deletion capability contract', code='PACKAGE_INVALID_DELETION_CAPABILITY_CONTRACT')
    validate_deletion_roster(changes)
    require(plan['changes'] == changes, 'native plan/inventory mismatch', code='PACKAGE_NATIVE_PLAN_INVENTORY_MISMATCH')
    require(all(name in payload for name in expected), 'native payload inventory/size mismatch', code='PACKAGE_NATIVE_PAYLOAD_INVENTORY_SIZE_MISMATCH')
    require(sum(len(payload[name]) for name in expected) <= MAX_NATIVE_PAYLOAD_BYTES, 'native payload inventory/size mismatch', code='PACKAGE_NATIVE_PAYLOAD_INVENTORY_SIZE_MISMATCH')
    for item in m['artifact_metadata']:
        name = safe_name(item['path'])
        require(name not in seen and name not in expected and name in payload and len(payload[name]) == item['size'], 'native hook inventory mismatch', code='PACKAGE_NATIVE_HOOK_INVENTORY_MISMATCH')
        expected[name] = item['sha256']
    require(set(payload) == set(expected) and sum(map(len,payload.values())) <= MAX_NATIVE_PAYLOAD_BYTES + MAX_TOTAL_HOOK_BYTES, 'native payload inventory/size mismatch', code='PACKAGE_NATIVE_PAYLOAD_INVENTORY_SIZE_MISMATCH')
    for name, digest in expected.items():
        require(len(payload[name]) <= MAX_NATIVE_FILE_BYTES and sha(payload[name]) == digest, 'native payload digest mismatch', code='PACKAGE_NATIVE_PAYLOAD_DIGEST_MISMATCH')

# Reviewed native validation rosters, reconstructed from the retained original
# project packages. These are fixed runtime authority, not package code.
_RECIPES = {'iceravenx-b05-v1': ('mikeyphw/iceravenx',
                      [{'command': ['python3', '-B', 'tools/qa.py', 'fast', '--require-policy'],
                        'id': 'bootstrap-contract',
                        'required': True,
                        'runner': 'command'},
                       {'command': ['python3', '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'],
                        'id': 'foundation-fast',
                        'required': True,
                        'runner': 'command'}]),
 'hooklab-uxm01a-hf02-v1': ('mikeyphw/mikeyshooklab',
                            [{'command': ['python3',
                                          '-B',
                                          '-m',
                                          'unittest',
                                          'discover',
                                          '-s',
                                          'scripts/qa',
                                          '-p',
                                          'test_uxm_reference_raster.py'],
                              'id': 'reference-raster-regressions',
                              'required': True,
                              'runner': 'python'},
                             {'command': ['python3',
                                          '-B',
                                          '-m',
                                          'unittest',
                                          'discover',
                                          '-s',
                                          'scripts/qa',
                                          '-p',
                                          'test_uxm*.py'],
                              'id': 'uxm-regressions',
                              'required': True,
                              'runner': 'python'},
                             {'command': ['python3', '-B', 'scripts/check_contract.py'],
                              'id': 'project-contract',
                              'required': True,
                              'runner': 'python'}]),
 'autonexus-an-f1d-v1': ('mikeyphw/autonexus',
                         [{'command': ['python3', '-B', 'tools/verify_bootstrap.py', '--repo', '.'],
                           'id': 'autonexus-bootstrap',
                           'required': True,
                           'runner': 'python'},
                          {'command': ['python3',
                                       '-B',
                                       '-m',
                                       'unittest',
                                       'discover',
                                       '-s',
                                       'tools',
                                       '-p',
                                       'test_*.py',
                                       '-v'],
                           'id': 'autonexus-an-f1d-regression',
                           'required': True,
                           'runner': 'python'}]),
 'obtainx-final-hf02-v1': ('mikeyphw/obtainx',
                           [{'command': ['python3',
                                         '-B',
                                         '-m',
                                         'unittest',
                                         'discover',
                                         '-s',
                                         'scripts/ci',
                                         '-p',
                                         'test_final_acceptance_session.py',
                                         '-v'],
                             'id': 'acceptance-session',
                             'required': True,
                             'runner': 'python'},
                            {'command': ['python3',
                                         '-B',
                                         '-m',
                                         'unittest',
                                         'discover',
                                         '-s',
                                         'scripts/ci',
                                         '-p',
                                         'test_final_acceptance_campaign.py',
                                         '-v'],
                             'id': 'acceptance-campaign',
                             'required': True,
                             'runner': 'python'},
                            {'command': ['python3',
                                         '-B',
                                         '-m',
                                         'unittest',
                                         'discover',
                                         '-s',
                                         'scripts/ci',
                                         '-p',
                                         'test_r12_release_contract.py',
                                         '-v'],
                             'id': 'release-contract',
                             'required': True,
                             'runner': 'python'}]),
 'instadmx-m09-v1': ('mikeyphw/instadmx',
                     [{'command': ['python3',
                                   '-B',
                                   '-m',
                                   'unittest',
                                   'discover',
                                   '-s',
                                   'tests',
                                   '-p',
                                   'test_*release*.py',
                                   '-v'],
                       'id': 'instadmx-m09-release-regression',
                       'required': True,
                       'runner': 'python'},
                      {'command': ['python3',
                                   '-B',
                                   '-m',
                                   'unittest',
                                   'discover',
                                   '-s',
                                   'tests',
                                   '-p',
                                   'test_instadmx.py',
                                   '-v'],
                       'id': 'instadmx-m09-fork-regression',
                       'required': True,
                       'runner': 'python'}])}


def recipe_tests(value: dict, repository: str) -> list[dict]:
    obj(value, {'schema','recipe','dependencies','local_pytest','hosted_pytest','hosted_provider'}, 'validation recipe')
    require(value['schema']==RECIPE_SCHEMA and isinstance(value['recipe'],str)
            and value['recipe'] in _RECIPES, 'unsupported validation recipe', code='PACKAGE_UNSUPPORTED_VALIDATION_RECIPE')
    owner, tests = _RECIPES[value['recipe']]
    require(repository.casefold()==owner, 'recipe repository differs', code='PACKAGE_RECIPE_REPOSITORY_DIFFERS')
    require(value['dependencies']==[] and value['local_pytest']==[]
            and value['hosted_pytest']==[] and value['hosted_provider']=='none',
            'recipe cannot change validation roster or defer checks', code='PACKAGE_RECIPE_CANNOT_CHANGE_VALIDATION_ROSTER_OR_DEFER_CHECKS')
    # Return independent containers to prevent callers mutating trusted rosters.
    return json.loads(canonical(tests))


def recipe_requirements(value: dict, repository: str) -> tuple[list[str],list[tuple[str,str]]]:
    scripts=[]; discovery=[]
    for test in recipe_tests(value,repository):
        argv=test['command']
        if argv[2:5]==['-m','unittest','discover']:
            start=argv[argv.index('-s')+1] if '-s' in argv else '.'
            pattern=argv[argv.index('-p')+1] if '-p' in argv else 'test*.py'
            discovery.append((start,pattern))
        else:
            scripts.append(argv[2])
    return scripts,discovery


def recipe_covered(path: str, discovery: list[tuple[str,str]]) -> bool:
    name=PurePosixPath(path)
    return any(name.is_relative_to(root) and fnmatchcase(name.name,pattern)
               for root,pattern in discovery)


def forward_tests(value: dict, repository: str, changes: list[dict]) -> list[dict]:
    """Add typed future unittest modules without changing any retained recipe.

    A selected baseline remains mandatory in its entirety. New modules are
    whole-module tests, not arbitrary commands, partial selectors or skip flags.
    Unknown runner families need a reviewed native adapter before authoring.
    """
    obj(value, {'schema','recipe','local_unittest','dependencies','local_pytest',
                'hosted_pytest','hosted_provider'}, 'forward validation profile')
    require(value['schema']==FORWARD_SCHEMA and value['local_pytest']==[]
            and value['hosted_pytest']==[] and value['hosted_provider']=='none',
            'forward unittest profile cannot defer or substitute checks', code='PACKAGE_FORWARD_UNITTEST_PROFILE_CANNOT_DEFER_OR_SUBSTITUTE_CHECKS')
    deps=value['dependencies']; modules=value['local_unittest']; recipe=value['recipe']
    require(isinstance(deps,list) and len(deps)<=len(DEPENDENCIES)
            and all(isinstance(x,str) and x in DEPENDENCIES for x in deps)
            and len(set(deps))==len(deps), 'invalid forward dependencies', code='PACKAGE_INVALID_FORWARD_DEPENDENCIES')
    require(isinstance(modules,list) and len(modules)<=128
            and all(isinstance(x,str) and len(x)<=220 and UNIT_MODULE.fullmatch(x) for x in modules)
            and len(set(modules))==len(modules), 'invalid forward unittest modules', code='PACKAGE_INVALID_FORWARD_UNITTEST_MODULES')
    require(recipe is None or isinstance(recipe,str), 'invalid baseline recipe', code='PACKAGE_INVALID_BASELINE_RECIPE')
    tests=[]; discovery=[]
    if recipe is not None:
        baseline={'schema':RECIPE_SCHEMA,'recipe':recipe,'dependencies':[],
                  'local_pytest':[],'hosted_pytest':[],'hosted_provider':'none'}
        tests=recipe_tests(baseline,repository)
        _,discovery=recipe_requirements(baseline,repository)
    require(bool(tests or modules),'forward profile has no executable checks', code='PACKAGE_FORWARD_PROFILE_HAS_NO_EXECUTABLE_CHECKS')
    changed_tests={x['path'] for x in changes if x['action']!='delete' and PurePosixPath(x['path']).name.startswith('test')
                   and x['path'].endswith('.py')}
    require(all(path in modules or recipe_covered(path,discovery) for path in changed_tests),
            'changed test module missing forward coverage', code='PACKAGE_CHANGED_TEST_MODULE_MISSING_FORWARD_COVERAGE')
    for i,path in enumerate(modules,1):
        tests.append({'id':f'forward-unittest-{i}','runner':'python','required':True,
                      'command':['python3','-B','-c',UNIT_BOOT,path]})
    return tests


def validation_profile(value: dict, repository: str, changes: list[dict]) -> dict:
    """Compile a bounded declarative profile into the existing native plan.

    There are no raw command strings, environment variables, skip flags, hooks
    or optional test results in this profile. Hosted deferral is available only
    for a reviewed complete-collection provider; the runtime checks the pins.
    """
    if isinstance(value,dict) and value.get('schema')==FORWARD_SCHEMA:
        tests=forward_tests(value,repository,changes)
        return {'schema_version':1,'changes':changes,'delivery_validation_mode':'full',
                'validation':{'required':True,'mode':'required','rollback_on_failure':True,
                              'restore':False,'build':False,'test':False,'tests':tests}}
    if isinstance(value,dict) and value.get('schema')==RECIPE_SCHEMA:
        tests=recipe_tests(value,repository)
        _,discovery=recipe_requirements(value,repository)
        changed_tests={x['path'] for x in changes
                       if x['action']!='delete' and PurePosixPath(x['path']).name.startswith('test_') and x['path'].endswith('.py')}
        require(all(recipe_covered(path,discovery) for path in changed_tests),
                'changed test module missing recipe coverage', code='PACKAGE_CHANGED_TEST_MODULE_MISSING_RECIPE_COVERAGE')
        return {'schema_version':1,'changes':changes,'delivery_validation_mode':'full',
                'validation':{'required':True,'mode':'required','rollback_on_failure':True,
                              'restore':False,'build':False,'test':False,'tests':tests}}
    obj(value, {'schema','dependencies','local_pytest','hosted_pytest','hosted_provider'}, 'validation profile')
    require(value['schema']==PROFILE_SCHEMA, 'unsupported validation profile', code='PACKAGE_UNSUPPORTED_VALIDATION_PROFILE')
    deps=value['dependencies']; local=value['local_pytest']; hosted=value['hosted_pytest']; provider=value['hosted_provider']
    require(isinstance(deps,list) and 0<len(deps)<=len(DEPENDENCIES)
            and all(isinstance(x,str) and x in DEPENDENCIES for x in deps)
            and len(set(deps))==len(deps) and 'pytest' in deps,'invalid local dependency roster', code='PACKAGE_INVALID_LOCAL_DEPENDENCY_ROSTER')
    require(isinstance(local,list) and 0<len(local)<=128 and all(isinstance(x,str) and len(x)<=220 and TEST_NODE.fullmatch(x) for x in local)
            and len(set(local))==len(local),'invalid mandatory local test selectors', code='PACKAGE_INVALID_MANDATORY_LOCAL_TEST_SELECTORS')
    require(isinstance(hosted,list) and len(hosted)<=1024 and all(isinstance(x,str) and TEST_MODULE.fullmatch(x) for x in hosted)
            and len(set(hosted))==len(hosted),'invalid hosted module roster', code='PACKAGE_INVALID_HOSTED_MODULE_ROSTER')
    require(isinstance(provider,str) and provider in ('none', *HOSTED_PROVIDERS), 'unknown hosted validation provider', code='PACKAGE_UNKNOWN_HOSTED_VALIDATION_PROVIDER')
    require((provider=='none' and not hosted) or (HOSTED_PROVIDERS.get(provider)==repository.casefold() and bool(hosted)),
            'hosted deferral lacks reviewed provider', code='PACKAGE_HOSTED_DEFERRAL_LACKS_REVIEWED_PROVIDER')
    if provider==DOTCLI_CI24_PROVIDER:
        require(all('::' in selector for selector in local),
                'DotCLI hosted deferral requires targeted local nodes', code='VALIDATION_TARGETED_PLACEMENT_REQUIRES_EXACT_PYTEST_FUNCTION_OR_METHOD_SELECTORS')
    local_modules={x for x in local if '::' not in x}
    require(not any(x.split('::')[0] in local_modules and '::' in x for x in local),'duplicate local module coverage', code='PACKAGE_DUPLICATE_LOCAL_MODULE_COVERAGE')
    require(not local_modules.intersection(hosted),'duplicate whole-module placement', code='PACKAGE_DUPLICATE_WHOLE_MODULE_PLACEMENT')
    changed_tests={x['path'] for x in changes if x['action']!='delete' and TEST_MODULE.fullmatch(x['path'])}
    require(changed_tests <= local_modules|set(hosted),'changed test module missing full coverage', code='PACKAGE_CHANGED_TEST_MODULE_MISSING_FULL_COVERAGE')
    if provider==CI24_PROVIDER:
        require(not any(x['path'] in CI24_BLOBS for x in changes),'reviewed hosted provider changes require separate qualification', code='PACKAGE_REVIEWED_HOSTED_PROVIDER_CHANGES_REQUIRE_SEPARATE_QUALIFICATION')
    return {'schema_version':1,'changes':changes,'delivery_validation_mode':'full',
            'validation':{'required':True,'mode':'required','rollback_on_failure':True,
                          'restore':False,'build':False,'test':False,
                          'tests':[{'id':'launcher-profile-local','runner':'python','required':True,
                                    'command':['python3','-B','-m','pytest','-x','-q',*local]}]}}


def merge_after_ci_options(parser):
    """Shared CLI spelling; neither the parser nor package data grants approval."""
    parser.add_argument('--merge-after-ci', action='store_true',
                        help='Opt in to native guarded merge planning after required CI and CI24')
    parser.add_argument('--approve-merge', action='store_true',
                        help='Separately approve the exact reviewed merge plan')
    parser.add_argument('--expected-plan', help='Exact independently reviewed merge plan SHA-256')
    parser.add_argument('--acknowledge-base-race', action='store_true',
                        help='Acknowledge that GitHub guards head, not base, atomically')


def validate_merge_after_ci(args):
    selected = getattr(args, 'merge_after_ci', False)
    approved = getattr(args, 'approve_merge', False)
    digest = getattr(args, 'expected_plan', None)
    acknowledged = getattr(args, 'acknowledge_base_race', False)
    require(not selected or (args.action in ('apply', 'deliver', 'lifecycle')
            and args.approve_remote and args.ci24),
            'Guarded merge continuation requires approved delivery and CI24 observation', code='AUTH_GUARDED_MERGE_CONTINUATION_REQUIRES_APPROVED_DELIVERY_AND_CI24_OBSERVATION')
    require(not (approved or digest is not None or acknowledged) or
            (selected and approved and acknowledged and isinstance(digest, str) and SHA.fullmatch(digest)),
            'Separate merge approval, exact plan SHA256 and base-race acknowledgement required', code='AUTH_SEPARATE_MERGE_APPROVAL_EXACT_PLAN_SHA256_AND_BASE_RACE_ACKNOWLEDGEMENT_REQUIRED')


def merge_binding(value: Any) -> dict:
    successor = isinstance(value, dict) and value.get('schema') == MERGE_SUCCESSOR_SCHEMA
    obj(value, MERGE_FIELDS | ({'predecessor_pr'} if successor else set()), 'reviewed merge')
    require(value['schema'] in (MERGE_BINDING_SCHEMA, MERGE_SUCCESSOR_SCHEMA), 'unsupported reviewed merge schema', code='PACKAGE_UNSUPPORTED_REVIEWED_MERGE_SCHEMA')
    if successor:
        require(type(value['predecessor_pr']) is int and 0 < value['predecessor_pr'] < 2**63,
                'exact predecessor PR required', code='PACKAGE_SUCCESSOR_PR_REQUIRED')
    token(value['repository'], REPO, 'repository')
    for key in ('branch', 'base_branch'):
        _branch(value[key])
    require(value['branch'] != value['base_branch'] and value['branch'] not in ('main', 'master'),
            'reviewed merge requires a feature branch', code='PACKAGE_REVIEWED_MERGE_REQUIRES_A_FEATURE_BRANCH')
    for key in ('base_commit', 'base_tree', 'upstream_commit', 'upstream_tree', 'merge_commit', 'merge_tree'):
        token(value[key], GIT, key)
    require(len({value['base_commit'], value['upstream_commit'], value['merge_commit']}) == 3,
            'reviewed merge requires distinct parents and commit', code='PACKAGE_REVIEWED_MERGE_REQUIRES_DISTINCT_PARENTS_AND_COMMIT')
    return dict(value)


def merge_descriptor(value: Any, bundle: bytes, repository: str) -> dict:
    obj(value, {'binding', 'bundle_sha256', 'devtool', 'delivery'}, 'reviewed merge carrier')
    binding = merge_binding(value['binding'])
    require(binding['repository'] == repository, 'reviewed merge repository differs', code='PACKAGE_REVIEWED_MERGE_REPOSITORY_DIFFERS')
    require(0 < len(bundle) <= MAX_MEMBER and bundle.startswith((b'# v2 git bundle\n', b'# v3 git bundle\n')),
            'reviewed merge bundle framing or size refused', code='PACKAGE_REVIEWED_MERGE_BUNDLE_FRAMING_OR_SIZE_REFUSED')
    require(sha(bundle) == token(value['bundle_sha256'], SHA, 'bundle digest'), 'reviewed merge bundle digest differs', code='PACKAGE_REVIEWED_MERGE_BUNDLE_DIGEST_DIFFERS')
    runtime = obj(value['devtool'], {'repository','source_sha','source_tree','module_blob','schema_blob','runtime_compatibility'}, 'merge runtime')
    require(runtime['repository'] == 'Mikeyphw/devtool', 'reviewed merge runtime repository differs', code='PACKAGE_REVIEWED_MERGE_RUNTIME_REPOSITORY_DIFFERS')
    for key in ('source_sha','source_tree','module_blob','schema_blob'):
        token(runtime[key], GIT, 'runtime '+key)
    require(runtime['runtime_compatibility'] == {'major':3,'minimum':'3.2.1'}, 'reviewed merge runtime compatibility differs', code='PACKAGE_REVIEWED_MERGE_RUNTIME_COMPATIBILITY_DIFFERS')
    delivery = obj(value['delivery'], {'base','pr_title','pr_body'}, 'merge delivery')
    require(delivery['base'] == binding['base_branch'], 'reviewed merge delivery base differs', code='PACKAGE_REVIEWED_MERGE_DELIVERY_BASE_DIFFERS')
    label(delivery['pr_title'], 160)
    require(isinstance(delivery['pr_body'], str) and 0 < len(delivery['pr_body']) <= 16000 and
            not any(ord(c)<32 and c not in '\n\t' for c in delivery['pr_body']), 'invalid merge PR body', code='PACKAGE_INVALID_MERGE_PR_BODY')
    return value


def merge_source(binding: dict) -> dict:
    return {'repository':binding['repository'], 'branch':binding['branch'],
            'source_sha':binding['base_commit'], 'source_tree':binding['base_tree']}


@dataclass(frozen=True)
class Package:
    digest: str
    kind: str
    previous: str | None
    project: str
    repository: str
    current: str
    entries: tuple[dict, ...]
    members: dict[str, bytes]
    roadmap: dict
    protocol: str = SCHEMA

    def entry(self, entry_id: str | None = None) -> dict:
        found = [x for x in self.entries if x['id'] == (entry_id or self.current)]
        require(len(found) == 1, 'unknown registry entry', code='PACKAGE_UNKNOWN_REGISTRY_ENTRY')
        return found[0]

    def native(self, entry_id: str | None = None) -> tuple[dict, dict[str, bytes]]:
        require(self.protocol != MERGE_SCHEMA, 'reviewed merge cannot be interpreted as overlay', code='PACKAGE_REVIEWED_MERGE_CANNOT_BE_INTERPRETED_AS_OVERLAY')
        e = self.entry(entry_id); prefix = 'payloads/'+e['id']+'/'
        m = strict_json(self.members[prefix+'manifest.json'])
        payload = {k[len(prefix+'files/'):]:v for k,v in self.members.items() if k.startswith(prefix+'files/')}
        native_manifest(m,payload,self.repository)
        return m, payload

    def merge(self, entry_id: str | None = None) -> tuple[dict, bytes]:
        require(self.protocol == MERGE_SCHEMA, 'not a reviewed merge carrier', code='PACKAGE_NOT_A_REVIEWED_MERGE_CARRIER')
        prefix = 'payloads/'+self.entry(entry_id)['id']+'/'
        bundle = self.members[prefix+'source.bundle']
        return merge_descriptor(strict_json(self.members[prefix+'reviewed-merge.json']),bundle,self.repository),bundle

    def profile(self, entry_id: str | None = None) -> dict | None:
        if self.protocol != PROJECT_SCHEMA: return None
        return strict_json(self.members['payloads/'+self.entry(entry_id)['id']+'/profile.json'])

    def summary(self, entry_id: str | None = None) -> dict:
        e = self.entry(entry_id)
        if self.protocol == MERGE_SCHEMA:
            reviewed,_ = self.merge(e['id']); binding=reviewed['binding']
            return {'schema':self.protocol,'sha256':self.digest,'kind':self.kind,'project':self.project,
                    'repository':self.repository,'current':self.current,'selected':e['id'],'historical':False,
                    'source':merge_source(binding),'post_tree':binding['merge_tree'],'reviewed_merge':binding,
                    'bundle_sha256':reviewed['bundle_sha256'],'roadmap':self.roadmap,'registry':[dict(e)],
                    'release_qualified':False,'device_qualified':False}
        m, _ = self.native(e['id'])
        return {'schema':self.protocol,'sha256':self.digest,'kind':self.kind,'project':self.project,
                'repository':self.repository,'current':self.current,'selected':e['id'],
                'historical':e['id'] != self.current,'source':m['source'],'post_tree':e['post_tree'],
                'roadmap':self.roadmap,'registry':[dict(x) for x in self.entries],
                **({'validation_profile':self.profile(e['id']),'hosted_acceptance':'PENDING' if self.profile(e['id'])['hosted_pytest'] else 'NOT_APPLICABLE'} if self.protocol==PROJECT_SCHEMA else {}),
                'release_qualified':False,'device_qualified':False}


def load_bytes(raw: bytes, expected: str) -> Package:
    require(sha(raw) == token(expected, SHA, 'independent archive digest'), 'archive SHA-256 mismatch', code='PACKAGE_ARCHIVE_SHA_256_MISMATCH')
    files = zip_members(raw)
    require({'manifest.json','launcher.json','registry.json','roadmap.json'} <= files.keys(), 'missing package metadata', code='PACKAGE_MISSING_PACKAGE_METADATA')
    manifest = obj(strict_json(files['manifest.json']), {'schema','kind','previous_package_sha256','launcher_compatibility','native_interface','members'}, 'package manifest')
    protocol=manifest['schema']
    require(protocol in (SCHEMA,PROJECT_SCHEMA,MERGE_SCHEMA) and manifest['native_interface'] == INTERFACE, 'unsupported package protocol', code='PACKAGE_UNSUPPORTED_PACKAGE_PROTOCOL')
    require_version(VERSION, manifest['launcher_compatibility'])
    if protocol==PROJECT_SCHEMA:
        require_version(manifest['launcher_compatibility']['minimum'],{'major':4,'minimum':'4.1.0'})
    kind = manifest['kind']; previous = manifest['previous_package_sha256']
    if protocol == MERGE_SCHEMA:
        require(kind == 'standalone' and previous is None, 'reviewed merge requires standalone carrier', code='PACKAGE_REVIEWED_MERGE_REQUIRES_STANDALONE_CARRIER')
        require_version(manifest['launcher_compatibility']['minimum'],{'major':4,'minimum':'4.5.0'})
    require(kind in ('standalone','cumulative'), 'unknown package kind', code='PACKAGE_UNKNOWN_PACKAGE_KIND')
    if kind == 'standalone': require(previous is None, 'standalone predecessor refused', code='PACKAGE_STANDALONE_PREDECESSOR_REFUSED')
    else: token(previous, SHA, 'predecessor archive')
    require(isinstance(manifest['members'], dict) and set(manifest['members']) == set(files)-{'manifest.json'}, 'package inventory mismatch', code='PACKAGE_INVENTORY_MISMATCH')
    for name, record in manifest['members'].items():
        obj(record, {'size','sha256'}, 'member pin')
        require(type(record['size']) is int and record['size'] == len(files[name]) and sha(files[name]) == token(record['sha256'], SHA, 'member digest'), 'member hash/size mismatch', code='PACKAGE_MEMBER_HASH_SIZE_MISMATCH')
    config = obj(strict_json(files['launcher.json']), {'project','repository'}, 'launcher config')
    project = label(config['project'], 80); repository = token(config['repository'], REPO, 'repository')
    registry = obj(strict_json(files['registry.json']), {'current','entries'}, 'registry')
    require(isinstance(registry['entries'], list) and 0 < len(registry['entries']) <= MAX_ENTRIES, 'registry entry count', code='PACKAGE_REGISTRY_ENTRY_COUNT')
    entries = []; prior = None
    expected_names = {'manifest.json','launcher.json','registry.json','roadmap.json'}
    roadmap = obj(strict_json(files['roadmap.json']), {'id','revision','milestones'}, 'roadmap')
    token(roadmap['id'], ID, 'roadmap id'); label(roadmap['revision'], 40)
    require(isinstance(roadmap['milestones'], list) and 0 < len(roadmap['milestones']) <= 512, 'roadmap count', code='PACKAGE_ROADMAP_COUNT')
    milestones = set()
    for row in roadmap['milestones']:
        obj(row, {'id','title'}, 'milestone'); key = token(row['id'], ID, 'milestone id')
        require(key not in milestones, 'duplicate milestone', code='PACKAGE_DUPLICATE_MILESTONE'); milestones.add(key); label(row['title'], 160)
    for e in registry['entries']:
        obj(e, {'id','predecessor','milestone','post_tree'}, 'registry entry')
        key = token(e['id'], ID, 'entry id'); token(e['post_tree'], GIT, 'postimage tree')
        require(e['predecessor'] == prior and e['milestone'] in milestones and key not in [x['id'] for x in entries], 'registry history mismatch', code='PACKAGE_REGISTRY_HISTORY_MISMATCH')
        prefix = 'payloads/'+key+'/'
        if protocol == MERGE_SCHEMA:
            name=prefix+'reviewed-merge.json'; bundle_name=prefix+'source.bundle'
            require(name in files and bundle_name in files,'missing reviewed merge members', code='PACKAGE_MISSING_REVIEWED_MERGE_MEMBERS')
            reviewed=merge_descriptor(strict_json(files[name]),files[bundle_name],repository)
            require(e['post_tree']==reviewed['binding']['merge_tree'],'reviewed merge postimage differs', code='PACKAGE_REVIEWED_MERGE_POSTIMAGE_DIFFERS')
            expected_names.update((name,bundle_name)); entries.append(e); prior=key
            continue
        name = prefix+'manifest.json'; require(name in files, 'missing native manifest', code='PACKAGE_MISSING_NATIVE_MANIFEST')
        payload = {k[len(prefix+'files/'):]:v for k,v in files.items() if k.startswith(prefix+'files/')}
        native = strict_json(files[name]); native_manifest(native,payload,repository)
        if 'deletion_contract' in native:
            require(protocol==PROJECT_SCHEMA, 'deletion requires declarative data protocol', code='PACKAGE_DELETION_REQUIRES_DECLARATIVE_DATA_PROTOCOL')
            require_version(manifest['launcher_compatibility']['minimum'],{'major':4,'minimum':'4.5.0'})
        if protocol==PROJECT_SCHEMA:
            profile_name=prefix+'profile.json'
            require(profile_name in files,'missing declarative validation profile', code='PACKAGE_MISSING_DECLARATIVE_VALIDATION_PROFILE')
            profile=strict_json(files[profile_name])
            if profile.get('schema')==FORWARD_SCHEMA:
                require_version(manifest['launcher_compatibility']['minimum'],{'major':4,'minimum':'4.4.0'})
            elif profile.get('schema')==RECIPE_SCHEMA:
                require_version(manifest['launcher_compatibility']['minimum'],{'major':4,'minimum':'4.3.0'})
            require(native['plan']==validation_profile(profile,repository,native['plan']['changes'])
                    and native['artifact_metadata']==[],'native validation differs from declarative profile', code='PACKAGE_NATIVE_VALIDATION_DIFFERS_FROM_DECLARATIVE_PROFILE')
            expected_names.add(profile_name)
        require(native['source']['source_tree'] != e['post_tree'], 'no-op registry entry', code='PACKAGE_NO_OP_REGISTRY_ENTRY')
        if entries:
            require(native['source']['source_tree'] == entries[-1]['post_tree'], 'non-contiguous registry source tree', code='PACKAGE_NON_CONTIGUOUS_REGISTRY_SOURCE_TREE')
        expected_names.add(name); expected_names.update(prefix+'files/'+p for p in payload)
        entries.append(e); prior=key
    require(set(files) == expected_names and registry['current'] == prior, 'extraneous member or invalid current entry', code='PACKAGE_EXTRANEOUS_MEMBER_OR_INVALID_CURRENT_ENTRY')
    require((kind == 'standalone' and len(entries) == 1) or (kind == 'cumulative' and len(entries) >= 2), 'invalid package history length', code='PACKAGE_INVALID_PACKAGE_HISTORY_LENGTH')
    return Package(expected,kind,previous,project,repository,prior,tuple(entries),files,roadmap,protocol)


def load(path: Path, expected: str) -> Package:
    return load_bytes(pinned_read(path, expected), expected)


def verify_transition(old: Package, new: Package) -> None:
    require(new.protocol != MERGE_SCHEMA and new.protocol==old.protocol and new.kind == 'cumulative' and new.previous == old.digest and new.repository == old.repository
            and new.project == old.project and new.roadmap['id'] == old.roadmap['id'], 'predecessor identity mismatch', code='PACKAGE_PREDECESSOR_IDENTITY_MISMATCH')
    require(len(new.entries) == len(old.entries)+1 and new.entries[:-1] == old.entries, 'history replaced or skipped', code='PACKAGE_HISTORY_REPLACED_OR_SKIPPED')
    require(new.roadmap['milestones'][:len(old.roadmap['milestones'])] == old.roadmap['milestones'], 'historical roadmap changed', code='PACKAGE_HISTORICAL_ROADMAP_CHANGED')
    for name, data in old.members.items():
        if name.startswith('payloads/'):
            require(new.members.get(name) == data, 'historic payload replaced', code='PACKAGE_HISTORIC_PAYLOAD_REPLACED')


def build_data(members: dict[str, bytes], *, predecessor: str | None = None, protocol: str = SCHEMA) -> bytes:
    """Deterministic library primitive; qualification/publishing are separate."""
    require('manifest.json' not in members, 'manifest generated, not caller supplied', code='PACKAGE_MANIFEST_GENERATED_NOT_CALLER_SUPPLIED')
    require(protocol in (SCHEMA,PROJECT_SCHEMA,MERGE_SCHEMA),'unsupported build protocol', code='PACKAGE_UNSUPPORTED_BUILD_PROTOCOL')
    require(protocol != MERGE_SCHEMA or predecessor is None, 'reviewed merge requires standalone carrier', code='PACKAGE_REVIEWED_MERGE_REQUIRES_STANDALONE_CARRIER')
    schemas={strict_json(v).get('schema') for k,v in members.items() if k.startswith('payloads/') and k.count('/')==2 and k.endswith('/profile.json')} if protocol==PROJECT_SCHEMA else set()
    deletes=any('deletion_contract' in strict_json(v) for k,v in members.items() if k.startswith('payloads/') and k.count('/')==2 and k.endswith('/manifest.json'))
    minimum=('4.5.0' if protocol==MERGE_SCHEMA or deletes else '4.4.0' if FORWARD_SCHEMA in schemas else '4.3.0' if RECIPE_SCHEMA in schemas else
             '4.1.0' if protocol==PROJECT_SCHEMA else '4.0.0')
    manifest = {'schema':protocol,'kind':'cumulative' if predecessor else 'standalone',
                'previous_package_sha256':predecessor,'launcher_compatibility':{'major':4,'minimum':minimum},
                'native_interface':INTERFACE,'members':{k:{'size':len(v),'sha256':sha(v)} for k,v in members.items()}}
    raw = archive_bytes({**members,'manifest.json':canonical(manifest)})
    load_bytes(raw,sha(raw))
    return raw
