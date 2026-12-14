# QRE38 partition reader and publication admission

Partitioned milestones retain the immutable structured ledger anchor. Private
lane execution and integration do not establish public publication authority.
The existing native delivery path additionally checks an independently reviewed
policy already committed in the exact target base, not supplied by the proposed
branch or a data package. A repository with no such policy is not enrolled for
partitioned publication. Legacy nonpartitioned routes retain their prior rules.

## Review and enrollment

The base policy is `docs/qualification-history/partition-publication-policy.json`.
It has exactly these fields: `schema` (`devtool.partition-publication-policy.v1`),
`repository` (canonical repository identity), `base_branch`, `reader`
(`native-partition-ledger-v1`), `reader_sha256`, and `review_reference` (a
nonempty reference to the actual independent review). The digest is SHA-256 of
canonical JSON with schema `devtool.partition-reader-inventory.v1` and a
`files` map of exact runtime-relative reader module names to their SHA-256 values.
The authoritative roster is `partition_publication.READER_FILES`. The selected
native runtime's regular tracked Git blobs must independently reproduce this
pin. Do not generate a policy from a candidate and treat its digest as approval.
A change to a pinned module requires a separately reviewed policy transition.
This format does not itself sign or approve a policy; the base must be observed
through the native provider path. Existing repository, artifact, runtime,
permission and required-check controls still apply.

The approved policy must predate both lanes of a reviewed merge. Initial
partition enrollment is a separate native successor. Public linear appends
require complete source continuity from the approved base; reviewed two-parent
merges retain both parent histories. A create-only merge admits an exact union
containing new source evidence; an existing-PR successor must append exactly
one additional first-parent-bound record. Unknown, missing, replaced, grafted,
shallow or over-bound history refuses. Removal of enrollment or immutable
records, policy drift, conflicting dispositions, and self-admission refuse.
This version admits bounded histories (256 commits per reviewed traversal) and
no partition consolidation or unreviewed octopus merges.

## Execution and evidence

The existing native reviewed-merge author, carrier verification and launcher
routes inspect the exact chosen runtime reader. The existing delivery-session
push, PR and merge intent gates verify continuity before intent creation;
provider base observation is required for partition publication. Review does
not itself authorize a push, CI omission, PR creation, merge, or acceptance.
No new CLI, shared launcher format, parallel publication engine, or independent
repository mutation authority is introduced. Recovery preserves predecessor
journals and uses existing native session reconciliation rather than replay.

Local fixture tests may simulate an independently approved prior base and use a
disposable Git remote. They do not approve a production repository policy,
change governance, establish hosted qualification, or migrate a live ledger.
