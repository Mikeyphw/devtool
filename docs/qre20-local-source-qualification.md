# QRE20 — Local source qualification evidence

Scope: independently reviewed generic Python full pytest campaigns, on an isolated
Linux agent with exact source and dependency inputs. No authority to change a
repository, publish remotely, grant source admission, replace hosted CI24, or
install on a device. The environment fingerprint is not an OS sandbox; native
dependencies beyond the enumerated Python/tool roots must be explicitly pinned.
Git submodules, tracked symlinks, unsupported collection entries, and custom or
mixed qualification profiles are refused rather than approximated.

## Operation

1. Use `python -m devtool.local_source_qualification environment --python ABSOLUTE_PYTHON --path ABSOLUTE_TOOL_DIR` (repeat `--path` and, where required, `--extra-input` for independently reviewed dependencies).
2. Independently review exact repository, base/post commit and tree, qualifier,
   runner and observer digests, complete input/environment digest, and partition
   count and timeout. The review schema is defined by `review_model`. The gate is
   exactly `["{python}", "-m", "pytest"]`. Pin canonical JSON bytes. A historical
   timeout, if supplied, must bind the exact same source and preserved log.
3. `plan --repo REPO --output NEW_PRIVATE_DIR --review REVIEW --review-sha256 HASH`
   collects the whole suite in a fresh private checkout. Retain and independently
   review the exact returned plan digest. No test success is inferred.
4. `run` accepts the same four selectors plus `--plan-sha256 HASH`; optionally
   `--partition N`. Completed partitions are not replayed. Explicit
   `--retry-failed` resumes interrupted/time-limited attempts; an ordinary failed
   terminal attempt also requires the exact independently reviewed retry record
   and SHA pin and a single partition. Every attempt remains in the journal.
5. `verify` accepts the same selectors and plan digest. Independent recollection
   and phase, node, JUnit, subtest, file, environment and coverage validation are
   mandatory. A complete result is local evidence only.

The additive `python -m devtool.partitioned_source_qualification` bridge takes
`--repo`, `--output`, `--review`, `--review-sha256`, `--plan-sha256`, and
`--qualifier` (exact committed v1.139 original helper). Its current scope is
recovery of a pinned original generic-Python timeout. It reconstructs the exact
original plan, validates all original prefix gates/logs/executable bindings, and
independently verifies the partition campaign. Pending capability gates remain
pending; the original terminal failure is never replaced by a fake monolithic
pass. The separate evidence schema has no source admission authority. Global
Agent Contracts integration and independent acceptance are required before any
existing mandatory source gate can consume the new route.
