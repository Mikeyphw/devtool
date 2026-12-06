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
- UX04: implemented in the existing foreground CI monitor. Run, job, step
  roster and step-detail navigation now retains bounded parent viewports;
  reopening the same job preserves its selected step. Right/Enter opens a
  roster child deliberately; Up/Down selects or scrolls; Left/Backspace
  returns. Details and identity remain in the existing Rich Live frame.
  Native observation refresh preserves selection using exact run/attempt,
  job ID and step number, even after a rename, reorder or resize. Missing
  records revoke the child context and return to a safe parent roster;
  mismatched run/attempt/job membership is refused, retaining the last
  verified cache with stale diagnostics. Run-only identity is available
  without jobs; step identity includes its exact number and name. Existing
  bounded single-flight reads, cancellation and terminal ownership remain
  unchanged. No additional polling engine or mutation authority is added.
  Job logs remain explicit native job-log reads, not inferred step logs.
  Source milestone only; consolidated package qualification remains at UX07.
- UX05: implemented in the existing overlay and CI Rich Live projections
  and saved native-log inspector. Up/Down scroll one wrapped row; [ and ]
  page; g/G select the retained bounds and tail. In log views,
  `/` opens a bounded literal case-insensitive filter; Enter applies, Esc
  cancels and Ctrl+U clears the draft. Filtering uses retained, sanitized
  display lines only; counts identify retained matches, not complete native
  log coverage. The input lease and native prompts retain priority; no extra
  log fetch or execution authority is introduced. Home paths under Termux's
  canonical and user-0 roots display as `~` in the affected human views,
  including manual transcript commands with safe shell expansion. Original
  native stdout/stderr, saved logs, machine output and identity paths remain
  exact. Full carrier and physical-device acceptance remain separate.
- UX06: shared display-only status vocabulary across Rich Live execution,
  overlay, CI/CI24, workflow/job views, operator summaries and Textual job
  stages. Observed, completed-without-conclusion, skipped and verified-only
  records do not imply PASS. Pending provider rows cannot inherit stale
  success conclusions; native required-check and exact CI24 receipt gates
  remain independent. Consistent terminal failure styles, bounded status
  rows and home-path presentation preserve exact machine data. Passive
  execution and overlay views retain native input and advertise no inactive
  navigation controls. Textual stage lists clear stale rows and preserve
  exact native labels in the underlying snapshot. The pinned shared launcher
  runtime is not replaced by this private source milestone.
- UX07: confine ordinary pipe-captured native command and hook output to
  the existing foreground frame, including scheduler-owned workers and verbose
  children under an admitted passive owner. Reserve recent-output rows even
  when stage rosters are long; keep full native logs and exit codes independent
  of the bounded display. Validation and lifecycle notices use the same frame
  rather than duplicate standalone prints. A real tty consumer still receives
  exclusive native handoff; explicit plain/machine modes are unchanged.
  Independent physical-device and hosted acceptance remain separate.

UX03 also closes a reproduced terminal-output race: foreground Rich redraws briefly mask only the console tty echo flags, retaining queued native input and restoring the original echo flags before native prompts or child I/O. A real PTY regression injects a line between the bytes of a multibyte event icon and verifies strict UTF-8, retained input, normal prompt echo and terminal restoration after an exception.
