# M33 — Native lifecycle plan and execution graph

Base: merged PR #66 `6067309b1815add2eca8ca53a12264d008c403aa`, tree `bef0a0870bb9dbe6b4bb1c53e6c72a85ff293474`. Batch H hosted checks 31/31 succeeded; CI24 run 46949406185 reports 24/24 plus successful aggregate for exact PR head `e1438bdc1a29ff1096ce2cc76a0814169c40564c`. Artifact inventory observed; binary evidence and physical acceptance remain distinct.

## Implemented boundary

`launcher_v4_lifecycle_graph` adds the `devtool.native-lifecycle-plan.v1` logical graph to the existing native lifecycle diagnostic/result. It contains 29 fixed, reviewed native stages; the existing `ExecutionGraph` validates their dependencies. No package-supplied commands, second scheduler, new transaction journal or fabricated execution event. Node IDs derive from the exact logical source/package/runtime/worktree binding, independently of approval and chosen route. The plan digest additionally covers selected permissions, observations, CI policy, validation placement and conditional route. Local paths in new identity fields are hashed. Native receipts keep their existing authoritative bindings.

`launcher_v4_lifecycle.operate` builds the plan after read-only source/postimage/history, test/dependency, recovery-preview and CI policy verification. It admits the known required permissions before preparation and checks each write boundary. A committed candidate cannot revert to the preimage and replay based on a stale plan. Existing native preparation, recovery, apply, validation, transaction, commit, adoption and remote session authorities still execute the actual operation; the graph describes them, not replaces them. Required CI policy is reviewed from committed source/exact postimage before a remote-approved mutation, then existing native policy preflight remains authoritative before push. Optional absent policy is not CI success. CI24 is an external observation only; no dispatch approval is granted.

| Route | Logical selection | Evidence |
| --- | --- | --- |
| Diagnose / missing target | Snapshot-only, prepare and apply described | Real native preflight leaves worktree registrations and state roots unchanged |
| Apply | Verified preimage and explicit approvals | Existing real native fixture application, validation, commit and bound session |
| Existing committed session | Continue, not apply | Existing native session verified; same session and operation replay false |
| Committed artifact without session | Adopt only with explicit recovery approval | Real isolated committed-artifact adoption; original test journal retained, commit unchanged |
| Interrupted RUN | Native recovery preview then resolve | Real native recovery, fresh apply and no-replay continuation; unapproved recovery leaves original RUN intact |
| Remote approved | Separate required CI/CI24 external nodes | Controlled native push/verification/observation boundary and nonzero return; no actual GitHub mutation or claimed CI PASS |
| Invalid graph, provider, policy, source or permissions | Refuse before applicable mutation | Cycle, missing-node, duplicate/self-edge and actual native refusal tests |

Conditional stages retain their identities. The successful session join requires a selected successful route, never rollback. Native-owned validation and hooks are not independently schedulable graph nodes in M33. Execution reference remains unset until M34 binds the canonical EXO run and actual events.

## Qualification

- `tests/test_tlo_m33_lifecycle_plan.py`: 15 focused cases passed; included in broad regression.
- `tests/test_tlo_m33_lifecycle_routes.py`: 4 real native route cases passed (remote provider controlled only).
- Broad 14-module regression: 416 passed, 9 warnings, zero failures/skips, including existing declarative/shared/reliability interfaces, native CI policy, workflow graph, M31/M32 and actual Textual presentation. Python 3.13.5, Textual 8.2.8 and Rich 15.0.0 from supplied dependency bundle. Real Termux/Zsh, Ruff, remote M33 and physical acceptance are not attested.
- Original H workflow recovery, registration retries, Textual wake-up and test fix unchanged. No owner checkout/session modified, no CI24 dispatch, no release or installed launcher promotion.

M34 will attach canonical EXO event/process/receipt identities and attempt semantics. M35 will integrate eligible validation through the existing scheduler and reconcile actual external observations; include open `DT-20261202-CI-CONDITIONAL-EARLY-STOP` (observed on prior source; recheck current source before repair), not assumed fixed. Final Batch I packaging/qualification follows M35, not this intermediate private recovery milestone.
