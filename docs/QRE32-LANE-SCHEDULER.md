# QRE32 local qualification lanes

The personal-use driver is an adapter to the existing workflow wave planner and QRE43 composite reader. It does not replace the graph, partition, or evidence engines. No service or new persistent scheduler database is required.

Use a JSON plan with `max_parallel` (1–8; use 1 on constrained hosts) and `lanes`. Each lane has `id`, `depends_on` (lane IDs), `repo`, `review`, `review_sha256`, `graph`, and `session`. Paths are absolute; the review and graph request are the existing QRE43 files. Keep the same session IDs when resuming interrupted work. Use distinct stores for independent sessions; a shared store requires the exact same session and review to prevent superseding a sibling's recovery history.

```sh
python -m devtool.qualification_lane_scheduler /absolute/plan.json --sha256 SHA256 --dry-run
python -m devtool.qualification_lane_scheduler /absolute/plan.json --sha256 SHA256
```

The plan digest binds the actual lane roster and budget. The driver checks the existing source and review bindings, rejects cycles and missing dependencies, and uses the existing scheduler to create deterministic waves. Closed guest lanes with separate stores may execute together. Declared resource names are exclusive reservations; native or external scopes serialize. A failed lane blocks its descendants, not unrelated ready lanes. Exact closed-session duplicates share verified execution only after their own dependencies pass and the native session is reopened. QRE41 still owns broader effective-input reuse; QRE42 and QRE43 own partition recovery and graph evidence. A new invocation reopens native evidence rather than trusting a scheduler success flag. Ctrl-C stops active child controllers; the same plan/session IDs can be resumed. No new qualification is inferred from a scheduler exit or a previous run's report.

Scope: local process concurrency only, not a machine-wide CPU/RAM quota or a cross-process resource manager. Unknown scope is conservative. No hosted payload omission, release authorization, or merge authorization. Existing external adapters remain subject to their native requirements. A malformed plan or source/review mismatch during preflight refuses the plan rather than attempting partial execution. General hosted omission and aggregate qualification remain separate from the local lane report.

## Interruption and existing hosted reuse integration

Exact-session aliases reopen the native graph and compare the verified report;
no previous process's stdout is credited without reopening the evidence. This
avoids duplicate guest payload execution while still checking runtime/input
bindings, graph journals and retained receipts. A sibling with damaged evidence
is refused, and its dependents remain blocked. The CLI treats SIGTERM like
Ctrl-C and uses the existing graph parent-death binding for abrupt owner loss.
Resume with the unchanged plan and session IDs. No scheduler journal is needed.

Devtool already has six source-only workflow wrappers using `postmerge_ci`
(and separate, more general `source_reuse` / CI24 profile producers). The
existing exact-tree postmerge optimization now has a second verification step:
`postmerge_ci finalize` reopens the exact original provider run, completed test
step and artifact that justified omission, verifies the current checkout and
refuses missing, changed, expired or failed proof. All six wrappers retain their
original job names and run the verifier on the reused path before upload. PR,
manual and fresh push payloads remain unchanged; CI24 continues to run all 24
required shards. The changed workflow files require a new successful original
PR before exact-workflow reuse is eligible. No new generic skip authority is
introduced, and a failed final verification fails the job rather than pretending
fresh execution took place.

This increment connects the practical existing exact-tree hosted reuse path to
final verification; it does **not** implement a new fresh-only provider matrix
or enable changed-tree reuse for legacy CI24. The generic original
`source_reuse.hosted` and `ci24_shard_reuse.produce` are existing separate
producers, and the composite reader remains responsible for verifying enrolled
hosted evidence. Live new-workflow PR/push runs and broader changed-tree hosted
reuse are still unqualified. Provider fixtures are not live hosted runs.
