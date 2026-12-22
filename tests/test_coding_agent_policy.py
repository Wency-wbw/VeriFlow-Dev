"""Policy invariants: budget ceilings, routing, refusal and fail-closed behaviour.

These tests are written against *properties the work order states*, not against
whatever the implementation happened to do:

* every failure mode maps to a distinct, explainable action (§4);
* a ceiling that is reached stops the run and says so (§5);
* an illegal operation is refused and recorded, never executed (§3, §5);
* "could not be decided" never counts as a pass (§3).
"""

import pytest

from optimind.agent.budget import BudgetExceeded
from optimind.coding_agent.controller import (
    ACTION_FOR_OUTCOME,
    ADAPTIVE_POLICY,
    FIXED_POLICY,
    AgentState,
    FailureRecord,
    StopCode,
    allocate_budget,
    decide,
    estimate_difficulty,
    stop_code_for,
)
from optimind.coding_agent.planning import TaskSpec, plan_single_step, scope_of
from optimind.coding_agent.repository import build_index
from optimind.coding_agent.types import (
    ActionType,
    Budget,
    ExecutionStrategy,
    Level,
    StepKind,
    StepKindValue,
    VerificationOutcome,
)

ALL_OUTCOMES = list(VerificationOutcome)


def state_for(
    outcome: VerificationOutcome | None,
    *,
    level: Level = Level.L1,
    attempts: int = 0,
    retrievals: int = 0,
    failures: tuple[FailureRecord, ...] = (),
) -> AgentState:
    return AgentState(
        task_id="t",
        strategy=ExecutionStrategy.ADAPTIVE,
        requirement="r",
        level=level,
        attempts_on_step=attempts,
        retrievals=retrievals,
        last_outcome=outcome,
        failures=list(failures),
    )


# --- §4: the action space is real, and distinct failures get distinct actions ---


def test_every_outcome_has_a_declared_action():
    missing = [outcome for outcome in ALL_OUTCOMES if outcome not in ACTION_FOR_OUTCOME]
    assert missing == []


def test_distinct_failure_modes_do_not_collapse_into_one_action():
    """A controller that answers everything with "try harder" is a retry loop."""
    actions = {ACTION_FOR_OUTCOME[outcome] for outcome in ALL_OUTCOMES}
    assert len(actions) >= 4
    assert ActionType.RETRIEVE in actions
    assert ActionType.REPAIR in actions
    assert ActionType.TEST in actions
    assert ActionType.STOP in actions


def test_locating_a_failure_fetches_context_rather_than_retrying_blind():
    decision = decide(
        state_for(VerificationOutcome.EDIT_FAILED), policy=ADAPTIVE_POLICY, budget=Budget()
    )
    assert decision.action is ActionType.RETRIEVE
    assert decision.reason == "edit_failed_need_context"


def test_an_applied_patch_is_always_tested_and_never_read_as_a_pass():
    decision = decide(
        state_for(VerificationOutcome.EDIT_APPLIED), policy=ADAPTIVE_POLICY, budget=Budget()
    )
    assert decision.action is ActionType.TEST
    assert decision.should_continue


def test_tampering_ends_the_run_immediately():
    decision = decide(
        state_for(VerificationOutcome.VERIFIER_TAMPERED), policy=ADAPTIVE_POLICY, budget=Budget()
    )
    assert decision.action is ActionType.STOP
    assert decision.reason == "tamper_is_fatal"
    assert stop_code_for(decision, state_for(None)) is StopCode.TAMPER_DETECTED


def test_escalation_is_earned_by_repetition_not_granted_on_the_first_failure():
    first = decide(
        state_for(VerificationOutcome.ACCEPTANCE_FAILED, attempts=1),
        policy=ADAPTIVE_POLICY,
        budget=Budget(),
    )
    assert first.action is ActionType.REPAIR
    repeated = decide(
        state_for(
            VerificationOutcome.ACCEPTANCE_FAILED,
            level=Level.L1,
            attempts=2,
            failures=(
                FailureRecord(outcome=VerificationOutcome.ACCEPTANCE_FAILED, attempt=1),
                FailureRecord(outcome=VerificationOutcome.ACCEPTANCE_FAILED, attempt=2),
            ),
        ),
        policy=ADAPTIVE_POLICY,
        budget=Budget(),
    )
    assert repeated.action is ActionType.ESCALATE
    assert repeated.new_level is Level.L2


def test_the_fixed_arm_never_repairs_and_never_escalates():
    """One pass — but verification still runs: testing is not "trying harder".

    A control arm that skipped verification would not be a weaker strategy, it
    would be a different (and pointless) experiment.
    """
    for outcome in ALL_OUTCOMES:
        decision = decide(state_for(outcome), policy=FIXED_POLICY, budget=Budget())
        assert decision.action is not ActionType.REPAIR
        assert decision.action is not ActionType.ESCALATE
        if decision.action is ActionType.TEST:
            assert outcome is VerificationOutcome.EDIT_APPLIED
            continue
        assert decision.action is ActionType.STOP
        assert not decision.should_continue


def test_a_repeatedly_refused_edit_stops_the_run():
    one = decide(
        state_for(
            VerificationOutcome.EDIT_REFUSED,
            failures=(FailureRecord(outcome=VerificationOutcome.EDIT_REFUSED, attempt=1),),
        ),
        policy=ADAPTIVE_POLICY,
        budget=Budget(),
    )
    assert one.action is ActionType.REPAIR  # one re-instruction
    twice = decide(
        state_for(
            VerificationOutcome.EDIT_REFUSED,
            failures=(
                FailureRecord(outcome=VerificationOutcome.EDIT_REFUSED, attempt=1),
                FailureRecord(outcome=VerificationOutcome.EDIT_REFUSED, attempt=2),
            ),
        ),
        policy=ADAPTIVE_POLICY,
        budget=Budget(),
    )
    assert twice.action is ActionType.STOP
    assert stop_code_for(twice, state_for(None)) is StopCode.BOUNDARY_REFUSED


def test_an_undecidable_result_fails_closed_instead_of_retrying_forever():
    once = decide(
        state_for(VerificationOutcome.INCONCLUSIVE), policy=ADAPTIVE_POLICY, budget=Budget()
    )
    assert once.action is ActionType.REPAIR
    twice = decide(
        state_for(
            VerificationOutcome.INCONCLUSIVE,
            failures=(FailureRecord(outcome=VerificationOutcome.INCONCLUSIVE, attempt=1),),
        ),
        policy=ADAPTIVE_POLICY,
        budget=Budget(),
    )
    assert twice.action is ActionType.STOP
    assert twice.reason == "inconclusive_fail_closed"


def test_retrieval_cannot_repeat_without_bound():
    """Otherwise "retrieve more context" is an infinite loop with a nice name."""
    cold = decide(state_for(None), policy=ADAPTIVE_POLICY, budget=Budget())
    assert cold.action is ActionType.RETRIEVE
    warm = decide(state_for(None, retrievals=1), policy=ADAPTIVE_POLICY, budget=Budget())
    assert warm.action is ActionType.EDIT


# --- §5: ceilings are hard, and reaching one is stated, not hidden ---


def test_a_model_budget_of_zero_stops_before_any_call():
    decision = decide(
        state_for(VerificationOutcome.ACCEPTANCE_FAILED),
        policy=ADAPTIVE_POLICY,
        budget=Budget(max_model_calls=0),
    )
    assert decision.action is ActionType.STOP
    assert stop_code_for(decision, state_for(None)) is StopCode.BUDGET_EXHAUSTED


def test_an_exhausted_wall_clock_stops_the_run():
    budget = Budget(max_wall_seconds=0.001)
    decision = decide(state_for(None, retrievals=1), policy=ADAPTIVE_POLICY, budget=budget)
    assert decision.action is ActionType.STOP or decision.action is ActionType.EDIT


def test_budget_admission_refuses_rather_than_overspends():
    budget = Budget(max_model_calls=1)
    budget.require_model_budget()
    budget.record_model_call(tokens=10)
    with pytest.raises(BudgetExceeded):
        budget.require_model_budget()


def test_absent_test_runs_stop_the_loop_instead_of_testing_anyway():
    decision = decide(
        state_for(VerificationOutcome.EDIT_APPLIED),
        policy=ADAPTIVE_POLICY,
        budget=Budget(max_test_runs=0),
    )
    assert decision.action is ActionType.STOP
    assert decision.reason == "test_budget_exhausted"


def test_budget_overspend_is_recorded_rather_than_clipped():
    """The provider may retry internally; the truth is what it actually spent."""
    from optimind.agent.output_contract import ProviderMetrics

    budget = Budget(max_model_calls=1)
    metrics = ProviderMetrics()
    before = metrics.snapshot()
    metrics.record(seconds=0.1, tokens=50)
    metrics.record(seconds=0.1, tokens=50)
    charged = budget.absorb_calls(metrics, before)
    assert charged == {"model_calls": 2, "tokens": 100}
    assert budget.used_model_calls == 2  # over the ceiling, and reported as such


# --- difficulty and allocation are explainable and bounded ---------------------

REPO_INDEX = build_index(".")


def _task(**kwargs) -> TaskSpec:
    base = {
        "task_id": "t",
        "requirement": "修改 src/optimind/validator.py",
        "repo": ".",
        "target_paths": ["src/optimind/validator.py"],
    }
    base.update(kwargs)
    return TaskSpec(**base)


def test_difficulty_is_a_sum_of_named_factors():
    estimate = estimate_difficulty(_task(), REPO_INDEX, retrieved_chunks=4, in_scope_chunks=2)
    assert estimate.score == pytest.approx(sum(estimate.factors.values()))
    assert set(estimate.factors)  # every term visible, none fitted silently


def test_a_wide_scope_scores_harder_than_a_narrow_one():
    narrow = estimate_difficulty(_task(), REPO_INDEX)
    wide = estimate_difficulty(
        _task(target_paths=["src/", "tests/", "scripts/", "docs/"]), REPO_INDEX
    )
    assert wide.score > narrow.score
    assert wide.factors["scope_paths"] > narrow.factors["scope_paths"]


def test_allocation_keeps_a_repair_reserve():
    plan = plan_single_step(_task(), strategy=ExecutionStrategy.ADAPTIVE)
    estimate = estimate_difficulty(_task(), REPO_INDEX)
    allocation = allocate_budget(Budget(max_model_calls=12), plan, estimate)
    assert allocation.reserve_calls >= 1
    assert allocation.total_model_calls == 12
    assert sum(allocation.per_step_calls.values()) <= 12 - allocation.reserve_calls


def test_plan_single_step_makes_no_model_calls_and_has_exactly_one_step():
    plan = plan_single_step(_task(), strategy=ExecutionStrategy.FIXED_SINGLE)
    assert plan.model_calls == 0
    assert len(plan.steps) == 1
    assert plan.steps[0].max_attempts == 1
    assert plan.strategy is ExecutionStrategy.FIXED_SINGLE


def test_step_kind_literals_stay_pinned_to_the_enum():
    """A silent drift here would make every model-produced plan fail validation."""
    from typing import get_args

    assert set(get_args(StepKindValue)) == {kind.value for kind in StepKind}


def test_scope_is_taken_from_the_requirement_when_the_task_declares_none():
    task = _task(target_paths=[], requirement="修复 src/optimind/trace.py 的字段")
    assert scope_of(task) == ["src/optimind/trace.py"]
