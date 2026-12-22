"""§2 — the in-loop re-plan, the candidate scoreboard, and the dynamic cost weight.

Three claims the EGAR policy now makes, each asserted here on behaviour rather
than on prose:

* **PLAN is reachable and has an executor.** It is chosen only on evidence — a
  repairable verification outcome repeated, the step's attempt budget spent — and
  the runner really adopts the revised plan (new step ``R1-S1``, the failure
  evidence in the planner prompt), at most ``policy.max_replans`` times. A
  re-plan the model could not express leaves the previous plan in place and is
  counted as an attempt, not as a re-plan.
* **Every choice carries its arithmetic.** ``Decision.candidates`` is the full
  scoreboard (feasible *and* filtered-out actions, with gain, estimated cost
  share, utility and basis), and the trajectory row carries the real cost that
  decision incurred.
* **The dynamic weight is a peer arm, not a different algorithm.**
  ``λ_t = λ_0 · (1 + α · consumed / (initial + ε))``; with α = 0 (the recorded
  v1 arm) it is exactly 1.0, and with α > 0 it scales the cost terms only.
"""

import json
import sys
from pathlib import Path

import pytest

from optimind.agent.provider import ProviderResponse
from optimind.coding_agent.benchmark import _plan_text, run_benchmark
from optimind.coding_agent.controller import (
    ADAPTIVE_POLICY,
    EGAR_DYNAMIC_POLICY,
    EGAR_NO_FEEDBACK_POLICY,
    EGAR_POLICY,
    FIXED_POLICY,
    AgentState,
    FailureRecord,
    StopCode,
    decide,
)
from optimind.coding_agent.egar import (
    ACTION_ORDER,
    DEFAULT_WEIGHTS,
    EgarWeights,
    assess,
)
from optimind.coding_agent.runner import run_task
from optimind.coding_agent.tasks import (
    PYTEST_INI,
    T4_REPAIR,
    TaskDefinition,
    materialise,
    task_spec,
)
from optimind.coding_agent.types import (
    ActionType,
    Budget,
    Level,
    VerificationOutcome,
)

# --- fixtures -----------------------------------------------------------------

# Applies every time: the anchor text survives the replacement, so a second
# application finds it again. Never makes the acceptance pass: the `stdev`
# function the task asks for is still absent. This is the "repairs are
# exhausted" state, produced by the loop rather than asserted by hand.
NEVER_PASSING_PATCH = json.dumps(
    {
        "summary": "add a marker comment; the requested function is still missing",
        "edits": [
            {
                "path": "src/rollup/agg.py",
                "find": '"""Aggregate statistics."""',
                "replace": (
                    '"""Aggregate statistics."""\n\n# attempt marker (no behavioural change)'
                ),
                "reason": "note the file's purpose",
            }
        ],
    },
    ensure_ascii=False,
)

GENEROUS = dict(
    max_model_calls=40,
    max_tokens=2_000_000,
    max_wall_seconds=600.0,
    max_test_runs=20,
    max_edits=20,
)


class QueueProvider:
    """A scripted stand-in with an endless patch queue and recorded prompts."""

    def __init__(self, plan_text: str, patch_text: str) -> None:
        self.plan_text = plan_text
        self.patch_text = patch_text
        self.requests: list[str] = []
        self.plan_calls = 0

    def generate(self, messages, output_schema):
        self.requests.append(
            "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        )
        properties = (output_schema or {}).get("properties", {})
        if "steps" in properties:
            self.plan_calls += 1
            text = self.plan_text
        else:
            text = self.patch_text
        return ProviderResponse(
            text=text,
            provider="probe",
            model="probe",
            usage={"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
        )


@pytest.fixture
def t4_task(tmp_path: Path):
    repo, head = materialise(T4_REPAIR, tmp_path / "repo")
    return task_spec(T4_REPAIR, repo, head)


def _state(**overrides) -> AgentState:
    base = {
        "task_id": "T-replan",
        "strategy": EGAR_POLICY.strategy,
        "requirement": "implement stdev",
        "step_id": "S1",
        "changed_paths": ["src/a.py"],
        "retrievals": 1,
        "level": Level.L3,
    }
    base.update(overrides)
    return AgentState(**base)


def _failures(outcome: VerificationOutcome, count: int) -> list[FailureRecord]:
    return [FailureRecord(outcome=outcome, step_id="S1", attempt=i + 1) for i in range(count)]


# --- the gate: when is PLAN feasible? -----------------------------------------


def test_plan_is_infeasible_while_the_step_still_has_attempts_left():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        attempts_on_step=2,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 3),
    )
    score = assess(state, policy=EGAR_POLICY, budget=Budget()).score_for(ActionType.PLAN)
    assert score.feasible is False
    assert score.basis == "attempt_budget_not_exhausted"


def test_plan_is_infeasible_when_the_failure_has_not_repeated():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        attempts_on_step=3,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 1),
    )
    score = assess(state, policy=EGAR_POLICY, budget=Budget()).score_for(ActionType.PLAN)
    assert score.feasible is False
    assert score.basis == "failure_not_repeated"


def test_plan_is_infeasible_for_an_outcome_that_does_not_implicate_the_plan():
    """An edit that failed to locate its text is not evidence about the plan."""
    state = _state(
        last_outcome=VerificationOutcome.EDIT_FAILED,
        attempts_on_step=3,
        failures=_failures(VerificationOutcome.EDIT_FAILED, 3),
    )
    score = assess(state, policy=EGAR_POLICY, budget=Budget()).score_for(ActionType.PLAN)
    assert score.feasible is False
    assert score.basis == "no_replannable_outcome"


def test_plan_is_chosen_when_repairs_are_exhausted_and_the_failure_repeats():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        attempts_on_step=3,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 3),
    )
    assessment = assess(state, policy=EGAR_POLICY, budget=Budget())
    assert assessment.best is ActionType.PLAN
    assert assessment.reason == "egar_plan"
    score = assessment.score_for(ActionType.PLAN)
    assert score.feasible is True
    # The re-plan gain decays past the repeat threshold like every other gain.
    assert score.gain == pytest.approx(DEFAULT_WEIGHTS.replan_prior * DEFAULT_WEIGHTS.repeat_decay)
    assert score.basis == "acceptance_failed repeats=3 attempts_exhausted"
    # REPAIR is filtered out by the attempt ceiling, not merely outscored.
    assert assessment.score_for(ActionType.REPAIR).feasible is False
    assert assessment.score_for(ActionType.REPAIR).basis == "attempt_limit"


def test_plan_is_forbidden_by_a_policy_without_the_executor():
    """Fixed and outcome-routed policies carry ``max_replans=0``: PLAN is not theirs."""
    for policy in (FIXED_POLICY, ADAPTIVE_POLICY):
        assert policy.max_replans == 0
        state = _state(
            last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
            attempts_on_step=3,
            failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 3),
        )
        state = state.model_copy(update={"strategy": policy.strategy})
        score = assess(state, policy=policy, budget=Budget()).score_for(ActionType.PLAN)
        assert score.feasible is False
        assert score.basis == "policy_forbids_replan"


def test_plan_is_spent_after_the_configured_number_of_replans():
    exhausted = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        attempts_on_step=3,
        replans=1,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 3),
    )
    score = assess(exhausted, policy=EGAR_POLICY, budget=Budget()).score_for(ActionType.PLAN)
    assert score.feasible is False
    assert score.basis == "replan_budget_exhausted"
    # One attempt per step, adopted or not.
    used_on_step = exhausted.model_copy(update={"replans": 0, "replans_on_step": 1})
    score = assess(used_on_step, policy=EGAR_POLICY, budget=Budget()).score_for(ActionType.PLAN)
    assert score.feasible is False
    assert score.basis == "replan_already_used_on_step"


def test_plan_is_invisible_to_the_feedback_free_ablation():
    """Without verification outcomes the evidence gate cannot open."""
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        attempts_on_step=3,
        tests_since_edit=1,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 3),
    )
    assessment = assess(state, policy=EGAR_NO_FEEDBACK_POLICY, budget=Budget())
    assert assessment.score_for(ActionType.PLAN).feasible is False
    assert assessment.best is ActionType.STOP


# --- every decision carries the full scoreboard --------------------------------


def test_the_decision_records_every_candidate_with_its_utility_and_basis():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        attempts_on_step=3,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 3),
    )
    decision = decide(state, policy=EGAR_POLICY, budget=Budget())
    assert [c["action"] for c in decision.candidates] == [a.value for a in ACTION_ORDER]
    for candidate in decision.candidates:
        assert set(candidate) == {
            "action",
            "feasible",
            "gain",
            "token_cost",
            "time_cost",
            "utility",
            "basis",
        }
        assert candidate["basis"]
    chosen = next(c for c in decision.candidates if c["action"] == decision.action.value)
    assert chosen["feasible"] is True and chosen["utility"] > 0
    # Filtered-out actions are recorded too, with the reason they were filtered.
    infeasible = [c for c in decision.candidates if not c["feasible"]]
    assert {c["action"] for c in infeasible} >= {"REPAIR", "ESCALATE", "EDIT", "TEST"}


# --- through the loop: PLAN is executed, not just scored ----------------------


def test_the_loop_adopts_one_revised_plan_when_repairs_are_exhausted(t4_task):
    provider = QueueProvider(
        _plan_text(T4_REPAIR, t4_task),
        NEVER_PASSING_PATCH,
    )
    record = run_task(
        t4_task, provider=provider, policy=EGAR_POLICY, budget=Budget(**GENEROUS)
    )
    plan_steps = [step for step in record.trajectory if step.decision_action is ActionType.PLAN]
    assert len(plan_steps) == 1
    adopted = plan_steps[0]
    assert adopted.replanned is True
    assert adopted.step_id == "R1-S1"
    assert adopted.decision_reason == "egar_plan"
    # The next actions run on the re-planned step, with its attempt budget reset.
    after = record.trajectory[adopted.index :]
    assert after and all(step.step_id == "R1-S1" for step in after)
    # Bounded: one adopted re-plan, the run still terminates, nothing claims success.
    assert record.summary_row()["replans"] == 1
    assert record.summary_row()["replan_attempts"] == 1
    assert record.final_state["replans"] == 1
    assert record.outcome is VerificationOutcome.ACCEPTANCE_FAILED
    assert record.stop_code is StopCode.UNRESOLVED
    assert [s["step_id"] for s in record.plan["steps"]] == ["R1-S1"]
    # Every EGAR row carries its scoreboard; the real cost stays on the row.
    for step in record.trajectory:
        assert len(step.candidates) == len(ACTION_ORDER)
        assert step.decision_reason.startswith("egar_")
    # The real cost of the re-plan is its own model call, on its own row.
    assert adopted.model_calls == 1
    spent_in_loop = sum(step.model_calls for step in record.trajectory)
    assert spent_in_loop <= record.summary_row()["model_calls"]


def test_the_replan_prompt_carries_the_failure_evidence_and_the_failed_step(t4_task):
    provider = QueueProvider(_plan_text(T4_REPAIR, t4_task), NEVER_PASSING_PATCH)
    run_task(t4_task, provider=provider, policy=EGAR_POLICY, budget=Budget(**GENEROUS))
    replans = [text for text in provider.requests if "上一版计划（已执行并失败" in text]
    assert len(replans) == 1
    prompt = replans[0]
    assert "上一版计划的验证反馈" in prompt
    assert "acceptance_failed" in prompt
    assert "同一结果已重复 3 次" in prompt
    # The failed step is quoted so the new plan is asked to differ from it.
    assert "- S1 [implement]" in prompt
    assert provider.plan_calls == 2  # the initial plan plus the one re-plan


def test_a_replan_the_model_cannot_express_is_not_adopted(t4_task):
    """The previous plan stays; the attempt is recorded; the run does not loop."""

    class InvalidReplanProvider(QueueProvider):
        def generate(self, messages, output_schema):
            if "steps" in (output_schema or {}).get("properties", {}) and self.plan_calls >= 1:
                self.plan_calls += 1
                self.requests.append("invalid")
                return ProviderResponse(
                    text="not a plan at all",
                    provider="probe",
                    model="probe",
                    usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                )
            return super().generate(messages, output_schema)

    provider = InvalidReplanProvider(_plan_text(T4_REPAIR, t4_task), NEVER_PASSING_PATCH)
    record = run_task(t4_task, provider=provider, policy=EGAR_POLICY, budget=Budget(**GENEROUS))
    plan_steps = [step for step in record.trajectory if step.decision_action is ActionType.PLAN]
    assert len(plan_steps) == 1
    assert plan_steps[0].replanned is False
    assert plan_steps[0].step_id == "S1"  # the previous step is still the current one
    assert "重规划未通过校验" in plan_steps[0].detail
    row = record.summary_row()
    assert row["replans"] == 0 and row["replan_attempts"] == 1
    assert record.final_state["replans"] == 0
    assert record.stop_code is StopCode.UNRESOLVED


def test_the_replan_evidence_cannot_leak_a_redacted_acceptance_criterion(tmp_path: Path):
    """The planner sees that the hidden criterion failed, never what it asserts."""
    secret = "SECRET-AUTHOR-ASSERTION-MUST-NOT-LEAK"
    definition = TaskDefinition(
        task_id="T-replan-redacted",
        kind="single_file_feature",
        title="redacted acceptance fixture",
        requirement="在 src/demo/calc.py 中新增 untranslated(value) 函数",
        files={
            "src/demo/__init__.py": "",
            "src/demo/calc.py": '"""Calc."""\n\n\ndef total(values):\n    return sum(values)\n',
            "tests/test_calc.py": (
                "from demo.calc import total\n\n\n"
                "def test_total():\n    assert total([1, 2]) == 3\n"
            ),
            "pytest.ini": PYTEST_INI,
        },
        target_paths=["src/demo/calc.py"],
        redact_acceptance_detail=True,
        acceptance=[
            (
                "A1",
                "import sys\n"
                f"sys.stderr.write({secret!r})\n"
                "raise SystemExit(1)\n",
            )
        ],
    )
    repo, head = materialise(definition, tmp_path / "redacted-repo")
    task = task_spec(definition, repo, head)
    patch = json.dumps(
        {
            "summary": "no behavioural change",
            "edits": [
                {
                    "path": "src/demo/calc.py",
                    "find": '"""Calc."""',
                    "replace": '"""Calc."""\n\n# marker',
                    "reason": "marker",
                }
            ],
        },
        ensure_ascii=False,
    )
    provider = QueueProvider(_plan_text(definition, task), patch)
    record = run_task(task, provider=provider, policy=EGAR_POLICY, budget=Budget(**GENEROUS))
    assert any(step.replanned for step in record.trajectory)
    replan_prompts = [t for t in provider.requests if "上一版计划的验证反馈" in t]
    assert len(replan_prompts) == 1
    prompt = replan_prompts[0]
    assert "disclosure=redacted" in prompt
    assert secret not in prompt
    assert sys.executable not in prompt  # not even the interpreter that ran it
    # The redaction is the task's, not the policy's: the same loop under a
    # verbatim task does quote the criterion (covered by the T4 test above).


# --- the dynamic cost weight ---------------------------------------------------


def test_the_default_weight_is_constant_and_the_dynamic_one_scales_with_consumption():
    fresh = Budget()
    assert DEFAULT_WEIGHTS.cost_weight_alpha == 0.0
    assert DEFAULT_WEIGHTS.cost_scale(fresh) == 1.0
    dynamic = EgarWeights(cost_weight_alpha=1.0)
    # Consumed share = max(calls, tokens, wall) of this run's own budget.
    assert dynamic.cost_scale(fresh) == pytest.approx(1.0, abs=1e-3)
    half_calls = Budget(max_model_calls=4, used_model_calls=2, max_wall_seconds=300.0)
    assert dynamic.cost_scale(half_calls) == pytest.approx(1.5, abs=1e-6)
    alpha_two = EgarWeights(cost_weight_alpha=2.0)
    assert alpha_two.cost_scale(half_calls) == pytest.approx(2.0, abs=1e-6)


def test_the_dynamic_weight_scales_cost_only_and_leaves_the_gains_alone():
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 1),
    )
    budget = Budget(max_model_calls=4, used_model_calls=2, max_wall_seconds=300.0)
    static = assess(state, policy=EGAR_POLICY, budget=budget)
    dynamic = assess(
        state,
        policy=EGAR_DYNAMIC_POLICY,
        budget=budget,
        weights=EgarWeights(cost_weight_alpha=1.0),
    )
    assert static.cost_weight_scale == 1.0
    assert dynamic.cost_weight_scale == pytest.approx(1.5, abs=1e-6)
    s_repair, d_repair = (
        static.score_for(ActionType.REPAIR),
        dynamic.score_for(ActionType.REPAIR),
    )
    assert d_repair.gain == pytest.approx(s_repair.gain)
    assert d_repair.token_cost == pytest.approx(s_repair.token_cost * 1.5)
    assert d_repair.time_cost == pytest.approx(s_repair.time_cost * 1.5)
    assert d_repair.utility < s_repair.utility  # same gain, higher price


def test_the_dynamic_arm_is_a_peer_policy_that_states_its_multiplier():
    assert EGAR_DYNAMIC_POLICY.strategy.value == "adaptive_egar_dynamic"
    assert EGAR_DYNAMIC_POLICY.cost_weight_alpha == 1.0
    for field in (
        "max_attempts_per_step",
        "allow_repair",
        "allow_escalation",
        "max_level",
        "retrieve_on_locate_failure",
        "max_replans",
        "uses_verification_feedback",
    ):
        assert getattr(EGAR_DYNAMIC_POLICY, field) == getattr(EGAR_POLICY, field), field
    state = _state(
        last_outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        failures=_failures(VerificationOutcome.ACCEPTANCE_FAILED, 1),
    )
    budget = Budget(max_model_calls=4, used_model_calls=2, max_wall_seconds=300.0)
    static = decide(state, policy=EGAR_POLICY, budget=budget)
    dynamic = decide(state, policy=EGAR_DYNAMIC_POLICY, budget=budget)
    assert dynamic.action is static.action  # the ordering among call actions is unchanged
    assert "λx=" not in static.rationale
    assert "λx=1.500" in dynamic.rationale
    assert len(dynamic.candidates) == len(ACTION_ORDER)


# --- the arm is wired into the benchmark, and recorded --------------------------


def test_all_egar_arms_are_distinct_and_only_they_permit_a_replan():
    from optimind.coding_agent.benchmark import ARMS

    policies = list(ARMS.values())
    assert len({policy.strategy for policy in policies}) == len(policies) == 5
    assert {policy.max_replans for policy in policies} == {0, 1}
    assert {name for name, policy in ARMS.items() if policy.max_replans} == {
        "egar",
        "no_feedback",
        "egar_dynamic",
    }


def test_the_benchmark_records_the_dynamic_arm_beside_the_constant_weight_one(tmp_path: Path):
    summary = run_benchmark(
        out_dir=tmp_path / "evidence",
        materialise_root=tmp_path / "repos",
        task_ids=["T1-single-file-feature"],
        strategies=[EGAR_POLICY, EGAR_DYNAMIC_POLICY],
    )
    assert summary["expectation_mismatches"] == []
    assert summary["aggregate"]["runs"] == 2
    assert set(summary["by_strategy"]) == {"adaptive_egar", "adaptive_egar_dynamic"}
    for record in summary["by_strategy"].values():
        assert record["end_to_end_pass_rate"] == 1.0
        assert record["replans"] == 0 and record["replan_attempts"] == 0
    assert "--strategies egar,egar_dynamic" in summary["commands"]["reproduce_dry_run"]
    written = json.loads(
        (tmp_path / "evidence" / "runs" / "run-T1-single-file-feature-adaptive_egar_dynamic.json")
        .read_text(encoding="utf-8")
    )
    assert written["header"]["strategy"] == "adaptive_egar_dynamic"
    assert all(step["candidates"] for step in written["trajectory"])
