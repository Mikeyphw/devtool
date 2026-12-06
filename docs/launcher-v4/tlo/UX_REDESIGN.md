# M6 visual redesign — staged successor

The merged M30–M50 work is the baseline; this is a presentation-only successor.
Device screenshots supplied on 2026-12-05 show duplicate identity, repeated
percentage progress, dense status labels and limited portrait viewport. They are
problem reports, not acceptance evidence for the current merged runtime.

| Milestone | Scope | Source acceptance criteria |
| --- | --- | --- |
| UX01 | Shared visual hierarchy | One concise context; stages first; no duplicated synthetic progress; preserve exact diagnostic access, semantic states and native controls. |
| UX02 | Adaptive viewport | Explicit row budgeting across narrow, portrait, landscape and resized PTYs; persistent controls and selected row visibility. |
| UX03 | Workflows and progress | Readable fixed status cells, abbreviated display names with exact names in details; accurate measured counters and unknown totals. |
| UX04 | Integrated details | Same-frame run/job/step navigation, automatic native refresh, stable selection and predictable arrows. |
| UX05 | Output | Bounded scrolling/filtering and safe capture without loss of original stdout/stderr or interference with prompts. |
| UX06 | Surface consistency | Shared presentation across execution, launcher, overlay, CI and CI24; no additional execution authority. |
| UX07 | Acceptance | Real PTY, keyboard/resize, interruption, color and exact final-package regressions; independent physical Termux acceptance. |

Reuse the existing Rich Live M6 controller, native event/receipt model and
existing input lease. No alternative framework or mutation path. Follow
MILESTONE_EXECUTION_RULES.md for private cumulative recovery and final
consolidated qualification. Stable promotion and hosted/device acceptance remain
separate. Preserve exact provider identities, evidence, full native logs, and
noninteractive machine output. A local source milestone is not an operator
release or a claim of physical-device qualification.

## Private source progress

- UX01: completed and retained with original source/evidence hashes.
- UX02: completed in the existing bounded Rich Live M6 projection. Reserve
  native controls and at least one body row before optional chrome; use a
  frameless compact view when the terminal cannot afford border cells/rows.
  Prefer observed progress and the current command on a short passive view.
  Preserve full source rows, existing navigation, selection and manual log
  anchors when terminal geometry changes. Start the existing Live controller
  with the measured PTY size before the first render. Physically impossible
  one- or two-row viewports show native controls first.
- UX03: bounded live rosters use a fixed-width observed-status column, with
  display-cluster-safe abbreviation of names. Full native names and state are
  available through the existing details/identity routes. Counts cover the
  actual observed roster, not assumed completion of required workflows.
  Render measured progress without synthesizing a denominator or repeating
  an unmeasured activity line for every running row. Static reports retain
  their existing verbose rendering.
- UX04–UX07: pending. Hosted and owner physical-device acceptance remain
  separate from local cumulative operator qualification.

UX03 also closes a reproduced terminal-output race: foreground Rich redraws briefly mask only the console tty echo flags, retaining queued native input and restoring the original echo flags before native prompts or child I/O. A real PTY regression injects a line between the bytes of a multibyte event icon and verifies strict UTF-8, retained input, normal prompt echo and terminal restoration after an exception.
