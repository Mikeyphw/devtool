# DEVTOOL_UNIFIED_LAUNCHER_V4 — roadmap revision 1

Scope: new architecture program, not a replacement of `docs/DEVTOOL_UNIFIED_ROADMAP.md` or its outstanding promises. This document is a proposed engineering contract within the repository; it does not supersede external governance, grant remote/device/release authority, or modify canonical Showcase. Batch A is evidence and design only; acceptance of the native delivery remains separate.

## Baseline and dependencies

Use `baseline.json`, `inventory.json`, `incident-map.json` and `ARCHITECTURE.md`. The source is the merged controller f5b02e22691c39dd9500de5b766659156336b6c6/tree 4f034b4c04c2a674a5968d06f562463600a7a3d8. PR #56 is separate and remains open/draft on HF06; HF07 has an exact locally reconstructed postimage, not owner-host acceptance. Reconcile the actual integration head and pending HF07 before a later production-code batch; no speculative replay. The roadmap is additive on an independent feature branch. Every successor rechecks the source, active governance, applicable ledgers and native session inventory. Use only the existing normal native Devtool Launcher for delivery; no Ordenator delivery or Showcase executable dependency. A newly built Launcher is not the delivery authority for itself until independently qualified and explicitly selected.

## Milestones

| ID | Batch | Requirement | Acceptance gate |
|---|---|---|---|
| M00 | A | Exact baseline and continuity | Verify committed runtime, reconstructed HF06/HF07 trees, current PR readback, governance pins, representative archives and pending owner sessions separately; no mutation of existing state. |
| M01 | A | Responsibility/complexity and defect inventory | Inventory all tracked Devtool Python and inspected first-party Showcase modules, identify duplication, map ledger references and specify evidence limits; retain unknown paths until independently reviewed. |
| M02 | A | Architecture contract | Define the native/Launcher/data split, ownership and compatibility, security, permissions, qualification and retirement gates. |
| M03 | B | Durable dispatch | Crash after RUN registration before transaction, during registration, after commit and before receipt; reconcile by exact operation identity, no fake terminal receipt or replay. |
| M04 | B | Native arbitration | Lock native mutation scope across package versions, bindings and state-root aliases; canonical repository/worktree/common resources; competing independent process tests. |
| M05 | B | Recovery | Native resume/adopt/rollback/refuse from canonical evidence, idempotency, stale/unknown/active process handling; preserve original receipts. |
| M06 | B | Process identity and cancellation | Restricted procfs, PID reuse, inaccessible identity, live/dead/unknown, signals and cancellation with fail-closed proof. |
| M07 | B | Session/receipt/catalog | ISO timestamps, commit adoption, phase and RUN binding, missing/partial receipt, strict versioned machine results; no false NOT_RUN. |
| M08 | B | Repository recreation continuity | Actual vs historical/optional credential dependencies, authorized policy revision, stale journal reconciliation, non-destructive continuation; stable repository IDs. |
| M09 | C | Runtime selection and attestation | Reuse native M2; preserve exact full inventory and interpreter proof, separate target/runtime, invalidate safely at mutation, no stale compatibility shortcuts. |
| M10 | C | Repository preparation | Origin/numeric identity, missing objects, branch conflicts, dirty tree, separate worktree, guarded fast-forward, existing commit; read-only no writes. |
| M11 | C | Host capabilities | Android/Termux procfs, hardlink API and permission absence, private/shared storage, dependencies, atomicity, interpreter/shell; capability-negative refusal when no equivalent. |
| M12 | C | Public native interfaces | Versioned operation/session/recovery/policy/receipt and runtime APIs; complete strict JSON, no private journal introspection by clients. |
| M13 | C | CI/CI24 and provider observation | One exact repository/PR/HEAD/workflow/attempt/job observer, pagination/retries, canonical separate CI24 evidence, no implicit approval. |
| M14 | D | Versioned data package | Strict schema, trust and compatibility, no arbitrary orchestration commands; standalone and cumulative semantics distinct. |
| M15 | D | Safe package loader | Bounded archive and member sizes, canonical paths, no duplicate/traversal/symlink/extraneous entries, pinned authenticity and integrity. |
| M16 | D | Cumulative registry | Historical payload and identity preservation, explicit authorized transitions, inspect historical routes but no accidental replay. |
| M17 | D | Unified routing | Launcher reads data and delegates existing native verbs, strict exit/approval propagation, no second mutation engine. |
| M18 | D | Rich mobile UI | Startup roadmap/current hotfix, narrow portrait layouts, short paths, one foreground input/Live owner; native Textual stays native; exact operation context. |
| M19 | D | Logging and output | Sanitized private transcript and receipt, strict JSON stdout, diagnostics stderr, actual native exit, Termux toast, manual clipboard fallback only. |
| M20 | D | Installer and bootstrap | Independently trusted shared Launcher, exact compatibility, staged replacement and rollback, old owned executable cleanup, durable state retained. |
| M21 | E | Minimal Ordenator | Identical bounded entrypoint + payload/data/config only; no project-specific delivery Python, native recovery, Git, CI or Rich engine. |
| M22 | E | Declarative configuration | Strict bounded schema; no package-provided downgrade of native security, validation, qualification or approvals. |
| M23 | E | Private Showcase v3 | Reference data-only package independently qualified; immutable canonical v2 unchanged. |
| M24 | E | Authoring simplification | Verified copy or exact predecessor, source-bound payload, data updates, reproducible exact package and native integration tests; no shared edits in ordinary project work. |
| M25 | F | Compatibility | Legacy v3 immutable packages and native ZIP/PYZ semantics preserved; explicit protocol negotiation/refusal, no silent repin. |
| M26 | F | Forward consumer adoption | Every subsequent ordinary project delivery uses the shared deterministic declarative author. Representative real consumer packages and native sessions establish compatibility; no conversion of completed historical deliveries or hunting obsolete source solely to repackage them. Unsupported validation or source shapes require reviewed native support, never downgraded checks. |
| M27 | F | Forward duplicate retirement | Newly authored project data packages contain zero embedded Launcher orchestration. Measure equivalent archive/bootstrap sizes and shared-runtime amortization; preserve old executable formats and pending sessions without republishing or deleting them. |
| M28 | G | Independent qualification | Exact core and Launcher artifacts, actual native lifecycle/fault tests, data package/integrity/installation, applicable host/CI/CI24/device/release separately; no local Gradle. |
| M29 | G | Controlled promotion | Independent final release verification; explicit permission for canonical Showcase/governance publication; immutable archives and continuity. |

## Implementation policy

B and C are prerequisites to removal of operator-side safeguards; D may develop against the versioned interface but cannot promote without B/C coverage. E depends on D; F depends on E; G follows all. Existing W4/HF07 and historical W0–W10 obligations remain unchanged, including native and physical acceptance. Source-confirmed failures, historical reports, local repairs, owner-host execution and hosted acceptance are separate states. `incident-map.json` is a routing inventory, not a bug closure or release register; revisit its tentative entries and inspect the full pinned ledgers at each relevant milestone. Baseline inspection and tests do not establish acceptance of a different source.

## Completion

Require one authoritative native lifecycle and recovery service; one shared Launcher implementation; zero project-package orchestration engines; no reduction of necessary safeguards; preserved historical payloads and evidence; actual measured total-system complexity reduction. Record explicit permission decisions and independent acceptance evidence. The proposed Launcher version is v4.0.0, not a release declaration. All milestones B–G are pending here. Batch A artifacts are locally auditable; actual owner native apply, PR, CI, CI24 and release remain separate.

## Batch E candidate (M21–M24)

PR #61 merged Batch D at `523afdb324a1c9ff13ee21694ca770588a4657b2`, tree `5716d52e687a1b3370ec4b9cd78fdcba17d4a30f`; required CI and CI24 run 46578460870 passed on its exact head. Owner-directed Batch E uses a data-only native Launcher package instead of the deprecated minimal Ordenator. See [BATCH_E.md](BATCH_E.md) for strict declarative authoring, scoped native recovery, test-placement policy and private Showcase v3. This candidate is not a receipt of its own owner-host, hosted, device or release acceptance.

## Reviewed merge delivery (Batch E follow-up)

The direct-child overlay author remains deliberately strict. For an independently
reviewed upstream integration that requires two parents, use the native
[reviewed merge delivery route](MERGE_DELIVERY.md). It preserves the original
Git graph and existing delivery sessions, approval and CI authority; it does not
change ordinary data packages or legacy overlay semantics. Owner delivery and
hosted acceptance remain separate.

## Batch F — forward adoption (owner-directed scope)

See [BATCH_F.md](BATCH_F.md). Historical archives, their exact digests, native
sessions, and qualified receipts remain authoritative for their original
transactions. Batch F's migration gate is representative compatibility plus
prospective authoring, not a historical conversion campaign. Batch G retains
independent installation, hosted, device and release promotion gates.
## Batch G follow-up — M13 historical CI24 reconciliation

The automatic PR observation route accepts an independently verified merged
PR only at its exact original head and branch. The first-attempt run must
predate merge and belong to the PR's repository ID. A genuinely empty embedded
`pull_requests` list is eligible for one authenticated commit-to-PR lookup;
only a unique association matching the exact PR ID, head, base and merge
metadata is accepted. An open PR still requires the embedded association.
Contradictory, malformed, paginated, foreign, stale or closed-unmerged evidence
is refused. Both initial and final reads must agree; all existing exact-attempt
job, archive, source and deterministic shard-roster checks remain mandatory.

Use the repaired committed runtime to observe the **original** clean PR
worktree via `ci24-resume` (saved receipt) or `ci24-track --pr-number N` (unique
exact-head run). The latter is read-only remote adoption, not permission to
start, dispatch or rerun CI. Preserve historical worktree, receipts and
archives. `PASS_CI24_VERIFIED` is not formal release qualification and does not
transfer the historical run's qualification to the new hotfix source.

## Batch J — M36 private milestone

Batch I merged through PR #67. The [M36 controller checkpoint](tlo/M36_LIVE_CONTROLLER.md)
converges the native inline execution, overlay and CI terminal owners. Follow
[the staged execution rule](tlo/MILESTONE_EXECUTION_RULES.md) and
[the cumulative progress record](tlo/roadmap-progress.json). M37 restores measured native telemetry and bounded inspection through the same controller;
see [M37 telemetry checkpoint](tlo/M37_EXECUTION_TELEMETRY.md). M38 has a [private navigation checkpoint](tlo/M38_NAVIGATION.md); final
consolidated Batch J qualification and delivery remain pending.

## Native Lifecycle Stabilization (NLS)

Following merged UX01–UX07 (PR #76), NLS is one cumulative stabilization batch
under the existing [staged execution rule](tlo/MILESTONE_EXECUTION_RULES.md).
It is additive to the original M00–M50 and UX01–UX07 inventories.

| Milestone | Scope | Source stage |
|---|---|---|
| NLS01 | [Current bug triage and confirmed native repair](nls/NLS01_TRIAGE.md) | Merged PR #77 |
| NLS02 | [Deletion-capable author, carrier, native proof, transaction and recovery](nls/NLS02_DELETION.md) | Merged PR #77 |
| NLS03 | [Existing guarded merge lane, native DAG/events and postmerge policy](nls/NLS03_MERGE.md) | Merged PR #77 |
| NLS04 | [Installed Ordenator integration with separate merge approval](nls/NLS04_ORDENATOR.md) | Merged PR #77; runner 4.1.4 |
| NLS05 | Consolidated source, exact carrier and fault qualification | Merged PR #77 |
| NLS-HF01 | [Portable permission fixture and native failure diagnostics](nls/NLS_HF01.md) | Local candidate; qualification separate |
| NLS-HF02 | [Targeted owner validation and committed receipt reuse](nls/NLS_HF02.md) | Cumulative successor; qualification separate |
| NLS06 | [Forward consumer adoption](nls/NLS06_CONSUMER_ADOPTION.md) | Private cumulative source stage |
| NLS07 | [Guarded merge and postmerge recovery](nls/NLS07_GUARDED_MERGE.md) | Private cumulative source stage |
| NLS08 | [Host capabilities and portable validation](nls/NLS08_PORTABLE_VALIDATION.md) | Private cumulative source stage |
| NLS09 | [Legacy orchestration retirement](nls/NLS09_LEGACY_RETIREMENT.md) | Private cumulative source stage |
| NLS10 | Consolidated final qualification | Planned |

Keep deletion compatibility admission, source, owner execution, hosted CI/CI24,
physical Termux and controlled merge/provider acceptance independently bound.
Do not imply merge approval from general remote approval. PR #77 merged at
`684591ae5e151a0c441aca161c07c21a0f5c8399`, tree
`816e83d526bd16386b788625d6c94a88a9975323`. The NLS-HF01 successor
retains the original failed owner attempt and the successful retry as
separate evidence. Shared runner qualification and current source acceptance
remain independent.

## EOR cumulative continuation

EOR01–EOR05 are retained predecessors. EOR06 adds opt-in
[guarded merge continuation](MERGE_DELIVERY.md#eor06--opt-in-post-ci-guarded-merge)
with exact-plan approval and separately observed push policy. Source stage
only; cumulative carrier qualification and owner/provider acceptance remain
pending. EOR07 is cross-layer execution identity; the separate interrupted
historical RUN producer-proof obligation remains open.
EOR08 adds centralized read-only log references to `logs list`, preserving
native latest/tail behavior, private historical receipts and bounded root
isolation. EOR09 retains bounded classified stage coverage independently of
chunk digests, records pre-native refusals and reports degraded coverage
explicitly. Full carrier and physical Android acceptance remain separate.
EOR10 introduces the [versioned native refusal taxonomy](../DEVTOOL_IMPROVEMENTS.md#eor10--native-refusal-diagnostics)
and bound diagnostic projection through the forward native adapter, Launcher
and retained log index. Legacy child errors without typed evidence remain coarse;
compatible Ordenator carrier admission and physical acceptance remain pending.
EOR11 centralizes terminal alert policy, channel submission and private
at-most-once claims in the native-owned notification broker. Submission is not
display proof. EOR12 owns Android notification isolation and verified fallback;
carrier admission and final operator/device qualification remain separate.
