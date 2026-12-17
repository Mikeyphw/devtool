from __future__ import annotations

import re
from pathlib import Path


DESTRUCTIVE_PATTERN = re.compile(
    r"shutil\.rmtree\(|\.unlink\(|os\.remove\(|os\.rmdir\(|rm -rf"
)

# R03B destructive fixed-point classification.  A raw hit is allowed only when
# the owning file is explicitly classified here.  The classification is not a
# blanket safety waiver: it records why the remaining destructive primitive is
# not an unowned cleanup/GC authority for this campaign fixed point.
CLASSIFIED_FILES: dict[str, str] = {
    # Actions and async retention appeared after the original R03B inventory.
    # Each callsite below is an operation-owned atomic/temp cleanup, not broad
    # repository/artifact-history collection or caller-selected deletion.
    "devtool/actions_android.py": "Verified Android package extraction removes only its exclusive mkstemp staging file after atomic publish; the SHA and destination no-clobber checks remain enforced.",
    "devtool/actions_artifacts.py": "GitHub artifact acquisition removes only its exclusive temporary ZIP after hash verification and atomic no-overwrite publication.",
    "devtool/actions_dispatch.py": "Durable dispatch journal writes remove only an exclusive, local mkstemp file after atomic journal replacement.",
    "devtool/actions_runs.py": "GitHub log download cleanup removes only the exclusive mkstemp file in the Actions remote-log storage root.",
    "devtool/actions_unsigned.py": "Unsigned APK publication deletes only an exclusively created destination on failed stream/hash verification; never removes an existing destination.",
    "devtool/log_retention_worker.py": "Asynchronous log-retention worker removes its own private atomic request temp and consumed request marker after locking and identity check; rotation uses canonical logstore policy.",
    "devtool/android/_standalone.py": "Android toolchain/provider bootstrap cache: global SDK/NDK/Gradle cache installation, digest-checked temp staging, lock cleanup, and explicit provider prune policy; not repository evidence cleanup.",
    "devtool/android/evidence.py": "Android evidence temp staging/write-finalization; no repository GC authority.",
    "devtool/android/execution_snapshot.py": "Android snapshot temp file finalization cleanup; no source/evidence pruning authority.",
    "devtool/android/signing.py": "Android signing temporary artifact cleanup; private signing state is not pruned by name.",
    "devtool/android_integration.py": "Android integration generated temp output cleanup after explicit operation scope.",
    "devtool/ai_prompt.py": "Prompt export temp/legacy file cleanup; not provider/run evidence cleanup.",
    "devtool/artifact_pipeline.py": "Pipeline temp artifact staging cleanup under artifact transaction authority.",
    "devtool/artifact_registry.py": "Registry atomic temp file cleanup; registry rows/tombstones remain canonical authority.",
    "devtool/artifact_cleanup_worker.py": "Explicit post-apply consumed source-artifact cleanup worker: external file/symlink unlink is restricted to the apply-source cleanup path and produces LIFE receipts; repository-internal sources use canonical LIFE ownership. This classification is inventory coverage only, not caller authorization or proof of arbitrary-path safety.",
    "devtool/artifact_trust.py": "Artifact trust temp file/cache cleanup, not destructive repository mutation.",
    "devtool/artifacts.py": "Artifact construction/finalization temp cleanup and legacy metadata retirement; artifact payload mutation remains plan-owned.",
    "devtool/bootstrap.py": "Bootstrap generated report/temp cleanup; not RUN/RER/provider evidence cleanup.",
    "devtool/cache_cleanup.py": "Cache cleanup planner/applier surface; its paths are cache-scoped and separately policy-selected.",
    "devtool/cleanup_lifecycle.py": "Canonical LIFE cleanup executor; this is the authority being converged on, not a bypass.",
    "devtool/core/execution_subscribers.py": "Subscriber socket/temp unlink cleanup; no persistent execution evidence pruning.",
    "devtool/desktop/gtk_control_center.py": "Desktop UI temp/socket cleanup outside repository cleanup authority.",
    "devtool/desktop/preferences.py": "Desktop preferences atomic temp cleanup.",
    "devtool/desktop/repository_store.py": "Desktop repository-store temp cleanup; not source/evidence GC.",
    "devtool/distributed_transport.py": "Distributed transport temp cursor/artifact staging cleanup after explicit transport operation.",
    "devtool/federation_artifacts.py": "Federation artifact local temp/staging cleanup; drift replacement now fails closed elsewhere.",
    "devtool/federation_git_transport.py": "Git federation bundle/temp/private-ref cleanup under explicit git transport authority.",
    "devtool/federation_roadmap_fixtures.py": "Test/fixture materialization cleanup; no production evidence authority.",
    "devtool/git_bisect.py": "Git bisect temp/workspace cleanup under git diagnostic command authority.",
    "devtool/git_dirty_state.py": "Dirty-tree backup/restore mechanics: deletes are path-scoped restoration of previously snapshotted user state, not name-based cleanup.",
    "devtool/git_rerere.py": "Rerere temp/private evidence cleanup under git conflict-evidence authority.",
    "devtool/gradle_takeover_g1_gate.py": "Gate scratch artifact cleanup; shell assets are now lowered through LIFE elsewhere.",
    "devtool/hooks/isolation.py": "Hook isolation restores exact pre-hook path snapshots and removes only paths introduced by that hook isolation scope.",
    "devtool/interactive/fzf.py": "Interactive selection temp file cleanup.",
    "devtool/invocation_origin.py": "Invocation-origin temp marker cleanup.",
    "devtool/ipc.py": "IPC socket unlink cleanup; not source/evidence cleanup.",
    "devtool/logstore.py": "Logstore atomic temp cleanup; retention is handled by LIFE/log retention surfaces.",
    "devtool/oci_execution.py": "OCI execution temp definition/state cleanup; cache drift replacement now fails closed in provider staging.",
    "devtool/oci_workspace.py": "OCI workspace temp lease/workdir cleanup under workspace ownership.",
    "devtool/overlay/equivalence.py": "Overlay equivalence temp extraction cleanup.",
    "devtool/overlay/merge.py": "Overlay merge temp extraction cleanup.",
    "devtool/release_qualification.py": "Release qualification temp report cleanup.",
    "devtool/repository_pack.py": "Repository-pack temp/staged file cleanup; pack registry GC drift is protected by R03B.",
    "devtool/repository_pack_registry.py": "Repository-pack registry atomic temp cleanup.",
    "devtool/runners.py": "Runner temp directory cleanup plus canonical ResolvedArtifactPlan/apply mutation execution; not ad hoc retention/GC cleanup.",
    "devtool/single_run.py": "Single-run transient state cleanup.",
    "devtool/ssh_lifecycle.py": "SSH lifecycle private state cleanup guarded by run/session lifecycle.",
    "devtool/ssh_profiles.py": "SSH profile temp config cleanup.",
    "devtool/ssh_provider_evidence.py": "SSH provider evidence temp file cleanup.",
    "devtool/ssh_qualification.py": "SSH qualification temp report cleanup.",
    "devtool/ssh_workspace.py": "SSH workspace temp/symlink marker cleanup; leases no longer use recursive shell delete.",
    "devtool/tasker.py": "Tasker live-state cleanup is now lowered through LIFE; remaining unlink is atomic/temp state handling.",
    "devtool/termux_chroot_runner.py": "Termux chroot secret staging temp cleanup plus registered provider-resource release path.",
    "devtool/transaction_worktree.py": "Git transaction worktree integration/removal under transaction journal authority, not cleanup GC.",
    "devtool/transactions.py": "Private transaction journal/index/backup cleanup after completion/rollback; active/corrupt authorities fail closed through LIFE before unrelated cleanup.",
    "devtool/validation_reports.py": "Validation report atomic temp cleanup.",
    "devtool/validation_sessions.py": "Validation session temp marker cleanup and explicit rollback-point release.",
    "devtool/wrapper_launcher.py": "Wrapper launch temp/generated shim cleanup under wrapper lifecycle authority.",
}

# FC09/G1 review of NEW production deletion callsites. Unlike the historical
# file-level classifications above, each newly observed primitive is pinned by
# its exact source expression and occurrence count. Any added, changed, or
# removed destructive call requires fresh review, without freezing unrelated
# lines or resurrecting historical source SHA assertions.
NEW_REVIEWED_DESTRUCTIVE_CALLS: dict[str, tuple[str, ...]] = {
    # QRE29: removes only its mkdtemp-owned AVD after owned process exit and transport release.
    'devtool/qualification_emulator.py': ('shutil.rmtree(private)',),
    'devtool/local_source_qualification.py': ('if os.path.exists(name): os.unlink(name)', 'path.unlink(); changed = True'),
    'devtool/partial_rerun_artifacts.py': ('transfer_path.unlink(missing_ok=True)', 'transfer_path.unlink(missing_ok=True)'),
    'devtool/qualification_artifact_tree.py': ('path.unlink(); continue', 'if os.path.lexists(name): os.unlink(name)', 'path.unlink(); q.sync_dir(root)'),
    'devtool/qualification_guest_gate.py': ('shutil.rmtree(staged)',),
    'devtool/qualification_native_build.py': ('if stage.exists(): shutil.rmtree(stage)',),
    'devtool/qualification_native_gate.py': ('shutil.rmtree(path)',),
    'devtool/qualification_runtime_envelope.py': ('if os.path.exists(temp): os.unlink(temp)', 'if stage.exists(): shutil.rmtree(stage)', 'shutil.rmtree(q.private(stage))', 'path.unlink()'),
    'devtool/qualification_retention.py': ('path.unlink()',),
    'devtool/reservations.py': ('Path(name).unlink(missing_ok=True)',),
    'devtool/run_store.py': ('tmp.unlink(missing_ok=True)',),
    'devtool/recovery/engine.py': (
        'if os.path.exists(name):os.unlink(name)',
        'if os.path.exists(tmp):os.unlink(tmp)',
        'if tempbundle.exists():tempbundle.unlink()',
        'if dst.is_file() and not dst.is_symlink():dst.unlink()',
        'if dst.is_file() and not dst.is_symlink():dst.unlink()',
        'tmp.unlink()',
        'if dst.is_file() and not dst.is_symlink():dst.unlink()',
        'dst.unlink()',
    ),
    # QRE01-QRE10 HF01: exact reviewed cleanup/projection expressions only.
    'devtool/ci24_shard_reuse.py': ('shutil.rmtree(output)',),
    'devtool/release_reuse.py': ('shutil.rmtree(destination)',),
    'devtool/source_reuse.py': (
        'child.unlink()',
        'shutil.rmtree(output.parent)',
        'shutil.rmtree(destination)',
        'path.unlink()',
        'shutil.rmtree(path)',
        'path.unlink()',
        'shutil.rmtree(staging); staging.mkdir(mode=0o700)',
    ),
    # Current verified production callsites. Preserve expression-level counting:
    # a new deletion within any of these modules must trigger fresh review.
    'devtool/delivery_adoption.py': (
        'os.unlink(temp_name)',
    ),
    'devtool/host_capabilities.py': (
        'destination.unlink()',
        'os.unlink(source.name, dir_fd=directory)',
        'os.unlink(destination.name, dir_fd=directory)',
    ),
    'devtool/ci24_receipts.py': ("(path / 'owner.json').unlink()",),
    'devtool/launcher_v4.py': ('finally: staged.unlink(missing_ok=True)',),
    'devtool/native_refusal_transport.py': ('staged.unlink(missing_ok=True)',),
    'devtool/delivery_cross_consumer.py': ('os.unlink(temp)',),
    'devtool/delivery_integration_review.py': ('os.unlink(temporary)',),
    'devtool/delivery_session.py': ('os.unlink(temp)',),
    # HF09: exclusive directory-fd-relative temporary inode cleanup; not a
    # caller-selected path or campaign evidence deletion.
    'devtool/git_campaign_lanes.py': ('os.unlink(temp, dir_fd=directory)',),
    'devtool/launcher_contract_v3.py': (
        'transcript.path.unlink(missing_ok=True)', 'dst.unlink(missing_ok=True)',
    ),
    'devtool/launcher_v4_install.py': (
        'tmp.unlink(missing_ok=True)',
        "_write_state(root,new);(versions/(digest+'.pyz')).unlink();_fsync_dir(versions)",
    ),
    'devtool/operator_workspace.py': ('os.unlink(name)',),
    'devtool/storage_layout.py': (
        'if os.path.exists(temp): os.unlink(temp)',
        'temp.unlink(missing_ok=True)',
        'marker_path.unlink(missing_ok=True)',
    ),
 'devtool/actions_dn03_dotnet.py': ('path.unlink(missing_ok=True)',),
 'devtool/actions_dn03_r3.py': ('path.unlink(missing_ok=True)',),
 'devtool/actions_dn03_r4.py': ('path.unlink(missing_ok=True)',),
 'devtool/dn03_runtime_only.py': ('archive.unlink(missing_ok=True)', 'shutil.rmtree(stage)'),
 'devtool/go_output_spool.py': ('os.unlink(filename)', 'self._path.unlink(missing_ok=True)'),'devtool/actions_adoption.py': ('os.unlink(temp)', 'file.unlink()'),
 'devtool/actions_r37_mmrl_device.py': ('path.unlink()',),
 'devtool/actions_graph_export.py': ('item.unlink(missing_ok=True)',),
 'devtool/actions_language_providers.py': ('path.unlink(missing_ok=True)',),
 'devtool/actions_pipeline.py': ('handoff.unlink(missing_ok=True)',),
 # M34 removes only the exclusive one-shot parent-bound RUN handoff
 # it allocated for the immediate child, never a caller-selected path.
 'devtool/native_lifecycle_events.py': ('handoff.unlink(missing_ok=True)',),
 'devtool/actions_private_handoff.py': ('destination.unlink()',),
 'devtool/actions_rm12_jvm.py': ("output.unlink(missing_ok=True);raise JvmError('RM-12 JAR changed during output "
                                 "materialization')",),
 'devtool/actions_ux01_acceptance.py': ('if os.path.exists(name):os.unlink(name)',),
 'devtool/actions_ux02_acceptance.py': ('if os.path.exists(tmp):os.unlink(tmp)',),
 'devtool/adoption_batch.py': ('Path(path).unlink(missing_ok=True)',),
 'devtool/gradle_options_repair.py': ('Path(temporary).unlink(missing_ok=True)',),
 'devtool/guarded_git.py': ('Path(idx).unlink()', 'Path(idx).unlink(missing_ok=True)', 'lock.unlink()'),
 'devtool/output_scopes.py': ('os.rmdir(name, dir_fd=fd)',
                              'os.unlink(name, dir_fd=fd)',
                              'os.unlink(name, dir_fd=parent_fd)',
                              'os.rmdir(root.name, dir_fd=parent_fd)',
                              'os.unlink(name, dir_fd=parent_fd)',
                              'os.rmdir(root.name, dir_fd=parent_fd)',
                              'os.rmdir(path.name, dir_fd=parent_fd)',
                              'os.unlink(journal, dir_fd=run_fd)'),
 'devtool/repository_extraction.py': ('if os.path.exists(tmp):os.unlink(tmp)',
                                      'if temp.exists():shutil.rmtree(temp)',
                                      'if target.exists():target.unlink()',
                                      'if path.exists():path.unlink()'),
 'devtool/rmp_c03_acceptance.py': ('try: os.unlink(name)',),
 'devtool/ssh_r07_reliability.py': ('tmp.unlink()',),
 'devtool/workflow_retry.py': ("'ksud', 'fastboot', 'adb install', 'rm -rf', 'git reset', 'git push')",
                               'if os.path.exists(name): os.unlink(name)')}

NEW_REVIEWED_RATIONALES: dict[str, str] = {
    "devtool/qualification_emulator.py": "Only the exclusive private AVD directory allocated by this attempt is removed after the owned process exits and transport release is checked; stale resources are preserved.",
    'devtool/local_source_qualification.py': 'Create-only publication cleans its exclusive mkstemp staging name; recovery under campaign lease removes only recognized unpublished staging regular files with owner, mode and link-count checks. No published receipt deletion or general cleanup authority.',
    'devtool/partial_rerun_artifacts.py': 'Under the destination output lease, removes only the identity-derived recovery transfer after verified retained or atomically published archive and receipt. No deletion of published artifacts or unrelated downloads.',
    'devtool/qualification_artifact_tree.py': 'Under graph store lease, removes recognized owner-only pending CAS entries and exclusive ingestion staging; explicit reference-aware GC additionally holds graph leases, verifies roster and object identities and rechecks candidates before removal. No generic artifact pruning authority.',
    'devtool/qualification_guest_gate.py': 'Finally removes only the exclusive unpublished attempt directory created by mkdtemp; committed intent directories and receipts are retained.',
    'devtool/qualification_native_build.py': 'Finally removes only the exclusive unpublished native run intent directory created by mkdtemp; durable run directories are not removed.',
    'devtool/qualification_native_gate.py': 'Under owning graph leases, removes recognized unpublished input staging only after private-directory and recursive owner/type/link checks, before worker admission. Published epochs and evidence remain intact.',
    'devtool/qualification_runtime_envelope.py': 'Create driver cleans exclusive pending journal tempfile; controller cleans exclusive unpublished run intent and private stage under reviewed run journal; releases only matching active reservation under its lease. No unrestricted container or filesystem deletion authority.',
    'devtool/qualification_retention.py': 'Exclusive private retention staging only, with device/inode, single-link and regular-file identity rechecked. Never prune retained archives, release holds, observations or historical evidence.',
    'devtool/ci24_shard_reuse.py': 'Shard publication reserves an absent output directory with exclusive mkdir after '
                               'source, parent and destination checks. On failed publication, remove only that new '
                               'directory; existing shard receipts and unrelated output are not cleanup targets. '
                               'Classification assumes the reviewed trusted parent and is not race-safety proof.',
    'devtool/release_reuse.py': 'Release preparation checks a clean reviewed source, signing binding and an absent '
                               'external destination, then reserves that directory exclusively. Failure rolls back '
                               'only this attempted preparation, not prior releases or signing state. The trusted '
                               'parent assumption is not a blanket deletion or race-safety waiver.',
    'devtool/source_reuse.py': 'The seven expressions cover four owned staging boundaries: empty private artifact '
                              'extraction (remove partial files), exclusive new publication directory (rollback), '
                              'fresh dependency directory (failed staging), and disposable exported source '
                              'snapshot projection (excluded symlink, directory or file). The final expression '
                              'resets only the private hosted payload directory before fresh fallback. No checkout, '
                              'historical receipt, existing destination or release GC authority is granted. '
                              'Path-based cleanup assumes trusted staging/parent ownership; not race-safety proof.',
    'devtool/reservations.py': 'Under the stable worktree coordinator lock, delete only the exclusive mkstemp used to publish the state-root index. No removal of a reservation, coordinator inode, or journal is authorized. The private directory and lock establish the publication boundary.',
    'devtool/run_store.py': 'Under the canonical catalog write lock, clean only the exclusive mkstemp for the attempted catalog replacement. Never delete RUN records, receipts, catalog authority, or the coordinator lock inode. The classification covers this exact expression only.',
    'devtool/recovery/engine.py': 'The native recovery engine operates only on an explicitly scoped, independently backed-up recovery session. These eight local unlink callsites clean exclusive atomic-write/download/bundle staging or invalid downloaded backup objects; they are not blanket repository garbage collection or remote deletion authority. Remote recreation and destructive operations retain separate engine authorization, identity, independent-backup, and durable-journal gates. Path-based cleanup still requires separate race-safety review; this record classifies exact expressions only.',
    'devtool/delivery_adoption.py': 'S7 scaffolding cleans only its exclusive mkstemp after attempted ZIP publication; publication cleanup is now in the native host interface. No repository GC rights.',
    'devtool/host_capabilities.py': 'Exclusive publication failure cleanup checks device and inode of the destination created by this invocation; preserves failed archive evidence when requested. No removal of unrelated files, repositories or receipts. Path-based cleanup still requires trusted parent directory. Atomic publication removes the staged link only after exclusive link creation in a private dirfd; rollback checks the exact published inode before removing it. No blanket authorization.',
    'devtool/ci24_receipts.py': 'Under canonical scope locks, retire only the exact compatibility owner marker after byte/identity verification and retain original interrupted-lock evidence before dead-owner retirement. No RUN, session or receipt removal.',
    'devtool/launcher_v4.py': 'Exclusive mkstemp transcript receipt staging in a private root; finally removes only the unpromoted staging pathname. Atomic no-replace publication protects retained receipts.',
    'devtool/native_refusal_transport.py': 'Private invocation-bound diagnostic channel uses exclusive no-follow pending staging; finally removes only that staging path. Prior receipts are never overwritten or removed.',
    'devtool/delivery_cross_consumer.py': 'Cross-consumer review writes into exclusively created mkstemp staging; the observed os.unlink only removes unpromoted temp bytes after atomic placement, without broad deletion authority.',
    'devtool/delivery_integration_review.py': 'Integration-review output uses mkstemp then atomic os.replace, and the sole unlink removes only unpromoted temporary output on termination; not a general cleanup operation.',
    'devtool/delivery_session.py': 'Native delivery-session journal persistence uses private mkstemp with atomic replacement and unlink of the unpromoted temp on exit; sessions and receipts remain durable.',
    'devtool/git_campaign_lanes.py': 'Campaign journal atomic state publication cleans only its exclusive unpromoted regular inode in a privately controlled directory, with directory-fd containment and ownership checks; foreign substitutions and durable state are preserved.',
    'devtool/launcher_contract_v3.py': 'Launcher removes its owned successful-run transcript to minimize retained sensitive logs, and unlinks its exclusive output on failed initial write. Neither permits arbitrary workspace or release deletion.',
    'devtool/launcher_v4_install.py': 'Under the exclusive private installation lock, atomic publication cleans only its own mkstemp staging file. Explicit approved cleanup verifies the digest of a registered immutable executable, excludes both active and rollback versions, and durably unregisters it before removing only that digest-named version. No repository, session or receipt pruning authority; exact callsites only.',
    'devtool/operator_workspace.py': 'Workspace selection cache persistence uses a local mkstemp and atomic replacement; cleanup removes only its unpromoted temp file after an attempted write.',
    'devtool/storage_layout.py': 'Storage migration atomic JSON and receipt handling removes only owned unpromoted staging; cutover marker removal occurs when post-publication source drift invalidates authority and MUST fail closed.',
 'devtool/actions_dn03_dotnet.py': 'DN03 export creates absent workflow and receipt paths with exclusive creation and attempts to unlink only files created during this operation when rollback is necessary; this is a classification, not proof of race-free deletion or general GC authority.',
 'devtool/actions_dn03_r3.py': 'DN03-R3 native export removes only paths listed in its own create-only output ledger on failed source-identity or generation checks; not permission to remove unrelated user or artifact state.',
 'devtool/actions_dn03_r4.py': 'DN03-R4 generated workflow and evidence rollback removes only paths the current operation successfully created after an absence check, not arbitrary files or history.',
 'devtool/dn03_runtime_only.py': 'Pinned .NET 6 runtime fetch removes its newly allocated failed archive download; install cleanup removes only its fresh, private PID-scoped staging directory after refusing an existing stage and symlink. A pathname-swap race still warrants hardening and is not waived by this inventory.',
 'devtool/go_output_spool.py': 'Go test stdout transport owns a private mkstemp file (0600), removes the exclusive pathname if initial setup fails, and unlinks only its own spool after the producer has stopped and both file descriptors close. This does not authorize repository, run, log or consumer-evidence cleanup.','devtool/actions_adoption.py': 'Exclusive atomic staging unlink plus rollback only for workflow bytes just created '
                                'and verified against the attempted payload; not cleanup by name.',
 'devtool/actions_r37_mmrl_device.py': 'R37 MMRL OfficialDebug smoke stages exclusively absent APK output paths and cleans only its own staged files when not symlinks and with matching SHA-256. The check-and-unlink is not inode-atomic: this classification records a reviewed callsite, not authorization for arbitrary deletion or device/release qualification.',
 'devtool/actions_graph_export.py': 'Rollback of verified graph handoff files copied in the current operation after a '
                                    'no-overwrite precheck; no broad evidence collection.',
 'devtool/actions_language_providers.py': 'RM-06 generated-workflow atomic-export rollback after '
                                          'source-commit/selection and destination-absence verification.',
 'devtool/native_lifecycle_events.py': 'Only the immediate child RUN handoff created in the active native command context is removed in finally; private temp parent and one-shot ownership preclude caller-selected cleanup. This classification does not authorize arbitrary deletion.',
 'devtool/actions_pipeline.py': 'One-shot private capability handoff removal after invocation, including failed child '
                                'launch; only own generated secret.',
 'devtool/actions_private_handoff.py': 'A08 user-requested signed APK/AAB export uses O_CREAT|O_EXCL|O_NOFOLLOW; '
                                       'exception cleanup is destination-specific, not repository GC. Potential '
                                       'concurrent pathname replacement warrants separate inode-guard hardening '
                                       'review.',
 'devtool/actions_rm12_jvm.py': 'RM-12 non-overwriting JAR output only deleted after post-copy hash mismatch; not '
                                'historical signing evidence cleanup.',
 'devtool/actions_ux01_acceptance.py': 'Acceptance JSON receipt private tempfile removed after atomic report '
                                       'placement.',
 'devtool/actions_ux02_acceptance.py': 'Acceptance JSON receipt private tempfile removed after atomic report '
                                       'placement.',
 'devtool/adoption_batch.py': 'Adoption batch report tempfile cleanup after atomic fsync/replace; no directory-wide '
                              'artifact pruning.',
 'devtool/gradle_options_repair.py': 'Gradle options repair uses private mkstemp and cleans only unpromoted temporary '
                                     'file.',
 'devtool/guarded_git.py': 'FC02 isolated temporary Git index cleanup plus private exclusive swap-lock cleanup; '
                           'repository tree is guarded by explicit source pins.',
 'devtool/output_scopes.py': 'Owner-journal-locked output-scope temp subtree deletion with no-follow dirfd and inode '
                             'rechecks; refuses stale, swapped and malformed ownership.',
 'devtool/repository_extraction.py': 'Optional explicitly source-pinned two-checkout extraction, private candidate '
                                     'temp cleanup, and scoped source transfer/escrow cleanup; RM19 split remains '
                                     'CANCELLED and is not activated by this inventory.',
 'devtool/rmp_c03_acceptance.py': 'C03 acceptance report exclusive tempfile cleanup after no-clobber JSON receipt '
                                  'publication.',
 'devtool/ssh_r07_reliability.py': 'SSH reliability report private tempfile cleanup only, distinct from remote session '
                                   'evidence retention.',
 'devtool/workflow_retry.py': 'Risk phrase rm -rf is denial vocabulary, not executed shell deletion; other hit is '
                              'bounded atomic workflow-start record tempfile cleanup.'}

HIGH_RISK_CLOSED_FILES = {
    "devtool/ssh_tmux_runner.py",
    "devtool/ssh_resilience.py",
    "devtool/federation_sync.py",
}


def _destructive_hits() -> dict[str, list[tuple[int, str]]]:
    root = Path(__file__).resolve().parents[1]
    hits: dict[str, list[tuple[int, str]]] = {}
    for path in sorted((root / "devtool").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        for line_no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if DESTRUCTIVE_PATTERN.search(line):
                hits.setdefault(rel, []).append((line_no, line.strip()))
    return hits


def test_r03b_destructive_fixed_point_has_no_unclassified_production_hits() -> None:
    hits = _destructive_hits()
    unclassified = sorted(set(hits) - set(CLASSIFIED_FILES) - set(NEW_REVIEWED_DESTRUCTIVE_CALLS))
    assert not unclassified, "unclassified destructive hits: " + ", ".join(unclassified)


def test_r03b_closed_high_risk_remote_cleanup_paths_have_no_raw_destructive_hits() -> None:
    hits = _destructive_hits()
    offenders = {name: rows for name, rows in hits.items() if name in HIGH_RISK_CLOSED_FILES}
    assert offenders == {}


def test_r03b_apply_source_worker_is_explicitly_classified_without_safety_waiver() -> None:
    key = "devtool/artifact_cleanup_worker.py"
    hits = _destructive_hits()
    assert key in hits
    assert any(".unlink(" in line for _, line in hits[key])
    rationale = CLASSIFIED_FILES[key]
    assert "external" in rationale and "LIFE" in rationale
    assert "not caller authorization" in rationale


def test_g1_new_destructive_calls_have_reviewed_exact_current_scope() -> None:
    from collections import Counter

    assert set(NEW_REVIEWED_RATIONALES) == set(NEW_REVIEWED_DESTRUCTIVE_CALLS)
    hits = _destructive_hits()
    for path, reviewed_lines in NEW_REVIEWED_DESTRUCTIVE_CALLS.items():
        # A future callsite added in the same module cannot silently inherit
        # this inventory classification; a reviewer must explain its authority.
        assert Counter(line for _, line in hits.get(path, [])) == Counter(reviewed_lines), path
        assert len(NEW_REVIEWED_RATIONALES[path]) >= 40
