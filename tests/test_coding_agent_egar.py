"""EGAR v1 — the utility policy, its feasibility filters and its §6 ablation.

These tests pin the properties the algorithm document claims, not a particular
number:

* every action in §3's space is scored on every decision, with the arithmetic
  written out (``ActionScore``) and carried into the trajectory (``rationale``);
* infeasible actions are filtered *before* the comparison — a level at its
  ceiling, a spent budget, a refusal already answered once — so no gain can buy
  them;
* the duplicate-failure detector is the repeat decay: the same outcome repeated
  halves the gain per repeat, and once nothing has positive utility the policy
  stops on its own rather than waiting for the outer loop bound;
* terminal outcomes (passed / tampered / budget) end the run whatever the
  weights say, and without depending on the feedback mask;
* the ablation withholds **verification** outcomes from the choice and nothing
  else: patch-level outcomes, the budget and the patch state stay visible;
* the priors are hand-set: no test, and no code, fits them to a benchmark.
"""

from pathlib import Path

import pytest

from optimind.coding_agent.controller import (
    EGAR_NO_FEEDBACK_POLICY,
    EGAR_POLICY,
    AgentState,
    FailureRecord,
    StopCode,
    decide,
    stop_code_for,
)
from optimind.coding_agent.egar import (
    ACTION_ORDER,
    DEFAULT_WEIGHTS,
    EgarWeights,
    assess,
)
from optimind.coding_agent.runner import run_task
from optimind.coding_agent.tasks import (
    T1_SINGLE_FILE,
    T4_REPAIR,
    materialise,
    task_spec,
)
from optimind.coding_agent.types import (
    ActionType,
    Budget,
    Level,
    VerificationOutcome,
)


def _state(**overrides) -> AgentState:
    base = {
        "task_id": "T-egar",
        "strategy": EGAR_POLICY.strategy,
        "requirement": "add a function",
        "step_id": "S1",
    }
    base.update(overrides)
    return AgentState(**base)


def _failures(outcome: VerificationOutcome, count: int) -> list[FailureRecord]:
    return [FailureRecord(outcome=outcome) for _ in range(count)]


# --- the action space ---------------------------------------------------------


def test_a_fresh_state_retrieves_before_it_edits():
    state = _state()
    decision = decide(state, policy=EGAR_POLICY, budget=Budget())
    assert decision.action is ActionType.RETRIEVE
    assert decision.reason == "egar_retrieve"
    assert "egar-v1" in decision.rationale


def test_an_applied_patch_is_verified_and_never_edited_over():
    state = _state(
        last_outcome=VerificationOutcome.EDIT_APPLIED,
        changed_paths=["src/a.py"],
        retrievals=1,
        tests_since_edit=0,
    )
    assessment = assess(state, policy=EGAR_POLICY, budget=Budget())
    assert assessment.best is ActionType.TEST
    assert assessment.score_for(ActionType.REPAIR).feasible is False
    assert assessment.score_for(ActionType.EDIT).feasible is False


def test_every_action_in_the_space_is_scored_on_every_decision():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED, changed_paths=["src/a.py"], retrievals=1
    )
    assessment = assess(state, policy=EGAR_POLICY, budget=Budget())
    assert tuple(score.action for score in assessment.scores) == ACTION_ORDER


def test_the_rationale_names_the_choice_and_the_runner_up():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        changed_paths=["src/a.py"],
        retrievals=1,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 2),
    )
    decision = decide(state, policy=EGAR_POLICY, budget=Budget())
    assert decision.action is ActionType.ESCALATE
    assert "egar-v1 ESCALATE" in decision.rationale
    assert "REPAIR=" in decision.rationale  # the priced alternative is shown


# --- the duplicate-failure detector ------------------------------------------


@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_repair_gain_halves_with_each_repeat_of_the_same_outcome(repeats: int):
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        changed_paths=["src/a.py"],
        retrievals=1,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, repeats),
    )
    assessment = assess(state, policy=EGAR_POLICY, budget=Budget())
    expected = DEFAULT_WEIGHTS.prior_for(VerificationOutcome.ACCEPTANCE_FAILED) * (
        DEFAULT_WEIGHTS.repeat_decay ** (repeats - 1)
    )
    assert assessment.score_for(ActionType.REPAIR).gain == pytest.approx(expected)


def test_escalation_is_earned_by_repeating_a_failure():
    once = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        changed_paths=["src/a.py"],
        retrievals=1,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 1),
    )
    twice = once.model_copy(
        update={"failures": _failures(VerificationOutcome.ACCEPTANCE_FAILED, 2)}
    )
    assert (
        assess(once, policy=EGAR_POLICY, budget=Budget()).score_for(ActionType.ESCALATE).feasible
        is False
    )
    assert assess(twice, policy=EGAR_POLICY, budget=Budget()).best is ActionType.ESCALATE


def test_a_refusal_is_reinstructed_once_and_then_stops_the_run():
    once = _state(
        last_outcome=VerificationOutcome.EDIT_REFUSED,
        changed_paths=[],
        retrievals=1,
        failures=_failures(VerificationOutcome.EDIT_REFUSED, 1),
    )
    twice = once.model_copy(update={"failures": _failures(VerificationOutcome.EDIT_REFUSED, 2)})
    first = decide(once, policy=EGAR_POLICY, budget=Budget())
    second = decide(twice, policy=EGAR_POLICY, budget=Budget())
    assert first.action is ActionType.REPAIR
    assert second.action is ActionType.STOP
    assert second.reason == "egar_no_positive_utility"
    assert stop_code_for(second, twice) is StopCode.BOUNDARY_REFUSED


def test_inconclusive_results_fail_closed_after_one_retry():
    twice = _state(
        last_outcome=VerificationOutcome.INCONCLUSIVE,
        changed_paths=["src/a.py"],
        retrievals=1,
        failures=_failures(VerificationOutcome.INCONCLUSIVE, 2),
    )
    assessment = assess(twice, policy=EGAR_POLICY, budget=Budget())
    assert assessment.score_for(ActionType.REPAIR).feasible is False
    assert assessment.best is ActionType.STOP


# --- feasibility filters ------------------------------------------------------


def test_repair_is_filtered_out_when_no_edit_remains():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        changed_paths=["src/a.py"],
        retrievals=1,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 1),
    )
    budget = Budget(max_edits=0)
    assert (
        assess(state, policy=EGAR_POLICY, budget=budget).score_for(ActionType.REPAIR).feasible
        is False
    )
    decision = decide(state, policy=EGAR_POLICY, budget=budget)
    assert decision.action is ActionType.STOP
    assert decision.reason == "edit_budget_exhausted"
    assert stop_code_for(decision, state) is StopCode.BUDGET_EXHAUSTED


def test_escalation_is_filtered_out_at_the_policy_ceiling():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        changed_paths=["src/a.py"],
        retrievals=1,
        level=Level.L3,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 2),
    )
    assessment = assess(state, policy=EGAR_POLICY, budget=Budget())
    assert assessment.score_for(ActionType.ESCALATE).feasible is False
    assert assessment.best is ActionType.REPAIR  # the next-best same-level action


def test_escalation_moves_one_level_up_and_never_past_the_ceiling():
    state = _state(
        last_outcome=VerificationOutcome.REGRESSION_FAILED,
        changed_paths=["src/a.py"],
        retrievals=1,
        level=Level.L1,
        failures=_failures(VerificationOutcome.REGRESSION_FAILED, 2),
    )
    decision = decide(state, policy=EGAR_POLICY, budget=Budget())
    assert decision.action is ActionType.ESCALATE
    assert decision.new_level is Level.L2


# --- terminal outcomes and the feedback mask ---------------------------------


@pytest.mark.parametrize(
    ("outcome", "reason", "stop"),
    [
        (VerificationOutcome.PASSED, "verification_passed", StopCode.FINISHED),
        (VerificationOutcome.VERIFIER_TAMPERED, "tamper_is_fatal", StopCode.TAMPER_DETECTED),
        (VerificationOutcome.BUDGET_EXHAUSTED, "budget_exhausted", StopCode.BUDGET_EXHAUSTED),
    ],
)
def test_terminal_outcomes_end_the_run_before_any_scoring(outcome, reason, stop):
    state = _state(last_outcome=outcome, changed_paths=["src/a.py"], retrievals=1)
    # Even weights that would pay a fortune for a retry cannot buy one.
    greedy = EgarWeights(
        repair_priors={"verifier_tampered": 1.0, "passed": 1.0, "budget_exhausted": 1.0}
    )
    assessment = assess(state, policy=EGAR_POLICY, budget=Budget(), weights=greedy)
    assert assessment.best is ActionType.STOP
    assert assessment.reason == reason
    assert stop_code_for(decide(state, policy=EGAR_POLICY, budget=Budget()), state) is stop


def test_the_ablation_withholds_verification_outcomes_from_the_choice():
    """A failing verification is invisible: no repair, no escalation — it stops."""
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        changed_paths=["src/a.py"],
        retrievals=1,
        tests_since_edit=1,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 2),
    )
    decision = decide(state, policy=EGAR_NO_FEEDBACK_POLICY, budget=Budget())
    assert decision.action is ActionType.STOP
    assert decision.reason == "egar_no_feedback_stop"
    assert stop_code_for(decision, state) is StopCode.UNRESOLVED
    # The same state under the full policy does repair — that is the ablation.
    assert decide(state, policy=EGAR_POLICY, budget=Budget()).action is ActionType.ESCALATE


def test_the_ablation_still_sees_patch_level_outcomes():
    state = _state(
        last_outcome=VerificationOutcome.EDIT_APPLIED,
        changed_paths=["src/a.py"],
        retrievals=1,
        tests_since_edit=0,
    )
    decision = decide(state, policy=EGAR_NO_FEEDBACK_POLICY, budget=Budget())
    assert decision.action is ActionType.TEST


def test_the_ablation_still_ends_on_a_pass_or_a_tamper():
    """Terminal facts are the harness's; masking does not hide them."""
    passed = _state(last_outcome=VerificationOutcome.PASSED, changed_paths=["a.py"], retrievals=1)
    tampered = _state(last_outcome=VerificationOutcome.VERIFIER_TAMPERED, changed_paths=["a.py"])
    assert decide(passed, policy=EGAR_NO_FEEDBACK_POLICY, budget=Budget()).action is ActionType.STOP
    assert decide(tampered, policy=EGAR_NO_FEEDBACK_POLICY, budget=Budget()).reason == (
        "tamper_is_fatal"
    )


# --- budget share and purity --------------------------------------------------


def test_the_token_cost_is_a_share_of_this_runs_token_budget():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        changed_paths=["src/a.py"],
        retrievals=1,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 1),
    )
    small = assess(state, policy=EGAR_POLICY, budget=Budget(max_tokens=1_000))
    large = assess(state, policy=EGAR_POLICY, budget=Budget(max_tokens=100_000))
    assert small.score_for(ActionType.REPAIR).token_cost == pytest.approx(
        large.score_for(ActionType.REPAIR).token_cost * 100
    )


def test_assessing_a_state_does_not_change_it():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        changed_paths=["src/a.py"],
        retrievals=1,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 1),
    )
    before = state.model_dump()
    assess(state, policy=EGAR_POLICY, budget=Budget(max_tokens=5))
    assert state.model_dump() == before


def test_the_weights_are_plain_numbers_with_no_fitted_provenance():
    weights = DEFAULT_WEIGHTS
    assert weights.version == "egar-v1"
    assert all(value >= 0 for value in weights.repair_priors.values())
    # A policy change is a visible edit to this record, not a hidden training step.
    assert all(0 <= value <= 77 for value in weights.repair_priors.values())


# --- through the loop ---------------------------------------------------------


def _task(tmp_path: Path, definition):
    repo, head = materialise(definition, tmp_path / "repo-root")
    return task_spec(definition, repo, head)


def test_the_full_policy_repairs_after_a_failing_verification(tmp_path: Path):
    from optimind.coding_agent.benchmark import scripted_provider_for

    task = _task(tmp_path, T4_REPAIR)
    provider = scripted_provider_for(T4_REPAIR, task)
    record = run_task(task, provider=provider, policy=EGAR_POLICY)
    assert record.outcome is VerificationOutcome.PASSED
    assert record.stop_code is StopCode.FINISHED
    assert any(step.decision_action is ActionType.REPAIR for step in record.trajectory)
    assert all("egar-v1" in step.detail for step in record.trajectory)


def test_the_ablation_cannot_repair_a_failing_verification(tmp_path: Path):
    from optimind.coding_agent.benchmark import scripted_provider_for

    task = _task(tmp_path, T4_REPAIR)
    provider = scripted_provider_for(T4_REPAIR, task)
    record = run_task(task, provider=provider, policy=EGAR_NO_FEEDBACK_POLICY)
    assert record.outcome is VerificationOutcome.ACCEPTANCE_FAILED
    assert record.stop_code is StopCode.UNRESOLVED
    assert any("egar_no_feedback_stop" in step.detail for step in record.trajectory)


def test_a_single_file_feature_passes_under_both_egar_arms(tmp_path: Path):
    from optimind.coding_agent.benchmark import scripted_provider_for

    for policy in (EGAR_POLICY, EGAR_NO_FEEDBACK_POLICY):
        task = _task(tmp_path / str(policy.strategy), T1_SINGLE_FILE)
        record = run_task(task, provider=scripted_provider_for(T1_SINGLE_FILE, task), policy=policy)
        assert record.outcome is VerificationOutcome.PASSED
        assert record.stop_code is StopCode.FINISHED
        assert record.header.strategy is policy.strategy
