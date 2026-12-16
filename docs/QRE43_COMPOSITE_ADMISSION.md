# QRE43: practical composite qualification

`devtool-qualification-admit` (or `python -m devtool.qualification_composite_admission`)
combines the existing local graph session and the existing hosted composition
verifier. It is not another executor. It does not authorize skipping CI, merging,
signing, or release. Existing readers and their original receipt formats remain
unchanged.

## Review inputs

Use the exact reviewed graph request (`devtool.local-graph-session-request.v1`)
and an independently SHA-256-pinned JSON review outside the candidate checkout.
The review must contain:

- `schema`: `devtool.composite-admission-review.v1`
- `repository`, `repository_id`, `source`, `source_tree`: exact identity
- `graph_request_sha256`: SHA-256 of the reviewed graph request file
- `reader_sha256`: SHA-256 of the reviewed installed
  `qualification_composite_admission.py` reader
- `requirements`: rows of the form `{"id":"behavior", "gates":[{"scope":"local-source", "gate":"python-tests"}]}`
- `hosted`: `null` or the reviewed hosted input described below

Set `derive_requirements: true` to include the entire reviewed graph and all
required committed `[[test]]` declarations (including their dependencies) from
`.devtool.toml`. `project_target` optionally selects a named target; otherwise
the canonical workspace default is used. The original configuration parser
and target resolver are reused on committed bytes, not ambient global defaults.
If hosted evidence is configured, the original prior-base composition policy
supplies the hosted roster, not the evidence selectors. Explicit reviewed
requirement rows may add obligations but cannot remove derived ones.

For committed command declarations, the native gate must cover the full
source projection, exact executable and arguments, declared environment,
required tool roster, timeout (when declared), resources and prerequisite
edges. Nested working directories are supported when the exact relative directory is
committed and explicitly bound to the native execution review (`cwd`). Root
pytest selection groups use the existing inventory compiler on committed test
files and require an exact resolved node roster in the reviewed command.
Other dynamic selectors require an independently reviewed adapter;
they cannot silently receive credit from a matching name. Unknown external
capabilities remain pending. This is not automatic language inference from
file extensions, and it does not replace the existing project workflow planner.
The owner may still use an explicit reviewed roster for an independently
reviewed narrower qualification plan. A repeated gate across distinct requirements is executed or
reverified once. Duplicate execution identities under different gate IDs,
missing gates, foreign gates and repeated references inside one requirement
are refused. A native gate uses `native`; a deterministic guest uses
`local-source`. Its actual reviewed adapter/ABI is recorded.

For fresh-only graphs set `fresh` to true. For mixed retained/fresh qualification
use the existing `independent_store` comparison request. Reused credit requires
matching independent fresh evidence and closed dependency scope; native gates
remain fresh. Dependencies blocked by a mismatching comparison cannot satisfy
dependent requirements. The original graph session independently verifies its
receipts, runtime, worker and artifacts, including on resume.

Hosted obligations use `hosted-source` (existing source policy gate IDs) and
`ci24` (gate `ci24`). To evaluate them, `hosted` is a dictionary with absolute
`repo` (original delivery worktree), `ci24_repo` (exact merged-base worktree),
`session` (native delivery session ID), `selection` (outside candidate checkout),
and `selection_sha256`. The original hosted verifier reobserves the prior-base
policy, provider, artifacts, merge identity and required gate roster. Hosted
and local source commit/tree must match. A missing configuration leaves those
requirements pending. The hosted reader is not altered by this feature.

Browser, emulator, device, signing and release remain separate scopes. For
the existing reviewed DotCLI browser profile, optional `browser` contains
absolute `review`, `output`, `qualifier` paths and `review_sha256`. The original
standalone JavaScript verifier revalidates the evidence; only the reviewed
`browser/javascript-tests` gate can receive credit. Node is not a substitute.
For Android release-package provenance, optional `release` contains absolute
`policy`, `policy_sha256`, `run_id`, `artifact_id` and `member`. The existing
read-only release verifier must establish the exact repository and source,
signed package and attestation; only `signing/android-package` and
`release/android-package` are eligible. Neither adapter grants device or
emulator credit or permission to publish. Other external tests stay pending;
no generic device receipt is invented and no device mutation occurs. The
original hosted prior-base verifier remains unchanged. Explicit local review
pins are the single-owner trust boundary, not a new governance service.

```
python -m devtool.qualification_composite_admission \
  --repo /absolute/candidate --review /absolute/review.json \
  --review-sha256 REVIEW_SHA256 --graph-request /absolute/graph.json \
  --session-id EXACT_LOCAL_SESSION_ID
```

Exit 0 means all gates in the independently reviewed roster are covered, 3
means incomplete, 2 means refused. The sealed JSON output contains separate gate
and requirement rows, and original local/hosted reports. Redirect output to a
private file if needed. On resume use the same session ID and original pinned
review; do not edit a review or reader during a qualification. The graph's
persistent journal is the recovery source; a standalone summary is not evidence
admission. The new entry requires no new package dependency or automatic install.

### Recorded Android instrumentation

An optional `android_instrumentation` review joins a canonical persisted
instrumentation report, receipt and execution snapshot to the independently
verified APKs from the exact hosted source and run attempt. Include the
explicit gate `android-instrumentation-recorded` in the reviewed `device` or
`emulator` obligation. The two scopes cannot substitute for one another.
The input binds `scope`, `report`, `receipt`, `snapshot` (absolute paths
outside the source checkout, each with a matching `_sha256`), `run_id`,
`attempt`, `workflow`, `argv`, `expected_count`, `reader_sha256`, and `app`
and `test` selectors (each `artifact_id`, `member`, `package`,
`signer_sha256`). The existing collector verifies archive identity, APK
bytes, signatures, manifest, source and instrumentation target/runner.
The reader verifies the canonical record joins, exact public command,
complete nonempty pass counts and retained APKs. Private selection bindings
and unbound rerun artifacts are refused. An older blank snapshot source is
not rewritten; the hosted APK byte join provides source association.
This is reviewed recorded evidence, not a fresh physical-device run,
independent attestation of installation-time bytes, or release authorization.
Existing native execution reviews must be refreshed when controller or
launcher digests change; no old executable identity is waived.
