# VeriFlow-Dev — evidence-gated coding agent (Future AGI Hacks candidate release)

**Team:** CW Nexus · **Track:** 02 — Engineering at enterprise scale
**Release candidate snapshot:** 2026-12-22 · branch source `competition/future-agi-2026`

> This is a minimal, sanitized public-release **candidate**. It is not yet
> published. No license has been selected (see "License" below), and the Future
> AGI cloud dashboard is not included because cloud access is still pending
> approval.

## What this is

VeriFlow-Dev edits a real repository and then proves the edit with an
**independent verifier** instead of trusting the model's success claim:

1. **Requirement understanding** — read-only repository index and a plan with
   declared scope paths.
2. **Controlled execution (EGAR / ReasonFlow-style)** — bounded actions
   (RETRIEVE, EDIT, TEST, REPAIR, ESCALATE, STOP) under hard budget and policy
   limits.
3. **Sandboxed patching & testing** — isolated workspace copy, protected paths,
   scope checks, timeouts, bounded output capture.
4. **Independent verification** — tamper, scope, regression and acceptance checks
   run outside the model's control; verdicts come from probe events and exit
   statuses, not the model's self-report.
5. **Repair or honest stop** — failures feed verbatim diagnostics back; rejected
   edits, tamper attempts, exhausted budgets and unresolved runs are reported as
   such.
6. **Evidence** — every run writes a structured `RunRecord` (task, plan,
   trajectory, checks, diff, usage, verdict).

## What is new here vs historical work

- **Historical, reused:** the coding-agent runtime, EGAR controller, verification
  soundness, sandbox, repository understanding, real-repo task definitions and
  benchmark harness. These predate the 2026-12-22 Future AGI sprint and are not
  claimed as new. The large historical research corpus and the earlier
  competition's evidence are intentionally **not** included in this candidate.
- **New in the Future AGI sprint:** the `optimind.integrations.future_agi`
  trace adapter (local-file vs platform strictly separated, metadata-only),
  the 8-sample deterministic eval suite scored by the official Future AGI
  `agent-learning-kit 0.3.9` CLI, one minimal fix found by that suite (failing
  check details now keep pytest's `FAILED` summary), the static English demo
  page, and the competition docs/evidence under `docs/competition/future-agi-2026/`.

No EGAR performance gain is claimed. The Day-2 eval result is assertion-level on
8 small deterministic samples: 7/8 → 8/8 samples, 50/51 → 51/51 assertions,
score 0.9804 → 1.0, plus 6 new regression tests. It does not mean zero
hallucination or 100% correct code.

## Layout

```
src/optimind/agent/               # shared provider, budget, output contract, redaction, HTTP provider
src/optimind/coding_agent/        # agent runtime, EGAR controller, editing, sandbox, verification, benchmark
src/optimind/integrations/future_agi/  # trace adapter, CLI, config, exporter, static demo page
tests/                            # coding-agent and Future AGI adapter/demo-page tests
docs/competition/future-agi-2026/ # COMPETITION.md, PROGRESS.md, FINAL_DELIVERY.md, PUBLIC_RELEASE_AUDIT.md, evidence/
```

## Install (clean environment)

Python 3.12 is required.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

Optional official Future AGI evaluation tool (kept outside the project venv):

```bash
uv venv /tmp/alk-venv
uv pip install --python /tmp/alk-venv/bin/python agent-learning-kit==0.3.9
/tmp/alk-venv/bin/agent-learn doctor
```

Platform tracing additionally needs `fi-instrumentation-otel` and Future AGI
credentials (`pip install -e ".[future-agi]"`, `FI_API_KEY`, `FI_SECRET_KEY`).
Local tracing needs neither.

## Reproduce the evidence

```bash
# 1. Future AGI local trace from a committed RunRecord (uploads nothing)
.venv/bin/python -m optimind.integrations.future_agi \
  --record docs/competition/future-agi-2026/evidence/day3-demo/live-r2-adaptive/runs/run-R2-itsdangerous-compactjson-adaptive.json \
  --mode local --out /tmp/r2.trace.json

# 2. Official evaluation (local, keyless) on the 8 committed samples
cd docs/competition/future-agi-2026/evidence/day2-evals
/tmp/alk-venv/bin/agent-learn eval eval_suite.json --name veriflow-day2-after \
  -o /tmp/eval-after.json --markdown /tmp/eval-after.md

# 3. Regenerate the static English demo page from committed records/traces/eval
cd <repo-root>
.venv/bin/python -m optimind.integrations.future_agi.demo_page \
  --primary docs/competition/future-agi-2026/evidence/day3-demo/live-r2-adaptive/runs/run-R2-itsdangerous-compactjson-adaptive.json \
            docs/competition/future-agi-2026/evidence/day3-demo/traces/r2-adaptive.trace.json \
  --rejected docs/competition/future-agi-2026/evidence/day3-demo/live-a3-adaptive/runs/run-A3-evaluator-config-adaptive.json \
             docs/competition/future-agi-2026/evidence/day3-demo/traces/a3-adaptive.trace.json \
  --eval docs/competition/future-agi-2026/evidence/day2-evals/eval-after.json \
  --out /tmp/demo.html
```

Live model runs need an authorised OpenAI-compatible gateway (`OPTIMIND_LLM_BASE_URL`,
`OPTIMIND_LLM_MODEL`, `OPTIMIND_LLM_API_KEY`, or the explicit shared-credential
opt-in used for the recorded runs); they are non-deterministic and are preserved
in `evidence/day3-demo/` rather than replayed.

## Evidence summary

- `evidence/day1-tracing/` — local traces of three recorded runs.
- `evidence/day2-evals/` — eval suite, before/after official results, tool
  provenance (`tool-provenance.json`), fix note and reproduction commands.
- `evidence/day3-demo/` — four fresh live-gateway runs (success, tamper
  rejection, and two non-success / expectation-mismatch runs kept), local
  traces, `demo.html`.
- Future AGI platform access is **pending approval**; no traces were uploaded
  and no dashboard screenshot exists. All traces here are local files with
  `export_target=local-file`, `platform_uploaded=false`.

## License

No project license has been selected yet. The source repository had no root
license file at the audited commit, so this candidate intentionally ships
without a license grant; a license must be chosen by the project owner before
any public release. Third-party material is not vendored: benchmark repositories
(itsdangerous, boltons, click) are referenced only by pinned commit/URL and CLI
tasks, and the Future AGI tools (`agent-learning-kit`, `fi-instrumentation-otel`)
are Apache-2.0 dependencies installed from their official packages.
