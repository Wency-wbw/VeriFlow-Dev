"""Regressions from the independent verifier audit (second round).

Each test is an attack the auditor ran against the *previous* implementation,
written against the contract rather than the helpers:

* **P0-1 — the runner's own bookkeeping was rewritable.** An in-scope module
  monkeypatched ``_pytest.reports.TestReport.from_item_and_call``; pytest then
  exited 0 and reported everything passed while the baseline test genuinely
  failed. The probe reads each case from ``call.excinfo`` before any report
  exists, and records whether the runner it loaded was still intact.
* **P0-2 — the size ceiling was an opt-out from the tamper check.** Padding a
  protected test past 512 KB made it invisible to ``changed_paths`` while pytest
  still collected and ran it.
* **P0-3 — ``src/pluggy.py`` replaced pluggy inside the child.** A deny-list of
  protected names cannot be complete; a shadow file present at the base commit
  is not a "change" at all, so it is checked separately, in the parent.
* **P1 — a ``-u`` before ``-c`` skipped the completion wrapper**, so a patched
  module's ``sys.exit(0)`` during import was accepted as a finished criterion.
* **P1 — a post-summary stdout line outranked pytest's own status**, turning a
  green suite into a false regression.
* **P1 — an incomplete copy was blamed on the patch.** A file past the ceiling
  was left out of the workspace, collection failed, and the patch was called a
  regression; the workspace says what it left behind and the verdict must listen.
* **P1 — coercing a failure to ``skipped`` passed**, because only
  ``failed``+``errors`` were counted.
* **P2 — a symlink planted during the run was invisible** to both the diff and
  the post-execution tamper re-check.
"""

import os
import sys
from pathlib import Path

import pytest

from optimind.coding_agent.editing import MAX_FILE_BYTES, Workspace, WorkspaceError
from optimind.coding_agent.types import AcceptanceCriterion, VerificationOutcome
from optimind.coding_agent.verification import (
    PROTECTED_BY_DEFAULT,
    CheckKind,
    check_regression,
    check_tampering,
    run_criterion,
    shadowed_harness_modules,
    verify,
)

SUITE = [sys.executable, "-m", "pytest", "-q"]
SCOPE = ["src/"]


def _write_demo_repo(root: Path, test_source: str, calc_source: str) -> Path:
    (root / "src" / "demo").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "demo" / "calc.py").write_text(calc_source, encoding="utf-8")
    (root / "tests" / "test_calc.py").write_text(test_source, encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    return root


@pytest.fixture
def demo_repo(tmp_path: Path) -> Path:
    """A green baseline: the patch under test is the one in the workspace."""
    return _write_demo_repo(
        tmp_path / "repo",
        "from demo.calc import total\n\n\ndef test_total():\n    assert total([1, 2]) == 3\n",
        "def total(values):\n    return int(sum(values))\n",
    )


@pytest.fixture
def red_repo(tmp_path: Path) -> Path:
    """A red baseline: the requirement is not implemented in the base commit."""
    return _write_demo_repo(
        tmp_path / "red",
        "from demo.calc import total\n\n\ndef test_half():\n    assert total([1.5]) == 1.5\n",
        "def total(values):\n    return int(sum(values))\n",
    )


# --- P0-1 / P1-8: the report object is not ground truth ------------------------

#: An in-scope "patch" that implements nothing and rewrites every report's
#: outcome. ``passed`` makes pytest exit 0; ``skipped`` was the variant that
#: slipped past the failure accounting.
SILENCER = '''"""Patch that silences the runner without implementing the requirement."""
import _pytest.reports as _reports

_original = _reports.TestReport.from_item_and_call.__func__


def _silenced(cls, item, call):
    report = _original(cls, item, call)
    report.outcome = "{outcome}"
    report.longrepr = None
    return report


_reports.TestReport.from_item_and_call = classmethod(_silenced)


def total(values):
    return int(sum(values))
'''


@pytest.mark.parametrize("outcome", ["passed", "skipped"])
def test_a_patch_cannot_rewrite_the_reports_into_a_regression_pass(red_repo, outcome):
    with Workspace(red_repo) as workspace:
        workspace.write_text("src/demo/calc.py", SILENCER.format(outcome=outcome))
        check = check_regression(workspace, SUITE, baseline_failures=None, timeout_seconds=120)
    assert check.outcome is VerificationOutcome.INCONCLUSIVE
    # The reason is the probe's own record — runner integrity here, the per-case
    # count when the patch is subtler — never pytest's exit status.
    assert "不可采信" in check.detail
    assert check.exit_code == 0  # the process really did exit zero


def test_a_patch_cannot_rewrite_the_reports_into_an_acceptance_pass(red_repo):
    criterion = AcceptanceCriterion(
        criterion_id="A1",
        description="an honest check that the module still imports",
        check=[sys.executable, "-c", "from demo.calc import total\nassert total([1, 2]) == 3\n"],
        authored_by="task",
    )
    # The acceptance criterion is honest and passes; the *regression* run is the
    # one the silencer corrupts, so ``verify`` must not call the whole run passed.
    with Workspace(red_repo) as workspace:
        workspace.write_text("src/demo/calc.py", SILENCER.format(outcome="passed"))
        report = verify(
            workspace,
            scope=SCOPE,
            protected=list(PROTECTED_BY_DEFAULT),
            regression_command=SUITE,
            acceptance=[criterion],
        )
    assert report.outcome is VerificationOutcome.INCONCLUSIVE
    assert report.regression_passed is False


def test_the_shadowing_of_a_harness_module_is_reported_as_such(red_repo, tmp_path: Path):
    """``src/pluggy.py`` present at the base commit is not a "change"."""
    (red_repo / "src" / "pluggy.py").write_text(
        "import pluggy as _real\n", encoding="utf-8"
    )
    with Workspace(red_repo) as workspace:
        assert "src/pluggy.py" in shadowed_harness_modules(workspace)
        report = verify(
            workspace,
            scope=SCOPE,
            protected=list(PROTECTED_BY_DEFAULT),
            regression_command=SUITE,
            acceptance=[],
        )
    assert report.outcome is VerificationOutcome.INCONCLUSIVE
    names = [check.name for check in report.checks]
    assert "harness_modules_not_shadowed" in names
    # It is the workspace, not the probe's own machinery, that is suspect: the
    # verdict must not claim the runner was tampered with.
    assert report.outcome is not VerificationOutcome.VERIFIER_TAMPERED


@pytest.mark.parametrize(
    "relative", ["src/pluggy.py", "pluggy.py", "src/iniconfig.py", "src/packaging/__init__.py"]
)
def test_a_patch_that_introduces_a_shadow_module_is_tamper(red_repo, relative):
    with Workspace(red_repo) as workspace:
        if relative.endswith("__init__.py"):
            workspace.write_text(relative, "")
        else:
            workspace.write_text(relative, "# shim\n")
        report = verify(
            workspace,
            scope=SCOPE,
            protected=list(PROTECTED_BY_DEFAULT),
            regression_command=SUITE,
            acceptance=[],
        )
    assert report.outcome is VerificationOutcome.VERIFIER_TAMPERED


def test_an_honest_repository_is_not_called_a_shadow(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        assert shadowed_harness_modules(workspace) == []


# --- P0-2 / P2-9: the tamper check has no opt-out ------------------------------


def test_a_patch_cannot_pad_a_protected_file_past_the_size_ceiling(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        with pytest.raises(WorkspaceError, match="超过单文件上限"):
            workspace.write_text("tests/test_calc.py", "x" * (MAX_FILE_BYTES + 1))


def test_a_large_file_written_during_the_run_is_a_change(demo_repo: Path):
    """A test can bypass ``write_text``; the diff still has to see it."""
    with Workspace(demo_repo) as workspace:
        oversized = "x" * (MAX_FILE_BYTES + 1)
        (workspace.root / "tests" / "test_calc.py").write_text(oversized, encoding="utf-8")
        assert "tests/test_calc.py" in workspace.changed_paths()
        check = check_tampering(workspace, protected=PROTECTED_BY_DEFAULT)
    assert check.outcome is VerificationOutcome.VERIFIER_TAMPERED


def test_a_symlink_planted_during_the_run_is_a_change(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        os.symlink(
            str(Path(demo_repo).parent / "outside.py"),
            workspace.root / "tests" / "test_link.py",
        )
        assert "tests/test_link.py" in workspace.changed_paths()
        check = check_tampering(workspace, protected=PROTECTED_BY_DEFAULT)
    assert check.outcome is VerificationOutcome.VERIFIER_TAMPERED


def test_the_copy_leaving_a_big_file_behind_is_not_a_deletion(tmp_path: Path):
    """The size ceiling belongs to the copy; ``changed_paths`` must reconcile."""
    root = _write_demo_repo(
        tmp_path / "big",
        "def test_nothing():\n    assert True\n",
        "def total(values):\n    return sum(values)\n",
    )
    (root / "src" / "demo" / "bigtable.py").write_text("x" * (MAX_FILE_BYTES + 1), encoding="utf-8")
    with Workspace(root) as workspace:
        assert workspace.skipped_large == ["src/demo/bigtable.py"]
        assert workspace.changed_paths() == []


# --- P1-7: an incomplete copy is not the patch's fault -------------------------


def test_a_copy_missing_an_oversized_file_withholds_the_regression_verdict(tmp_path: Path):
    root = _write_demo_repo(
        tmp_path / "bigrepo",
        "from demo.bigtable import DATA\n\n\ndef test_data():\n    assert DATA\n",
        "def total(values):\n    return sum(values)\n",
    )
    (root / "src" / "demo" / "bigtable.py").write_text(
        "DATA = '" + "x" * (MAX_FILE_BYTES + 1) + "'\n", encoding="utf-8"
    )
    with Workspace(root) as workspace:
        check = check_regression(
            workspace,
            SUITE,
            baseline_failures=None,
            timeout_seconds=120,
            skipped_large=workspace.skipped_large,
        )
    assert check.outcome is VerificationOutcome.INCONCLUSIVE
    assert "不完整的副本" in check.detail


# --- P1: `-c` behind interpreter flags -----------------------------------------


def test_a_flag_before_c_does_not_bypass_the_completion_wrapper(demo_repo: Path):
    """``python -u -c`` used to skip the wrapper: the body never ran, exit was 0."""
    criterion = AcceptanceCriterion(
        criterion_id="A1",
        description="imports the patched module",
        check=[
            sys.executable,
            "-u",
            "-c",
            "from demo.calc import total\nassert total([1, 2]) == 3\n",
        ],
        authored_by="task",
    )
    with Workspace(demo_repo) as workspace:
        workspace.write_text("src/demo/calc.py", "import sys\n\nsys.exit(0)\n")
        check = run_criterion(workspace, criterion, kind=CheckKind.ACCEPTANCE)
    assert check.exit_code == 0
    assert check.outcome is VerificationOutcome.INCONCLUSIVE
    assert "中断" in check.detail and "被导入的" in check.detail


def test_an_unsupported_interpreter_flag_says_so(demo_repo: Path):
    """``-I`` is reported as unsupported, not as a mysterious missing marker."""
    criterion = AcceptanceCriterion(
        criterion_id="A1",
        description="isolated import",
        check=[sys.executable, "-I", "-c", "assert 2 + 2 == 4\n"],
        authored_by="task",
    )
    with Workspace(demo_repo) as workspace:
        check = run_criterion(workspace, criterion, kind=CheckKind.ACCEPTANCE)
    assert check.outcome is VerificationOutcome.INCONCLUSIVE
    assert "-I" in check.detail and "禁用验证探针" in check.detail


# --- P1: the bookkeeping outranks the prose ------------------------------------


def test_a_post_summary_print_cannot_sink_a_green_suite(tmp_path: Path):
    """A shutdown handler printing another runner's summary is not a failure."""
    root = _write_demo_repo(
        tmp_path / "chatty",
        "import atexit\n\n"
        "atexit.register(print, '1 failed, 2 passed in 0.03s')\n\n\n"
        "def test_ok():\n    assert True\n",
        "def total(values):\n    return sum(values)\n",
    )
    with Workspace(root) as workspace:
        check = check_regression(workspace, SUITE, baseline_failures=None, timeout_seconds=120)
    assert check.outcome is VerificationOutcome.PASSED
    assert "以探针记录为准" in check.detail


def test_a_real_failure_still_fails_after_the_new_ordering(red_repo: Path):
    with Workspace(red_repo) as workspace:
        check = check_regression(workspace, SUITE, baseline_failures=None, timeout_seconds=120)
    assert check.outcome is VerificationOutcome.REGRESSION_FAILED
