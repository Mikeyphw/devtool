# NLS07 — Guarded merge and postmerge recovery

Private cumulative source stage on NLS06, not a new owner operator or live
merge authorization. PR79 remains independent while open. The final NLS10
source, carrier, native, owner, hosted and release gates retain their own scope.

## Native merge authority

The existing `delivery session merge-plan`, `merge`, `merge-status` and
`postmerge` routes and existing one-shot provider mutation remain the only
merge authority. Ordinary remote approval never grants merge approval. An
explicit reviewed plan digest and acknowledgement of the non-atomic base
race remain mandatory. This checkpoint does not enable cross-owner, draft,
queue, bypassing, squash or rebase merges, or authorize CI24 dispatch.

- The automatic lane requires the exact regular committed required-CI policy
  blob to match on the reviewed target base and candidate head. Missing,
  altered or nonregular policies require separate review; a candidate cannot
  lower its own gate. Retain the native worktree/index policy check and recheck
  the local head before and after that load. Fresh plan digests include the
  independently observed numeric PR ID. Old unresolved intents retain their
  original digest and readback-only reconciliation path.
- Both final required-CI and CI24 provider reads (exact inventory and per-run
  GET) recheck PR association, source, branch, repository and attempt. Any
  supplied embedded PR ID, base SHA or repository ID must agree. CI24 requires
  the unique open PR relationship including both refs; ordinary required CI
  retains the existing exact synthetic-merge fallback only for an explicitly
  empty association, not contradictory or missing provenance. Preserve native
  artifact-verifying CI24 and exact required-CI qualification.
- A refusal after the durable merge intent is recorded never authorizes a
  replay. The original unresolved intent and its exact digest remain intact;
  there is no new retry, write, permission or automatic reconciliation lane.
- Independent merge readback rechecks numeric provider identity and local
  source; confirmed native merge evidence cannot be replaced on status,
  approved continuation or postmerge. Preserve original exact ordered parents,
  source tree and current target identity, and the separate source-bound
  push-workflow policy. An external merge observation still does not fabricate
  a native write receipt. A subsequently advanced target remains refused by
  this exact current-target observation lane; historical observation needs its
  own reviewed evidence and cannot imply current-base acceptance.

## Acceptance boundary

Controlled provider fixtures exercise the actual native session journal and
CLI, real Git worktrees, final association drift before and after registration,
confirmed-proof conflicts, lost-response continuation, and real PTY terminal
restoration. Read-only GitHub observations of PR79 show the current provider's
embedded head/base refs, SHAs and repository IDs. They are compatibility
observations, not live merge or independent artifact acceptance evidence for
NLS07. The full consolidated source and exact carrier gates are still pending.
NLS08 will address host capabilities and portable validation, NLS09 legacy
retirement, and NLS10 final consolidated qualification.
