from __future__ import annotations

import os
import re
from pathlib import Path

from .artifacts import artifact_validation_refs, artifact_validation_tests
from .config import SUPPORTED_RUNNERS, load_project_config
from .models import CommandSpec, OperationResult, Issue
from .overlay_observation import overlay_boundary
from .runners import run_specs
from .test_declarations import command_specs


def _load_validation_config(repo_root, manifest):
    config = load_project_config(str(repo_root), None, allow_ambiguous_target=True)
    artifact_target = str((manifest or {}).get("target") or "").strip()
    if artifact_target and config.targets and artifact_target not in config.targets:
        raise ValueError(f"Unknown artifact validation target: {artifact_target!r}")
    if artifact_target and artifact_target in config.targets and config.selected_target != artifact_target:
        config = load_project_config(
            str(repo_root),
            None,
            target_name=artifact_target,
            allow_ambiguous_target=True,
        )
    return config


def _is_forward_unittest(declaration):
    """Identify only the immutable, required repository-relative unittest route."""
    from .launcher_v4_package import UNIT_BOOT

    argv = declaration.get("command", [])
    return (declaration.get("runner") == "python" and declaration.get("required") is True
            and re.fullmatch(r"forward-unittest-[1-9][0-9]*", declaration.get("id", ""))
            and len(argv) == 5 and argv[:4] == ["python3", "-B", "-c", UNIT_BOOT])


def _declared_test_environment(repo_root, cwd, declaration, config_env):
    """Preserve sibling imports for the exact reviewed forward-unittest command.

    The immutable carrier imports the test by its qualified module name, while
    normal unittest discovery also exposes its containing directory. Supply
    that directory only to this child; do not alter the command, parent Python
    path, required status, or the execution of other validation declarations.
    """
    from .launcher_v4_package import UNIT_MODULE

    env = dict(config_env)
    if not _is_forward_unittest(declaration):
        return env
    path = declaration["command"][4]
    if not UNIT_MODULE.fullmatch(path):
        raise ValueError("Invalid forward unittest module path")
    root = Path(repo_root).resolve(strict=True)
    if Path(cwd).resolve(strict=True) != root:
        raise ValueError("Forward unittest requires the exact repository root")
    module = root / path
    if module.resolve(strict=True) != module or not module.is_file():
        raise ValueError("Forward unittest requires a regular non-symlink source module")
    parent = str(module.parent)
    if os.pathsep in parent:
        raise ValueError("Forward unittest directory contains an environment path separator")
    existing = env.get("PYTHONPATH", os.environ.get("PYTHONPATH", ""))
    env["PYTHONPATH"] = parent + (os.pathsep + existing if existing else "")
    return env


def _run_specs(config, specs, *, verbose, dry_run, log_path, tasker_progress):
    return run_specs(
        config,
        specs,
        verbose=verbose,
        dry_run=dry_run,
        continue_on_error=True,
        log_path=log_path,
        tasker_progress=tasker_progress,
    )


def _plan_validation_ref(config, declaration):
    """Resolve all references before any validation process is launched."""
    kind = str(declaration.get("kind") or "")
    name = str(declaration.get("name") or "")
    ref = str(declaration.get("ref") or f"{kind}:{name}")
    if kind == "test":
        specs = command_specs(config, [name])
    elif kind == "workflow":
        from .workflow_runtime import build_workflow_specs
        from .workflow_scheduler import build_execution_plan_from_specs
        specs = build_workflow_specs(config, name)
        # The same native scheduler owns admission and scope/resource policy.
        if not specs or build_execution_plan_from_specs(config, specs) is None:
            raise ValueError(f"Artifact validation workflow {ref!r} has no executable graph")
    else:
        raise ValueError(f"Unsupported artifact validation ref kind: {kind!r}")
    if not specs:
        raise ValueError(f"Artifact validation ref {ref!r} has no executable checks")
    for spec in specs:
        spec.metadata = {**dict(spec.metadata or {}), "artifact_validation_ref": ref}
        if kind == "workflow":
            spec.metadata["artifact_validation_workflow"] = name
    return kind, ref, name, specs


def _run_validation_ref(config, planned, *, verbose, dry_run, log_path, tasker_progress, execution_args):
    kind, ref, name, specs = planned
    if kind == "test":
        return _run_specs(config, specs, verbose=verbose, dry_run=dry_run,
                          log_path=log_path, tasker_progress=tasker_progress)
    from argparse import Namespace
    from copy import copy
    from .cli import _run_specs_for_args
    args = copy(execution_args) if execution_args is not None else Namespace(json=True)
    args.verbose, args.dry_run = verbose, dry_run
    results, raw = _run_specs_for_args(
        config, specs, args, continue_on_error=True, log_path=log_path,
        tasker_progress=tasker_progress, require_complete_graph=True,
    )
    plan = getattr(args, "_devtool_workflow_execution_plan", None)
    for result in results:
        result.metadata = {
            **dict(result.metadata or {}),
            "artifact_validation_ref": ref,
            "artifact_validation_workflow": name,
            "artifact_validation_workflow_parallel": bool(plan and plan.parallel_effective),
        }
    return results, raw


def _required_result_guard(specs, results, *, dry_run):
    """Do not let synthetic blocked/skipped nodes satisfy a required check.

    Preserve original results for receipts and append an explicit failed gate.
    Canonical evidence reuse is represented as a non-skipped result by runners.
    """
    if dry_run:
        return results
    missing = len(results) != len(specs)
    skipped = [r for r in results if r.skipped and r.metadata.get("required", True)]
    if missing or skipped:
        message = ("Artifact validation result inventory incomplete" if missing else
                   "Required artifact validation did not execute: " + ", ".join(r.name for r in skipped))
        results = [*results, OperationResult(
            "artifact-validation-required-checks", [], 2, 0.0, message,
            [Issue("error", "artifact-validation-required-checks", "validation", "REQUIRED_CHECK_INCOMPLETE", message)],
            failure_kind="required_validation_not_executed",
            metadata={"required": True, "expected_results": len(specs), "observed_results": len(results)},
        )]
    return results


@overlay_boundary('validation','declared required tests',optional=True)
def run_artifact_tests(repo_root, manifest, *, verbose=False, dry_run=False, log_path=None, tasker_progress=None, execution_args=None):
    declarations = artifact_validation_tests(manifest)
    references = artifact_validation_refs(manifest)
    if not declarations and not references:
        return [], ""
    config = _load_validation_config(repo_root, manifest)
    results = []
    raw_sections = []

    specs = []
    for declaration in declarations:
        if "ref" in declaration:
            specs.extend(command_specs(config, [declaration["ref"]]))
            continue
        runner = str(declaration.get("runner") or "").strip()
        if runner not in SUPPORTED_RUNNERS or runner in {"auto", "unknown"}:
            supported = ", ".join(sorted(item for item in SUPPORTED_RUNNERS if item not in {"auto", "unknown"}))
            raise ValueError(
                f"Artifact validation test {declaration.get('id')!r} declares unsupported runner "
                f"{runner!r}. Supported runners: {supported}"
            )
        # Forward unittest paths are repository-relative, not build-target-relative.
        # Preserve explicit cwd and let the existing exact-root guard reject drift.
        if _is_forward_unittest(declaration):
            default_cwd = str(Path(repo_root).resolve(strict=True))
        else:
            default_cwd = str(config.project_root or config.repo_root)
        cwd = declaration.get("cwd") or default_cwd
        test_metadata = {
            "test_spec_id": declaration["id"],
            "test_runner": declaration["runner"],
            "runner": declaration["runner"],
            "canonical_test": True,
            "artifact_validation_test": True,
            "required": declaration["required"],
        }
        if _is_forward_unittest(declaration):
            test_metadata["test_framework"] = "unittest"
        task = str(declaration.get("task") or "").strip()
        if task:
            from .project_runners import build_gradle_task_specs
            planned = build_gradle_task_specs(
                config, declaration["runner"], [task],
                name=f"artifact-test:{declaration['id']}",
                action="test",
                env_override=dict(config.env),
                root_override=cwd,
            )
            for spec in planned:
                spec.metadata = {
                    **dict(spec.metadata or {}),
                    **test_metadata,
                    "gradle_semantic_request": True,
                    "artifact_gradle_task": task,
                }
                specs.append(spec)
            continue
        specs.append(CommandSpec(
            name=f"artifact-test:{declaration['id']}",
            argv=list(declaration["command"]),
            cwd=cwd,
            env=_declared_test_environment(repo_root, cwd, declaration, config.env),
            metadata=test_metadata,
        ))
    planned_refs = [_plan_validation_ref(config, declaration) for declaration in references]
    if len({(kind, name) for kind, _, name, _ in planned_refs}) != len(planned_refs):
        raise ValueError("Duplicate artifact validation reference")
    if specs:
        from .gradle_ingress import converge_gradle_specs
        specs = converge_gradle_specs(config, specs, default_origin="artifact")
        local_results, raw = _run_specs(
            config, specs, verbose=verbose, dry_run=dry_run,
            log_path=log_path, tasker_progress=tasker_progress,
        )
        results.extend(_required_result_guard(specs, local_results, dry_run=dry_run))
        if raw:
            raw_sections.append(raw)

    for planned in planned_refs:
        local_results, raw = _run_validation_ref(
            config, planned, verbose=verbose, dry_run=dry_run,
            log_path=log_path, tasker_progress=tasker_progress, execution_args=execution_args,
        )
        results.extend(_required_result_guard(planned[3], local_results, dry_run=dry_run))
        if raw:
            raw_sections.append(raw)

    return results, "\n\n".join(raw_sections)
