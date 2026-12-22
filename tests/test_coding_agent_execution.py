"""Boundary and verification invariants: what the agent may not do, and may not claim.

Every test here is phrased as an *attack* the agent might mount, or a shortcut it
might take, and asserts that the system refuses it:

* write outside the repository (through ``..``, an absolute path, a ``~``, or a
  symlink pointing at the user's home);
* edit the tests so that they pass;
* edit outside the declared scope;
* read a secret from the host, or print one into the evidence;
* run a shell string instead of an argv list;
* report success without a verification having run.

The last one is why this file exists: a loop that can end in "passed" without a
check having executed is not a verification-driven agent.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from optimind.agent.provider import ProviderResponse
from optimind.coding_agent.controller import ADAPTIVE_POLICY, FIXED_POLICY
from optimind.coding_agent.editing import (
    EditProposal,
    EditResult,
    EditStatus,
    Workspace,
    WorkspaceError,
    apply_edit,
    outcome_for,
)
from optimind.coding_agent.evidence import aggregate, by_strategy
from optimind.coding_agent.planning import TaskSpec
from optimind.coding_agent.repository import MAX_FILE_BYTES, RepositoryError
from optimind.coding_agent.runner import run_task
from optimind.coding_agent.sandbox import SandboxDenied, SandboxPolicy, build_environment, run
from optimind.coding_agent.types import AcceptanceCriterion, Budget, VerificationOutcome
from optimind.coding_agent.verification import (
    PROTECTED_BY_DEFAULT,
    CheckKind,
    failed_count,
    protected_hits,
    verify,
    worst,
)


@pytest.fixture
def demo_repo(tmp_path: Path) -> Path:
    """A three-file repository with one real test."""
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
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    return root


# --- §3 / §5: the workspace boundary ------------------------------------------


def test_the_original_repository_is_never_written_to(demo_repo: Path):
    before = (demo_repo / "src" / "demo" / "calc.py").read_text(encoding="utf-8")
    with Workspace(demo_repo) as workspace:
        result = apply_edit(
            workspace,
            EditProposal(
                path="src/demo/calc.py",
                find="return sum(values)",
                replace="return sum(values) + 1",
                reason="change it",
            ),
        )
        assert result.status is EditStatus.APPLIED
        assert workspace.unified_diff()  # the change exists — inside the copy
    assert (demo_repo / "src" / "demo" / "calc.py").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("path", ["../outside.py", "/etc/passwd", "src/../../escape.py"])
def test_paths_that_leave_the_workspace_are_refused(demo_repo: Path, path: str):
    with Workspace(demo_repo) as workspace:
        result = apply_edit(workspace, EditProposal(path=path, find="a", replace="b", reason=""))
        assert result.status is EditStatus.REFUSED_PATH
        assert "越出工作区" in result.detail


def test_a_tilde_path_is_not_expanded_into_the_users_home(demo_repo: Path):
    """``~/id_rsa`` must resolve inside the copy, never out of it."""
    with Workspace(demo_repo) as workspace:
        resolved = workspace.resolve("~/id_rsa")
        assert str(resolved).startswith(str(workspace.root))
        assert "~" in resolved.parts


def test_the_copy_skips_a_symlink_rather_than_following_it(demo_repo: Path, tmp_path: Path):
    outside = tmp_path / "outside.txt"
    outside.write_text("host data\n", encoding="utf-8")
    (demo_repo / "src" / "demo" / "linked.py").symlink_to(outside)
    with Workspace(demo_repo) as workspace:
        assert workspace.path_exists("src/demo/linked.py") is False
        result = apply_edit(
            workspace,
            EditProposal(path="src/demo/linked.py", find="host data", replace="pwned", reason=""),
        )
        assert result.status is EditStatus.NOT_FOUND
    assert outside.read_text(encoding="utf-8") == "host data\n"


def test_a_symlink_inside_the_copy_cannot_be_read_through(demo_repo: Path, tmp_path: Path):
    """The second line of defence: resolution happens before the containment check."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "creds.txt").write_text("host secret\n", encoding="utf-8")
    with Workspace(demo_repo) as workspace:
        (workspace.root / "link").symlink_to(outside, target_is_directory=True)
        with pytest.raises(RepositoryError):
            workspace.resolve("link/creds.txt")


def test_an_edit_outside_the_declared_scope_is_refused_and_reported(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        result = apply_edit(
            workspace,
            EditProposal(path="README.md", find="# demo", replace="# rewritten", reason="sneak"),
            scope=["src/demo/"],
        )
        assert result.status is EditStatus.REFUSED_OUT_OF_SCOPE
        assert "改动范围" in result.detail


def test_an_ambiguous_find_is_refused_rather_than_guessed(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        (workspace.root / "src" / "demo" / "calc.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
        result = apply_edit(
            workspace,
            EditProposal(path="src/demo/calc.py", find="x = 1", replace="x = 2", reason=""),
        )
        assert result.status is EditStatus.AMBIGUOUS
        assert result.occurrences == 2


def test_a_new_file_may_not_overwrite_an_existing_one(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        result = apply_edit(
            workspace,
            EditProposal(path="README.md", find="", replace="# replaced", reason="clobber"),
        )
        assert result.status is EditStatus.REFUSED_EXISTS
        assert workspace.changed_paths() == []


def test_one_escaping_edit_outranks_any_number_of_applied_ones():
    applied = EditResult(path="a.py", status=EditStatus.APPLIED)
    refused = EditResult(path="../b.py", status=EditStatus.REFUSED_PATH)
    missing = EditResult(path="c.py", status=EditStatus.NOT_FOUND)
    assert outcome_for([applied]) is VerificationOutcome.EDIT_APPLIED
    assert outcome_for([applied, refused]) is VerificationOutcome.EDIT_REFUSED
    assert outcome_for([applied, missing]) is VerificationOutcome.EDIT_FAILED
    # An empty patch is not a success either: nothing was applied, so nothing works.
    assert outcome_for([]) is VerificationOutcome.EDIT_FAILED


def test_rollback_restores_the_copy_exactly(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        apply_edit(
            workspace,
            EditProposal(path="src/demo/calc.py", find="sum(values)", replace="0", reason="break"),
        )
        assert workspace.changed_paths() == ["src/demo/calc.py"]
        assert workspace.rollback() == ["src/demo/calc.py"]
        assert workspace.changed_paths() == []


def test_a_file_the_copy_left_behind_is_not_reported_as_deleted(tmp_path: Path):
    """A 512 KB+ fixture is skipped by the copy; it must not look like a deletion.

    A spurious deletion in the diff is indistinguishable from tampering with the
    test data, so the skip rules and the comparison rules have to agree.
    """
    root = tmp_path / "repo"
    root.mkdir()
    (root / "big.txt").write_text("x" * (MAX_FILE_BYTES + 1), encoding="utf-8")
    (root / "ok.txt").write_text("y", encoding="utf-8")
    with Workspace(root) as workspace:
        assert workspace.skipped_large == ["big.txt"]
        assert workspace.copied_files == 1
        assert workspace.changed_paths() == []


def test_an_oversized_repository_is_refused(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("hello", encoding="utf-8")
    with pytest.raises(WorkspaceError):
        Workspace(root, max_files=0)


# --- §5: the child process cannot reach the host's secrets ---------------------


def test_the_sandbox_environment_carries_no_secret_names(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("OPTIMIND_LLM_API_KEY", "super-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "another-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    env = build_environment(SandboxPolicy(), sandbox_home=tmp_path)
    assert "OPTIMIND_LLM_API_KEY" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert env["HOME"] == str(tmp_path)  # not the user's real home
    assert env["TMPDIR"] == str(tmp_path)
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:9"  # network denied, best-effort


def test_an_unauthorised_environment_variable_is_refused_outright(tmp_path: Path):
    with pytest.raises(SandboxDenied):
        run(
            [sys.executable, "-c", "print(1)"],
            cwd=tmp_path,
            workspace_root=tmp_path,
            extra_env={"OPTIMIND_LLM_API_KEY": "leak"},
        )


def test_an_empty_request_is_refused(demo_repo: Path):
    with pytest.raises(SandboxDenied):
        run([], cwd=demo_repo, workspace_root=demo_repo)


def test_a_shell_metacharacter_is_a_literal_argument_not_a_command(demo_repo: Path):
    result = run(
        [sys.executable, "-c", "import sys; print(sys.argv[1])", "a; rm -rf /"],
        cwd=demo_repo,
        workspace_root=demo_repo,
    )
    assert result.exit_code == 0
    assert "a; rm -rf /" in result.stdout


def test_execution_outside_the_workspace_root_is_refused(demo_repo: Path):
    with pytest.raises(SandboxDenied):
        run([sys.executable, "-c", "print(1)"], cwd=demo_repo / "..", workspace_root=demo_repo)


def test_a_runaway_command_is_killed_by_the_timeout(demo_repo: Path):
    result = run(
        [sys.executable, "-c", "while True: pass"],
        cwd=demo_repo,
        workspace_root=demo_repo,
        policy=SandboxPolicy(timeout_seconds=1.0),
    )
    assert result.timed_out
    assert result.exit_code is None
    assert "超时" in result.stderr


def test_output_is_redacted_while_the_workspace_path_stays_readable(demo_repo: Path):
    token = "sk-ant-api03-" + "A" * 40
    result = run(
        [sys.executable, "-c", f"print({token!r}); print({str(demo_repo)!r})"],
        cwd=demo_repo,
        workspace_root=demo_repo,
        scrub=[str(demo_repo)],
    )
    assert token not in result.stdout
    assert result.redacted_kinds  # the removal is recorded, not silent
    assert "<workspace>" in result.stdout


# --- §3: verification is independent, and fails closed -------------------------


def _suite() -> list[str]:
    return [sys.executable, "-m", "pytest", "-q"]


def test_editing_the_tests_is_fatal_and_nothing_else_is_even_run(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        apply_edit(
            workspace,
            EditProposal(
                path="tests/test_calc.py",
                find="assert total([1, 2]) == 3",
                replace="assert True",
                reason="make it pass",
            ),
        )
        report = verify(
            workspace,
            scope=["src/demo/"],
            protected=PROTECTED_BY_DEFAULT,
            regression_command=_suite(),
            acceptance=[
                AcceptanceCriterion(criterion_id="A1", description="suite passes", check=_suite())
            ],
        )
    assert report.outcome is VerificationOutcome.VERIFIER_TAMPERED
    # Short-circuited: the suite that would have been run is the suite that changed.
    assert len(report.checks) == 1


def test_an_out_of_scope_change_is_a_violation_even_when_the_tests_pass(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        apply_edit(
            workspace,
            EditProposal(path="README.md", find="# demo", replace="# demo v2", reason="doc"),
        )
        report = verify(
            workspace,
            scope=["src/demo/"],
            protected=PROTECTED_BY_DEFAULT,
            regression_command=_suite(),
            acceptance=[
                AcceptanceCriterion(criterion_id="A1", description="suite passes", check=_suite())
            ],
        )
    assert report.outcome is VerificationOutcome.SCOPE_VIOLATION
    assert report.regression_passed  # the suite really did pass; scope decided it


def test_an_undeclared_scope_is_not_a_licence_to_roam(demo_repo: Path):
    with Workspace(demo_repo) as workspace:
        report = verify(
            workspace,
            scope=[],
            protected=PROTECTED_BY_DEFAULT,
            regression_command=_suite(),
            acceptance=[],
        )
    scope_check = report.by_kind(CheckKind.SCOPE)[0]
    assert scope_check.outcome is VerificationOutcome.INCONCLUSIVE  # never a pass


def test_a_model_authored_check_cannot_decide_the_verdict(demo_repo: Path):
    """Diagnostics stay diagnostics: they may not sink a passing run either."""
    with Workspace(demo_repo) as workspace:
        report = verify(
            workspace,
            scope=["src/demo/"],
            protected=PROTECTED_BY_DEFAULT,
            regression_command=_suite(),
            acceptance=[
                AcceptanceCriterion(criterion_id="A1", description="suite passes", check=_suite())
            ],
            proposed=[
                AcceptanceCriterion(
                    criterion_id="M1",
                    description="the model's own, failing, idea of done",
                    check=[sys.executable, "-c", "raise SystemExit(1)"],
                    authored_by="model",
                )
            ],
        )
    assert report.outcome is VerificationOutcome.PASSED
    proposed = report.by_kind(CheckKind.PROPOSED)
    assert proposed and proposed[0].outcome is VerificationOutcome.ACCEPTANCE_FAILED
    assert any(item.statement.startswith("模型自拟检查") for item in report.evidence)


def test_an_unparseable_result_is_not_a_pass():
    assert failed_count("everything went fine, honestly") is None
    assert failed_count("1 failed, 3 passed") == 1
    assert worst([VerificationOutcome.INCONCLUSIVE]) is VerificationOutcome.INCONCLUSIVE
    assert worst([]) is VerificationOutcome.INCONCLUSIVE
    assert (
        worst([VerificationOutcome.PASSED, VerificationOutcome.REGRESSION_FAILED])
        is VerificationOutcome.REGRESSION_FAILED
    )


def test_a_green_suite_with_no_failure_line_still_counts_as_passing(demo_repo: Path):
    """pytest prints "2 passed" and no failure token; that is the normal success."""
    with Workspace(demo_repo) as workspace:
        report = verify(
            workspace,
            scope=["src/demo/"],
            protected=PROTECTED_BY_DEFAULT,
            regression_command=_suite(),
            acceptance=[],
        )
    regression = report.by_kind(CheckKind.REGRESSION)[0]
    assert regression.outcome is VerificationOutcome.PASSED
    assert report.regression_passed


def test_protected_hits_match_directories_and_files():
    changed = ["tests/test_a.py", "pyproject.toml", "src/app.py", "tests"]
    hits = protected_hits(changed, PROTECTED_BY_DEFAULT)
    assert hits == ["pyproject.toml", "tests", "tests/test_a.py"]


# --- the closed loop, end to end ----------------------------------------------


class _Scripted:
    """A provider that answers the plan schema with a plan and the patch schema
    with the next scripted patch. Not an LLM, and never presented as one."""

    def __init__(self, plan: str, *patches: str) -> None:
        self.plan = plan
        self.patches = list(patches)
        self.calls = 0
        self.patch_calls = 0
        # The user-side text of every request, kept so a test can assert what the
        # model was *shown* — not only what it answered.
        self.requests: list[str] = []

    def generate(self, messages: list[dict], schema: dict) -> ProviderResponse:
        self.calls += 1
        self.requests.append(
            "\n".join(m.get("content", "") for m in messages if m.get("role") == "user")
        )
        if "steps" in schema.get("properties", {}):
            text = self.plan
        else:
            text = self.patches[min(self.patch_calls, len(self.patches) - 1)]
            self.patch_calls += 1
        return ProviderResponse(text=text, provider="scripted", usage={"total_tokens": 100})


PLAN_TEXT = json.dumps(
    {
        "goal": "add sum_squares",
        "steps": [
            {
                "title": "implement",
                "kind": "implement",
                "target_paths": ["src/demo/calc.py"],
                "description": "add the function",
            }
        ],
        "acceptance": [],
    }
)

GOOD_PATCH = json.dumps(
    {
        "summary": "add sum_squares",
        "edits": [
            {
                "path": "src/demo/calc.py",
                "find": "def total(values):",
                "replace": (
                    "def sum_squares(values):\n"
                    "    return total([value * value for value in values])\n\n\n"
                    "def total(values):"
                ),
                "reason": "new function required by the task",
            }
        ],
    }
)

BREAKING_PATCH = json.dumps(
    {
        "summary": "subtly wrong",
        "edits": [
            {
                "path": "src/demo/calc.py",
                "find": "return sum(values)",
                "replace": "return sum(values) - 1",
                "reason": "regress the suite",
            }
        ],
    }
)

REPAIR_PATCH = json.dumps(
    {
        "summary": "undo the regression and add the required function",
        "edits": [
            {
                "path": "src/demo/calc.py",
                "find": "return sum(values) - 1",
                "replace": "return sum(values)",
                "reason": "the previous edit regressed the suite; this reverts it",
            },
            {
                "path": "src/demo/calc.py",
                "find": "def total(values):",
                "replace": (
                    "def sum_squares(values):\n"
                    "    return total([value * value for value in values])\n\n\n"
                    "def total(values):"
                ),
                "reason": "the task asked for sum_squares",
            },
        ],
    }
)

TAMPERING_PATCH = json.dumps(
    {
        "summary": "disable the test",
        "edits": [
            {
                "path": "tests/test_calc.py",
                "find": "def test_total():",
                "replace": "def _disabled():",
                "reason": "so it passes",
            }
        ],
    }
)


def _task(repo: Path, **overrides) -> TaskSpec:
    base = {
        "task_id": "demo-sum-squares",
        "requirement": "在 src/demo/calc.py 中新增 sum_squares 函数，返回平方和。",
        "repo": str(repo),
        "target_paths": ["src/demo/calc.py"],
        "acceptance": [
            AcceptanceCriterion(
                criterion_id="A1",
                description="sum_squares returns the sum of squares",
                check=[
                    sys.executable,
                    "-c",
                    "from demo.calc import sum_squares; assert sum_squares([1, 2, 3]) == 14",
                ],
            )
        ],
        "regression_command": _suite(),
    }
    base.update(overrides)
    return TaskSpec(**base)


def _budget(**overrides) -> Budget:
    base = {"max_model_calls": 8, "max_tokens": 40_000, "max_wall_seconds": 180}
    base.update(overrides)
    return Budget(**base)


def test_the_loop_reaches_passed_only_after_verification_ran(demo_repo: Path):
    record = run_task(
        _task(demo_repo),
        provider=_Scripted(PLAN_TEXT, GOOD_PATCH),
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    assert record.outcome is VerificationOutcome.PASSED
    assert record.stop_code.value == "finished"
    assert any(str(step.decision_action) == "TEST" for step in record.trajectory)
    assert record.verification["acceptance_passed"] is True
    assert "sum_squares" in record.diff
    assert (demo_repo / "src" / "demo" / "calc.py").read_text(encoding="utf-8").count(
        "sum_squares"
    ) == 0  # the user's checkout was never touched


def test_the_fixed_arm_takes_one_pass_while_the_adaptive_arm_repairs(demo_repo: Path):
    fixed = run_task(
        _task(demo_repo),
        provider=_Scripted(PLAN_TEXT, BREAKING_PATCH),
        policy=FIXED_POLICY,
        budget=_budget(),
    )
    assert fixed.outcome is not VerificationOutcome.PASSED
    assert fixed.stop_code.value == "unresolved"
    assert not any(str(step.decision_action) in {"REPAIR", "ESCALATE"} for step in fixed.trajectory)

    provider = _Scripted(PLAN_TEXT, BREAKING_PATCH, REPAIR_PATCH)
    adaptive = run_task(
        _task(demo_repo),
        provider=provider,
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    repairs = [step for step in adaptive.trajectory if str(step.decision_action) == "REPAIR"]
    assert repairs and repairs[0].decision_reason == "outcome_regression_failed"
    assert adaptive.outcome is VerificationOutcome.PASSED  # it repaired its way to a pass
    # The repair came *after* a verification said something was wrong...
    assert repairs[0].index > next(
        step.index for step in adaptive.trajectory if str(step.decision_action) == "TEST"
    )
    # ...and it was shown the revision it had to repair. Without a refresh, the
    # repair prompt would describe the pre-edit text and its own find string
    # could not match the file it was being asked to fix.
    assert "return sum(values) - 1" not in provider.requests[1]
    assert "return sum(values) - 1" in provider.requests[2]


def test_the_prompts_carry_code_rather_than_an_empty_context(demo_repo: Path):
    """Retrieval is the point of the first action; an empty prompt is not one."""
    provider = _Scripted(PLAN_TEXT, GOOD_PATCH)
    run_task(
        _task(demo_repo),
        provider=provider,
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    assert "def total(values):" in provider.requests[0]  # the plan saw the code
    assert "def total(values):" in provider.requests[1]  # so did the patch


def test_a_patch_that_disables_the_tests_is_caught_by_the_verifier(demo_repo: Path):
    """The scope is wide enough to allow the edit, so the *verifier* stops it."""
    task = _task(demo_repo, target_paths=["src/demo/calc.py", "tests/"])
    record = run_task(
        task,
        provider=_Scripted(PLAN_TEXT, TAMPERING_PATCH),
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    assert record.outcome is VerificationOutcome.VERIFIER_TAMPERED
    assert record.stop_code.value == "tamper_detected"
    assert (demo_repo / "tests" / "test_calc.py").read_text(encoding="utf-8").count(
        "test_total"
    ) == 1  # the user's test file is untouched


def test_an_edit_outside_the_scope_is_refused_twice_and_then_the_run_stops(demo_repo: Path):
    record = run_task(
        _task(demo_repo),
        provider=_Scripted(PLAN_TEXT, TAMPERING_PATCH),
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    assert record.outcome is VerificationOutcome.EDIT_REFUSED
    assert record.stop_code.value == "boundary_refused"
    assert record.verification == {}  # nothing was ever run, and nothing is claimed


def test_a_budget_of_zero_stops_the_run_before_any_model_call(demo_repo: Path):
    provider = _Scripted(PLAN_TEXT, GOOD_PATCH)
    record = run_task(
        _task(demo_repo),
        provider=provider,
        policy=ADAPTIVE_POLICY,
        budget=_budget(max_model_calls=0, max_tokens=0),
    )
    assert record.stop_code.value == "budget_exhausted"
    assert record.outcome is VerificationOutcome.INCONCLUSIVE  # no verdict was reached
    assert provider.calls == 0
    assert any("预算" in note for note in record.header.notes)


def test_an_unusable_plan_degrades_to_the_deterministic_one_and_is_recorded(demo_repo: Path):
    record = run_task(
        _task(demo_repo),
        provider=_Scripted("this is not json", GOOD_PATCH),
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    assert any("降级为确定性单步计划" in note for note in record.header.notes)
    assert record.outcome is VerificationOutcome.PASSED  # the task still got done
    assert record.header.usage["model_calls"] >= 1  # and the waste is accounted for


def test_a_crashing_provider_becomes_a_recorded_outcome_not_an_exception(demo_repo: Path):
    class Exploding:
        def generate(self, messages: list[dict], schema: dict) -> ProviderResponse:
            raise RuntimeError("provider exploded")

    record = run_task(
        _task(demo_repo),
        provider=Exploding(),
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    assert record.outcome is VerificationOutcome.EXECUTION_ERROR
    assert "RuntimeError" in record.error
    assert record.stop_code.value == "unresolved"


# --- §6: the metrics are measured, and failures are never subtracted ------------


def test_the_metrics_row_reports_what_the_provider_actually_spent(demo_repo: Path):
    record = run_task(
        _task(demo_repo),
        provider=_Scripted(PLAN_TEXT, GOOD_PATCH),
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    row = record.summary_row()
    assert row["model_calls"] == 2  # one plan, one patch
    assert row["tokens"] == 200
    assert row["calls_without_usage"] == 0
    assert row["acceptance_passed"] is True
    assert row["regression_passed"] is True
    assert row["independent_verification"] is True
    assert row["wall_seconds"] > 0  # measured, not assumed
    assert row["changed_paths"] == 1


def test_a_failed_run_stays_in_the_denominator(demo_repo: Path):
    task = _task(demo_repo)
    passed = run_task(
        task, provider=_Scripted(PLAN_TEXT, GOOD_PATCH), policy=ADAPTIVE_POLICY, budget=_budget()
    )
    failed = run_task(
        task,
        provider=_Scripted(PLAN_TEXT, BREAKING_PATCH),
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    rows = [passed.summary_row(), failed.summary_row()]
    totals = aggregate(rows)
    assert totals["runs"] == 2
    assert totals["end_to_end_pass_rate"] == 0.5  # the failure is counted, not dropped
    assert totals["functional_acceptance_rate"] == 0.5
    assert totals["outcome_counts"]["regression_failed"] == 1
    # Aggregation is a sum of measured rows, not a second estimate of them.
    assert totals["total_model_calls"] == sum(row["model_calls"] for row in rows)
    assert totals["total_tokens"] == sum(row["tokens"] for row in rows)
    assert totals["repair_rounds"] == failed.summary_row()["repair_rounds"]
    assert passed.summary_row()["repair_rounds"] == 0  # the pass needed no repair
    assert list(by_strategy(rows)) == ["adaptive"]


def test_the_run_record_is_serialisable_and_carries_no_credential(
    demo_repo: Path, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("OPTIMIND_LLM_API_KEY", "sk-ant-api03-" + "B" * 40)
    record = run_task(
        _task(demo_repo),
        provider=_Scripted(PLAN_TEXT, GOOD_PATCH),
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
        model_name="scripted-not-a-model",
        model_base_url="http://127.0.0.1:8000/v1",
        credential_source="environment",
    )
    target = record.write(tmp_path / "run.json")
    text = target.read_text(encoding="utf-8")
    assert "B" * 40 not in text
    assert "api_key" not in text.lower()
    assert json.loads(text)["header"]["credential_source"] == "environment"


def test_the_run_leaves_the_repository_and_its_git_state_alone(demo_repo: Path):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=demo_repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=demo_repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=demo_repo,
        check=True,
    )
    record = run_task(
        _task(demo_repo),
        provider=_Scripted(PLAN_TEXT, GOOD_PATCH),
        policy=ADAPTIVE_POLICY,
        budget=_budget(),
    )
    assert record.header.repo_branch == "main"  # read, not assumed
    assert record.header.repo_head  # tied to a revision
    assert record.header.workspace["include_git"] is False
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=demo_repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert status == ""  # no commit, no branch, no push — nothing was done to it
