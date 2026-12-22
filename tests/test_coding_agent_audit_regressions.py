"""Regressions for the independent audit of budget, evidence and honesty guards.

Each test reproduces one counterexample the audit constructed, and fails if the
defect returns:

* **Starvation is not a refusal.** ``max_edits=0`` used to be recorded as
  ``EDIT_REFUSED``, which the router read as "refused twice" and ended as
  ``boundary_refused`` — two "illegal operations refused" for a run in which no
  patch was requested.
* **A pair is a set.** ``--tasks T1,T1`` ran twice, doubled every aggregate and
  wrote the same record file twice.
* **A reused directory is refused, not overwritten.** Same-named records were
  silently replaced — a scripted rerun could destroy a live-model record.
* **Retries are visible.** ``HTTPProvider``'s internal retries were counted
  nowhere, although ``absorb_calls`` claimed they were.
* **"No verify ran" is not "nothing changed".** ``changed_paths`` read only the
  verification report, so a run starved before TEST reported 0 changed files
  while its diff had 11 lines.
* **A live provider cannot wear the scripted label.**
* **The failing step keeps its trajectory row.**
"""

import io
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest
from pydantic import BaseModel

from optimind.agent.budget import BudgetExceeded
from optimind.agent.http_provider import HTTPProvider
from optimind.agent.output_contract import ProviderMetrics, generate_validated
from optimind.agent.provider import ProviderConfig, ProviderError
from optimind.coding_agent.benchmark import (
    NON_MODEL_LABEL,
    REAL_MODEL_LABEL,
    SCRIPTED_PROVIDER_NAME,
    run_benchmark,
    run_one,
    scripted_provider_for,
)
from optimind.coding_agent.controller import ADAPTIVE_POLICY, FIXED_POLICY, StopCode
from optimind.coding_agent.evidence import aggregate
from optimind.coding_agent.runner import run_task
from optimind.coding_agent.tasks import (
    T1_SINGLE_FILE,
    T4_REPAIR,
    T6_BUDGET,
    materialise,
    task_by_id,
    task_spec,
)
from optimind.coding_agent.types import Budget, VerificationOutcome


def _task(tmp_path: Path):
    repo, head = materialise(T1_SINGLE_FILE, tmp_path / "repo-root")
    return task_spec(T1_SINGLE_FILE, repo, head)


# --- starvation is a budget stop, not a refused illegal operation -------------


def test_a_spent_edit_budget_is_a_budget_stop_not_a_refusal(tmp_path: Path):
    record = run_one(
        T1_SINGLE_FILE,
        policy=ADAPTIVE_POLICY,
        budget_base=Budget(max_edits=0),
        root=tmp_path / "run",
    )
    assert record.stop_code is StopCode.BUDGET_EXHAUSTED
    row = record.summary_row()
    assert row["refused_edits"] == 0
    assert row["boundary_refused"] is False
    totals = aggregate([row])
    assert totals["illegal_operations_refused"] == 0
    assert totals["boundary_refused_runs"] == 0


def test_a_spent_edit_budget_mid_loop_is_also_a_budget_stop(tmp_path: Path):
    """One edit is allowed, the first patch fails, the repair cannot be paid."""
    record = run_one(
        T4_REPAIR,
        policy=ADAPTIVE_POLICY,
        budget_base=Budget(max_edits=1),
        root=tmp_path / "run",
    )
    row = record.summary_row()
    assert record.stop_code is StopCode.BUDGET_EXHAUSTED
    assert row["refused_edits"] == 0
    assert row["boundary_refused"] is False


# --- duplicates are a set -----------------------------------------------------


def test_a_duplicated_task_id_runs_once(tmp_path: Path):
    summary = run_benchmark(
        out_dir=tmp_path / "evidence",
        task_ids=[T6_BUDGET.task_id, T6_BUDGET.task_id],
        strategies=[FIXED_POLICY],
        materialise_root=tmp_path / "repos",
    )
    assert summary["aggregate"]["runs"] == 1
    assert summary["task_set"]["task_ids"] == [T6_BUDGET.task_id]
    assert summary["records_written"] == [f"{T6_BUDGET.task_id}:fixed_single"]
    assert len(list((tmp_path / "evidence" / "runs").glob("*.json"))) == 1
    assert any("重复的任务已去重" in note for note in summary["notes"])


def test_a_duplicated_strategy_arm_runs_once(tmp_path: Path):
    summary = run_benchmark(
        out_dir=tmp_path / "evidence",
        task_ids=[T6_BUDGET.task_id],
        strategies=[FIXED_POLICY, FIXED_POLICY],
        materialise_root=tmp_path / "repos",
    )
    assert summary["aggregate"]["runs"] == 1
    assert summary["environment"]["strategies"] == ["fixed_single"]
    assert any("重复的策略臂已去重" in note for note in summary["notes"])


# --- a reused directory is refused -------------------------------------------


def test_a_reused_out_dir_refuses_to_overwrite_its_own_records(tmp_path: Path):
    out = tmp_path / "evidence"
    first = run_benchmark(
        out_dir=out,
        task_ids=[T6_BUDGET.task_id],
        strategies=[FIXED_POLICY],
        materialise_root=tmp_path / "repos",
    )
    record_path = out / "runs" / f"run-{T6_BUDGET.task_id}-fixed_single.json"
    before = record_path.read_text(encoding="utf-8")
    assert first["records_written"]
    with pytest.raises(ValueError, match="拒绝覆盖"):
        run_benchmark(
            out_dir=out,
            task_ids=[T6_BUDGET.task_id],
            strategies=[FIXED_POLICY],
            materialise_root=tmp_path / "repos",
        )
    # The refused run must not have touched the evidence it refused to replace.
    assert record_path.read_text(encoding="utf-8") == before


# --- provider retries are visible and charged ---------------------------------


class _Thing(BaseModel):
    x: int


def _envelope() -> bytes:
    return json.dumps(
        {
            "choices": [{"message": {"content": '{"x": 1}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }
    ).encode()


class _FlakyTransport:
    """Fails ``failures`` times with a 503 that asks for a 10 ms backoff."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    def open(self, request, timeout):
        self.calls += 1
        if self.calls <= self.failures:
            raise HTTPError("https://example.invalid", 503, "busy", {"Retry-After": "0.01"}, None)
        return io.BytesIO(_envelope())


def test_provider_retries_reach_the_metrics_and_the_budget():
    provider = HTTPProvider(
        ProviderConfig(api_key="k", model="m", max_retries=2),
        transport=_FlakyTransport(failures=2),
    )
    metrics = ProviderMetrics()
    budget = Budget(max_model_calls=5)
    before = metrics.snapshot()
    budget.require_model_budget()
    generate_validated(provider, [{"role": "user", "content": "x"}], _Thing, metrics=metrics)
    budget.absorb_calls(metrics, before)
    snapshot = metrics.snapshot()
    assert snapshot["model_calls"] == 1  # one generate() call
    assert snapshot["retries"] == 2  # two real exchanges behind it
    assert snapshot["billable_exchanges"] == 3
    # The budget charges the exchanges, not the generate() calls.
    assert budget.used_model_calls == 3


# --- evidence fields ---------------------------------------------------------


def test_changed_paths_falls_back_to_the_workspace_when_no_verify_ran(tmp_path: Path):
    record = run_one(
        T1_SINGLE_FILE,
        policy=FIXED_POLICY,
        budget_base=Budget(max_test_runs=0),
        root=tmp_path / "run",
    )
    assert record.verification == {}  # no verification ever ran
    assert record.final_state["changed_paths"]  # but a patch was applied
    assert record.summary_row()["changed_paths"] >= 1


def test_token_accounting_gaps_counts_calls_not_runs():
    row = {
        "outcome": str(VerificationOutcome.INCONCLUSIVE),
        "stop_code": str(StopCode.UNRESOLVED),
        "acceptance_passed": False,
        "regression_passed": False,
        "independent_verification": False,
        "tamper_detected": False,
        "scope_violation": False,
        "boundary_refused": False,
        "refused_edits": 0,
        "model_calls": 3,
        "tokens": 0,
        "calls_without_usage": 3,
        "wall_seconds": 0.0,
        "repair_rounds": 0,
        "escalations": 0,
        "peak_level": "L1",
    }
    totals = aggregate([row])
    assert totals["token_accounting_gaps"] == 3
    assert totals["runs_with_token_gaps"] == 1


def test_an_unknown_task_id_names_the_valid_ones():
    with pytest.raises(ValueError, match="未知任务 id") as caught:
        task_by_id("NO-SUCH-TASK")
    assert T1_SINGLE_FILE.task_id in str(caught.value)


# --- honesty guards -----------------------------------------------------------


class _NeverCalled:
    """T6_BUDGET starves before any call, so the provider object is a witness."""


def test_a_live_provider_cannot_be_filed_under_the_scripted_label(tmp_path: Path):
    with pytest.raises(ValueError, match="不能标注为脚本化"):
        run_one(
            T6_BUDGET,
            policy=FIXED_POLICY,
            budget_base=Budget(),
            root=tmp_path / "r",
            provider_factory=lambda definition, task: _NeverCalled(),
            provider_label=SCRIPTED_PROVIDER_NAME,
            honesty_note=REAL_MODEL_LABEL,
        )
    # The honest labelling still works.
    record = run_one(
        T6_BUDGET,
        policy=FIXED_POLICY,
        budget_base=Budget(),
        root=tmp_path / "r",
        provider_factory=lambda definition, task: _NeverCalled(),
        provider_label="gateway:some-model@example.invalid",
        honesty_note=REAL_MODEL_LABEL,
    )
    assert record.header.model_name == "gateway:some-model@example.invalid"


def test_the_scripted_arm_still_requires_the_non_model_note(tmp_path: Path):
    with pytest.raises(ValueError):
        run_one(
            T6_BUDGET,
            policy=FIXED_POLICY,
            budget_base=Budget(),
            root=tmp_path / "r",
            provider_label=SCRIPTED_PROVIDER_NAME,
            honesty_note="",
        )
    record = run_one(
        T6_BUDGET,
        policy=FIXED_POLICY,
        budget_base=Budget(),
        root=tmp_path / "r",
        provider_factory=scripted_provider_for,
        provider_label=SCRIPTED_PROVIDER_NAME,
        honesty_note=NON_MODEL_LABEL,
    )
    assert NON_MODEL_LABEL in record.header.notes


# --- trajectories -------------------------------------------------------------


def test_a_provider_failure_keeps_the_failing_step_in_the_trajectory(tmp_path: Path):
    class _Fails:
        def generate(self, messages, output_schema):
            raise ProviderError("SERVICE", "upstream said no")

    record = run_task(_task(tmp_path), provider=_Fails(), policy=FIXED_POLICY)
    assert record.stop_code is StopCode.PROVIDER_ERROR
    # Step 1 (retrieve) completed; step 2 (the edit) is the one that made and paid
    # for the failing call, and it keeps a row saying so.
    failing = record.trajectory[-1]
    assert failing.index == len(record.trajectory)
    assert "中断" in failing.detail
    assert failing.model_calls >= 1
    assert record.header.usage["model_calls"] >= 1


# --- wall-clock accounting ----------------------------------------------------


def test_wall_clock_expiry_in_an_admission_names_the_clock():
    import time

    budget = Budget(max_wall_seconds=0.05)
    time.sleep(0.06)
    with pytest.raises(BudgetExceeded) as caught:
        budget.require_test_run()
    assert caught.value.kind == "wall"
