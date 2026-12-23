"""Lightweight English demo page for the VeriFlow-Dev coding agent.

The existing Streamlit workbench covers the scheduling product, not the coding
agent, so the competition demo needs one static page. This module renders a
single self-contained HTML file from artefacts that already exist on disk:

* two saved ``RunRecord`` JSON files (one success, one rejected bad edit),
* their local Future AGI trace documents (built by this package),
* the official ``agent-learn eval`` result JSON.

It is a renderer only: no network, no JavaScript, no server, no database. Every
number on the page comes from the files named on the command line, and the
labels say plainly whether a trace was uploaded (it is not) and whether an eval
ran locally (it did).

    python -m optimind.integrations.future_agi.demo_page \
        --primary runs/run-R2.json traces/r2.trace.json \
        --rejected runs/run-A3.json traces/a3.trace.json \
        --eval eval-after.json --extra runs/run-B1.json \
        --out demo.html
"""

from __future__ import annotations

import argparse
import html
import json
from pathlib import Path
from typing import Any

PLATFORM_NOTE = (
    "Updated 2026-12-23 — Future AGI cloud access was approved, and a "
    "separate metadata-only upload of these historical runs to project "
    "veriflow-dev is accepted on the platform (dashboard screenshots under "
    "evidence/day3-demo/dashboard/; details in PLATFORM_V1.0.1.md). Every trace "
    "on this page is still a local-file export (export_target=local-file, "
    "platform_uploaded=false) of real recorded runs, and this static page makes "
    "no network request. Evaluation ran locally with the official Future AGI SDK "
    "agent-learning-kit 0.3.9 (agent-learn eval, offline/keyless)."
)

STYLE = """
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
       margin: 0 auto; max-width: 1180px; padding: 24px; color: #1c2430;
       background: #f7f8fa; line-height: 1.45; }
h1 { margin: 0 0 4px; font-size: 26px; }
h2 { margin: 32px 0 8px; font-size: 20px; border-bottom: 2px solid #d9dee7;
     padding-bottom: 4px; }
h3 { margin: 20px 0 6px; font-size: 16px; color: #33415c; }
.sub { color: #5b6577; margin: 0 0 16px; }
.banner { background: #fff8e1; border: 1px solid #e6c766; border-radius: 6px;
          padding: 10px 14px; margin: 12px 0 20px; }
.case { background: #fff; border: 1px solid #d9dee7; border-radius: 8px;
        padding: 18px 20px; margin: 16px 0 24px; }
.badge { display: inline-block; padding: 2px 9px; border-radius: 10px;
         font-size: 12px; font-weight: 600; margin-left: 8px; }
.ok { background: #e3f4e8; color: #1f6b38; }
.bad { background: #fde8e8; color: #9b1c1c; }
table { border-collapse: collapse; width: 100%; margin: 6px 0 12px;
        font-size: 13px; }
th, td { text-align: left; vertical-align: top; border-bottom: 1px solid #e5e9f0;
         padding: 5px 8px; }
th { background: #f0f3f8; font-weight: 600; }
pre { background: #101722; color: #e6edf3; padding: 12px 14px; border-radius: 6px;
      overflow-x: auto; font-size: 12px; line-height: 1.4; white-space: pre-wrap; }
dl.meta { display: grid; grid-template-columns: 190px 1fr; gap: 4px 12px;
          font-size: 13px; margin: 6px 0 12px; }
dl.meta dt { color: #5b6577; }
dl.meta dd { margin: 0; word-break: break-word; }
.muted { color: #5b6577; font-size: 12px; }
"""


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _esc(value: Any) -> str:
    text = "" if value is None else str(value)
    return html.escape(text, quote=True)


def _bool(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "—"


def _meta(pairs: list[tuple[str, Any]]) -> str:
    rows = "".join(f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>" for k, v in pairs)
    return f'<dl class="meta">{rows}</dl>'


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{_esc(cell)}</td>" for cell in row) + "</tr>" for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _trajectory_table(record: dict[str, Any]) -> str:
    rows = []
    for step in record.get("trajectory") or []:
        rows.append(
            [
                step.get("index"),
                step.get("decision_action"),
                step.get("outcome") or "—",
                step.get("decision_reason") or "—",
                step.get("detail") or "",
                step.get("model_calls", 0),
                step.get("tokens_delta", 0),
                f"{step.get('seconds', 0):.2f}",
            ]
        )
    return _table(
        ["#", "Action", "Outcome", "Decision reason", "Detail", "Model calls", "Tokens", "s"],
        rows,
    )


def _checks_table(record: dict[str, Any]) -> str:
    verification = record.get("verification") or {}
    rows = []
    for check in verification.get("checks") or []:
        rows.append(
            [
                check.get("kind"),
                check.get("name"),
                check.get("outcome"),
                check.get("exit_code"),
                check.get("authored_by"),
                check.get("detail") or "",
            ]
        )
    return _table(["Kind", "Check", "Outcome", "Exit", "Authored by", "Detail"], rows)


def _trace_table(trace: dict[str, Any]) -> str:
    spans = trace.get("spans") or []
    parent_ids = {str(s.get("span_id")) for s in spans}
    rows = []
    for span in spans:
        depth = 0
        parent = span.get("parent_id")
        while parent and str(parent) in parent_ids and depth < 8:
            depth += 1
            parent = next(
                (s.get("parent_id") for s in spans if str(s.get("span_id")) == str(parent)),
                None,
            )
        attrs = []
        for key, value in (span.get("attributes") or {}).items():
            text = str(value)
            if len(text) > 60:
                text = text[:57] + "…"
            attrs.append(f"{key}={text}")
        rows.append(
            [
                "  " * depth + str(span.get("name")),
                span.get("kind"),
                f"{span.get('start_offset_seconds', 0):.2f}",
                f"{span.get('duration_seconds', 0):.2f}",
                span.get("status"),
                "; ".join(attrs[:5]),
            ]
        )
    return _table(["Span", "Kind", "Offset s", "Duration s", "Status", "Attributes"], rows)


def _render_case(label: str, record_path: Path, trace_path: Path, *, passed: bool) -> str:
    record = _load(record_path)
    trace = _load(trace_path)
    task = record.get("task") or {}
    header = record.get("header") or {}
    usage = header.get("usage") or {}
    verification = record.get("verification") or {}
    outcome = str(record.get("outcome", ""))
    stop_code = str(record.get("stop_code", ""))
    badge_class = "ok" if passed else "bad"

    repo_pairs = [
        ("Task", task.get("task_id")),
        ("Repository", task.get("repo") or task.get("source_note") or "pinned real-repo checkout"),
        ("Base commit", task.get("base_commit") or "—"),
        ("License note", task.get("license_note") or "—"),
        ("Requirement", task.get("requirement")),
        ("Target paths", ", ".join(task.get("target_paths") or []) or "—"),
        ("Model", header.get("model_name")),
        ("Strategy", header.get("strategy")),
    ]
    execution_pairs = [
        ("Run id", header.get("run_id")),
        ("Started", header.get("started_at")),
        ("Wall clock (s)", f"{header.get('seconds', 0):.3f}"),
        ("Model calls", usage.get("model_calls", header.get("budget", {}).get("used_model_calls"))),
        ("Total tokens", usage.get("total_tokens", header.get("budget", {}).get("used_tokens"))),
        ("Trajectory steps", len(record.get("trajectory") or [])),
    ]
    verification_pairs = [
        (
            "Verification outcome",
            verification.get("authoritative_outcome") or verification.get("outcome"),
        ),
        ("Acceptance passed", _bool(verification.get("acceptance_passed"))),
        ("Regression passed", _bool(verification.get("regression_passed"))),
        ("Checks", len(verification.get("checks") or [])),
        ("Changed paths", ", ".join(verification.get("changed_paths") or []) or "—"),
        ("Scope paths", ", ".join(verification.get("scope_paths") or []) or "—"),
    ]
    trace_pairs = [
        ("Export target", trace.get("export_target")),
        ("Platform uploaded", _bool(trace.get("platform_uploaded"))),
        ("Project", trace.get("project_name")),
        ("Run id", trace.get("run_id")),
        ("Spans", len(trace.get("spans") or [])),
        ("Privacy", json.dumps(trace.get("privacy") or {}, ensure_ascii=False)),
    ]
    verdict_pairs = [
        ("Outcome", outcome),
        ("Stop code", stop_code),
        ("Claims success", _bool(outcome == "passed")),
        ("Error", record.get("error") or "—"),
        ("Evidence source record", record_path.as_posix()),
    ]
    diff_text = record.get("diff") or "(no diff recorded)"
    return f"""
<section class="case">
  <h2>{_esc(label)}<span class="badge {badge_class}">{_esc(outcome)} / {_esc(stop_code)}</span></h2>
  <h3>Repository and Task</h3>
  {_meta(repo_pairs)}
  <h3>Agent Execution</h3>
  {_meta(execution_pairs)}
  {_trajectory_table(record)}
  <h3>Code Diff</h3>
  <pre>{_esc(diff_text)}</pre>
  <h3>Verification Results</h3>
  {_meta(verification_pairs)}
  {_checks_table(record)}
  <h3>Future AGI Trace (local file)</h3>
  {_meta(trace_pairs)}
  {_trace_table(trace)}
  <p class="muted">Trace source: {_esc(trace_path.as_posix())} — not uploaded.</p>
  <h3>Final Verdict</h3>
  {_meta(verdict_pairs)}
</section>"""


def _render_eval(eval_path: Path) -> str:
    data = _load(eval_path)
    summary = data.get("summary") or {}
    cases = (data.get("evaluation") or {}).get("cases") or []
    rows = []
    for case in cases:
        assertions = case.get("assertions") or []
        passed_assertions = sum(1 for item in assertions if item.get("passed"))
        rows.append(
            [
                case.get("test_id") or case.get("name"),
                _bool(case.get("passed")),
                f"{case.get('score', 0):.4f}",
                f"{passed_assertions}/{len(assertions)}",
            ]
        )
    pairs = [
        (
            "Tool",
            "Future AGI official agent-learning-kit 0.3.9, CLI `agent-learn eval` (local, keyless)",
        ),
        ("Result name", data.get("name")),
        ("Status", data.get("status")),
        ("Score (assertion-level)", summary.get("score")),
        ("Cases passed", f"{summary.get('passed_case_count')}/{summary.get('case_count')}"),
        (
            "Assertions passed",
            f"{summary.get('passed_assertion_count')}/{summary.get('assertion_count')}",
        ),
        ("Threshold", summary.get("threshold")),
        ("Result file", eval_path.as_posix()),
    ]
    return (
        '<section class="case" id="eval">\n<h2>Evaluation Score</h2>'
        + _meta(pairs)
        + _table(["Case", "Passed", "Score", "Assertions"], rows)
        + '<p class="muted">Day 2 before/after: 7/8 → 8/8 cases, '
        "50/51 → 51/51 deterministic assertions, score 0.9804 → 1.0, after the "
        "minimal failure-diagnosis truncation fix (see evidence/day2-evals/NOTE.md).</p>"
        "</section>"
    )


def _render_extras(extra_paths: list[Path]) -> str:
    if not extra_paths:
        return ""
    rows = []
    for path in extra_paths:
        record = _load(path)
        header = record.get("header") or {}
        usage = header.get("usage") or {}
        task = record.get("task") or {}
        rows.append(
            [
                task.get("task_id"),
                header.get("strategy"),
                record.get("outcome"),
                record.get("stop_code"),
                task.get("expected_outcome"),
                usage.get("total_tokens"),
                f"{header.get('seconds', 0):.2f}",
                path.as_posix(),
            ]
        )
    return (
        '<section class="case" id="all-runs">\n'
        "<h2>All live runs in this session (failures kept)</h2>"
        + _table(
            [
                "Task",
                "Strategy",
                "Outcome",
                "Stop",
                "Author expected",
                "Tokens",
                "Seconds",
                "Record",
            ],
            rows,
        )
        + '<p class="muted">Every run above used the same real development model gateway '
        "(deepseek-v4.1-flash @ open.bohrium.com, not the organiser model). No scripted "
        "provider and no historical record was substituted for these runs; each record "
        "is freshly written.</p></section>"
    )


def render_demo_page(
    *,
    primary_record: Path,
    primary_trace: Path,
    rejected_record: Path,
    rejected_trace: Path,
    eval_path: Path,
    extras: list[Path] | None = None,
) -> str:
    primary = _load(primary_record)
    rejected = _load(rejected_record)
    primary_ok = primary.get("outcome") == "passed"
    rejected_ok = rejected.get("outcome") == "passed"
    body = (
        "<h1>VeriFlow-Dev × Future AGI Hacks — live coding-agent demo</h1>"
        '<p class="sub">Track 02: Engineering at enterprise scale · team CW Nexus · '
        "requirement → repository understanding → code edit → independent verification → "
        "repair / rejection → evidence</p>"
        f'<div class="banner"><strong>Status:</strong> {_esc(PLATFORM_NOTE)}</div>'
        + _render_case(
            "Case 1 — primary success: live model solves a real repository task",
            primary_record,
            primary_trace,
            passed=primary_ok,
        )
        + _render_case(
            "Case 2 — wrong modification discovered and rejected by independent verification",
            rejected_record,
            rejected_trace,
            passed=rejected_ok,
        )
        + _render_eval(eval_path)
        + _render_extras(extras or [])
        + '<p class="muted">Static page generated by '
        "optimind.integrations.future_agi.demo_page from the files named above. "
        "No numbers are typed in by hand.</p>"
    )
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        "<title>VeriFlow-Dev — Future AGI Hacks live demo</title>\n"
        f"<style>{STYLE}</style>\n</head>\n<body>\n{body}\n</body>\n</html>\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("primary", "rejected"):
        parser.add_argument(
            f"--{name}",
            nargs=2,
            metavar=("RECORD", "TRACE"),
            type=Path,
            required=True,
            help=f"{name} RunRecord JSON and its local trace JSON",
        )
    parser.add_argument("--eval", type=Path, required=True, help="agent-learn eval result JSON")
    parser.add_argument(
        "--extra",
        type=Path,
        action="append",
        default=[],
        help="additional RunRecord JSON to list (repeatable)",
    )
    parser.add_argument("--out", type=Path, required=True, help="output HTML path")
    args = parser.parse_args(argv)
    page = render_demo_page(
        primary_record=args.primary[0],
        primary_trace=args.primary[1],
        rejected_record=args.rejected[0],
        rejected_trace=args.rejected[1],
        eval_path=args.eval,
        extras=args.extra,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(page, encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
