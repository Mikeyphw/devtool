# QRE44 — cumulative source publication

For personal use, publish one already-created, reviewed feature-branch commit
through the existing delivery journal. This optional driver does not create a
commit, install anything, dispatch a workflow, force-push, or merge. It reuses
QRE32 local lanes, the QRE33/QRE34 historical reader, native Git push/PR intents,
strict required workflow registration, and the existing CI24 coverage reader.
There is no new database, governance record or admission service.

```sh
python -m devtool.qualification_cumulative_publication \
  --repo /path/to/worktree --base main --base-sha BASE_COMMIT \
  --head-sha CANDIDATE_COMMIT --tree CANDIDATE_TREE
```

Without `--publish`, this is a remote-read-only plan; optional local lanes
may execute to produce/reopen qualification evidence. Add `--publish` to
allow the ordinary guarded push and draft PR creation. Repeat the exact
command (same worktree and source IDs) to reconcile the existing branch/PR
and observe the existing Actions runs. `--checks N` is bounded to 1–60;
there is no automatic workflow dispatch or rerun. Use the same native state
root. Existing incompatible or multiple branch journals, moved base, dirty or
hidden index entries, wrong remote, and closed/competing PRs refuse. A previous
ambiguous mutation is reconciled by a positive remote observation, never
retried automatically. New PRs are draft, as in the existing native route.

Optional `--lanes FILE --lanes-sha256 PIN` runs the QRE32 plan and requires
all provided lanes to pass on the exact candidate commit/tree; the native
composite report retains fresh/reused gate distinctions. Optional
`--history FILE --history-sha256 PIN --registry DIR` reopens QRE34 evidence
using the existing independent runtime/reader and registry. The history
selection currently refers to the exact published base; it is **advisory**,
not evidence of candidate qualification. The history reader's existing
external-checkout and policy compatibility requirements remain in effect.
No historical result substitutes for required PR CI. Ordinary PR publication
does not require either optional configuration. The existing native delivery
routes remain available for forks, policy changes and specialized reviewed
merge/successor cases; this adapter is deliberately same-repository and
unchanged-policy only.

The native required CI observer must independently qualify every workflow in
the committed required roster and reconcile branch rules. For Devtool's
unchanged full Python workflow, QRE44 then reopens that **same PR run** and its
exact attempt, all 24 successful shard jobs, the successful fail-closed
aggregate job, and all 25 retained artifact identities. It uses the existing
CI24 metadata verifier, not another 24-shard run. The CI24 workflow itself
must be unchanged from the pinned base and use the PR-head checkout and
aggregate contract. Missing/expired artifact metadata or a changed attempt,
failed/missing job, or changed source/policy refuses success. Artifact payload
verification remains the responsibility of the existing fail-closed CI24
aggregate; this driver does not download or claim to re-execute those payloads.
A separate explicitly requested manual dispatch still has its original scope.

`PREMERGE_CI_PASSED` means only current required CI plus repository regression
have passed. Neither merge, device, release, nor live-browser acceptance is
implied. Historical changed-tree omission for non-enrolled hosted workflows
remains disabled. A user may publish without optional compatibility data and
let CI execute all required tests. Fixture provider transport tests verify
behavior but do not establish a live GitHub run or speedup.
