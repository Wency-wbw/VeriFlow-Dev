"""EGAR v1 — Evidence-Guided Adaptive Reasoning.

One sentence: **choose the action with the largest expected verification-quality
gain minus its estimated share of the token and wall-clock budget, among the
actions the policy and the budget still allow.**

What this is, and what it is not
--------------------------------
This is a **hand-set heuristic with explicit priors**, not a trained model. Every
number in :class:`EgarWeights` was written down before any run of this policy and
none was fitted to a benchmark outcome — there is no training step and no
parameter search over task results. The policy never sees a hidden acceptance
test or its answer: its entire input is :class:`optimind.coding_agent.controller.
AgentState`, which contains execution evidence only (which checks ran, what they
returned, what the budget has left). Calling this "learning" would be a false
claim, and the field names here (``*_prior``, ``weight_*``) are chosen so the
difference stays visible.

The state (§3's required fields, all on ``AgentState``)
-------------------------------------------------------
* task complexity — ``difficulty_score`` (from the transparent
  :func:`optimind.coding_agent.controller.estimate_difficulty`);
* repository retrieval coverage — ``retrieval_coverage`` (in-scope chunks per
  declared scope path, capped at 1);
* current patch state — ``changed_paths``, ``patch_summary``;
* compilation/test evidence — ``last_outcome`` and ``failures`` (the verifier's
  own verdict per check);
* error type and repeat count — ``failures`` plus
  :meth:`AgentState.repeated`;
* consumed and remaining resources — the live ``Budget`` and its snapshot;
* tests run since the last edit — ``tests_since_edit``, which is what lets the
  feedback-free ablation know *that* verification happened without knowing
  *what it said*.

The objective
-------------
    utility(a) = gain(a) − weight_tokens  · est_tokens(a)  / max_tokens
                         − weight_seconds · est_seconds(a) / max_wall_seconds

``gain(a)`` is the expected **verification-quality gain**, in ``[0, 1]``: 1 is
"a patch is in place and unverified, so running the independent verification is
worth a full unit". Each gain is one of the priors below, decayed by repetition,
so the comparison is between actions of *this* run and nothing else. Infeasible
actions (no budget, no edit left, repair forbidden by the policy, level at its
maximum, a refusal already answered once) are filtered out *before* the
comparison and can never win at any gain.

Repetition decay is the duplicate-failure detector: the same outcome seen again
means the same action is less likely to help, so its gain is multiplied by
``repeat_decay ** (repeats − 1)``. Once no action has positive utility the run
stops — which is what makes the loop bounded by the policy and not only by the
outer ``LOOP_BOUND``.

PLAN is an in-loop action, and a bounded one
--------------------------------------------
``PLAN`` is reachable only on evidence: a repairable verification outcome
(acceptance / regression / scope) has repeated ``replan_min_repeats`` (2) times,
the current step's attempt budget is exhausted (``attempts_on_step >=
policy.max_attempts_per_step``), the policy allows a re-plan
(``policy.max_replans > 0``), no re-plan has been attempted on the current step
and fewer than ``policy.max_replans`` re-plans have been adopted in this run.
The gate is what separates "re-plan because the same failure survived every
repair" from "re-plan instead of repairing" — without it a re-plan priced like
a repair would just be a retry wearing another name. The runner executes the
action by asking the planner again with the verification feedback and the
previous steps in the prompt, and adopts the returned plan with a fresh step
(``R{n}-S…``); the declared scope and the author's acceptance criteria are
copied from the task, so a re-plan cannot widen what may be edited or what is
checked. At most one re-plan is attempted per step, so the action cannot loop.

Dynamic cost weight (``cost_weight_alpha``)
-------------------------------------------
With ``alpha = 0`` (the default, and the recorded EGAR v1 arm) the cost weights
are constant: ``λ_t = λ_0``. With ``alpha > 0`` the weight grows with the share
of the budget already consumed:

    λ_t = λ_0 · (1 + α · consumed / (initial + ε))

where ``consumed / initial`` is the largest of the call, token and wall-clock
consumed shares of the run's own budget (each in ``[0, 1]``; ``ε = 1e-9``), and
``λ_0`` is ``weight_tokens`` / ``weight_seconds``. The intent is to make late
actions pay more for the budget they still need — the cost term scales, the
gains do not. Whether that is actually better is a measurement (§4), not a
claim: the arm is reported beside the constant-weight arm.
"""

from typing import Any

from pydantic import Field

from optimind.coding_agent.types import (
    ActionType,
    Budget,
    Level,
    VerificationOutcome,
)
from optimind.schema import StrictModel

EGAR_VERSION = "egar-v1"

# Outcomes produced by *applying* a patch, as opposed to by *verifying* one.
# The §6 ablation removes verification feedback only: a policy that cannot see
# the acceptance result may still know that its edit was refused, otherwise the
# ablation would be measuring patch execution, not verification guidance.
PATCH_LEVEL_OUTCOMES: frozenset[VerificationOutcome] = frozenset(
    {
        VerificationOutcome.EDIT_APPLIED,
        VerificationOutcome.EDIT_FAILED,
        VerificationOutcome.EDIT_REFUSED,
    }
)

# Outcomes a re-plan may answer. These are the verification verdicts that say
# "the patch built against this step's plan did not hold" — the plan, not the
# typing, is the suspect. Patch-level failures (``edit_failed`` / ``edit_refused``)
# and ``inconclusive`` are not replannable: they do not carry that evidence.
REPLANNABLE_OUTCOMES: frozenset[VerificationOutcome] = frozenset(
    {
        VerificationOutcome.ACCEPTANCE_FAILED,
        VerificationOutcome.REGRESSION_FAILED,
        VerificationOutcome.SCOPE_VIOLATION,
    }
)

# ``ε`` in λ_t = λ_0 · (1 + α · consumed / (initial + ε)). The shares are already
# normalised to ``initial = 1``, so this only keeps the division literal.
_EPSILON = 1e-9

# Tie-break order: when two actions have equal utility (rare, since the priors
# differ), the earlier one wins. Retrieval before editing, verification before
# repair, repair before escalation — the same preference order the routing
# policy uses, so a tie cannot produce a surprising action.
ACTION_ORDER: tuple[ActionType, ...] = (
    ActionType.RETRIEVE,
    ActionType.PLAN,
    ActionType.EDIT,
    ActionType.TEST,
    ActionType.REPAIR,
    ActionType.ESCALATE,
    ActionType.STOP,
)
_ORDER_INDEX = {action: index for index, action in enumerate(ACTION_ORDER)}


class EgarWeights(StrictModel):
    """The policy's priors. Transparent, hand-set, and **not fitted**.

    ``repair_priors`` answers one question per verification outcome: *if I ask
    for one more patch now, how likely is it that the next verification passes?*
    The values are informed guesses about the failure mode, not measurements:

    * ``acceptance_failed`` (0.55) — the feature is missing or wrong; the
      feedback names the failing criterion, so a second attempt has a fair
      chance;
    * ``regression_failed`` (0.50) — an existing behaviour broke; the failing
      test is named, and the fix is usually local;
    * ``scope_violation`` (0.45) — the patch went outside the declared paths;
      recoverable, but it also signals a misread requirement;
    * ``edit_refused`` (0.35) — the intent was wrong (outside the repo or the
      scope); worth exactly one re-instruction;
    * ``edit_failed`` (0.25) — the model could not locate the text it meant to
      replace, so the missing piece is context more than effort;
    * ``inconclusive`` (0.20) — the run could not tell whether it passed; an
      undecidable result is nearly as bad as a failure, and retrying it is how
      "we could not tell" becomes "it works".

    ``repeat_decay`` (0.5) halves the gain for each repeat of the *same*
    outcome, ``escalation_factor`` (0.6) prices a level-up above a same-level
    retry once a failure has repeated, and the cost weights are 1.0 by default,
    i.e. gains and costs are compared on the same scale with no hidden
    preference for cheapness.

    ``replan_prior`` (0.65) prices one re-plan of a step whose repairs have all
    failed; it only becomes *feasible* under the evidence gate described in the
    module docstring, and its gain decays by ``repeat_decay`` past
    ``replan_min_repeats``. ``cost_weight_alpha`` is 0 by default — constant
    cost weight, the recorded v1 arm; the dynamic-weight arm sets it to a
    positive number (§4 compares the two).
    """

    version: str = EGAR_VERSION
    test_value: float = Field(default=1.0, ge=0)
    edit_initial_gain: float = Field(default=0.7, ge=0)
    retrieve_value: float = Field(default=0.6, ge=0)
    escalation_factor: float = Field(default=0.6, ge=0)
    repeat_decay: float = Field(default=0.5, gt=0, le=1)
    weight_tokens: float = Field(default=1.0, ge=0)
    weight_seconds: float = Field(default=1.0, ge=0)
    tokens_per_call_prior: float = Field(default=800.0, gt=0)
    seconds_per_call_prior: float = Field(default=8.0, gt=0)
    seconds_per_test_prior: float = Field(default=2.0, gt=0)
    seconds_per_retrieve_prior: float = Field(default=0.5, gt=0)
    max_retrievals: int = Field(default=2, ge=1)
    replan_prior: float = Field(default=0.65, ge=0)
    replan_min_repeats: int = Field(default=2, ge=1)
    cost_weight_alpha: float = Field(default=0.0, ge=0)
    repair_priors: dict[str, float] = Field(
        default_factory=lambda: {
            VerificationOutcome.ACCEPTANCE_FAILED.value: 0.55,
            VerificationOutcome.REGRESSION_FAILED.value: 0.50,
            VerificationOutcome.SCOPE_VIOLATION.value: 0.45,
            VerificationOutcome.EDIT_REFUSED.value: 0.35,
            VerificationOutcome.EDIT_FAILED.value: 0.25,
            VerificationOutcome.INCONCLUSIVE.value: 0.20,
        }
    )

    def prior_for(self, outcome: VerificationOutcome | None) -> float:
        if outcome is None:
            return 0.0
        return self.repair_priors.get(outcome.value, 0.0)

    def cost_scale(self, budget: Budget) -> float:
        """``λ_t / λ_0`` for this decision: ``1 + α · consumed / (initial + ε)``.

        ``consumed / initial`` is the largest consumed share among the call,
        token and wall-clock budgets — the run's resource pressure — normalised
        so ``initial = 1`` (each share is ``used / max``, clamped to ``[0, 1]``).
        With ``alpha = 0`` this is exactly 1.0. Reading the live budget makes the
        assessment a function of *this run's* state only; nothing cross-run.
        """
        if self.cost_weight_alpha == 0:
            return 1.0
        shares = [
            budget.used_model_calls / max(1.0, float(budget.max_model_calls)),
            budget.used_tokens / max(1.0, float(budget.max_tokens)),
            budget.elapsed_seconds() / max(1.0, float(budget.max_wall_seconds)),
        ]
        consumed_share = min(1.0, max(0.0, max(shares)))
        return 1.0 + self.cost_weight_alpha * consumed_share / (1.0 + _EPSILON)


DEFAULT_WEIGHTS = EgarWeights()


class ActionScore(StrictModel):
    """One candidate action, with every term of its utility written out."""

    action: ActionType
    feasible: bool
    gain: float = 0.0
    token_cost: float = 0.0
    time_cost: float = 0.0
    utility: float = 0.0
    basis: str = ""

    def line(self) -> str:
        return (
            f"{self.action.value} feasible={str(self.feasible).lower()} "
            f"gain={self.gain:.3f} tok={self.token_cost:.3f} "
            f"sec={self.time_cost:.3f} util={self.utility:.3f} ({self.basis})"
        )


class EgarAssessment(StrictModel):
    """The whole decision: what was chosen, why, and what the alternatives were."""

    version: str = EGAR_VERSION
    best: ActionType
    reason: str
    feedback_used: bool = True
    # λ_t / λ_0 used for this assessment: 1.0 under the constant-weight arm.
    cost_weight_scale: float = 1.0
    scores: list[ActionScore] = Field(default_factory=list)

    def score_for(self, action: ActionType) -> ActionScore:
        for score in self.scores:
            if score.action is action:
                return score
        raise KeyError(action)

    def ranked(self) -> list[ActionScore]:
        """Feasible actions with a positive gain, best first, ties by ACTION_ORDER."""
        candidates = [
            score
            for score in self.scores
            if score.feasible and score.gain > 0 and score.utility > 0
        ]
        return sorted(candidates, key=lambda score: (-score.utility, _ORDER_INDEX[score.action]))

    def explain(self) -> str:
        """One line a trajectory can carry: the choice and its top alternatives."""
        chosen = self.score_for(self.best)
        ranked = self.ranked()
        # The dynamic-weight arm states the multiplier it priced with; the
        # constant-weight arm leaves the line exactly as v1 recorded it.
        lam = f" λx={self.cost_weight_scale:.3f}" if self.cost_weight_scale != 1.0 else ""
        if self.best is ActionType.STOP:
            detail = f"{self.version} STOP ({self.reason}){lam}"
            if ranked:
                detail += " | best alternative: " + ", ".join(
                    f"{score.action.value}={score.utility:.3f}" for score in ranked[:2]
                )
            return detail
        if not ranked:  # pragma: no cover - a non-STOP best always ranks
            return f"{self.version} {self.best.value} ({self.reason}){lam}"
        alternatives = [score for score in ranked if score.action is not self.best]
        tail = " | next: " + ", ".join(
            f"{score.action.value}={score.utility:.3f}" for score in alternatives[:2]
        )
        return (
            f"{self.version} {self.best.value} u={chosen.utility:.3f} "
            f"(g={chosen.gain:.3f} tok={chosen.token_cost:.3f} "
            f"sec={chosen.time_cost:.3f}; {chosen.basis}){lam}{tail}"
        )


def _masked_outcome(state: Any, *, feedback: bool) -> VerificationOutcome | None:
    """What the policy is allowed to know about the last outcome.

    With feedback disabled, a verification outcome is withheld — but patch-level
    outcomes are not, because they are the *edit* result, which is what
    ``changed_paths`` already says outright.
    """
    if feedback:
        return state.last_outcome
    if state.last_outcome in PATCH_LEVEL_OUTCOMES:
        return state.last_outcome
    return None


def _terminal(
    reason: str, weights: EgarWeights, feedback: bool, cost_scale: float = 1.0
) -> EgarAssessment:
    """A stop that no arithmetic is allowed to override.

    A passing verification needs no next action; a tampered verifier and an
    exhausted budget are terminal by construction. These are checked *before*
    scoring so that no weight — including a future edit to ``repair_priors`` —
    can buy a retry on an outcome that must end the run.
    """
    return EgarAssessment(
        version=weights.version,
        best=ActionType.STOP,
        reason=reason,
        feedback_used=feedback,
        cost_weight_scale=cost_scale,
        scores=[ActionScore(action=ActionType.STOP, feasible=True, basis="terminal")],
    )


def assess(
    state: Any,
    *,
    policy: Any,
    budget: Budget,
    weights: EgarWeights | None = None,
) -> EgarAssessment:
    """Score every action in §3's space and return the full assessment.

    ``state`` is a ``controller.AgentState``; it is annotated ``Any`` here only
    to keep this module free of an import cycle, and every field read below is
    listed in the module docstring.
    """
    w = weights or DEFAULT_WEIGHTS
    feedback = bool(policy.uses_verification_feedback)
    cost_scale = w.cost_scale(budget)
    # Terminal outcomes are the *harness's*, and are read before the feedback
    # mask: the §6 ablation withholds the verdict from the choice of next
    # action, not the run's right to end. If masking also hid PASSED, the arm
    # would report "unresolved" on runs that did pass — it would then be
    # measuring termination rather than adaptation, which is not the ablation.
    terminal = state.last_outcome
    if terminal is VerificationOutcome.PASSED:
        return _terminal("verification_passed", w, feedback, cost_scale)
    if terminal is VerificationOutcome.VERIFIER_TAMPERED:
        return _terminal("tamper_is_fatal", w, feedback, cost_scale)
    if terminal is VerificationOutcome.BUDGET_EXHAUSTED:
        return _terminal("budget_exhausted", w, feedback, cost_scale)
    outcome = _masked_outcome(state, feedback=feedback)
    failures = [
        failure for failure in state.failures if feedback or failure.outcome in PATCH_LEVEL_OUTCOMES
    ]
    repeats = sum(1 for failure in failures if failure.outcome is outcome) if outcome else 0
    prior = w.prior_for(outcome)

    wall_left = budget.remaining_wall_seconds() > 0
    calls_left = budget.remaining_model_calls() > 0 and budget.remaining_tokens() > 0
    can_call = wall_left and calls_left
    edits_left = budget.remaining_edits() > 0

    # Costs are the action's estimated share of *this run's* budgets. The token
    # estimate is the run's own observed mean once there is one; before that it
    # is the documented prior. No cross-run number enters the comparison. The
    # dynamic-weight arm scales both units by λ_t / λ_0 (1.0 when alpha = 0).
    token_unit = w.weight_tokens * cost_scale / max(1.0, float(budget.max_tokens))
    time_unit = w.weight_seconds * cost_scale / max(1.0, float(budget.max_wall_seconds))
    est_tokens = (
        budget.used_tokens / budget.used_model_calls
        if budget.used_model_calls
        else w.tokens_per_call_prior
    )
    call_tokens = est_tokens * token_unit
    call_time = w.seconds_per_call_prior * time_unit
    test_time = w.seconds_per_test_prior * time_unit
    retrieve_time = w.seconds_per_retrieve_prior * time_unit

    patch_applied = bool(state.changed_paths)
    if feedback:
        patch_pending = patch_applied and outcome is VerificationOutcome.EDIT_APPLIED
    else:
        # Without verification feedback the only observable is that a test has
        # (or has not) run since the last edit.
        patch_pending = patch_applied and state.tests_since_edit == 0

    scores: list[ActionScore] = []

    def add(
        action: ActionType,
        *,
        feasible: bool,
        gain: float = 0.0,
        token_cost: float = 0.0,
        time_cost: float = 0.0,
        basis: str = "",
    ) -> None:
        scores.append(
            ActionScore(
                action=action,
                feasible=feasible,
                gain=gain if feasible else 0.0,
                token_cost=token_cost if feasible else 0.0,
                time_cost=time_cost if feasible else 0.0,
                utility=(gain - token_cost - time_cost) if feasible and gain > 0 else 0.0,
                basis=basis,
            )
        )

    # --- RETRIEVE --------------------------------------------------------
    retrieve_feasible = wall_left and state.retrievals < w.max_retrievals and not patch_pending
    retrieve_gain = 0.0
    retrieve_basis = "no_gain"
    if retrieve_feasible:
        if outcome is None and state.retrievals == 0:
            retrieve_gain = w.retrieve_value
            retrieve_basis = "no_prior_attempt"
        elif (
            outcome is VerificationOutcome.EDIT_FAILED
            and policy.retrieve_on_locate_failure
            and state.retrievals < w.max_retrievals
        ):
            retrieve_gain = w.retrieve_value * max(0.0, 1.0 - float(state.retrieval_coverage))
            retrieve_basis = f"locate_failed coverage={float(state.retrieval_coverage):.2f}"
    if not retrieve_feasible:
        retrieve_basis = "patch_pending" if patch_pending else "retrieval_exhausted_or_no_budget"
    add(
        ActionType.RETRIEVE,
        feasible=retrieve_feasible,
        gain=retrieve_gain,
        time_cost=retrieve_time,
        basis=retrieve_basis,
    )

    # --- PLAN (in-loop re-plan, evidence-gated) --------------------------
    # Feasible only when the evidence says this step's *plan* is the suspect:
    # a repairable verification outcome repeated ``replan_min_repeats`` times,
    # and the step's attempt budget already spent — i.e. the same repair has
    # just been tried to exhaustion. A failed re-plan is attempted at most once
    # per step, and the run adopts at most ``policy.max_replans`` of them.
    plan_feasible = (
        policy.max_replans > 0
        and can_call
        and outcome in REPLANNABLE_OUTCOMES
        and repeats >= w.replan_min_repeats
        and state.attempts_on_step >= policy.max_attempts_per_step
        and state.replans < policy.max_replans
        and state.replans_on_step == 0
    )
    plan_gain = 0.0
    plan_basis = "replan_not_earned"
    if plan_feasible:
        plan_gain = w.replan_prior * (w.repeat_decay ** max(0, repeats - w.replan_min_repeats))
        plan_basis = f"{outcome.value} repeats={repeats} attempts_exhausted"
    elif policy.max_replans <= 0:
        plan_basis = "policy_forbids_replan"
    elif not can_call:
        plan_basis = "no_budget_for_call"
    elif state.replans_on_step > 0:
        plan_basis = "replan_already_used_on_step"
    elif state.replans >= policy.max_replans:
        plan_basis = "replan_budget_exhausted"
    elif outcome not in REPLANNABLE_OUTCOMES:
        plan_basis = "no_replannable_outcome"
    elif repeats < w.replan_min_repeats:
        plan_basis = "failure_not_repeated"
    elif state.attempts_on_step < policy.max_attempts_per_step:
        plan_basis = "attempt_budget_not_exhausted"
    else:  # pragma: no cover - every failing conjunct is named above
        plan_basis = "replan_not_earned"
    add(
        ActionType.PLAN,
        feasible=plan_feasible,
        gain=plan_gain,
        token_cost=call_tokens,
        time_cost=call_time,
        basis=plan_basis,
    )

    # --- EDIT ------------------------------------------------------------
    edit_feasible = (
        can_call and edits_left and outcome is None and state.retrievals >= 1 and not patch_applied
    )
    add(
        ActionType.EDIT,
        feasible=edit_feasible,
        gain=w.edit_initial_gain,
        token_cost=call_tokens,
        time_cost=call_time,
        basis="context_ready" if edit_feasible else "not_an_initial_edit",
    )

    # --- TEST ------------------------------------------------------------
    test_feasible = wall_left and budget.remaining_test_runs() > 0 and patch_pending
    add(
        ActionType.TEST,
        feasible=test_feasible,
        gain=w.test_value,
        time_cost=test_time,
        basis="patch_unverified" if test_feasible else "nothing_unverified",
    )

    # --- REPAIR ----------------------------------------------------------
    repair_feasible = (
        policy.allow_repair
        and can_call
        and edits_left
        and outcome is not None
        and prior > 0
        and state.attempts_on_step < policy.max_attempts_per_step
    )
    repair_gain = 0.0
    repair_basis = "no_repairable_outcome"
    if repair_feasible:
        if outcome is VerificationOutcome.EDIT_REFUSED and repeats >= 2:
            repair_feasible = False
            repair_basis = "refused_twice"
        elif outcome is VerificationOutcome.INCONCLUSIVE and repeats >= 2:
            repair_feasible = False
            repair_basis = "inconclusive_fail_closed"
        else:
            repair_gain = prior * (w.repeat_decay ** max(0, repeats - 1))
            repair_basis = f"{outcome.value} repeats={repeats}"
    elif outcome is not None and prior > 0:
        repair_basis = (
            "attempt_limit"
            if state.attempts_on_step >= policy.max_attempts_per_step
            else "policy_forbids_repair"
        )
    add(
        ActionType.REPAIR,
        feasible=repair_feasible,
        gain=repair_gain,
        token_cost=call_tokens,
        time_cost=call_time,
        basis=repair_basis,
    )

    # --- ESCALATE --------------------------------------------------------
    escalatable = outcome in (
        VerificationOutcome.ACCEPTANCE_FAILED,
        VerificationOutcome.REGRESSION_FAILED,
    )
    escalate_feasible = (
        policy.allow_escalation
        and can_call
        and escalatable
        and repeats >= 2
        and state.level is not policy.max_level
    )
    add(
        ActionType.ESCALATE,
        feasible=escalate_feasible,
        gain=prior * w.escalation_factor,
        basis=(
            f"repeated_{outcome.value if outcome else 'none'}_level={state.level.value}"
            if escalate_feasible
            else "escalation_not_earned"
        ),
    )

    # --- STOP ------------------------------------------------------------
    add(ActionType.STOP, feasible=True, basis="terminal")

    ranked = [score for score in scores if score.feasible and score.gain > 0 and score.utility > 0]
    if ranked:
        best = max(ranked, key=lambda score: (score.utility, -_ORDER_INDEX[score.action]))
        reason = f"egar_{best.action.value.lower()}"
        chosen = best.action
    else:
        chosen = ActionType.STOP
        if not feedback and outcome is None and patch_applied and state.tests_since_edit >= 1:
            reason = "egar_no_feedback_stop"
        else:
            reason = "egar_no_positive_utility"
    return EgarAssessment(
        version=w.version,
        best=chosen,
        reason=reason,
        feedback_used=feedback,
        cost_weight_scale=cost_scale,
        scores=scores,
    )


def next_level(level: Level, policy: Any) -> Level:
    """One rung up the escalation ladder, never past the policy's ceiling."""
    from optimind.coding_agent.controller import LEVELS

    current = LEVELS.index(level)
    candidate = LEVELS[min(current + 1, len(LEVELS) - 1)]
    if LEVELS.index(candidate) > LEVELS.index(policy.max_level):
        return policy.max_level
    return candidate


__all__ = [
    "ACTION_ORDER",
    "DEFAULT_WEIGHTS",
    "EGAR_VERSION",
    "PATCH_LEVEL_OUTCOMES",
    "REPLANNABLE_OUTCOMES",
    "ActionScore",
    "EgarAssessment",
    "EgarWeights",
    "assess",
    "next_level",
]
