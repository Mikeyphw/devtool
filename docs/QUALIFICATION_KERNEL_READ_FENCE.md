# Reviewed Linux post-bootstrap read boundary

The optional `linux-post-bootstrap-read-fence-v1` policy strengthens the
existing closed integer WebAssembly, restricted WASI, Python source and
CommonJS profiles. It is a local qualification boundary, not native
execution equivalence or a general-purpose hostile-code sandbox.

## Admission and trust

A trusted owner explicitly builds and independently reviews a Node-API
helper from `devtool/qualification_read_fence.c`. The helper is not built,
installed, downloaded, or trusted automatically by Devtool. For example, on
an already provisioned Linux development host with matching Node headers:

```sh
cc -std=c11 -O2 -Wall -Wextra -Werror -fPIC -shared \
    -I /absolute/path/to/node/include/node \
    devtool/qualification_read_fence.c -o /absolute/reviewed/read-fence.node
sha256sum /absolute/reviewed/read-fence.node
```

The source identity and explicit binary pin are recorded separately. A
matching digest is not proof that the source produced the reviewed binary;
independent toolchain trust is still an external requirement. Keep the
reviewed binary at its canonical, owner-controlled absolute path.

Use the existing guest-gate measurement entry point with `--resource-fence`,
`--read-fence /absolute/reviewed/read-fence.node`, and
`--read-fence-sha256 <reviewed SHA-256>` in addition to the pinned Node
arguments. The returned runtime review binds the helper path, binary and
source digests, runtime mapping digest, existing resource filter and
libseccomp, kernel/architecture, interpreter and controller identities.
A graph can require `resource_boundary: "linux-post-bootstrap-read-fence-v1"`;
every gate must be closed and have both fences. Older closed and
resource-fenced profiles remain supported but cannot satisfy this stricter
review. Changing the reviewed runtime or helper requires remeasurement.

## Execution order and enforcement

1. The existing lifetime guard executes the verified Node file through its
   open descriptor. The strict launcher requires three stdio pipes, rejects
   all other inherited handles except the read-only executable, and marks
   that handle close-on-exec. It installs the existing resource filter.
2. Trusted Node initialization verifies the helper bytes, loads the helper
   through its verified open handle, initializes the embedded parser and
   stdio, and measures and pins actual file-backed mappings and its own
   procfs maps descriptor. Unexpected regular, directory, socket or other
   file descriptors refuse admission. Runtime-internal pipes, eventfds,
   pollers and the null device are narrowly admitted.
3. The helper applies a default-deny seccomp BPF policy to all existing
   threads with `SECCOMP_FILTER_FLAG_TSYNC`. Failure to synchronize is a
   refusal. Before reading guest input, the host probes actual path open,
   stat, directory enumeration and procfs symlink denial. After admission
   there is no pathname lookup, directory traversal, descriptor acquisition
   or transfer, process creation/exec, named IPC or new async I/O interface.
   Only selected runtime syscalls and existing descriptors remain usable.
4. The guest reads only its virtual inputs. Runtime measurement reopens no
   paths: the host reobserves the actual maps descriptor and rehashes pinned
   runtime files, requiring the same inventory and digest before/after
   execution. A failed probe, changed mapping, missing or changed helper,
   invalid review, or unsupported kernel/runtime produces no passing credit.
5. Retention and terminal graph reobservation use the same reviewed profile;
   independent comparison uses fresh execution under that profile. Graph
   scheduling and recovery continue to bind exact requests and evidence.

## Limits

This is a post-bootstrap boundary. The trusted Python controller/AST lowerer,
Node loader, embedded parser initialization and reviewed native helper run
before the final read fence. They still use host runtime files. After the
fence, the process retains measured runtime file descriptors, its own maps
handle, stdio and runtime-internal handles. Host clock, entropy and memory
operations needed by the trusted runtime are not removed at kernel level;
the guest interpreter continues to expose only virtual clock and seeded
entropy. Hardware/timing side channels, malicious trusted runtime binaries,
compromised kernel/owner and arbitrary native workloads are outside this
claim. The stricter policy is opt-in, with no fallback when selected.

The helper supports Linux x86-64 and little-endian AArch64 at source level;
other architectures refuse compilation. Node/kernel combinations require real
qualification; availability of Node headers or compilation alone does not
prove runtime support. No Landlock dependency is required. Native pytest/OCI
remain fresh-only; the separate [Linux native build profile](QUALIFICATION_NATIVE_BUILD_ISOLATION.md)
provides an opt-in fresh-only native boundary. Independent toolchain trust
remains separate work. Full hosted CI and external platform qualification
are still required.
