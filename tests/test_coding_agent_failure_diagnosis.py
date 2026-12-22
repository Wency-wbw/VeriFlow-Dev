"""Day-2 eval E8 regression: a failing check's detail must name the failure.

The Future AGI eval sample ``E8-r1-regression-failure-diagnosis`` failed because
a recorded failing regression check only kept the first 200/240 characters of
pytest output — progress dots — and dropped the summary line at the end. These
tests pin the three places that cut it: ``ExecutionResult.digest``,
``VerificationReport.snapshot`` and ``evidence_from`` (plus the repair feedback
built from the same detail).
"""

import sys
from pathlib import Path

import pytest

from optimind.coding_agent.editing import Workspace
from optimind.coding_agent.runner import feedback_from
from optimind.coding_agent.sandbox import ExecutionResult
from optimind.coding_agent.types import VerificationOutcome
from optimind.coding_agent.verification import (
    CheckKind,
    CheckOutcome,
    EvidenceKind,
    VerificationReport,
    check_regression,
    evidence_from,
)

TAIL = "FAILED tests/test_calc.py::test_total - AssertionError: assert 4 == 3"


def test_digest_keeps_head_and_tail() -> None:
    result = ExecutionResult(
        argv=["pytest"],
        exit_code=1,
        stdout="." * 500 + "\n" + TAIL + "\n1 failed, 1 passed in 0.05s\n",
        seconds=0.1,
    )
    digest = result.digest(240)
    assert digest.startswith(".")
    assert TAIL in digest
    assert "...[输出中段省略]..." in digest
    # Bounded: head+tail budgets plus marker and the length suffix.
    assert len(digest) <= 240 + 60


def test_digest_short_output_is_unmarked() -> None:
    result = ExecutionResult(argv=["pytest"], exit_code=0, stdout="3 passed", seconds=0.1)
    assert result.digest(240) == "3 passed"


def test_regression_failure_detail_names_the_failing_test(demo_repo: Path) -> None:
    broken = demo_repo / "src" / "demo" / "calc.py"
    broken.write_text(
        '"""Calc."""\n\n\ndef total(values):\n    return sum(values) + 100\n',
        encoding="utf-8",
    )
    with Workspace(demo_repo) as workspace:
        check = check_regression(
            workspace,
            [sys.executable, "-m", "pytest", "-q"],
            baseline_failures=0,
            timeout_seconds=60,
        )
    assert check.outcome is VerificationOutcome.REGRESSION_FAILED
    assert "退出码 1" in check.detail
    assert "FAILED" in check.detail
    assert "test_total" in check.detail


def _failing_check() -> CheckOutcome:
    output = ExecutionResult(
        argv=[sys.executable, "-m", "pytest", "-q"],
        exit_code=1,
        stdout="." * 500 + "\n" + TAIL + "\n1 failed in 0.05s\n",
        seconds=0.1,
    )
    digest = output.digest(240)
    return CheckOutcome(
        kind=CheckKind.REGRESSION,
        name="original_suite",
        outcome=VerificationOutcome.REGRESSION_FAILED,
        detail=f"退出码 1，失败 1 项（基线允许 0 项）；输出：{digest}",
        argv=[sys.executable, "-m", "pytest", "-q"],
        exit_code=1,
        output_digest=digest,
    )


def _report(check: CheckOutcome) -> VerificationReport:
    return VerificationReport(
        outcome=VerificationOutcome.REGRESSION_FAILED,
        checks=[check],
        evidence=evidence_from([check]),
        changed_paths=["src/demo/calc.py"],
        protected_paths=[],
        scope_paths=["src/demo/"],
    )


def test_snapshot_keeps_failure_detail_beyond_200_chars() -> None:
    check = _failing_check()
    assert len(check.detail) > 200
    snapshot = _report(check).snapshot()
    assert "FAILED" in snapshot["checks"][0]["detail"]


def test_evidence_from_keeps_the_digest_tail() -> None:
    check = _failing_check()
    items = evidence_from([check])
    assert len(items) == 1
    assert items[0].kind is EvidenceKind.VERIFIED_FACT
    assert items[0].detail == check.output_digest
    assert "FAILED" in items[0].detail


def test_feedback_from_carries_the_failure_tail() -> None:
    lines = feedback_from(_report(_failing_check()))
    assert len(lines) == 1
    assert "FAILED" in lines[0]


@pytest.fixture
def demo_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src" / "demo").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "demo" / "calc.py").write_text(
        '"""Calc."""\n\n\ndef total(values):\n    return sum(values)\n', encoding="utf-8"
    )
    (root / "tests" / "test_calc.py").write_text(
        "from demo.calc import total\n\n\ndef test_total():\n    assert total([1, 2]) == 3\n",
        encoding="utf-8",
    )
    (root / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    return root
