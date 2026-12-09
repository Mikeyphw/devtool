# Reviewed upstream merge delivery

A normal overlay is an independently reviewed direct-child add/modify delta. It
must **not** flatten a reviewed upstream merge: the upstream parent is necessary
for subsequent ancestry and provenance checks. The existing standard Launcher
author remains unchanged and continues to reject unsupported deltas and merges.

`devtool.native_merge_delivery` admits an exact, already reviewed two-parent Git
commit. It is native Devtool functionality, not a package-supplied launcher or a
second delivery engine. The independently SHA-256-pinned JSON manifest contains
exactly:

- `schema`: `devtool.reviewed-merge.v1`; `repository`: canonical owner/name;
- `branch`, `base_branch`: separate feature and target branch names;
- `base_commit`, `base_tree`: exact first parent and tree;
- `upstream_commit`, `upstream_tree`: exact second parent and tree;
- `merge_commit`, `merge_tree`: exact reviewed merge and result tree.

An independent reviewer must establish source and upstream provenance, inspect
all changed paths (including workflows), approve the merge result, and qualify
its source before authorizing delivery. The manifest and object IDs alone do not
prove correctness or acceptance. Use a separately reviewed native runtime.

An optional Git bundle may contain the exact merge and missing upstream objects.
It must advertise exactly the reviewed feature ref; it may require the first
parent already present in the fork. `prepare` verifies the independent bundle
digest and prerequisite objects, imports objects without updating refs, then
calls native candidate-worktree preparation. The original checkout is never
reset, switched or cleaned. A matching registered candidate is reused. An
unexpected branch, path, source, hidden index flags, origin or modified graph
refuses. Interruption after object import is safe: import is append-only and the
native candidate step rechecks before creating or adopting a worktree.

```sh
python3 -B -m devtool.native_merge_delivery prepare --repo FORK \
  --worktree CANDIDATE --manifest REVIEWED.json --sha256 MANIFEST_SHA256 \
  --bundle REVIEWED.bundle --bundle-sha256 BUNDLE_SHA256 --approve-prepare
python3 -B -m devtool.native_merge_delivery plan --repo CANDIDATE \
  --manifest REVIEWED.json --sha256 MANIFEST_SHA256
python3 -B -m devtool.native_merge_delivery start --repo CANDIDATE \
  --manifest REVIEWED.json --sha256 MANIFEST_SHA256 --approve-session
```

The `plan` is read-only. `start` creates or reuses the exact native delivery
session, without pushing. It refuses conflicting historical journals rather
than creating a competing journal. Subsequent status and mutation intents
re-attest the reviewed parent/tree binding and clean checkout. Existing native
`delivery session push`, `pr`, `ci`, `status` and `resume` own their normal
approval, remote readback, intent journal and CI policy. Use the returned
session ID and the original candidate worktree; do not reapply an overlay.

A reviewed merge push creates the feature ref from its immutable reviewed SHA,
using an atomic create-only comparison (empty expected ref, never an overwrite).
An already matching branch is positively reconciled; a different remote branch
or moved base refuses. App auth uses its existing least-privilege credential
routes, with the exact reviewed commit and current feature branch checked again
before transport. No implicit tag or submodule push. PR creation checks the full
branch PR inventory; a historical disposition is not recreated. A refused or
unresolved native intent is retained. Automatic retries are not granted by this
route. In particular, the existing single-parent negative push recovery is not
extended to reviewed merges: an absent remote after uncertain dispatch requires
owner/native reconciliation, not blind replay.

Use a **merge commit** when the owner eventually accepts the PR. Squash or
rebase merge would lose the upstream ancestry; never claim synchronization from
such a result. Independently verify both the reviewed merge and upstream parent
are ancestors of the resulting target branch, then run any required post-merge
CI/rehearsal. No merge, dispatch, release, or device approval is implied.

## Reviewed merge Launcher data protocol (4.5.0)

The standalone `devtool.launcher-reviewed-merge.v1` package admits the exact
reviewed merge, not an overlay. `launcher_v4_author --reviewed-merge` uses
separately pinned config, manifest and bundle files. The authoring config uses
`devtool.launcher-merge-author.v1` and identifies the project, entry, milestone,
roadmap, runtime commit/tree and reviewed PR text. The existing native runtime
attestation and independently pinned bundle verify the complete graph.

The shared Launcher `diagnose` verifies the bundle using an isolated object
store. `lifecycle` requires preparation and apply approval for a missing
candidate, and recovery plus apply approval for an exact committed candidate
without a session. An existing exact session is continued without a new merge
commit or overlay application. Remote approval is independent. The same native
Git session owns push, PR and CI; unreviewed CI24 providers cannot authorize
CI24 continuation. Ordinary `apply`, `adopt` and `recover` overlay routes are
refused for this package. Use lifecycle for exact merge admission recovery.

Shared executable, universal shim and builder admission require independently
qualified exact bytes and canonical governing authority. Source or structure
verification alone does not qualify a carrier, source tests, hosted CI, device
behavior or a release. Historical standard overlay profiles are unchanged.

## EOR06 — opt-in post-CI guarded merge

On an EOR06-capable pinned Launcher/runtime, `--merge-after-ci` selects guarded
merge planning on `apply`, `deliver` or `lifecycle`. Both explicit remote
approval and CI24 observation must be selected, and the required CI policy
must be committed and reviewed. Neither a successful CI result nor general
remote approval grants merge permission.

The first successful observation returns `MERGE_PLAN_REVIEW_REQUIRED`, with
an exact native plan and its SHA-256. Independently review the plan, retain the
original session, then select the same continuation with `--merge-after-ci`,
`--approve-merge`, `--expected-plan <reviewed SHA-256>` and
`--acknowledge-base-race`. The native merge lane rechecks required CI, CI24,
repository/base/head identity, provider policy and the exact plan before its
single guarded write. GitHub guards the head atomically, not the base; the
acknowledgement is required. A changed plan needs fresh review, never implicit
approval. An indeterminate write must be reconciled against the original
intent and plan; it is not replayed. Confirmed merge readback resumes separate
postmerge observation without recreating the PR or reapplying the overlay.

Postmerge observation is bounded by the selected check count and interval;
missing registration or still-pending exact runs may be re-observed. Run or
attempt drift, terminal failure and policy drift stop qualification. Separate
committed push policy is mandatory for push-policy acceptance; merge success
alone never qualifies release or device. The existing direct native merge
commands remain supported. Existing pinned carriers/Ordenator versions are
not silently upgraded: EOR06 is private source until final cumulative carrier
and runner admission, with hosted and owner acceptance separate.
