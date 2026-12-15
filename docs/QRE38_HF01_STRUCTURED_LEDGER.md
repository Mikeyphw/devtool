# QRE38-HF01 — structured native milestone ledger

The existing milestone ledger remains the sole tracked roadmap inventory. A v2 reader extends v1 with an immutable migration reference and append-only `roadmap_events`. The v1 `records` layout is unchanged. There is no second editable roadmap or acceptance engine.

## Migration and trust boundary

A migration retains the exact previous v1 blob at `docs/qualification-history/ledgers/<sha256>.json`, with its exact record count and a content-addressed review reference. It must append a native milestone record. Review references reside under `docs/qualification-history/roadmap/` and bind a canonical SHA-256 of the entire reviewed event or migration subject. Requirement sources and source evidence use content-addressed `.source.txt` paths. The native preimage, proposed payload, commit path, and committed Git views all check these bytes. A review reference is an integrity link, not a self-issued approval, signature, producer enrollment, or qualification receipt. Independent admission of the compatible v2 reader and actual migration remains required before owner-side deployment. Existing v1 repositories do not need to migrate. The legacy reader is intentionally not given permission to interpret a v2 document.

## Structured event types

`DEFINE` supplies family, priority, owner order, exact requirement references and typed dependencies. `AMEND` binds the preceding definition digest and explicitly records every changed or retired dependency. `ALIAS` cannot collide with native milestone IDs or another alias. `SUPERSEDE` retains requirement bytes and every required dependency, with no weaker source prerequisite. `OBSERVE` records a bounded non-acceptance observation. `CREDIT` links exactly equal requirements with matching native regression-source inventory; it is not shared qualification credit. Every event has its own ID, review reference, rationale and native record anchor. Source and acceptance states remain separate. Cycles, missing dependencies, inconsistent aliases, stale amendments and incompatible histories refuse.

The source plan distinguishes implementation, integration, qualification, external acceptance and advisory dependency edges. An unknown legacy definition or external prerequisite remains blocked. The plan never asserts execution or acceptance authority. Read-only inspection uses an exact full commit SHA through the existing ledger interface:

```sh
python3 -m devtool.milestone_ledger --repo /path/to/repo --base <exact-commit-sha> --plan
```

`ready` is an advisory, ordered source-planning inventory. The historical `legacy_next` is preserved and a single `next` is projected only if exactly one candidate is ready. All pending milestones remain visible. The existing native package preflight and pre/post-commit gate call the same reader; reviewed successor continuity rejects dropped or conflicting structured events. Ordinary rollback continues to use existing native transactions. Explicit conflict resolution and the actual independent lane/campaign/integration machinery belong to HF02–HF06, not this reader.

## Qualification limits

Real Git and native gate fixtures test both v1 and v2, migration, append, committed readback and refusal. They do not constitute owner-side reader admission, native operator packaging, hosted CI, or actual deployment. Do not migrate the live ledger until the exact reader has been independently admitted. No migration is automatically executed by this source change.
