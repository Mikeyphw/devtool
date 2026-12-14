# QRE40 — Dependency-aware qualification preflight

The opt-in `devtool.local-source-dependency-preflight.v2` extends the existing
local source campaign controller, not the hosted CI24 runner or native apply
engine. A separately reviewed, canonical JSON specification pins the controller,
dependency helper, complete exact source/environment review, interpreter aliases,
and a tracked-path roster. Each roster row has `path`, `placement` (`test`,
`gate`, `hosted`) and `requires`, a list of `{kind, name}` declarations. Review
must account for indirect imports, actual child commands, relevant external
reads, workflow and packaging inputs; absence of a declaration is not proof of
independence. The controller derives the local union; hosted-only requirements
never become local installs. The conventional test inventory is checked before
collection and the independently collected complete module roster must match
before running any partition. Unknown local tools and untracked paths refuse.

Supported requirements include actual Python module imports and module CLIs,
fixed safe version invocations of reviewed tools (including Go's `version`,
Node, npm and Ruff), exact Git object availability without replacement or lazy
fetch, Ed25519 backend operation, and same-name editable distribution/module
binding to the actual source checkout. Verify exact executable bytes/modes,
controller and child ABI/interpreter equality, actual signal delivery and
private temporary filesystem execution. Immutable reviewed environment
fingerprints are verified before and after probes. The actual disposable
collection and partition workers independently check path-sensitive history
and editable metadata before starting pytest; their receipts bind the exact
preflight review, source, environment and worker path hash. A wrong editable
installation cannot pass merely because PYTHONPATH imports the correct file.

Use the existing `python -m devtool.qualification_campaign_recovery preflight`
with `--repo`, `--review`, `--review-sha256`, `--preflight-review`, and
`--preflight-review-sha256`. For a reviewed v2 campaign use the same pinned
review in the existing `plan`, `run`, and `verify` actions. The v1 review shape
and default execution behavior remain supported; use exact historical runner
bytes when validating previously pinned historical evidence. A v2 campaign
requires the actual v2 worker receipts; it does not silently upgrade old
receipts or reuse external checkpoints. Reviewed cross-epoch v2 checkpoint
admission and automatic isolated worker provisioning remain QRE41–QRE42 work.
The preflight never installs packages or changes a passing environment's
fingerprint. Provision an independently reviewed worker before using it;
controller-bound editable metadata is a refusal, not an automatic repair.
No Gradle or Termux full-suite execution, source admission, native mutation,
hosted CI24 acceptance, or device/release qualification is granted.
