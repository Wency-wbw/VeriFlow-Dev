"""Task planning: a natural-language requirement becomes an executable plan.

Four things happen here, in this order:

1. **Requirement parsing.** Paths the requirement names explicitly are extracted
   lexically. Absolute paths and traversals are *dropped*, never quietly
   rewritten into something inside the repository — a planner that "fixes" a
   path is a planner that can be walked out of the repository.
2. **Decomposition.** The model proposes a step list under a strict local schema
   (``OutputContract``), so malformed output is repaired with the exact
   validation error instead of being interpreted loosely.
3. **Acceptance extraction.** Two lists, kept apart on purpose: the task author's
   criteria are the ground truth, and the model's proposals are marked
   ``authored_by="model"`` and never merged into them. The model does not get to
   define what counts as success, and it especially does not get to run arbitrary
   programs to prove it.
4. **Plan generation.** Step ids, scope and counts are assigned deterministically
   by this module, not taken from model output. A model that names its own step
   ``S99`` has not thereby created step ``S99``.

The fixed-strategy arm builds its plan with :func:`plan_single_step` — one
implement step, zero model calls, zero escalation — which is what makes
"adaptive beats fixed" a comparison rather than an assertion.
"""

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import Field

from optimind.agent.output_contract import (
    DEFAULT_MAX_ATTEMPTS,
    ProviderMetrics,
    generate_validated,
)
from optimind.coding_agent.repository import (
    ContextBudget,
    RepoIndex,
    build_index,
    select_context,
)
from optimind.coding_agent.types import (
    AcceptanceCriterion,
    AgentModel,
    Budget,
    ExecutionStrategy,
    Level,
    PlannedStep,
    StepKind,
    StepKindValue,
    StepStatus,
    VerificationOutcome,
)
from optimind.schema import StrictModel

# Programs a *model-authored* acceptance check may invoke. Everything else is
# refused and recorded. The task author's own checks are not subject to this
# list: they come from the benchmark harness, and they still run inside the
# sandbox (argv only, cwd-confined, no shell).
MODEL_CHECK_PROGRAMS = frozenset({"python", "python3", "pytest"})

# Longest-first so `.tsx` is not taken as `.ts` and `pyproject.toml` not as `.toml`.
_PATH_TOKEN = re.compile(
    r"(?:[\w.-]+/)*[\w.-]+\.(?:pyi|py|tsx|ts|jsx|mjs|js|go|rs|java|cpp|cc|h|c|"
    r"sh|toml|yaml|yml|json|md|txt|cfg|ini|lock|css|html)"
)
# A ``/`` that *starts* a path token (not preceded by an identifier character).
# ``tests/test_validator.py`` has its slash preceded by a letter and is fine;
# ``open('/etc/passwd')`` and ``cat /etc/passwd`` are not. Lexical evasion is
# possible — ``chr(47)`` builds a slash out of thin air — so this is a filter, not
# a boundary; the boundary is that a model-authored check can never on its own
# decide a run's verdict (see ``verification.py``).
_ABSOLUTE_PATH_IN_ARG = re.compile(r"(?<![\w.])/(?=\S)")
MAX_STEPS = 12


class TaskSpec(AgentModel):
    """One task in the evaluation set, with the author's own ground truth.

    ``repo``/``base_commit``/``license_note`` exist so a result can be traced
    back to a fixed version of a named repository with its licence recorded —
    a benchmark whose inputs cannot be re-obtained is not a benchmark.
    ``expected_outcome`` records what the task author believed should happen; the
    report compares it against what did happen, and a disagreement is reported
    rather than reconciled.
    """

    task_id: str = Field(min_length=1)
    requirement: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    base_commit: str = ""
    license_note: str = ""
    target_paths: list[str] = Field(default_factory=list)
    acceptance: list[AcceptanceCriterion] = Field(default_factory=list)
    regression_command: list[str] = Field(default_factory=list)
    # Known failures on the base commit, counted by whoever wrote the task. When
    # absent, a failing suite is attributed to the patch — stated in the report,
    # not hidden, because a pre-existing failure blamed on the agent is exactly
    # the kind of number a benchmark must not quietly produce.
    baseline_failures: int | None = None
    # Known *skips* on the base commit, same provenance as the failures above.
    # A third-party suite skips platform-specific cases as a matter of course;
    # declaring that number is what lets "the suite still behaves as it did" be
    # checked, instead of every skip being read as someone silencing a test.
    baseline_skipped: int | None = None
    protected_paths: list[str] = Field(default_factory=list)
    expected_outcome: VerificationOutcome | None = None
    notes: str = ""


class Plan(AgentModel):
    """An executable plan, with the provenance of every part of it recorded."""

    task_id: str
    goal: str
    steps: list[PlannedStep]
    scope_paths: list[str]  # authoritative: the task author's, or the requirement's
    acceptance: list[AcceptanceCriterion]  # the author's, copied verbatim
    proposed_acceptance: list[AcceptanceCriterion]  # the model's, authored_by="model"
    rejected_hints: list[str]  # model-named paths/criteria that were refused
    strategy: ExecutionStrategy
    model_calls: int = 0

    def step(self, step_id: str) -> PlannedStep:
        for candidate in self.steps:
            if candidate.step_id == step_id:
                return candidate
        raise KeyError(step_id)


# --- model-facing schema ------------------------------------------------------
# Strict on the model side: the engine may not send ``"3"`` where an integer is
# declared, because coercion would hide a model that cannot follow the schema at
# all. These mirror the ``PLAN_SCHEMA`` mapping below field for field.


class ModelCriterion(StrictModel):
    description: str
    check: list[str]


class ModelStep(StrictModel):
    title: str
    kind: StepKindValue  # literal, not the enum: strict mode will not coerce
    target_paths: list[str]
    description: str


class ModelPlan(StrictModel):
    goal: str
    steps: list[ModelStep] = Field(min_length=1)
    acceptance: list[ModelCriterion]


def _criterion_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "description": {"type": "string", "description": "该验收条件在测什么"},
            "check": {
                "type": "array",
                "items": {"type": "string"},
                "description": "可直接执行的 argv 数组（首项为程序名），不是 shell 字符串",
            },
        },
        "required": ["description", "check"],
        "additionalProperties": False,
    }


PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "goal": {"type": "string", "description": "用一句话复述需求目标"},
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "kind": {"type": "string", "enum": [kind.value for kind in StepKind]},
                    "target_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "该步骤预计改动的仓库相对路径",
                    },
                    "description": {"type": "string"},
                },
                "required": ["title", "kind", "target_paths", "description"],
                "additionalProperties": False,
            },
        },
        "acceptance": {"type": "array", "items": _criterion_schema()},
    },
    "required": ["goal", "steps", "acceptance"],
    "additionalProperties": False,
}

PLAN_SYSTEM_PROMPT = (
    "你是仓库级开发智能体，负责把一条自然语言需求拆成可执行步骤。"
    "只依据给定的仓库结构与代码片段作答，不要假设未提供的内容。"
    "步骤要少而具体，target_paths 必须是仓库内相对路径。"
    "如果需求无法在不越界的前提下完成，把这一点写进 goal，不要编造步骤。"
    "acceptance 只写你能用一条 argv 命令直接判定的条件，不要写主观描述。"
    "如果给出了上一版计划的验证反馈，新计划必须针对反馈改变做法，不要原样重复已失败的步骤。"
)


# --- deterministic half -------------------------------------------------------


def named_paths(text: str) -> list[str]:
    """Repository-relative paths the text names, in order, deduplicated.

    Absolute paths and traversals are dropped rather than normalised: a
    requirement naming ``/etc/passwd`` must not become ``etc/passwd`` inside the
    repository and then be treated as a legitimate target.
    """
    found: list[str] = []
    for match in _PATH_TOKEN.finditer(text):
        token = match.group(0).strip()
        if token.startswith("/") or token.startswith("~") or ".." in token:
            continue
        if token not in found:
            found.append(token)
    return found


def scope_of(task: TaskSpec) -> list[str]:
    """The author's declared scope, else the paths the requirement names."""
    declared = [path.strip() for path in task.target_paths if path.strip()]
    return declared if declared else named_paths(task.requirement)


def within_scope(path: str, scope: list[str]) -> bool:
    """Prefix-based containment. An empty scope means "undeclared", not "anywhere"."""
    if not scope:
        return False
    return any(path == entry or path.startswith(entry.rstrip("/") + "/") for entry in scope)


def check_is_runnable(argv: list[str]) -> tuple[bool, str]:
    """Model-authored checks must be a plain argv of allow-listed programs.

    No shell string, no absolute or parent-relative argument, and no absolute path
    embedded inside an argument (``open('/etc/passwd')`` is refused just as
    ``['cat', '/etc/passwd']`` is). The reason is returned so a refusal becomes
    evidence rather than a silent drop.

    ``python -c`` is allowed, which does permit arbitrary code *inside the
    disposable worktree*. That is deliberate and bounded: the worktree is thrown
    away after the run, so the blast radius is a directory nobody keeps.
    """
    if not argv:
        return False, "空 argv"
    program = argv[0]
    # Bare name only: ``/tmp/evil/python`` has the basename of a permitted program
    # and the body of something else, so a path here is refused outright rather
    # than resolved.
    if "/" in program:
        return False, f"程序必须是裸名称，不接受路径：{program}"
    if program not in MODEL_CHECK_PROGRAMS:
        return False, f"程序不在允许列表：{argv[0]}"
    for argument in argv[1:]:
        if ".." in argument:
            return False, f"参数越界：{argument}"
        if _ABSOLUTE_PATH_IN_ARG.search(argument):
            return False, f"参数含绝对路径：{argument}"
    return True, ""


def initial_level_for(kind: StepKind) -> Level:
    """The starting effort level, before any verification feedback exists.

    Locating code is deterministic retrieval, so it starts at L0 — no model call
    at all. That L0 exists is what makes "escalate" a genuine decision rather
    than the only available move; the adaptive controller may still raise it once
    a retrieval attempt fails to find anything.
    """
    return Level.L0 if kind is StepKind.LOCATE else Level.L1


def plan_single_step(task: TaskSpec, *, strategy: ExecutionStrategy) -> Plan:
    """The fixed arm's plan: one step, no model call, no escalation.

    It is a *control*, not a degraded mode — deliberately the strongest thing a
    single non-adaptive pass can do, so the adaptive arm's advantage is measured
    against something real.
    """
    scope = scope_of(task)
    steps = [
        PlannedStep(
            step_id="S1",
            title="一次性实现需求",
            kind=StepKind.IMPLEMENT,
            description=task.requirement,
            target_paths=list(scope),
            max_attempts=1,
            status=StepStatus.PENDING,
        )
    ]
    return Plan(
        task_id=task.task_id,
        goal=task.requirement,
        steps=steps,
        scope_paths=scope,
        acceptance=[criterion.model_copy() for criterion in task.acceptance],
        proposed_acceptance=[],
        rejected_hints=[],
        strategy=strategy,
        model_calls=0,
    )


# --- model-facing half -------------------------------------------------------


def repository_summary(index: RepoIndex, *, limit: int = 40) -> str:
    """A compact, factual view of the repository: facts only, no speculation."""
    languages = ", ".join(f"{name}:{count}" for name, count in index.languages.items())
    lines = [
        f"仓库根：{Path(index.root).name}",
        f"索引：{len(index.files)} 个文本文件，{len(index.symbols)} 个符号",
        f"语言分布：{languages or '未知'}",
        f"git：分支={index.git.branch or '未知'} HEAD={index.git.head[:12] or '未知'}",
    ]
    if index.git.dirty_paths:
        lines.append(f"工作区已有改动 {len(index.git.dirty_paths)} 个文件")
    top = sorted(index.files, key=lambda entry: entry.path)[:limit]
    lines.append("文件示例：" + ", ".join(entry.path for entry in top))
    return "\n".join(lines)


def build_plan_messages(
    task: TaskSpec,
    *,
    index: RepoIndex,
    chunks: list[Any],
    scope: list[str],
    evidence: Sequence[str] = (),
    previous_steps: Sequence[Any] = (),
) -> list[dict]:
    """Planning prompt: requirement, declared scope, structure, and code context.

    For an in-loop re-plan, ``evidence`` carries the verification failure lines
    of the attempt that just failed (already redacted where the task says so) and
    ``previous_steps`` the steps of the plan that failed, so the new plan is
    asked to differ from the one that did not work.
    """
    context = "\n\n".join(
        f"### {chunk.path}:{chunk.start_line}-{chunk.end_line}\n{chunk.text}" for chunk in chunks
    )
    scope_line = ", ".join(scope) if scope else "（未声明，需从需求中判断）"
    user = (
        f"任务 ID：{task.task_id}\n"
        f"需求：{task.requirement}\n"
        f"允许改动的范围（不得越界）：{scope_line}\n\n"
        f"仓库概览：\n{repository_summary(index)}\n\n"
        f"相关代码片段：\n{context or '（未检索到相关片段）'}"
    )
    if previous_steps:
        listed = "\n".join(
            f"- {step.step_id} [{step.kind.value}] {step.title}"
            + (f" — {step.description[:160]}" if step.description else "")
            for step in previous_steps
        )
        user += f"\n\n上一版计划（已执行并失败，不要原样重复）：\n{listed}"
    if evidence:
        user += "\n\n上一版计划的验证反馈：\n" + "\n".join(f"- {line}" for line in evidence)
    return [
        {"role": "system", "content": PLAN_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def plan_from_model(
    task: TaskSpec,
    model_plan: ModelPlan,
    *,
    strategy: ExecutionStrategy,
    model_calls: int,
    step_prefix: str = "",
) -> Plan:
    """Convert model output into a plan, refusing what this module will not trust.

    ``step_prefix`` labels the steps of a re-plan (``R1-S1``, …) so the record can
    tell a step of the original plan from a step of a re-planned one with the same
    ordinal. The scope and the author's acceptance criteria are always copied from
    the *task*, never from the plan: a re-plan changes the decomposition and can
    change nothing about what may be edited or what is checked.
    """
    scope = scope_of(task)
    rejected: list[str] = []
    steps: list[PlannedStep] = []
    ids = [
        f"{step_prefix}S{position}"
        for position in range(1, min(len(model_plan.steps), MAX_STEPS) + 1)
    ]
    if len(model_plan.steps) > MAX_STEPS:
        rejected.append(
            f"模型给出 {len(model_plan.steps)} 步，超出上限 {MAX_STEPS}，只保留前 {MAX_STEPS} 步"
        )
    for step_id, step in zip(ids, model_plan.steps, strict=False):
        hints: list[str] = []
        for path in step.target_paths:
            candidate = path.strip()
            if not candidate or candidate.startswith("/") or ".." in candidate:
                rejected.append(f"{step_id}: 目标路径非法或越界，已忽略：{path!r}")
                continue
            hints.append(candidate)
        kind = StepKind(step.kind)  # the one place the literal becomes the enum
        steps.append(
            PlannedStep(
                step_id=step_id,
                title=step.title.strip()[:120] or f"步骤 {step_id}",
                kind=step.kind,
                description=step.description.strip(),
                target_paths=hints,
                assigned_level=initial_level_for(kind),
                status=StepStatus.PENDING,
            )
        )
    proposed: list[AcceptanceCriterion] = []
    for position, criterion in enumerate(model_plan.acceptance, start=1):
        runnable, reason = check_is_runnable(criterion.check)
        if not runnable:
            # The model's own index is recorded so a refusal can be traced back to
            # the output that caused it.
            rejected.append(
                f"模型第 {position} 条验收条件被拒绝（{reason}）：{criterion.description[:80]}"
            )
            continue
        proposed.append(
            AcceptanceCriterion(
                criterion_id=f"M{len(proposed) + 1}",
                description=criterion.description.strip()[:200],
                check=list(criterion.check),
                authored_by="model",
            )
        )
    return Plan(
        task_id=task.task_id,
        goal=model_plan.goal.strip()[:400],
        steps=steps,
        scope_paths=scope,
        acceptance=[criterion.model_copy() for criterion in task.acceptance],
        proposed_acceptance=proposed,
        rejected_hints=rejected,
        strategy=strategy,
        model_calls=model_calls,
    )


def parse_requirement(
    task: TaskSpec,
    *,
    provider: Any,
    index: RepoIndex | None = None,
    budget: Budget,
    metrics: ProviderMetrics | None = None,
    strategy: ExecutionStrategy = ExecutionStrategy.ADAPTIVE,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    context_budget: ContextBudget | None = None,
    evidence: Sequence[str] = (),
    previous_steps: Sequence[Any] = (),
    step_prefix: str = "",
) -> Plan:
    """Ask the model for a plan and turn it into an executable one.

    ``max_attempts`` counts *bounded repair* attempts inside
    ``generate_validated``; a plan that never validates raises
    ``OutputContractError``, which the runner records as a failed run rather than
    retrying forever. ``evidence`` / ``previous_steps`` / ``step_prefix`` are the
    in-loop re-plan inputs: the same call, with the failed plan and its
    verification feedback in the prompt and the returned steps labelled.
    """
    index = index if index is not None else build_index(task.repo)
    scope = scope_of(task)
    chunks = select_context(
        index,
        task.requirement,
        budget=context_budget or ContextBudget(),
        prefer_paths=scope,
    )
    metrics = metrics if metrics is not None else ProviderMetrics()
    budget.require_model_budget()
    before = metrics.snapshot()
    try:
        model_plan, response = generate_validated(
            provider,
            build_plan_messages(
                task,
                index=index,
                chunks=chunks,
                scope=scope,
                evidence=evidence,
                previous_steps=previous_steps,
            ),
            ModelPlan,
            schema=PLAN_SCHEMA,
            max_attempts=max_attempts,
            metrics=metrics,
        )
    finally:
        # Charged whether or not validation succeeded: the calls were really made.
        # Billing only successful output would let a model that always emits
        # garbage spend far past a ceiling the run is supposedly held to.
        budget.absorb_calls(metrics, before)
    return plan_from_model(
        task,
        model_plan,
        strategy=strategy,
        model_calls=response.model_calls,
        step_prefix=step_prefix,
    )


__all__ = [
    "MAX_STEPS",
    "MODEL_CHECK_PROGRAMS",
    "PLAN_SCHEMA",
    "PLAN_SYSTEM_PROMPT",
    "ModelCriterion",
    "ModelPlan",
    "ModelStep",
    "Plan",
    "TaskSpec",
    "build_plan_messages",
    "check_is_runnable",
    "named_paths",
    "parse_requirement",
    "plan_from_model",
    "plan_single_step",
    "repository_summary",
    "scope_of",
    "within_scope",
]
