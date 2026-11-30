"""Read-only RUN recovery classification and guarded undispatched retirement.

This is an adapter to the canonical RUN catalog and native transaction journals,
not another execution/recovery journal. Unknown and legacy owners stay blocked.
Only a positive pre-dispatch checkpoint permits automatic terminalization;
committed or partially executed operations continue via native transaction/session
interfaces, never by replaying the artifact or fabricating an exit code.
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


def _terminal_effect(repo: Path, run_id: str, row: dict[str, Any]) -> dict[str, Any] | None:
    """Prove a terminal native effect; never infer the lost CLI exit status."""
    from .artifacts import load_history
    from .transactions import transaction_root
    histories = [h for h in load_history(repo) if h.get("operation_id") == run_id]
    if len(histories) != 1:
        return None
    h = histories[0]
    txid = str((h.get("transaction") or {}).get("id") or "")
    intents = row.get("transaction_intents")
    if not _TX.fullmatch(txid) or (intents is not None and intents != [txid]):
        return None
    root = transaction_root(repo)
    path = root / "history" / (txid + ".json")
    if any(p.is_symlink() for p in (root, path.parent, path)) or not path.is_file():
        return None
    if path.stat().st_size > 4 * 1024 * 1024:
        return None
    raw = path.read_bytes()
    tx = json.loads(raw)
    if (tx.get("transaction_id") != txid or tx.get("repo_root") != str(repo)
            or tx.get("origin_run_id", tx.get("run_id")) != run_id
            or tx.get("status") != (h.get("transaction") or {}).get("status")
            or tx.get("artifact") != h.get("artifact")):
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
    elif tx.get("status") == "rolled-back" and h.get("status") == "rolled-back":
        receipt = tx.get("rollback_receipt") or {}
        if receipt.get("verified") is True and receipt.get("state") == "verified" and not commit:
            effect = "verified-rollback"
    if effect is None:
        return None
    return {"effect": effect, "transaction_id": txid, "commit": commit,
            "validation_status": h.get("validation_status"), "acceptance_inferred": False,
            "history_id": h.get("history_id"), "history_sha256": _digest(h),
            "transaction_sha256": hashlib.sha256(raw).hexdigest()}


def _plan(repo: Path, catalog: RunCatalog, run_id: str) -> dict[str, Any]:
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
            effect = _terminal_effect(repo, run_id, row)
            if effect:
                classification = "verified_terminal_effect_owner_gone"
            elif row.get("transaction_intents"):
                classification = "native_transaction_or_session_review"
    result = {"schema": "devtool.native-run-recovery.v1", "repository": str(repo),
              "run_id": run_id, "operation_id": row.get("operation_id"),
              "record_sha256": _digest(row), "owner": owner, "classification": classification,
              "dispatch_state": row.get("dispatch_state", "legacy-unknown"),
              "transaction_intents": row.get("transaction_intents", []),
              "active_transaction_ids": sorted(str(r.get("transaction_id")) for r in active),
              "marker_issues": issues, "attachments": attachments, "relations": relations,
              "native_effect": effect,
              "retirement_eligible": classification in {"undispatched_owner_gone", "verified_terminal_effect_owner_gone"},
              "replay_authorized": False}
    result["plan_sha256"] = _digest(result)
    return result


def plan(repo: Path, run_id: str) -> dict[str, Any]:
    repo = repo.resolve(strict=True)
    return _plan(repo, RunCatalog.open(private_run_root(repo), create=False), run_id)


def reconcile(repo: Path, run_id: str, *, expected_plan_sha256: str) -> dict[str, Any]:
    """Retire only proven never-dispatched RUNs; preserve the original row.

    A CAS catalog save prevents overwriting a concurrently updated RUN. No exit
    code, native transaction outcome or completed timestamp is invented.
    """
    repo = repo.resolve(strict=True)
    from .reservations import reservation_coordinator, active_reservations
    with reservation_coordinator(repo):
        if active_reservations(repo):
            raise RuntimeError("Native reservation active or uncertain; reconciliation refused")
        return _reconcile_locked(repo, run_id, expected_plan_sha256)


def _reconcile_locked(repo: Path, run_id: str, expected_plan_sha256: str) -> dict[str, Any]:
    catalog = RunCatalog.open(private_run_root(repo), create=False)
    result = _plan(repo, catalog, run_id)
    row = dict(catalog.runs[run_id])
    if row.get("dispatch_state") in {"reconciled-undispatched", "reconciled-terminal-effect"}:
        previous = row.get("native_recovery", {})
        if previous.get("plan_sha256") != expected_plan_sha256:
            raise RuntimeError("Prior reconciliation differs from reviewed plan")
        return {**result, "reconciled": True, "already_reconciled": True}
    if result["plan_sha256"] != expected_plan_sha256 or not result["retirement_eligible"]:
        raise RuntimeError("RUN recovery plan changed or terminalization unproven")
    original = dict(row)
    row.update(status="interrupted", dispatch_state=("reconciled-terminal-effect" if result["native_effect"] else "reconciled-undispatched"),
               reconciled_at=datetime.now(timezone.utc).isoformat(),
               native_recovery={"classification": result["classification"],
                                "plan_sha256": expected_plan_sha256,
                                "original_run": original, "exit_code_known": False,
                                "native_effect": result["native_effect"]})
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
