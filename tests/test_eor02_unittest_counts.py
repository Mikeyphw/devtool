"""EOR02: native unittest output must become truthful structured evidence."""
from __future__ import annotations

import sys

import pytest
from rich.console import Console

from devtool.artifact_tests import run_artifact_tests
from devtool.generic_progress import GenericProgressTracker
from devtool.launcher_v4_package import UNIT_BOOT
from devtool.models import CommandSpec, ProjectConfig
from devtool.runners import run_specs
from devtool.summary import build_json_summary, _extract_test_totals
from devtool.tasker import _completion_test_totals
from devtool.test_adapters import compatibility_counts, result_from_stdout
from devtool.test_counts import is_unittest_command, unittest_terminal_footer
from devtool.test_runstore import failed_test_ids_from_receipt, latest_canonical_test_run_receipt, valid_canonical_test_run_receipt

ARGV = [sys.executable, "-B", "-m", "unittest"]


def counts(passed, failed=0, skipped=0):
    return {"passed": passed, "failed": failed, "skipped": skipped,
            "total": passed + failed + skipped}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVTOOL_XDG_DIR", str(tmp_path / "native-state"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path


@pytest.mark.parametrize("argv", [
    ARGV,
    ["/usr/bin/python3.13", "-I", "-B", "-W", "ignore", "-m", "unittest", "discover"],
    [r"C:\Python313\python.exe", "-m", "unittest"],
    ["python3", "-B", "-c", UNIT_BOOT, "qa/test_case.py"],
])
def test_recognizes_real_unittest_route(argv):
    assert is_unittest_command(argv)
    result = result_from_stdout("unit", argv, "\x1b[32mRan 14 tests in 0.003s\x1b[0m\n\nOK\n", framework="python", returncode=0)
    assert compatibility_counts(result) == counts(14)
    assert result.metadata["evidence"] == "stdout"
    assert all(case.metadata["aggregate"] for case in result.suites[0].cases)


@pytest.mark.parametrize("argv", [
    ["python3", "script.py", "-m", "unittest"],
    ["python3", "-c", "import unittest; print('OK')"],
    ["echo", "python3", "-m", "unittest"],
    ["python3", "-m", "pytest", "tests/test_unittest.py"],
    ["python3", "-B", "-c", UNIT_BOOT],
])
def test_arbitrary_argv_does_not_infer_unittest(argv):
    assert not is_unittest_command(argv)


@pytest.mark.parametrize("output,rc", [
    ("Ran 14 tests in 0.003s\n", 1),
    ("Ran 14 tests in 0.003s\nnoise\nOK\n", 0),
    ("Ran 14 tests in 0.003s\nOK (failures=1)\n", 0),
    ("Ran 14 tests in 0.003s\nFAILED (skipped=1)\n", 1),
    ("Ran 1 test in 0.003s\nFAILED (errors=2)\n", 1),
    ("Ran 14 tests in 0.003s\nOK (skipped=1, skipped=2)\n", 0),
    ("Ran 14 tests in 0.003s\nOK (foo=2)\n", 0),
    ("Ran 999999 tests in 0.003s\nOK\n", 0),
    ("Ran 14 tests in 0.003s\nOK\nRan 14 tests in 0.003s\nOK\n", 0),
    ("Ran 14 tests in 0.003s\nOK\nRan 14 tests in 0.003s\n", 0),
    ("Ran 14 tests in 0.003s\nOK\n", 124),
    ("Ran 14 tests in 0.003s\nOK\n", 1),
    ("ERROR: setUpClass (test_mod.Suite)\nRan 3 tests in 0.01s\nFAILED (errors=1)\n", 1),
    ("FAIL: test_a (test_mod.Suite.test_a) (i=1)\nRan 3 tests in 0.01s\nFAILED (failures=1)\n", 1),
    ("FAIL: test_a (test_mod.Suite.test_a)\nERROR: test_a (test_mod.Suite.test_a)\nRan 3 tests in 0.01s\nFAILED (failures=1, errors=1)\n", 1),
])
def test_partial_malformed_ambiguous_or_interrupted_footer_not_evidence(output, rc):
    assert result_from_stdout("unit", ARGV, output, returncode=rc) is None


@pytest.mark.parametrize("output,rc,expected", [
    ("Ran 0 tests in 0.000s\nNO TESTS RAN\n", 5, counts(0)),
    ("Ran 0 tests in 0.000s\nOK\n", 1, counts(0)),
    ("Ran 1 test in 0.001s\nOK (skipped=1)\n", 1, counts(0, skipped=1)),
    ("Ran 5 tests in 0.001s\nFAILED (failures=1, errors=1, skipped=1)\n", 1, counts(2, 2, 1)),
    ("Ran 4 tests in 0.001s\nFAILED (expected failures=1, unexpected successes=1)\n", 1, counts(2, 1, 1)),
    ("Ran 2 tests in 0.001s\nOK\nchild buffered output\n", 0, counts(2)),
])
def test_complete_footers_keep_outcome_counts(output, rc, expected):
    result = result_from_stdout("unit", ARGV, output, returncode=rc)
    assert compatibility_counts(result) == expected
    assert unittest_terminal_footer(output, returncode=rc) is not None


def test_generic_tracker_waits_for_verdict_and_does_not_double_count():
    tracker = GenericProgressTracker(ARGV, ".", "test", Console(force_terminal=False))
    tracker.update_from_line("Ran 14 tests in 0.003s")
    assert tracker.snapshot()["tests_total"] == 0
    tracker.update_from_line("OK")
    assert tracker.snapshot()["tests_passed"] == tracker.snapshot()["tests_total"] == 14
    tracker.update_from_line("Ran 14 tests in 0.003s")
    tracker.update_from_line("OK")
    assert tracker.snapshot()["tests_total"] == 0


def test_seven_forward_suites_have_real_canonical_counts(isolated):
    root = isolated / "repo"
    qa = root / "qa"
    qa.mkdir(parents=True)
    (root / ".devtool.toml").write_text('[project]\nrunner = "python"\n')
    suite_counts = [14, 9, 8, 5, 6, 5, 6]
    declarations = []
    for index, number in enumerate(suite_counts, 1):
        module = f"qa/test_suite{index}.py"
        (root / module).write_text("import unittest\nclass Suite(unittest.TestCase):\n" + "".join(
            f"    def test_case{i}(self): self.assertEqual({i}, {i})\n" for i in range(number)))
        declarations.append({"id": f"forward-unittest-{index}", "runner": "python", "required": True,
                             "command": ["python3", "-B", "-c", UNIT_BOOT, module]})
    results, _ = run_artifact_tests(root, {"validation": {"tests": declarations}})
    assert len(results) == 7 and all(r.returncode == 0 for r in results)
    assert [r.metadata["tests"] for r in results] == [counts(n) for n in suite_counts]
    assert all(r.metadata["test_evidence"] == "stdout" for r in results)
    assert build_json_summary(results, repo_root=str(root))["tests"] == counts(53)
    assert _completion_test_totals(results) == counts(53)
    receipt = latest_canonical_test_run_receipt(root)
    assert valid_canonical_test_run_receipt(receipt)
    assert [op["counts"] for op in receipt["operations"]] == [counts(n) for n in suite_counts]
    assert [op["operation_id"] for op in receipt["operations"]] == [d["id"] for d in declarations]


def test_actual_python_unittest_fail_skip_expected_outcomes_and_final_progress(isolated):
    root = isolated / "repo"
    root.mkdir()
    (root / "test_suite.py").write_text('''import unittest
class Suite(unittest.TestCase):
    def test_pass(self): pass
    def test_failure(self): self.fail("fixture")
    def test_error(self): raise ValueError("fixture")
    @unittest.skip("fixture")
    def test_skip(self): pass
    @unittest.expectedFailure
    def test_xfail(self): self.fail("fixture")
    @unittest.expectedFailure
    def test_xpass(self): pass
''')
    cfg = ProjectConfig(repo_root=root, project_root=str(root), kind="python")
    snapshots = []
    command = CommandSpec("test", [*ARGV, "-v", "test_suite"], cwd=str(root), metadata={"runner": "python", "test_framework": "unittest"})
    results, _ = run_specs(cfg, [command], verbose=False, progress_callback=snapshots.append, shutdown_dotnet=False)
    result = results[0]
    assert result.returncode != 0
    assert result.metadata["tests"] == counts(1, 3, 2)
    cases = result.metadata["test_result"]["suites"][0]["cases"]
    assert {case["status"] for case in cases} == {"passed", "failed", "error", "skipped", "xfail", "xpass"}
    final = [s for s in snapshots if s.get("final")][-1]
    assert {k: final[f"tests_{k}"] for k in counts(1, 3, 2)} == counts(1, 3, 2)
    receipt = latest_canonical_test_run_receipt(root)
    assert valid_canonical_test_run_receipt(receipt)
    assert receipt["operations"][0]["counts"] == counts(1, 3, 2)
    assert failed_test_ids_from_receipt(receipt) == []


def test_report_evidence_remains_authoritative(isolated):
    root = isolated / "repo"
    root.mkdir()
    report = root / "report.xml"
    (root / "test_suite.py").write_text(
        'import unittest\nfrom pathlib import Path\n'
        f'Path({str(report)!r}).write_text(\'<testsuite name="authoritative"><testcase classname="c" name="one"/></testsuite>\')\n'
        'class Suite(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n')
    config = ProjectConfig(repo_root=root, project_root=str(root), kind="python")
    spec = CommandSpec("test", [*ARGV, "test_suite"], cwd=str(root), metadata={"runner": "python", "test_framework": "unittest", "report_parser": "pytest-junit", "test_report": str(report)})
    results, _ = run_specs(config, [spec], verbose=False, shutdown_dotnet=False)
    assert results[0].metadata["test_evidence"] == "report"
    assert results[0].metadata["tests"]["total"] == 1


def test_subtest_failures_are_not_disjoint_cases(isolated):
    root = isolated / "repo"
    root.mkdir()
    (root / "test_suite.py").write_text('''import unittest
class Suite(unittest.TestCase):
    def test_a(self):
        for i in range(2):
            with self.subTest(i=i): self.fail("fixture")
    def test_b(self): pass
    def test_c(self): pass
''')
    cfg = ProjectConfig(repo_root=root, project_root=str(root), kind="python")
    spec = CommandSpec("test", [*ARGV, "-v", "test_suite"], cwd=str(root), metadata={"runner": "python", "test_framework": "unittest"})
    results, _ = run_specs(cfg, [spec], verbose=False, shutdown_dotnet=False)
    assert results[0].returncode != 0
    assert results[0].metadata["test_evidence"] == "exit"
    assert "tests" not in results[0].metadata
    assert _extract_test_totals(results) is None


def test_interrupted_live_summary_does_not_remain_positive():
    tracker = GenericProgressTracker(ARGV, ".", "test", Console(force_terminal=False))
    tracker.update_from_line("Ran 3 tests in 0.001s")
    tracker.update_from_line("OK")
    tracker.update_from_line("buffered 2/10")
    assert tracker.snapshot()["tests_total"] == tracker.snapshot()["total"] == 3
    tracker.finish(124)
    assert tracker.snapshot()["tests_total"] == 0
    assert tracker.snapshot()["total"] is None


@pytest.mark.parametrize("source,expected", [
    ("import unittest\n", counts(0)),
    ("import unittest\nclass Suite(unittest.TestCase):\n @unittest.skip('fixture')\n def test_a(self): pass\n", counts(0, skipped=1)),
])
def test_forward_empty_and_all_skipped_still_refused_with_real_counts(isolated, source, expected):
    root = isolated / "repo"
    qa = root / "qa"
    qa.mkdir(parents=True)
    (root / ".devtool.toml").write_text('[project]\nrunner = "python"\n')
    (qa / "test_suite.py").write_text(source)
    declaration = {"id": "forward-unittest-1", "runner": "python", "required": True,
                   "command": ["python3", "-B", "-c", UNIT_BOOT, "qa/test_suite.py"]}
    results, _ = run_artifact_tests(root, {"validation": {"tests": [declaration]}})
    assert results[0].returncode != 0
    assert results[0].metadata["tests"] == expected
    assert results[0].metadata["test_evidence"] == "stdout"


def test_verbose_skipped_subtest_does_not_claim_disjoint_live_counts():
    tracker = GenericProgressTracker(ARGV, '.', 'test', Console(force_terminal=False))
    for line in ['test_a (test_suite.Suite.test_a) ... ',
                 "  test_a (test_suite.Suite.test_a) (i=1) ... skipped 'fixture'",
                 'Ran 3 tests in 0.001s', 'OK (skipped=1)']:
        tracker.update_from_line(line)
    tracker.finish(0)
    assert tracker.snapshot()['tests_total'] == 0
    assert tracker.snapshot()['total'] is None
