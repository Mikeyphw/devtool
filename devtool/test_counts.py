from __future__ import annotations

__test__ = False  # Prevent pytest from collecting production TSYS modules.

from dataclasses import dataclass, field
import json
import re
from typing import Any, Iterable, Mapping, Sequence

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CARGO_RE = re.compile(r"test result:\s+\w+\.\s+(\d+) passed;\s+(\d+) failed;\s+(\d+) ignored(?:;\s+(\d+) measured)?(?:;\s+(\d+) filtered out)?", re.I)
_MAVEN_RE = re.compile(r"Tests run:\s*(\d+)\s*,\s*Failures:\s*(\d+)\s*,\s*Errors:\s*(\d+)\s*,\s*Skipped:\s*(\d+)", re.I)
_JEST_RE = re.compile(r"^Tests:\s*(.*)$", re.I)
_VITEST_RE = re.compile(r"^Tests\s+(.*?)(?:\((\d+)\))?\s*$", re.I)
_COUNT_WORD_RE = re.compile(r"(\d+)\s+(passed|failed|skipped|pending|todo|ignored|total)\b", re.I)
_TAP_RE = re.compile(r"^#\s*(tests|pass|fail|skip|skipped|todo|cancelled)\s+(\d+)\s*$", re.I)

@dataclass(slots=True)
class TestCounts:
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    total: int = 0


# A single stdlib TextTestRunner command emits one Ran/verdict pair. Bound the
# decimal fields before converting them or expanding aggregate TestCaseResults.
_UNITTEST_RUN = re.compile(r"Ran ([0-9]{1,6}) (?:test|tests) in [0-9]+(?:\.[0-9]+)?s")
_UNITTEST_VERDICT = re.compile(r"(OK|FAILED|NO TESTS RAN)(?: \(([^()]*)\))?")
_UNITTEST_METRIC = re.compile(r"(failures|errors|skipped|expected failures|unexpected successes)=([0-9]{1,6})")
_UNITTEST_AMBIGUOUS = re.compile(
    r"^(?:FAIL|ERROR): (?:setUpClass|tearDownClass|setUpModule|tearDownModule)\b"
    r"|^(?:FAIL|ERROR): .*\) (?:\[.*\] )?\(.*\)$"
    r"|^\s+.*\) (?:\[.*\] )?\(.*\) \.\.\. skipped\b"
)
_UNITTEST_MAX_CASES = 100_000


def is_unittest_command(argv: Sequence[str], *, framework: str = "") -> bool:
    """Recognize Python's module route and the immutable forward launcher boot.

    Do not infer a framework from arbitrary source strings or script arguments.
    A reviewed runner's explicit framework also covers its transport wrappers.
    """
    if str(framework).strip().lower() == "unittest":
        return True
    if not argv or not re.fullmatch(r"(?:python|pypy)(?:[0-9]+(?:\.[0-9]+)?)?(?:\.exe)?",
                                   re.split(r"[/\\]", str(argv[0]))[-1], re.I):
        return False
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "-m":
            return i + 1 < len(argv) and argv[i + 1] == "unittest"
        if arg == "-c":
            from .launcher_v4_package import UNIT_BOOT
            return i + 2 == len(argv) - 1 and argv[i + 1] == UNIT_BOOT
        if arg in {"-W", "-X", "--check-hash-based-pycs"}:
            i += 2
        elif re.fullmatch(r"-[bBdEhiIOPqsSuv]+", arg) or arg.startswith(("-W", "-X")):
            i += 1
        else:
            return False
    return False


@dataclass(frozen=True, slots=True)
class UnittestFooter:
    total: int
    verdict: str
    failures: int = 0
    errors: int = 0
    skipped: int = 0
    expected_failures: int = 0
    unexpected_successes: int = 0

    @property
    def counts(self) -> TestCounts:
        failed = self.failures + self.errors + self.unexpected_successes
        skipped = self.skipped + self.expected_failures
        return TestCounts(self.total - failed - skipped, failed, skipped, self.total)


def parse_unittest_verdict(total: int, text: str) -> UnittestFooter | None:
    """Decode an arithmetic-consistent stdlib footer, not test identities."""
    match = _UNITTEST_VERDICT.fullmatch(text)
    if match is None or not 0 <= total <= _UNITTEST_MAX_CASES:
        return None
    values: dict[str, int] = {}
    if match[2] is not None:
        for field in match[2].split(", "):
            metric = _UNITTEST_METRIC.fullmatch(field)
            if metric is None or metric[1] in values or int(metric[2]) == 0:
                return None
            values[metric[1]] = int(metric[2])
    footer = UnittestFooter(total, match[1], **{k.replace(" ", "_"): v for k, v in values.items()})
    counts = footer.counts
    if counts.passed < 0 or (footer.verdict == "FAILED") != (counts.failed > 0):
        return None
    if footer.verdict == "NO TESTS RAN" and (total or values):
        return None
    return footer


@dataclass(slots=True)
class UnittestOutput:
    """One complete footer per invocation; repeated/partial pairs are unknown.

    unittest reports outcome events, not case identities. Detect explicit
    subtest/class-fixture or repeated failure headers that make a four-counter
    projection ambiguous. Incomplete/ambiguous output is not a zero-test run.
    """
    footer: UnittestFooter | None = None
    _pending: int | None = None
    _invalid: bool = False
    _failure_headers: set[str] = field(default_factory=set)

    def feed(self, line: str) -> bool:
        raw = _ANSI_RE.sub("", line).rstrip()
        text = raw.strip()
        if not text or self._invalid:
            return False
        header = re.match(r"^(?:FAIL|ERROR): (.+)$", text)
        if _UNITTEST_AMBIGUOUS.search(raw) or (header and header[1] in self._failure_headers):
            self._invalid = True
        elif header:
            self._failure_headers.add(header[1])
        match = _UNITTEST_RUN.fullmatch(text)
        if not match and re.match(r"^Ran [0-9]+ tests? in ", text):
            self._invalid = True
        if match and not self._invalid:
            if self._pending is not None or self.footer is not None:
                self._invalid = True
            else:
                self._pending = int(match[1])
                return False
        elif self._pending is not None and not self._invalid:
            self.footer = parse_unittest_verdict(self._pending, text)
            self._pending = None
            if self.footer is None:
                self._invalid = True
            else:
                return True
        if self._invalid:
            changed = self.footer is not None
            self.footer = None
            return changed
        return False

    def result(self, returncode: int | None = None) -> UnittestFooter | None:
        if self._invalid or self._pending is not None or self.footer is None:
            return None
        # A stopped child or a success footer followed by process failure is
        # not complete positive evidence. Keep real all-skipped/empty counts
        # even when the forward bootstrap correctly refuses qualification.
        if returncode is not None:
            if returncode < 0 or returncode >= 124:
                return None
            if returncode and self.footer.verdict == "OK" and self.footer.counts.passed:
                return None
        return self.footer


def unittest_terminal_footer(output: str, *, returncode: int | None = None) -> UnittestFooter | None:
    parser = UnittestOutput()
    for line in output.splitlines():
        parser.feed(line)
    return parser.result(returncode)


def _count_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def counts_from_mapping(value: Mapping[str, Any] | None) -> TestCounts | None:
    """Normalize a structured test-count mapping without scraping console text.

    Accept both canonical ``passed/failed/skipped/total`` fields and the live
    progress ``tests_*`` projection. Presence of any counter is authoritative,
    including an all-zero result (for example, a test command that discovered
    no tests).
    """
    if not isinstance(value, Mapping):
        return None
    canonical_keys = ("passed", "failed", "skipped", "total")
    progress_keys = ("tests_passed", "tests_failed", "tests_skipped", "tests_total")
    if any(key in value for key in canonical_keys):
        counts = TestCounts(
            passed=_count_int(value.get("passed")),
            failed=_count_int(value.get("failed")),
            skipped=_count_int(value.get("skipped")),
            total=_count_int(value.get("total")),
        )
    elif any(key in value for key in progress_keys):
        counts = TestCounts(
            passed=_count_int(value.get("tests_passed")),
            failed=_count_int(value.get("tests_failed")),
            skipped=_count_int(value.get("tests_skipped")),
            total=_count_int(value.get("tests_total")),
        )
    else:
        return None
    if counts.total <= 0:
        counts.total = counts.passed + counts.failed + counts.skipped
    return counts


def structured_counts_from_metadata(metadata: Mapping[str, Any] | None) -> TestCounts | None:
    """Return one authoritative structured count set for a result/phase.

    ``metadata.tests`` is the canonical runner projection. ``go_test.tests`` is
    accepted as a compatibility bridge for Go results produced before that
    projection was attached. The two are alternatives, never additive, which
    prevents one Go result from being counted twice.
    """
    if not isinstance(metadata, Mapping):
        return None
    tests = metadata.get("tests")
    counts = counts_from_mapping(tests if isinstance(tests, Mapping) else None)
    if counts is not None:
        return counts
    go_test = metadata.get("go_test")
    if isinstance(go_test, Mapping):
        go_tests = go_test.get("tests")
        counts = counts_from_mapping(go_tests if isinstance(go_tests, Mapping) else None)
        if counts is not None:
            return counts
    if any(key in metadata for key in ("tests_passed", "tests_failed", "tests_skipped", "tests_total")):
        return counts_from_mapping(metadata)
    return None


def aggregate_structured_counts(items: Iterable[Mapping[str, Any]]) -> TestCounts | None:
    """Aggregate independent structured result/phase counters exactly once."""
    found = False
    total = TestCounts()
    for item in items:
        counts = structured_counts_from_metadata(item)
        if counts is None:
            continue
        found = True
        total.passed += counts.passed
        total.failed += counts.failed
        total.skipped += counts.skipped
        total.total += counts.total
    return total if found else None


def structured_counts_from_payload(payload: Mapping[str, Any] | None) -> TestCounts | None:
    """Resolve final structured counts from a machine/CLI payload.

    Final completion/top-level summaries are authoritative. Older payloads are
    recovered from per-result metadata, including ``metadata.go_test.tests``.
    """
    if not isinstance(payload, Mapping):
        return None
    completion = payload.get("completion")
    if isinstance(completion, Mapping):
        tests = completion.get("tests")
        counts = counts_from_mapping(tests if isinstance(tests, Mapping) else None)
        if counts is not None:
            return counts
    tests = payload.get("tests")
    counts = counts_from_mapping(tests if isinstance(tests, Mapping) else None)
    if counts is not None:
        return counts
    go_test = payload.get("go_test")
    if isinstance(go_test, Mapping):
        go_tests = go_test.get("tests")
        counts = counts_from_mapping(go_tests if isinstance(go_tests, Mapping) else None)
        if counts is not None:
            return counts
    results = payload.get("results")
    if isinstance(results, list):
        metadata_items = [
            item.get("metadata")
            for item in results
            if isinstance(item, Mapping) and isinstance(item.get("metadata"), Mapping)
        ]
        counts = aggregate_structured_counts(metadata_items)
        if counts is not None:
            return counts
    return None

@dataclass(slots=True)
class TestCountAccumulator:
    """Normalize common test-runner output into Devtool's shared counters.

    Summary formats replace the current framework total. Per-test Go JSON is
    keyed by package/test identity so duplicate/replayed lines cannot inflate it.
    """
    framework: str = ""
    counts: TestCounts = field(default_factory=TestCounts)
    _go_status: dict[tuple[str, str], str] = field(default_factory=dict)
    _tap: dict[str, int] = field(default_factory=dict)
    _maven_results_pending: bool = False
    _maven_aggregate: TestCounts = field(default_factory=TestCounts)
    _maven_saw_aggregate: bool = False
    _unittest: UnittestOutput = field(default_factory=UnittestOutput)

    @classmethod
    def for_argv(cls, argv: list[str]) -> "TestCountAccumulator":
        joined = " ".join(argv).lower()
        framework = ""
        if is_unittest_command(argv):
            framework = "unittest"
        elif "pytest" in joined:
            framework = "pytest"
        elif "cargo" in joined and "test" in joined:
            framework = "cargo"
        elif "mvn" in joined or "maven" in joined:
            framework = "maven"
        elif any(x in joined for x in ("jest", "vitest", "node --test", "npm test", "npm run test", "pnpm test", "yarn test")):
            framework = "node"
        elif "go test" in joined:
            framework = "go"
        return cls(framework=framework)

    def feed(self, line: str) -> bool:
        if self.framework == "unittest":
            if not self._unittest.feed(line):
                return False
            footer = self._unittest.result()
            self.counts = footer.counts if footer is not None else TestCounts()
            return True
        text = _ANSI_RE.sub("", line).strip()
        if not text or self.framework == "pytest":
            return False
        if self._feed_go(text):
            return True
        m = _CARGO_RE.search(text)
        if m:
            passed, failed, ignored = map(int, m.group(1, 2, 3))
            self.counts = TestCounts(
                self.counts.passed + passed, self.counts.failed + failed,
                self.counts.skipped + ignored, self.counts.total + passed + failed + ignored,
            )
            return True
        if self.framework == "maven" and re.search(r"\bResults:\s*$", text, re.I):
            self._maven_results_pending = True
            return False
        m = _MAVEN_RE.search(text)
        if m:
            total, failures, errors, skipped = map(int, m.groups())
            current = TestCounts(max(0, total - failures - errors - skipped), failures + errors, skipped, total)
            if self.framework == "maven" and self._maven_results_pending:
                self._maven_results_pending = False
                self._maven_saw_aggregate = True
                self._maven_aggregate = TestCounts(
                    self._maven_aggregate.passed + current.passed,
                    self._maven_aggregate.failed + current.failed,
                    self._maven_aggregate.skipped + current.skipped,
                    self._maven_aggregate.total + current.total,
                )
                self.counts = TestCounts(
                    self._maven_aggregate.passed, self._maven_aggregate.failed,
                    self._maven_aggregate.skipped, self._maven_aggregate.total,
                )
            elif not self._maven_saw_aggregate:
                # Fallback for runners/log formats that emit only one summary.
                # Once Surefire's `Results:` aggregate appears, class-level
                # summaries are ignored to avoid double-counting.
                self.counts = current
            return True
        if self.framework == "node":
            if self._feed_node(text):
                return True
        return False

    def finish(self, returncode: int) -> bool:
        """Discard provisional unittest counts if the process was interrupted."""
        if self.framework != "unittest":
            return False
        footer = self._unittest.result(returncode)
        self.counts = footer.counts if footer is not None else TestCounts()
        return footer is not None

    def _feed_go(self, text: str) -> bool:
        if self.framework != "go" or not text.startswith("{"):
            return False
        try:
            event: dict[str, Any] = json.loads(text)
        except (ValueError, TypeError):
            return False
        test = str(event.get("Test") or "")
        action = str(event.get("Action") or "")
        if not test or action not in {"pass", "fail", "skip"}:
            return False
        key = (str(event.get("Package") or ""), test)
        self._go_status[key] = action
        values = list(self._go_status.values())
        self.counts = TestCounts(values.count("pass"), values.count("fail"), values.count("skip"), len(values))
        return True

    def _feed_node(self, text: str) -> bool:
        tap = _TAP_RE.match(text)
        if tap:
            self._tap[tap.group(1).lower()] = int(tap.group(2))
            total = self._tap.get("tests", 0)
            passed = self._tap.get("pass", 0)
            # Node TAP can report cancelled tests separately. The shared model
            # has no cancelled bucket, so treat them as unsuccessful/failed
            # rather than silently losing them from accounting.
            failed = self._tap.get("fail", 0) + self._tap.get("cancelled", 0)
            skipped = (
                self._tap.get("skip", 0)
                + self._tap.get("skipped", 0)
                + self._tap.get("todo", 0)
            )
            if total or passed or failed or skipped:
                self.counts = TestCounts(passed, failed, skipped, total or passed + failed + skipped)
            return True
        m = _JEST_RE.match(text) or _VITEST_RE.match(text)
        if not m:
            return False
        body = m.group(1)
        values = {name.lower(): int(value) for value, name in _COUNT_WORD_RE.findall(body)}
        passed = values.get("passed", 0)
        failed = values.get("failed", 0)
        skipped = values.get("skipped", 0) + values.get("pending", 0) + values.get("todo", 0) + values.get("ignored", 0)
        total = values.get("total", 0)
        if len(m.groups()) > 1 and m.group(2):
            total = int(m.group(2))
        if not total:
            total = passed + failed + skipped
        if total:
            self.counts = TestCounts(passed, failed, skipped, total)
            return True
        return False
