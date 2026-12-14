# QRE38 — Incremental cumulative milestone orchestration

QRE38 extends the existing declarative native author and lifecycle. It does not introduce an alternate launcher, journal, recovery engine, or remote delivery path. A cumulative transition still requires the original package, its SHA-256 binding, explicit transition approval, and the existing native apply or lifecycle permission. Historical entries remain read-only. No new owner flags are required.

## Source and package continuity

The package's immutable registry prefix must match the previous package byte for byte. The successor must append exactly one entry in the reviewed roadmap sequence. Its source must be the exact single-parent result of the previous entry, not an intervening same-tree commit, branch change, merge, or unrelated worktree. The author verifies the source ancestry but does not claim that a private authored commit is an owner-native apply. The independently attested runtime remains pinned by the existing author and native runtime preflight; historical manifests retain their original runtime pins.

## Existing native receipt continuity

Before applying a new cumulative declarative entry, the native runtime reads the canonical session inventory and verifies each previous entry against its retained overlay, source parent, postimage tree, original apply history and completed transaction summary. Session, history, transaction and operation identities must be distinct. Earlier sessions may be marked drifted by the canonical session inventory after a later exact increment; that does not erase their original receipt. The original journal must be independently terminal, the worktree registration must remain unambiguous, and unrelated unresolved native operations are a refusal. Missing or conflicting evidence is not permission to reapply. The existing lifecycle still owns explicit native recovery and checks the prefix again after recovery and before dispatch. A cumulative continuation cannot create a replacement worktree in lieu of the original receipts. Initial standalone preparation continues to use the existing authorized candidate-worktree path.

The read-only `cumulative` observation binds the current entry, package/predecessor digests, verified prefix commits, trees and receipt identities. It grants no replay or remote authority and never establishes CI24, device or release acceptance. Local-only application remains local-only. A failure in the current increment uses native rollback; verified earlier increments are not replayed, discarded or rewritten. Reinvoking the existing lifecycle on an independently proven already-applied current entry selects its existing session, not another apply.

QRE39 will extend owner-host commit and receipt adoption; QRE38 deliberately does not infer owner identity from a matching tree or manufacture an owner receipt. If the owner applies an increment with a different commit identity from a private authoring fixture, the next package must be authored against the actual independently verified predecessor. Historical immutable packages and legacy non-declarative ancestry handling remain separately readable. No cross-source qualification reuse, cumulative remote publication extension, hosted acceptance or owner performance claim follows from the QRE38 source change.

## Execution sequence

The full QRE roadmap remains intact. Complete QRE37, QRE38, QRE39, QRE40, QRE41, QRE42, QRE43, QRE29, QRE30, QRE31, QRE32, QRE33, QRE34, QRE44, QRE35, QRE45, QRE46, QRE36. The ledger's latest append reflects this sequence while retaining its complete historical prefix. Each increment and independent acceptance remain separately accountable.
