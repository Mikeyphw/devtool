# M42 — Workflow details inside the existing M6 frame

## Source and boundaries

Base: authenticated merged PR #69, `e15c48c7690ad49f1a396f98b47b839d40da84fd`, tree `146c641b300e2a6caaf1fbcd05258f9f64b4f083`. This is a private cumulative Batch L milestone, not an installation or delivery. No new provider, CLI flags, scheduler, Live owner, alternate screen, workspace launch or mutation authority.

- `delivery_rich.NativeRichMonitor` adapts already admitted run, job, step, identity and explicit job-log observations to `m6_live.WorkflowDetail`. Both the focused native pages and workflow detail pages use `build_live_view` and its common bounded compact frame. The standalone workspace remains supported but is no longer entered by this monitor.
- Run and job context, native CI status, selection, bounded physical rows, and sticky controls stay in the original M6 frame. Provider success is not native qualification. All native data remains read-only and sanitized; explicit native provider GETs, exact identity checks, revocation and request generation stay in the foreground observer.
- The shared `FocusViewport` replaces detail-specific cursor history. Reflow preserves source positions and supports start/end, forward/backward and exact selected-row reveal. Input handlers move only displayed local state; no renderer/provider call on keyboard scroll. Back and explicit page keys retain their existing authorization boundaries.
- Reuse the exact private two-file terminal-framing repair `f238c70af4117a513cb919fc7b172f3c9d63550c` (`DT-20261204-LIFECYCLE-TERMINAL-RESULT-FRAMING`): a terminal-only newline after Rich cleanup separates cursor restoration from a strict structured result. The original parser, machine streams, native exit codes, and terminal ownership remain unchanged. Source repair is locally reverified; consumer rebinding and consolidated delivery/owner acceptance remain pending.

## Evidence

Real PTY navigation exercises the same Live object and input worker from the run roster through jobs, steps, identity and explicitly bound logs, including resizing and detach/terminal restoration. Unit tests reject alternate workspace renderer entry, check physical geometry, native status independence, full source line coverage and no implicit read on scrolling. The framing test exercises strict unmodified JSON decoding at exits 0, 2, and 7 (reproduced against the unpatched source first).

M43 owns automatic/single-flight detail refresh, stable contextual caches and stale-observation diagnostics; M44 owns CI24/credential/evidence convergence. Full source and final package qualification are required at the final Batch L boundary. No physical device/release claim.
