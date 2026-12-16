# QRE41 deterministic ambient-input profile — isolated implementation component

## Status

Integrated into the private Batch A candidate as a bounded **local** gate
profile, not a complete QRE41 or production admission. The original
unavailable private commit `167a2e3aa64a` / tree `e88f011dd39b` is not
reconstructed by this document. The restored handoff included the later
rebuilt deterministic component and standalone gate implementation. Current
work preserves that source and extends the local dependency-graph path.

## Enforced execution model

`qualification_deterministic_runtime.execute()` runs actual integer-only
WebAssembly in a separately invoked, explicitly SHA-256-pinned Node binary.
The JavaScript host receives exact module bytes, ordered named input byte
strings, a public 32-byte deterministic seed, a virtual epoch and an instruction
budget. It validates the module and injects fuel accounting before execution.

| Ambient input | Bounded treatment |
| --- | --- |
| Time | `clock_ns()` returns the explicit epoch plus 1000 ns per read. No host clock capability. |
| Entropy | Domain-separated SHA-256 counter stream from an explicit seed. Not cryptographic randomness for security use. |
| Machine identity | Explicit named input slots; no hostname, uname, CPUID or kernel file API. |
| Source and generated input material | Sorted byte slots, exact bytes included in request fingerprint; private linear memory for generated scratch. |
| Scheduling | No threads, shared memory, async I/O, host callbacks other than the declared deterministic capabilities. |
| Resource limits | Fixed memory (up to 64 pages), deterministic instruction fuel (up to 1,000,000), bounded input/output and call depth. |
| External I/O | Default integer ABI denies filesystem access. Explicit `wasi-preview1-ro-v1` exposes only read-only request files and bounded stdout. Both deny native process, network and arbitrary imports. |
| Numeric behavior | Integer-only WebAssembly; floating point, SIMD and relaxed SIMD rejected. |

In the default `devtool-integer-v1` ABI, only `devtool.fuel`, `clock_ns`, `entropy_u32`, `input_count`, `name_len`,
`name_byte`, `input_len`, `input_byte` and `emit_byte` may be imported, with
exact signatures. Guests must export `qualify: () -> i32` and import `fuel: ()
-> ()`. Optional memory export is allowed. Recursion, indirect calls, start
functions, passive data, tables, memory growth and unknown opcodes or sections
are refused. A result of zero is guest qualification success; any other result
is non-success. A trap, malformed input, fuel exhaustion, host timeout or
unsupported capability yields no successful receipt.

### Closed read-only file ABI

A reviewed guest may opt into `abi: "wasi-preview1-ro-v1"`. This is a
**restricted Preview 1 import subset for integer Wasm gates**, not the full
WASI runtime or a generic WASI command launcher. The same `qualify: () -> i32`
entry and imported `devtool.fuel` are required, with exported fixed memory.
The runtime permits these exact Preview 1 capabilities:

- `path_open`, `fd_read`, `fd_seek`, `fd_tell`, `fd_close`, `fd_fdstat_get`,
  `fd_filestat_get`, `fd_prestat_get`, `fd_prestat_dir_name`: one virtual
  preopen at descriptor 3, canonical relative ASCII request paths, no symlinks,
  directory traversal, path aliases, directory enumeration, writable files or
  actual filesystem fallback. A missing file deterministically returns `ENOENT`.
  File statistics use virtual identity, size and normalized timestamps.
- `fd_write`: bounded stdout only. Stdin is an empty stream; there are no
  inherited descriptors or stderr capability.
- `args_sizes_get`, `args_get`, `environ_sizes_get`, `environ_get`: empty
  virtual argument/environment namespaces, not the host process state.
- `clock_time_get`, `random_get`: virtual realtime/monotonic readings and a
  domain-separated seeded stream, never host time or randomness.

All guest pointers, descriptors, rights, path names, vector counts, byte counts,
output lengths and host-side I/O fuel are bounded. The whole accessible file
namespace is included in the canonical request, even files not actually read.
Runtime-selected names can therefore select only supplied source/external/virtual
or prerequisite bytes, or observe their deterministic absence. A gate that
requires a missing dependency must fail; the reviewed gate is responsible for
its qualification semantics. Unsupported imports are refused, not forwarded.
The default ABI does not gain these capabilities implicitly. This profile
supports reviewed precompiled objects, e.g. freestanding C compiled
with Clang/wasm-ld, and bounded executable output from a reviewed graph
producer. It does not support arbitrary libc/WASI programs, dynamic code
linking or native Python/Node/JVM imports. Bootstrap compiler provenance and
generalized artifacts remain separate acceptance obligations.

The metering transformation retains function indices and charges each executed
non-delimiter instruction; `else` and `end` are control delimiters. The original
and transformed modules are both checked by the actual engine, and the latter's
digest is retained. Host timeouts are an infrastructure guard, never a substitute
for instruction fuel or evidence of a deterministic guest result.

## Receipt and integration boundary

The receipt binds canonical request bytes, original and metered modules, Node
binary, controller, guard bytes, host source, interpreter executable/version,
fixed host environment/flags/cwd, engine version/architecture/platform, guest
status, emitted bytes and the logical clock/entropy/fuel counters. A receipt
checksum is not a signature. `verify_fresh()` independently executes and
compares the complete receipt; it deliberately does not authorize historical
reuse. The Node engine, dynamic loader and dependencies, kernel and host
controller remain trusted computing base dependencies. On Linux the controller
executes the verified open Node file descriptor, checks the executable identity
and bytes again, and the guest host compares actual mapped-file identity before
and after execution. This is not a security claim against a malicious local
owner, kernel, or engine. The reviewed gate definition must prove that the
compiled guest and declared input projection represent the actual required
qualification, not a substitute test.

`qualification_guest_gate` binds the exact committed or graph-produced module, projection, explicit
external/virtual slots, seed, epoch, fuel, runtime, controller implementation and
interpreter identity to the private attempt history. Preparation refusals for a
verified repository/source and review are journalled so an older pass cannot
mask them. Intent directories are published atomically before execution.
Standalone execution does not accept prerequisite assertions. Both fresh and
retained results require the current reviewed runtime before and after the
material checks. Graph completion reobserves each distinct successful runtime
after checking its input/provenance closure. A stale runtime review must be
remeasured and reviewed; old receipts remain recorded but are not silently
promoted under the new controller or ABI.

Each gate binding includes a common `devtool.runtime-input-boundary.v1` record
with adapter, ABI, exact supplied material digests and explicit ambient-input
classification. This record is not authority by itself: deterministic guests
must execute or independently admit retained evidence through the existing
closed runtime, while native pytest and OCI are `fresh-only`. Their reviewed
source, epoch/environment or inspected image/launch envelope remains bound by
the existing native evidence. Unproven native clock, entropy, filesystem and
process inputs do not become deterministic merely because the record matches.

`qualification_selective_invalidation.execute_local_graph` consumes a separately
pinned graph review of the exact current plan, old/current obligation rosters,
per-gate review pins, explicit retirements and mandatory integration gates. It
executes the reviewed dependency DAG under the existing private store and gate
locks. A prerequisite's actual direct receipt and emitted bytes are read from
its current attempt history; its content identity and bytes become named
`prerequisite/<gate>/identity` and `prerequisite/<gate>/output` guest slots. The
original producer attempt is separately bound to downstream eligibility, so
revocation or a new origin cannot silently reuse dependent historical evidence.
The logical request remains independent of incidental attempt sequence, so
fresh/retained guest receipts for identical material can be compared. Failed or
refused prerequisites block their dependants and preserve a new non-pass
attempt; unrelated successful gates can retain eligible evidence. Added or
changed gate contracts and explicitly reviewed integration checks run fresh.
The report accounts for every reviewed local graph gate, with explicit
executed/retained/failed/refused/blocked counts. It does not grant aggregate,
hosted, skip, CI24 or release credit.

### Reviewed executable derivation

A guest review's `module` may be a committed path (unchanged default), or an
explicit object `{"prerequisite":"build"}` naming a direct dependency. An
optional `sha256` in that object additionally requires exact expected output
bytes. Standalone execution cannot supply a generated module. The graph reads
and verifies the actual producer evidence under its existing locks; the
producer's bounded stdout becomes the module itself, not an executable path
or a caller-provided digest. The consumer intent binds its SHA-256, length,
producer identity, material and receipt digests. The physical producer origin
remains separately bound to retention eligibility. The runtime validates and
meters the generated module exactly as it does a committed module. Missing,
failed, revoked, malformed or pin-mismatched derivations never grant credit;
a changed producer requires independent downstream execution. Native builders
are fresh-only, including when their output bytes match an earlier build.
The current bounded channel admits at most 64 KiB of producer output, not
arbitrary build directories. An executable derived by a reviewed deterministic
compiler guest has enforceable input closure for that derivation; the compiler
object's own source-to-binary provenance is not inferred from a nearby source
file. The test generator implements only a small digit-to-integer Wasm language.

Declared cross-lane resource overlap marks the affected gate as changed and
forces fresh execution even when projected files are identical. This is a
conservative semantic interaction rule, not a proof about shared native state.
Its dependants use the new producer origin. Multi-lane integration gates still
require explicit review. Native workloads with undeclared ambient resources
remain fresh-only; cross-store native resource isolation is not established by
these declarations.

The profile does not implement native Linux, full WASI, arbitrary Python/Node
programs, JVM/Gradle, general multithreaded execution, arbitrary filesystem
semantics or universal machine virtualization. These are not silently treated
as deterministic. Ordinary native qualification remains fresh-only unless a
separate enforceable equivalence mechanism is available. Do not remove existing
capsule, producer, receipt, revocation, newer-failure or CI gates.

## Mixed native/guest graph

`qualification_native_gate` adds two reviewed fresh-only adapters. The
`pytest-campaign` adapter invokes the existing exact-source partition engine:
reviewed environment and dependency preflight, independent collection, real
partition attempts, final verification, and existing campaign checkpoints after
collection and each attempt. It derives a native epoch from the reviewed
baseline plus the actual graph-input directory; that directory is included in
the native environment inventory and identified in each worker receipt. The
worker receives `DEVTOOL_GRAPH_INPUTS`, with prerequisite identity and output
files. The graph checks material, epoch and checkpoint identities again before
counting local coverage. Its bounded output is a canonical coverage summary,
not arbitrary build artifacts. Native pytest remains trusted local execution,
not a sandbox or a deterministic backend.

The `oci` adapter stages prerequisite bytes under `/deps/prerequisite/`,
reserves that namespace against external inputs, and captures bounded actual
stdout. It retains the existing inspected-envelope and fresh-only rules. OCI
configuration equality is not runtime-input equivalence. Real Docker execution
of this adapter requires an independently reviewed available image and engine.

Every native graph invocation creates a new native attempt; downstream guests
bind that producer's new receipt/origin even when output bytes match. Independent
guest gates may still retain valid deterministic evidence. Graph execution now
publishes a durable intent before any gate and a terminal report after final
revalidation. An interrupted graph is not recorded as completed. Native campaign checkpoints retain the existing exact-source recovery format.
Operational validation sessions now execute the reviewed graph with a pinned
request and resume the original graph and native epoch; no generic historical
native reuse is granted. A1 controller-death/publication recovery and A2
interruption reporting are locally qualified, with real Docker and broader
external failure qualification still open. No hosted, aggregate or release
admission is inferred from this graph result.

Remaining integration work:

1. Preserve and regress operational validation-session and campaign recovery
   guarantees while completing A3; never relax the exact native epoch.
2. Exercise the OCI adapter on a real reviewed image, and hosted capsules in
   an independently authorized environment. Fixture tests are not live acceptance.
3. Complete the required language/build adapters and cross-lane acceptance audit.
   General native runtime-input equivalence, dynamic native dependencies, compiler/build
   provenance, and full CI24 remain outstanding.

## Reproduction

Requires an existing Python 3, pytest, Node and a Clang installation with wasm-ld
for the compiled-C fixture. No installation is performed. From the component
root:

```sh
PYTHONPATH=. python3 -m pytest -q tests/test_qre41_deterministic_runtime.py tests/test_qre41_runtime_equivalence.py
```

Historical isolated-component results (not current Batch A qualification): 27 passed; 0 failures; 0 skips (9.01 seconds). Node
22.16.0, Clang 17.0.0, Linux x86_64. The tests execute actual Wasm guests, including
compiled C with virtual clock reads, seeded entropy and generated scratch,
validate two distinct Git trees with equal explicit input projections by fresh
execution, and exercise unsupported capability, resource, corruption and drift
refusals. This is not Docker or hosted verification and no existing repository
regression suite was run. No remote mutation or production delivery occurred.

### Native OCI build observation

For graph-owned OCI runs the native attempt retains a create-only execution
record after cleanup: original intent digest, exact output receipt, actual
before/after inspection objects, and a content digest. The graph result binds
the verified physical execution proof separately from the logical output
receipt. Reverification reads the latest exact journal generation and checks
engine executable identity, create outcome, container ID and ownership label,
reviewed inspection envelope, actual exit state, retained staged source and
dependency bytes, normalized source modes, and the independently recomputed
Git projection. Controller death before graph publication still reruns the
native work rather than adopting an earlier OCI execution record. This is
provenance of observed fresh execution, not an arbitrary native determinism
certificate. The compiler integration test runs real host Clang using staged
source through a simulated engine; it does not qualify real Docker or an
actual image compiler.

### A3.12 — practical mixed-adapter comparison

The independent comparison runs an optimized graph and a fresh graph on the
same reviewed source, using separate evidence stores. For a native gate or a
guest with native ancestry, compare the actual exposed output bytes (and the
complete artifact manifest, including modes), not physical attempt receipt
hashes. The independent evidence verifier still checks every referenced CAS
object and origin. Report per-gate output digests, output agreement and
material agreement; differing output or pass/failure classification prevents
successful combined comparison even when both individual gates passed.
Matching output is an observation, not proof of native runtime-input closure.
Native and native-dependent gates remain fresh-only across independent graph
sessions. Do not revoke valid individual native-dependent executions merely
because two runs with an unclosed input space disagree. Fully closed guest
mismatches retain the existing revocation rules. Exact-session resume, hosted
qualification and publication boundaries remain unchanged. This is a personal
use qualification tool, not a compiler-trust or supply-chain research project.
