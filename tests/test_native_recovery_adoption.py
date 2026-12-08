"""Actual Git bundle and canonical CLI tests; all GitHub transport is simulated."""
from __future__ import annotations

import base64
import copy
import hashlib
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from devtool.recovery import adoption as a, engine as rr, credentials, qualification as ci

REPO = 'Mikeyphw/ObtainX'
ID = 1477853679
NUMBER = 10
PATH = '.github/workflows/ci.yml'
NAME = 'Source contracts'
ACK = f'{REPO}@{ID}'
PR_ACK = f'{REPO}#{NUMBER}'


class AdoptionTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], capture_output=True,
                              text=True, check=True).stdout.strip()

    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix='recovery-adoption-test-')
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        historical = patch.object(rr, 'DEFAULT_ROOT', self.root / 'historical-recovery')
        historical.start(); self.addCleanup(historical.stop)
        canonical = patch.object(a, 'DEFAULT_ROOT', self.root / 'canonical-adoption')
        canonical.start(); self.addCleanup(canonical.stop)
        self.repo = self.root / 'git'
        self.repo.mkdir()
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.policy = {'schema_version': 1, 'repository': REPO, 'base_branch': 'main',
                       'event': 'pull_request', 'release_qualification': 'separate',
                       'required_workflows': [{'name': NAME, 'workflow_id': 100}]}
        (self.repo / PATH).parent.mkdir(parents=True)
        (self.repo / PATH).write_text('name: Source contracts\non: pull_request\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo test\n')
        (self.repo / 'config').mkdir()
        (self.repo / 'config/delivery-required-ci.json').write_text(json.dumps(self.policy))
        self.git('add', '.'); self.git('commit', '-m', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('switch', '-c', 'feature')
        (self.repo / 'feature.txt').write_text('change')
        self.git('add', '.'); self.git('commit', '-m', 'feature')
        self.head = self.git('rev-parse', 'HEAD')
        self.git('switch', 'main')
        self.refs = {'refs/heads/main': self.base, 'refs/heads/feature': self.head}
        self.info = {'id': ID, 'full_name': REPO, 'default_branch': 'main', 'permissions': {'admin': True}}
        self.pr = {'number': NUMBER, 'state': 'open', 'merged_at': None, 'draft': True,
                   'head': {'sha': self.head, 'ref': 'feature', 'repo': {'id': ID}},
                   'base': {'sha': self.base, 'ref': 'main', 'repo': {'id': ID}}}
        self.permission = {'enabled': False, 'allowed_actions': None, 'sha_pinning_required': True}
        self.registry = [{'id': 200, 'name': NAME, 'path': PATH, 'state': 'active'}]
        self.config = {'branch_protections': {'main': {'required_status_checks': {'strict': True, 'contexts': ['source-contracts']}, 'enforce_admins': {'enabled': True}}},
                       'secrets': {'actions': [], 'dependabot': [], 'codespaces': []}, 'environments': {}, 'organization': {'status': 'not-applicable'}}
        self.events = []
        self.runs = []
        self.jobs = []
        self.writes = []
        self.lost = None
        self.admin = {'login': 'fixture', 'repository': REPO, 'repository_id': ID, 'admin': True}
        for obj, name, func in [(rr, 'repo_info', lambda repo: copy.deepcopy(self.info)),
                                (rr, 'live_refs', lambda repo: self.refs.copy()),
                                (rr, 'remote_url', lambda repo: str(self.repo)),
                                (rr, 'capture_configuration', lambda repo, info: copy.deepcopy(self.config)),
                                (rr, 'api', self.api), (rr, 'collect', self.collect),
                                (credentials, '_admin_observation', lambda repo, rid: self.admin.copy())]:
            p = patch.object(obj, name, side_effect=func)
            p.start(); self.addCleanup(p.stop)

    def api(self, endpoint, *, method='GET', payload=None, **kwargs):
        if method != 'GET':
            self.writes.append((method, endpoint, copy.deepcopy(payload)))
        if endpoint == 'user':
            return {'login': 'fixture'}
        if endpoint == f'repos/{REPO}/actions/permissions':
            if method == 'PUT':
                self.permission = dict(payload)
                if self.lost == 'activation':
                    self.lost = None
                    raise rr.Refused('lost activation response')
            return copy.deepcopy(self.permission)
        if endpoint == f'repos/{REPO}/pulls/{NUMBER}':
            if method == 'PATCH':
                self.pr['state'] = payload['state']
                self.events.append({'event': 'closed' if payload['state'] == 'closed' else 'reopened', 'actor': {'login': 'fixture'}, 'created_at': rr.now()})
                if self.lost == payload['state']:
                    self.lost = None
                    raise rr.Refused('lost PR response')
            return copy.deepcopy(self.pr)
        if endpoint == f'repos/{REPO}/actions/runs/55':
            return copy.deepcopy(next(r for r in self.runs if r['id'] == 55))
        if endpoint.startswith(f'repos/{REPO}/git/commits/'):
            sha = endpoint.rsplit('/', 1)[1]
            parents = self.git('show', '-s', '--format=%P', sha).split()
            return {'sha':sha,'parents':[{'sha':value} for value in parents]}
        if '/contents/' in endpoint:
            path, ref = endpoint.split('/contents/', 1)[1].split('?ref=')
            raw = self.git('show', f'{ref}:{path}')
            return {'type': 'file', 'path': path, 'sha': self.git('rev-parse', f'{ref}:{path}'),
                    'encoding': 'base64', 'content': base64.b64encode(raw.encode()).decode()}
        raise AssertionError((method, endpoint))

    def collect(self, endpoint, **kwargs):
        if endpoint == f'repos/{REPO}/actions/workflows': return copy.deepcopy(self.registry)
        if endpoint == f'repos/{REPO}/actions/workflows/200/runs?event=pull_request': return copy.deepcopy(self.runs)
        if endpoint == f'repos/{REPO}/actions/runs/55/attempts/2/jobs': return copy.deepcopy(self.jobs)
        if endpoint == f'repos/{REPO}/issues/{NUMBER}/events': return copy.deepcopy(self.events)
        raise AssertionError(endpoint)

    def reviewed(self):
        review = a.plan(REPO, ID, NUMBER)
        self.assertEqual(review['binding']['workflows'][0]['policy_workflow_id'], 100)
        self.assertEqual(review['binding']['workflows'][0]['id'], 200)
        review['actions_policy']['allowed_actions'] = 'all'
        review['external_dependencies_reviewed'] = True
        review['accept_local_only_risk'] = True
        return review

    def prepare(self, review=None):
        review = review if review is not None else self.reviewed()
        f = self.root / 'review.json'; f.write_text(json.dumps(review))
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        return a.prepare(REPO, ID, NUMBER, f, digest, ACK, root=self.root / 'adoption')

    def activate(self, session, **kwargs):
        return a.continue_session(session, ack_actions=ACK, **kwargs)

    def success_run(self):
        self.runs = [{'id': 55, 'workflow_id': 200, 'event': 'pull_request', 'path': PATH + '@refs/pull/10/merge',
                      'repository': {'id': ID}, 'status': 'completed', 'conclusion': 'success', 'head_sha': self.head,
                      'created_at': rr.now(), 'run_attempt': 2, 'pull_requests': [copy.deepcopy(self.pr)]}]
        self.jobs = [{'id': 56, 'run_id': 55, 'run_attempt': 2, 'name': 'test', 'status': 'completed', 'conclusion': 'success'}]

    def test_watch_stops_on_exact_terminal_failure_without_replay(self):
        session = self.prepare(); self.activate(session); self.success_run()
        self.runs[0]['conclusion'] = 'failure'
        progress = io.StringIO()
        with contextlib.redirect_stderr(progress), patch.object(a.time, 'sleep') as sleep:
            result = a.continue_session(session, watch=True)
        sleep.assert_not_called()
        self.assertFalse(result['scoped_ci_verified'])
        self.assertTrue(result['hosted_ci'][0]['terminal_nonpassing_verified'])
        self.assertIn('required CI did not qualify', progress.getvalue())
        self.assertIn('1 terminal nonpassing', progress.getvalue())
        self.assertEqual(len(self.writes), 1)
        self.assertTrue((session/'adoption-report.json').is_file())

    def test_watch_pending_then_success_reports_progress(self):
        session = self.prepare(); self.activate(session)
        progress = io.StringIO()
        with contextlib.redirect_stderr(progress), patch.object(a.time, 'sleep', side_effect=lambda _: self.success_run()) as sleep:
            result = a.continue_session(session, watch=True)
        sleep.assert_called_once()
        self.assertTrue(result['scoped_ci_verified'])
        self.assertIn('1 pending/unverified', progress.getvalue())
        self.assertIn('1/1 verified', progress.getvalue())

    def test_watch_does_not_fail_fast_on_drifted_terminal_attempt(self):
        session = self.prepare(); self.activate(session); self.success_run()
        self.runs[0]['conclusion'] = 'failure'
        original = self.api
        def api(endpoint, **kwargs):
            row = original(endpoint, **kwargs)
            if endpoint.endswith('/actions/runs/55'):
                row['run_attempt'] += 1
            return row
        with patch.object(rr, 'api', side_effect=api):
            result = a.continue_session(session)
        self.assertFalse(result['hosted_ci'][0]['terminal_nonpassing_verified'])
        self.assertFalse(result['scoped_ci_verified'])

    def test_cli_watch_terminal_failure_exits_nonzero_and_json_stdout(self):
        from devtool.cli import build_parser
        from devtool.recovery.native_cli import run_native
        session = self.prepare(); self.activate(session); self.success_run()
        self.runs[0]['conclusion'] = 'failure'
        args = build_parser().parse_args(['recovery','adopt','continue','--session',str(session),'--watch'])
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), patch.object(a.time, 'sleep') as sleep:
            rc = run_native(args)
        self.assertEqual(rc, 1)
        sleep.assert_not_called()
        report = json.loads(stdout.getvalue())
        self.assertFalse(report['scoped_ci_verified'])
        self.assertEqual(report['hosted_ci'][0]['conclusion'], 'failure')
        self.assertIn('CI observation',stderr.getvalue())
        self.assertIn('checking workflow 1/1',stderr.getvalue())
        self.assertEqual(len(self.writes),1)

    def test_review_and_real_backup_pair_are_read_only(self):
        review = self.reviewed(); session = self.prepare(review)
        self.assertFalse(self.writes)
        self.assertTrue(a.status(session)['backup_verified'])
        self.assertEqual(self.prepare(review), session)
        self.assertEqual(rr.sha256(session/'primary/source.bundle'), rr.sha256(session/'secondary/source.bundle'))
        with self.assertRaises(rr.Refused): rr.load_state(session)
        report = a.continue_session(session)
        self.assertEqual(report['stage'], 'prepared')
        self.assertFalse(report['scoped_ci_verified'])
        self.assertTrue(report['committed_policy_migration_required'])
        self.assertFalse(self.writes)

    def test_activates_only_reviewed_policy_and_reconciles_lost_response(self):
        session = self.prepare(); self.lost = 'activation'
        with self.assertRaisesRegex(rr.Refused, 'lost activation'): self.activate(session)
        self.assertEqual(a.status(session)['stage'], 'activation-intent')
        result = self.activate(session)
        self.assertEqual(result['stage'], 'actions-enabled')
        self.assertEqual(len(self.writes), 1)
        self.assertTrue(self.permission['sha_pinning_required'])
        self.assertFalse(result['historical_restoration_verified'])

    def test_refuses_policy_weakening(self):
        review = self.reviewed(); review['actions_policy']['sha_pinning_required'] = False
        with self.assertRaisesRegex(rr.Refused, 'SHA-pinning'): self.prepare(review)
        self.assertFalse(self.writes)

    def test_invalid_approval_and_source_drift(self):
        session = self.prepare()
        with self.assertRaisesRegex(rr.Refused, 'approval'): a.continue_session(session, ack_actions=REPO)
        self.refs['refs/heads/feature'] = 'f'*40
        with self.assertRaisesRegex(rr.Refused, 'refs drifted'): self.activate(session)
        self.assertFalse(self.writes)

    def test_missing_credential_and_app_permission(self):
        self.config['secrets']['actions'] = [{'name': 'DEVTOOL_GITHUB_APP'}]
        review = self.reviewed()
        with self.assertRaisesRegex(rr.Refused, 'undeclared'): self.prepare(review)
        review['credential_policy']['credentials'] = [{'name': 'DEVTOOL_GITHUB_APP', 'kind': 'github_app', 'repositories': [REPO],
            'installation_id': 184133864, 'admin_token_env': 'FIXTURE_GRANT_TOKEN', 'app_user_token_env': 'FIXTURE_APP_TOKEN',
            'required_permissions': {'actions': 'write'}}]
        session = self.prepare(review)
        with patch.object(credentials, '_app_verify', return_value={'status': 'unverified', 'diagnostic': 'MISSING_ENV'}):
            with self.assertRaisesRegex(rr.Refused, 'authorization unverified'): self.activate(session)
        self.assertEqual(a.status(session)['credentials']['credentials'][0]['diagnostic'], 'MISSING_ENV')
        self.assertFalse(self.writes)
        with patch.object(credentials, '_app_verify', return_value={'status': 'verified'}): self.activate(session)
        self.assertEqual(len(self.writes), 1)

    def test_refuses_tampered_backup(self):
        session = self.prepare()
        with (session/'secondary/source.bundle').open('ab') as f: f.write(b'tamper')
        with self.assertRaisesRegex(rr.Refused, 'backup SHA-256'): self.activate(session)
        self.assertFalse(self.writes)

    def test_refuses_repository_identity_and_registry_drift(self):
        session = self.prepare(); self.info['id'] = ID+1
        with self.assertRaisesRegex(rr.Refused, 'identity'): self.activate(session)
        self.info['id'] = ID; self.registry[0]['id'] = 201
        with self.assertRaisesRegex(rr.Refused, 'registry drifted'): self.activate(session)
        self.assertFalse(self.writes)

    def test_refuses_branch_protection_drift(self):
        session = self.prepare(); self.config['branch_protections']['main']['enforce_admins']['enabled'] = False
        with self.assertRaisesRegex(rr.Refused, 'administrator branch protection'): self.activate(session)
        self.assertFalse(self.writes)

    def test_ci_requires_exact_base_and_jobs(self):
        session = self.prepare(); self.activate(session); self.success_run()
        self.runs[0]['pull_requests'][0]['base'].pop('sha')
        self.assertFalse(a.continue_session(session)['scoped_ci_verified'])
        self.success_run(); self.jobs[0]['conclusion'] = 'skipped'
        self.assertFalse(a.continue_session(session)['scoped_ci_verified'])
        self.success_run(); result = a.continue_session(session)
        self.assertTrue(result['scoped_ci_verified'])
        self.assertFalse(result['merge_authorized']); self.assertFalse(result['release_qualified'])
        self.assertEqual(result['proposed_ci_policy']['required_workflows'][0]['workflow_id'], 200)
        self.assertEqual(result['hosted_ci'][0]['run_attempt'], 2)

    def test_retrigger_resumes_original_close_and_reopen(self):
        session = self.prepare(); self.lost = 'closed'
        with self.assertRaisesRegex(rr.Refused, 'lost PR response'): self.activate(session, ack_retrigger=PR_ACK)
        self.assertEqual(self.pr['state'], 'closed')
        with self.assertRaisesRegex(rr.Refused, 'renewed acknowledgement'): a.continue_session(session)
        self.lost = 'open'
        with self.assertRaisesRegex(rr.Refused, 'lost PR response'): self.activate(session, ack_retrigger=PR_ACK)
        self.assertEqual(self.pr['state'], 'open')
        self.activate(session, ack_retrigger=PR_ACK)
        self.assertEqual([w[2] for w in self.writes if w[0]=='PATCH'], [{'state': 'closed'}, {'state': 'open'}])
        self.success_run(); self.assertTrue(a.continue_session(session)['scoped_ci_verified'])

    def test_conflicting_old_registry_id_refused(self):
        self.registry.append({'id': 100, 'name': 'Another', 'path': '.github/workflows/another.yml', 'state': 'active'})
        with self.assertRaisesRegex(rr.Refused, 'old workflow ID'): a.plan(REPO, ID, NUMBER)

    def test_canonical_parser_dispatch_and_refusal(self):
        from devtool.cli import build_parser
        from devtool.recovery.native_cli import run_native
        parser = build_parser()
        args = parser.parse_args(['recovery','adopt','plan','--repo',REPO,'--repository-id',str(ID),'--pr',str(NUMBER)])
        with patch.object(a, 'plan', return_value={'schema': a.REVIEW}) as call:
            self.assertEqual(run_native(args), 0); call.assert_called_once_with(REPO, ID, NUMBER)
        args = parser.parse_args(['recovery','adopt','status','--session',str(self.root/'absent'),'--ack-enable-actions',ACK])
        self.assertEqual(run_native(args), 2)

    def test_source_only_review_cannot_exclude_present_credential(self):
        review = self.reviewed(); binding = review['binding']; binding['source_review']['source_names'] = ['TOKEN_HEX']
        binding['configuration']['secret_names'] = [['actions', '', 'TOKEN_HEX']]
        binding['configuration']['high_risk_names'] = ['TOKEN_HEX']; review['reviewed_source_only'] = ['TOKEN_HEX']
        with self.assertRaisesRegex(rr.Refused, 'cannot be excluded'): a._validate_review(review, binding)

    def test_review_digest_and_duplicate_keys(self):
        f = self.root/'bad.json'; f.write_text('{"schema":1,"schema":2}')
        with self.assertRaisesRegex(rr.Refused,'duplicate'): a._read_review(f, rr.sha256(f))
        with self.assertRaisesRegex(rr.Refused,'SHA-256 differs'): a._read_review(f, 'f'*64)

    def test_no_same_name_fork_pr(self):
        self.pr['head']['repo']['id'] = ID+1
        with self.assertRaisesRegex(rr.Refused,'same-repository'): a.plan(REPO,ID,NUMBER)

    def test_no_implicit_retrigger_without_activation(self):
        session = self.prepare()
        with self.assertRaisesRegex(rr.Refused, 'activation first'): a.continue_session(session, ack_retrigger=PR_ACK)
        self.assertFalse(self.writes)

    def test_policy_bytes_must_match_git_object(self):
        original = self.api
        def altered(endpoint, **kwargs):
            value = original(endpoint, **kwargs)
            if '/contents/config/delivery-required-ci.json?' in endpoint:
                value['content'] = base64.b64encode((json.dumps(self.policy) + '\n').encode()).decode()
            return value
        with patch.object(rr, 'api', side_effect=altered):
            with self.assertRaisesRegex(rr.Refused, 'API bytes differ'): a.plan(REPO, ID, NUMBER)

    def test_secret_classification_is_case_insensitive(self):
        review = self.reviewed(); binding = review['binding']
        binding['source_review']['source_names'] = ['token_hex']
        binding['configuration']['secret_names'] = [['actions', '', 'TOKEN_HEX']]
        binding['configuration']['high_risk_names'] = ['TOKEN_HEX']
        review['reviewed_source_only'] = ['token_hex']
        with self.assertRaisesRegex(rr.Refused, 'cannot be excluded'): a._validate_review(review, binding)

    def test_external_dependency_drift_is_refused(self):
        session = self.prepare()
        observed = copy.deepcopy(a._state(session)['external_inventory'])
        observed['declared_repository_ids'][REPO] = ID+1
        with patch.object(a.external_dependencies, 'observe', return_value=observed):
            with self.assertRaisesRegex(rr.Refused, 'inventory drifted'): self.activate(session)
        self.assertFalse(self.writes)

    def test_head_policy_cannot_change_required_roster(self):
        self.git('switch', 'feature')
        changed = copy.deepcopy(self.policy); changed['required_workflows'][0]['workflow_id'] = 999
        (self.repo/'config/delivery-required-ci.json').write_text(json.dumps(changed))
        self.git('add', '.'); self.git('commit', '-m', 'unreviewed policy')
        self.head = self.git('rev-parse', 'HEAD'); self.refs['refs/heads/feature'] = self.head
        self.pr['head']['sha'] = self.head
        with self.assertRaisesRegex(rr.Refused, 'unreviewed changes'): a.plan(REPO, ID, NUMBER)

    def test_dynamic_and_bracket_secret_review(self):
        self.git('switch','feature')
        with (self.repo/PATH).open('a') as f:
            f.write("      - run: echo ${{ secrets['SIGN_KEY'] }}\n      - run: >-\n          echo ${{\n            secrets[inputs.key] }}\n")
        self.git('add','.'); self.git('commit','-m','dependency change')
        self.head = self.git('rev-parse','HEAD'); self.refs['refs/heads/feature'] = self.head
        self.pr['head']['sha'] = self.head
        review = self.reviewed()
        self.assertIn('SIGN_KEY', review['binding']['source_review']['source_names'])
        self.assertTrue(review['binding']['source_review']['dynamic_contexts'])
        with self.assertRaisesRegex(rr.Refused, 'dynamic dependency'): self.prepare(review)
        review['dynamic_contexts_reviewed'] = True
        with self.assertRaisesRegex(rr.Refused,'unreviewed source secret'): self.prepare(review)
        review['reviewed_source_only'] = ['SIGN_KEY']
        self.prepare(review)


    def test_exact_run_detail_attempt_must_match_list(self):
        session = self.prepare(); self.activate(session); self.success_run()
        original = self.api
        def changed(endpoint, **kwargs):
            value = original(endpoint, **kwargs)
            if endpoint == f'repos/{REPO}/actions/runs/55':
                value['run_attempt'] = 3
            return value
        with patch.object(rr, 'api', side_effect=changed):
            result = a.continue_session(session)
        self.assertFalse(result['scoped_ci_verified'])

    def test_exact_run_readback_detects_rerun_after_jobs(self):
        session = self.prepare(); self.activate(session); self.success_run()
        original = self.api
        reads = []
        def changed(endpoint, **kwargs):
            value = original(endpoint, **kwargs)
            if endpoint == f'repos/{REPO}/actions/runs/55':
                reads.append(endpoint)
                if len(reads) > 1:
                    value.update(run_attempt=3, status='in_progress', conclusion=None)
            return value
        with patch.object(rr, 'api', side_effect=changed):
            result = a.continue_session(session)
        self.assertFalse(result['scoped_ci_verified'])
        self.assertGreaterEqual(len(reads), 2)

    def test_newer_run_during_jobs_invalidates_old_success(self):
        session = self.prepare(); self.activate(session); self.success_run()
        original = self.collect
        reads = []
        def changed(endpoint, **kwargs):
            value = original(endpoint, **kwargs)
            if '/workflows/200/runs?' in endpoint:
                reads.append(endpoint)
                if len(reads) > 1:
                    newer = copy.deepcopy(value[0])
                    newer.update(id=99, status='queued', conclusion=None, run_attempt=1)
                    value.append(newer)
            return value
        with patch.object(rr, 'collect', side_effect=changed):
            result = a.continue_session(session)
        self.assertFalse(result['scoped_ci_verified'])

    def test_ci_head_ref_must_match_exact_pr(self):
        session = self.prepare(); self.activate(session); self.success_run()
        self.runs[0]['pull_requests'][0]['head']['ref'] = 'unreviewed'
        self.assertFalse(a.continue_session(session)['scoped_ci_verified'])

    def test_retrigger_requires_reopened_event_at_both_sources(self):
        self.git('switch', 'feature')
        path = self.repo / PATH
        path.write_text(path.read_text().replace('on: pull_request', 'on:\n  pull_request:\n    types: [opened, synchronize]'))
        self.git('add', '.'); self.git('commit', '-m', 'restrict PR event')
        self.head = self.git('rev-parse', 'HEAD'); self.refs['refs/heads/feature'] = self.head
        self.pr['head']['sha'] = self.head
        session = self.prepare()
        with self.assertRaisesRegex(rr.Refused, 'retrigger'):
            self.activate(session, ack_retrigger=PR_ACK)
        self.assertFalse(self.writes)

    def test_observed_actions_pat_cannot_be_classified_as_standalone(self):
        self.config['secrets']['actions'] = [{'name': 'GH_ACCESS_TOKEN'}]
        review = self.reviewed()
        review['credential_policy']['credentials'] = [{'name':'GH_ACCESS_TOKEN', 'kind':'fine_grained_pat',
            'repositories':[REPO], 'token_env':'FIXTURE_PAT', 'probe':'actions-permissions'}]
        with self.assertRaisesRegex(rr.Refused, 'deployed PAT'):
            a._validate_review(review, review['binding'])

    def test_external_inventory_must_stay_bound_during_credential_probe(self):
        session = self.prepare()
        inventory = copy.deepcopy(a._state(session)['external_inventory'])
        changed = copy.deepcopy(inventory); changed['declared_repository_ids'][REPO] = ID+1
        with patch.object(a.external_dependencies, 'observe', side_effect=[inventory, changed]):
            with self.assertRaisesRegex(rr.Refused, 'inventory drifted'):
                self.activate(session)
        self.assertFalse(self.writes)


    def test_conditional_skips_are_bound_to_complete_source_roster(self):
        self.git('switch', 'main')
        path = self.repo / PATH
        with path.open('a') as out:
            out.write("  heavy:\n    name: Full integration\n    needs: test\n    if: needs.test.outputs.full == 'true'\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo full\n")
        self.git('add', '.'); self.git('commit', '-m', 'scope classifier policy')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('switch', 'feature'); self.git('merge', '--no-edit', 'main')
        self.head = self.git('rev-parse', 'HEAD')
        self.refs.update({'refs/heads/main':self.base, 'refs/heads/feature':self.head})
        self.pr['head']['sha'] = self.head; self.pr['base']['sha'] = self.base
        session = self.prepare(); self.activate(session); self.success_run()
        # A missing job is not a verified skip, even if the classifier passed.
        self.assertFalse(a.continue_session(session)['scoped_ci_verified'])
        self.jobs.append({'id': 57, 'run_id':55, 'run_attempt':2, 'name':'Full integration',
                          'status':'completed', 'conclusion':'skipped'})
        result = a.continue_session(session)
        self.assertTrue(result['scoped_ci_verified'])
        self.assertTrue(result['hosted_ci'][0]['job_scope_verified'])
        self.assertFalse(result['hosted_ci'][0]['jobs_verified_success'])
        self.assertEqual(result['hosted_ci'][0]['source_declared_skipped_jobs'], ['Full integration'])
        # Required jobs cannot be skipped and a conditional failure is not a skip.
        self.jobs[0]['conclusion'] = 'skipped'
        self.assertFalse(a.continue_session(session)['scoped_ci_verified'])
        self.jobs[0]['conclusion'] = 'success'; self.jobs[1]['conclusion'] = 'failure'
        self.assertFalse(a.continue_session(session)['scoped_ci_verified'])
        self.jobs[1]['conclusion'] = 'skipped'; self.jobs[1]['name'] = 'unexpected'
        self.assertFalse(a.continue_session(session)['scoped_ci_verified'])

    def test_unknown_job_rosters_cannot_authorize_conditional_skips(self):
        self.assertIsNone(a._static_job_policy({'jobs': {'a': {'strategy': {}}, 'b': {'if':'true'}}}))
        self.assertIsNone(a._static_job_policy({'jobs': {'a': {'uses':'./.github/workflows/called.yml'}}}))
        self.assertIsNone(a._static_job_policy({'jobs': {'a': {'name':'${{ matrix.foo }}'}}}))
        self.assertFalse(ci._exact_job_scope([{'name':'test','status':'completed','conclusion':'success'},
            {'name':'heavy','status':'completed','conclusion':'skipped'}], None)[0])

    def test_selected_org_secret_cannot_be_hidden_as_source_only(self):
        self.config['organization'] = {'status':'verified','selected':[{'kind':'actions-secrets',
            'name':'TOKEN_HEX','original_repository_id':ID}]}
        review = self.reviewed()
        self.assertIn('TOKEN_HEX', review['binding']['configuration']['high_risk_names'])
        with self.assertRaisesRegex(rr.Refused, 'undeclared'):
            a._validate_review(review, review['binding'])
        review['credential_policy']['credentials'] = [{'name':'TOKEN_HEX', 'kind':'fine_grained_pat',
            'repositories':[REPO], 'token_env':'FIXTURE_PAT', 'probe':'actions-permissions'}]
        with self.assertRaisesRegex(rr.Refused, 'deployed PAT'):
            a._validate_review(review, review['binding'])

    def test_original_historical_journal_blocks_new_adoption(self):
        folder = rr.DEFAULT_ROOT / REPO.lower().replace('/', '--') / 'historical'
        folder.mkdir(parents=True)
        rr.write_json(folder/'state.json', {'schema':1, 'session_id':folder.name,'repo':REPO,
            'stage':'done-with-action-required','created_new_id':ID,'original_repo_id':ID-1})
        with self.assertRaisesRegex(rr.Refused, 'original recovery'):
            self.prepare()
        self.assertFalse(self.writes)

    def test_original_journal_discovered_after_prepare_blocks_activation(self):
        session = self.prepare()
        folder = rr.DEFAULT_ROOT / REPO.lower().replace('/', '--') / 'historical'
        folder.mkdir(parents=True)
        rr.write_json(folder/'state.json', {'schema':1, 'session_id':folder.name,'repo':REPO,
            'stage':'done-with-action-required','created_new_id':ID,'original_repo_id':ID-1})
        self.assertTrue(a.status(session)['backup_verified'])
        with self.assertRaisesRegex(rr.Refused, 'original recovery'):
            self.activate(session)
        self.assertFalse(self.writes)

    def test_branch_filters_must_prove_reopened_eligibility(self):
        def source(**kwargs):
            return {'on':{'pull_request':kwargs}}
        self.assertTrue(a._reopened_eligible(source(types=['reopened'],branches=['main']), 'main'))
        self.assertFalse(a._reopened_eligible(source(types=['reopened'],branches=['feature']), 'main'))
        self.assertFalse(a._reopened_eligible(source(branches=['release/**']), 'main'))
        self.assertFalse(a._reopened_eligible(source(paths=['src/**']), 'main'))

    def test_duplicate_ci_policy_keys_are_refused(self):
        self.git('switch', 'main')
        policy_path = self.repo/'config/delivery-required-ci.json'
        policy_path.write_text(json.dumps(self.policy).replace('"event": "pull_request"',
            '"event": "push", "event": "pull_request"'))
        self.git('add', '.'); self.git('commit', '-m', 'ambiguous policy')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('switch', 'feature'); self.git('merge', '--no-edit', 'main')
        self.head = self.git('rev-parse', 'HEAD')
        self.refs.update({'refs/heads/main':self.base,'refs/heads/feature':self.head})
        self.pr['head']['sha'] = self.head; self.pr['base']['sha'] = self.base
        with self.assertRaisesRegex(rr.Refused, 'duplicate adoption JSON'):
            a.plan(REPO, ID, NUMBER)


    def test_synthetic_merge_run_sha_requires_exact_git_parents(self):
        session = self.prepare(); self.activate(session); self.success_run()
        tree = self.git('rev-parse', self.head + '^{tree}')
        merge = self.git('commit-tree', tree, '-p', self.base, '-p', self.head, '-m', 'synthetic merge')
        self.runs[0]['head_sha'] = merge
        self.assertTrue(a.continue_session(session)['scoped_ci_verified'])
        reversed_merge = self.git('commit-tree', tree, '-p', self.head, '-p', self.base, '-m', 'wrong merge')
        self.runs[0]['head_sha'] = reversed_merge
        self.assertFalse(a.continue_session(session)['scoped_ci_verified'])

    def test_root_cannot_overlap_historical_namespace(self):
        review = self.reviewed(); f = self.root/'review.json'; f.write_text(json.dumps(review))
        with self.assertRaisesRegex(rr.Refused, 'outside the historical'):
            a.prepare(REPO, ID, NUMBER, f, rr.sha256(f), ACK, root=rr.DEFAULT_ROOT/'custom')
        self.assertFalse(rr.DEFAULT_ROOT.exists())

    def test_repository_lock_refuses_concurrent_adoption_continuation(self):
        session = self.prepare()
        with a._repository_lock(REPO, ID):
            with self.assertRaisesRegex(rr.Refused, 'already running'):
                self.activate(session)
        self.assertFalse(self.writes)
        self.assertEqual(a.status(session)['stage'], 'prepared')
        self.assertEqual(self.activate(session)['stage'], 'actions-enabled')

    def test_credential_diagnostics_are_sanitized_and_actionable(self):
        pat = {'kind':'fine_grained_pat','token_env':'FIXTURE_PAT','probe':'actions-permissions','secret_hosts':[REPO]}
        with patch.dict(a.os.environ, {'FIXTURE_PAT':'DO_NOT_REPORT_VALUE'}):
            self.assertEqual(a._credential_diagnostic(pat, {'status':'unverified', 'reason':
                'PAT authorization proved, but stored Actions secret value cannot be read or equated to this token'}),
                'DEPLOYED_PAT_VALUE_UNVERIFIED')
            self.assertEqual(a._credential_diagnostic(pat, {'status':'unverified', 'diagnostic':
                'untrusted DO_NOT_REPORT_VALUE'}), 'PAT_AUTHORIZATION_UNVERIFIED')
        app = {'kind':'github_app'}
        self.assertEqual(a._credential_diagnostic(app, {'status':'unverified', 'repositories':[
            {'repository':REPO, 'status':'missing-installation-access'}]}), 'INSTALLATION_REPOSITORY_NOT_SELECTED')
