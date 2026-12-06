"""UX01: keep live orientation distinct from inspection and native evidence."""
from copy import deepcopy
from io import StringIO

import pytest
from rich.cells import cell_len
from rich.console import Console

from devtool.execution_presentation import _RichExecutionPresenter
from devtool.m6_live import BoundedLiveFrame, WorkflowDetail, build_live_view
from devtool.workspace_viewport import FocusViewport


def frame(kind, snapshot, *, width=80, height=32, viewport=True, **kwargs):
    sink = StringIO()
    console = Console(file=sink, width=width, height=height, color_system=None)
    options = {"viewport": FocusViewport()} if viewport else {}
    view = build_live_view(kind, snapshot, width=width, height=height,
                           icons="unicode", **options, **kwargs)
    console.print(BoundedLiveFrame(view))
    lines = sink.getvalue().splitlines()
    assert len(lines) == height - 3
    assert all(cell_len(line) <= width for line in lines)
    assert sum("M6 · NATIVE LIVE" in line for line in lines) == 1
    return "\n".join(lines)


@pytest.fixture
def ci_snapshot():
    return {"repository": "fixture/devtool", "branch": "feature/ux01",
            "source_sha": "ab" * 20, "monitor_elapsed": "21.6s",
            "state": "CHECKS_RUNNING", "poll": 2, "required": ["alpha", "beta"],
            "missing": [], "policy_sha256": "cd" * 32,
            "session_id": "ef" * 16, "source_binding": "matching",
            "runs": [{"name": "alpha", "status": "in_progress"},
                     {"name": "beta", "conclusion": "success"}]}


@pytest.mark.parametrize("width,height", [(28, 16), (40, 19), (80, 32), (120, 40)])
def test_ci_overview_prioritizes_stages_without_duplicate_context(ci_snapshot, width, height):
    before = deepcopy(ci_snapshot)
    text = frame("ci", ci_snapshot, width=width, height=height, reveal_selection=True)
    assert text.count("Repository fixture/devtool") <= 1  # small widths can wrap or truncate
    assert "alpha" in text
    assert "IDENTITY" not in text
    assert "No timestamped native events provided" not in text
    assert "Original stdout/stderr" not in text
    assert "Source " + ci_snapshot["source_sha"] not in text
    assert ci_snapshot == before
    if width >= 80:
        assert text.count("Repository fixture/devtool") == 1
        assert text.count("Branch feature/ux01") == 1
        assert text.count("Monitor elapsed 21.6s") == 1
        assert "Native CI NOT QUALIFIED" in text
        assert ci_snapshot["policy_sha256"] not in text


def test_full_focus_pages_keep_exact_diagnostic_values_and_missing_state(ci_snapshot):
    identity = frame("ci", ci_snapshot, focus="identity")
    assert identity.count("Repository fixture/devtool") == 1
    assert identity.count("Branch feature/ux01") == 1
    assert identity.count("Monitor elapsed 21.6s") == 1
    assert "Source " + ci_snapshot["source_sha"] in identity
    assert "Native poll 2" in identity
    evidence = frame("ci", ci_snapshot, focus="evidence", width=120)
    assert ci_snapshot["policy_sha256"] in evidence
    assert ci_snapshot["session_id"] in evidence
    assert "Native CI NOT QUALIFIED" in evidence
    events = frame("ci", ci_snapshot, focus="events")
    assert "No timestamped native events provided" in events
    logs = frame("ci", ci_snapshot, focus="output")
    assert "Original stdout/stderr" in logs


def test_drill_identity_has_one_repository_and_exact_attempt(ci_snapshot):
    detail = WorkflowDetail("IDENTITY · JOB 89 · RUN 23 / #2", lines=(
        "Repository: fixture/devtool", "PR source: " + ci_snapshot["source_sha"],
        "Run: 23", "Attempt: 2", "Job id: 89"))
    text = frame("ci", ci_snapshot, workflow_detail=detail)
    assert text.count("fixture/devtool") == 1
    assert "Attempt: 2" in text and "Job id: 89" in text
    assert "CI CHECKS_RUNNING" in text


def test_observed_events_errors_and_output_remain_visible(ci_snapshot):
    snap = {**ci_snapshot, "event_stream_state": "UNVERIFIED"}
    text = frame("ci", snap, logs=True, log_error="native log read refused")
    assert "Native journal readback unavailable" in text
    assert "native log read refused" in text
    real = frame("ci", {**ci_snapshot, "events": [{"timestamp": "NOW", "message": "real event"}]})
    assert "real event" in real


@pytest.mark.parametrize("kind", ["run", "overlay"])
def test_other_interactive_surfaces_use_shared_compact_context(kind):
    snap = {"repository": "fixture/devtool", "branch": "feature/ux01",
            "elapsed": "10s", "completion_status": "running", "overlay_navigation": True,
            "remote": {"id": 3, "status": "in_progress", "run_attempt": 2},
            "jobs": [{"name": "build", "status": "in_progress"}],
            "stages": [{"name": "build", "status": "in_progress"}]}
    text = frame(kind, snap)
    assert text.count("Repository fixture/devtool") == 1
    assert text.count("Elapsed 10s") == 1
    assert "build" in text
    assert "IDENTITY" not in text
    identity = frame(kind, snap, focus="identity")
    assert identity.count("Repository fixture/devtool") == 1
    assert "Branch feature/ux01" in identity
    if kind == "run":
        assert identity.count("Run 3") == 1 and "Attempt 2" in identity


@pytest.mark.parametrize("width,height", [(40, 19), (80, 32), (120, 40)])
def test_execution_presenter_shows_percentage_once_and_retains_real_child_counts(width, height):
    sink = StringIO()
    presenter = _RichExecutionPresenter(Console(file=sink, width=width, height=height,
                                               color_system=None))
    presenter.bind_context({"command": "profile-local", "target": "/private/target", "phase_name": "validate"},
        provider=lambda: {"pid": 2956, "child_stages": [
            {"name": "real child", "status": "running", "completed": 2, "total": 4}]})
    presenter.update({"unit_label": "percent", "completed": 60, "total": 100, "percent": 60})
    presenter.output_line("actual native log")
    presenter.host.console.print(presenter._render())
    text = sink.getvalue()
    assert text.count("Reported progress 60%") == 1
    assert "60/100" not in text
    assert text.count("Command profile-local") == 1
    assert "Ctrl+C native interrupt" in text
    assert "No timestamped native events provided" not in text
    if width >= 80:
        assert "real child" in text and "2/4" in text
        assert "actual native log" in text
        assert "Target /private/target" in text and "PID 2956" in text


def test_output_duplicate_only_when_exact_same_observation():
    source = {"command": "validate", "completion_status": "running", "detail": "exact output"}
    text = frame("execution", source, viewport=False, log_lines=("exact output",))
    assert text.count("exact output") == 1
    assert "LATEST OUTPUT" in text
    # Distinct observations sharing a truncated prefix must not be conflated.
    prefix = "a" * 150
    text = frame("execution", {**source, "detail": prefix + "-detail"},
                 width=120, height=40, viewport=False, log_lines=(prefix + "-output",))
    assert "Detail " in text
    assert "LATEST OUTPUT" in text


def test_noninteractive_execution_without_logs_omits_only_empty_sections():
    snap = {"command": "validate", "target": "/real/target", "pid": 22,
            "completion_status": "failed", "returncode": 7,
            "process_status": "failed", "observation_unavailable": True}
    text = frame("execution", snap, viewport=False)
    assert "LATEST OUTPUT" not in text and "No timestamped" not in text
    assert "Command exit 7" in text and "Native observation unavailable" in text
    assert "PID 22" in text and "Target /real/target" in text
    assert "Ctrl+C native interrupt" in text
