"""Source-bound native lifecycle plan (M33).

This is a descriptive DAG plus admission checks, not an executor. Only the
native lifecycle owns calls, locks, receipts, recovery and state changes.
The generic workflow graph validates edges; none of these nodes are configured
jobs or commands that may be submitted to the local workflow scheduler.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .core.execution_contract import NodeId
from .delivery_ci_policy import POLICY_PATH, DeliveryCIPolicyError, _validate
from .launcher_v4_package import canonical, require, sha, strict_json
from .models import WorkflowStepRef
from .native_runtime_preflight import NativePreflightError
from .native_source_identity import git_bytes
from .workflow_graph import ExecutionGraph, WorkflowNode

SCHEMA = 'devtool.native-lifecycle-plan.v1'
# Fixed reviewed native routes, never a command or function name supplied by a
# package. Conditional branches are alternatives, not mandatory successful work.
# (stage, dependencies, authority, class, scope, condition, required permission, evidence)
_STAGES = (
    ('startup', (), 'launcher_v4.run_native', 'native-boundary', 'none', 'always', None, 'verified package/runtime request'),
    ('runtime', ('startup',), 'launcher_v4_native.execute/attest_runtime', 'read-only', 'none', 'always', None, 'runtime attestation'),
    ('source', ('runtime',), 'launcher_v4_lifecycle.operate', 'read-only', 'none', 'always', None, 'repository and candidate identity'),
    ('preparation-plan', ('source',), 'native_repository.candidate_worktree', 'read-only', 'none', 'always', None, 'candidate registration preview'),
    ('postimage', ('preparation-plan',), 'launcher_v4_native.prove_post_tree/prove_history', 'read-only', 'isolated-proof', 'always', None, 'exact source and postimage tree'),
    ('validation-policy', ('postimage',), 'launcher_v4_native.verify_profile_source', 'read-only', 'none', 'always', None, 'reviewed test placement and dependencies'),
    ('recovery-plan', ('validation-policy',), 'launcher_v4_recovery.recover_package', 'read-only', 'none', 'existing-candidate', None, 'native recovery preview'),
    ('ci-policy', ('recovery-plan',), 'delivery_ci_policy/ci24_profiles', 'read-only', 'none', 'always', None, 'reviewed required CI and CI24 source'),
    ('prepare', ('recovery-plan', 'ci-policy'), 'native_repository.candidate_worktree', 'native-boundary', 'git-registration', 'missing-candidate', 'preparation', 'verified candidate registration'),
    ('prepared-recovery-check', ('prepare',), 'launcher_v4_recovery.recover_package', 'read-only', 'none', 'missing-candidate', None, 'prepared candidate recovery preview'),
    ('recover', ('prepared-recovery-check',), 'launcher_v4_recovery.recover_package', 'native-boundary', 'native-transaction', 'recovery-required', 'recovery', 'verified native recovery result'),
    ('route', ('recover',), 'launcher_v4_native.current_source/delivery_session.inventory', 'read-only', 'none', 'always', None, 'clean source and native session inventory'),
    ('apply', ('route',), 'launcher_v4_native.execute:apply', 'native-boundary', 'native-transaction', 'preimage', 'application', 'native apply receipt'),
    ('transaction', ('apply',), 'transactions.create_apply_transaction', 'native-owned-child', 'native-transaction', 'preimage', 'application', 'native transaction identity'),
    ('before-hooks', ('transaction',), 'hooks.execution.HookExecutionAdapter', 'native-owned-child', 'native-transaction', 'native-policy', 'application', 'native hook evidence'),
    ('extract', ('before-hooks',), 'runners._apply_archive', 'native-owned-child', 'target-worktree', 'preimage', 'application', 'verified extraction'),
    ('after-hooks', ('extract',), 'hooks.execution.HookExecutionAdapter', 'native-owned-child', 'native-transaction', 'native-policy', 'application', 'native hook evidence'),
    ('validate', ('after-hooks',), 'artifact_tests.run_artifact_tests', 'native-owned-local-work', 'native-transaction', 'preimage', 'application', 'required validation receipts'),
    ('commit', ('validate',), 'cli._maybe_commit_after_apply', 'native-owned-child', 'native-transaction', 'preimage', 'application', 'verified committed postimage'),
    ('publish-result', ('commit',), 'cli._complete_apply_transaction/transactions.resume_transaction_result_publication', 'native-owned-child', 'native-transaction', 'preimage', 'application', 'bound native result and session'),
    ('rollback', ('transaction',), 'transactions.rollback_transaction', 'native-owned-child', 'native-transaction', 'native-failure-only', None, 'verified native rollback, not inferred from failure'),
    ('continue', ('route',), 'launcher_v4_native.session_for', 'read-only', 'none', 'committed-with-session', None, 'verified existing session'),
    ('adopt', ('route',), 'launcher_v4_native.execute:adopt', 'native-boundary', 'native-session', 'committed-without-session', 'recovery', 'verified adopted session'),
    ('session', ('publish-result', 'continue', 'adopt'), 'launcher_v4_native.session_for', 'native-boundary', 'none', 'one-successful-route', None, 'exact bound session'),
    ('remote-policy', ('session',), 'launcher_contract_v3.required_ci_preflight', 'read-only', 'none', 'remote-selected', None, 'current committed CI policy'),
    ('deliver', ('remote-policy',), 'launcher_contract_v3.push_pr/verify_remote_session', 'native-boundary', 'remote-branch-pr', 'remote-selected', 'remote_delivery', 'verified remote head/PR receipt'),
    ('required-ci', ('deliver',), 'launcher_v4_native._watch', 'external-observation', 'none', 'required-policy-present', 'remote_delivery', 'required CI observation'),
    ('ci24', ('required-ci',), 'launcher_v4_native._ci24', 'external-observation', 'none', 'ci24-observation-selected', 'remote_delivery', 'verified CI24 receipt'),
    ('reconcile', ('session', 'required-ci', 'ci24'), 'launcher_v4_lifecycle.operate', 'native-boundary', 'none', 'always', None, 'native result, separate qualification gates'),
)


def reviewed_ci_policy(root: Path, manifest: dict, payload: dict[str, bytes], *, required: bool) -> dict:
    """Review exact postimage policy before any mutation, not mutable HEAD.

    The existing native delivery policy loader still rechecks the actual
    committed file before remote writes. Absence is optional, not CI success.
    """
    source = manifest['source']
    from .launcher_validation_contract import deletion_paths
    require(POLICY_PATH not in deletion_paths(manifest), 'required CI policy deletion refused', code='REQUIRED_CI_POLICY_DELETION_REFUSED')
    try:
        parent = git_bytes(root, 'ls-tree', '-z', source['source_sha'], '--', 'config')
        if parent:
            require(parent.count(b'\0') == 1 and parent.startswith(b'040000 tree ')
                    and parent.endswith(b'\tconfig\0'), 'unsafe required CI policy parent', code='REQUIRED_CI_UNSAFE_REQUIRED_CI_POLICY_PARENT')
        if POLICY_PATH in payload:
            raw = payload[POLICY_PATH]
        else:
            rows = git_bytes(root, 'ls-tree', '-z', source['source_sha'], '--', POLICY_PATH)
            if not rows:
                return {'status': 'ABSENT_OPTIONAL'}
            require(rows.count(b'\0') == 1, 'ambiguous required CI source policy', code='REQUIRED_CI_AMBIGUOUS_REQUIRED_CI_SOURCE_POLICY')
            meta, path = rows.rstrip(b'\0').split(b'\t', 1)
            mode, kind, blob = meta.decode('ascii').split()
            require(path == POLICY_PATH.encode() and kind == 'blob' and mode in ('100644', '100755'),
                    'unsafe required CI source policy', code='REQUIRED_CI_UNSAFE_REQUIRED_CI_SOURCE_POLICY')
            require(int(git_bytes(root, 'cat-file', '-s', blob)) <= 65536, 'oversized required CI source policy', code='REQUIRED_CI_OVERSIZED_REQUIRED_CI_SOURCE_POLICY')
            raw = git_bytes(root, 'cat-file', 'blob', blob)
        require(len(raw) <= 65536, 'oversized required CI source policy', code='REQUIRED_CI_OVERSIZED_REQUIRED_CI_SOURCE_POLICY')
        policy = _validate(strict_json(raw), expected_repository=source['repository'],
                           expected_base=manifest['delivery']['base'], digest=sha(raw))
        return {'status': 'REVIEWED_SOURCE', **policy.receipt()}
    except (DeliveryCIPolicyError, NativePreflightError, ValueError, OSError, UnicodeError):
        require(not required, 'reviewed required CI policy refused before mutation', code='REQUIRED_CI_REVIEWED_REQUIRED_CI_POLICY_REFUSED_BEFORE_MUTATION')
        return {'status': 'UNVERIFIED'}


@dataclass(frozen=True)
class LifecyclePlan:
    graph: ExecutionGraph
    binding: dict
    permissions: dict
    selection: dict
    qualification: dict

    def __post_init__(self):
        # Existing DAG implementation checks duplicate/missing nodes and cycles.
        self.graph.topological_order()

    def preflight_permissions(self) -> None:
        """Refuse known missing approvals before *any* native mutation."""
        if self.selection['snapshot_only']:
            return
        if 'merge' in self.permissions:
            self.authorize('merge-write')
            return
        if self.selection['preparation'].startswith('CREATE_'):
            self.authorize('prepare')
        if self.selection['recovery_required']:
            self.authorize('recover')
        if self.selection['operation'] == 'apply' or (
                self.selection['operation'] == 'resolve-after-recovery' and
                self.selection['candidate_source'] == self.binding['source_sha']):
            self.authorize('apply')
        elif self.selection['operation'] == 'adopt':
            self.authorize('adopt')
        if self.selection['remote_selected']:
            self.authorize('deliver')

    def authorize(self, stage: str) -> None:
        """Admission only; never execute graph nodes or replace native checks."""
        node = next((n for n in self.graph.nodes if n.ref.name == stage), None)
        if 'merge' in self.permissions:
            require(node is not None and stage in ('merge-intent', 'merge-write', 'merge-confirm')
                    and not self.selection['snapshot_only'] and self.selection['operation'] == 'merge'
                    and self.permissions['merge'], 'separate native merge approval required', code='MERGE_APPROVAL_REQUIRED')
            return
        require(node is not None and stage in ('prepare','recover','apply','adopt','deliver'),
                'unknown lifecycle mutation stage', code='AUTH_UNKNOWN_LIFECYCLE_MUTATION_STAGE')
        permission = node.metadata['permission']
        require(not self.selection['snapshot_only'], 'diagnosis must be read-only', code='AUTH_DIAGNOSIS_MUST_BE_READ_ONLY')
        if stage == 'prepare':
            require(self.permissions['preparation'] and self.permissions['application'],
                    'missing worktree requires preparation and apply approvals', code='PREPARATION_APPROVAL_REQUIRED')
        elif stage == 'recover':
            require(self.permissions['recovery'], 'native interruption requires explicit recovery approval', code='RECOVERY_APPROVAL_REQUIRED')
        elif stage == 'adopt':
            require(self.permissions['recovery'], 'committed operation requires explicit native adoption approval', code='ADOPTION_APPROVAL_REQUIRED')
        elif stage == 'apply':
            require(self.permissions['application'], 'native apply requires explicit approval', code='APPLY_APPROVAL_REQUIRED')
        elif permission:
            require(self.permissions[permission], 'native lifecycle permission required', code='REMOTE_APPROVAL_REQUIRED' if stage=='deliver' else 'AUTH_NATIVE_LIFECYCLE_PERMISSION_REQUIRED')
        if stage == 'deliver':
            require(self.qualification['required_ci']['status'] != 'UNVERIFIED',
                    'reviewed required CI policy refused before mutation', code='REQUIRED_CI_REVIEWED_REQUIRED_CI_POLICY_REFUSED_BEFORE_MUTATION')

    def confirm_source(self, actual: dict) -> None:
        """A known committed operation cannot regress into another apply."""
        observed = self.selection['candidate_source']
        if observed is not None and observed != self.binding['source_sha'] and not self.selection['recovery_required']:
            require(actual['source_sha'] == observed and actual['source_tree'] == self.binding['expected_post_tree'],
                    'committed candidate changed after lifecycle plan; no replay', code='LIFECYCLE_COMMITTED_CANDIDATE_CHANGED_AFTER_LIFECYCLE_PLAN_NO_REPLAY')

    def to_dict(self) -> dict:
        value = {'schema': SCHEMA, 'identity': self.binding, 'permissions': self.permissions,
                 'selection': self.selection, 'qualification': self.qualification,
                 'graph': self.graph.as_dict(), 'execution_mode': 'native-owned',
                 'join_semantics': 'selected branches only; rollback never satisfies success join',
                 'execution_ref': None}
        return {**value, 'plan_sha256': sha(canonical(value))}


def build_plan(args, package, manifest: dict, post: str, destination: Path,
               runtime: Path, primary: Path | None, preparation: dict,
               recovery: dict | None, placement: dict, ci24: dict, policy: dict,
               *, candidate_source: str | None, committed_route: dict | None = None) -> LifecyclePlan:
    source = manifest['source']
    # Hash local canonical paths rather than publish private paths in a new
    # graph identity. Existing native receipts retain exact paths as needed.
    binding = {'repository': source['repository'], 'origin': source['repository'].casefold(),
               'branch': source['branch'], 'base_branch': manifest['delivery']['base'],
               'target_binding': sha(str(destination).encode()),
               'primary_binding': sha(str(primary).encode()) if primary else None,
               'runtime_binding': sha(str(runtime).encode()),
               'source_sha': source['source_sha'], 'source_tree': source['source_tree'],
               'expected_post_tree': post, 'runtime_sha': args.runtime_commit,
               'runtime_tree': args.runtime_tree, 'package_sha256': package.digest,
               'package_protocol': package.protocol, 'entry_id': args.entry or package.current,
               'validation_profile_sha256': sha(canonical(package.profile(args.entry or package.current))),
               'native_plan_sha256': sha(canonical(manifest['plan'])),
               'runtime_compatibility': manifest['devtool']['runtime_compatibility']}
    # Logical node identities remain stable across approvals, resume, recovery
    # and presentation sessions for the same source/package/worktree binding.
    root = 'lifecycle-' + sha(canonical(binding))[:24]
    permissions = {'preparation': bool(args.approve_prepare), 'application': bool(args.approve_apply),
                   'recovery': bool(args.approve_recovery), 'remote_delivery': bool(args.approve_remote),
                   # Existing lifecycle only observes CI24; never dispatches it.
                   'ci24_dispatch': False}
    require(not args.ci24 or (args.approve_remote and ci24['status'] == 'REVIEWED_SOURCE'),
            'CI24 provider not verified; no delivery or deferral', code='CI24_PROVIDER_UNVERIFIED')
    require(not (args.approve_remote and placement['hosted_modules'] and not args.ci24),
            'hosted deferral requires explicit CI24 observation', code='CI24_OBSERVATION_REQUIRED')
    require(not (args.approve_remote and policy['status'] == 'UNVERIFIED'),
            'reviewed required CI policy refused before mutation', code='REQUIRED_CI_REVIEWED_REQUIRED_CI_POLICY_REFUSED_BEFORE_MUTATION')
    selection = {'snapshot_only': args.action == 'diagnose',
                 'preparation': preparation['disposition'],
                 'recovery_required': recovery is not None and recovery.get('ready') is not True,
                 'candidate_source': candidate_source,
                 'operation': ('resolve-after-recovery' if recovery is not None and recovery.get('ready') is not True
                               else 'apply' if candidate_source in (None, source['source_sha'])
                               else (committed_route or {}).get('operation', 'continue-or-adopt')),
                 'committed_evidence': committed_route,
                 'remote_selected': bool(args.approve_remote), 'ci24_observation_selected': bool(args.ci24),
                 'checks': args.checks, 'interval': args.interval, 'ci24_checks': args.ci24_checks}
    # Applicability describes the reviewed plan, not an execution outcome.
    # Conditional stages retain their keys even when not selected.
    operation = selection['operation']
    route_unknown = operation in ('resolve-after-recovery', 'continue-or-adopt')
    conditions = {'always': 'selected',
                  'existing-candidate': 'selected' if candidate_source else 'not-selected',
                  'missing-candidate': 'selected' if candidate_source is None else 'not-selected',
                  'recovery-required': 'selected' if selection['recovery_required'] else
                                       'conditional' if candidate_source is None else 'not-selected',
                  'preimage': 'conditional' if route_unknown else 'selected' if operation == 'apply' else 'not-selected',
                  'native-policy': 'conditional' if route_unknown or operation == 'apply' else 'not-selected',
                  'native-failure-only': 'conditional' if route_unknown or operation == 'apply' else 'not-selected',
                  'committed-with-session': 'conditional' if route_unknown else 'selected' if operation == 'continue' else 'not-selected',
                  'committed-without-session': 'conditional' if route_unknown else 'selected' if operation == 'adopt' else 'not-selected',
                  'one-successful-route': 'selected',
                  'remote-selected': 'selected' if args.approve_remote else 'not-selected',
                  'required-policy-present': 'selected' if args.approve_remote and policy['status'] == 'REVIEWED_SOURCE' else 'not-selected',
                  'ci24-observation-selected': 'selected' if args.ci24 else 'not-selected'}
    stages = _STAGES
    if getattr(args,'merge_after_ci',False):
        # Native merge lane owns its own detailed graph/permission and intent.
        # This parent node is descriptive, not a second mutation authority.
        permissions['guarded_merge_approval'] = bool(getattr(args,'approve_merge',False))
        selection['merge_after_ci'] = True
        selection['expected_merge_plan'] = getattr(args,'expected_plan',None)
        merge_stage = ('guarded-merge', ('session','required-ci','ci24'),
                       'delivery_merge_after_ci / delivery_pr_merge', 'native-boundary',
                       'remote-pr', 'remote-selected', 'guarded_merge_approval',
                       'reviewed exact plan, merge readback and separate push CI')
        final = _STAGES[-1]
        stages = (*_STAGES[:-1], merge_stage, (final[0], (*final[1], 'guarded-merge'), *final[2:]))
    ids = {stage: str(NodeId.dynamic(parent_id=root, kind='stage', key=stage)) for stage, *_ in stages}
    nodes = []
    for i, (stage, deps, authority, kind, scope, condition, permission, evidence) in enumerate(stages):
        nodes.append(WorkflowNode(ids[stage], root, 'native-lifecycle', i,
                                  WorkflowStepRef(raw=stage, kind='native-boundary', name=stage, step_id=stage),
                                  tuple(ids[d] for d in deps),
                                  {'authority': authority, 'class': kind, 'write_scope': scope,
                                   'condition': condition, 'applicability': conditions[condition],
                                   'dependency_mode': 'one-selected-route' if stage == 'session' else 'selected-predecessors',
                                   'trigger': 'native-rollback-required' if stage == 'rollback' else 'native-route',
                                   'permission': permission, 'success_evidence': evidence,
                                   'on_failure': 'native-refusal-or-recovery', 'on_refusal': 'no-implicit-retry',
                                   'on_skip': 'conditional-not-applicable', 'on_cancel': 'native-cancellation',
                                   'on_interruption': 'native-recovery-required-if-applicable',
                                   'scheduler_eligible': False, 'parallel_eligible': False}))
    graph = ExecutionGraph(root, 'native-lifecycle', tuple(nodes))
    return LifecyclePlan(graph, binding, permissions, selection,
                         {'required_ci': policy, 'ci24': ci24, 'test_placement': placement,
                          'source': 'VERIFIED_PREFLIGHT', 'package': 'VERIFIED_INPUT',
                          'native_local': 'PENDING', 'owner_native': 'PENDING',
                          'required_ci_acceptance': 'PENDING', 'ci24_acceptance': 'PENDING',
                          'device': 'PENDING', 'release': 'PENDING'})


# A separately selected continuation, never an ordinary apply/deliver successor.
# Conditional predecessors represent the observed route (new write or readback).
_MERGE_STAGES = (
    ('session', (), 'delivery_pr_merge._binding', 'read-only', None),
    ('provider', ('session',), 'delivery_pr_merge._repo/_pr', 'read-only', None),
    ('merge-plan', ('provider',), 'delivery_pr_merge._open_plan', 'read-only', None),
    ('merge-approval', ('merge-plan',), 'delivery_pr_merge.run', 'read-only', 'merge'),
    ('required-ci', ('merge-approval',), 'delivery_github.observe_ci', 'external-observation', None),
    ('ci24', ('required-ci',), 'qualification_workflows.ci24_track', 'external-observation', None),
    ('final-ci', ('ci24',), 'delivery_github.observe_ci', 'external-observation', None),
    ('merge-intent', ('final-ci',), 'delivery_session.record_intent', 'native-boundary', 'merge'),
    ('merge-write', ('merge-intent',), 'delivery_provider.merge_pr_once', 'native-boundary', 'merge'),
    ('merge-readback', ('provider', 'merge-write'), 'delivery_pr_merge._merged', 'external-observation', None),
    ('merge-confirm', ('merge-readback',), 'delivery_session.confirm_intent', 'native-boundary', 'merge'),
    ('postmerge', ('merge-readback',), 'delivery_pr_merge._postmerge', 'external-observation', None),
    ('reconcile', ('provider', 'merge-plan', 'merge-readback', 'merge-confirm', 'postmerge'),
     'delivery_pr_merge.run', 'native-boundary', None),
)


def build_merge_continuation(operation, binding, record, *, approved=False, acknowledged=False):
    require(operation in ('merge-plan', 'merge', 'merge-status', 'postmerge'), 'unknown merge continuation', code='LIFECYCLE_UNKNOWN_MERGE_CONTINUATION')
    identity = {**binding, 'source_sha': binding['head_sha'],
                'branch': binding['head'], 'expected_post_tree': binding['source_tree'],
                'runtime_sha': None,
                'package_sha256': (record.get('native_apply') or {}).get('artifact_sha256')}
    root = 'merge-continuation-' + sha(canonical(identity))[:24]
    permissions = {'preparation': False, 'application': False, 'recovery': False,
                   'remote_delivery': False, 'ci24_dispatch': False,
                   'merge': operation == 'merge' and approved is True and acknowledged is True}
    selected = {'session', 'provider', 'reconcile'}
    conditional = {'merge-readback'}
    if operation == 'merge-plan':
        conditional.add('merge-plan')
    elif operation == 'merge':
        conditional.update({'merge-plan', 'merge-approval', 'required-ci', 'ci24', 'final-ci',
                            'merge-intent', 'merge-write', 'merge-confirm'})
    elif operation == 'postmerge':
        conditional.add('postmerge')
    ids = {name: str(NodeId.dynamic(parent_id=root, kind='stage', key=name))
           for name, *_ in _MERGE_STAGES}
    nodes = tuple(WorkflowNode(ids[name], root, 'native-lifecycle', index,
                               WorkflowStepRef(raw=name, kind='native-boundary', name=name, step_id=name),
                               tuple(ids[dep] for dep in deps),
                               {'authority': authority, 'class': kind,
                                'write_scope': 'remote-pr' if name == 'merge-write' else
                                'native-session' if name in ('merge-intent', 'merge-confirm') else 'none',
                                'permission': permission,
                                'applicability': 'selected' if name in selected else
                                'conditional' if name in conditional else 'not-selected',
                                'dependency_mode': 'selected-predecessors', 'scheduler_eligible': False,
                                'parallel_eligible': False, 'on_refusal': 'no-implicit-retry'})
                  for index, (name, deps, authority, kind, permission) in enumerate(_MERGE_STAGES))
    return LifecyclePlan(ExecutionGraph(root, 'native-lifecycle', nodes), identity, permissions,
                         {'operation': operation, 'snapshot_only': operation != 'merge',
                          'session_id': binding['session_id']},
                         {'required_ci_acceptance': 'PENDING', 'ci24_acceptance': 'PENDING',
                          'postmerge': 'PENDING', 'device': 'PENDING', 'release': 'PENDING'})
