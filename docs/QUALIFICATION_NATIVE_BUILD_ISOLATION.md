# Reviewed Linux native build isolation

`linux-native-build` is an opt-in, **fresh-only** local graph adapter. It
executes real native compilers, linkers, reviewed threaded workloads and ordinary fork/exec subprocesses within a
reviewed Linux namespace boundary, not a virtual interpreter or an OCI fixture.
This is not a certificate of native runtime determinism or an admission to
hosted CI, release qualification, or historical cross-tree reuse.

## Review

Use the existing native graph review (`devtool.native-graph-gate-review.v1`),
with `adapter: "linux-native-build"`, `preflight: null`, exact `paths` and
`requires`, and the following `execution` review fields:

- `schema`: `devtool.linux-native-build-review.v1`.
- `paths`: the same exact Git projection as the graph contract. No checkout,
  Git metadata, ignored files, or host dependency search path is mounted.
- `external`: explicit dependency path-to-SHA-256 mapping, with actual bytes
  supplied by the graph request. `prerequisite/` is reserved for actual upstream
  receipts and output bytes.
- `toolchain`: a complete explicit destination-file mapping. Each entry has
  `path` (canonical absolute owner-reviewed host file), `sha256`, and `mode`
  (`100644` or `100755`). All files are copied into the private root, not
  bind-mounted from the host. Resolve symlinks to exact regular files when
  authoring a review; logical destination aliases are separate entries. Supply
  all loader, library, compiler, assembler, linker, include and other necessary
  files explicitly. No package installation, `ldd` discovery, host PATH search,
  unreviewed symlink, device, procfs, sysfs or host-root bind is performed.
  Limit: 2,048 toolchain files and 512 MiB. Destination roots `src`, `deps`,
  `tmp`, `proc`, `sys`, `dev` and `run` are reserved.
- `argv`: an absolute entry executable in the toolchain roster and reviewed
  arguments. No implicit shell or subprocess environment inheritance. A
  reviewed shell can be listed as an executable if the build needs one.
- `environment`: additional reviewed variables; PATH, HOME, TMPDIR, locale and
  timezone are fixed. Dynamic-loader, shell-startup, proxy and credential
  variables cannot be injected through the review.
- `runtime`: the current `qualification_native_build.runtime_identity()`
  measurement, including the canonical unshare and Python executables, trusted
  launcher/controller/worker-guard identities, kernel, architecture and
  libseccomp. Review those identities independently, then pin the full review
  via the existing graph policy. Runtime/toolchain drift fails closed.
- `timeout`: integer wall-clock seconds, 1 through 1,800.
- Optional `artifact_output: "ustar-tree-v1"`: interpret successful stdout as a
  bounded USTAR tree (up to 1 MiB and 128 entries). The default still treats
  stdout as an opaque 64 KiB stream. Use explicitly pinned tools, for example
  a reviewed GNU tar command `tar --format=ustar -cf - -C /tmp/out obj meta`,
  and route build logs to stderr. No unreviewed extraction takes place.
  The separate `ustar-cas-v1` mode is documented below.
- Optional `execution_policy`: an exact object with `threads` (boolean),
  `scratch_executable` (boolean), and `aggregate` (null or the object below).
  An omitted policy means false, false, null. Threads enable only the exact
  Linux x86-64 glibc pthread clone flags, not arbitrary clone/clone3. Executable
  scratch removes `noexec` only from the private, bounded nosuid/nodev tmpfs;
  generated programs remain inside the same chroot, namespaces, capabilities,
  limits and inherited seccomp policy. The default retains direct-exec denial.
  Neither option by itself provides aggregate resource containment.

An aggregate policy requests real cgroup-v2 enforcement, for example:

```json
{"threads": true, "scratch_executable": true, "aggregate": {
  "parent": "/sys/fs/cgroup/devtool-delegated/builds",
  "cpu_quota_us": 200000, "memory_bytes": 536870912, "pids": 64
}}
```

The parent is an **exclusive, externally provisioned delegation** on cgroup v2,
with no internal tasks, domain type, and `cpu`, `memory`, `pids` already enabled
for children. The controller must have permission to create/remove child groups,
write all required limit files, and migrate its guarded child (including write
access to the common ancestor's `cgroup.procs`). A sibling controller group
under the same delegation is a suitable arrangement. Devtool never enables
controllers, remounts cgroupfs, changes parent quotas, or requests privilege.
CPU quota is 1,000–800,000 microseconds per 100,000-microsecond period (rate,
not a cumulative CPU-time counter); memory is 64 MiB–8 GiB, swap is zero, and
PID/thread count is 8–512. Wall-clock timeout bounds total execution time.
The host must support `cgroup.kill`, `memory.swap.max` and `memory.oom.group`.
Missing delegation, controls, migration, or verification **refuses** the
requested aggregate profile; it does not downgrade to rlimits.


On a provisioned Linux x86-64 host, the runtime measurement is available via
`python3 -B -c 'import json; from devtool.qualification_native_build import runtime_identity; print(json.dumps(runtime_identity(),sort_keys=True))'`.
No packages are downloaded or built automatically. The existing
`validate start --qualification-graph-request ... --qualification-graph-sha256 ...`
entry point accepts this adapter; resume is tied to the original session and
review. The existing strict **closed guest-only** graph fence does not accept
native build gates; mixed adapter equivalence is a separate requirement.

## Actual execution boundary

The existing lifetime guard retains a private execution lease. The measured
`unshare` launcher creates distinct user, mount, PID, network, IPC and UTS
namespaces with private mount propagation. A trusted Python launcher verifies
actual namespace identities and loopback-only networking, binds the staged
root read-only/nosuid/nodev, and mounts a separate 64 MiB, 4,096-inode,
nosuid/nodev tmpfs at `/tmp` (noexec unless explicitly reviewed). No host directories, host devices, procfs,
or sysfs are present in the workload root. The launcher checks actual mount
flags, closes all inherited non-stdio descriptors, enters the chroot, removes
all effective/permitted/inheritable/bounding capabilities, locks securebits,
and enables no-new-privileges. Only then does it install a default-deny
seccomp filter and exec the reviewed command. Filesystem operations address
only the isolated root; process operations are restricted to the private PID
namespace and ordinary fork/vfork forms plus reviewed exact pthread creation. Sockets, named IPC, mount or namespace
creation, ptrace, device creation, descriptor acquisition from other processes,
keyrings and alternate asynchronous I/O syscalls are not admitted. Scratch
files may be directly executed only with the explicit executable-scratch policy.
A noexec mount is not an interpreter or JIT prohibition. The kernel check must emit its
trusted marker before any workload output can be credited.

Both source and generated dependencies are exact read-only bytes (`/src` and
`/deps`). Toolchain, source and dependency files are independently inventoried
and checked before and after execution. stdout is the bounded binary artifact
channel (64 KiB by default; 1 MiB for an opted-in USTAR tree, or 32 MiB
for `ustar-cas-v1`); stderr is
independently bounded to 64 KiB and preserved in the receipt.

The artifact tree parser accepts ordinary USTAR directories and regular files
only, with explicit parents, unique normalized paths, bounded names and sizes,
valid checksums and a complete zero trailer. Links, special files, extension
headers, traversal, duplicate paths, and file/directory conflicts refuse the
successful gate. The original stream and normalized manifest (paths, sizes,
SHA-256 and executable-mode class) are bound to the native receipt, parsed again
on verification, and materialized as graph inputs for both native and closed
consumers. Under `prerequisite/<gate>/`, `output` remains the raw archive,
`artifact-manifest` is canonical JSON, and `artifacts/<path>` contains each file's
actual bytes. Empty directories and executable-mode intent are represented in
the manifest, not automatically created or executed downstream. Staged files
remain read-only and non-executable; a reviewed native executable-scratch gate
may copy and explicitly chmod a binary. The graph never calls tar extraction or
uses archive ownership/permissions to modify host files. Guest slot limits still
apply, including the 128-character full slot name and 4 MiB total input bound.
Native execution and its archive provenance remain fresh-only.
Per-process address-space, CPU, file-size, descriptor and process-count limits
are applied, plus the wall-clock deadline and scratch quota. Process-count
limits are subject to kernel UID semantics, particularly when the host owner
is root. Without the aggregate policy, no aggregate CPU/memory/PID quota is
established and the profile is not a hostile resource-exhaustion sandbox.

With the aggregate policy, a private journal first publishes a random group
reservation, creates the child and sets/read-backs all limits, then pins its
identity. A measured pre-namespace wrapper verifies the parent and group
identities and controls, migrates itself, checks membership, and only then
execs unshare. The lifetime guard remains outside the cgroup; namespace init,
compiler processes, threads and test executables inherit membership. The
workload cannot access cgroupfs. After guard exit, the controller checks
limits, kills residual members only in the pinned group, checks emptiness,
records CPU/memory/PID event counters and removes the group. The receipt
binds this durable cleanup evidence. OOM or PID exhaustion, a missing usage
observation or changed limits refuse qualification, even with exit code zero.
CPU throttling is permitted and recorded. Controller death leaves the exact
reservation recoverable under the original native journal lease; an unpinned
populated or replaced group is never signaled. Ambiguous cleanup reports an
interrupted session and prevents a new graph from superseding it in that store.
No interrupted native result is granted historical reuse.

Every physical run has an immutable exact-source intent and independently
reobserved execution record under the original graph attempt. The lifetime
guard owns the lease until namespace teardown and reaping. Controller death
kills the namespace init and its descendants, including session escapees;
interrupted work can be retried under the original request, but a native
execution record not yet credited by the graph is never adopted as completion.
Previous records are kept. Completed native graph gates may be verified only
within their original graph execution; independent graph runs always execute
native gates fresh and invalidate downstream native-dependent closures.

## Limitations

Trusted host bootstrap (Python/unshare, dynamic loader and library bootstrap,
controller and kernel) occurs before chroot. A digest pin is not an independently
trusted toolchain bootstrap or a complete measurement of all trusted startup
mappings. This profile exposes real clock, entropy, scheduling, CPU/kernel and
other physical inputs; native runtime equivalence remains unproven. Its syscall
roster supports tested GCC dynamic linking, native pthread tests, parallel LLD
static linking, a two-module Clang ThinLTO backend with explicit job counts,
and GNU Make parallel jobs with a pipe jobserver and multi-file artifact transfer.
This is not general pthread, arbitrary clone, compiler/build-system, device or
architecture compatibility. Aggregate enforcement requires a writable delegated
cgroup; live tests use `DEVTOOL_TEST_CGROUP_PARENT` and must be run on such a host.
The current local host is read-only cgroupfs, so live aggregate qualification
remains pending. Fixture control-file tests are not kernel quota evidence.
Artifact trees are bounded regular-file USTAR streams, not an arbitrary filesystem
export or symlink-preserving archive. See the optional bounded CAS below.
Other architectures, kernel/runtime combinations and hosted infrastructure
require independent qualification. Missing namespace or mount/seccomp support
refuses execution with no fallback. A3.11 is scoped to practical pinned
toolchains and reproducibility as described below. A3.12 mixed-adapter
equivalence, A1 live Docker, and full hosted CI remain separate work.

## CMake/Ninja and content-addressed output

`execution.build_system: "cmake-ninja-v1"` is an independently reviewed
compatibility option. It stages an inert zero-byte **regular** file at
`/dev/null`, mode 0444, for Ninja's read-only child stdin; this is not a
host device or a writable discard sink. The expected file and directory are
included in the exact staged material verification. This option permits
local epoll/eventfd operations, local pending-signal observation, and only
`ioctl(FIONBIO)` on admitted file descriptors. It does not admit sockets
(including socketpair), arbitrary ioctl, io_uring, device access, mount,
network, or named IPC. The original profile's syscall policy and root remain
unchanged when the option is absent. The CMake executable, Ninja, compiler,
linker, shared libraries and CMake module files must all be explicitly pinned.
No compiler detection override or ambient package discovery is needed for the
qualified C project; builds that require a writable /dev/null or additional
system interfaces are not covered. Thread and executable-scratch admission
remain separate reviewed options.

`execution.artifact_output: "ustar-cas-v1"` is a distinct output protocol.
Successful stdout is spooled in chunks to a private temporary file (32 MiB
maximum, up to 1,024 USTAR entries) and parsed with the same strict path/type
and trailer rules as the legacy tree protocol. Each regular-file object is
streamed into an owner-private store under its SHA-256, verified and published
create-only with fsync and atomic rename before any receipt can be published.
Matching objects within the same store are independently rehashed and reused
as storage only; no native qualification is reused. The store is bounded to
512 MiB and 4,096 objects. Each object is a single-link, read-only regular file;
symlinks and unknown entries refuse. A killed or refused producer can leave
unreferenced valid objects, which grant no qualification. Recognized incomplete
staging files are discarded under the graph store lock. No automatic deletion
of published objects or cross-store reuse is authorized; explicit maintenance
is described below.

The native receipt's `output` and downstream `output` slot contain canonical
manifest JSON for this new format (not raw tar); `artifact-manifest` contains
the same normalized metadata and `artifacts/<path>` exposes the verified actual
bytes. All referenced objects are independently read and verified by the
native evidence and graph material readers; missing or changed objects refuse
resume and qualification. Objects are never mounted or linked into the workload;
staging still copies actual bytes read-only. The worker receives no CAS
file descriptors. Legacy raw output and `ustar-tree-v1` remain supported.
Native materialization is still bounded by the 128 MiB dependency-input cap;
closed guests retain their 4 MiB/256-slot cap. Large trees can flow through
native consumers and export a small checked result to closed guests. The local cgroup requirement and native fresh-only policy are unchanged.

## Selective dependencies and reference-aware maintenance

A downstream guest or native gate review may optionally include
`"artifact_projection": {"build": ["obj/main.o", "obj/util.o"]}`.
Each key must name a direct prerequisite and each value must be a sorted,
unique list of exact regular-file paths in that prerequisite's CAS manifest.
An empty list admits only the producer identity and manifest. Omission retains
the original all-files behavior. A missing or non-file path refuses; there are
no wildcard or implicit directory selections. Selection is supported only for
CAS outputs: a legacy inline tar would expose all bytes via its output slot.
The complete producer manifest and receipt still bind the input, and all
producer objects are reverified, including unselected files; this intentionally
preserves conservative invalidation and detects damaged historical evidence.
Only selected file bytes count toward downstream material limits, in addition
to metadata. Closed guests materialize bounded virtual inputs. Native gate
staging (namespace, OCI and pytest campaign paths) uses internal verified
object descriptors and copies 64 KiB chunks into independent regular files,
rehashing while copying. Staged native file inventories are also hashed in
chunks; no CAS path, mount, descriptor or link is passed to the workload.

Inspect a private qualification store (no deletion by default):

```sh
python3 -m devtool.qualification_artifact_tree --store /path/to/private/store
```

To reclaim only verified unreferenced objects and abandoned staging, add
`--apply`. Mark/sweep acquires the store, gate-scope and native journal leases;
active comparison or worker leases refuse collection. It marks every published
local intent/result and native execution receipt, including superseded,
revoked and not-yet-credited executions. Cross-store comparison results do not
confer ownership of the independent store's objects. All known references and
object identities are verified before mutation; missing/corrupt referenced
objects, malformed history or unsafe store entries refuse deletion. No mutable
reference-count cache or stale deletion plan is used. Each unreferenced unlink
is synced; recovery after controller death recomputes the entire mark set.
This is explicit maintenance, not evidence pruning, archival, quota expansion,
or cross-store deduplication. Historical referenced artifacts are never evicted
automatically; the store may still fill with live history. The host owner and
filesystem remain trusted. Machine/power-loss durability is not independently
qualified.

### Mixed-adapter staging and recovery

The trusted `pytest-campaign` adapter stages the selected CAS file bytes
before publishing its native epoch. The published namespace is an exact
regular-file/directory roster: directories are owner-private (0700), files
are owner-read-only (0400), and file ownership, single-link identity, content
and all expected parent directories are checked before credit. Additional
empty directories or changed modes are not accepted as identical material.
A crash before the epoch leaves an unpublished `.graph-inputs-*` directory
or a complete atomically published namespace. Under the original graph lease,
recognized, owner-private abandoned staging is removed after checking the
whole staging roster; unknown names, links and special files refuse cleanup.
Published input namespaces are never replaced. The native epoch and existing
partition recovery rules still govern worker admission. This is a trusted
worker contract, not OS isolation of pytest itself.

The dedicated `tests/test_qre41_cas_mixed_adapters.py` suite exercises a
real isolated producer, selective 5 MiB artifact transfer to actual pytest,
OCI engine-fixture staging and inspection, and a closed Python consumer.
It injects actual controller SIGKILL before epoch publication and checks
byte-identical producer evidence, streamed copies, no unselected artifact
contents, GC protection, exact-session resume and missing-object refusal.
It also exercises a 30 MiB selected file in a 1,024-entry manifest and the
entry-count boundary. The engine fixture is not live Docker isolation evidence.
`test_live_cas_oci_opt_in` uses the same separately reviewed, preinstalled
`DEVTOOL_QRE41_OCI_IMAGE` and `DEVTOOL_QRE41_OCI_IMAGE_ID` as the existing
OCI integration test, with native CAS output and a real container consuming
a selected artifact. It requires the image's normal envelope probe utilities,
`sha256sum` and `cut`; it never pulls an image. It remains external qualification
when a suitable engine/image is unavailable.

## Personal-use toolchain qualification (A3.11 simplified)

The existing native isolation profile is the supported default. The controller,
Python runtime, OS loader and kernel are trusted host prerequisites; guest
source, toolchain and dependency bytes are verified and staged read-only.
Native gates remain fresh-only across independent graph sessions; exact reviewed
in-flight session recovery remains.

An execution review may select `generated_entry` (an exact
`{"producer":"build","path":"program"}` CAS artifact) as its absolute
`/deps/prerequisite/build/artifacts/program` entry, and optionally list
`generated_tools` of the same shape to stage additional executable artifacts.
Only explicitly selected dependency artifacts receive execute permission.
Optional `reproduced_by` producer IDs require equal artifact bytes from distinct
origins and disjoint graph ancestry under the same source projection. The report
exposes shared reviewed toolchain digests, not independent host trust or DDC.

Optional Ed25519 `attestation` includes `authority`, `public_key`, `signature`,
`compiler`, `source_sha256` and `recipe_sha256`. The optional `native-trust`
extra is needed only for signed reviews. The independently pinned review,
including its public key, is the trust anchor. A signature binds the reviewed
execution and claims to the repository ID; it does not prove compiler source
provenance. Replace the review and its pin when changing keys. No automatic
historical revocation service is provided. Invalid signatures or unavailable
verification refuse rather than silently downgrade.

Experimental A3.11 sealed-import, glibc audit, NSS, startup process admission,
executable-map mediation, transactional authority and self-hosted DDC profiles
are removed from the production candidate by owner scope reduction. Their old
reviews are unsupported rather than silently downgraded. Prior private history
preserves them. Recreate supported reviews; changed runtime and graph identity
prevents old evidence reuse.
