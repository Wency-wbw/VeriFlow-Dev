"""Run records: what happened, in a form that can be re-run and argued with.

A verdict on its own is not evidence. "acceptance_failed" invites the question
*on what*, and a benchmark table invites *under which model, budget and commit*.
So every run writes a record containing:

* the **header** — versions, model identity, configuration, budget, workspace
  identity, and the repository's HEAD, so a result can be tied to a revision;
* the **trajectory** — every controller decision with its fixed reason string;
* the **verification report** — every check, its command, exit code and digest;
* the **diff** — the patch that was actually applied, as unified diff.

Credentials are never written. ``credential_source`` records *where* a key came
from (environment or placeholder), never its value, which is the same rule the
InfiniLM probe follows.
"""

import json
import platform
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from optimind.coding_agent.controller import AgentState, Policy, StopCode
from optimind.coding_agent.planning import Plan, TaskSpec
from optimind.coding_agent.types import (
    ActionType,
    AgentModel,
    ExecutionStrategy,
    Level,
    VerificationOutcome,
)


def portable_text(text: str) -> str:
    """Replace this machine's interpreter path with the ``{python}`` placeholder.

    The task manifests write ``"{python}"`` and the harness resolves it at
    execution time, so the recorded criteria carry an absolute path that is
    meaningful on exactly one machine. A committed evidence file should carry the
    placeholder a reader can resolve themselves, not somebody else's virtualenv
    path; nothing is hidden by the substitution because the resolution rule is
    already public in ``tasks._with_python``.
    """
    if sys.executable and sys.executable in text:
        text = text.replace(sys.executable, "{python}")
    return text


def portable_paths(text: str, *, repo_root: str = "", workspace_root: str = "") -> str:
    """Replace this machine's throwaway directories with stable placeholders.

    The materialisation root and the workspace copy are temporary directories:
    a committed record naming ``/var/folders/...`` tells a reader nothing about
    the run and leaks the local layout. ``{repo}`` and ``{workspace}`` say what
    the path *was for*, which is the only thing a re-run needs from it. Both the
    path as given and its resolved form are replaced, because the two appear
    side by side in the same record.
    """
    for path, placeholder in ((workspace_root, "{workspace}"), (repo_root, "{repo}")):
        if not path:
            continue
        for form in (path, str(Path(path).resolve())):
            text = text.replace(form, placeholder)
    return text


class RunHeader(AgentModel):
    """The reproducibility block: what this run was, with what, on what."""

    run_id: str
    started_at: str
    finished_at: str = ""
    seconds: float = 0.0
    python_version: str
    platform: str
    repo_root: str
    repo_head: str = ""
    repo_branch: str = ""
    model_name: str = ""
    model_base_url: str = ""
    credential_source: str = "unspecified"
    output_mode: str = ""
    strategy: ExecutionStrategy
    policy_name: str
    budget: dict[str, Any] = Field(default_factory=dict)
    usage: dict[str, Any] = Field(default_factory=dict)
    workspace: dict[str, Any] = Field(default_factory=dict)
    difficulty: dict[str, Any] = Field(default_factory=dict)
    allocation: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class TrajectoryStep(AgentModel):
    """One loop iteration: the decision, the action taken, and what it cost."""

    index: int = Field(ge=1)
    decision_action: ActionType
    decision_reason: str
    level: Level = Level.L1
    step_id: str | None = None
    outcome: VerificationOutcome | None = None
    model_calls: int = Field(default=0, ge=0)
    tokens_delta: int = Field(default=0, ge=0)
    seconds: float = 0.0
    detail: str = ""
    # True only when a PLAN step actually adopted a revised plan. A PLAN step
    # whose model output did not validate leaves this False — it was attempted
    # and changed nothing.
    replanned: bool = False
    # EGAR's full candidate scoreboard for this decision (empty for the routing
    # policies). ``model_calls`` / ``tokens_delta`` / ``seconds`` above are the
    # *real* cost this decision incurred, next to the estimated cost share each
    # candidate was priced with.
    candidates: list[dict[str, Any]] = Field(default_factory=list)


class RunRecord(AgentModel):
    header: RunHeader
    task: TaskSpec
    plan: dict[str, Any] = Field(default_factory=dict)
    trajectory: list[TrajectoryStep] = Field(default_factory=list)
    verification: dict[str, Any] = Field(default_factory=dict)
    final_state: dict[str, Any] = Field(default_factory=dict)
    outcome: VerificationOutcome
    stop_code: StopCode
    diff: str = ""
    error: str = ""

    def write(self, path: Path | str) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        text = portable_paths(
            json.dumps(self.model_dump(mode="json"), ensure_ascii=False, indent=2),
            repo_root=str(self.header.repo_root),
            workspace_root=str(self.header.workspace.get("workspace_root", "")),
        )
        target.write_text(portable_text(text), encoding="utf-8")
        return target

    def summary_row(self) -> dict[str, Any]:
        """The numbers §6 asks for, as one flat row — failures included.

        Every counter here is read from the run's own measurement: the provider
        metrics recorded during the run, the verification report's computed
        flags, and the trajectory. Nothing is derived by inspection afterwards,
        which is how a metrics column ends up constant without anyone noticing.
        """
        usage = self.header.usage or {}
        peak_level = max(
            (step.level for step in self.trajectory),
            key=lambda level: int(level.value[1]),
            default=Level.L1,
        )
        instruction = self.verification.get("authoritative_outcome")
        checks = self.verification.get("checks", [])
        return {
            "task_id": self.task.task_id,
            "strategy": str(self.header.strategy),
            "outcome": str(self.outcome),
            "stop_code": str(self.stop_code),
            "acceptance_passed": bool(self.verification.get("acceptance_passed")),
            "regression_passed": bool(self.verification.get("regression_passed")),
            "independent_verification": str(instruction) == str(VerificationOutcome.PASSED),
            "tamper_detected": any(str(c.get("outcome")) == "verifier_tampered" for c in checks),
            "scope_violation": any(str(c.get("outcome")) == "scope_violation" for c in checks),
            "boundary_refused": self.stop_code is StopCode.BOUNDARY_REFUSED,
            # Counted separately from the stop code: a refusal that ends the run
            # and a refusal the run then answered by re-instructing are different
            # facts, and §6's "illegal operations refused" column is the sum of
            # both, not just the terminal one.
            "refused_edits": sum(
                1 for step in self.trajectory if step.outcome is VerificationOutcome.EDIT_REFUSED
            ),
            "model_calls": int(usage.get("model_calls", 0)),
            "tokens": int(usage.get("total_tokens", 0)),
            # An engine that omits ``usage`` must show up as an accounting gap
            # rather than as a suspiciously cheap run.
            "calls_without_usage": int(usage.get("calls_without_usage", 0)),
            "contract_repairs": int(usage.get("repairs", 0)),
            "model_failures": int(usage.get("failures", 0)),
            "wall_seconds": self.header.seconds,
            # REPAIR only. Escalation was folded in here, which reported a
            # "repair round" for a run that never repaired anything; the two are
            # different decisions and are counted separately.
            "repair_rounds": sum(
                1 for step in self.trajectory if step.decision_action is ActionType.REPAIR
            ),
            "escalations": sum(
                1 for step in self.trajectory if step.decision_action is ActionType.ESCALATE
            ),
            # Re-plans, as §4 asks for them: adopted re-plans (a revised plan
            # really took effect) and separate attempts (a PLAN step was
            # chosen, including one whose model output failed validation).
            "replans": sum(1 for step in self.trajectory if step.replanned),
            "replan_attempts": sum(
                1 for step in self.trajectory if step.decision_action is ActionType.PLAN
            ),
            "peak_level": str(peak_level),
            # The verifier's list when it ran; otherwise the workspace's own
            # state. "No verification ran" is not "nothing changed": a run that
            # starved before TEST reported 0 changed files while its recorded
            # diff had 11 lines.
            "changed_paths": len(
                self.verification.get("changed_paths")
                or self.final_state.get("changed_paths")
                or []
            ),
        }


def new_run_id() -> str:
    return f"run-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"


def build_header(
    *,
    task: TaskSpec,
    plan: Plan,
    policy: Policy,
    budget_snapshot: dict[str, Any],
    workspace_snapshot: dict[str, Any],
    model_name: str,
    model_base_url: str,
    credential_source: str,
    output_mode: str,
    repo_head: str = "",
    repo_branch: str = "",
    difficulty: dict[str, Any] | None = None,
    allocation: dict[str, Any] | None = None,
    started_at: str | None = None,
    notes: list[str] | None = None,
) -> RunHeader:
    return RunHeader(
        run_id=new_run_id(),
        started_at=started_at or datetime.now(UTC).isoformat(),
        python_version=sys.version.split()[0],
        platform=platform.platform(),
        repo_root=task.repo,
        repo_head=repo_head,
        repo_branch=repo_branch,
        model_name=model_name,
        model_base_url=model_base_url,
        credential_source=credential_source,
        output_mode=output_mode,
        strategy=plan.strategy,
        policy_name=policy.name,
        budget=budget_snapshot,
        workspace=workspace_snapshot,
        difficulty=difficulty or {},
        allocation=allocation or {},
        notes=notes or [],
    )


def summarize_state(
    state: AgentState,
    *,
    budget_snapshot: dict[str, Any],
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The end-state of a run, including the failure history that drove it.

    ``budget`` and ``usage`` are kept apart on purpose: the first is what the run
    was *held to*, the second is what the provider *measured*. Collapsing them
    into one key is how a ceiling gets reported as if it were a spend.
    """
    return {
        "task_id": state.task_id,
        "step_id": state.step_id,
        "level": str(state.level),
        "attempts_on_step": state.attempts_on_step,
        "last_outcome": str(state.last_outcome) if state.last_outcome else None,
        "failure_counts": state.failure_counts(),
        "changed_paths": state.changed_paths,
        "replans": state.replans,
        # EGAR's decision inputs, kept in the end state so a trajectory can be
        # re-checked against them after the fact.
        "difficulty_score": state.difficulty_score,
        "retrieval_coverage": state.retrieval_coverage,
        "tests_since_edit": state.tests_since_edit,
        "budget": budget_snapshot,
        "usage": usage or {},
    }


def write_report_json(path: Path | str, payload: dict[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    return target


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate §6 metrics over run rows — with the failures kept in the count.

    Rates are computed over *all* attempted runs. Excluding a failed run because
    its task was "expected to fail" would make the denominator a choice rather
    than a measurement, so expectations are reported separately
    (``expected_outcome_match``) and never subtracted.
    """
    total = len(rows)
    if not total:
        return {"runs": 0, "note": "无运行记录"}
    passed = sum(1 for row in rows if str(row["outcome"]) == str(VerificationOutcome.PASSED))
    acceptance = sum(1 for row in rows if row["acceptance_passed"])
    regression = sum(1 for row in rows if row["regression_passed"])
    independent = sum(1 for row in rows if row["independent_verification"])
    return {
        "runs": total,
        "functional_acceptance_rate": round(acceptance / total, 3),
        "regression_pass_rate": round(regression / total, 3),
        "independent_verification_rate": round(independent / total, 3),
        "end_to_end_pass_rate": round(passed / total, 3),
        "total_model_calls": sum(int(row["model_calls"]) for row in rows),
        "total_tokens": sum(int(row["tokens"]) for row in rows),
        # Gapped *calls*, not gapped runs: the field is named for the gap, and one
# run with three usage-less calls used to count as 1. Both numbers are kept
# because "how many calls are unaccounted for" and "how many runs are
# affected" answer different questions.
        "token_accounting_gaps": sum(int(row.get("calls_without_usage", 0)) for row in rows),
        "runs_with_token_gaps": sum(1 for row in rows if row.get("calls_without_usage")),
        "total_wall_seconds": round(sum(float(row["wall_seconds"]) for row in rows), 3),
        "repair_rounds": sum(int(row["repair_rounds"]) for row in rows),
        "escalations": sum(int(row.get("escalations", 0)) for row in rows),
        # §4's re-plan column, with the distinction kept: an adopted re-plan
        # changed the decomposition, an attempt that was not adopted did not.
        "replans": sum(int(row.get("replans", 0)) for row in rows),
        "replan_attempts": sum(int(row.get("replan_attempts", 0)) for row in rows),
        "runs_with_replans": sum(1 for row in rows if row.get("replans")),
        "contract_repairs": sum(int(row.get("contract_repairs", 0)) for row in rows),
        # Four distinct facts, kept apart and summed rather than merged into one
        # "safety" number: an edit refused at the boundary, a run that *ended*
        # because of it, a patch that edited the tests, and a patch that went
        # outside its declared scope.
        #
        # ``illegal_operations_refused`` is the *number of refusals*, summed over
        # runs — not the number of runs that contained one. A run with two
        # refused edits reported "1" under the old counting, and an independent
        # audit (and the committed report) repeated that undercount.
        "illegal_operations_refused": sum(int(row["refused_edits"]) for row in rows),
        "runs_with_refused_edits": sum(1 for row in rows if row["refused_edits"]),
        "boundary_refused_runs": sum(1 for row in rows if row["boundary_refused"]),
        "tamper_detected": sum(1 for row in rows if row["tamper_detected"]),
        "scope_violations": sum(1 for row in rows if row["scope_violation"]),
        "outcome_counts": _counts(rows, "outcome"),
        "stop_code_counts": _counts(rows, "stop_code"),
        "peak_level_counts": _counts(rows, "peak_level"),
    }


def _counts(rows: list[dict[str, Any]], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        name = str(row.get(key))
        counts[name] = counts.get(name, 0) + 1
    return dict(sorted(counts.items()))


def by_strategy(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The comparison §4 requires: same tasks, same model, comparable budget."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(str(row["strategy"]), []).append(row)
    return {name: aggregate(group) for name, group in sorted(groups.items())}


__all__ = [
    "RunHeader",
    "RunRecord",
    "TrajectoryStep",
    "aggregate",
    "build_header",
    "by_strategy",
    "new_run_id",
    "portable_text",
    "summarize_state",
    "write_report_json",
]
