# W5 / GA-05 — native fork lifecycle

Candidate baseline: merged PR #78, commit `a90fb57ea802d52b6473347306f57ac07f5ce261`, tree `8ad4bddb078928ef394b70c211e3d87b2b2dfb60`. The earlier W3/W4 acceptance requirements remain independent. A fork relationship or this review is not a permission grant.

## Review, prepare, deliver

Use the existing GA-02 registry with its independently reviewed SHA-256 and exact fork branch source. The registry must enroll both numeric repository/owner identities and their direct `fork_of` edge. For `sync`, the fork needs a scoped base installation; the upstream may be explicitly public/read-only. For `contribute`, the fork needs its head installation and the upstream its base installation. Credentials are acquired only for the particular native capability and never written to the review.

1. `python -m devtool.ga05_fork plan --repo PATH --policy POLICY --sha256 POLICY_DIGEST --feature-branch feature/upstream-review --json` observes the exact enrolled fork and upstream branch/commit/tree, protection and default branch, counts both sides and lists changed paths and overlapping edits. It uses the current named fork branch and the verified upstream default unless explicitly selected. Shallow/replaced/grafted histories, an ambiguous merge base, a dirty checkout, or moved/recreated identities refuse. Diverged histories produce a scratch merge-tree preview with conflict paths; this is not a commit or a conflict-resolution authority. A missing upstream object requires the separate `fetch` operation (`--repo`, `--policy`, `--sha256`, optional `--upstream`, `--fork-branch`, `--upstream-branch`, and explicit `--approve-fetch`). The fetch is scoped read-only HTTPS into private scratch and imports verified bounded objects without changing the owner refs, remotes, index or working tree.
2. For a strictly behind fork, the exact upstream commit is the candidate. Diverged synchronization requires an independently reviewed existing two-parent Git commit with the fork tip first and upstream tip second. Make and review it in a separate worktree, resolving conflicts deliberately; the tool will not resolve or discard fork changes, rebase, reset, or force-update a branch. To contribute, use `--mode contribute`; the exact candidate must contain the reviewed upstream base (an explicitly reviewed subset of the fork is permitted). Repeat `plan` with `--candidate COMMIT --review-only` to obtain the canonical review JSON; save it privately and verify its SHA-256 against the reviewed plan. No write has been granted.
3. `python -m devtool.ga05_fork prepare --repo PATH --review REVIEW --sha256 REVIEW_DIGEST --worktree NEW_PATH --approve-prepare` uses the existing native candidate worktree preflight. The original checkout and other worktrees remain intact. `python -m devtool.ga05_fork start --repo NEW_PATH --review REVIEW --sha256 REVIEW_DIGEST --approve-session` creates or reuses the exact native delivery session. Different reviews for a bound branch or a moved remote base must be reconciled, never replayed as the previous operation.
4. In the prepared worktree, `devtool delivery session status --id SESSION` shows the shared native projection. `devtool delivery session push --id SESSION --auth app` is read-only preview; append `--yes` only after reviewing it. The native App write route creates only the exact feature ref, using an absence lease. No protected/base branch is pushed. `devtool delivery session pr --id SESSION --auth app` previews/reconciles; append `--yes` to approve the exact draft creation. Native intents precede writes and unknown outcomes allow only positive reconciliation, not a second push or POST. Repeated exact observations reuse the original session. Other automation writes are not admitted by this review.
5. Observe the native required CI and the existing independently admitted repository-specific CI24 provider; a provider declaration is not a PASS. Native `delivery session ci` and the existing qualification workflow retain their exact run/source rules. Unsupported or drifted CI24 providers remain unqualified. Native merge-plan/merge is available only for the existing same-repository guarded lane with a matching reviewed receipt, explicit separate merge approval, expected plan digest and any required base-race acknowledgment. Cross-owner contribution PRs remain subject to the upstream's separately authorized merge mechanism; W5 does not expand the native merge write authority or bypass upstream protection.

## Evidence and acceptance

| Promise | Source owner / regression |
|---|---|
| P01 Detect fork/upstream and divergence | `ga05_fork._source_pair`, `_analysis`; actual local Git graphs and provider identity fixtures |
| P02 Review changed paths and conflicts | `_changes`, `_preview`, `inspect`; real merge-tree and conflicted fixtures |
| P03 Guarded synchronization / reviewed preparation | `_verify_candidate`, `prepare`, native merge/source verifier; ordered parent and exact tree fixtures |
| P04 Preserve fork-specific work and other worktrees | `fetch_upstream`, `candidate_worktree`; real before/after refs, original HEAD and worktree checks |
| P05 Durable continuation | Native `delivery_session`, `delivery_github` intents; same-session reuse, uncertain push/POST, positive-only reconciliation |
| P06 Draft PR, CI and distinct merge approval | Native scoped App push/PR, required CI identity, existing CI24 admission and merge lane; split head/base provider fixtures, no new automatic merging |
| P07 Shared presentation | Plain plan, JSON review and existing Rich/Textual common `operator_status`; fork/upstream facts never grant writes |
| P08 Targeted owner tests | Exact local smoke selectors, native transaction validation and complete unchanged hosted roster under HF02 planner; no full local Gradle or nested lifecycle suite imposed on Termux |

These are source/fixture scope promises. Real disposable GitHub App installations, live external fork push/PR, hosted CI24 for the actual consumer, physical Termux and release qualification are distinct pending gates. A native session or fixture result is not a live provider approval.


## W5-HF01 audit repair

The original reviewed merge contract checked ancestry and tree identity but did
not prove preservation of non-conflicting changes. The revised preview compares
all candidate paths to the scratch Git auto-merge tree. A conflict-only resolution
uses the original v1 review. Any extra edited path must be listed explicitly and
exactly using repeated `--resolution-path PATH` arguments during review; v2 binds
the complete list and candidate tree. An old unsafe review refuses new writes;
no old transaction is deleted, automatically replayed or rebound. The primary
source and remote review are rechecked inside the existing native preparation lock.

A successful draft creation now requires both the POST result and independent PR
inventory to establish draft status. An ambiguous result keeps the original
intent for positive reconciliation. Required CI comes only from the exact pinned
target branch policy (including same-repository synchronization), with numeric
repository and PR provenance and actual attempt identity. The reviewed target
and head use independent scoped App credentials when needed. No new remote
write capability is admitted by CI observation.

From the feature worktree, use `devtool delivery session ci --id SESSION --auth app`
then `devtool delivery session report --id SESSION --auth app` for fresh independent
required-CI and native artifact-verifying CI24 qualification. The report does not
dispatch workflows. An admitted same-repository main PR provider can be adopted
read-only; otherwise the report requires a native CI24 receipt for the exact fork
head. An upstream contribution PR number is never interpreted as a fork PR number.
For independently supported head-repository workflows use the existing native CI24
command and separately authorize any dispatch. Unsupported provider/event/source
combinations remain explicitly pending, not falsely green. Tree-equivalent reuse
or metadata-only job success cannot satisfy this exact-source fork acceptance.
Cross-owner merging is not granted. Physical Termux and real scoped App campaign
remain separate external acceptance gates.

The canonical `delivery session report` parser exposes the same explicit
`--auth` choices as `session ci`. Without `--auth app` (and without a legacy
regression request), it remains a saved-session report with no provider call.
With `--auth app` on a fork session it invokes the exact native qualification
and checks the selected worktree before any provider read. The checked-in CORE
surfaces and feature guides are generated from the revised canonical schema.
