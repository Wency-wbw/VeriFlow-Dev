"""What a green regression run is allowed to contain.

Two facts about a real suite had to be representable before a third-party
repository could be graded at all, and both were wrong in the direction that
fails closed but *unusably*:

* an ``xfail``-marked test that fails as expected leaves an exception behind;
  reading ``call.excinfo`` counted it as a failure while pytest itself reports
  "xfailed", so a suite with one expected failure looked self-contradictory
  (exit 0, one "failed") and every click run came back INCONCLUSIVE;
* a third-party suite skips platform-specific cases routinely. Treating *any*
  skip as "the run is incomplete" is the right default for an authored task
  (a patch that turns failing tests into skips is silencing them), but it makes
  a repository with 25 legitimate skips permanently ungradable.

The rule now is a declared baseline, in the same shape as the failure baseline:
skips up to the declared count are fine, more than that is INCONCLUSIVE.
"""

import sys
from pathlib import Path

import pytest

from optimind.coding_agent.editing import Workspace
from optimind.coding_agent.types import VerificationOutcome
from optimind.coding_agent.verification import check_regression

SUITE = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]

MODULE = '''"""Calc."""


def total(values):
    return sum(values)
'''

#: One passing case, one expected failure, and a configurable number of skips.
CASES = '''import pytest

from demo.calc import total


def test_total():
    assert total([1, 2]) == 3


@pytest.mark.xfail(reason="known upstream behaviour")
def test_expected_failure():
    assert False


def test_skipped_{index}():
    pytest.skip("platform-specific")


'''


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src" / "demo").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "demo" / "calc.py").write_text(MODULE, encoding="utf-8")
    (root / "tests" / "test_calc.py").write_text(CASES.format(index=1), encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    return root


def run(repo: Path, *, baseline_skipped: int | None, baseline_failures: int | None = None):
    with Workspace(repo) as workspace:
        return check_regression(
            workspace,
            SUITE,
            baseline_failures=baseline_failures,
            baseline_skipped=baseline_skipped,
            timeout_seconds=120,
        )


def test_an_expected_failure_is_not_counted_as_a_failure(repo: Path):
    """The probe's per-case count and pytest's summary must agree."""
    check = run(repo, baseline_skipped=1)
    assert check.outcome is VerificationOutcome.PASSED
    assert check.exit_code == 0
    # The probe's own record separates the expected failure from the skips,
    # which is exactly where the counting used to go wrong.
    assert "'failed': 0" in check.detail
    assert "'skipped': 1, 'xfailed': 1" in check.detail


def test_a_skip_the_task_never_declared_makes_the_run_inconclusive(repo: Path):
    """The default stays strict: an undeclared skip is not a pass."""
    check = run(repo, baseline_skipped=None)
    assert check.outcome is VerificationOutcome.INCONCLUSIVE
    assert "跳过" in check.detail and "基线只允许 0" in check.detail


def test_skips_beyond_the_declared_baseline_are_inconclusive(repo: Path):
    """Declaring the base commit's skips is not a licence to add more."""
    (repo / "tests" / "test_extra.py").write_text(
        "import pytest\n\n\n@pytest.mark.skip(reason='added')\n"
        "def test_extra():\n    assert False\n",
        encoding="utf-8",
    )
    check = run(repo, baseline_skipped=1)
    assert check.outcome is VerificationOutcome.INCONCLUSIVE
    assert "记录到 2 个被跳过的用例" in check.detail
    assert "基线只允许 1 个跳过" in check.detail


def test_the_declared_baseline_is_carried_from_the_pin_to_the_task_spec():
    """One number, one source: the pin measures it, the task spec declares it."""
    from optimind.coding_agent.real_repos import CLICK
    from optimind.coding_agent.real_tasks import REAL_TASK_SET
    from optimind.coding_agent.tasks import task_spec

    click_tasks = [item for item in REAL_TASK_SET if item.real_repo == "click"]
    assert click_tasks
    for definition in click_tasks:
        spec = task_spec(definition, Path("/tmp/x"), "deadbeef")
        assert spec.baseline_skipped == CLICK.test_baseline_skipped
