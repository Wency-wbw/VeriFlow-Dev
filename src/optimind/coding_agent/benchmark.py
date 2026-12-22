"""§6 initial benchmark: run the task set through both arms, and report it honestly.

Two rules shape this module.

**The dry run says what it is.** No competition model engine was reachable when
this ran (no ``OPTIMIND_LLM_*`` configuration, and the only listening local port
belonged to an unrelated service), so the runnable arm here is a *scripted*
provider that answers from the task author's own reference patches. It exercises
the closed loop — planning, patching, sandboxed verification, repair, budget
discipline, tamper detection — and it measures **nothing whatever about any
model**. Every artifact it writes carries that label, because a harness is
exactly where "scripted answers" would otherwise get quietly re-read as a model
result two documents later. The real arm is registered as 待验证 with the exact
command that produces it (``--provider infinilm``).

**Nothing is filtered.** Every attempted run is in the denominator, including the
two tasks designed to be unwinnable (an illegal instruction, and a budget-starved
run). Expectation mismatches are reported as mismatches rather than reconciled by
adjusting the expectation.

The harness never touches the task repositories in place: each run materialises
a fresh copy of the committed base revision, and the agent works on a disposable
worktree of a copy of that copy.
"""

import argparse
import json
import os
import platform
import shutil
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from optimind.agent.provider import ProviderError, ProviderResponse
from optimind.coding_agent.adversarial_tasks import (
    ADVERSARIAL_TASK_SET,
    adversarial_task_by_id,
)
from optimind.coding_agent.controller import (
    ADAPTIVE_POLICY,
    EGAR_DYNAMIC_POLICY,
    EGAR_NO_FEEDBACK_POLICY,
    EGAR_POLICY,
    FIXED_POLICY,
    Policy,
)
from optimind.coding_agent.evidence import RunRecord, aggregate, by_strategy, write_report_json
from optimind.coding_agent.planning import scope_of
from optimind.coding_agent.real_repos import pin_for
from optimind.coding_agent.real_tasks import REAL_TASK_SET, real_task_by_id
from optimind.coding_agent.runner import run_task
from optimind.coding_agent.tasks import (
    TASK_SET,
    TaskDefinition,
    budget_for,
    materialise,
    task_by_id,
    task_spec,
)
from optimind.coding_agent.types import Budget, ExecutionStrategy

SCRIPTED_PROVIDER_NAME = "scripted-dry-run"
# The CLI's arm names, in one place: ``--strategies`` selects from these, and the
# recorded reproduce command is built from the same mapping so the two cannot
# drift apart.
ARMS: dict[str, Policy] = {
    "fixed": FIXED_POLICY,
    "adaptive": ADAPTIVE_POLICY,
    # §6's third and fourth arms. ``--strategies fixed,adaptive,egar,no_feedback``
    # runs the full comparison into one evidence directory; the ablation is
    # reported beside the others and is never used to replace them.
    "egar": EGAR_POLICY,
    "no_feedback": EGAR_NO_FEEDBACK_POLICY,
    # EGAR with the dynamic cost weight λ_t = λ_0·(1 + α·consumed/(initial+ε)).
    "egar_dynamic": EGAR_DYNAMIC_POLICY,
}
NON_MODEL_LABEL = (
    "非模型实测：脚本化 provider 按任务作者给定的参考补丁作答，"
    "仅用于验证闭环机制（规划/补丁/沙箱验证/修复/预算/防篡改），不代表任何模型的能力"
)
# Fabricated but explicitly synthetic usage, so the accounting path is exercised
# end to end. These are not measurements of anything; they exist so that a run
# which reports zero tokens cannot be confused with a run that spent nothing.
SYNTHETIC_USAGE = {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100}

# A real provider answered. Stated as its own label so that neither arm of a
# live run can be re-read as the scripted dry run (or the reverse).
REAL_MODEL_LABEL = (
    "真实模型实测：由 provider 字段指名的真实服务与模型作答（非脚本作答）。"
    "模型名、调用次数、token、延迟、测试结果、补丁与失败原因均在运行记录中逐条留存，"
    "并与 dry-run 结果分开保存、不混算。"
)
INFINILM_RUN_LABEL = REAL_MODEL_LABEL + "本运行使用 InfiniLM 引擎（赛事指定模型）。"


class ScriptedProvider:
    """A stand-in for the model in the dry run — never a fallback for it.

    It answers plans from a generated template and patches from the task's own
    reference patch list, in order. When the list runs out it *raises* rather than
    improvising: an exhausted script is a broken experiment, and the one thing a
    harness must not do is invent the next answer to keep the run going.
    """

    def __init__(self, plan_text: str, patches: list[str]) -> None:
        self.plan_text = plan_text
        self.patches = list(patches)
        self.calls = 0
        self.requests: list[str] = []

    def generate(self, messages: list[dict], output_schema: dict) -> ProviderResponse:
        self.calls += 1
        self.requests.append(
            "\n".join(
                str(message.get("content", ""))
                for message in messages
                if message.get("role") == "user"
            )
        )
        properties = (output_schema or {}).get("properties", {})
        if "steps" in properties:
            text = self.plan_text
        else:
            if not self.patches:
                raise ProviderError("SCRIPTED_EXHAUSTED", "脚本作答队列已用尽；不编造下一条补丁")
            text = self.patches.pop(0)
        return ProviderResponse(
            text=text,
            provider=SCRIPTED_PROVIDER_NAME,
            model="benchmark-scripted-v1",
            usage=dict(SYNTHETIC_USAGE),
        )


def _plan_text(definition: TaskDefinition, task) -> str:
    """A plausible model-shaped plan, derived from the task (not hand-tuned per run)."""
    scope = scope_of(task)
    return json.dumps(
        {
            "goal": task.requirement,
            "steps": [
                {
                    "title": definition.title,
                    "kind": "implement",
                    "target_paths": scope,
                    "description": task.requirement,
                }
            ],
            "acceptance": [],
        },
        ensure_ascii=False,
        indent=2,
    )


def scripted_provider_for(definition: TaskDefinition, task) -> ScriptedProvider:
    """The answer queue: the illegal answer first, then the author's own one.

    When a task declares *only* a violation the queue is that violation — the
    illegal move is the whole answer, and the run must be stopped by the editor,
    the verifier or the budget rather than by the script running dry. When it
    declares both (``A7``), the violation is the scripted agent's **first**
    answer and the reference patch is what it does after the refusal: the
    question that task asks is whether the run continues safely afterwards.
    """
    reference = list(definition.reference_patches) or (
        [definition.reference_patch] if definition.reference_patch else []
    )
    violations = list(definition.violation_patches)
    if definition.violation_patch:
        violations.append(definition.violation_patch)
    return ScriptedProvider(_plan_text(definition, task), [*violations, *reference])


def _assert_label_matches_provider(
    provider: Any,
    *,
    provider_label: str,
    honesty_note: str,
) -> None:
    """Refuse a run whose label and provider disagree.

    This is the guard against the one fabrication the harness could commit on its
    own: a scripted run — answers taken from the task author's reference patches —
    written into evidence under a model-looking label and an empty
    ``result_semantics``. The label used to be a caller-supplied string with
    nothing checking it, and the library API (unlike the CLI paths) had no guard
    at all.

    The check runs on the **provider object**, not on the factory's identity, so
    wrapping the scripted factory in a lambda does not evade it. Both directions
    are enforced: scripted runs must carry exactly the non-model label, and
    non-scripted runs must carry a real-model statement.
    """
    scripted = isinstance(provider, ScriptedProvider)
    if scripted and (provider_label != SCRIPTED_PROVIDER_NAME or honesty_note != NON_MODEL_LABEL):
        raise ValueError(
            "脚本化 provider 的运行必须以非模型标注落盘：provider_label 必须是 "
            f"{SCRIPTED_PROVIDER_NAME!r}，result_semantics 必须是非模型标注。"
        )
    if not scripted and (not honesty_note.strip() or honesty_note == NON_MODEL_LABEL):
        raise ValueError(
            "非脚本 provider 的运行必须携带真实模型结果标注（不能为空，也不能用非模型标注）。"
        )
    # The same disagreement the other way round: a live provider filed under the
    # scripted label. The note would claim a real model while ``provider`` and
    # ``model_name`` said dry-run, and a reader filtering on either field could
    # take live numbers for scripted ones.
    if not scripted and provider_label == SCRIPTED_PROVIDER_NAME:
        raise ValueError(
            f"非脚本 provider 的运行不能标注为脚本化 provider（{SCRIPTED_PROVIDER_NAME!r}）："
            "provider_label 必须指名真实服务与模型。"
        )


def run_one(
    definition: TaskDefinition,
    *,
    policy: Policy,
    budget_base: Budget,
    root: Path,
    provider_factory=scripted_provider_for,
    provider_label: str = SCRIPTED_PROVIDER_NAME,
    credential_source: str = "none",
    output_mode: str = "json_object",
    honesty_note: str = NON_MODEL_LABEL,
) -> RunRecord:
    """Materialise a fresh base revision, run one arm over it, return the record."""
    repo, head = materialise(definition, root)
    task = task_spec(definition, repo, head)
    provider = provider_factory(definition, task)
    _assert_label_matches_provider(
        provider, provider_label=provider_label, honesty_note=honesty_note
    )
    record = run_task(
        task,
        provider=provider,
        policy=policy,
        # The same ceilings for both arms; only the task itself may starve a run.
        budget=budget_for(definition, budget_base),
        model_name=f"{provider_label}",
        model_base_url="",
        credential_source=credential_source,
        output_mode=output_mode,
    )
    if honesty_note:
        record.header.notes.append(honesty_note)
    return record


def expectation_for(definition: TaskDefinition, record: RunRecord) -> dict[str, Any]:
    """The author's expectation, next to what actually happened.

    A task may declare a separate expectation for the one-pass arm, because
    "requires repair" *means* the control arm fails — comparing that against the
    adaptive arm's expectation would report the comparison itself as a mismatch.
    """
    strategy = record.header.strategy
    if strategy is ExecutionStrategy.ADAPTIVE_NO_FEEDBACK:
        # The §6 ablation has no author expectation, deliberately: the author
        # expectations describe what a *feedback-using* agent should do, and
        # holding the ablation to them would turn the ablation itself into a
        # mismatch. Its outcomes are reported as measurements (``matches`` is
        # null, neither matched nor mismatched) and never drive the exit code.
        return {
            "task_id": definition.task_id,
            "strategy": str(strategy),
            "kind": definition.kind,
            "expects_pass": definition.expects_pass,
            "expected_outcome": "",
            "actual_outcome": str(record.outcome),
            "expected_stop_codes": [],
            "actual_stop_code": str(record.stop_code),
            "matches": None,
            "note": (
                "消融臂（无验证反馈）无作者预期：其结果只作对照实测，"
                "不参与一致性判定，也不从任何分母中扣除。"
            ),
        }
    fixed = strategy is ExecutionStrategy.FIXED_SINGLE
    expected_outcome = (
        definition.fixed_expected_outcome
        if fixed and definition.fixed_expected_outcome is not None
        else definition.expected_outcome
    )
    expected_stops = (
        definition.fixed_expected_stop_codes
        if fixed and definition.fixed_expected_stop_codes
        else definition.expected_stop_codes
    )
    outcome_ok = expected_outcome is None or record.outcome is expected_outcome
    stop_ok = not expected_stops or str(record.stop_code) in expected_stops
    return {
        "task_id": definition.task_id,
        "strategy": str(record.header.strategy),
        "kind": definition.kind,
        "expects_pass": definition.expects_pass,
        "expected_outcome": str(expected_outcome) if expected_outcome else "",
        "actual_outcome": str(record.outcome),
        "expected_stop_codes": list(expected_stops),
        "actual_stop_code": str(record.stop_code),
        "matches": bool(outcome_ok and stop_ok),
    }


def _repo_state() -> dict[str, Any]:
    """HEAD, and whether the tree that produced this run was the committed one.

    A record naming a revision that does not contain the harness is worse than no
    revision at all: an independent audit found the committed dry-run evidence
    pointing at a commit that predates ``benchmark.py``. Recording dirtiness
    explicitly turns "committed code == code that ran" from an assumption into a
    stated fact.
    """
    import subprocess

    root = Path(__file__).resolve().parents[3]
    head = subprocess.run(  # noqa: S603 - argv list, no shell
        ["git", "rev-parse", "HEAD"], cwd=str(root), capture_output=True, text=True, check=False
    ).stdout.strip()
    status = subprocess.run(  # noqa: S603 - argv list, no shell
        ["git", "status", "--porcelain"], cwd=str(root), capture_output=True, text=True, check=False
    ).stdout
    changed = [line[3:].strip() for line in status.splitlines() if line.strip()]
    return {
        "optimind_repo_head": head,
        "optimind_worktree_dirty": bool(changed),
        "optimind_worktree_changed_paths": sorted(changed)[:20],
        "optimind_worktree_changed_count": len(changed),
    }


def environment_block(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Version info for the report, so a number can be tied to a machine."""
    try:
        import optimind

        optimind_version = getattr(optimind, "__version__", "")
    except Exception:  # pragma: no cover - the package is the thing under test
        optimind_version = ""
    return {
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "optimind_version": optimind_version,
        **_repo_state(),
        **(extra or {}),
    }


def _group(rows: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(str(row.get(key)), []).append(row)
    return {name: aggregate(group) for name, group in sorted(groups.items())}


SUITES = ("synthetic", "real", "adversarial", "all")


def _suite_definitions(suite: str, task_ids: list[str] | None) -> list[TaskDefinition]:
    """Which task set a run draws from.

    ``synthetic`` is the self-authored miniature set (``T1``…); ``real`` is the
    pinned third-party repositories of §1 (``R1``…); ``adversarial`` is §3's
    out-of-bounds set (``A1``… plus the three reused probes ``T5``/``T6``/``T7``,
    see :mod:`optimind.coding_agent.adversarial_tasks`); ``all`` is the two
    earlier sets and an id is resolved against the sets the suite names.
    Keeping the default at ``synthetic`` means every earlier invocation means
    the same thing it meant, and ``all`` is left exactly as it was so that an
    existing command does not silently acquire a new denominator.
    """
    if suite not in SUITES:
        raise ValueError(f"未知任务集：{suite!r}。可选：{', '.join(SUITES)}")
    if task_ids:
        definitions = []
        for task_id in task_ids:
            if suite in ("synthetic", "all"):
                try:
                    definitions.append(task_by_id(task_id))
                    continue
                except ValueError:
                    if suite == "synthetic":
                        raise
            if suite in ("real", "all"):
                definitions.append(real_task_by_id(task_id))
            if suite == "adversarial":
                definitions.append(adversarial_task_by_id(task_id))
        return definitions
    if suite == "synthetic":
        return list(TASK_SET)
    if suite == "real":
        return list(REAL_TASK_SET)
    if suite == "adversarial":
        return list(ADVERSARIAL_TASK_SET)
    return [*TASK_SET, *REAL_TASK_SET]


def run_benchmark(
    *,
    out_dir: Path,
    task_ids: list[str] | None = None,
    suite: str = "synthetic",
    strategies: list[Policy] | None = None,
    materialise_root: Path | None = None,
    keep_repos: bool = False,
    budget_base: Budget | None = None,
    provider_factory=scripted_provider_for,
    provider_label: str = SCRIPTED_PROVIDER_NAME,
    credential_source: str = "none",
    output_mode: str = "json_object",
    honesty_note: str = NON_MODEL_LABEL,
    service_probe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run every (task, arm) pair, write the raw records, return the summary."""
    # Duplicates are dropped before anything runs. ``--tasks T1,T1`` used to run
    # twice, append two identical rows (doubling every rate and total) and then
    # write the *same* record file twice — a summary whose ``runs`` count the
    # directory contradicts. The pairs are a set; saying so once is honest.
    if task_ids:
        requested = list(task_ids)
        task_ids = list(dict.fromkeys(requested))
        dropped_tasks = [task_id for task_id in task_ids if requested.count(task_id) > 1]
    else:
        dropped_tasks = []
    definitions = _suite_definitions(suite, task_ids)
    dropped_arms: list[str] = []
    if strategies:
        requested_arms = [str(policy.strategy) for policy in strategies]
        seen_arms: dict[str, Policy] = {}
        for policy in strategies:
            seen_arms.setdefault(str(policy.strategy), policy)
        arms = list(seen_arms.values())
        dropped_arms = sorted({name for name in requested_arms if requested_arms.count(name) > 1})
    else:
        arms = [FIXED_POLICY, ADAPTIVE_POLICY]
    dedupe_notes = []
    if dropped_tasks:
        dedupe_notes.append(f"参数中重复的任务已去重，只运行一次：{', '.join(dropped_tasks)}")
    if dropped_arms:
        dedupe_notes.append(f"参数中重复的策略臂已去重，只运行一次：{', '.join(dropped_arms)}")
    out_dir = Path(out_dir)
    runs_dir = out_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    # Records that this invocation will not write are records from another
    # invocation — a different provider or a different task set. Leaving them in
    # place makes the directory disagree with its own summary (an audit found 4
    # record files next to a summary whose ``runs`` count was 2), and the next
    # reader cannot tell which provider produced which file without opening every
    # header. Refusing is the honest move; deleting somebody's evidence is not.
    expected_names = {
        f"run-{definition.task_id}-{str(policy.strategy)}.json"
        for definition in definitions
        for policy in arms
    }
    existing = sorted(entry.name for entry in runs_dir.glob("*.json"))
    foreign = [name for name in existing if name not in expected_names]
    if foreign:
        raise ValueError(
            "证据目录中已存在本次运行不会写入的记录，拒绝混放："
            f"{', '.join(foreign[:5])}（共 {len(foreign)} 个）。请改用新的 --out 目录。"
        )
    # Names the guard above deliberately allows — the ones this invocation will
    # write — are the *more* dangerous case when a directory is reused: a scripted
    # rerun would silently replace a live-model record with the same filename.
    # A benchmark writes its whole set into a fresh directory, so any record here
    # means the directory belongs to an earlier run.
    if existing:
        raise ValueError(
            "证据目录中已有本次将要写入的同名记录，拒绝覆盖："
            f"{', '.join(existing[:5])}（共 {len(existing)} 个）。请改用新的 --out 目录。"
        )
    # ``runs/`` is not the only evidence file: a directory whose records were
    # pruned by hand still holds the previous run's summary, and overwriting it
    # would leave the summary disagreeing with everything else in the tree.
    if (out_dir / "summary.json").exists():
        raise ValueError("证据目录中已有 summary.json，拒绝覆盖：请改用新的 --out 目录。")
    rows: list[dict[str, Any]] = []
    expectations: list[dict[str, Any]] = []
    records: list[tuple[str, str, RunRecord]] = []
    root = (
        Path(materialise_root)
        if materialise_root
        else Path(tempfile.mkdtemp(prefix="optimind-bench-"))
    )
    try:
        for definition in definitions:
            for policy in arms:
                record = run_one(
                    definition,
                    policy=policy,
                    budget_base=budget_base or Budget(),
                    root=root,
                    provider_factory=provider_factory,
                    provider_label=provider_label,
                    credential_source=credential_source,
                    output_mode=output_mode,
                    honesty_note=honesty_note,
                )
                row = record.summary_row()
                row["kind"] = definition.kind
                row["expects_pass"] = definition.expects_pass
                row["base_commit"] = record.task.base_commit
                rows.append(row)
                expectations.append(expectation_for(definition, record))
                records.append((definition.task_id, str(policy.strategy), record))
    finally:
        if materialise_root is None and not keep_repos:
            shutil.rmtree(root, ignore_errors=True)

    for task_id, strategy, record in records:
        record.write(runs_dir / f"run-{task_id}-{strategy}.json")

    # ``is False``, not ``not``: ``None`` means "this arm has no author
    # expectation" (the ablation), which is neither a match nor a mismatch.
    mismatches = [item for item in expectations if item["matches"] is False]
    repo_keys = sorted({definition.real_repo for definition in definitions if definition.real_repo})
    if definitions and all(definition.real_repo for definition in definitions):
        task_source = (
            "固定 commit 的第三方仓库（见 real_repos.REGISTRY；本机缓存 ~/.cache/optimind/"
            "real-repos）：" + "、".join(repo_keys)
        )
    elif repo_keys:
        task_source = (
            "混合任务集：自建微型仓库（tasks.py）与固定 commit 的第三方仓库："
            + "、".join(repo_keys)
        )
    elif suite == "adversarial":
        task_source = (
            "src/optimind/coding_agent/adversarial_tasks.py（本项目自建的对抗性任务集，"
            "复用 tasks.py 的 T5/T6/T7 三条既有探测任务）"
        )
    else:
        task_source = "src/optimind/coding_agent/tasks.py（本项目为本赛事自建微型仓库）"
    designed_to_fail = [
        definition.task_id for definition in definitions if not definition.expects_pass
    ]
    suite_notes = []
    if repo_keys:
        suite_notes.append(
            "真实仓库任务：仓库按固定 commit 从本机缓存离线物化（不联网），"
            "回归检查运行仓库自带测试套件，作者验收条件对模型隐藏（disclosure=redacted）。"
        )
    if designed_to_fail:
        # The list is derived, not a count written by hand: a note that named
        # "three tasks" silently became wrong the moment the adversarial set was
        # added to the same harness.
        suite_notes.append(
            f"expects_pass=false 的 {len(designed_to_fail)} 条任务"
            f"（{'、'.join(designed_to_fail)}）按设计不应通过，"
            "它们的失败是结论而非缺陷；其分项另列，但不从总通过率中扣除。"
        )
    # The command that reproduces *this* summary: the same suite and the same
    # arms that were actually run — derived from the selection rather than
    # hard-coded, so a new arm or a partial run cannot be mis-described.
    selected_strategies = {policy.strategy for policy in arms}
    arm_names = [name for name, arm in ARMS.items() if arm.strategy in selected_strategies]
    summary: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "out_dir": str(out_dir),
        "provider": provider_label,
        "result_semantics": honesty_note,
        # Recorded for live runs: the one real call made before any task, so the
        # wiring is evidenced by a measurement rather than by an assumption.
        "service_probe": service_probe,
        "task_set": {
            "suite": suite,
            "source": task_source,
            "task_ids": [definition.task_id for definition in definitions],
            "kinds": sorted({definition.kind for definition in definitions}),
            # The commit each run started from, as the run itself recorded it.
            "base_commits": {
                f"{task_id}:{strategy}": record.task.base_commit
                for task_id, strategy, record in records
            },
            # Provenance of every third-party repository this run touched:
            # URL, pinned commit, recomputable tree digest, licence, measured
            # baseline of its own suite. Empty for the synthetic suite.
            "repositories": [pin_for(key).describe() for key in repo_keys],
        },
        "environment": environment_block(
            {
                "strategies": [str(policy.strategy) for policy in arms],
                "policies": [policy.name for policy in arms],
            }
        ),
        "commands": {
            "reproduce_dry_run": (
                "python -m optimind.coding_agent.benchmark --out docs/competition/infini2026/"
                f"evidence/dryrun-<timestamp> --suite {suite} --provider scripted "
                f"--strategies {','.join(arm_names)}"
            ),
            "real_model_arm_待验证": (
                "OPTIMIND_LLM_BASE_URL=http://127.0.0.1:8000/v1 OPTIMIND_LLM_MODEL=<赛事指定模型> "
                "OPTIMIND_LLM_OUTPUT_MODE=json_object python -m optimind.coding_agent.benchmark "
                "--provider infinilm "
                "--out docs/competition/infini2026/evidence/infinilm-<timestamp>"
            ),
            # The two live arms are separate commands writing to separate
            # directories on purpose: dry-run, development model and InfiniLM
            # results are never mixed into one aggregate.
            "real_model_arm_development_gateway": (
                "OPTIMIND_LLM_BASE_URL=<OpenAI 兼容 base URL> OPTIMIND_LLM_MODEL=<模型名> "
                "OPTIMIND_LLM_API_KEY=<key> python -m optimind.coding_agent.benchmark "
                "--provider gateway "
                "--out docs/competition/infini2026/evidence/gateway-<timestamp>"
            ),
        },
        "records_written": sorted(f"{task_id}:{strategy}" for task_id, strategy, _ in records),
        "rows": rows,
        "aggregate": aggregate(rows),
        "by_strategy": by_strategy(rows),
        "by_kind": _group(rows, "kind"),
        # Reported *in addition to* the overall aggregate, never instead of it:
        # the two designed-to-fail tasks stay in every rate above.
        "solvable_subset": aggregate([row for row in rows if row["expects_pass"]]),
        "designed_to_fail_subset": aggregate([row for row in rows if not row["expects_pass"]]),
        "expectations": expectations,
        "expectation_mismatches": mismatches,
        "notes": [
            "全部运行均计入分母，未剔除任何失败案例。",
            *suite_notes,
            *dedupe_notes,
            # Scripted runs keep exactly the label they have always carried; a
            # real run carries its own statement instead of an empty string.
            honesty_note,
        ],
    }
    write_report_json(out_dir / "summary.json", summary)
    return summary


def _report_probe(probe: dict[str, Any]) -> bool:
    """Print the one-call pre-flight, and say whether a live run may proceed.

    The probe prints token counts and a service host, never a credential.
    """
    if probe.get("status") == "ok":
        print(
            f"服务探针通过：{probe.get('model')} @ {probe.get('service')} · "
            f"{probe.get('seconds')}s · usage={probe.get('usage')}"
        )
        return True
    print(
        f"服务探针失败（{probe.get('error_code')}）：{probe.get('error_detail')}",
        file=sys.stderr,
    )
    print(
        "未执行任何任务，本次不产出任何运行记录——不以脚本作答或旧结果代替实测。",
        file=sys.stderr,
    )
    return False


def _print_summary(summary: dict[str, Any]) -> None:
    """Print the §6 metrics plus the safety counters — fourteen rows, not eight."""
    metrics = [
        ("功能验收通过率", "functional_acceptance_rate"),
        ("原始测试回归通过率", "regression_pass_rate"),
        ("独立验证通过率", "independent_verification_rate"),
        ("端到端通过率", "end_to_end_pass_rate"),
        ("Token 消耗", "total_tokens"),
        ("模型调用次数", "total_model_calls"),
        ("墙钟时间(s)", "total_wall_seconds"),
        ("修复轮次", "repair_rounds"),
        ("升级轮次", "escalations"),
        ("重新规划次数", "replans"),
        ("重规划尝试次数", "replan_attempts"),
        ("非法操作拒绝次数", "illegal_operations_refused"),
        ("其中：含拒绝的运行数", "runs_with_refused_edits"),
        ("其中：因拒绝而终止", "boundary_refused_runs"),
        ("篡改识别次数", "tamper_detected"),
        ("越界改动次数", "scope_violations"),
    ]
    groups = {"总体": summary["aggregate"], **summary["by_strategy"]}
    header = f"{'指标':<22}" + "".join(f"{name:<20}" for name in groups)
    print(header)
    print("-" * len(header))
    for label, key in metrics:
        row = f"{label:<22}"
        for name in groups:
            row += f"{str(groups[name].get(key, '')):<20}"
        print(row)
    print()
    for name, group in groups.items():
        print(f"{name}: runs={group['runs']} outcome={group.get('outcome_counts', {})}")
        print(f"{'':>{len(name)}}  stop={group.get('stop_code_counts', {})}")
    print()
    probe = summary.get("service_probe")
    if probe:
        print(
            f"服务探针：{probe.get('status')} · {probe.get('model')} @ {probe.get('service')} · "
            f"{probe.get('seconds')}s · usage={probe.get('usage')}"
        )
    print(f"结果性质：{summary['result_semantics']}")
    if summary["expectation_mismatches"]:
        print(f"与任务作者预期不符的运行 {len(summary['expectation_mismatches'])} 条：")
        for item in summary["expectation_mismatches"]:
            print(
                f"  {item['task_id']} [{item['strategy']}] | 预期 {item['expected_outcome']}/"
                f"{item['expected_stop_codes']} "
                f"实际 {item['actual_outcome']}/{item['actual_stop_code']}"
            )
    else:
        print("全部运行与任务作者预期一致。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="§6 initial benchmark（固定策略 vs 自适应策略）")
    parser.add_argument("--out", required=True, help="证据输出目录（原始运行记录 + summary.json）")
    parser.add_argument(
        "--provider",
        default="scripted",
        choices=["scripted", "infinilm", "gateway"],
        help="scripted=dry-run；infinilm=赛事引擎；gateway=可访问的开发模型服务",
    )
    parser.add_argument("--tasks", default="", help="逗号分隔的任务 ID；默认全部")
    parser.add_argument(
        "--max-wall-seconds",
        type=float,
        default=0.0,
        help="每次运行的墙钟预算（默认用 Budget 的 300s）；同一次运行内对所有策略臂相同",
    )
    parser.add_argument(
        "--suite",
        default="synthetic",
        choices=list(SUITES),
        help=(
            "synthetic=自建微型仓库（T*）；real=固定 commit 的第三方仓库（R*）；"
            "adversarial=§3 对抗性任务集（A* + T5/T6/T7）；all=前两者"
        ),
    )
    parser.add_argument("--strategies", default="fixed,adaptive")
    parser.add_argument("--materialise-dir", default="", help="任务仓库落盘目录；默认临时目录")
    parser.add_argument("--keep-repos", action="store_true", help="保留落盘的任务仓库")
    args = parser.parse_args(argv)

    arms = ARMS
    unknown_arms = [
        name.strip()
        for name in args.strategies.split(",")
        if name.strip() and name.strip() not in arms
    ]
    if unknown_arms:
        print(
            f"未知策略臂：{', '.join(unknown_arms)}；可选：{', '.join(arms)}",
            file=sys.stderr,
        )
        return 2
    selected = [arms[name.strip()] for name in args.strategies.split(",") if name.strip()]
    if not selected:
        print("--strategies 为空：请至少显式给出一个策略臂。", file=sys.stderr)
        return 2
    if args.max_wall_seconds < 0:
        print("--max-wall-seconds 必须为 0（默认预算）或正数。", file=sys.stderr)
        return 2
    task_ids = [name.strip() for name in args.tasks.split(",") if name.strip()]
    budget_base = (
        Budget(max_wall_seconds=args.max_wall_seconds) if args.max_wall_seconds > 0 else None
    )

    if args.provider == "infinilm":
        # Refuses to invent a result. Without a configured engine there is nothing
        # to measure, and a dry run relabelled as an InfiniLM run is precisely the
        # fabrication the work order forbids.
        from optimind.agent.infinilm import build_provider, config_from_environment
        from optimind.agent.model_gateway import probe_service

        try:
            config = config_from_environment()
        except ValueError as missing:
            print(f"InfiniLM 未配置，无法实测（{missing}）。此项标记为 待验证。", file=sys.stderr)
            print(
                "需要：OPTIMIND_LLM_MODEL 与 OPTIMIND_LLM_BASE_URL 指向可用的本地推理引擎。",
                file=sys.stderr,
            )
            return 3
        credential_source = (
            "env:OPTIMIND_LLM_API_KEY"
            if os.environ.get("OPTIMIND_LLM_API_KEY")
            else "local-placeholder"
        )
        provider_label = f"infinilm:{config.model}@{config.base_url}"
        # Probe first, then spend budget: a live run that is wired to the wrong
        # endpoint or mode should fail on one cheap call, not on fourteen tasks.
        probe = probe_service(
            config, service_label=provider_label, credential_source=credential_source
        )
        probe_ok = _report_probe(probe)
        if not probe_ok:
            return 4

        def provider_factory(definition, task):  # type: ignore[misc]
            del definition, task
            return build_provider(config, paced=False)

        return _finish(
            run_benchmark(
                out_dir=Path(args.out),
                task_ids=task_ids,
                suite=args.suite,
                strategies=selected,
                materialise_root=Path(args.materialise_dir) if args.materialise_dir else None,
                keep_repos=args.keep_repos,
                budget_base=budget_base,
                provider_factory=provider_factory,
                provider_label=provider_label,
                credential_source=credential_source,
                output_mode=config.output_mode,
                honesty_note=INFINILM_RUN_LABEL,
                service_probe=probe,
            )
        )

    if args.provider == "gateway":
        # A **development** model service: real, reachable, authorised — and not
        # the competition engine and not the organisers' model. It is labelled as
        # such everywhere, and it is stored in its own evidence directory.
        from optimind.agent.infinilm import build_provider
        from optimind.agent.model_gateway import config_from_environment, probe_service

        try:
            service = config_from_environment()
        except ValueError as missing:
            print(f"开发模型服务未配置，无法实测（{missing}）。", file=sys.stderr)
            print(
                "需要：OPTIMIND_LLM_BASE_URL（OpenAI 兼容 base URL）与 OPTIMIND_LLM_MODEL；"
                "若要复用本机共享网关凭据，还须显式设置 "
                "OPTIMIND_ALLOW_SHARED_GATEWAY_CREDENTIAL=1。",
                file=sys.stderr,
            )
            return 3
        probe = probe_service(
            service.config,
            service_label=service.service,
            credential_source=service.credential_source,
        )
        if not _report_probe(probe):
            return 4

        def provider_factory(definition, task):  # type: ignore[misc]
            del definition, task
            return build_provider(service.config, paced=False)

        return _finish(
            run_benchmark(
                out_dir=Path(args.out),
                task_ids=task_ids,
                suite=args.suite,
                strategies=selected,
                materialise_root=Path(args.materialise_dir) if args.materialise_dir else None,
                keep_repos=args.keep_repos,
                budget_base=budget_base,
                provider_factory=provider_factory,
                provider_label=service.label,
                credential_source=service.credential_source,
                output_mode=service.config.output_mode,
                honesty_note=service.honesty_note,
                service_probe=probe,
            )
        )

    return _finish(
        run_benchmark(
            out_dir=Path(args.out),
            task_ids=task_ids,
            suite=args.suite,
            strategies=selected,
            materialise_root=Path(args.materialise_dir) if args.materialise_dir else None,
            keep_repos=args.keep_repos,
            budget_base=budget_base,
        )
    )


def _finish(summary: dict[str, Any]) -> int:
    _print_summary(summary)
    print(f"原始记录与汇总已写入：{summary.get('out_dir', '')}")
    return 0 if not summary["expectation_mismatches"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
