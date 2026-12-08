# NLS08 — Host capabilities and portable validation

Private cumulative implementation following NLS06 and NLS07. No new
permission, independent native engine, test-selection exception or owner
installation. PR79 remains independently managed while open.

## Early capability and portable execution

- On a definite fresh preimage or missing candidate, verify the declarative
  test profile and the reviewed hosted provider, then check the executable
  `python3` selected by the native process's PATH before reconstructing the
  postimage or creating a worktree. Relative/missing executable selection,
  an unusable or older-than-3.11 interpreter, malformed response, failed
  startup or a 15-second probe timeout refuse with bounded diagnostics.
- Execute one fixed isolated (`-I -B`) child probe per preflight boundary,
  importing only the reviewed local dependency roster and standard unittest.
  Distinguish absent top-level modules from failed imports (including missing
  transitive dependencies); do not print subprocess output, paths or exception
  details. An empty dependency list still requires a usable interpreter.
  The probe deliberately ignores project/PYTHONPATH and user-site shadowing;
  it is an installed-capability check, not proof of the later test environment
  if project configuration or test imports differ. Actual required tests,
  including their project environment, remain authoritative and may refuse or
  trigger native rollback. No installs, broad test discovery, dependency
  version changes, test command changes, Gradle or new provider are introduced.
- Preserve the independently checked native apply boundary. For an exact
  already-committed, verified ready session/adoption path, do not probe the
  former test environment or rerun the tests; unresolved or ambiguous routes
  still require capability before any preparation/recovery/mutation. Direct
  recipe check/apply now performs the same interpreter gate as the lifecycle
  route. Read-only policy/roster inspection does not start a child.
- Read-only host inventory labels module discovery separately from executable
  import evidence. An optional discovery error is not a positive capability.
  Explicit filesystem probes require a private owned directory and report
  unsupported hardlinks, replacement, durable exclusive publication and
  directory fsync independently; failed capabilities remain negative. Actual
  exclusive publication still requires its existing fsync, inode, digest and
  permission checks. No relaxed publication fallback or device acceptance.

## Validation ownership and acceptance

All existing local selectors, hosted CI24 inventory and receipt binding remain
unchanged. The controlled tests use isolated real Python interpreters, missing
and broken dependency fixtures, strict response and timeout controls, private
filesystem failure fixtures, and the existing real native lifecycle fixture
for pytest and forward unittest. NLS10 still owns consolidated full-source,
exact carrier and native behavioral qualification. Live Termux capability,
consumer execution, provider writes, hosted/device/release acceptance and
any W5 integration remain independently observed gates.
