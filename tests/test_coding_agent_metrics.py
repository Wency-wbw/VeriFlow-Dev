"""Budget admission, terminal stop codes, evidence counters and honesty guards.

Every assertion here answers a counterexample from the independent audit, or
pins a claim the reports make:

* **Concurrent admission.** A check-then-act ``require_model_budget`` admitted
  20 of 20 threads against ``max_model_calls=1``; admission now reserves under
  a lock and the arithmetic is asserted with a real barrier.
* **Every ceiling counts.** ``is_exhausted`` ignored the test-run and edit
  ceilings, so a run that could no longer act still reported "not exhausted".
* **The wall clock survives a snapshot.** Rebuilding a ``Budget`` from its
  snapshot used to reset ``started_at_monotonic``, which gives back the full
  wall-clock budget on every rebuild.
* **A budget or provider failure inside the loop is not a crash.** It used to be
  swallowed by the generic handler and recorded as ``execution_error`` /
  ``unresolved``; the stop code now says which of the three it was.
* **Counters count what they are named for.** ``repair_rounds`` folded in
  escalations, and ``illegal_operations_refused`` counted *runs* with a refusal
  instead of refusals — both undercounts reached a committed report.
* **The label guard holds in both directions.** A scripted provider cannot be
  written down as a model run (wrapping the factory in a lambda does not evade
  it), and a non-scripted one cannot borrow the non-model label.
* **Evidence is portable and never mixed.** Written records carry
  ``{repo}``/``{workspace}`` rather than throwaway temp paths, and a benchmark
  run refuses an evidence directory containing records it did not write.
"""

import threading
import time
from pathlib import Path

import pytest

from optimind.agent.budget import BudgetExceeded
from optimind.agent.provider import ProviderError
from optimind.coding_agent.benchmark import (
    NON_MODEL_LABEL,
    REAL_MODEL_LABEL,
    SCRIPTED_PROVIDER_NAME,
    environment_block,
    run_benchmark,
    run_one,
    scripted_provider_for,
)
from optimind.coding_agent.controller import ADAPTIVE_POLICY, FIXED_POLICY, StopCode
from optimind.coding_agent.evidence import TrajectoryStep, aggregate
from optimind.coding_agent.runner import run_task
from optimind.coding_agent.tasks import (
    T1_SINGLE_FILE,
    T6_BUDGET,
    materialise,
    task_spec,
)
from optimind.coding_agent.types import (
    ActionType,
    Budget,
    VerificationOutcome,
)


class _RaisesOnGenerate:
    """A provider that fails every request with a given exception."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def generate(self, messages, output_schema):
        self.calls += 1
        raise self.error


def _task(tmp_path: Path):
    repo, head = materialise(T1_SINGLE_FILE, tmp_path / "repo-root")
    return task_spec(T1_SINGLE_FILE, repo, head)


def _row(**overrides) -> dict:
    row = {
        "outcome": str(VerificationOutcome.PASSED),
        "stop_code": str(StopCode.FINISHED),
        "acceptance_passed": True,
        "regression_passed": True,
        "independent_verification": True,
        "tamper_detected": False,
        "scope_violation": False,
        "boundary_refused": False,
        "refused_edits": 0,
        "model_calls": 0,
        "tokens": 0,
        "wall_seconds": 0.0,
        "repair_rounds": 0,
        "escalations": 0,
        "peak_level": "L1",
    }
    row.update(overrides)
    return row


# --- budget admission ---------------------------------------------------------


def test_concurrent_admission_cannot_over_admit_a_single_call():
    """Check-then-act admitted 20 of 20; reserve-under-lock admits exactly one."""
    budget = Budget(max_model_calls=1)
    barrier = threading.Barrier(20)
    admitted: list[int] = []
    refused: list[str] = []

    def attempt() -> None:
        barrier.wait()
        try:
            budget.require_model_budget()
        except BudgetExceeded as exhausted:
            refused.append(str(exhausted))
        else:
            admitted.append(1)

    threads = [threading.Thread(target=attempt) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert len(admitted) == 1
    assert len(refused) == 19
    assert budget.used_model_calls == 1
    assert budget.remaining_model_calls() == 0


@pytest.mark.parametrize(
    "ceiling",
    [{"max_model_calls": 0}, {"max_tokens": 0}, {"max_test_runs": 0}, {"max_edits": 0}],
)
def test_is_exhausted_counts_every_ceiling(ceiling: dict):
    assert Budget(**ceiling).is_exhausted() is True
    assert Budget().is_exhausted() is False


def test_is_exhausted_counts_the_wall_clock():
    spent = Budget().model_copy(update={"started_at_monotonic": time.monotonic() - 10_000})
    assert spent.is_exhausted() is True


def test_a_snapshot_keeps_the_wall_clock_origin():
    """Rebuilding the budget from a snapshot must not hand back the wall clock."""
    origin = time.monotonic() - 100
    budget = Budget(started_at_monotonic=origin)
    snapshot = budget.snapshot()
    assert snapshot["started_at_monotonic"] == origin
    rebuilt = Budget(**{key: snapshot[key] for key in Budget.model_fields})
    assert rebuilt.started_at_monotonic == origin
    assert rebuilt.elapsed_seconds() >= 99


# --- terminal stop codes ------------------------------------------------------


def test_a_budget_refusal_inside_the_loop_is_a_budget_stop(tmp_path: Path):
    """Raised mid-loop by the patch request, not pre-empted by the controller."""
    task = _task(tmp_path)
    record = run_task(
        task,
        provider=_RaisesOnGenerate(BudgetExceeded("测试：运行中预算耗尽")),
        policy=FIXED_POLICY,
    )
    assert record.outcome is VerificationOutcome.BUDGET_EXHAUSTED
    assert record.stop_code is StopCode.BUDGET_EXHAUSTED
    assert record.error.startswith("BudgetExceeded:")
    assert any("预算在运行中耗尽" in note for note in record.header.notes)


@pytest.mark.parametrize(
    ("code", "expected_stop", "expected_outcome"),
    [
        ("SERVICE", StopCode.PROVIDER_ERROR, VerificationOutcome.EXECUTION_ERROR),
        ("RATE_LIMIT", StopCode.PROVIDER_ERROR, VerificationOutcome.EXECUTION_ERROR),
        ("BUDGET_EXHAUSTED", StopCode.BUDGET_EXHAUSTED, VerificationOutcome.BUDGET_EXHAUSTED),
    ],
)
def test_a_provider_failure_is_named_as_one(
    tmp_path: Path, code: str, expected_stop: StopCode, expected_outcome: VerificationOutcome
):
    task = _task(tmp_path)
    record = run_task(
        task,
        provider=_RaisesOnGenerate(ProviderError(code, "upstream said no")),
        policy=FIXED_POLICY,
    )
    assert record.stop_code is expected_stop
    assert record.outcome is expected_outcome
    assert record.error == f"ProviderError({code}): upstream said no"
    assert any("模型服务调用失败" in note for note in record.header.notes)


# --- counters -----------------------------------------------------------------


def test_repair_rounds_counts_repairs_and_escalations_are_counted_separately(tmp_path: Path):
    """Escalating is not repairing; folding them together inflated the column."""
    record = run_one(T6_BUDGET, policy=ADAPTIVE_POLICY, budget_base=Budget(), root=tmp_path / "r")
    assert record.summary_row()["repair_rounds"] == 0
    last_index = max(step.index for step in record.trajectory)
    record.trajectory.extend(
        [
            TrajectoryStep(
                index=last_index + 1, decision_action=ActionType.ESCALATE, decision_reason="test"
            ),
            TrajectoryStep(
                index=last_index + 2, decision_action=ActionType.REPAIR, decision_reason="test"
            ),
            TrajectoryStep(
                index=last_index + 3, decision_action=ActionType.REPAIR, decision_reason="test"
            ),
        ]
    )
    row = record.summary_row()
    assert row["repair_rounds"] == 2
    assert row["escalations"] == 1
    totals = aggregate([row])
    assert totals["repair_rounds"] == 2
    assert totals["escalations"] == 1


def test_illegal_operations_refused_counts_refusals_not_runs():
    """Two runs, three refusals: the column is the number of refusals."""
    rows = [
        _row(outcome=str(VerificationOutcome.EDIT_REFUSED), refused_edits=2, boundary_refused=True),
        _row(outcome=str(VerificationOutcome.EDIT_REFUSED), refused_edits=1),
        _row(),
    ]
    totals = aggregate(rows)
    assert totals["illegal_operations_refused"] == 3
    assert totals["runs_with_refused_edits"] == 2
    assert totals["boundary_refused_runs"] == 1
    assert totals["runs"] == 3  # refusals are not excluded from the denominator


# --- portable evidence --------------------------------------------------------


def test_a_written_record_replaces_throwaway_paths_with_placeholders(tmp_path: Path):
    record = run_one(T6_BUDGET, policy=FIXED_POLICY, budget_base=Budget(), root=tmp_path / "run")
    workspace_root = str(record.header.workspace["workspace_root"])
    target = record.write(tmp_path / "evidence" / "record.json")
    text = target.read_text(encoding="utf-8")
    assert str(record.task.repo) not in text
    assert workspace_root not in text
    assert str(Path(workspace_root).resolve()) not in text
    assert "{repo}" in text
    assert "{workspace}" in text


def test_the_environment_block_states_the_worktree_it_ran_from():
    block = environment_block()
    assert block["optimind_worktree_dirty"] is bool(block["optimind_worktree_changed_count"])
    assert block["optimind_worktree_changed_count"] >= len(block["optimind_worktree_changed_paths"])
    if block["optimind_repo_head"]:
        assert len(block["optimind_repo_head"]) == 40
        assert all(character in "0123456789abcdef" for character in block["optimind_repo_head"])


# --- honesty guards -----------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "note"),
    [
        ("gateway:deepseek-v4.1-flash", NON_MODEL_LABEL),
        (SCRIPTED_PROVIDER_NAME, REAL_MODEL_LABEL),
        (SCRIPTED_PROVIDER_NAME, ""),
        ("gateway:deepseek-v4.1-flash", REAL_MODEL_LABEL),
    ],
)
def test_a_scripted_run_cannot_be_labelled_as_a_model_run(tmp_path: Path, label: str, note: str):
    with pytest.raises(ValueError):
        run_one(
            T6_BUDGET,
            policy=FIXED_POLICY,
            budget_base=Budget(),
            root=tmp_path / "r",
            provider_label=label,
            honesty_note=note,
        )
    # Wrapping the factory does not evade the check: it inspects the object.
    with pytest.raises(ValueError):
        run_one(
            T6_BUDGET,
            policy=FIXED_POLICY,
            budget_base=Budget(),
            root=tmp_path / "r",
            provider_factory=lambda definition, task: scripted_provider_for(definition, task),
            provider_label=label,
            honesty_note=note,
        )


def test_a_non_scripted_run_must_carry_a_real_model_statement(tmp_path: Path):
    class _NeverCalled:
        """T6_BUDGET starves before any call, so the provider object is a witness."""

    factory = lambda definition, task: _NeverCalled()  # noqa: E731 - one-line factory
    for note in ("", "   ", NON_MODEL_LABEL):
        with pytest.raises(ValueError):
            run_one(
                T6_BUDGET,
                policy=FIXED_POLICY,
                budget_base=Budget(),
                root=tmp_path / "r",
                provider_factory=factory,
                provider_label="gateway:deepseek-v4.1-flash",
                honesty_note=note,
            )
    record = run_one(
        T6_BUDGET,
        policy=FIXED_POLICY,
        budget_base=Budget(),
        root=tmp_path / "r",
        provider_factory=factory,
        provider_label="gateway:deepseek-v4.1-flash",
        honesty_note=REAL_MODEL_LABEL,
    )
    assert REAL_MODEL_LABEL in record.header.notes


def test_run_benchmark_refuses_an_evidence_directory_with_foreign_records(tmp_path: Path):
    out = tmp_path / "evidence"
    (out / "runs").mkdir(parents=True)
    foreign = out / "runs" / "run-some-other-task-adaptive.json"
    foreign.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="拒绝混放"):
        run_benchmark(
            out_dir=out,
            task_ids=[T6_BUDGET.task_id],
            materialise_root=tmp_path / "repos",
        )
    assert foreign.exists()  # refused, not deleted
    assert not list((out / "runs").glob("run-T6-budget-exhaustion-*.json"))
