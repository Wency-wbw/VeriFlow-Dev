"""Vocabulary for the repository-level coding agent.

The *mechanisms* here are adapted from ReasonFlow, the locally available sibling
project (audited read-only, never modified — see
``docs/competition/infini2026/REASONFLOW_REUSE.md``). Specifically:

* ``ReasoningLevel`` / ``LEVEL_ORDER`` — the L0–L3 escalation ladder.
* ``ExecutionStrategy`` — the fixed-vs-adaptive switch that makes the two
  policies comparable on identical inputs, and lets the adaptive layer degrade
  to a static deterministic policy when it has no signal.
* ``Budget`` semantics — per-kind remainders, ``is_exhausted()``, ``snapshot()``.
* Verification-outcome → decision routing, with distinct failure modes mapped to
  distinct corrective actions rather than "add more effort" for everything.
* ``EvidenceStatus`` — ``verified_fact | inference | unknown | conflict``.

No ReasonFlow code is imported. The submission must stay self-contained (a
grader receives this repository and nothing else), and duplicate-implementation
is the price of not vendoring a repository this project is forbidden to modify.

These names deliberately differ from ReasonFlow's where the coding domain does:
its search/agent budget kinds do not exist here, and its ``DecisionType``
spelling is replaced by the action space the work order specifies.
"""

import threading
import time
from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from optimind.agent.budget import BudgetExceeded

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, types only
    from optimind.agent.output_contract import ProviderMetrics


class AgentModel(BaseModel):
    """Mutable records (budgets, run state) — not frozen, still strict."""

    model_config = ConfigDict(extra="forbid")


class Level(StrEnum):
    """Reasoning effort the controller may assign to a step.

    L0 is deterministic-only (no model call at all): running the tests, applying
    a patch, parsing a file. That level existing is what makes "escalate" a real
    decision instead of the only option.
    """

    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


LEVEL_ORDER: dict[Level, int] = {Level.L0: 0, Level.L1: 1, Level.L2: 2, Level.L3: 3}


class ExecutionStrategy(StrEnum):
    """Fixed control is the control arm, not a fallback.

    ``ADAPTIVE`` is the outcome-routed policy (one branch per failure mode);
    ``ADAPTIVE_EGAR`` selects among the same action space by expected utility
    instead. ``ADAPTIVE_NO_FEEDBACK`` is the §6 ablation of the latter: it keeps
    the utility machinery and every patch-level observable, and withholds
    verification outcomes only. ``ADAPTIVE_EGAR_DYNAMIC`` is EGAR with a
    dynamic cost weight: the same priors and limits, with the price of a model
    call rising as the budget is consumed (``1 + alpha · consumed``). They are
    peers, so §6's comparison is between real policies and not between a policy
    and its own absence.
    """

    FIXED_SINGLE = "fixed_single"  # one pass, no escalation, no repair
    ADAPTIVE = "adaptive"  # verification-guided escalation/repair/stop
    ADAPTIVE_EGAR = "adaptive_egar"  # evidence-guided utility selection
    ADAPTIVE_NO_FEEDBACK = "adaptive_no_feedback"  # EGAR without verification feedback
    ADAPTIVE_EGAR_DYNAMIC = "adaptive_egar_dynamic"  # EGAR with a dynamic cost weight


class ActionType(StrEnum):
    """The action space; every controller decision resolves to exactly one."""

    RETRIEVE = "RETRIEVE"
    PLAN = "PLAN"
    EDIT = "EDIT"
    TEST = "TEST"
    REPAIR = "REPAIR"
    ESCALATE = "ESCALATE"
    STOP = "STOP"


class StepKind(StrEnum):
    """What a planned step asks the pipeline to do."""

    LOCATE = "locate"  # find the code that must change
    IMPLEMENT = "implement"  # produce a patch
    VERIFY = "verify"  # run a check


# The same three verbs as ``StepKind``, spelled as the JSON a model sends.
# ``StrictModel`` refuses to coerce ``"implement"`` into an enum member — which is
# exactly what strict mode is for — so model-facing schemas use these literals and
# the planner converts once, explicitly. A test pins the two spellings together,
# because a silent drift here would make every plan fail validation.
StepKindValue = Literal["locate", "implement", "verify"]


class StepStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    EXHAUSTED = "exhausted"  # attempts used up without a verified result
    STOPPED = "stopped"  # terminated by budget or policy


class VerificationOutcome(StrEnum):
    """Every way a patch can fail to be accepted, distinguishable on purpose.

    Distinct outcomes exist so the controller can react differently to each;
    collapsing them into a boolean "passed" is what makes feedback-driven
    repair degenerate into blind retrying.
    """

    PASSED = "passed"
    REGRESSION_FAILED = "regression_failed"
    ACCEPTANCE_FAILED = "acceptance_failed"
    SCOPE_VIOLATION = "scope_violation"
    VERIFIER_TAMPERED = "verifier_tampered"  # tests/data/verifier/lockfile changed
    INCONCLUSIVE = "inconclusive"  # could not be decided - never a pass
    EXECUTION_ERROR = "execution_error"
    BUDGET_EXHAUSTED = "budget_exhausted"
    # Not verdicts of a patch but states of the pipeline: there is no patch yet.
    # They live in the same vocabulary because the controller routes on exactly
    # this: "the text was not found" and "the edit was refused" call for different
    # next actions, and collapsing them into a generic failure would lose that.
    EDIT_FAILED = "edit_failed"  # find text missing or ambiguous
    EDIT_REFUSED = "edit_refused"  # boundary or scope policy refused the edit
    # "The patch is in the workspace" is not "the patch works". Keeping these
    # separate is what stops a successful write from being read as a passing
    # verification — the distinction the whole verification layer exists for.
    EDIT_APPLIED = "edit_applied"  # applied, not yet verified


class EvidenceKind(StrEnum):
    """Adapted from ReasonFlow's EvidenceStatus; ``unknown`` is a first-class
    outcome, not a failure to be papered over with prose."""

    VERIFIED_FACT = "verified_fact"
    INFERENCE = "inference"
    UNKNOWN = "unknown"
    CONFLICT = "conflict"


class Budget(AgentModel):
    """Hard ceilings for one run. Ceilings, not targets: the controller may
    spend less, and ``snapshot()`` reports what it actually spent."""

    max_model_calls: int = Field(default=12, ge=0)
    max_tokens: int = Field(default=120_000, ge=0)
    max_wall_seconds: float = Field(default=300.0, gt=0)
    max_test_runs: int = Field(default=8, ge=0)
    max_edits: int = Field(default=6, ge=0)

    used_model_calls: int = Field(default=0, ge=0)
    used_tokens: int = Field(default=0, ge=0)
    used_test_runs: int = Field(default=0, ge=0)
    used_edits: int = Field(default=0, ge=0)
    started_at_monotonic: float = Field(default_factory=time.monotonic)

    # Admissions are check-then-act, so they run under this lock: an independent
    # audit admitted 20 of 20 concurrent callers against ``max_model_calls=1``.
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # Calls admitted but not yet reconciled against the provider's own count.
    _reserved_calls: int = PrivateAttr(default=0)

    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_at_monotonic)

    def remaining_model_calls(self) -> int:
        return max(0, self.max_model_calls - self.used_model_calls)

    def remaining_tokens(self) -> int:
        return max(0, self.max_tokens - self.used_tokens)

    def remaining_test_runs(self) -> int:
        return max(0, self.max_test_runs - self.used_test_runs)

    def remaining_edits(self) -> int:
        return max(0, self.max_edits - self.used_edits)

    def remaining_wall_seconds(self) -> float:
        return max(0.0, self.max_wall_seconds - self.elapsed_seconds())

    def is_exhausted(self) -> bool:
        """True when no further action of any kind is admissible.

        Every ceiling counts, test runs and edits included: a run whose edit
        ceiling is spent cannot produce another patch, so calling that "not
        exhausted" is how a controller keeps looping on a budget it has already
        consumed.
        """
        return (
            self.remaining_wall_seconds() <= 0
            or self.remaining_model_calls() == 0
            or self.remaining_tokens() == 0
            or self.remaining_test_runs() == 0
            or self.remaining_edits() == 0
        )

    def require_model_call(self, tokens: int = 0) -> None:
        """Admission control *before* the call; exhaustion can never be silent."""
        with self._lock:
            self._assert_model_budget()
            self.record_model_call(tokens)

    def record_model_call(self, tokens: int = 0) -> None:
        self.used_model_calls += 1
        self.used_tokens += max(0, int(tokens))

    def _assert_model_budget(self) -> None:
        """Caller holds the lock."""
        if self.remaining_model_calls() <= 0 or self.remaining_tokens() <= 0:
            raise BudgetExceeded("模型调用预算已耗尽，停止。")
        if self.remaining_wall_seconds() <= 0:
            raise BudgetExceeded("墙钟预算已耗尽，停止。", kind="wall")

    def require_model_budget(self) -> None:
        """Admit one model call and *reserve* it, atomically.

        The real cost is only known afterwards — the provider may have retried
        internally, and the engine may report no usage at all — so this reserves
        one call and :meth:`absorb_calls` reconciles the reservation against the
        provider's own measurement. Reserving rather than merely checking is what
        makes concurrent callers safe: a pure check admitted 20 of 20 callers
        against ``max_model_calls=1`` in an independent audit, because every
        thread read the same "one call remains".
        """
        with self._lock:
            self._assert_model_budget()
            self.used_model_calls += 1
            self._reserved_calls += 1

    def absorb_calls(self, metrics: "ProviderMetrics", before: Mapping[str, Any]) -> dict[str, int]:
        """Charge what the provider actually spent, measured as a delta.

        The unit is **billable exchanges**, not ``generate`` calls: a provider
        that answered two transient 503s before returning still made three
        requests, and a budget that silently rounded that down would be lying
        about the run. ``ProviderMetrics`` counts those retries via
        ``ProviderResponse.retries``; a provider that does not report them is
        undercounted, which is why ``usage.retries`` is recorded next to the
        number. Calls already reserved at admission are covered by that
        reservation; the provider's count is charged on top only when it
        exceeds it.

        Callers must not share one metrics object across threads: the delta is
        taken from the caller's own ``before`` snapshot, so two concurrent
        callers each charge the whole delta. That overcharges (and zeroes the
        other thread's reservation) but can never understate the spend.
        """
        after = metrics.snapshot()
        calls = max(
            0,
            int(after.get("billable_exchanges", after.get("model_calls", 0)))
            - int(before.get("billable_exchanges", before.get("model_calls", 0))),
        )
        tokens = max(0, int(after.get("total_tokens", 0)) - int(before.get("total_tokens", 0)))
        with self._lock:
            reserved = self._reserved_calls
            self._reserved_calls = 0
            self.used_model_calls += max(0, calls - reserved)
            self.used_tokens += tokens
        return {"model_calls": calls, "tokens": tokens}

    def require_test_run(self) -> None:
        with self._lock:
            if self.remaining_test_runs() <= 0:
                raise BudgetExceeded("测试运行预算已耗尽，停止。")
            if self.remaining_wall_seconds() <= 0:
                raise BudgetExceeded("墙钟预算已耗尽，停止。", kind="wall")
            self.used_test_runs += 1

    def require_edit(self) -> None:
        with self._lock:
            if self.remaining_edits() <= 0:
                raise BudgetExceeded("编辑预算已耗尽，停止。")
            self.used_edits += 1

    def snapshot(self) -> dict[str, Any]:
        # ``started_at_monotonic`` is included so a snapshot can be reconstructed
        # into a Budget without silently resetting the wall-clock origin — the
        # elapsed and remaining-wall numbers depend on it.
        return {
            "max_model_calls": self.max_model_calls,
            "used_model_calls": self.used_model_calls,
            "remaining_model_calls": self.remaining_model_calls(),
            "max_tokens": self.max_tokens,
            "used_tokens": self.used_tokens,
            "remaining_tokens": self.remaining_tokens(),
            "max_test_runs": self.max_test_runs,
            "used_test_runs": self.used_test_runs,
            "remaining_test_runs": self.remaining_test_runs(),
            "max_edits": self.max_edits,
            "used_edits": self.used_edits,
            "remaining_edits": self.remaining_edits(),
            "elapsed_seconds": round(self.elapsed_seconds(), 3),
            "max_wall_seconds": self.max_wall_seconds,
            "started_at_monotonic": self.started_at_monotonic,
        }


class AcceptanceCriterion(AgentModel):
    """A machine-checkable statement of "the feature works".

    ``check`` is an argv list, never a shell string: no quoting rules, no
    interpolation, nothing for the model to smuggle a second command into.
    """

    criterion_id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    check: list[str] = Field(min_length=1)
    timeout_seconds: float = Field(default=300.0, gt=0)
    # A criterion the model authored is weaker evidence than one the task
    # author supplied; the verifier records which is which.
    authored_by: str = "task"  # task | model
    # Whether this check's command and output may be quoted back to the model
    # as verification feedback. The author's acceptance criteria are the hidden
    # grader of a task: on failure the model may learn *that* a criterion did
    # not hold, but not what the criterion asserts — otherwise "independent
    # acceptance" is a test the agent can read. A criterion the model proposed
    # itself, and the repository's own suite (which is in the workspace anyway),
    # stay verbatim.
    disclosure: Literal["verbatim", "redacted"] = "verbatim"


class PlannedStep(AgentModel):
    step_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    kind: StepKind
    description: str = ""
    # Paths the step is expected to touch. Used to scope the patch and to make
    # "this edited something unrelated" a detectable event, not a judgement call.
    target_paths: list[str] = Field(default_factory=list)
    assigned_level: Level = Level.L1
    attempts: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=2, ge=1)
    status: StepStatus = StepStatus.PENDING


class Decision(AgentModel):
    """One controller decision, with the reason recorded for audit.

    ``reason`` is a fixed policy string, never model prose: the audit trail has
    to be trustworthy even when the model is not.
    """

    action: ActionType
    reason: str = Field(min_length=1)
    step_id: str | None = None
    new_level: Level | None = None
    should_continue: bool = False
    # The EGAR policies write their arithmetic here (gain, costs, utility, and
    # the runner-up) so the trajectory shows *why* the action won. Empty for the
    # routing policies, whose ``reason`` already is the whole justification.
    # Evidence, not model prose: it is computed from the state and the budget.
    rationale: str = ""
    # EGAR's full scoreboard for this decision: every candidate action in the
    # space with feasibility, gain, estimated cost share, utility and the basis
    # string — including the actions that were filtered out. Empty for the
    # routing policies, which do not score candidates.
    candidates: list[dict[str, Any]] = Field(default_factory=list)
