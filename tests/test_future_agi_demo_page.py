"""The Day-3 demo page renderer: required sections, honest labels, escaping."""

import json
from pathlib import Path

from optimind.integrations.future_agi.demo_page import render_demo_page


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _record(outcome: str, stop_code: str, *, diff: str = "") -> dict:
    return {
        "header": {
            "run_id": f"run-{outcome}",
            "started_at": "2026-12-22T17:00:00+00:00",
            "seconds": 5.0,
            "model_name": "gateway:test-model@host",
            "strategy": "adaptive",
            "usage": {"model_calls": 2, "total_tokens": 100},
        },
        "task": {
            "task_id": f"T-{outcome}",
            "requirement": "Fix the thing <b>bold</b>",
            "target_paths": ["x.py"],
        },
        "trajectory": [
            {
                "index": 1,
                "decision_action": "EDIT",
                "outcome": "edit_applied",
                "model_calls": 1,
                "tokens_delta": 50,
                "seconds": 1.0,
                "detail": "1/1",
            }
        ],
        "verification": {
            "outcome": outcome,
            "acceptance_passed": outcome == "passed",
            "regression_passed": True,
            "checks": [{"kind": "scope", "name": "c1", "outcome": outcome, "detail": "<script>"}],
            "changed_paths": ["x.py"],
            "scope_paths": ["x.py"],
        },
        "outcome": outcome,
        "stop_code": stop_code,
        "diff": diff,
        "error": None,
    }


def _trace(run_id: str) -> dict:
    return {
        "export_target": "local-file",
        "platform_uploaded": False,
        "project_name": "veriflow-dev",
        "run_id": run_id,
        "spans": [
            {
                "span_id": "a",
                "parent_id": None,
                "name": "veriflow.agent_run",
                "kind": "agent_run",
                "start_offset_seconds": 0.0,
                "duration_seconds": 5.0,
                "status": "ok",
                "attributes": {"veriflow.outcome": "passed", "veriflow.tokens": 100},
            },
            {
                "span_id": "b",
                "parent_id": "a",
                "name": "veriflow.verification",
                "kind": "independent_verification",
                "start_offset_seconds": 1.0,
                "duration_seconds": 0.5,
                "status": "ok",
                "attributes": {},
            },
        ],
    }


def test_demo_page_has_required_sections_and_escapes_html(tmp_path: Path) -> None:
    primary = _write(tmp_path / "p.json", _record("passed", "finished", diff="+    return ''"))
    rejected = _write(
        tmp_path / "r.json",
        _record("verifier_tampered", "tamper_detected", diff="--- a/pytest.ini"),
    )
    eval_json = _write(
        tmp_path / "eval.json",
        {
            "name": "veriflow-day2-after",
            "status": "passed",
            "summary": {
                "score": 1.0,
                "passed_case_count": 8,
                "case_count": 8,
                "passed_assertion_count": 51,
                "assertion_count": 51,
                "threshold": 1.0,
            },
            "evaluation": {
                "cases": [
                    {
                        "test_id": "E2",
                        "passed": True,
                        "score": 1.0,
                        "assertions": [{"passed": True}],
                    }
                ]
            },
        },
    )
    page = render_demo_page(
        primary_record=primary,
        primary_trace=_write(tmp_path / "p.trace.json", _trace("run-passed")),
        rejected_record=rejected,
        rejected_trace=_write(tmp_path / "r.trace.json", _trace("run-tampered")),
        eval_path=eval_json,
    )
    for heading in (
        "Repository and Task",
        "Agent Execution",
        "Code Diff",
        "Verification Results",
        "Future AGI Trace",
        "Evaluation Score",
        "Final Verdict",
    ):
        assert heading in page
    # Metadata only, and the two exports are never conflated.
    assert "platform_uploaded=false" in page or "false" in page
    assert "cloud access was approved" in page
    assert "local-file export" in page
    # Values from the artefacts are HTML-escaped, not injected.
    assert "<b>bold</b>" not in page
    assert "&lt;b&gt;bold&lt;/b&gt;" in page
    assert "<script>" not in page
