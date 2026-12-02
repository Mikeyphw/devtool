"""M32 design/source-binding tests; do not imply future runtime wiring exists."""
from pathlib import Path
import ast
import json
import re

import pytest

from devtool.core.events import EventBus, RunStarted, NodeDiscovered, NodeStarted, NodeProgressChanged, NodeFinished, NodeBlocked, RunFinished
from devtool.core.execution_contract import ExecutionStatus
from devtool.core.execution_subscribers import ExecutionProjectionSubscriber

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / 'docs/launcher-v4/tlo'
REVIEW = json.loads((DOC / 'M32_ROUTES.json').read_text())


@pytest.mark.parametrize('route', REVIEW['routes'], ids=lambda row: row['id'])
def test_reviewed_endpoint_exists(route):
    # Digests are historical review anchors; subsequent planned source changes
    # may update the real APIs and must update this interface inventory.
    assert re.fullmatch(r'[a-f0-9]{64}', route['reviewed_sha256'])
    source = (ROOT / route['path']).read_text()
    symbols = {n.name for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))}
    assert set(route['symbols']) <= symbols
    for field in ('role', 'success_evidence', 'failure_boundary', 'milestone'):
        assert route[field].strip()


def test_review_covers_authorities_and_external_consumers():
    keys = [r['id'] for r in REVIEW['routes']]
    assert len(keys) == len(set(keys))
    assert set(keys) == set('launcher install author runtime lifecycle native prepare recover interruption artifact transaction apply runners hooks validation graph workflow scheduler identity events event-bus store snapshot projection finalize session delivery ci-observe ci24 receipt ci-cli surface execution-ui inline keys m6 monitor detail remote-logs saved credentials auth historical-progress workspace workspace-entry workspace-render textual tasker ipc hud android summary'.split())
    assert REVIEW['status'] == 'DESIGN_ONLY'
    assert {x.value for x in ExecutionStatus} == {'planned', 'pending', 'ready', 'running', 'succeeded', 'failed', 'blocked', 'skipped', 'cancelled'}


def test_actual_existing_projection_keeps_native_failure_and_identity(tmp_path):
    bus = EventBus()
    subscriber = ExecutionProjectionSubscriber(bus.execution_store, 'm32-review', tmp_path, checkpoint_interval=2)
    bus.subscribe_all(subscriber)
    run = {'run_id': 'm32-review'}
    bus.publish(RunStarted(**run, command='validate'))
    bus.publish(NodeDiscovered(**run, node_id='validation', label='Validation'))
    bus.publish(NodeDiscovered(**run, node_id='commit', label='Commit', depends_on=('validation',)))
    bus.publish(NodeStarted(**run, node_id='validation'))
    bus.publish(NodeProgressChanged(**run, node_id='validation', current=2, total=5, percent=40, unit='tests'))
    bus.publish(NodeFinished(**run, node_id='validation', status='failed', exit_code=1))
    bus.publish(NodeBlocked(**run, node_id='commit', blocked_by=('validation',), reason='validation failed'))
    bus.publish(RunFinished(**run, status='failed', exit_code=1))
    latest = json.loads(subscriber.snapshot_file.read_text())
    saved = json.loads(subscriber.history_file.read_text())
    assert latest == saved
    assert latest['kind'] == 'devtool.execution.snapshot' and latest['schema_version'] == 1
    assert latest['run_id'] == 'm32-review' and latest['status'] == 'failed'
    nodes = {n['node_id']: n for n in latest['execution']['nodes']}
    assert nodes['validation']['status'] == 'failed' and nodes['validation']['progress']['percent'] == 40
    assert nodes['commit']['status'] == 'blocked'
    assert latest['execution']['exit_code'] == 1
    journal = [json.loads(line) for line in subscriber.journal_file.read_text().splitlines()]
    assert len(journal) == 8
    assert len({e['event_id'] for e in journal}) == len(journal)
    assert journal[-1]['event_id'] == latest['event_id']
    assert [e['sequence'] for e in journal] == sorted(e['sequence'] for e in journal)
