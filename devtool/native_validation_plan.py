"""Versioned, data-only projection of Devtool's existing validation authority.

The projection never chooses a runner or executes tests. It rejects an
executable overlay that promises validation without a verifiable executable
check, while retaining the old ZIP/launcher contracts unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from .native_refusal import NativeValueRefusal
from typing import Any, Mapping

PLAN_SCHEMA = 'devtool.native-validation-plan.v1'


@dataclass(frozen=True, slots=True)
class NativeValidationPlan:
    schema: str
    mode: str
    required: bool
    phases: tuple[str, ...]
    task_count: int
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return dict(schema=self.schema, mode=self.mode, required=self.required,
                    phases=list(self.phases), task_count=self.task_count, evidence=self.evidence)


def normalize(manifest: Mapping[str, Any]) -> NativeValidationPlan:
    from .artifacts import (artifact_validation_policy, artifact_validation_tests,
                            artifact_validation_refs, artifact_validation_tasks,
                            artifact_validation_script)
    validation = manifest.get('validation')
    policy = artifact_validation_policy(dict(manifest))
    checks: list[str] = []
    if artifact_validation_script(dict(manifest)):
        checks.append('script')
    if artifact_validation_tasks(dict(manifest)):
        checks.append('tasks')
    if artifact_validation_tests(dict(manifest)):
        checks.append('tests')
    if artifact_validation_refs(dict(manifest)):
        checks.append('refs')
    if any(policy.get(key) for key in ('pytest_tests', 'pytest_markers', 'pytest_k')):
        checks.append('pytest')
    # Built-in phases execute only where explicitly enabled in a required
    # plan; there is no inference that a disabled phase somehow passed.
    for phase in ('restore', 'build', 'test'):
        # Declared tasks own the whole native execution plan even when legacy
        # manifest defaults leave restore/build/test implicitly true.
        if 'tasks' not in checks and policy.get(phase) and (validation is not None and policy.get('required')):
            checks.append(phase)
    executable = manifest.get('executable_overlay') is not None
    static = bool(validation.get('static_only') is True) if isinstance(validation, dict) else False
    if executable:
        if not isinstance(validation, dict):
            raise NativeValueRefusal('Executable overlay requires validation declaration', code='VALIDATION_PLAN_EXECUTABLE_OVERLAY_REQUIRES_VALIDATION_DECLARATION')
        # Native validation.tasks is an exclusive execution path. Do not
        # promise script, declared test/reference or builtin phase evidence
        # that the task runner would never execute.
        if 'tasks' in checks and (
            any(kind in checks for kind in ('script', 'tests', 'refs'))
            or any(validation.get(phase) is True for phase in ('restore', 'build', 'test'))
        ):
            raise NativeValueRefusal('Exclusive validation.tasks cannot combine with other executable checks', code='VALIDATION_PLAN_EXCLUSIVE_VALIDATION_TASKS_CANNOT_COMBINE_WITH_OTHER_EXECUTABLE_CHECKS')
        if 'tests' in checks and not any(t.get('required', True) for t in artifact_validation_tests(dict(manifest))):
            checks.remove('tests')
        if static:
            if (any(validation.get(phase) is not False for phase in ('restore', 'build', 'test'))
                    or any(k in checks for k in ('script', 'tasks', 'tests', 'refs', 'pytest'))):
                raise NativeValueRefusal('Static-only executable validation must explicitly disable all executable phases', code='VALIDATION_PLAN_STATIC_ONLY_EXECUTABLE_VALIDATION_MUST_EXPLICITLY_DISABLE_ALL_EXECUTABLE_PHASES')
            if policy.get('required') is True:
                raise NativeValueRefusal('Static-only validation cannot also be required', code='VALIDATION_PLAN_STATIC_ONLY_VALIDATION_CANNOT_ALSO_BE_REQUIRED')
            reason = validation.get('static_justification')
            if (not isinstance(reason, str) or not 12 <= len(reason.strip()) <= 320):
                raise NativeValueRefusal('Static-only executable validation needs explicit bounded justification', code='VALIDATION_PLAN_STATIC_ONLY_EXECUTABLE_VALIDATION_NEEDS_EXPLICIT_BOUNDED_JUSTIFICATION')
            return NativeValidationPlan(PLAN_SCHEMA, 'static-only', False, (), 0,
                                        'static-only-not-runtime-qualified')
        if policy.get('required') is not True or not checks:
            raise NativeValueRefusal('Executable overlay requires a nonempty native validation plan', code='VALIDATION_PLAN_EXECUTABLE_OVERLAY_REQUIRES_A_NONEMPTY_NATIVE_VALIDATION_PLAN')
    if static:
        raise NativeValueRefusal('Static-only mode is reserved for explicit executable profile', code='VALIDATION_PLAN_STATIC_ONLY_MODE_IS_RESERVED_FOR_EXPLICIT_EXECUTABLE_PROFILE')
    required = bool(policy.get('required'))
    return NativeValidationPlan(PLAN_SCHEMA, 'required' if required else 'legacy',
                                required, tuple(dict.fromkeys(checks)), len(checks),
                                'pending-native-execution' if required else 'not-required')
