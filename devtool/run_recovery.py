"""Read-only RUN recovery classification and guarded undispatched retirement.

This is an adapter to the canonical RUN catalog and native transaction journals,
not another execution/recovery journal. Unknown and legacy owners stay blocked.
Only positive pre-dispatch or independently verified terminal-effect evidence
permits reconciliation; never replay the artifact or fabricate an exit code.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from .core_runtime import private_run_root
from .process_identity import observe_process, process_start_token
from .run_store import RunCatalog

_RUN = re.compile(r"[0-9a-f]{32}\Z")
_TX = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def record_transaction_intent(repo: Path, transaction_id: str) -> None:
    """Bind transaction allocation to the native owner before mutation."""
    rid = os.environ.get("DEVTOOL_RUN_ID", "")
    if not _RUN.fullmatch(rid):
        return  # direct library calls retain their native transaction authority
    catalog = RunCatalog.open(private_run_root(repo), create=False)
    row = dict(catalog.runs.get(rid, {}))
    if not row or "dispatch_state" not in row:
        return  # legacy/library invocations remain supported
    if (row.get("owner_pid") != os.getpid() or row.get("dispatch_state") != "dispatched"
            or row.get("status") != "running" or row.get("repo_root") != str(repo.resolve())):
        raise RuntimeError("RUN transaction intent owner mismatch")
    token = row.get("owner_process_start")
    if token and token != process_start_token(os.getpid()):
        raise RuntimeError("RUN transaction process identity changed")
    intents = list(row.get("transaction_intents", []))
    if transaction_id in intents:
        raise RuntimeError("Duplicate native transaction intent")
    intents.append(transaction_id)
    row["transaction_intents"] = intents
    catalog.add_run(row)
    catalog.save()


def _verified_archived_rollback(repo: Path, root: Path, txid: str, run_id: str,
                                row: dict[str, Any], tx: dict[str, Any], *, terminal_failure: bool = False) -> bool:
    """Independently verify a historyless, exact RUN-bound native rollback.

    Only the canonical transaction summary is used. No fabricated history,
    command exit status, or evidence of validation is produced.
    """
    from .transactions import (_path_identity, _safe_rel, _verify_git_state_restored,
                               _resolve_git_index_path)
    from .git_state import collect_git_state
    try:
        receipt = tx.get("rollback_receipt") or {}
        scopes = receipt.get("scopes") or {}
        entries = tx.get("affected_paths")
        gs = tx.get("git_state") or {}
        journal = tx.get("git_recovery") or {}
        original_path = str(root / txid / "transaction.json")
        expected_status = ("terminal", "failed") if terminal_failure else ("dispatched", "running")
        if ((row.get("dispatch_state"), row.get("status")) != expected_status
                or (terminal_failure and (type(row.get("exit_code")) is not int or row["exit_code"] <= 0))
                or row.get("transaction_intents") != [txid]
                or row.get("repo_root") != str(repo)
                or tx.get("origin_run_id") != run_id or tx.get("status") != "rolled-back"
                or tx.get("schema_version", 0) < 4 or tx.get("pid") != 0 or tx.get("run_id") != ""
                or not tx.get("rolled_back_at") or receipt.get("schema_version") != 1
                or receipt.get("state") != "verified" or receipt.get("verified") is not True
                or receipt.get("phase") != "complete" or receipt.get("transaction") != original_path
                or receipt.get("partial") is not False or receipt.get("resumable") is not False
                or receipt.get("error") or scopes.get("repository") != "verified"
                or scopes.get("git") != "verified" or scopes.get("hook") not in {"verified", "not-needed"}
                or scopes.get("external") not in {"verified", "not-needed"}
                or gs.get("is_git_repo") is not True or gs.get("restored") is not True
                or gs.get("index_path") != str(_resolve_git_index_path(repo))
                or tx.get("path") != original_path or journal.get("transaction_id") != txid
                or journal.get("exo_run_id") != run_id
                or journal.get("repository_id") != collect_git_state(repo).repository_id
                or journal.get("start", {}).get("sha") != gs.get("initial_head")
                or journal.get("start", {}).get("source_ref") != gs.get("head_ref")
                or journal.get("finalization", {}).get("state") != "rolled-back"
                or not isinstance(entries, list) or not 0 < len(entries) <= 2048):
            return False
        seen = set()
        for item in entries:
            if not isinstance(item, dict) or item.get("verified") is not True or item.get("restore_state") != "verified":
                return False
            rel = _safe_rel(item["path"])
            target = repo / rel
            if rel in seen or any(p.is_symlink() for p in target.parents if repo in p.parents):
                return False
            seen.add(rel)
            identity = _path_identity(target)
            if item.get("existed") is True:
                if (identity != item.get("backup_identity") or identity != item.get("restored_identity")
                        or identity.get("sha256") != item.get("backup_sha256")
                        or identity.get("sha256") != item.get("restored_sha256")):
                    return False
            elif item.get("existed") is not False or identity.get("kind") != "missing" or identity.get("sha256") != item.get("restored_sha256"):
                return False
        # Path-scoped rollback may have preserved another reservation.  For
        # this stricter retirement proof, check the *entire* original Git
        # checkpoint even if the historical receipt used path-scoped mode.
        _verify_git_state_restored(repo, {**tx, "git_state": {**gs, "restored_mode": ""}})
        return True
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return False


def _verified_archived_publication(repo: Path, root: Path, txid: str, run_id: str,
                                   row: dict[str, Any], tx: dict[str, Any]) -> str:
    """Prove the actual committed effect, never missing validation/history."""
    from .transactions import (_path_identity, _safe_rel, _resolve_git_index_path,
                               _git_index_identity, _git_index_identity_matches)
    from .git_state import collect_git_state
    try:
        receipt = tx.get('rollback_receipt') or {}
        gs = tx.get('git_state') or {}
        journal = tx.get('git_recovery') or {}
        isolation = tx.get('isolation') or {}
        policy = tx.get('commit_policy') or {}
        commit = policy.get('result_commit') or ''
        start = gs.get('initial_head') or ''
        path = str(root / txid / 'transaction.json')
        entries = tx.get('affected_paths')
        if (row.get('dispatch_state') != 'dispatched' or row.get('transaction_intents') != [txid]
                or row.get('repo_root') != str(repo) or row.get('status') != 'running'
                or tx.get('origin_run_id') != run_id or tx.get('status') != 'completed'
                or tx.get('schema_version', 0) < 4 or tx.get('path') != path
                or tx.get('pid') != 0 or tx.get('run_id') != ''
                or not tx.get('validated_at') or not tx.get('validation_session_id') or not tx.get('completed_at')
                or receipt.get('state') != 'not-needed' or receipt.get('phase') != 'complete'
                or receipt.get('transaction') != path or receipt.get('error')
                or isolation.get('effective') != 'worktree' or isolation.get('state') != 'integrated'
                or isolation.get('primary_root') != str(repo) or isolation.get('result_commit') != commit
                or not isolation.get('integrated_at') or not _SHA.fullmatch(commit) or not _SHA.fullmatch(start)
                or gs.get('applied_commit') != commit or gs.get('dirty_tree_preserved')
                or gs.get('is_git_repo') is not True or policy.get('mode') != 'new'
                or policy.get('published_rewrite') or gs.get('index_path') != str(_resolve_git_index_path(repo))
                or journal.get('transaction_id') != txid or journal.get('exo_run_id') != run_id
                or journal.get('repository_id') != collect_git_state(repo).repository_id
                or journal.get('start', {}).get('sha') != start
                or journal.get('start', {}).get('source_ref') != gs.get('head_ref')
                or journal.get('finalization', {}).get('state') != 'completed'
                or not isinstance(entries, list) or not 0 < len(entries) <= 2048):
            return ''
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0')
        def git(*args: str) -> str:
            return subprocess.check_output(['git', '-C', str(repo), *args], env=env,
                                           text=True, timeout=15).strip()
        if (git('rev-parse', 'HEAD') != commit or git('rev-list', '--parents', '-n', '1', commit) != commit+' '+start
                or git('symbolic-ref', 'HEAD') != gs.get('head_ref')
                or git('status', '--porcelain', '--untracked-files=all')):
            return ''
        checkpoint = gs.get('post_apply_index_identity')
        if not isinstance(checkpoint, dict) or not _git_index_identity_matches(
                _git_index_identity(_resolve_git_index_path(repo), repo), checkpoint):
            return ''
        seen = set()
        for item in entries:
            rel = _safe_rel(item['path']); target = repo / rel
            if (rel in seen or any(p.is_symlink() for p in target.parents if repo in p.parents)
                    or _path_identity(target) != item.get('applied_identity')):
                return ''
            seen.add(rel)
        return commit
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError):
        return ''


def _terminal_effect(repo: Path, run_id: str, row: dict[str, Any]) -> dict[str, Any] | None:
    """Prove a terminal native effect; never infer the lost CLI exit status."""
    from .artifacts import load_history
    from .transactions import transaction_root
    histories = [h for h in load_history(repo, strict=True) if h.get("operation_id") == run_id]
    if len(histories) > 1:
        return None
    h = histories[0] if histories else None
    intents = row.get("transaction_intents")
    if h is None:
        if not isinstance(intents, list) or len(intents) != 1 or not isinstance(intents[0], str):
            return None
        txid = intents[0]
    else:
        txid = str((h.get("transaction") or {}).get("id") or "")
    if not _TX.fullmatch(txid) or (intents is not None and intents != [txid]):
        return None
    root = transaction_root(repo)
    path = root / "history" / (txid + ".json")
    if any(p.is_symlink() for p in (root, path.parent, path)) or not path.is_file():
        return None
    if path.stat().st_size > 4 * 1024 * 1024:
        return None
    raw = path.read_bytes()
    from .overlay.recovery import _regular_json
    tx = _regular_json(path)
    if not isinstance(tx, dict):
        return None
    if (tx.get("transaction_id") != txid or tx.get("repo_root") != str(repo)
            or tx.get("origin_run_id", tx.get("run_id")) != run_id
            or (h is not None and tx.get("artifact") != h.get("artifact"))):
        return None
    if tx.get("status") == "rolled-back" and (h is None or (h.get("status") in {"failed", "rolled-back"} and not h.get("commit_hash"))):
        # A process may die before writing artifact history. A later explicit
        # rollback preserves origin_run_id and archives its verified receipt.
        # This is NOT evidence that validation or the original command passed.
        if not _verified_archived_rollback(repo, root, txid, run_id, row, tx):
            return None
        return {"effect": "verified-rollback", "transaction_id": txid, "commit": "",
                "validation_status": None, "acceptance_inferred": False,
                "history_id": h.get("history_id") if h else None, "history_sha256": _digest(h) if h else None,
                "transaction_sha256": hashlib.sha256(raw).hexdigest(),
                "rollback_receipt_sha256": _digest(tx["rollback_receipt"])}
    if h is None:
        commit = _verified_archived_publication(repo, root, txid, run_id, row, tx)
        if not commit:
            return None
        return {"effect": "committed", "transaction_id": txid, "commit": commit,
                "validation_status": None, "acceptance_inferred": False,
                "history_id": None, "history_sha256": None,
                "transaction_sha256": hashlib.sha256(raw).hexdigest()}
    if tx.get("status") != (h.get("transaction") or {}).get("status"):
        return None
    effect = None
    commit = str(h.get("commit_hash") or "")
    if tx.get("status") == "completed" and h.get("status") == "ok" and h.get("validation_status") in {"ok", "not-run"}:
        expected = (tx.get("commit_policy") or {}).get("result_commit")
        if not _SHA.fullmatch(commit) or expected != commit:
            return None
        if (tx.get("git_recovery") or {}).get("finalization", {}).get("state") != "completed":
            return None
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0")
        p = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, "HEAD"],
                           env=env, capture_output=True, timeout=10)
        if p.returncode:
            return None
        children = h.get("child_outcomes")
        if (not isinstance(children, list) or not children or any(c.get("returncode") != 0 for c in children)
                or len([c for c in children if c.get("name") == "git-commit" and not c.get("skipped")]) != 1):
            return None
        effect = "committed"
    if effect is None:
        return None
    return {"effect": effect, "transaction_id": txid, "commit": commit,
            "validation_status": h.get("validation_status"), "acceptance_inferred": False,
            "history_id": h.get("history_id"), "history_sha256": _digest(h),
            "transaction_sha256": hashlib.sha256(raw).hexdigest()}


def _plan(repo: Path, catalog: RunCatalog, run_id: str, *, preallocation: dict | None = None) -> dict[str, Any]:
    if not _RUN.fullmatch(run_id):
        raise ValueError("Exact native RUN ID required")
    row = catalog.runs.get(run_id)
    if row is None:
        raise ValueError("RUN not found in canonical catalog")
    if row.get("run_id") != run_id:
        raise ValueError("RUN catalog identity mismatch")
    # A legacy record without the exact bound process/worktree is not proof of
    # absence of mutation. Attachment names are also not terminal proof.
    pid = row.get("owner_pid")
    owner = (observe_process(pid, str(row.get("owner_process_start") or ""),
                             str(row.get("owner_boot_id") or ""))
             if isinstance(pid, int) and not isinstance(pid, bool) else "unknown")
    attachments = sorted((a.attachment_id, a.kind, a.sha256) for a in catalog.attachments.values()
                         if a.run_id == run_id)
    relations = sorted(r.relation_id for r in catalog.relations.values()
                       if run_id in (r.parent_run_id, r.child_run_id))
    terminal = row.get("status") in {"succeeded", "failed", "cancelled", "blocked", "skipped", "interrupted"}
    classification = "terminal" if terminal else "review_required"
    # Read the existing transaction observer, without pruning or creating state.
    from .overlay.recovery import overlay_recovery_plan
    recovery = overlay_recovery_plan(repo)
    active = recovery.get("active_transactions", [])
    issues = recovery.get("marker_issues", [])
    effect = None
    preallocation_effect = None
    observer_effect = None
    observer_refusal = None
    refusal = None
    if not terminal:
        if row.get("repo_root") != str(repo) or owner == "unknown":
            classification = "owner_or_repository_unproven"
        elif owner == "alive":
            classification = "owner_live"
        elif active or issues:
            classification = "native_transaction_review"
        elif (row.get("status") == "running" and row.get("dispatch_state") == "registered"
              and row.get("transaction_intents") == [] and not attachments and not relations):
            classification = "undispatched_owner_gone"
        else:
            try:
                effect = _terminal_effect(repo, run_id, row)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError):
                effect = None
            if effect:
                classification = "verified_terminal_effect_owner_gone"
            elif row.get("transaction_intents"):
                classification = "native_transaction_or_session_review"
            elif (row.get('command_id') == 'delivery' and row.get('dispatch_state') == 'dispatched'
                  and recovery.get('read_only') is True and recovery.get('life', {}).get('catalog') == 'read_only'):
                from .observer_recovery import observe
                from .native_refusal import typed_projection
                try:
                    observer_effect = observe(repo, catalog, row)
                except Exception as exc:
                    # Read-only evidence boundary: a classified origin survives;
                    # arbitrary exception text never becomes a refusal code.
                    diagnostic = typed_projection(exc)
                    observer_refusal = diagnostic['code'] if diagnostic else 'OBSERVER_NATIVE_EVIDENCE_UNAVAILABLE'
                else:
                    classification = 'verified_interrupted_ci_observer'
            elif preallocation is not None and row.get('dispatch_state') == 'dispatched':
                from .preallocation_recovery import observe, PreallocationRefusal
                try:
                    preallocation_effect = observe(repo, catalog, row, preallocation)
                except PreallocationRefusal as exc:
                    refusal = str(exc)
                else:
                    classification = 'verified_preallocation_interruption'
    result = {"schema": "devtool.native-run-recovery.v1", "repository": str(repo),
              "run_id": run_id, "operation_id": row.get("operation_id"),
              "record_sha256": _digest(row), "owner": owner, "classification": classification,
              "dispatch_state": row.get("dispatch_state", "legacy-unknown"),
              "transaction_intents": row.get("transaction_intents", []),
              "active_transaction_ids": sorted(str(r.get("transaction_id")) for r in active),
              "marker_issues": issues, "attachments": attachments, "relations": relations,
              "native_effect": effect,
              "retirement_eligible": classification in {"undispatched_owner_gone", "verified_terminal_effect_owner_gone", "verified_preallocation_interruption", "verified_interrupted_ci_observer"},
              "replay_authorized": False}
    if observer_effect is not None or observer_refusal is not None:
        result.update(observer_proof=observer_effect, observer_refusal_code=observer_refusal)
        if observer_refusal:
            from .native_refusal import describe
            result['observer_diagnostic'] = describe(observer_refusal)
    if preallocation is not None:
        result.update(preallocation_proof=preallocation_effect, refusal_code=refusal)
    result["plan_sha256"] = _digest(result)
    return result


def plan(repo: Path, run_id: str, *, preallocation: dict | None = None) -> dict[str, Any]:
    repo = repo.resolve(strict=True)
    return _plan(repo, RunCatalog.open(private_run_root(repo), create=False), run_id, preallocation=preallocation)


def reconcile(repo: Path, run_id: str, *, expected_plan_sha256: str, preallocation: dict | None = None) -> dict[str, Any]:
    """Retire only proven undispatched or terminal-effect RUNs; preserve the original row.

    A CAS catalog save prevents overwriting a concurrently updated RUN. No exit
    code, native transaction outcome or completed timestamp is invented.
    """
    repo = repo.resolve(strict=True)
    from .reservations import reservation_coordinator, active_reservations
    with reservation_coordinator(repo):
        if active_reservations(repo):
            raise RuntimeError("Native reservation active or uncertain; reconciliation refused")
        row = RunCatalog.open(private_run_root(repo), create=False).runs.get(run_id, {})
        reviewed = (plan(repo, run_id, preallocation=preallocation)
                    if row.get('command_id') == 'delivery' and row.get('status') == 'running' else {})
        if reviewed.get('observer_proof'):
            if reviewed['plan_sha256'] != expected_plan_sha256:
                raise RuntimeError("RUN recovery plan changed or terminalization unproven")
            from .delivery_session import _state_root, _locked
            folder = _state_root(identity=reviewed['observer_proof']['session_id'])
            # Serialize against canonical delivery journal writers while the
            # native reservation and catalog CAS protect the RUN retirement.
            from .observer_recovery import directory_pin
            if directory_pin(folder) != reviewed['observer_proof']['session_location_sha256']:
                raise RuntimeError("RUN recovery plan changed or terminalization unproven")
            with _locked(folder, create=False, blocking=False):
                if directory_pin(folder) != reviewed['observer_proof']['session_location_sha256']:
                    raise RuntimeError("RUN recovery plan changed or terminalization unproven")
                return _reconcile_locked(repo, run_id, expected_plan_sha256, preallocation=preallocation,
                                         observer_location=reviewed['observer_proof']['session_location_sha256'])
        return _reconcile_locked(repo, run_id, expected_plan_sha256, preallocation=preallocation)


def _reconcile_locked(repo: Path, run_id: str, expected_plan_sha256: str, *,
                      preallocation: dict | None = None, observer_location: str | None = None) -> dict[str, Any]:
    catalog = RunCatalog.open(private_run_root(repo), create=False)
    result = _plan(repo, catalog, run_id, preallocation=preallocation)
    row = dict(catalog.runs[run_id])
    if row.get("dispatch_state") in {"reconciled-undispatched", "reconciled-terminal-effect", "reconciled-preallocation", "reconciled-ci-observer"}:
        previous = row.get("native_recovery", {})
        if previous.get("plan_sha256") != expected_plan_sha256:
            raise RuntimeError("Prior reconciliation differs from reviewed plan")
        return {**result, "reconciled": True, "already_reconciled": True}
    if result["plan_sha256"] != expected_plan_sha256 or not result["retirement_eligible"]:
        raise RuntimeError("RUN recovery plan changed or terminalization unproven")
    if result.get("observer_proof") and result["observer_proof"]["session_location_sha256"] != observer_location:
        raise RuntimeError("RUN recovery plan changed or terminalization unproven")
    original = dict(row)
    row.update(status="interrupted", dispatch_state=("reconciled-ci-observer" if result.get("observer_proof") else "reconciled-preallocation" if result.get("preallocation_proof") else "reconciled-terminal-effect" if result["native_effect"] else "reconciled-undispatched"),
               reconciled_at=datetime.now(timezone.utc).isoformat(),
               native_recovery={"classification": result["classification"],
                                "plan_sha256": expected_plan_sha256,
                                "original_run": original, "exit_code_known": False,
                                "native_effect": result["native_effect"]})
    if result.get("preallocation_proof"):
        row["native_recovery"]["preallocation_proof"] = result["preallocation_proof"]
    if result.get("observer_proof"):
        row["native_recovery"]["observer_proof"] = result["observer_proof"]
    catalog.add_run(row)
    catalog.save(require_unchanged=True)
    return {**result, "reconciled": True, "already_reconciled": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "reconcile"))
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--expected-plan-sha256", default="")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "plan":
            result = plan(args.repo, args.run_id)
        else:
            if not args.yes:
                raise RuntimeError("Explicit native reconciliation approval required")
            result = reconcile(args.repo, args.run_id, expected_plan_sha256=args.expected_plan_sha256)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"schema": "devtool.native-run-recovery.v1", "ok": False,
                          "error": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
