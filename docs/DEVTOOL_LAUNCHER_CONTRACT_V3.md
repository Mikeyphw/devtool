# Devtool Python/Rich Launcher Contract v3.1

**Source implementation (non-release).** Devtool is the sole authority for CLI semantics, overlay validation, transactions/rollback, DAG planning, capability and host eligibility, durable delivery sessions, required CI, artifacts and recovery. The launcher is only an exact-source bootstrap, stage/approval coordinator, and result renderer.

## Architecture

This is the retained v3 compatibility contract. **New project packages use the shared [Launcher V4 declarative author](launcher-v4/BATCH_E.md)**. The v3 builder is reserved for exact historical reproduction or separately reviewed legacy runtime bootstrap. Existing immutable v3 packages retain their original native operation grammar and source/runtime pins. Generated `.pyz` files include only a small `__main__.py`, one immutable `manifest.json`, and the source-pinned payload. They do **not** bundle another Devtool, GitHub client, scheduler, overlay engine or copied launcher runtime. Each package binds the target origin/branch/HEAD/tree, every committed modify-preimage blob, payload SHA256, and **Devtool's full HEAD/tree, native CLI schema blob and shared v3 module blob**.

Before any module import, the bootstrap checks Devtool's exact pinned HEAD and tree with Git replacement objects disabled. The v3 module then verifies selected worktree/origin/cleanliness, committed schema and module blobs, imported module path and the native CLI contract. The target and runtime execution worktrees are separated by the exact-runtime resolver before any native overlay mutation. A caller can run the launcher inside its target worktree, including a Devtool worktree; the runtime is resolved to a stable exact pinned checkout or detached cache. Never silently repin an existing immutable package after its commit.

All mutation uses the native `delivery adoption scaffold` -> `validate overlay` -> `apply overlay --yes --commit ... --keep-artifact (with --static-validate only for bounded static packages)` transaction, followed by a fresh source-bound `delivery session start`. `check` itself runs the **native scaffold plus validator** but does not apply the overlay, write Git refs or contact GitHub. Native RUN-V3/LIFE cleanup receipts are preserved and reported, not deleted or reinterpreted as release evidence. Remote push/PR must be requested with `--approve-remote`; required-CI qualification uses the exact committed Devtool policy and session, never guessed workflow names. When the policy is absent, delivery continues with an explicit warning and CI qualification is **skipped**, not passed. If a committed policy exists, non-green required CI returns exit code 3 even when native observation completed successfully.

The optional native paths use *existing* Devtool `plan`, `capabilities`, `overlay recovery-plan`, `artifacts verify --receipt`, `delivery session resume`, `status`, and `report`, without another implementation of those features. Planning is read-only and does not execute a DAG. `diagnose` never automatically rolls back. `verify-artifact` verifies a specific receipt but does not establish signing, production authenticity, or formal release authorization.

## Explicit legacy compatibility authoring

The feature checkout must be an existing, clean **named feature branch DIFFERENT from the intended PR base** (usually `main`), with canonical GitHub `origin`, and `plan.json` must use Devtool S7 schema v1 (bounded `add`/`modify` entries) with a separate matching payload tree. Delete-capable historical or explicitly reviewed bootstrap packages require the separately admitted native deletion contract. Ordinary new deletion deliveries use the shared V4 author.

```zsh
python3 -B -m devtool.launcher_contract_v3 build \
  --reviewed-legacy-runtime "$REVIEWED_RUNTIME_SHA" \
  --repo "$HOME/Code/target-feature" \
  --devtool-repo "$HOME/Code/devtool" \
  --plan "$HOME/storage/downloads/plan.json" \
  --payload "$HOME/storage/downloads/feature-payload" \
  --output "$HOME/storage/downloads/FEATURE_V3.pyz" \
  --name feature-v3 \
  --commit-message 'feat: introduce reviewed feature' \
  --pr-title 'Introduce reviewed feature'
```

Set `REVIEWED_RUNTIME_SHA` to the independently reviewed full runtime commit, not an automatically selected HEAD. For historical reproduction, replace that option with `--reproduce-sha256` and the independently recorded original archive digest. The new bytes must match exactly before publication; a missing or conflicting selection refuses before source processing. These options do not grant qualification or execution permission.

The output is exclusively created (`O_EXCL`) outside both target and runtime; it refuses overwrites, wrong source/remote, missing preimages, symlink traversal, unreviewed add/modify, and oversized/extra ZIP members. Archive SHA256 is an integrity check, **not a signature**.

**Base branch safety:** A PR cannot be opened from `main` into `main`. The
launcher refuses package building when `source.branch == delivery.base` and
refuses legacy base-branch packages during both `check` and `apply` **before**
scaffolding, validation, atomic application, commit, durable session creation
or push. It does not silently rename branches, rewrite a pinned manifest, reset
`main`, or create a hidden worktree. Prepare a clean named feature checkout and
build a **new declarative package** with the V4 forward author and that branch explicitly source-pinned.
Existing legacy packages remain inspectable, and committed sessions remain
available for read-only status/report/recovery. An already committed
base-branch overlay must **not** be reapplied. Native delivery refuses pushing
from the PR base; recovery requires selecting a feature branch for the existing
commit and starting a **new source-bound delivery session**. Never claim the
original session's head binding survives a branch move.

## One-command operation (v3.1)

Run from anywhere **inside the exact target Git worktree**. No `--repo` or
`--devtool-repo` is required in the normal case. The ZIP bootstrap verifies
its target origin/branch from Git and finds a clean Devtool checkout at the
manifest's pinned SHA/tree/module; it may create a private detached runtime.
If autodiscovery cannot prove the origin or there is ambiguity, it refuses.
`DEVTOOL_REPO=~/Code/devtool` or explicit `--devtool-repo` is a supported override.

```zsh
cd "$HOME/Code/target-feature"
pkg="$HOME/storage/downloads/FEATURE_V3.pyz"
python3 -B "$pkg" apply --approve-remote --watch-ci
```

This **one invocation** performs exact preflight and native scaffold/validation,
atomic overlay commit, durable session creation, authorized native push/PR, and
native required-CI observation **when a committed policy exists**. `--approve-remote` is **always explicit**:
without it, `apply` stays local. `--watch-ci` is optional and requires approval;
without it, the local apply/push still occur but CI must be checked later.
If required CI is still non-green, it returns a nonzero exit code and retains
the session; do not replay `apply` after a commit.
For `apply --approve-remote --watch-ci`, **before** native scaffolding,
validation, atomic apply, commit, push or PR, the launcher invokes the
source-bound Devtool `delivery_ci_policy.load_policy` authority **if the policy
exists**. The policy is **optional**. When both the target HEAD and worktree
lack `config/delivery-required-ci.json`, the launcher emits
`LAUNCHER_V3_WARNING REQUIRED_CI_POLICY_ABSENT`, performs all native overlay
validation, apply/commit and explicitly authorized push/PR normally, and skips
formal required-CI observation with `REQUIRED_CI_SKIPPED_NO_POLICY`. Successful
delivery returns 0 but **hosted CI remains NOT QUALIFIED**, even if a separate
GitHub interface shows green checks. The explicit `ci --session-id` command also
warns and skips rather than refusing when the policy is absent.

When a policy exists, it must be *committed, clean and valid*, with exact
required-workflow names and IDs matching the origin/base. Tracked-but-deleted,
modified, staged, untracked, symlinked, wrong-repository and invalid policies
continue to refuse before mutation; they are **not** treated as absent. No
workflows are inferred from observed runs, no release qualification is claimed,
and no native validation is bypassed. A policy added after a previous commit
requires a new source-bound session for that new commit; never replay an old
committed overlay or a drifted session.

`inspect`, `check`, `status`, `resume`, `report`, `ci`, `diagnose`, `plan`,
`capabilities`, and `verify-artifact` remain native optional controls. E.g.:

```zsh
python3 -B "$pkg" inspect
python3 -B "$pkg" check
python3 -B "$pkg" apply  # explicitly local-only
python3 -B "$pkg" ci --session-id EXACT_32_CHAR_ID
```

Inside a wrong worktree the bootstrap refuses before importing Devtool.
Explicit `--repo PATH --devtool-repo PATH` remains for remote working
locations, troubleshooting, and machines without standard checkout paths.
Git fast-forward is still conditional on the exact manifest SHA and proof
of ancestry, never forced or rebased.

### Native, non-Textual and colored presentation

Every native Devtool child receives the supported Devtool switches:
`DEVTOOL_EXECUTION_PRESENTATION=plain`, `DEVTOOL_JOB_UI=plain`,
`DEVTOOL_TEXTUAL_APPLY_HOST=0`, and `DEVTOOL_TEXTUAL_EXECUTION_HOST=0`.
The launcher passes Devtool's supported global `--host` flag to every native
Devtool subprocess, including scaffold, validate-overlay, atomic apply, and
session commands. On Termux this explicitly selects native Termux rather
than auto-chroot; it is not an Android Gradle build permission.
Full-mode native delivery relies on the artifact's required validation policy
instead of explicitly passing `--validate`. This preserves the artifact's
`restore`, `build`, and `test` phase selections; a checksum-verified
targeted hook can therefore run without the full repository pipeline.
Static-mode packages retain explicit `--static-validate`, with their
documented bounds. Neither mode bypasses artifact qualification.
Durable delivery operations (`status`, `report`, `ci`, `deliver`, `resume`)
require a real `--session-id` from the native delivery receipt after a
successful commit. Negative parser tests check this requirement while
capturing their expected usage errors; mocked test IDs are not receipts.
The launcher also uses Devtool's supported global `--no-clipboard` CLI flag
for **every** native Devtool subprocess. This disables end-of-run clipboard
prompts and automatic copying even in an interactive Termux terminal. It does
not alter Devtool's atomic application, internal file I/O, Git operations,
or durable evidence receipts. Non-Devtool shell/terminal clipboard behavior is
outside the launcher's scope.

### Failure-only full diagnostic transcript

Each launcher operation creates a private temporary transcript under
`~/.local/state/devtool/launcher-logs/` (directory mode 0700, file 0600).
It records launcher steps and complete stdout/stderr from its actual native
Devtool subprocesses. Machine output is captured *without* truncating long
errors; live subprocess output is forwarded to the operator while being
recorded, not replaced by synthetic status messages. No full-screen Textual
host or clipboard backend is used. Successful runs remove the transcript.

**Only on nonzero exit**, the launcher preserves the log and prints a manual
Termux opt-in suggestion: `termux-clipboard-set < PRIVATE_LOG_PATH`.
It never copies, prompts for clipboard confirmation, or sends a log anywhere
automatically. Review sensitive information before copying/sharing a full
unredacted log. This is separate from native Devtool receipts and does not
turn skipped tests into successful tests. When the private transcript cannot
be created or written, the launcher must not claim a complete log.

This covers test/contract refusals, failed native overlay validation/apply,
and CI failure while running the launcher; previously committed packages
remain immutable and must be rebuilt to inherit the new behavior.
This **selects Devtool's own Rich-capable terminal mode**—the launcher does
not implement a Textual alternative or capture/rewrite live native output.
Launcher status lines use Rich styling on a real terminal; colors are permitted
in native child output only for a real TTY and not when `NO_COLOR`,
`CLICOLOR=0`, or `TERM=dumb` are explicit. Redirected/machine output stays plain.

The immutable bootstrap applies the same presentation environment to the
parent before source-bound module import. Existing v3.0 packages must be
**rebuilt from v3.1**; the old immutable bootstrap cannot silently upgrade.


## Git fetch and fast-forward automation (HF01)

The v3 launcher **automatically aligns source checkouts** without `git pull`,
without setting upstream tracking and without rebasing. If a target feature
checkout is behind the exact manifest HEAD, it fetches only its named remote
branch into `FETCH_HEAD` (and may update remote-tracking metadata), checks that the fetched commit exactly matches the
immutable manifest, checks that the current HEAD is an ancestor, then executes
`git merge --ff-only PINNED_SHA`. Dirty trees, divergent heads, a moved remote,
wrong branch or wrong origin refuse without changing local source. The old
feature branch is never fast-forwarded to `main`. The `--no-auto-ff` flag
disables automatic network fetch and local fast-forward.

For the **Devtool runtime**, it first reuses an existing clean worktree at
the pinned HEAD/tree; if the requested checkout is clean `main`, it may
fast-forward that checkout only to the exact pinned `origin/main`. If the
requested checkout is a separate older feature branch, it is left untouched.
The runtime is instead reused or provisioned as a **detached, exact-pinned
worktree** under `$XDG_STATE_HOME/devtool/launcher-runtimes` (or the standard
private state directory). A missing pinned object is fetched from `origin/main` only when the exact
pinned commit is proven to be an ancestor of the fetched main HEAD and its tree
matches the manifest; moving main never upgrades the launcher source pin.
This private runtime survives the feature commit and remains available to
`status`, `resume`, `deliver` and `ci`. The source checkout is never rewound
while observing those later stages. The operator sees what was fetched, moved
or created; native Git and Devtool remain responsible for transactions.

**Detached-HEAD invariant (HF01):** Only the target worktree is required to
have the manifest's named branch. Clean Devtool *runtime* worktrees (including
cached detached worktrees and explicit detached checkouts) are accepted only
after proving canonical origin, exact SHA/tree, committed module/schema blobs,
correct imported module, and worktree status. The builder likewise accepts a
clean detached Devtool runtime while requiring its target feature branch.
Detached runtimes are never automatically fast-forwarded or switched to a
branch. This also applies when inspecting native delivery sessions after commit.

There is no automatic `git worktree prune`, reset, rebase, forced update, or
change to tracking configuration. A cached runtime that is dirty or no longer
pinned is a hard refusal, never silently cleaned or replaced.

## Acceptance and limitations

- Unit tests: all original v2 safety checks plus v3 runtime/zipapp pins, manifest-only delivery, native DAG/capability/recovery/artifact/resume delegation, non-green CI and full preflight validation.
- Disposable tests must exercise the **installed native Devtool** scaffold/validator/apply/commit and durable session; no `pytest` output is treated as external hosted/device evidence.
- The new source-owned GitHub workflow runs tests on the exact PR head. It does not dispatch other workflows, approve releases, or assert formal external qualification.
- Source-dependent launchers are intentionally *not portable between arbitrary Devtool versions*. After a reviewed Devtool update, rebuild a new package; do not silently repin old packages.
- Delivery module is a Python `-m` entrypoint in v3; `core_cli_schema.json` remains unchanged and native CLI subcommands retain their original owners. A future explicit CLI schema registration may be done with generated surface synchronization when that is beneficial.


## CI watcher timeout supervision (v3.1)

The native delivery registrar uses bounded exponential polling backoff (up to
120 seconds) and GitHub requests/diagnostics can add time per poll. The thin
launcher now reserves those bounded components in its **outer watchdog**, not
just `checks * interval`. The native `delivery session ci` command retains
full ownership of required-check policy, workflow identities, failure states,
CI evidence, and durable session receipts. The launcher accepts 1–60 checks,
matching native Devtool, and 1–120 seconds as the initial interval.

A timeout or interrupted observation is **not** a hosted CI success. After a
committed apply, use the same durable session ID and native `delivery session
ci` (or a rebuilt source-bound launcher `ci`) instead of reapplying an overlay.
Older immutable launcher packages are never repinned or rewritten; this fix
becomes available to packages built from the reviewed updated Devtool source.

## Targeted validation default (2026-11)

When executable validation is requested without an explicit test/task/profile
selection, Devtool uses its existing affected-file and native test-selection
facilities. Unresolvable or empty affected scope fails closed; it never
activates whole-project validation implicitly. Embedded required validators
and exact manifest tests/tasks retain their declared authority.

Explicit comprehensive validation can be requested through the existing
`--test-profile full` interface when a repository does not declare a custom
`full` test profile. `validate-all` aggregates validation errors; it does not opt into whole-repository test coverage.
A custom named `full` profile retains its configured semantics. In the
interactive menu, choose **Full configured validation** deliberately.

The launcher schema's `delivery_validation_mode: full` indicates *executable*
validation, not comprehensive test coverage. Bounded static validation is a
separate execution mode. Neither mode disables native source/payload checks,
required artifact validators, atomic transaction validation or CI policy.

## Launcher v3.2.1 — bounded larger source files

Native delivery retains the exact source/origin/HEAD/tree/blobs, SHA-256 payload
inventory, 48-file ceiling, executable validation, 6 MiB **aggregate source**
budget and independent hook-metadata limits. A **single** regular payload is
now allowed up to **5 MiB** (previously 2 MiB), so the generated
`devtool/core_cli_schema.json` (3,982,295 bytes in the pinned M3 tree) can be
included in a single source-pinned overlay. Files larger than 5 MiB, packages
whose combined source payload exceeds 6 MiB, malformed archives and oversized
uncompressed ZIP payload members still fail closed. The ZIP verifier checks
sizes before decompressing members. The native overlay artifact engine retains
its separate archive and source-integrity budgets; this change does not
relax them, alter immutable v1/v2 packages, or grant remote authorization.

The canonical CLI schema remains unchanged by this compatibility milestone.
New CLI option registration (including future `--auth app`) requires a separate
source-pinned overlay, generator/CLI parity validation and exact-HEAD hosted
checks after this native launcher fix is committed.
