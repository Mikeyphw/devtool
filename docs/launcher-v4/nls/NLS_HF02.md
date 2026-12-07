# NLS-HF02 — targeted owner validation and committed receipt reuse

Cumulative replacement for unapplied NLS-HF01, rooted directly at merged
PR #77. All HF01 source changes and regression assertions remain included.
The owner has reported no HF01 application; do not reset, delete, or replay
an unresolved owner transaction. Native preflight remains authoritative.

## Placement

Use `python -m devtool.launcher_v4_plan --targeted` with explicit
`--mandatory PATH::FUNCTION` and `--local-reason PATH::FUNCTION REASON`
for each selector. The local budget is a ceiling, not a quota. A changed
module is not automatically promoted to local execution. A statically
verified function/method selector may expand only to its parametrized
cases; pytest itself must still collect and execute it. Invalid selectors,
missing reasons, provider drift, and missing required dependencies refuse.
The historical whole-module planning route remains compatible.

The unchanged, source-pinned Devtool CI24 workflow owns the full committed
pytest module inventory including all changed tests and the remaining cases
of locally selected modules. Hosted acceptance stays pending until an
exact-source receipt verifies it. No Gradle runs locally. Native transaction,
rollback, clean-source, artifact integrity, and commit guards are unchanged.

The HF02 first-apply local selection is deliberately limited to:

| Selector | Immediate local reason |
|---|---|
| `tests/test_nls04_merge_result.py::test_result_refuses_unsafe_or_absent_channel` | Verify portable channel mode and unsafe output refusal under both umasks. |
| `tests/test_launcher_v4_declarative.py::test_hosted_placement_exact_provider` | Verify the exact source-pinned CI24 ownership and provider-drift refusal. |
| `tests/test_launcher_v4_plan.py::test_targeted_placement_preserves_complete_hosted_roster` | Verify exact selector selection, rollback policy and complete hosted assignment. |

The expensive HF01 native-failure, deletion and nested lifecycle simulations
remain in agent source qualification and hosted CI24. Native application
itself still executes its own exact integrity/transaction checks. The first
application runs the published preimage runtime, which already supports
these profile-v1 exact selectors; the improved summary and bulk preflight
are available after installing the HF02 successor runtime.

## Continuation and presentation

The native read-only plan retains exact local argv, selector count, hosted
module count and roster digest. Its terminal projection announces required
local work before mutation, distinguishing a clean verified committed route.
For a clean exact committed postimage, the original native session or
verified committed history plus exact native artifact validation policy
owns continuation/adoption. No local validation process is replayed just
because remote delivery or CI observation is selected later. Test-only
Python dependency checks are required for fresh or ambiguous application,
not for continuation of a verified committed operation. All later native
remote policy/source/receipt checks remain in force. A changed source,
artifact, validation configuration, ambiguous evidence or rollback cannot
qualify another application from the old receipt. No new cross-transaction
cache or independent permission authority is introduced.

Large declared module rosters use one bounded immutable Git tree query;
missing, deleted and nonregular entries continue to refuse. All provider
pins and native plan semantics are unchanged. Separate source, owner native,
CI24, physical-device and release qualification remains mandatory.
