# Source-bound workflow recreation

A missing Actions registration and a missing committed workflow are different
conditions. A historical registry entry, old numeric ID, or display name alone
is not permission to restore deleted source or select a new run.

## Reviewed add-only source repair

The native package author accepts `--workflow-recovery REVIEW.json` together
with an independently verified `--workflow-recovery-sha256 SHA256`. Supply the
usual independently pinned `--config` and `--config-sha256`, `--repo`,
`--runtime`, and `--output` arguments. This route uses the existing authoring
config, with `post_commit` and `post_tree` set to null: the native author derives
the exact postimage. The checkout must be a clean reviewed feature-branch base;
no predecessor package can be supplied. The review format is:

- `schema`: `devtool.workflow-recovery-review.v1`.
- `repository`: exact repository identity.
- `source_commit`, `source_tree`: independently reviewed historical Git objects.
- `workflows`: a bounded list of `path`, `blob`, `sha256` triples identifying
  exact committed `.github/workflows/*.yml` or `.yaml` bytes.

Only missing paths with exact reviewed source bytes are added. Existing
identical committed files produce `ALREADY_PRESENT` (no package when all paths
match). Different files, dirty or stale bases, symlinks, ambiguous metadata,
missing source objects and invalid workflow shapes refuse. Replan against a
fresh independently reviewed base after a concurrent commit; do not reuse an
old package or change its pins. The review selects bytes, not arbitrary YAML
templates. Workflow-shape validation is not GitHub's full workflow validator.

The result is a normal declarative native data package with an add-only
inventory, pinned runtime, required tests and derived postimage. Apply and
commit through the normal native Launcher lifecycle. The author itself does
not change the checkout, create a remote workflow, dispatch CI, or qualify a
release. Source restoration on a feature branch is not a guarantee of Actions
registration on the default branch. Fresh qualification is required after a
source change.

## Registration reconciliation

Repository recreation audits saved default-branch Git objects and live content
before attributing a registry gap. When Actions is enabled, it rediscovers
missing source-proven registrations with three bounded waits (0.25, 0.5, 1 s).
Each observation verifies repository/default HEAD identity; already observed
workflow IDs and names must remain stable within the observation. Original and
new IDs are recorded with the exact source blob/path and new repository ID.
Historical source-absent entries remain separate. Deferred enable/disable
intent is recomputed from the final observation, then handled only by the
existing authorized recovery flow.

Ordinary exact workflow lookup retries typed HTTP 404 responses with the same
bounded waits; it never substitutes another numeric ID or retries writes.
Exhaustion is an unresolved missing/inaccessible registration, not CI success.
No permission denial is bypassed and no synthetic run or receipt is created.
