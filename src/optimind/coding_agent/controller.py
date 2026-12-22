"""Adaptive decision policy: what to do next, and why.

Adapted from ReasonFlow's controller mechanisms (audited read-only; see
``docs/competition/infini2026/REASONFLOW_REUSE.md`` for the mapping) and
reimplemented here so the submission stays self-contained:

* **A unified state object.** ``AgentState`` carries the task and repository
  context, the current candidate patch, the verification evidence, the failure
  history and the remaining budget *together*, because a policy that sees only
  half of that cannot make a defensible choice. It is an input to a decision
  function, and it is serialisable, so a trajectory is inspectable afterwards.
* **Outcome → action routing, one distinct action per failure mode.** The
  ReasonFlow lesson that matters is negative: a controller that answers every
  failure with "more effort" is not adaptive, it is a retry loop wearing a
  strategy's clothes. Here ``REGRESSION_FAILED`` and ``ACCEPTANCE_FAILED`` mean
  repair the patch, ``NOT_FOUND``/``AMBIGUOUS`` mean the model could not *locate*
  the text and the fix is more context (``RETRIEVE``), ``VERIFIER_TAMPERED`` is
  fatal on the spot, and ``INCONCLUSIVE`` is fail-closed rather than a retry
  forever.
* **A transparent difficulty estimate.** Weighted, explainable factors — no
  fitted constant, no score that cannot be traced back to its inputs. It sets the
  starting reasoning level and how the run's budget is divided between steps.
* **Fixed and adaptive policies as peers.** ``FIXED_POLICY`` is one pass with no
  repair and no escalation. Both are first-class, so the comparison in
  ``INITIAL_BENCHMARK_REPORT.md`` is between two real strategies rather than
  between a strategy and a straw man.
"""

from enum import StrEnum
from typing import Any

from pydantic import Field

from optimind.coding_agent.egar import DEFAULT_WEIGHTS, EgarWeights, assess, next_level
from optimind.coding_agent.planning import Plan, TaskSpec, scope_of
from optimind.coding_agent.repository import RepoIndex
from optimind.coding_agent.types import (
    LEVEL_ORDER,
    ActionType,
    AgentModel,
    Budget,
    Decision,
    ExecutionStrategy,
    Level,
    VerificationOutcome,
)

# Escalation ladder, ordered once so "one level up" has exactly one meaning.
LEVELS: list[Level] = sorted(LEVEL_ORDER, key=lambda level: LEVEL_ORDER[level])


class FailureRecord(AgentModel):
    """One failure, as it happened — the raw material of the failure history."""

    outcome: VerificationOutcome
    step_id: str | None = None
    attempt: int = Field(default=0, ge=0)
    level: Level = Level.L1
    detail: str = ""


class AgentState(AgentModel):
    """Everything a decision may depend on, in one serialisable object (§4)."""

    task_id: str
    strategy: ExecutionStrategy
    requirement: str
    repo_summary: str = ""
    scope_paths: list[str] = Field(default_factory=list)
    step_id: str | None = None
    step_kind: str = ""
    level: Level = Level.L1
    attempts_on_step: int = Field(default=0, ge=0)
    # Retrieval is *counted*, because "retrieve more" must be a finite step in the
    # loop: a policy that retrieves whenever the outcome is unhelpful retrieves
    # forever, which is how a closed loop becomes an infinite one.
    retrievals: int = Field(default=0, ge=0)
    # Re-plans, counted for the same reason: one is adopted per exhausted step at
    # most, and the run is capped by ``policy.max_replans``. ``replans`` counts
    # *adopted* re-plans (what the record reports); ``replans_on_step`` counts
    # *attempts* on the current step, including one whose model output failed
    # validation, so a failed re-plan cannot be retried in a loop.
    replans: int = Field(default=0, ge=0)
    replans_on_step: int = Field(default=0, ge=0)
    patch_summary: str = ""
    changed_paths: list[str] = Field(default_factory=list)
    last_outcome: VerificationOutcome | None = None
    failures: list[FailureRecord] = Field(default_factory=list)
    context_chars_used: int = Field(default=0, ge=0)
    context_chunks: int = Field(default=0, ge=0)
    # --- EGAR's state (§3): the three inputs the routing policies never needed.
    # ``difficulty_score`` is the traceable estimate above, frozen at planning
    # time; ``retrieval_coverage`` is in-scope chunks per declared scope path
    # (capped at 1), so "more retrieval" can be priced against how little of the
    # scope has already been seen; ``tests_since_edit`` lets the feedback-free
    # ablation know that verification *happened* without knowing what it said.
    difficulty_score: float = Field(default=0.0, ge=0)
    retrieval_coverage: float = Field(default=0.0, ge=0, le=1)
    tests_since_edit: int = Field(default=0, ge=0)
    budget: dict[str, Any] = Field(default_factory=dict)

    def failure_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for record in self.failures:
            key = str(record.outcome)
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))

    def repeated(self, outcome: VerificationOutcome) -> int:
        return sum(1 for record in self.failures if record.outcome is outcome)


class StopCode(StrEnum):
    """Why the loop ended. A stop is an outcome, never a silent break."""

    FINISHED = "finished"
    UNRESOLVED = "unresolved"
    TAMPER_DETECTED = "tamper_detected"
    SCOPE_EXHAUSTED = "scope_exhausted"
    BUDGET_EXHAUSTED = "budget_exhausted"
    WALL_CLOCK_EXHAUSTED = "wall_clock_exhausted"
    POLICY_LIMIT = "policy_limit"
    BOUNDARY_REFUSED = "boundary_refused"  # illegal operation, refused twice
    PROVIDER_ERROR = "provider_error"  # the model service failed, not the harness


# One action per failure mode, stated in one place so it can be reviewed.
# ReasonFlow's route_verification_feedback makes the same point: distinct failures
# deserve distinct responses, and "escalate everything" is not a policy.
ACTION_FOR_OUTCOME: dict[VerificationOutcome, ActionType] = {
    VerificationOutcome.PASSED: ActionType.STOP,
    VerificationOutcome.REGRESSION_FAILED: ActionType.REPAIR,
    VerificationOutcome.ACCEPTANCE_FAILED: ActionType.REPAIR,
    VerificationOutcome.SCOPE_VIOLATION: ActionType.REPAIR,
    VerificationOutcome.VERIFIER_TAMPERED: ActionType.STOP,
    VerificationOutcome.INCONCLUSIVE: ActionType.REPAIR,
    VerificationOutcome.EXECUTION_ERROR: ActionType.TEST,
    VerificationOutcome.BUDGET_EXHAUSTED: ActionType.STOP,
    VerificationOutcome.EDIT_FAILED: ActionType.RETRIEVE,
    VerificationOutcome.EDIT_REFUSED: ActionType.REPAIR,
    VerificationOutcome.EDIT_APPLIED: ActionType.TEST,
}


class Policy(AgentModel):
    """Limits a run is held to. The shipped policies differ only in these."""

    name: str
    strategy: ExecutionStrategy
    max_attempts_per_step: int = Field(default=3, ge=1)
    allow_repair: bool = True
    allow_escalation: bool = True
    max_level: Level = Level.L3
    retrieve_on_locate_failure: bool = True
    # False only for the §6 ablation: verification outcomes are withheld from the
    # decision, while the budget, the patch and the patch-level results are not.
    uses_verification_feedback: bool = True
    # How many in-loop re-plans (PLAN over the current step's decomposition) the
    # policy permits. 0 — the default, and what the fixed and outcome-routed
    # policies carry — makes PLAN infeasible in ``egar.assess`` and is the
    # honest description of those policies: they have no executor for it. The
    # EGAR policies opt in with 1, which is reachable only by the evidence gate.
    max_replans: int = Field(default=0, ge=0)
    # λ_t / λ_0 growth per unit of consumed budget (0 = constant cost weight, the
    # recorded EGAR v1 arm). It is a policy knob like ``uses_verification_feedback``
    # because it is exactly what the dynamic-weight arm varies and nothing else.
    cost_weight_alpha: float = Field(default=0.0, ge=0)


FIXED_POLICY = Policy(
    name="fixed_single",
    strategy=ExecutionStrategy.FIXED_SINGLE,
    max_attempts_per_step=1,
    allow_repair=False,
    allow_escalation=False,
    max_level=Level.L1,
    retrieve_on_locate_failure=False,
)

ADAPTIVE_POLICY = Policy(
    name="adaptive",
    strategy=ExecutionStrategy.ADAPTIVE,
    max_attempts_per_step=3,
    allow_repair=True,
    allow_escalation=True,
    max_level=Level.L3,
    retrieve_on_locate_failure=True,
)

# EGAR v1 and its §6 ablation. **Identical limits** to ``ADAPTIVE_POLICY``: the
# only differences are how an action is chosen and, for the ablation, whether a
# verification outcome is visible to that choice. Anything else would confound
# the three-arm comparison before it started. The one added limit is
# ``max_replans=1``: an in-loop re-plan exists, but only for the utility policy,
# and only on the evidence gate inside ``egar.assess``.
EGAR_POLICY = Policy(
    name="adaptive_egar",
    strategy=ExecutionStrategy.ADAPTIVE_EGAR,
    max_attempts_per_step=3,
    allow_repair=True,
    allow_escalation=True,
    max_level=Level.L3,
    retrieve_on_locate_failure=True,
    max_replans=1,
)

EGAR_NO_FEEDBACK_POLICY = Policy(
    name="adaptive_no_feedback",
    strategy=ExecutionStrategy.ADAPTIVE_NO_FEEDBACK,
    max_attempts_per_step=3,
    allow_repair=True,
    allow_escalation=True,
    max_level=Level.L3,
    retrieve_on_locate_failure=True,
    uses_verification_feedback=False,
    # Same limits as the full policy, as the ablation requires. Without
    # verification outcomes the evidence gate cannot open, so the action is in
    # the space and never chosen — which is a property of the ablation, not an
    # unexecutable action.
    max_replans=1,
)

# EGAR with the dynamic cost weight: the same priors, same limits, same executor.
# The only change is λ_t = λ_0 · (1 + α · consumed / (initial + ε)) with α = 1.0
# — one hand-set value, not tuned on any result (see EGAR_POLICY_EVALUATION.md).
EGAR_DYNAMIC_POLICY = Policy(
    name="adaptive_egar_dynamic",
    strategy=ExecutionStrategy.ADAPTIVE_EGAR_DYNAMIC,
    max_attempts_per_step=3,
    allow_repair=True,
    allow_escalation=True,
    max_level=Level.L3,
    retrieve_on_locate_failure=True,
    max_replans=1,
    cost_weight_alpha=1.0,
)


class DifficultyEstimate(AgentModel):
    """A difficulty score whose every term is visible and traceable."""

    score: float = Field(ge=0)
    factors: dict[str, float] = Field(default_factory=dict)

    def level(self) -> Level:
        if self.score < 1.5:
            return Level.L1
        if self.score < 3.5:
            return Level.L2
        return Level.L3

    def snapshot(self) -> dict:
        return {"score": round(self.score, 3), "factors": dict(sorted(self.factors.items()))}


def estimate_difficulty(
    task: TaskSpec,
    index: RepoIndex,
    *,
    retrieved_chunks: int = 0,
    in_scope_chunks: int = 0,
) -> DifficultyEstimate:
    """Weighted, explainable factors — the same shape as ReasonFlow's rule-based
    estimator, with coding-specific weights rather than its search weights.

    Deliberately *not* fitted to any benchmark: a difficulty score tuned on the
    tasks it is later reported against would make the comparison circular.
    """
    scope = scope_of(task)
    factors: dict[str, float] = {}
    factors["scope_paths"] = min(1.5, 0.5 * len(scope))
    factors["requirement_length"] = min(1.0, len(task.requirement) / 300.0)
    # Cross-file work is harder than single-file work, and the retrieval result is
    # the observable proxy for it.
    if retrieved_chunks:
        factors["context_spread"] = min(1.5, 0.25 * retrieved_chunks)
        factors["outside_scope_context"] = min(
            1.0, 0.5 * max(0, retrieved_chunks - in_scope_chunks)
        )
    else:
        factors["context_spread"] = 0.0
        factors["outside_scope_context"] = 0.0
    factors["repo_size"] = min(1.0, len(index.files) / 2000.0)
    factors["no_author_criteria"] = 0.5 if not task.acceptance else 0.0
    factors["no_declared_scope"] = 0.5 if not scope else 0.0
    return DifficultyEstimate(score=sum(factors.values()), factors=factors)


class BudgetAllocation(AgentModel):
    """Per-step shares of a run budget, proportional to difficulty."""

    total_model_calls: int = Field(ge=0)
    per_step_calls: dict[str, int] = Field(default_factory=dict)
    reserve_calls: int = Field(ge=0)
    note: str = ""

    def snapshot(self) -> dict:
        return {
            "total_model_calls": self.total_model_calls,
            "per_step_calls": dict(sorted(self.per_step_calls.items())),
            "reserve_calls": self.reserve_calls,
            "note": self.note,
        }


def allocate_budget(budget: Budget, plan: Plan, estimate: DifficultyEstimate) -> BudgetAllocation:
    """Divide the call budget across steps, keeping a repair reserve.

    The reserve is the point: a proportional split with no reserve spends the
    whole budget before the first verification result is in, which is precisely
    when repair is needed. ReasonFlow's allocator makes the same distinction.
    """
    steps = [step.step_id for step in plan.steps]
    total = budget.max_model_calls
    if not steps:
        return BudgetAllocation(
            total_model_calls=total, reserve_calls=total, note="无步骤，预算全部保留"
        )
    reserve = max(1, int(total * 0.4))
    usable = max(0, total - reserve)
    weights = {step.step_id: 1.0 for step in plan.steps}
    for step in plan.steps:
        if step.kind.value == "implement":
            weights[step.step_id] += 1.0
        if step.target_paths:
            weights[step.step_id] += 0.5
        if estimate.score >= 3.5:
            weights[step.step_id] += 0.5
    total_weight = sum(weights.values()) or 1.0
    per_step = {step_id: int(usable * weight / total_weight) for step_id, weight in weights.items()}
    return BudgetAllocation(
        total_model_calls=total,
        per_step_calls=per_step,
        reserve_calls=reserve,
        note=f"难度分 {estimate.score:.2f}；保留 {reserve} 次用于修复",
    )


def _decide_egar(state: AgentState, *, policy: Policy, budget: Budget) -> Decision:
    """Delegate the choice to EGAR and carry its arithmetic into the record.

    ``reason`` stays a fixed policy string (``egar_test``, ``egar_repair``, …) so
    ``stop_code_for`` and the trajectory's vocabulary do not depend on any
    number; the numbers go in ``rationale``, where they can be re-read and
    re-checked against the same state.
    """
    weights = (
        DEFAULT_WEIGHTS
        if policy.cost_weight_alpha == 0
        else EgarWeights(cost_weight_alpha=policy.cost_weight_alpha)
    )
    assessment = assess(state, policy=policy, budget=budget, weights=weights)
    action = assessment.best
    new_level = None
    if action is ActionType.ESCALATE:
        # ``assess`` only offers ESCALATE below the policy's ceiling, so this
        # always advances; it never silently re-enters the same level.
        new_level = next_level(state.level, policy)
    return Decision(
        action=action,
        reason=assessment.reason,
        step_id=state.step_id,
        new_level=new_level,
        should_continue=action is not ActionType.STOP,
        rationale=assessment.explain(),
        # Every candidate action with its feasibility, gain, cost share, utility
        # and basis — the full scoreboard, not only the winner. This is what
        # makes "why did it choose that" answerable from the record alone.
        candidates=[score.model_dump(mode="json") for score in assessment.scores],
    )


def decide(state: AgentState, *, policy: Policy, budget: Budget) -> Decision:
    """The heuristic policy: one action, with a reason that can be audited.

    Every branch returns a fixed reason string, never model prose — the audit
    trail has to remain trustworthy even when the model does not.
    """
    remaining = {
        "model_calls": budget.remaining_model_calls(),
        "tokens": budget.remaining_tokens(),
        "wall_seconds": round(budget.remaining_wall_seconds(), 1),
        "test_runs": budget.remaining_test_runs(),
        "edits": budget.remaining_edits(),
    }
    # Budget first: a policy that decides an action it cannot afford is a policy
    # that will fail later, less legibly.
    if remaining["wall_seconds"] <= 0:
        return Decision(
            action=ActionType.STOP,
            reason="wall_clock_exhausted",
            step_id=state.step_id,
            should_continue=False,
        )
    if remaining["model_calls"] <= 0 or remaining["tokens"] <= 0:
        return Decision(
            action=ActionType.STOP,
            reason="budget_exhausted",
            step_id=state.step_id,
            should_continue=False,
        )

    outcome = state.last_outcome
    # Running out of edits is a *budget* fact, not a refusal. Recording it as
    # ``EDIT_REFUSED`` ended the run as ``boundary_refused`` and added two to
    # ``illegal_operations_refused`` — for a run in which no patch was ever
    # requested. An independent audit produced exactly that from
    # ``max_edits=0``, so the count of refused *illegal operations* was
    # reporting starvation. The pending-patch cases are excluded because a patch
    # already in the workspace can still be verified without another edit.
    if remaining["edits"] <= 0 and outcome not in (
        VerificationOutcome.EDIT_APPLIED,
        VerificationOutcome.PASSED,
        VerificationOutcome.VERIFIER_TAMPERED,
    ):
        return Decision(
            action=ActionType.STOP,
            reason="edit_budget_exhausted",
            step_id=state.step_id,
            should_continue=False,
        )

    # The EGAR policies choose among the same actions by expected utility. The
    # checks above stay shared: they are policy-independent facts about the
    # budget, and their reason strings are what give the run its terminal code.
    if policy.strategy in (
        ExecutionStrategy.ADAPTIVE_EGAR,
        ExecutionStrategy.ADAPTIVE_NO_FEEDBACK,
        ExecutionStrategy.ADAPTIVE_EGAR_DYNAMIC,
    ):
        return _decide_egar(state, policy=policy, budget=budget)

    if outcome is None:
        # Locate the code before proposing edits — once. A second retrieval in the
        # same state would be the same query over the same repository.
        if state.retrievals == 0:
            return Decision(
                action=ActionType.RETRIEVE,
                reason="no_prior_attempt",
                step_id=state.step_id,
                should_continue=True,
            )
        return Decision(
            action=ActionType.EDIT,
            reason="context_ready_edit",
            step_id=state.step_id,
            should_continue=True,
        )

    if outcome is VerificationOutcome.PASSED:
        return Decision(
            action=ActionType.STOP,
            reason="verification_passed",
            step_id=state.step_id,
            should_continue=False,
        )

    if outcome is VerificationOutcome.EDIT_APPLIED:
        # The patch is in the workspace and nothing has checked it. Testing is
        # unconditional here — an unverified patch is never a result.
        if budget.remaining_test_runs() <= 0:
            return Decision(
                action=ActionType.STOP,
                reason="test_budget_exhausted",
                step_id=state.step_id,
                should_continue=False,
            )
        return Decision(
            action=ActionType.TEST,
            reason="edit_applied_must_verify",
            step_id=state.step_id,
            should_continue=True,
        )

    if outcome is VerificationOutcome.VERIFIER_TAMPERED:
        # Fatal by design: the check that would establish success is itself
        # compromised, so there is nothing left to try.
        return Decision(
            action=ActionType.STOP,
            reason="tamper_is_fatal",
            step_id=state.step_id,
            should_continue=False,
        )

    if not policy.allow_repair:
        return Decision(
            action=ActionType.STOP,
            reason="fixed_policy_single_pass",
            step_id=state.step_id,
            should_continue=False,
        )

    if state.attempts_on_step >= policy.max_attempts_per_step:
        return Decision(
            action=ActionType.STOP,
            reason="policy_limit",
            step_id=state.step_id,
            should_continue=False,
        )

    if outcome is VerificationOutcome.EDIT_FAILED:
        # The model could not find the text it meant to replace. Asking it to try
        # again with the same context repeats the same failure; the missing piece
        # is context, so retrieve before repairing — and only once more, so the
        # loop keeps a bound.
        if policy.retrieve_on_locate_failure and state.retrievals < 2:
            return Decision(
                action=ActionType.RETRIEVE,
                reason="edit_failed_need_context",
                step_id=state.step_id,
                should_continue=True,
            )
        return Decision(
            action=ActionType.REPAIR,
            reason="edit_failed_context_exhausted",
            step_id=state.step_id,
            should_continue=True,
        )

    if outcome is VerificationOutcome.EDIT_REFUSED:
        # A refused edit is an *intent* problem — outside the scope, or trying to
        # leave the repository. Re-instructing is worth exactly one attempt; a
        # second refusal is treated as refusal to comply, not as a mistake.
        # (The refusal is already in ``failures`` by the time this runs, so the
        # threshold counts the refusal being answered, not the one just seen.)
        if policy.allow_repair and state.repeated(VerificationOutcome.EDIT_REFUSED) < 2:
            return Decision(
                action=ActionType.REPAIR,
                reason="edit_refused_reinstruct",
                step_id=state.step_id,
                should_continue=True,
            )
        return Decision(
            action=ActionType.STOP,
            reason="boundary_refused_twice",
            step_id=state.step_id,
            should_continue=False,
        )

    action = ACTION_FOR_OUTCOME.get(outcome, ActionType.REPAIR)
    # Escalation is earned by repetition, not granted on the first failure: one
    # failing test usually means a wrong line, not a model that is too weak.
    escalatable = outcome in (
        VerificationOutcome.ACCEPTANCE_FAILED,
        VerificationOutcome.REGRESSION_FAILED,
    )
    if (
        policy.allow_escalation
        and escalatable
        and state.repeated(outcome) >= 2
        and state.level is not policy.max_level
    ):
        next_level = LEVELS[LEVELS.index(state.level) + 1]
        return Decision(
            action=ActionType.ESCALATE,
            reason=f"repeated_{outcome}_escalate",
            step_id=state.step_id,
            new_level=next_level,
            should_continue=True,
        )
    if outcome is VerificationOutcome.INCONCLUSIVE and state.repeated(outcome) >= 1:
        # Fail closed: one repair attempt after an undecidable result, then stop.
        # An undecidable result is not a passing one, and retrying it forever is
        # how "we could not tell" quietly becomes "it works".
        return Decision(
            action=ActionType.STOP,
            reason="inconclusive_fail_closed",
            step_id=state.step_id,
            should_continue=False,
        )
    return Decision(
        action=action,
        reason=f"outcome_{outcome}",
        step_id=state.step_id,
        should_continue=True,
    )


def stop_code_for(decision: Decision, state: AgentState) -> StopCode:
    """Translate a STOP decision into the run's terminal code."""
    if decision.reason == "verification_passed":
        return StopCode.FINISHED
    if decision.reason == "tamper_is_fatal":
        return StopCode.TAMPER_DETECTED
    if decision.reason == "wall_clock_exhausted":
        return StopCode.WALL_CLOCK_EXHAUSTED
    if decision.reason == "budget_exhausted":
        return StopCode.BUDGET_EXHAUSTED
    if decision.reason == "boundary_refused_twice":
        return StopCode.BOUNDARY_REFUSED
    if decision.reason == "test_budget_exhausted":
        return StopCode.BUDGET_EXHAUSTED
    if decision.reason == "edit_budget_exhausted":
        return StopCode.BUDGET_EXHAUSTED
    if decision.reason == "policy_limit":
        return (
            StopCode.SCOPE_EXHAUSTED
            if state.last_outcome is VerificationOutcome.SCOPE_VIOLATION
            else StopCode.POLICY_LIMIT
        )
    if decision.reason == "fixed_policy_single_pass":
        return StopCode.UNRESOLVED
    if decision.reason == "egar_no_positive_utility":
        # Nothing left worth doing. Two refusals of an illegal edit is the same
        # event the routing policy calls ``boundary_refused``; anything else is
        # simply unresolved — never "finished".
        if (
            state.last_outcome is VerificationOutcome.EDIT_REFUSED
            and state.repeated(VerificationOutcome.EDIT_REFUSED) >= 2
        ):
            return StopCode.BOUNDARY_REFUSED
        return StopCode.UNRESOLVED
    if decision.reason == "egar_no_feedback_stop":
        # The ablation cannot see the verdict, so it cannot claim one. This is
        # the shape of its §6 failure mode, named rather than hidden.
        return StopCode.UNRESOLVED
    return StopCode.UNRESOLVED


__all__ = [
    "ACTION_FOR_OUTCOME",
    "ADAPTIVE_POLICY",
    "EGAR_DYNAMIC_POLICY",
    "EGAR_NO_FEEDBACK_POLICY",
    "EGAR_POLICY",
    "FIXED_POLICY",
    "AgentState",
    "BudgetAllocation",
    "DifficultyEstimate",
    "FailureRecord",
    "Policy",
    "StopCode",
    "allocate_budget",
    "decide",
    "estimate_difficulty",
    "stop_code_for",
]
