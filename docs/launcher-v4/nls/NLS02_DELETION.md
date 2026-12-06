# NLS02 — native tracked-file deletion

Private source milestone in NLS01–NLS05; baseline is the exact merged PR #76
commit and the NLS01 private source increment. This is not shared Showcase
admission, device acceptance, release qualification, or authorization to apply
or deliver a consumer package. No new shared version is admitted by this change.

## Wire and authority boundaries

A data v2 package containing one or more deletions declares
`deletion_contract: devtool.launcher-delete.v1` in its native v3 manifest.
Its minimum shared reader version is 4.5.0, but that version alone is not
sufficient: the exact attested runtime must expose the committed
`NATIVE_DELETE_CAPABILITY` marker and the reader must recognize the contract.
Older readers fail closed on the extra manifest field/action. Existing
add/modify-only package bytes, their limits and historical reviewed-merge
protocol are not reinterpreted. No implicit format or runtime upgrade.

Each deletion inventory row contains `path`, `action: delete`, exact original
`source_blob_sha` (Git blob ID), `source_mode` (`100644` or `100755`),
`source_sha256` (raw original bytes), and `payload_sha256: ""`. The empty string
is the deletion sentinel, not a digest of empty bytes. There is **no archive
member for a deletion**; an added zero-length file remains a regular payload
member with its SHA-256. All actions count toward the 256-path ceiling; the
existing individual and aggregate payload budgets remain enforced. Delete
preimages are regular tracked files, bounded by the existing file ceiling.
Case aliases, directory/file replacement, reserved metadata, Git paths,
required-CI policy deletion, symlinks and unsupported object/mode transitions
are refused. A source mode change hidden by Git configuration is also refused.

`launcher_v4_author` obtains deletion evidence from committed Git objects;
`launcher_v4_package` and the v3 verifier require the exact roster and digest
bindings. The private isolated-index proof uses the original Git tree and
removes only the reviewed index entries. No target index, object database or
working-tree mutation takes place during that proof.

The native scaffold emits an existing format-1 Core inventory delete row
with exact source SHA-256 and mode, no replacement size/hash or payload,
and a null expected postimage. Before invoking Core, it verifies the archive
against the reviewed package. The existing atomic native transaction, required
full rollback-safe validation, commit and session adoption remain the only
mutation authority. Retained artifacts are independently rebound during
recovery and session lookup; committed continuation does not apply again.
No independent delete engine or shell patch is introduced.

Validation and CI24 use the prospective inventory, including deleted paths.
Removed tests are not scheduled as existing modules; explicitly selected
removed tests, pinned producer/required-CI changes, incomplete roster and
reduction of admitted supplemental coverage are refused. Historical profile
receipts cannot authorize a new producer or test reduction. Provider-specific
changes requiring separate review are not implicitly admitted by deletion.

## Private source qualification

The regression suite in `tests/test_nls02_native_deletion.py` covers
payload-free deletion, 101 modifications + 10 deletions, mixed add/modify/
delete with a zero-byte added file, executable empty deletion, forged hashes,
modes and members, aliases and collisions, protected paths, stale or dirty
source, wrong branch, missing or symlink source, mode drift, corrupted archives,
required test deletion, old runtime capability refusal, direct native and v3
scaffold/author round trips, actual native commit and continuation, validation
failure rollback, real mutation-boundary cancellation/failure, and recovery
from interruption after committed native apply but before terminal RUN receipt.
Existing compatibility, native transaction, CI24 and reviewed-merge tests are
retained. The master roadmap and the independently restored private bundle
bind actual executed receipts rather than promising a blanket pass here.

The private source-built shared reader and deterministic data author are
qualified in the scoped disposable fixtures. The currently admitted common
carrier builder deliberately refuses deletion-enabled packages: the new shared
reader/builder/runtime combination still requires separately reviewed common
admission through the serialized governance route. Existing pinned artifacts
and their native sessions remain immutable. The consumer HF09 archive and its
owner approval boundary remain separate. NLS03 integrates guarded merge into
the native DAG, NLS04 completes existing Ordenator integration and NLS05
performs consolidated qualification and any authorized common admission.

NLS05 adds a separately pinned deletion compatibility pair to the native
carrier author. Exact shared bytes, compatibility receipt, builder, foundation
and runtime capability are required together. A deletion-enabled package may
not use either previous standard reader; the deletion reader may not be
substituted for a non-deletion or reviewed-merge package. Common admission and
final artifact qualification remain separate evidence, not inferred from this
source declaration.
