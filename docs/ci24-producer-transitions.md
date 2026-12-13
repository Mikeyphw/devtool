# Reviewed CI24 producer transitions

This route separates *permission to publish* a reviewed producer change from
*admission to verify remote evidence*. A staged record is not a CI24 result,
a release qualification, a workflow dispatch authorization or a new provider.
The admitted v2 declaration, route IDs, required jobs, supplemental obligations
and producer path roster must remain unchanged. Changes to the declaration,
producer removals and shard-reuse policy changes still require separate review.

## Prepare the review

In a clean, named consumer worktree containing the exact direct-child overlay
of the admitted preimage, use the repaired, independently reviewed Devtool
runtime:

```sh
python -m devtool.ci24_producer_transition review --repo "$consumer" --base "$base_commit" > "$review_file"
```

The output is a deterministic data record. Independently review the producer
source changes, exact base and target tree, full test and supplemental roster,
and compute/publish the review file's SHA-256. Review creation grants no rights.
The base may be a descendant of the original admitted review, but the transition
preserves the entire current preimage roster, not just the original minimum.

## Approve, author and deliver

The explicit policy approval is separate from ordinary apply/remote approval.
In the authoring environment and the owner's host state, stage the independently
reviewed file from outside the consumer checkout:

```sh
python -m devtool.ci24_producer_transition stage --repo "$consumer" --review "$review_file" --review-sha256 "$review_sha256" --approve-policy
```

The checkout must be the exact preimage or exact direct-child postimage. At the
preimage, approval is staged but `postimage_verified` is false. The native
planner, author and lifecycle validate the complete package delta and recompute
the isolated Git postimage before allowing a changed producer. No arbitrary
package-supplied policy approval or command is accepted. The stage is private,
immutable, predecessor-bound and idempotent. An unrelated/stale transition,
changed producer hash, missing review, removed test, changed declaration or
incorrect postimage fails before native apply/delivery. An existing legacy
provider cannot use the route.

Use the normal approved native apply/deliver lifecycle with explicit CI24
tracking. Once the native session has independently verified its exact remote
PR and head, the native CI24 continuation validates the staged review against
the actual committed tree and binds the existing receiver's admission to that
actual commit. The existing authenticated remote source and active workflow ID
checks, atomic review history and minimum coverage checks remain mandatory.
The actual commit ID may differ from the authoring commit ID; the exact direct
parent and complete Git tree may not. The normal CI24 tracker then verifies all
required shards, aggregate and supplemental receipts. An admission retry is
idempotent; failed promotion leaves the original review active, and the native
session must be reconciled, not replayed. Existing historical evidence remains
bound to its original source and review. No old result is reused by staging.
