# QRE35 — Consumer workflow integration

Status: **local implementation; existing hosted evidence inspected; new hosted
activation and historical omission not qualified**. This is cumulative on
QRE29–QRE31. No remote write, PR or dispatch was performed.

## Execution contract

The versioned `config/devtool-consumer-qualification.json` must be present in
the exact prior base and unchanged in the candidate. The independent Devtool
runtime verifies the provider repository ID, commit/tree and parent identities,
base ref, active workflow ID/path/name, and pinned producer/workflow input
closure. Native dynamic Python impact producers keep deciding applicable
consumer tests. They run without a GitHub API token. QRE35 independently checks
the plan digest, gate graph, matrix case roster and accepted deferrals, and emits
the existing workflow's actual job/matrix outputs, not just a recommendation.
The graph helpers permit exact cross-repository prerequisites and invalidate
downstream affected scopes without changing unrelated workstreams.

The HookLab migration retains its current visual, instrumentation, settings
performance, adaptive matrix, and CI24 raw evidence verifiers. The new observer
runs after the existing native aggregate, recomputes the native plan, checks
the original aggregate receipt and independently inventories the exact
GitHub run and attempt, source, workflow, job IDs, expected job states and
mandatory steps. In-run observation is provisional: it requires the expected
aggregate job to be running. Final completed-run observation is separate; neither
observation grants release, physical-device or visual approval.

Ordinary push CI24 remains manual-deferred when the consumer explicitly
declares this scope. It never becomes a PASS by omission. First enrollment,
changes to reviewed producer inputs, manual dispatch and partial reruns retain
the existing workflow path. A priority-only adaptive case whose empty
remaining-phase job roster has not been independently observed also retains the
native workflow. Other adapter failures fail closed.

QRE19 remains the native historical artifact acquisition/materialization
authority; QRE34 provides authenticated-origin history discovery and QRE33
compatibility decisions. The adapter exposes these routes without introducing
a parallel registry. The HookLab signed-APK transfer descriptor is supplied
for review; other artifact families retain their existing native transfer
paths. No new cross-run qualification skip is enabled and the current consumer
rerun path is not replaced. Mixed fresh/reused result execution and independently
verified historical omission still require integration and hosted acceptance.

## Existing hosted pilot evidence (read-only, not QRE35 execution)

HookLab repository 1466229536, workflow 425729236, current observed main
`5633af05d9fc4901b07f6f94b9c790f0fc3a462e`, tree
`eeceb3722446d597082a08bc725941805f3ec8d4`. Existing successful run
[48839909133](https://github.com/Mikeyphw/MikeysHookLab/actions/runs/48839909133),
attempt 1. Original impact and aggregate plan bytes matched; the local adapter
reconciled 24 provider job records, matching all seven adaptive case labels,
two priority cases, performed native visual and performance jobs, expected
functional exclusion and manual-deferred CI24. The aggregate receipt's
canonical SHA-256 is
`8eabe04631ca6c50aee1871a71b9b599156d2d1cd6d8590db4c1f236f9fe2dcd`.

Downloaded archives matched these provider-published SHA-256 digests:

| Artifact | ID | SHA-256 |
|---|---:|---|
| Impact plan | 16553072782 | `22c8d23919cfc8c36bb4d2022b57ff1d6d8124ee2b6ff79799a00b44766a90ee` |
| Qualification aggregate | 16555593652 | `9391359c7af4fb7dd8b09abb8542747fa71e366105c8ae8c9243012b79f3f004` |
| Shared signed APK pair | 16553612225 | `3123f93f2056d64027cccc2c94e96b4153a72716cfba6397a81bc03b0b0e61f9` |
| Settings performance comparison | 16556492069 | `1845a9a04d420eba7b1ceb508c236c1bf475d714ee0154be70f55b821aafebf5` |
| API36 compact adaptive case | — | `8c835773f40c86d98e9f368f6b4775006b198e3208bcf018ad3a09604a115a28` |

QRE19's native archive verifier also checked the exact APK acquisition receipt
and both APK member digests. The adaptive and performance archives were digest
checked, not independently re-executed or fully recomputed in this inspection.
The connector's normalized job records lack some raw GitHub identity fields,
so the diagnostic is deliberately not the authoritative live `observe` path.
`tools/qre35/inspect_pilot_evidence.py` reproduces the plan/receipt/roster
diagnostic from local archives, caller-pinned SHA-256s and downloaded job JSON.

Second consumer: scriptexts, repository 1307955853, workflow 317669398,
main `e08bfd65cbbb6ba622c836fd9d44708ba2e41642`, existing successful run
[44005900421](https://github.com/Mikeyphw/scriptexts/actions/runs/44005900421).
Its validate job and five required npm/build/check steps were observed.
No artifact was published by that workflow.

## Adoption

`tools/qre35/prepare_pilot.py` renders a local source-bound overlay from the
exact original workflow Git blob and a supplied immutable Devtool commit.
The original existing workflow bytes must be retrieved from the pinned
predecessor. The operator must use a genuinely published and readable runtime
commit; a private Devtool repository would require separately reviewed
read-only runtime access. The tool never writes remotely. Both original
workflow preimages were successfully rendered and parsed as YAML locally
with a test-only runtime SHA; this is not publication or a live execution.

After reviewed enrollment and runtime publication, qualify a subsequent
unchanged-closure HookLab run and a second-consumer run via actual hosted jobs,
including fresh selected cases, a full CI24 manual run, and refusal scenarios.
Qualify native historical materialization and mixed reused/fresh gates before
enabling omission. Verify the final run conclusion with current provider
metadata. Do not mark this milestone hosted-complete from these local tests.
