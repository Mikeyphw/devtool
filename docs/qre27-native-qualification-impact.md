# QRE27 — native qualification impact planning

The native read-only planner evaluates the complete **enrolled source reuse
roster**, using the same admission implementation as the hosted producer. It
never accepts consumer-supplied path filters, gate decisions, policy digests,
run locators, or PASS receipts. This is the planning layer for QRE32, not a
scheduler, workflow skip instruction, or substitute for required CI.

## Interface

From an independently reviewed installed Devtool runtime outside the target
checkout, invoke `devtool-qualification-impact` (or the module
`python -m devtool.qualification_impact`) with:

- `--repo`: local target Git repository containing the exact Git objects;
- `--repository` and `--repository-id`: canonical provider name and numeric ID;
- `--branch`: reviewed target branch;
- `--source`: exact current target commit for a push, or exact provider synthetic
  merge commit for an open same-repository PR;
- `--pr-number`: required to plan an open PR rather than a push.

The GitHub client uses `GH_TOKEN` for authenticated read-only calls. No token
is printed or embedded in the report. The command does not check out source,
run a capsule, dispatch work, mutate a PR, publish artifacts, or grant release
acceptance. A `PLANNED` report exits zero even when fresh work is required;
`REFUSED` exits nonzero. Neither exit code is a qualification verdict.

## Native decisions

1. Authenticate the repository, current branch or open PR, tested Git object,
   exact parent identities and prior-base policy. The base and tested policy,
   pinned workflows and producer must satisfy the existing source reuse review.
2. Recompute each gate's complete reviewed input projection on the preceding
   base and tested source, including committed Git metadata when selected,
   complete recursive inventories, toolchain/dependency pins and graph identity.
   `UNCHANGED` means the reviewed gate input digest is equal, not that the
   entire application is unchanged. `OUTSIDE_REVIEWED_GATE_INPUTS` reports a
   changed tree outside *all enrolled* gate projections; it is not a claim
   about production behavior or gates outside the roster. Incomplete input
   evidence yields `UNKNOWN`; unreviewed policy/workflow changes refuse the
   plan. Policy transition admission remains QRE33.
3. Read the unique exact current provider run and attempt. A pending run yields
   `OBSERVE`. Completed success requires exact job, mandatory steps, archive,
   proof and original execution readback before `CURRENT_EVIDENCE_VERIFIED`.
   A completed failure, invalid proof, ambiguous inventory, unsupported input
   or changed evidence yields `EXECUTE` (fresh validation required, not
   dispatch permission). A current failure is never hidden by history.
4. If no exact run exists, use the same native candidate selection as the
   hosted producer: corresponding-PR evidence for an actual merge, or the
   QRE26 prior-base reviewed historical root for PRs and direct pushes. `REUSE`
   identifies an authenticated **prospective** origin, not an executed current
   job. Unreviewed roots, fresh-only gates, missing or expired artifacts, changed
   fingerprints, revoked origins and unsuccessful intervening executions force
   fresh validation. Before publication the producer still authenticates its
   current run, toolchain, target inputs and any origin independently.
5. Reconcile positive decisions across the entire roster, recheck policy and
   source identity and compute transitive `pending_prerequisites` and
   `fresh_prerequisites`. Qualification-only dependencies do not erase valid
   independent evidence. Reviewed graph execution prerequisites are separately
   enumerated and are not exempted by an input match. Consumer workflow jobs
   outside the enrolled roster are not automatically qualified or skipped.

The report `devtool.qualification-impact-plan.v1` includes source/base commit
and tree, policy/producer/planner identities, per-gate input identities, current
run/proof or historical origin, reasons and dependency closure. The canonical
`plan_sha256` binds the report without that field. It is a readback checksum,
not a signature or authorization token. No other component may use a stored
plan as proof of execution. `qualified`, `dispatch_authorized` and
`skip_authorized` always remain false; the current native observer and aggregate
qualification retain authority. Missing/unsupported policy refuses the whole
roster rather than trusting a candidate's newly enrolled gates.

## Compatibility and boundaries

QRE27 intentionally changes the producer implementation identity because the
hosted and prospective decisions share the same admission function. Consumers
need independently reviewed enrollment of the new producer; QRE26's historical
same-policy/producer boundaries are preserved. No implicit compatibility with
older producer bytes, new root selection authority, dynamic workflow support,
CI24/release reuse or emulator evidence is granted. Automatic scheduling and
policy transitions remain QRE32/QRE33; older historical adoption remains QRE34.
