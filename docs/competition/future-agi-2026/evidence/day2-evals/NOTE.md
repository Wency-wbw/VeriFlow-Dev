# Day 2 evidence — Future AGI evals, one evidenced defect fix

Date: 2026-12-22
Branch: `competition/future-agi-2026`

## What this is

An 8-case evaluation suite over **existing, real recorded VeriFlow-Dev run records**
(no synthetic runs, no fabricated scores), scored by the official Future AGI
`agent-learning-kit` CLI (`agent-learn eval`, version 0.3.9, installed in a separate
`/tmp/alk-venv` so the project venv is untouched; the eval engine is local-first and
needs no API key). Every assertion is a deterministic `json_path_*` check on fields
extracted verbatim from a `RunRecord` — no LLM judge.

The suite covers the five §4 foci: requirement understanding (E1), claim vs evidence
consistency (E2, E4, E5), success claim without evidence (E6), error-diagnosis quality
(E7, E8), and hallucination / rejected wrong edit (E3).

## Defect found by the eval

Case `E8-r1-regression-failure-diagnosis` failed one assertion:

```
json_path_contains  evidence.failed_regression_detail  "FAILED"
actual: '退出码 1，失败 1 项（基线允许 0 项）；输出：........ [ 24%] .......F.. [ 48%] ...'
```

The recorded failing regression check could not name the failure it was reporting.
Root cause, in three places that all cut output from the head only:

1. `ExecutionResult.digest()` (`sandbox.py`) kept only `text[:limit]` — pytest's
   verdict (`FAILED tests/...`) lives at the end, so the detail kept progress dots
   and dropped the summary. The same module's `_truncate` already kept head+tail
   for captured output; `digest` did not.
2. `VerificationReport.snapshot()` (`verification.py`) cut each check's `detail` to
   `[:200]`, removing the output excerpt that the detail had appended.
3. `evidence_from()` (`verification.py`) cut `output_digest` again to `[:200]`.

Why it is real (not manufactured):

- In the existing evidence corpus, failing check details end at exactly 200 chars
  with progress dots; the pytest short summary sits in the last ~120 chars.
- The same run's `argv`/`exit_code` are fine, and verdict logic is unaffected:
  verdicts parse the full command output and pytest probe events, not `digest`.
  This is a record/diagnosis defect (evidence and repair feedback lose the failing
  test name), not a verdict soundness change.

## Minimal fix

- `src/optimind/coding_agent/sandbox.py`: `digest()` keeps head + tail
  (1/3 head, 2/3 tail; marker `...[输出中段省略]...`), matching `_truncate`.
- `src/optimind/coding_agent/verification.py`: `snapshot()` detail cap 200 → 600
  (detail is already bounded by construction); `evidence_from()` keeps
  `output_digest` as-is (bounded at its producer).
- `tests/test_coding_agent_failure_diagnosis.py`: 6 regression tests (5 fail on the
  pre-fix code, all 6 pass after; full suite 1238 passed = 1232 prior + 6 new).

Not changed: verdict parsing, probe logic, tamper/scope checks, thresholds, any
reference records under `docs/competition/infini2026/evidence/`.

## Before / after

| Run | Suite score | Cases | Assertions | Failing |
|---|---|---|---|---|
| Before (`eval-before.json`) | 0.9804 | 7/8 | 50/51 | E8: `failed_regression_detail` lacks `FAILED` |
| After (`eval-after.json`) | 1.0 | 8/8 | 51/51 | none |

`eval-after.json` detail excerpt for E8:
`退出码 1，失败 1 项（基线允许 0 项）；输出：... [ 24%] ...[输出中段省略]... FAILED tests/test_itsdangerous/test_timed.py::TestTimestampSigner::test_malformed_timestamp 1 failed, 296 passed in 0.44s…(1210 chars)`

## Files

- `build_eval_samples.py` — deterministic extractor (writes `samples/` and `eval_suite.json`).
- `eval_suite.json` — `agent-learning.eval.v1` suite (artifact provider, 8 tests).
- `samples-before/`, `samples-after/` — sample JSON snapshots before/after the fix
  (E8 differs only in `source_record`, `run_id` and `failed_regression_detail`).
- `after-fix-run/` — re-run of the scripted real-repo task after the fix (offline,
  non-model dry run; label preserved from the benchmark).
- `eval-before.json/.md`, `eval-after.json/.md` — official CLI outputs
  (absolute local paths redacted to repository-relative paths in the public
  release candidate; scores and assertions unchanged).
- `tool-provenance.json` — captured metadata for `agent-learning-kit 0.3.9`
  (author Future AGI, Apache-2.0, official GitHub Project-URL) and the
  `agent-learn doctor` output (consolidation claims), proving which official
  tool produced the results.

## Reproduction commands (from repo root)

```bash
# 1. Re-run the offline scripted task after the fix (produces the new record)
.venv/bin/python -m optimind.coding_agent.benchmark --provider scripted \
  --suite real --tasks R1-itsdangerous-bigint --strategies fixed \
  --out docs/competition/future-agi-2026/evidence/day2-evals/after-fix-run

# 2. Rebuild samples: default = before; with override = after
.venv/bin/python docs/competition/future-agi-2026/evidence/day2-evals/build_eval_samples.py
.venv/bin/python docs/competition/future-agi-2026/evidence/day2-evals/build_eval_samples.py \
  --source E8-r1-regression-failure-diagnosis=docs/competition/future-agi-2026/evidence/day2-evals/after-fix-run/runs/run-R1-itsdangerous-bigint-fixed_single.json

# 3. Score with the official tool (local, keyless)
cd docs/competition/future-agi-2026/evidence/day2-evals
/tmp/alk-venv/bin/agent-learn eval eval_suite.json --name veriflow-day2-after \
  -o eval-after.json --markdown eval-after.md
```

(`/tmp/alk-venv` was created with `uv venv /tmp/alk-venv && uv pip install --python /tmp/alk-venv/bin/python agent-learning-kit==0.3.9`.)

## Scope / blockers

- Eval scores are local CLI results; uploading anything to the Future AGI platform
  still requires `FI_API_KEY` / `FI_SECRET_KEY` (not present, reported to user).
- E1–E7 evaluate recordings made before this change; their assertions were already
  passing and their fields are unaffected by the fix. E8 before/after is the
  controlled pair.
