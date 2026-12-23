"""Future AGI adapter: config gating, metadata-only spans, local vs platform export."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from optimind.coding_agent.evidence import RunRecord
from optimind.integrations.future_agi.cli import main as cli_main
from optimind.integrations.future_agi.config import (
    API_KEY_ENV,
    PROJECT_ENV,
    SECRET_KEY_ENV,
    TRACE_MODE_ENV,
    FutureAGIConfig,
    FutureAGIConfigError,
)
from optimind.integrations.future_agi.exporter import (
    FutureAGIExportError,
    emit_spans,
    export_to_platform,
    write_local_trace,
)
from optimind.integrations.future_agi.trace import (
    SCHEMA_VERSION,
    build_spans,
    build_trace_document,
)

REQUIRED_KINDS = {
    "agent_run",
    "llm_inference",
    "egar_decision",
    "patch_execution",
    "independent_verification",
    "repair",
    "final_result",
}


def _run_record_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "header": {
            "run_id": "run-fixture-1",
            "started_at": "2026-12-22T12:00:00+00:00",
            "finished_at": "2026-12-22T12:00:10+00:00",
            "seconds": 10.0,
            "python_version": "3.12.4",
            "platform": "test",
            "repo_root": "/tmp/repo",
            "repo_head": "abc123",
            "repo_branch": "main",
            "model_name": "fixture-model",
            "model_base_url": "https://example.invalid/v1",
            "credential_source": "env:OPTIMIND_LLM_API_KEY",
            "output_mode": "json_object",
            "strategy": "adaptive_egar",
            "policy_name": "adaptive_egar",
            "budget": {},
            "usage": {"model_calls": 4, "total_tokens": 1000},
        },
        "task": {"task_id": "T-fixture", "requirement": "Do the thing", "repo": "/tmp/repo"},
        "plan": {
            "goal": "g",
            "steps": [{"step_id": "S1", "title": "t", "kind": "implement"}],
            "scope_paths": ["x.py"],
            "rejected_hints": [],
        },
        "trajectory": [
            {
                "index": 1,
                "decision_action": "RETRIEVE",
                "decision_reason": "no_prior_attempt",
                "level": "L1",
                "step_id": "S1",
                "outcome": None,
                "model_calls": 0,
                "tokens_delta": 0,
                "seconds": 0.5,
                "detail": "indexed",
                "replanned": False,
                "candidates": [
                    {
                        "action": "RETRIEVE",
                        "feasible": True,
                        "gain": 0.6,
                        "utility": 0.59,
                        "basis": "no_prior_attempt",
                    }
                ],
            },
            {
                "index": 2,
                "decision_action": "EDIT",
                "decision_reason": "context_ready",
                "level": "L2",
                "step_id": "S1",
                "outcome": "edit_failed",
                "model_calls": 1,
                "tokens_delta": 300,
                "seconds": 2.0,
                "detail": "0/1 applied; leaked sk-ABCDEFGHIJKLMNOPQRST",
                "replanned": False,
                "candidates": [
                    {
                        "action": "EDIT",
                        "feasible": True,
                        "utility": 0.42,
                        "basis": "context_ready",
                    }
                ],
            },
            {
                "index": 3,
                "decision_action": "REPAIR",
                "decision_reason": "edit_failed",
                "level": "L2",
                "step_id": "S1",
                "outcome": "edit_applied",
                "model_calls": 1,
                "tokens_delta": 300,
                "seconds": 2.0,
                "detail": "1/1 applied",
                "replanned": False,
                "candidates": [],
            },
            {
                "index": 4,
                "decision_action": "TEST",
                "decision_reason": "edit_applied",
                "level": "L2",
                "step_id": "S1",
                "outcome": "passed",
                "model_calls": 0,
                "tokens_delta": 0,
                "seconds": 1.0,
                "detail": "verification passed",
                "replanned": False,
                "candidates": [],
            },
            {
                "index": 5,
                "decision_action": "STOP",
                "decision_reason": "verified",
                "level": "L2",
                "step_id": "S1",
                "outcome": None,
                "model_calls": 0,
                "tokens_delta": 0,
                "seconds": 0.1,
                "detail": "verified",
                "replanned": False,
                "candidates": [],
            },
        ],
        "verification": {
            "outcome": "passed",
            "authoritative_outcome": "passed",
            "acceptance_passed": True,
            "regression_passed": True,
            "changed_paths": ["x.py"],
            "seconds": 0.9,
            "checks": [
                {
                    "kind": "acceptance",
                    "name": "c1",
                    "outcome": "passed",
                    "exit_code": 0,
                    "seconds": 0.4,
                    "authored_by": "task",
                    "detail": "ok",
                },
                {
                    "kind": "regression",
                    "name": "c2",
                    "outcome": "passed",
                    "exit_code": 0,
                    "seconds": 0.5,
                    "authored_by": "task",
                    "detail": "ok",
                },
            ],
        },
        "final_state": {"changed_paths": ["x.py"]},
        "outcome": "passed",
        "stop_code": "finished",
        "diff": "diff --git a/x.py b/x.py\n+TOPSECRET_DIFF_BODY\n",
        "error": "",
    }
    payload.update(overrides)
    return payload


def _record(**overrides: Any) -> RunRecord:
    return RunRecord.model_validate(_run_record_payload(**overrides))


def test_config_is_off_by_default_and_never_exposes_secret_values() -> None:
    default = FutureAGIConfig.from_environment({})
    assert default.mode == "off"
    assert default.enabled() is False

    config = FutureAGIConfig.from_environment(
        {
            TRACE_MODE_ENV: "local",
            PROJECT_ENV: "veriflow-test",
            API_KEY_ENV: "primary-secret-value",
            SECRET_KEY_ENV: "secondary-secret-value",
        }
    )
    assert config.mode == "local"
    assert config.project_name == "veriflow-test"
    assert config.api_key_present is True
    assert config.secret_key_present is True
    assert "primary-secret-value" not in repr(config)
    assert "secondary-secret-value" not in repr(config)

    with pytest.raises(FutureAGIConfigError):
        FutureAGIConfig.from_environment({TRACE_MODE_ENV: "cloud"})


def test_platform_export_refuses_to_start_without_credentials() -> None:
    config = FutureAGIConfig(mode="platform", project_name="p", api_key_present=False)
    calls: list[FutureAGIConfig] = []

    def provider_factory(_: FutureAGIConfig) -> Any:  # pragma: no cover - must not run
        calls.append(config)
        raise AssertionError("provider_factory must not be called without credentials")

    document = build_trace_document(
        _record(), export_target="future-agi-platform", project_name="p"
    )
    with pytest.raises(FutureAGIExportError) as error:
        export_to_platform(document, config, provider_factory=provider_factory)
    assert "FI_API_KEY" in str(error.value)
    assert "FI_SECRET_KEY" in str(error.value)
    assert calls == []


def test_span_tree_covers_the_minimum_trace_and_hierarchy() -> None:
    record = _record()
    document = build_trace_document(record, export_target="local-file", project_name="p")
    spans = document.spans
    kinds = {span.kind for span in spans}
    assert REQUIRED_KINDS <= kinds
    assert "verification_check" in kinds
    assert "planning" in kinds

    ids = [span.span_id for span in spans]
    assert len(ids) == len(set(ids))
    roots = [span for span in spans if span.parent_id is None]
    assert len(roots) == 1
    root = roots[0]
    assert root.kind == "agent_run"
    assert root.duration_seconds == 10.0
    assert all(span.parent_id in ids for span in spans if span.parent_id is not None)

    assert root.attributes["veriflow.outcome"] == "passed"
    assert root.attributes["veriflow.stop_code"] == "finished"
    assert root.attributes["veriflow.model_calls"] == 4
    assert root.attributes["veriflow.tokens"] == 1000
    assert root.attributes["veriflow.repair_rounds"] == 1
    assert root.attributes["veriflow.changed_paths"] == 1
    assert root.attributes["veriflow.independent_verification"] is True
    assert (
        root.attributes["veriflow.diff_sha256"] == hashlib.sha256(record.diff.encode()).hexdigest()
    )

    # Planning usage is the total minus the trajectory's recorded deltas (4 - 2 calls).
    planning_llm = [s for s in spans if s.name == "llm_inference.planning"][0]
    assert planning_llm.attributes["veriflow.model_calls"] == 2
    assert planning_llm.attributes["veriflow.tokens"] == 400

    edit_llm = [s for s in spans if s.name == "llm_inference.step2.EDIT"][0]
    assert edit_llm.attributes["gen_ai.usage.total_tokens"] == 300
    assert edit_llm.attributes["gen_ai.request.model"] == "fixture-model"
    assert edit_llm.duration_seconds == 2.0
    assert edit_llm.status == "error"
    edit_parent = next(s for s in spans if s.span_id == edit_llm.parent_id)
    assert edit_parent.kind == "patch_execution"

    verification = [s for s in spans if s.kind == "independent_verification"][0]
    checks = [s for s in spans if s.kind == "verification_check"]
    assert len(checks) == 2
    assert all(check.parent_id == verification.span_id for check in checks)
    assert verification.attributes["veriflow.verification.outcome"] == "passed"

    decisions = [s for s in spans if s.kind == "egar_decision"]
    assert any(d.attributes.get("veriflow.egar.candidates_count") == 1 for d in decisions)
    assert any(d.attributes.get("veriflow.egar.selected_utility") == 0.59 for d in decisions)

    final = [s for s in spans if s.kind == "final_result"][0]
    assert final.parent_id == root.span_id
    assert final.attributes["veriflow.outcome"] == "passed"
    assert final.attributes["veriflow.stop_code"] == "finished"
    assert final.attributes["veriflow.diff_lines"] == 2


def test_root_span_does_not_duplicate_gen_ai_token_total() -> None:
    spans = build_spans(_record())
    root = next(span for span in spans if span.kind == "agent_run")
    assert root.attributes["veriflow.tokens"] == 1000
    assert "gen_ai.usage.total_tokens" not in root.attributes
    # Standard GenAI usage attributes live only on leaf LLM spans; the platform
    # aggregates them across the tree, so their sum must equal the recorded total.
    llm_totals = [
        int(span.attributes["gen_ai.usage.total_tokens"])
        for span in spans
        if "gen_ai.usage.total_tokens" in span.attributes
    ]
    assert llm_totals
    assert sum(llm_totals) == root.attributes["veriflow.tokens"]
    # Other aggregate-looking spans stay free of the standard usage attribute.
    for span in spans:
        if "gen_ai.usage.total_tokens" in span.attributes:
            assert span.kind == "llm_inference"


def test_platform_status_omits_description_for_non_error() -> None:
    from opentelemetry.trace import StatusCode

    document = build_trace_document(
        _record(), export_target="future-agi-platform", project_name="p"
    )
    tracer = _FakeTracer()
    emit_spans(
        tracer,
        document.spans,
        run_started_at=document.run_started_at,
        context_factory=lambda parent: parent,
    )
    by_name = {span.name: span for span in tracer.spans}
    root = by_name["veriflow.agent_run"]
    assert root.status.status_code is StatusCode.OK
    assert root.status.description in (None, "")
    error_span = by_name["llm_inference.step2.EDIT"]
    assert error_span.status.status_code is StatusCode.ERROR
    assert error_span.status.description == "edit_failed"


def test_trace_is_metadata_only_redacts_details_and_never_contains_diff_or_key() -> None:
    record = _record()
    document = build_trace_document(record, export_target="local-file", project_name="p")
    serialized = json.dumps(document.model_dump(mode="json"), ensure_ascii=False)
    assert "TOPSECRET_DIFF_BODY" not in serialized
    assert "sk-ABCDEFGHIJKLMNOPQRST" not in serialized
    assert "[已脱敏:api_key]" in serialized
    assert "credential_source" not in serialized
    assert "Do the thing" not in serialized  # requirement text is not uploaded either
    root = [s for s in document.spans if s.kind == "agent_run"][0]
    assert root.attributes["veriflow.diff_lines"] == 2


def test_local_export_and_cli_are_labelled_as_not_uploaded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record_path = tmp_path / "run.json"
    record_path.write_text(json.dumps(_run_record_payload()), encoding="utf-8")
    out_path = tmp_path / "trace.json"

    exit_code = cli_main(["--record", str(record_path), "--mode", "local", "--out", str(out_path)])
    assert exit_code == 0
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["export_target"] == "local-file"
    assert receipt["platform_uploaded"] is False
    # root + planning(2) + RETRIEVE(1) + EDIT(3) + REPAIR(4) + TEST(2) + checks(2)
    # + STOP(1) + final_result(1)
    assert receipt["spans"] == 17
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["schema_version"] == SCHEMA_VERSION
    assert written["export_target"] == "local-file"
    assert written["platform_uploaded"] is False
    assert written["privacy"].startswith("metadata-only")

    disabled_out = tmp_path / "disabled.json"
    code = cli_main(["--record", str(record_path), "--mode", "off", "--out", str(disabled_out)])
    assert code == 0
    assert "tracing is off" in capsys.readouterr().out
    assert not disabled_out.exists()


class _FakeSpan:
    def __init__(
        self,
        name: str,
        parent: Any,
        attributes: dict[str, Any],
        start_time: int,
    ) -> None:
        self.name = name
        self.parent = parent
        self.attributes = attributes
        self.start_time = start_time
        self.status: Any = None
        self.end_time: int | None = None

    def set_status(self, status: Any) -> None:
        self.status = status

    def end(self, end_time: int | None = None) -> None:
        self.end_time = end_time


class _FakeTracer:
    def __init__(self) -> None:
        self.spans: list[_FakeSpan] = []

    def start_span(
        self,
        name: str,
        *,
        context: Any = None,
        attributes: dict[str, Any] | None = None,
        start_time: int | None = None,
    ) -> _FakeSpan:
        span = _FakeSpan(name, context, dict(attributes or {}), int(start_time or 0))
        self.spans.append(span)
        return span


def test_emit_spans_preserves_parentage_status_and_recorded_timestamps() -> None:
    document = build_trace_document(
        _record(), export_target="future-agi-platform", project_name="p"
    )
    tracer = _FakeTracer()
    count = emit_spans(
        tracer,
        document.spans,
        run_started_at=document.run_started_at,
        status_factory=lambda status, description: (status, description),
        context_factory=lambda parent: parent,
    )
    assert count == len(document.spans)
    by_name = {span.name: span for span in tracer.spans}
    root = by_name["veriflow.agent_run"]
    assert root.parent is None
    assert root.status == ("ok", "passed")
    base = int(datetime.fromisoformat(document.run_started_at).timestamp() * 1_000_000_000)
    assert root.start_time == base
    assert root.end_time == base + 10_000_000_000
    assert by_name["final_result"].parent is root
    error_span = by_name["llm_inference.step2.EDIT"]
    assert error_span.status == ("error", "edit_failed")
    assert error_span.parent is by_name["patch_execution.step2"]
    assert by_name["verification_check.c1"].parent is by_name["independent_verification.step4"]


def test_platform_export_dispatches_and_shuts_provider_down() -> None:
    document = build_trace_document(
        _record(), export_target="future-agi-platform", project_name="p"
    )
    tracer = _FakeTracer()
    state = {"shutdown": 0}

    class _Provider:
        def get_tracer(self, name: str) -> _FakeTracer:
            assert name == "optimind.future_agi"
            return tracer

        def shutdown(self) -> None:
            state["shutdown"] += 1

    config = FutureAGIConfig(
        mode="platform",
        project_name="p",
        api_key_present=True,
        secret_key_present=True,
    )
    receipt = export_to_platform(document, config, provider_factory=lambda _: _Provider())
    assert receipt["export_target"] == "future-agi-platform"
    assert receipt["spans"] == len(document.spans)
    assert state["shutdown"] == 1
    assert len(tracer.spans) == len(document.spans)


def test_write_local_trace_creates_parent_directory(tmp_path: Path) -> None:
    document = build_trace_document(_record(), export_target="local-file", project_name="p")
    target = write_local_trace(document, tmp_path / "nested" / "trace.json")
    assert target.exists()
    assert json.loads(target.read_text(encoding="utf-8"))["run_id"] == "run-fixture-1"
