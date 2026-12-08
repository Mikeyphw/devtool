# Batch F — forward consumer adoption and duplicate retirement

The owner directs new packages to use the shared Launcher, not to convert old
files. Keep every retained package byte, receipt, PR, session and rollback
version unchanged. This applies across Showcase, Devtool, HookLab, AutoNexus,
BakaSU, AST, MMRL, ObtainX, XBSctl, xdm-xgo and subsequent consumers. Ordinary
new direct-child packages use `devtool.launcher_v4_author` and data schema
`devtool.launcher-data.v2`. The older v3 executable builder remains available
for exact historical reproduction and separately reviewed runtime bootstrap;
it is not the forward project authoring route. NLS09 requires an explicit
independent original archive digest for v3 reproduction, or an exact independently
reviewed runtime commit for legacy bootstrap; neither selection grants execution
authority. See [NLS09](nls/NLS09_LEGACY_RETIREMENT.md). A reviewed two-parent merge
continues to use native reviewed merge delivery; never flatten its history.

## Validation and compatibility

Use the existing typed pytest profile or repository-bound reviewed recipe as
appropriate. Launcher 4.4 adds `devtool.launcher-validation-profile.v3` for
new whole-module unittest validation. The profile has exactly `schema`,
`recipe` (null or an existing repository-bound baseline), `local_unittest`
(regular Python test-module paths), `dependencies`, `local_pytest` (empty),
`hosted_pytest` (empty), and `hosted_provider` (`none`). The native compiler
retains every selected baseline check; additional tests execute fixed
runtime-owned unittest code. Unknown paths, arbitrary command strings,
missing changed-test coverage, empty suites, entirely skipped suites, and
unsupported dependencies refuse. Never replace an existing QA requirement
with a weaker profile. Other runner families require reviewed native adapters;
no arbitrary shell commands or local Gradle are admitted. Existing pytest and
recipe profiles keep their original bytes and minimum runtime requirements.
The new profile requires independently attested Launcher 4.4 or newer within
major 4 and refuses older native runtimes before mutation.

Authoring remains read-only with exact Git source/runtime and config digest
inputs; see Batch E for the supported author command. Historical migration is
optional, private compatibility testing only, not a required consumer step.
New deliveries can start a standalone data registry without importing an old
executable or converting it. A cumulative data successor still requires the
exact predecessor and immutable history checks.

## Complexity and qualification

The author emits current payload bytes, zero embedded Launcher bytes, the
size of an equivalent legacy bootstrap/archive, and the actual data archive
size. Cumulative packages are not compared to a single historical overlay.
Shared Launcher install/rollback, source/native session compatibility and
repository-specific CI24 remain separate gates. The measured savings concern
new project packages; do not claim whole-system latency or owner-host results
from archive metrics. No canonical Showcase promotion, merge, dispatch or
release authority is implied.
