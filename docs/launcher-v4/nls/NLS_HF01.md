# NLS-HF01 — native failure diagnosis and portable permission fixtures

Base: PR #77 merged at `684591ae5e151a0c441aca161c07c21a0f5c8399`,
exact tree `816e83d526bd16386b788625d6c94a88a9975323`. The earlier owner
RUN `89b75ec4c6764991a28406b86725da6b` failed the shared-directory test
because `mkdir(0755)` under a restrictive umask created a private directory.
The verified rollback was followed by a separate successful owner attempt.
The permission fixture now establishes and asserts the requested mode under
both `022` and `077`; no production security decision is changed.

## Native diagnosis

The existing native lifecycle and exact `diagnose` route may report an
`apply_failure` object for the matching package preimage. It binds the
original RUN and retained scaffold to its native history, archived
transaction, and canonical test receipt (including the isolated validation
worktree identity). A fixed vocabulary describes the first failing child.
Test counts come from the canonical receipt; a single test name can be
observed from a bounded original log only when the test is present in the
reviewed selected source. Its dynamic parameter and exception text are not
copied. The log digest is an observation, not an authenticated testcase
receipt. Missing or inconsistent evidence fails closed. No unrelated log
content or credentials are returned.

Historical rollback and current verified restoration are separate facts.
The diagnosis preserves original failure identity after owner edits, while
current readiness becomes false. `retry_preflight_ready` is a read-only
snapshot, not a permission decision. `retry_authorized` is always false;
existing native recovery and apply gates still own all mutations. Fresh
failure observation uses the before-dispatch RUN set; it does not substitute
an earlier failure for a new refused dispatch. Neither diagnosis nor
projection starts a new transaction or replays a completed operation.

## Acceptance boundaries

P01–P08 retain independent source, exact package, runner compatibility,
owner/native, hosted CI/CI24 and device/release evidence. A private candidate
or a source-checked failure observation is not permission to install,
apply, deliver, merge, retry or publish shared governance.
