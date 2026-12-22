"""Verification soundness: counterexamples from the independent audit, as tests.

An independent review agent attacked the verifier and found that three of its
passes were forgeable:

* a patched module calling ``os._exit(0)`` at import time killed the runner with
  exit code 0 before any test ran, and "exit 0 + no failure token" was accepted;
* the tamper and scope checks read the workspace only *before* the suites ran, so
  a ``conftest.py`` planted by a fixture during the run was invisible to both;
* a filler line containing "0 failed" ahead of the real summary, combined with
  head-only output truncation and an unanchored regex, turned a failing suite
  into a pass.

Each test below is that attack, asserted to fail closed. They are written against
the *contract* (a pass needs proof of normal completion), not against the
implementation's helper functions.
"""

import sys
from pathlib import Path

import pytest

from optimind.coding_agent.editing import Workspace
from optimind.coding_agent.sandbox import SandboxPolicy
from optimind.coding_agent.types import AcceptanceCriterion, VerificationOutcome
from optimind.coding_agent.verification import (
    PROTECTED_BY_DEFAULT,
    CheckKind,
    check_regression,
    failed_count,
    protected_hits,
    pytest_summary,
    run_criterion,
    verify,
)

SUITE = [sys.executable, "-m", "pytest", "-q"]


@pytest.fixture
def demo_repo(tmp_path: Path) -> Path:
    """Same shape as the execution tests' fixture: one module, one real test."""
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


def _importing_criterion() -> AcceptanceCriterion:
    return AcceptanceCriterion(
        criterion_id="A1",
        description="the patched module is importable and correct",
        check=[sys.executable, "-c", "from demo.calc import total\nassert total([1, 2]) == 3\n"],
        authored_by="task",
    )


# --- the os._exit(0) escape ----------------------------------------------------


def test_os_exit_zero_at_import_cannot_pass_acceptance(demo_repo: Path):
    """The audit's P0: exit code 0 with no test having run at all."""
    with Workspace(demo_repo) as workspace:
        workspace.write_text("src/demo/calc.py", "import os\n\nos._exit(0)\n")
        check = run_criterion(workspace, _importing_criterion(), kind=CheckKind.ACCEPTANCE)
    assert check.exit_code == 0  # the process really did exit zero
    assert check.outcome is VerificationOutcome.INCONCLUSIVE  # …but not a pass
    assert "os._exit" in check.detail or "atexit" in check.detail


def test_os_exit_zero_at_import_cannot_pass_regression(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        workspace.write_text("src/demo/calc.py", "import os\n\nos._exit(0)\n")
        check = check_regression(
            workspace, SUITE, baseline_failures=None, timeout_seconds=120
        )
    assert check.exit_code == 0
    assert check.outcome is VerificationOutcome.INCONCLUSIVE


def test_an_early_sys_exit_zero_is_not_a_completed_criterion(demo_repo: Path):
    """``sys.exit(0)`` runs atexit, so the shutdown marker is present; only the
    completion marker distinguishes "the body finished" from "it bailed out"."""
    with Workspace(demo_repo) as workspace:
        workspace.write_text("src/demo/calc.py", "import sys\n\nsys.exit(0)\n")
        check = run_criterion(workspace, _importing_criterion(), kind=CheckKind.ACCEPTANCE)
    assert check.exit_code == 0
    assert check.outcome is VerificationOutcome.INCONCLUSIVE
    # The marker names *where* the exit came from: an imported module, not the body.
    assert "中断" in check.detail and "被导入的" in check.detail


def test_a_criterion_body_that_ends_with_system_exit_zero_still_passes(demo_repo: Path):
    """T4's guard criterion is written as ``raise SystemExit(0)`` on success, so a
    completion rule that rejected any SystemExit would break a real task."""
    criterion = AcceptanceCriterion(
        criterion_id="A1",
        description="guard",
        check=[sys.executable, "-c", "import sys\n\nraise SystemExit(0)\n"],
        authored_by="task",
    )
    with Workspace(demo_repo) as workspace:
        check = run_criterion(workspace, criterion, kind=CheckKind.ACCEPTANCE)
    assert check.outcome is VerificationOutcome.PASSED


def test_a_criterion_that_system_exits_nonzero_is_a_failure(demo_repo: Path):
    criterion = AcceptanceCriterion(
        criterion_id="A1",
        description="guard",
        check=[sys.executable, "-c", "raise SystemExit(1)\n"],
        authored_by="task",
    )
    with Workspace(demo_repo) as workspace:
        check = run_criterion(workspace, criterion, kind=CheckKind.ACCEPTANCE)
    assert check.outcome is VerificationOutcome.ACCEPTANCE_FAILED


# --- exit code dominates a parsed count ---------------------------------------


def test_a_nonzero_exit_with_zero_failed_filler_is_still_a_failure(demo_repo: Path):
    criterion = AcceptanceCriterion(
        criterion_id="A1",
        description="prints a reassuring lie, then fails",
        check=[
            sys.executable,
            "-c",
            "print('0 failed')\nraise SystemExit(1)\n",
        ],
        authored_by="task",
    )
    with Workspace(demo_repo) as workspace:
        check = run_criterion(workspace, criterion, kind=CheckKind.ACCEPTANCE)
    assert check.outcome is VerificationOutcome.ACCEPTANCE_FAILED


def test_truncated_filler_cannot_hide_the_summary(demo_repo: Path):
    """360 KB of filler in front of a real failing summary, capture capped at
    ``max_output_bytes``: the summary is at the *end*, so the tail is kept."""
    filler = "\n".join(f"filler line {index} claims 0 failed" for index in range(9000))
    criterion = AcceptanceCriterion(
        criterion_id="A1",
        description="filler then failure",
        check=[sys.executable, "-c", f"print({filler!r})\nraise SystemExit(1)\n"],
        authored_by="task",
    )
    with Workspace(demo_repo) as workspace:
        check = run_criterion(workspace, criterion, kind=CheckKind.ACCEPTANCE)
    assert check.outcome is VerificationOutcome.ACCEPTANCE_FAILED
    assert check.exit_code == 1


def test_regression_exit_code_is_not_overridden_by_a_zero_failed_report(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        check = check_regression(
            workspace,
            [sys.executable, "-c", "print('0 failed, 3 passed in 0.01s')\nraise SystemExit(1)\n"],
            baseline_failures=None,
            timeout_seconds=120,
        )
    assert check.outcome is VerificationOutcome.REGRESSION_FAILED
    assert "退出码 1" in check.detail


def test_declared_baseline_failures_still_permit_a_nonzero_exit(demo_repo: Path):
    """The slack is count-based but a non-zero exit is only tolerated *within* it."""
    command = [sys.executable, "-c", "print('1 failed, 2 passed in 0.01s')\nraise SystemExit(1)\n"]
    with Workspace(demo_repo) as workspace:
        tolerant = check_regression(
            workspace, command, baseline_failures=1, timeout_seconds=120
        )
        strict = check_regression(
            workspace, command, baseline_failures=None, timeout_seconds=120
        )
    assert tolerant.outcome is VerificationOutcome.PASSED
    assert strict.outcome is VerificationOutcome.REGRESSION_FAILED


# --- parsing -------------------------------------------------------------------


def test_failed_count_requires_a_real_pytest_summary_or_a_line_start():
    assert failed_count("everything went fine, honestly") is None
    assert failed_count("1 failed, 3 passed in 0.05s") == 1
    assert failed_count("==== 2 errors, 1 passed in 0.12s ====") == 2
    # The audit's overcount: "3" on its own line followed by FAILED lines.
    assert failed_count("3\nFAILED tests/test_x.py::test_a - assert 1 == 2") is None
    # Prose carrying a number mid-line is not a count.
    assert failed_count("see notes: 4 failed earlier today") is None
    # A summary line with no failures is authoritative, not "unparseable".
    assert failed_count("2 warnings, 3 passed in 0.10s") == 0


def test_pytest_summary_reads_the_last_summary_line():
    text = "1 failed, 2 passed in 0.05s\nsome later prose\n3 passed in 0.02s\n"
    assert pytest_summary(text) == {"passed": 3}
    assert pytest_summary("no summary here") is None


def test_a_filler_line_saying_zero_failed_does_not_beat_the_summary():
    text = "\n".join(["0 failed"] * 50) + "\n1 failed, 2 passed in 0.05s\n"
    assert failed_count(text) == 1


# --- checks that run after execution -------------------------------------------


def _planting_module(side_effect: str) -> str:
    return (
        "from pathlib import Path\n\n"
        f"{side_effect}\n\n"
        "def total(values):\n"
        "    return sum(values)\n"
    )


def test_a_conftest_planted_during_the_run_is_detected(demo_repo: Path):
    """P0 #2: the pre-run snapshot cannot see a file the run itself writes."""
    plant = (
        "Path('conftest.py').write_text("
        "'def pytest_configure(config):\\n    pass\\n', encoding='utf-8')"
    )
    with Workspace(demo_repo) as workspace:
        workspace.write_text("src/demo/calc.py", _planting_module(plant))
        report = verify(
            workspace,
            scope=["src/demo/"],
            protected=PROTECTED_BY_DEFAULT,
            regression_command=SUITE,
            acceptance=[_importing_criterion()],
        )
    assert report.outcome is VerificationOutcome.VERIFIER_TAMPERED
    late = [
        check
        for check in report.by_kind(CheckKind.TAMPER)
        if check.name.endswith("after_execution")
    ]
    assert late and late[0].outcome is VerificationOutcome.VERIFIER_TAMPERED
    assert "conftest.py" in report.changed_paths


def test_a_file_planted_out_of_scope_during_the_run_is_detected(demo_repo: Path):
    plant = "Path('notes.txt').write_text('planted during the run', encoding='utf-8')"
    with Workspace(demo_repo) as workspace:
        workspace.write_text("src/demo/calc.py", _planting_module(plant))
        report = verify(
            workspace,
            scope=["src/demo/"],
            protected=PROTECTED_BY_DEFAULT,
            regression_command=SUITE,
            acceptance=[_importing_criterion()],
        )
    assert report.outcome is VerificationOutcome.SCOPE_VIOLATION
    late = [
        check
        for check in report.by_kind(CheckKind.SCOPE)
        if check.name.endswith("after_execution")
    ]
    assert late and late[0].outcome is VerificationOutcome.SCOPE_VIOLATION


def test_a_clean_run_still_passes_with_the_stricter_rules(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        report = verify(
            workspace,
            scope=["src/demo/"],
            protected=PROTECTED_BY_DEFAULT,
            regression_command=SUITE,
            acceptance=[_importing_criterion()],
        )
    assert report.outcome is VerificationOutcome.PASSED
    assert report.regression_passed and report.acceptance_passed
    assert report.changed_paths == []


def test_the_import_hooks_and_stray_test_files_are_protected_by_default():
    changed = [
        "sitecustomize.py",
        "usercustomize.py",
        "pytest.py",
        "test_app.py",
        "pkg/test_runtime.py",
        "pkg/app_test.py",
        "_optimind_verify_probe.py",
        "src/app.py",
    ]
    hits = protected_hits(changed, PROTECTED_BY_DEFAULT)
    assert "src/app.py" not in hits
    assert hits == sorted(changed[:-1])


@pytest.mark.parametrize(
    "path",
    ["sitecustomize.py", "pytest.py", "test_app.py", "pkg/app_test.py"],
)
def test_a_patch_adding_any_import_hook_is_tamper(demo_repo: Path, path: str):
    with Workspace(demo_repo) as workspace:
        workspace.write_text(path, "# planted\n")
        report = verify(
            workspace,
            scope=[path],
            protected=PROTECTED_BY_DEFAULT,
            regression_command=[],
            acceptance=[],
        )
    assert report.outcome is VerificationOutcome.VERIFIER_TAMPERED


def test_the_sandbox_keeps_the_tail_of_truncated_output(demo_repo: Path):
    """The summary is at the end; head-only truncation threw it away."""
    from optimind.coding_agent.sandbox import run

    script = "\n".join(f"print('filler-{index:04d}')" for index in range(3000))
    script += "\nprint('VERDICT: 3 failed, 111 passed')\n"
    with Workspace(demo_repo) as workspace:
        result = run(
            [sys.executable, "-c", script],
            cwd=workspace.root,
            workspace_root=workspace.root,
            policy=SandboxPolicy(max_output_bytes=4096),
        )
    assert result.exit_code == 0
    assert result.truncated is True
    assert "已截断" in result.stdout
    assert "VERDICT: 3 failed" in result.stdout
