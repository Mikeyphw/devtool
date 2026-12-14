# QRE37: duration-aware native validation placement

The existing author-side `python3 -m devtool.launcher_v4_plan` accepts an
optional duration-aware review in targeted mode. No new owner apply flags,
execution timeout, qualification authority, or CI acceptance is introduced.
Existing targeted placement without duration inputs is unchanged.

Mandatory exact function/method selectors and reviewed reasons are supplied
with `--mandatory` and `--local-reason SELECTOR REASON`. Only separately
reviewed optional exact selectors (`--optional` plus a reason) may be deferred.
The bound hosted provider retains its entire module roster, including modules
selected locally. Empty mandatory scope, duplicate or overlapping selectors,
unknown test nodes, provider drift and missing review pins refuse.

## Timing review

Supply `--timing-review FILE --timing-review-sha256 SHA256
--termux-environment-sha256 SHA256` from an independently reviewed input.
The JSON object contains exactly these fields:

- `schema`: `devtool.termux-validation-cost.v1`;
- `repository`: canonical repository identity from native inspection;
- `base`, `post`, `tree`: exact direct-child commit and tree identities;
- `environment_class`: `termux`; `environment_sha256`: independently reviewed
  identity of the intended execution environment;
- `reviewed_at`: UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`), no older than 30 days;
- `startup_collection`: reviewed positive upper bound;
- `selectors`: mapping of exact mandatory/optional selectors to reviewed bounds.

A bound has `upper_ms` (positive integer, at most 86400000), `kind`
(`reviewed-estimate` or `reviewed-observation`), `reference` (bounded printable
provenance), and `evidence_sha256` (a separately reviewed observation digest;
null is permitted only for estimates). Include all parametrizations and setup,
call and teardown costs in the selector upper bound. The fixed startup bound
covers interpreter launch and collection. Timing inputs are advisory reviewed
planning data: the planner binds their exact bytes and source/environment but
cannot independently measure a device or authenticate a referenced external
observation. The reviewer must verify that the observation is current and
applicable; Linux fixture timings are not Termux observations.

## Placement and safety

The default planning ceiling is 60000 ms (`--time-budget-ms`); 30000 ms is the
preferred ceiling. The existing `--local-budget` selector ceiling also applies.
Mandatory nodes are never removed. Unknown mandatory cost or a known mandatory
cost above the ceiling requires a nonempty `--budget-exception` rationale and
retains mandatory nodes without optional expansion. Unknown optional cost means
hosted placement. Otherwise optional nodes are considered by ascending reviewed
upper bound and selector name. Optional expansion is limited to the lesser
of the preferred 30000 ms ceiling and the requested planning ceiling.
Mandatory coverage may exceed the preferred ceiling without an exception,
provided it remains within the requested planning ceiling. This conservative
selection is deterministic, not a guarantee of latency or test value.

The returned `duration_plan` includes the repository, base, postimage and tree, timing digest, bound environment,
known and complete estimated totals, exceptions and every candidate decision.
`candidate_reasons` retains the explicit review reasons; `profile`,
`native_validation`, and `local_argv` continue to express the existing native
execution contract with rollback on validation failure. Retain the review and
plan with author-side evidence. No cost input is a qualification receipt.

The QRE28 owner reported 382.3 seconds for local validation. The retained Linux
fixture is not equivalent to this Termux environment. Exact owner timing and
successor package qualification remain independent obligations.
