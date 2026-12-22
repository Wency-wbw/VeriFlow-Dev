"""End-to-end closed loop: plan, patch, verify, repair, stop, and record.

Each iteration is exactly one controller decision (§4's action space), so a
trajectory reads as a sequence of reasons rather than as a transcript:

    RETRIEVE  → build/refresh the index and select context under a char budget
    EDIT      → ask for a patch, apply it in the workspace
    REPAIR    → ask again, carrying the *verbatim* failure detail
    ESCALATE  → raise the reasoning level, then EDIT
    PLAN      → re-plan the current step, carrying the failure evidence; the
                adopted plan relabels the step and re-opens its attempt budget
                (EDIT is the run's initial-edit action only, so the next patch
                is a REPAIR; see the PLAN branch below for what adoption does
                *not* do)
    TEST      → run the independent verification
    STOP      → terminal, with a code

Properties this module is responsible for:

* **The budget admits before every spend.** ``Budget`` is the gate, so a run
  stops as ``BUDGET_EXHAUSTED`` rather than discovering the overrun afterwards.
* **Failure is fed back verbatim.** The feedback lines are the failing command,
  exit code and output digest from the report; the model is not asked to
  summarise its own failure, which is how a repair loop degenerates into retrying
  the fix it already tried.
* **Failure is an outcome, not an exception.** A run that never produces a
  passing patch still writes a complete record, with the diff it did produce and
  the reason it stopped.
* **An applied patch is not a passing one.** ``EDIT_APPLIED`` routes to ``TEST``
  unconditionally; nothing in this loop can end as a success without verification
  having run.
"""

import time
from datetime import UTC, datetime
from typing import Any

from optimind.agent.budget import BudgetExceeded
from optimind.agent.output_contract import OutputContractError, ProviderMetrics
from optimind.agent.provider import ProviderError
from optimind.coding_agent.controller import (
    ADAPTIVE_POLICY,
    FIXED_POLICY,
    AgentState,
    FailureRecord,
    Policy,
    StopCode,
    allocate_budget,
    decide,
    estimate_difficulty,
    stop_code_for,
)
from optimind.coding_agent.editing import (
    Workspace,
    apply_patch,
    build_patch_messages,
    outcome_for,
    request_patch,
)
from optimind.coding_agent.evidence import (
    RunRecord,
    TrajectoryStep,
    build_header,
    summarize_state,
)
from optimind.coding_agent.planning import (
    Plan,
    TaskSpec,
    parse_requirement,
    plan_single_step,
    scope_of,
)
from optimind.coding_agent.repository import (
    ContextBudget,
    RepoIndex,
    RetrievedChunk,
    build_index,
    git_state,
    select_context,
)
from optimind.coding_agent.types import (
    ActionType,
    Budget,
    ExecutionStrategy,
    Level,
    VerificationOutcome,
)
from optimind.coding_agent.verification import PROTECTED_BY_DEFAULT, CheckKind, verify

MAX_CONTEXT_CHARS = 24_000
LOOP_BOUND = 40  # a policy bug must not be able to spin forever


def _select_context(
    index: RepoIndex, requirement: str, prefer: list[str]
) -> tuple[list[RetrievedChunk], ContextBudget]:
    """Select context for one prompt, with a *fresh* selection budget.

    The budget is per-selection state, not per-run: reusing one object across
    two retrievals leaves it already spent, so the second retrieval "succeeds"
    while returning nothing. A retrieve that retrieves nothing is worse than a
    failure here — it looks like a decision, and the model is handed an empty
    context that the trace explains as a deliberate choice.
    """
    budget = ContextBudget(max_chars=MAX_CONTEXT_CHARS)
    return select_context(index, requirement, budget=budget, prefer_paths=prefer), budget


def _retrieval_coverage(chunks: Any, scope_paths: Any) -> float:
    """How much of the declared scope the selected context actually covers.

    Distinct in-scope paths divided by declared scope paths, capped at 1. With no
    declared scope there is nothing to cover, so 0.0 is reported — "unknown",
    not "complete", which is the honest reading for an unscoped task.
    """
    scope = list(scope_paths or [])
    if not scope:
        return 0.0
    covered = {chunk.path for chunk in chunks if chunk.path in scope}
    return min(1.0, len(covered) / len(scope))


def feedback_from(report: Any) -> list[str]:
    """Verbatim failure lines from the verification report.

    Verbatim on purpose: a model that re-summarises its own failure tends to restate
    the fix it already tried. The report has the exact command and exit code, so
    that is what goes back.
    """
    lines: list[str] = []
    for check in report.checks:
        if check.outcome is VerificationOutcome.PASSED:
            continue
        if check.kind is CheckKind.PROPOSED:
            continue
        if getattr(check, "disclosure", "verbatim") == "redacted":
            # The author's hidden acceptance criterion. The model is told that
            # it failed — the repair loop needs that much — but not the command
            # nor the captured output: quoting them would put the grader's
            # assertions in the model's context, and "independent acceptance"
            # would then be a test the agent has read.
            exit_note = f"，退出码 {check.exit_code}" if check.exit_code is not None else ""
            lines.append(
                f"[{check.kind}] {check.name}: {check.outcome}{exit_note} — "
                "作者验收条件未通过（命令与输出按任务设置不回显，disclosure=redacted）"
            )
            continue
        argv = " ".join(check.argv) if check.argv else "(无命令)"
        lines.append(
            f"[{check.kind}] {check.name}: {check.outcome} — {argv} -> {check.detail[:300]}"
        )
    if not lines:
        lines.append(f"整体判定 {report.outcome}，但无逐项失败信息")
    return lines


def _plan_for(
    task: TaskSpec,
    *,
    provider: Any,
    policy: Policy,
    budget: Budget,
    metrics: ProviderMetrics,
    index: Any,
    notes: list[str],
) -> Plan:
    if policy.strategy is ExecutionStrategy.FIXED_SINGLE:
        # One step, zero model calls: the control arm plans without asking.
        return plan_single_step(task, strategy=policy.strategy)
    try:
        # No selection budget is passed: ``parse_requirement`` selects its own
        # context, and handing it the run's (already spent) budget would give the
        # planner an empty prompt while looking like a deliberate choice.
        return parse_requirement(
            task,
            provider=provider,
            index=index,
            budget=budget,
            metrics=metrics,
            strategy=policy.strategy,
        )
    except BudgetExceeded as exhausted:
        # The budget was already spent before planning began. Degrading here —
        # rather than letting it escape as a crash — leaves the loop's first
        # decision to report BUDGET_EXHAUSTED, which is the true terminal state.
        notes.append(f"预算不足以规划（{exhausted}），降级为确定性单步计划：不进行任何模型调用。")
        return plan_single_step(task, strategy=policy.strategy)
    except OutputContractError as contract_error:
        # A model that cannot produce a schema-valid plan is a real finding, but it
        # is not a reason to abandon the task: the deterministic single-step plan
        # still lets the loop run, be verified and be recorded. The degradation is
        # written into the record, so a report can separate "planned badly" from
        # "made no attempt".
        notes.append(
            f"模型未能给出合法计划（{contract_error.code}），降级为确定性单步计划；"
            f"明细：{contract_error.detail[:200]}"
        )
        return plan_single_step(task, strategy=policy.strategy)


def run_task(
    task: TaskSpec,
    *,
    provider: Any,
    policy: Policy = ADAPTIVE_POLICY,
    budget: Budget | None = None,
    model_name: str = "",
    model_base_url: str = "",
    credential_source: str = "unspecified",
    output_mode: str = "",
    protected_paths: list[str] | None = None,
    regression_command: list[str] | None = None,
    regression_timeout: float = 600.0,
    allow_network: bool = False,
) -> RunRecord:
    """Run one task to a terminal state and return its record."""
    budget = budget if budget is not None else Budget()
    metrics = ProviderMetrics()
    protected = list(protected_paths or task.protected_paths or PROTECTED_BY_DEFAULT)
    regression = list(regression_command or task.regression_command)
    notes: list[str] = []
    started_at = time.monotonic()
    trajectory: list[TrajectoryStep] = []
    plan: Plan | None = None
    report: Any = None
    chunks: list[RetrievedChunk] = []
    context_budget = ContextBudget(max_chars=MAX_CONTEXT_CHARS)
    # Once an edit has landed, the chunks above describe text the workspace no
    # longer contains. A ``find`` string chosen from them cannot match, so the
    # repair would be asked to fix code it is not being shown.
    chunks_stale = False
    level = Level.L1
    workspace: Workspace | None = None
    header: Any = None
    error_text = ""
    stop = StopCode.UNRESOLVED
    final_outcome = VerificationOutcome.INCONCLUSIVE
    state: AgentState | None = None
    # The step currently in flight. If something raises out of the loop, the
    # step that paid for the failing call still gets a trajectory row: without
    # one, usage said 2 calls / 1 failure while the trajectory showed only
    # step 1, and the record disagreed with itself.
    step_index = 0
    decision: Any = None
    step_calls = 0
    calls_before = 0
    tokens_before = 0
    action_started = time.monotonic()
    detail = ""
    in_flight = False

    def record_interruption(reason_text: str) -> None:
        if not in_flight or state is None or decision is None:
            return
        now = metrics.snapshot()
        trajectory.append(
            TrajectoryStep(
                index=step_index,
                decision_action=decision.action,
                decision_reason=decision.reason,
                level=level,
                step_id=state.step_id,
                outcome=None,
                model_calls=step_calls or max(0, now["model_calls"] - calls_before),
                tokens_delta=max(0, now["total_tokens"] - tokens_before),
                seconds=round(time.monotonic() - action_started, 3),
                detail=f"{detail}｜中断：{reason_text}".lstrip("｜"),
                candidates=list(getattr(decision, "candidates", []) or []),
            )
        )

    try:
        workspace = Workspace(task.repo)
        if workspace.skipped_large:
            notes.append(
                f"工作区副本跳过 {len(workspace.skipped_large)} 个超过单文件上限的文件"
                f"（{', '.join(workspace.skipped_large[:3])} 等）；这些文件不参与改动比对"
            )
        index = build_index(workspace.root)
        scope_paths = scope_of(task)
        chunks, context_budget = _select_context(index, task.requirement, scope_paths)
        scoped_chunks = sum(1 for chunk in chunks if chunk.path in scope_paths)
        estimate = estimate_difficulty(
            task, index, retrieved_chunks=len(chunks), in_scope_chunks=scoped_chunks
        )
        # The fixed arm stays at L1: "no escalation" has to mean no escalation.
        level = estimate.level() if policy.allow_escalation else Level.L1
        plan = _plan_for(
            task,
            provider=provider,
            policy=policy,
            budget=budget,
            metrics=metrics,
            index=index,
            notes=notes,
        )
        allocation = allocate_budget(budget, plan, estimate)
        git = git_state(task.repo)
        header = build_header(
            task=task,
            plan=plan,
            policy=policy,
            budget_snapshot=budget.snapshot(),
            workspace_snapshot=workspace.snapshot(),
            model_name=model_name,
            model_base_url=model_base_url,
            credential_source=credential_source,
            output_mode=output_mode,
            repo_head=git.head,
            repo_branch=git.branch,
            difficulty=estimate.snapshot(),
            allocation=allocation.snapshot(),
            notes=notes,
        )
        first = plan.steps[0] if plan.steps else None
        state = AgentState(
            task_id=task.task_id,
            strategy=plan.strategy,
            requirement=task.requirement,
            repo_summary=f"{len(index.files)} 文件 / {len(index.symbols)} 符号",
            scope_paths=list(plan.scope_paths),
            step_id=first.step_id if first else None,
            step_kind=first.kind.value if first else "",
            level=level,
            context_chunks=len(chunks),
            context_chars_used=context_budget.used_chars,
            difficulty_score=estimate.score,
            retrieval_coverage=_retrieval_coverage(chunks, plan.scope_paths),
            budget=budget.snapshot(),
        )
        feedback: list[str] = []
        attempts = 0

        for step_index in range(1, LOOP_BOUND + 1):
            in_flight = False  # nothing is owed a row until this step starts
            decision = decide(state, policy=policy, budget=budget)
            in_flight = True
            calls_before = metrics.snapshot()["model_calls"]
            tokens_before = metrics.snapshot()["total_tokens"]
            action_started = time.monotonic()
            detail = ""
            outcome: VerificationOutcome | None = None
            step_calls = 0
            finished = False
            replanned = False

            if decision.action is ActionType.STOP:
                stop = stop_code_for(decision, state)
                finished = True
                detail = decision.reason

            elif decision.action is ActionType.RETRIEVE:
                index = build_index(workspace.root)
                chunks, context_budget = _select_context(index, task.requirement, state.scope_paths)
                chunks_stale = False
                state.context_chunks = len(chunks)
                state.context_chars_used = context_budget.used_chars
                state.retrieval_coverage = _retrieval_coverage(chunks, state.scope_paths)
                state.retrievals += 1
                detail = (
                    f"重建索引 {len(index.files)} 文件；选取 {len(chunks)} 段上下文"
                    f"（丢弃 {context_budget.dropped_chunks} 段）"
                )

            elif decision.action is ActionType.ESCALATE:
                if decision.new_level is not None:
                    level = decision.new_level
                    state.level = level
                detail = f"升级推理等级至 {level}"

            elif decision.action is ActionType.TEST:
                budget.require_test_run()
                # Counts *verifications since the patch changed*, which is the one
                # verification fact the feedback-free arm is allowed to see.
                state.tests_since_edit += 1
                report = verify(
                    workspace,
                    scope=state.scope_paths,
                    protected=protected,
                    regression_command=regression,
                    acceptance=plan.acceptance,
                    proposed=plan.proposed_acceptance,
                    baseline_failures=task.baseline_failures,
                    baseline_skipped=task.baseline_skipped,
                    regression_timeout=regression_timeout,
                    allow_network=allow_network,
                )
                outcome = report.outcome
                feedback = feedback_from(report)
                detail = f"验证判定 {outcome}（改动 {len(report.changed_paths)} 个文件）"

            elif decision.action is ActionType.PLAN:
                # The in-loop re-plan. Only EGAR's evidence gate offers PLAN
                # (a repeated repairable failure, the step's attempts spent, at
                # most ``policy.max_replans`` per run), so reaching this branch
                # means the evidence said the *plan* is the suspect. The
                # planner is called again with the failure lines and the failed
                # steps in the prompt; the declared scope and the author's
                # acceptance criteria are copied from the task by
                # ``plan_from_model``, so a re-plan cannot widen what may be
                # edited or what is checked.
                #
                # What adoption actually changes, and what it does not (read
                # off ``egar.assess``; the first live adoption is recorded in
                # evidence/repeats-real-R1-20261222T130705Z/run-2): the plan on
                # the record, ``state.step_id``/``step_kind``, and
                # ``attempts_on_step = 0`` — which is what re-opens REPAIR, since
                # EDIT requires ``outcome is None`` *and* no patch applied yet, so
                # after any successful patch the only patch action left is REPAIR.
                # The revised step's text does **not** reach the next patch
                # prompt (``build_patch_messages`` takes the requirement, scope,
                # chunks, feedback and level — not the plan), and the repeated-
                # failure count that drives the prior is not reset by adoption.
                previous = plan
                evidence_lines = [
                    (
                        f"步骤 {state.step_id} 的 {state.attempts_on_step} 次尝试后仍未通过："
                        f"{state.last_outcome}"
                        + (
                            f"（同一结果已重复 {state.repeated(state.last_outcome)} 次）"
                            if state.last_outcome is not None
                            else ""
                        )
                    ),
                    *feedback,
                ]
                try:
                    revised = parse_requirement(
                        task,
                        provider=provider,
                        index=index,
                        budget=budget,
                        metrics=metrics,
                        strategy=policy.strategy,
                        evidence=evidence_lines,
                        previous_steps=previous.steps if previous is not None else (),
                        step_prefix=f"R{state.replans + 1}-",
                    )
                except OutputContractError as contract_error:
                    # Not adopted: the previous plan stays, the step is marked
                    # as having spent its one re-plan attempt (so the loop cannot
                    # keep asking), and the run ends on the next decision.
                    state.replans_on_step += 1
                    notes.append(
                        f"重规划未通过校验（{contract_error.code}），保留原计划；"
                        f"{contract_error.detail[:200]}"
                    )
                    detail = (
                        f"重规划未通过校验（{contract_error.code}），保留原计划 "
                        f"{state.step_id}：{contract_error.detail[:200]}"
                    )
                else:
                    plan = revised
                    first_step = plan.steps[0] if plan.steps else None
                    old_step = state.step_id
                    state.step_id = first_step.step_id if first_step else old_step
                    state.step_kind = first_step.kind.value if first_step else state.step_kind
                    state.attempts_on_step = 0
                    state.replans_on_step = 0
                    state.replans += 1
                    attempts = 0
                    replanned = True
                    detail = (
                        f"重规划第 {state.replans} 次：{old_step} → {state.step_id}"
                        f"（新计划 {len(plan.steps)} 步，{len(plan.rejected_hints)} 条提示被拒绝）"
                    )

            else:  # EDIT / REPAIR mean "produce a patch"
                if budget.remaining_edits() <= 0:
                    # A budget stop, not a refused illegal operation. This branch
                    # is defensive — the controller pre-gates on the edit ceiling
                    # — but it used to record ``EDIT_REFUSED``, which the router
                    # read as "refused twice" and reported as ``boundary_refused``.
                    raise BudgetExceeded("编辑预算已耗尽，无法再生成补丁。")
                else:
                    if chunks_stale:
                        # Show the model the revision it is being asked to repair.
                        index = build_index(workspace.root)
                        chunks, context_budget = _select_context(
                            index, task.requirement, state.scope_paths
                        )
                        chunks_stale = False
                        state.context_chunks = len(chunks)
                        state.context_chars_used = context_budget.used_chars
                    messages = build_patch_messages(
                        requirement=task.requirement,
                        scope=state.scope_paths,
                        chunks=chunks,
                        feedback=feedback if decision.action is ActionType.REPAIR else [],
                        level=str(level),
                    )
                    try:
                        patch, step_calls = request_patch(
                            provider, messages, budget=budget, metrics=metrics
                        )
                    except OutputContractError as contract_error:
                        step_calls = len(contract_error.attempts)
                        outcome = VerificationOutcome.EDIT_FAILED
                        detail = (
                            f"补丁输出未通过本地校验：{contract_error.code} "
                            f"{contract_error.detail[:200]}"
                        )
                    else:
                        budget.require_edit()
                        results = apply_patch(workspace, patch, scope=state.scope_paths or None)
                        outcome = outcome_for(results)
                        chunks_stale = any(result.applied for result in results)
                        if chunks_stale:
                            # A changed file is unverified again until the next TEST.
                            state.tests_since_edit = 0
                        state.changed_paths = workspace.changed_paths()
                        state.patch_summary = patch.summary
                        refused = [r for r in results if not r.applied]
                        detail = f"{len(results) - len(refused)}/{len(results)} 条编辑生效" + (
                            "；" + "; ".join(f"{r.path}:{r.status}" for r in refused)[:300]
                            if refused
                            else ""
                        )

            tokens_spent = max(0, metrics.snapshot()["total_tokens"] - tokens_before)
            calls_spent = max(0, metrics.snapshot()["model_calls"] - calls_before)
            if step_calls == 0:
                step_calls = calls_spent
            if outcome is not None:
                state.last_outcome = outcome
                if outcome is not VerificationOutcome.EDIT_APPLIED:
                    attempts += 1
                    state.attempts_on_step = attempts
                    state.failures.append(
                        FailureRecord(
                            outcome=outcome, step_id=state.step_id, attempt=attempts, level=level
                        )
                    )
            state.budget = budget.snapshot()
            if decision.rationale:
                # EGAR's arithmetic travels with the step: the choice and the
                # numbers behind it stay together in the evidence.
                detail = f"{detail}｜{decision.rationale}" if detail else decision.rationale
            trajectory.append(
                TrajectoryStep(
                    index=step_index,
                    decision_action=decision.action,
                    decision_reason=decision.reason,
                    level=level,
                    step_id=state.step_id,
                    outcome=outcome,
                    model_calls=step_calls,
                    tokens_delta=tokens_spent,
                    seconds=round(time.monotonic() - action_started, 3),
                    detail=detail,
                    replanned=replanned,
                    candidates=list(getattr(decision, "candidates", []) or []),
                )
            )
            in_flight = False
            if finished:
                break
            if not decision.should_continue:
                stop = stop_code_for(decision, state)
                break
        else:
            stop = StopCode.POLICY_LIMIT
            notes.append(f"达到外层循环上限 {LOOP_BOUND}，强制终止")

        final_outcome = (
            report.outcome
            if report is not None
            else (state.last_outcome or VerificationOutcome.INCONCLUSIVE)
        )
    except BudgetExceeded as exhausted:
        # A budget that runs out *inside* the loop is still a budget stop. It was
        # previously swallowed by the generic handler and recorded as
        # ``execution_error``/``unresolved``, which reads like a crash.
        error_text = f"BudgetExceeded: {exhausted}"
        final_outcome = VerificationOutcome.BUDGET_EXHAUSTED
        # Same cause, and now the same code wherever it is caught: a wall-clock
        # expiry inside an admission used to be reported as ``budget_exhausted``
        # while the controller's own check reported ``wall_clock_exhausted``.
        stop = (
            StopCode.WALL_CLOCK_EXHAUSTED
            if getattr(exhausted, "kind", "") == "wall"
            else StopCode.BUDGET_EXHAUSTED
        )
        notes.append(f"预算在运行中耗尽，按预算终止处理：{exhausted}")
        record_interruption(f"预算耗尽：{exhausted}")
    except ProviderError as provider_error:
        # The model service failed, the harness did not. Keep that distinction in
        # the stop code so a report can say "the service refused" rather than
        # "the agent crashed"; a provider-side budget refusal is the one code
        # that maps back onto the budget stop.
        error_text = f"ProviderError({provider_error.code}): {provider_error.detail}"
        if provider_error.code == "BUDGET_EXHAUSTED":
            final_outcome = VerificationOutcome.BUDGET_EXHAUSTED
            stop = StopCode.BUDGET_EXHAUSTED
        else:
            final_outcome = VerificationOutcome.EXECUTION_ERROR
            stop = StopCode.PROVIDER_ERROR
        notes.append(f"模型服务调用失败，运行终止：{error_text}")
        record_interruption(f"模型服务失败：{provider_error.code}")
    except Exception as failure:  # a crash is an outcome, recorded as one
        error_text = f"{type(failure).__name__}: {failure}"
        final_outcome = VerificationOutcome.EXECUTION_ERROR
        stop = StopCode.UNRESOLVED
        notes.append(f"运行异常终止：{error_text}")
        record_interruption(error_text)

    elapsed = round(time.monotonic() - started_at, 3)
    if header is None:
        header = build_header(
            task=task,
            plan=plan or plan_single_step(task, strategy=policy.strategy),
            policy=policy,
            budget_snapshot=budget.snapshot(),
            workspace_snapshot=workspace.snapshot() if workspace else {},
            model_name=model_name,
            model_base_url=model_base_url,
            credential_source=credential_source,
            output_mode=output_mode,
            notes=notes,
        )
    verification_snapshot: dict[str, Any] = {}
    if report is not None:
        verification_snapshot = report.snapshot()
        verification_snapshot["authoritative_outcome"] = str(report.outcome)
    diff = ""
    if workspace is not None:
        diff = workspace.unified_diff()
        workspace.cleanup()
    return RunRecord(
        header=header.model_copy(
            update={
                "finished_at": datetime.now(UTC).isoformat(),
                "seconds": elapsed,
                "budget": budget.snapshot(),
                "usage": metrics.snapshot(),
                # ``notes`` is re-attached, not merely carried: the header is
                # built before the loop runs, and a list field is copied on
                # validation, so every note appended *during* the run — the
                # loop-bound one, and the terminal budget/provider notes — was
                # silently dropped from the record that has to explain the stop.
                "notes": list(notes),
            }
        ),
        task=task,
        plan=(
            plan.model_dump(mode="json", include={"goal", "steps", "scope_paths", "rejected_hints"})
            if plan is not None
            else {}
        ),
        trajectory=trajectory,
        verification=verification_snapshot,
        final_state=summarize_state(
            state, budget_snapshot=budget.snapshot(), usage=metrics.snapshot()
        )
        if state is not None
        else {"usage": metrics.snapshot(), "budget": budget.snapshot()},
        outcome=final_outcome,
        stop_code=stop,
        diff=diff,
        error=error_text,
    )


__all__ = ["FIXED_POLICY", "LOOP_BOUND", "MAX_CONTEXT_CHARS", "feedback_from", "run_task"]
