# Batch E — Declarative native project packages (M21–M24)

Baseline: PR #61 merged at `523afdb324a1c9ff13ee21694ca770588a4657b2`, tree `5716d52e687a1b3370ec4b9cd78fdcba17d4a30f`; PR head `d09470be050051c5cd78af9a1f2899702e58e558` passed required CI and CI24 run 46578460870. This candidate extends the shared Launcher; the already qualified v3 native Launcher delivers Batch E itself. It does not reinstate Ordenators or promote a canonical Showcase.

| Milestone | Implementation |
|---|---|
| M21 | `devtool.launcher-data.v2`: a pure ZIP with no executable entrypoint; one independently trusted shared Launcher 4.1.0 interprets it. |
| M22 | Strict per-entry validation profile, explicit bounded local pytest selectors, dependency checks and reviewed hosted placement. Native plan generated from typed data, never arbitrary command strings. |
| M23 | Private disposable Showcase v3 reference package, exact source/runtime binding and real native apply, status, resume, adoption and replay refusal. Canonical Showcase v2 remains unchanged. |
| M24 | `devtool.launcher_v4_author`: deterministic creation from an exact reviewed committed direct-child delta; explicit independently pinned configuration and predecessor; complete postimage proof. |

## Authoring and validation

Use a clean, named feature checkout at the reviewed source successor and an independent clean native runtime. The config schema `devtool.launcher-author.v1` requires the exact repository, branch, base branch, base and post commit/tree, runtime commit/tree, project, roadmap, entry, milestone, native artifact name, commit message, PR title/body, and validation profile. Unsupported deletions, mode transitions, nonregular Git objects, omitted changed test coverage, history replacement and unsafe package members refuse. The author never installs, applies, pushes or qualifies anything. For cumulative authoring retain the independent prior digest and add `--predecessor OLD.zip --predecessor-sha256 REVIEWED_SHA256`.

```sh
python3 -B -m devtool.launcher_v4_author \
  --repo REVIEWED_FEATURE --runtime REVIEWED_RUNTIME \
  --config REVIEWED_CONFIG.json --config-sha256 REVIEWED_CONFIG_SHA256 \
  --output NEW_PROJECT.zip
```

The validation profile contains exactly `schema` (`devtool.launcher-validation-profile.v1`), `dependencies` (reviewed import names, including pytest), `local_pytest` (mandatory test module/function/class selectors), `hosted_pytest` (full test modules), and `hosted_provider` (`none` or `devtool-ci24-v1`). It compiles a single mandatory rollback-safe native test command `python3 -B -m pytest -x -q ...`. Dependencies are checked, never installed by package configuration. Package-supplied environment, shell orchestration, arbitrary commands, approval, optional validation and hook scripts are not permitted by this version. Existing v1 native plan packages remain supported unchanged.

Hosted deferral is currently available only for `Mikeyphw/devtool` with the exact reviewed full-collection CI24 workflow and runner blobs. Each changed test module must be fully covered either locally or by that provider. Required local smoke/security cases stay local. An approved remote delivery of a package with hosted deferral requires explicit `--ci24`. The existing CI24 workflow collects the full suite, including the locally selected cases. It does not infer PASS from the package or reuse evidence for a changed source. Other repositories must use the local profile with no deferrals until a separately reviewed provider adapter exists; this is not a generic cross-repository CI24 implementation.

## Shared recovery and native delivery

All actions use the independently trusted shared executable and exact `--package`, `--sha256`, `--repo`, `--runtime`, `--runtime-commit`, `--runtime-tree` pins. Inspect/check/policy and recovery-plan are read-only. After interruption, use `recovery-plan`, then `recover --approve-recovery` after reviewing the result. The v2 recovery adapter locates the original retained native scaffold by exact operation ID, verifies its payload and validation contract, checks the single dead RUN and canonical cleanup receipt roster, and delegates reconciliation to native authority with an exact plan digest. It does not edit native state files, infer absent effects, or authorize replay. Missing evidence, unknown/live owner, unrelated activity, changed plan or mismatched source refuses. Apply a new transaction only after the native recovery boundary is clear at the original base. If the exact commit already exists, `adopt --approve-recovery` finds the canonical native history artifact and adopts or returns the matching session; never reapply the committed operation. Existing v1 manual original-artifact recovery remains supported.

`apply --approve-apply` uses the existing native engine and returns the exact session. `deliver --session-id ID --approve-remote --ci24` retains native PR and CI tracking, with no manual hosted dispatch, merge or release grant. `status` and `resume` with the exact session remain read-only. Installation of shared 4.1.0 is separately reviewed and authorized. Existing native v3 and data v1 packages, receipts and historical source remain preserved. Batch F governs consumer migration and duplicate retirement; Batch G governs final promotion.

## Qualification

`tests/test_launcher_v4_declarative.py` verifies deterministic standalone/cumulative authoring, unsafe configuration rejection, exact provider pins, real dead preallocation RUN recovery, missing/tampered proof refusal, plan-digest scope, and an actual private reference lifecycle. Keep the real full-package lifecycle and heavy historical native integration in agent/hosted coverage; use the selected inexpensive tests for owner Termux apply. No local Gradle. Host, device, installation/promotion, hosted and release acceptance remain distinct.
