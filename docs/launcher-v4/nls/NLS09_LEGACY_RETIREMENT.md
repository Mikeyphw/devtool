# NLS09 — Forward retirement of duplicate producer routes

Private cumulative NLS06–NLS09 source stage. Do not delete existing executable
formats, source objects, native RUNs, transactions, sessions, receipts, or
recovery dependencies. PR79 remains independently managed until merged.

## Ownership and active-route audit

| Surface | Forward decision | Compatibility / native owner |
|---|---|---|
| `launcher_v4_author` ordinary committed delta, cumulative successor, reviewed merge and workflow recovery | Canonical declarative producer | Native post-tree proof and bounded validation policy |
| `launcher_v4_carrier_author` | Canonical pinned carrier adapter | Delegates the reviewed builder; no project orchestration engine |
| `launcher_contract_v3 build` / `build_package` | No implicit new-project producer | Exact historical reproduction or separately reviewed legacy bootstrap only |
| `launcher_v4_migrate` | Optional private compatibility conversion, never a prerequisite or automatic fallback | Exact input digest, reviewed direct-child tree and unchanged native recipe |
| `launcher_contract_v3` embedded runtime and `native_delivery_m5` | Retained historical entry points, not new producer routes | Existing immutable v3 and native ZIP/PYZ readers, native apply/rollback/session/CI |
| `launcher_v4_native` flag-only apply/recover/adopt/session routes and unified lifecycle | Retained supported native routes | Same native transaction, adoption, delivery session and CI owners; old carriers still require them |
| `wrapper_launcher` | Retained distinct repository command shims | No overlay or project delivery authority |
| `authoring_metrics` | Read-only byte-size comparison, not a legacy producer | In-memory reference archive only; no historical publication or execution |

The prior v3 author CLI and callable could generate a new v3 executable with
no explicit compatibility selection, and its successful output recommended a
remote apply. The CLI and callable now require exactly one of:

- `--reproduce-sha256` — independently recorded original artifact digest;
  reconstruct the same immutable bytes or refuse before output creation.
- `--reviewed-legacy-runtime` — exact independently reviewed runtime commit;
  verify the clean runtime identity before constructing a legacy bootstrap.

Neither option establishes project qualification or permission to execute,
install, apply, push, merge, or publish. No unqualified remote command is emitted.
Output must remain outside both source and runtime repositories. Native source,
plan, payload, validation, archive verification and exclusive publication guards
remain in force. The existing v3 builder fixture API is covered with explicit
selection; immutable embedded bootstrap generators and runtime CLI behavior are
unchanged. No forced migration or historical repin occurs. Documentation that
previously named v3 the canonical new-package producer now points to V4.

## Acceptance boundaries

Use real Git/CLI tests to check no-selection and conflicting-selection refusals,
invalid and wrong runtime pins, byte-identical reproduction, digest mismatch,
output overlap, existing-output preservation and unchanged historical reader
operation. Exercise current V4 authoring and historical migration without calling
legacy build. Existing native primitive and exact carrier tests remain applicable.
Do not remove legacy runtime or native recovery paths merely because the forward
producer has changed: historical packages still depend on these interfaces.

NLS10 owns final full-source, exact carrier and native lifecycle/fault qualification.
No owner installation, live consumer replay, remote mutation, CI24, physical
Termux, release, or common framework promotion is implied by this source stage.
