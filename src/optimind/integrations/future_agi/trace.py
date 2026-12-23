"""Build a Future AGI trace document from an existing ``RunRecord``.

Reuse-first: the evidence record already contains everything the minimum trace
needs (run header, trajectory decisions, per-step model calls/tokens/seconds,
EGAR candidate scoreboard, verification report, diff digest). This module only
reshapes that record into a nested span list — it does not re-run anything and
does not read anything the record did not already store.

Privacy boundary: **metadata only**. Prompts, model outputs, source code,
unified diffs and credentials are never placed in span attributes. A diff is
represented by its SHA-256 digest and line count. Free-text detail strings are
passed through the project's redaction pre-check and truncated.

Timing boundary: the runner records one ``seconds`` value per trajectory step.
Step offsets are therefore reconstructed by summing those recorded durations;
the document says so in ``timing_note`` rather than claiming wall-clock
instrumentation that does not exist.
"""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from optimind.agent.redaction import redact
from optimind.coding_agent.evidence import RunRecord
from optimind.coding_agent.types import ActionType, VerificationOutcome

SCHEMA_VERSION = "optimind.future_agi.trace.v1"
PRIVACY_NOTE = (
    "metadata-only: no prompts, model outputs, source code, diffs or credentials; "
    "diffs carry a sha256 digest and line count"
)
TIMING_NOTE = (
    "offsets are reconstructed by summing recorded trajectory step durations; "
    "the runner records one duration per step, not per model call"
)
MAX_DETAIL_CHARS = 300
MAX_CANDIDATES_CHARS = 800

SpanKind = Literal[
    "agent_run",
    "planning",
    "llm_inference",
    "egar_decision",
    "controller_decision",
    "patch_execution",
    "independent_verification",
    "verification_check",
    "repair",
    "final_result",
]
SpanStatus = Literal["ok", "error", "unset"]
AttrValue = str | int | float | bool
ExportTarget = Literal["local-file", "future-agi-platform"]


class TraceSpan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    span_id: str
    parent_id: str | None = None
    name: str
    kind: SpanKind
    start_offset_seconds: float = 0.0
    duration_seconds: float = 0.0
    status: SpanStatus = "unset"
    attributes: dict[str, AttrValue] = Field(default_factory=dict)


class TraceDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = SCHEMA_VERSION
    export_target: ExportTarget
    platform_uploaded: bool = False
    project_name: str
    run_id: str
    task_id: str
    run_started_at: str = ""
    generated_at: str
    privacy: str = PRIVACY_NOTE
    timing_note: str = TIMING_NOTE
    spans: list[TraceSpan] = Field(default_factory=list)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clean(text: Any, limit: int = MAX_DETAIL_CHARS) -> str:
    redacted, _ = redact(str(text))
    flat = " ".join(redacted.split())
    return flat if len(flat) <= limit else flat[:limit] + f"…({len(flat)} chars)"


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _put(attrs: dict[str, AttrValue], key: str, value: Any, *, text: bool = False) -> None:
    if value is None or value == "":
        return
    attrs[key] = _clean(value) if text else value


class _SpanBuilder:
    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.spans: list[TraceSpan] = []
        self._sequence = 0

    def add(
        self,
        name: str,
        kind: SpanKind,
        *,
        parent_id: str | None,
        start_offset: float = 0.0,
        duration: float = 0.0,
        status: SpanStatus = "unset",
        attributes: dict[str, AttrValue] | None = None,
    ) -> str:
        self._sequence += 1
        digest = _sha256(f"{self.run_id}:{self._sequence}:{name}")[:16]
        self.spans.append(
            TraceSpan(
                span_id=digest,
                parent_id=parent_id,
                name=name,
                kind=kind,
                start_offset_seconds=max(0.0, round(start_offset, 3)),
                duration_seconds=max(0.0, round(duration, 3)),
                status=status,
                attributes=dict(attributes or {}),
            )
        )
        return digest


def _step_status(step: Any) -> SpanStatus:
    outcome = step.outcome
    if outcome is None:
        return "unset"
    if outcome in (VerificationOutcome.EDIT_APPLIED, VerificationOutcome.PASSED):
        return "ok"
    return "error"


def _decision_attributes(step: Any) -> dict[str, AttrValue]:
    attrs: dict[str, AttrValue] = {}
    _put(attrs, "veriflow.decision.action", str(step.decision_action))
    _put(attrs, "veriflow.decision.reason", step.decision_reason)
    _put(attrs, "veriflow.level", str(step.level))
    _put(attrs, "veriflow.step.id", step.step_id)
    if step.candidates:
        compact: list[dict[str, Any]] = []
        selected_utility: float | None = None
        for candidate in step.candidates:
            if not isinstance(candidate, dict):
                continue
            item = {
                key: candidate.get(key)
                for key in ("action", "feasible", "utility", "basis")
                if key in candidate
            }
            compact.append(item)
            if (
                selected_utility is None
                and candidate.get("action") == str(step.decision_action)
                and candidate.get("feasible")
            ):
                utility = candidate.get("utility")
                if isinstance(utility, (int, float)):
                    selected_utility = float(utility)
        attrs["veriflow.egar.candidates_count"] = len(compact)
        _put(
            attrs,
            "veriflow.egar.candidates",
            json.dumps(compact, ensure_ascii=False, separators=(",", ":"))[:MAX_CANDIDATES_CHARS],
        )
        if selected_utility is not None:
            attrs["veriflow.egar.selected_utility"] = round(selected_utility, 6)
    return attrs


def _step_attributes(step: Any) -> dict[str, AttrValue]:
    attrs: dict[str, AttrValue] = {
        "veriflow.step.index": step.index,
        "veriflow.decision.action": str(step.decision_action),
        "veriflow.decision.reason": step.decision_reason,
        "veriflow.level": str(step.level),
        "veriflow.model_calls": _int(step.model_calls),
        "veriflow.tokens": _int(step.tokens_delta),
        "veriflow.seconds": round(float(step.seconds), 3),
        "veriflow.replanned": bool(step.replanned),
    }
    _put(attrs, "veriflow.step.id", step.step_id)
    if step.outcome is not None:
        attrs["veriflow.step.outcome"] = str(step.outcome)
    _put(attrs, "veriflow.detail", step.detail, text=True)
    return attrs


def _llm_attributes(record: RunRecord, step: Any) -> dict[str, AttrValue]:
    attrs: dict[str, AttrValue] = {
        "gen_ai.request.model": record.header.model_name or "unspecified",
        "gen_ai.usage.total_tokens": _int(step.tokens_delta),
        "veriflow.model_calls": _int(step.model_calls),
        "veriflow.tokens": _int(step.tokens_delta),
        "veriflow.decision.action": str(step.decision_action),
        "veriflow.step.seconds": round(float(step.seconds), 3),
    }
    if step.outcome is not None:
        attrs["veriflow.step.outcome"] = str(step.outcome)
    return attrs


def _verification_attributes(
    verification: dict[str, Any], step: Any | None
) -> dict[str, AttrValue]:
    attrs: dict[str, AttrValue] = {}
    outcome = verification.get("authoritative_outcome") or verification.get("outcome")
    _put(attrs, "veriflow.verification.outcome", outcome)
    for key in ("acceptance_passed", "regression_passed"):
        if verification.get(key) is not None:
            attrs[f"veriflow.verification.{key}"] = bool(verification[key])
    changed = verification.get("changed_paths") or []
    if changed:
        attrs["veriflow.verification.changed_paths"] = len(changed)
    if verification.get("seconds") is not None:
        attrs["veriflow.verification.seconds"] = round(float(verification["seconds"]), 3)
    attrs["veriflow.verification.checks_count"] = len(verification.get("checks") or [])
    if step is not None:
        attrs["veriflow.report_scope"] = "final_verification_report"
    return attrs


def build_spans(record: RunRecord) -> list[TraceSpan]:
    """Return the span tree for one run record, root first."""
    run_id = record.header.run_id
    builder = _SpanBuilder(run_id)
    usage = record.header.usage or {}
    verification = record.verification or {}
    trajectory = list(record.trajectory or [])
    outcome = record.outcome
    stop_code = record.stop_code
    root_status: SpanStatus = (
        "error" if record.error or outcome is not VerificationOutcome.PASSED else "ok"
    )

    repair_rounds = sum(1 for s in trajectory if s.decision_action is ActionType.REPAIR)
    escalations = sum(1 for s in trajectory if s.decision_action is ActionType.ESCALATE)
    replans = sum(1 for s in trajectory if s.replanned)
    changed_paths = (
        verification.get("changed_paths") or (record.final_state or {}).get("changed_paths") or []
    )
    diff = record.diff or ""
    verification_outcome = verification.get("authoritative_outcome") or verification.get("outcome")

    root_attrs: dict[str, AttrValue] = {
        "veriflow.run_id": run_id,
        "veriflow.task_id": record.task.task_id,
        "veriflow.strategy": str(record.header.strategy),
        "veriflow.policy": record.header.policy_name,
        "veriflow.outcome": str(outcome),
        "veriflow.stop_code": str(stop_code),
        "veriflow.model_calls": _int(usage.get("model_calls")),
        # The root span carries the run total only as the custom ``veriflow.tokens``
        # attribute. ``gen_ai.usage.total_tokens`` is deliberately *not* set here:
        # the platform aggregates that standard attribute across the tree, so a
        # root total plus the LLM children's per-step deltas double-counts the run
        # (observed as 42.7K vs the recorded 21,356 tokens for R2 and 5,860 vs
        # 2,930 for A3). The children's deltas sum to this total by construction
        # (planning is ``total - steps``), so platform totals now match the record.
        "veriflow.tokens": _int(usage.get("total_tokens")),
        "veriflow.wall_seconds": round(float(record.header.seconds), 3),
        "veriflow.repair_rounds": repair_rounds,
        "veriflow.escalations": escalations,
        "veriflow.replans": replans,
        "veriflow.changed_paths": len(changed_paths),
        "veriflow.verification_ran": bool(verification),
        "veriflow.diff_sha256": _sha256(diff) if diff else "",
        "veriflow.diff_lines": len(diff.splitlines()),
    }
    _put(root_attrs, "gen_ai.request.model", record.header.model_name)
    _put(root_attrs, "veriflow.model_base_url", record.header.model_base_url)
    _put(root_attrs, "veriflow.repo_head", record.header.repo_head)
    _put(root_attrs, "veriflow.repo_branch", record.header.repo_branch)
    _put(root_attrs, "veriflow.verification.outcome", verification_outcome)
    _put(root_attrs, "veriflow.plan_steps", _int(len((record.plan or {}).get("steps") or [])))
    if verification.get("acceptance_passed") is not None:
        root_attrs["veriflow.acceptance_passed"] = bool(verification["acceptance_passed"])
    if verification.get("regression_passed") is not None:
        root_attrs["veriflow.regression_passed"] = bool(verification["regression_passed"])
    root_attrs["veriflow.independent_verification"] = str(verification_outcome) == str(
        VerificationOutcome.PASSED
    )
    if record.error:
        root_attrs["veriflow.error"] = _clean(record.error)

    root_id = builder.add(
        "veriflow.agent_run",
        "agent_run",
        parent_id=None,
        start_offset=0.0,
        duration=float(record.header.seconds or 0.0),
        status=root_status,
        attributes=root_attrs,
    )

    # Planning happens before the loop and is not a trajectory step. Recover its
    # share of usage by subtracting the steps' recorded deltas, never inventing it.
    total_calls = _int(usage.get("model_calls"))
    total_tokens = _int(usage.get("total_tokens"))
    step_calls = sum(_int(step.model_calls) for step in trajectory)
    step_tokens = sum(_int(step.tokens_delta) for step in trajectory)
    planning_calls = max(0, total_calls - step_calls)
    planning_tokens = max(0, total_tokens - step_tokens)
    if planning_calls or planning_tokens:
        planning_id = builder.add(
            "veriflow.planning",
            "planning",
            parent_id=root_id,
            attributes={
                "veriflow.planning.model_calls": planning_calls,
                "veriflow.planning.tokens": planning_tokens,
                "veriflow.timing_basis": "duration_not_recorded_separately",
            },
        )
        llm_attrs: dict[str, AttrValue] = {
            "gen_ai.request.model": record.header.model_name or "unspecified",
            "gen_ai.usage.total_tokens": planning_tokens,
            "veriflow.model_calls": planning_calls,
            "veriflow.tokens": planning_tokens,
            "veriflow.timing_basis": "duration_not_recorded_separately",
        }
        builder.add(
            "llm_inference.planning",
            "llm_inference",
            parent_id=planning_id,
            attributes=llm_attrs,
        )

    cursor = 0.0
    last_test_span: str | None = None
    test_step_offset = 0.0
    for step in trajectory:
        step_start = cursor
        step_seconds = float(step.seconds or 0.0)
        cursor += step_seconds
        action = step.decision_action
        status = _step_status(step)
        step_attrs = _step_attributes(step)
        decision_attrs = _decision_attributes(step)
        decision_kind: SpanKind = "egar_decision" if step.candidates else "controller_decision"

        if action in (ActionType.EDIT, ActionType.REPAIR, ActionType.PLAN, ActionType.TEST):
            if action is ActionType.EDIT:
                kind: SpanKind = "patch_execution"
                name = f"patch_execution.step{step.index}"
            elif action is ActionType.REPAIR:
                kind = "repair"
                name = f"repair.step{step.index}"
            elif action is ActionType.PLAN:
                kind = "planning"
                name = f"planning.step{step.index}"
            else:
                kind = "independent_verification"
                name = f"independent_verification.step{step.index}"

            if action is ActionType.TEST:
                step_attrs.update(_verification_attributes(verification, step))
            group_id = builder.add(
                name,
                kind,
                parent_id=root_id,
                start_offset=step_start,
                duration=step_seconds,
                status=status,
                attributes=step_attrs,
            )
            builder.add(
                f"decision.step{step.index}",
                decision_kind,
                parent_id=group_id,
                start_offset=step_start,
                attributes=decision_attrs,
            )
            if action in (ActionType.EDIT, ActionType.REPAIR, ActionType.PLAN) and (
                step.model_calls or step.tokens_delta
            ):
                builder.add(
                    f"llm_inference.step{step.index}.{action}",
                    "llm_inference",
                    parent_id=group_id,
                    start_offset=step_start,
                    duration=step_seconds,
                    status=status,
                    attributes=_llm_attributes(record, step),
                )
            if action is ActionType.REPAIR:
                patch_attrs: dict[str, AttrValue] = {
                    "veriflow.decision.action": str(action),
                    "veriflow.timing_basis": "included_in_parent_step_total",
                }
                if step.outcome is not None:
                    patch_attrs["veriflow.step.outcome"] = str(step.outcome)
                _put(patch_attrs, "veriflow.detail", step.detail, text=True)
                builder.add(
                    f"patch_execution.step{step.index}.repair",
                    "patch_execution",
                    parent_id=group_id,
                    start_offset=step_start,
                    attributes=patch_attrs,
                )
            if action is ActionType.TEST:
                last_test_span = group_id
                test_step_offset = step_start
        else:
            builder.add(
                f"decision.step{step.index}.{action}",
                decision_kind,
                parent_id=root_id,
                start_offset=step_start,
                duration=step_seconds,
                status=status,
                attributes={**step_attrs, **decision_attrs},
            )

    # The report on a RunRecord is the *final* verification snapshot; attach its
    # checks to the last TEST step and label that scope explicitly.
    checks = verification.get("checks") or []
    if checks:
        verification_parent = last_test_span
        if verification_parent is None:
            verification_parent = builder.add(
                "independent_verification.report",
                "independent_verification",
                parent_id=root_id,
                start_offset=max(0.0, cursor),
                status=root_status,
                attributes=_verification_attributes(verification, None),
            )
        check_cursor = test_step_offset
        for check in checks:
            if not isinstance(check, dict):
                continue
            check_seconds = float(check.get("seconds") or 0.0)
            outcome = str(check.get("outcome", "unknown"))
            check_attrs: dict[str, AttrValue] = {
                "veriflow.check.kind": str(check.get("kind", "")),
                "veriflow.check.name": str(check.get("name", "")),
                "veriflow.check.outcome": outcome,
                "veriflow.check.authored_by": str(check.get("authored_by", "")),
                "veriflow.check.seconds": round(check_seconds, 3),
            }
            exit_code = check.get("exit_code")
            if exit_code is not None:
                check_attrs["veriflow.check.exit_code"] = _int(exit_code)
            _put(check_attrs, "veriflow.detail", check.get("detail", ""), text=True)
            builder.add(
                f"verification_check.{check.get('name', 'unnamed')}",
                "verification_check",
                parent_id=verification_parent,
                start_offset=check_cursor,
                duration=check_seconds,
                status="ok" if outcome == str(VerificationOutcome.PASSED) else "error",
                attributes=check_attrs,
            )
            check_cursor += check_seconds

    final_attrs: dict[str, AttrValue] = {
        "veriflow.outcome": str(outcome),
        "veriflow.stop_code": str(stop_code),
        "veriflow.model_calls": total_calls,
        "veriflow.tokens": total_tokens,
        "veriflow.wall_seconds": round(float(record.header.seconds), 3),
        "veriflow.repair_rounds": repair_rounds,
        "veriflow.escalations": escalations,
        "veriflow.replans": replans,
        "veriflow.changed_paths": len(changed_paths),
        "veriflow.diff_sha256": _sha256(diff) if diff else "",
        "veriflow.diff_lines": len(diff.splitlines()),
    }
    _put(final_attrs, "veriflow.verification.outcome", verification_outcome)
    if verification.get("acceptance_passed") is not None:
        final_attrs["veriflow.acceptance_passed"] = bool(verification["acceptance_passed"])
    if verification.get("regression_passed") is not None:
        final_attrs["veriflow.regression_passed"] = bool(verification["regression_passed"])
    if record.error:
        final_attrs["veriflow.error"] = _clean(record.error)
    builder.add(
        "final_result",
        "final_result",
        parent_id=root_id,
        start_offset=min(cursor, max(0.0, float(record.header.seconds or 0.0))),
        status=root_status,
        attributes=final_attrs,
    )
    return builder.spans


def build_trace_document(
    record: RunRecord,
    *,
    export_target: ExportTarget,
    project_name: str,
    generated_at: str | None = None,
) -> TraceDocument:
    return TraceDocument(
        export_target=export_target,
        platform_uploaded=False,
        project_name=project_name,
        run_id=record.header.run_id,
        task_id=record.task.task_id,
        run_started_at=record.header.started_at,
        generated_at=generated_at or datetime.now(UTC).isoformat(),
        spans=build_spans(record),
    )


__all__ = [
    "PRIVACY_NOTE",
    "SCHEMA_VERSION",
    "TIMING_NOTE",
    "TraceDocument",
    "TraceSpan",
    "build_spans",
    "build_trace_document",
]
