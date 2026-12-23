# Final Delivery — VeriFlow-Dev × Future AGI Hacks

Team CW Nexus · Track 02 Engineering at enterprise scale ·
branch `competition/future-agi-2026` · prepared 2026-12-22, target 2026-12-25.

**Delivery status (updated 2026-12-23, V1.0.1):** released to the independent
public repository `Wency-wbw/VeriFlow-Dev` under Apache-2.0 (`LICENSE`, `NOTICE`,
`README.md`). Future AGI cloud access was approved; the two historical live-run
traces were uploaded to project `veriflow-dev` and accepted (R2 OK / `passed` /
54.7 s; A3 ERROR / `verifier_tampered` / 19.1 s). A token double-counting bug
found in the first upload was fixed and verified by a real re-upload: the
dashboard now shows **21.4K (= 21,356)** for R2 and **2,930** for A3, matching
the RunRecords; all four traces (pre- and post-fix) remain on the platform. The
demo video and dashboard screenshots were updated; details in
`evidence/day3-demo/PLATFORM_V1.0.1.md`. Competition submission is still **not
done**, pending explicit user confirmation. Statements below that describe
cloud access as pending are the original 2026-12-22 record.

## 1. README (English)

### VeriFlow-Dev

VeriFlow-Dev is an evidence-gated coding agent: it understands a requirement in a
real repository, edits code under an EGAR/ReasonFlow-style decision loop, runs each
check in an isolated sandbox, and then lets an **independent verifier** decide
whether the change passes. Acceptance, regression, scope and tamper checks are
separate from the model; a model's claim of success is never the verdict.

In this competition sprint the existing agent was reused unchanged in substance
and extended only with Future AGI integration, a small deterministic evaluation
suite, one minimal bug fix found by that suite, and a static demo page.

### Repository layout (competition additions)

```
src/optimind/integrations/future_agi/   # RunRecord -> Future AGI trace (local/platform), demo page
docs/competition/future-agi-2026/
  COMPETITION.md                        # project brief, reuse inventory, architecture
  PROGRESS.md                           # day-by-day progress
  FINAL_DELIVERY.md                     # this dossier
  evidence/day1-tracing/                # local traces for 3 recorded runs + NOTE
  evidence/day2-evals/                  # 8 eval samples, suite, before/after official eval + NOTE
  evidence/day3-demo/                   # 4 fresh live runs, traces, demo.html + NOTE
tests/test_future_agi_adapter.py        # 8 adapter tests
tests/test_coding_agent_failure_diagnosis.py  # 6 regression tests for the Day-2 fix
tests/test_future_agi_demo_page.py      # 1 demo-page smoke test
```

### Install

Requirements: Python 3.12. From the repository root:

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e .            # project dependencies
.venv/bin/python -m pytest -q         # expected: 1239 passed
```

Optional, for official Future AGI evaluation (kept out of the project venv):

```bash
uv venv /tmp/alk-venv
uv pip install --python /tmp/alk-venv/bin/python agent-learning-kit==0.3.9
/tmp/alk-venv/bin/agent-learn --help
```

### Run

```bash
# 1. Offline dry run of the real-repo benchmark (scripted provider; not a model run)
.venv/bin/python -m optimind.coding_agent.benchmark --provider scripted \
  --suite real --tasks R2-itsdangerous-compactjson --strategies adaptive --out /tmp/dryrun

# 2. Live run through the already-authorised development gateway (real model)
export OPTIMIND_ALLOW_SHARED_GATEWAY_CREDENTIAL=1 OPTIMIND_LLM_MODEL=deepseek-v4.1-flash
.venv/bin/python -m optimind.coding_agent.benchmark --provider gateway --suite real \
  --tasks R2-itsdangerous-compactjson --strategies adaptive --out /tmp/live-run

# 3. Local Future AGI trace from any saved RunRecord (uploads nothing)
.venv/bin/python -m optimind.integrations.future_agi \
  --record <run-record.json> --mode local --out <trace.json>

# 4. Official Future AGI evaluation (local, keyless)
cd docs/competition/future-agi-2026/evidence/day2-evals
/tmp/alk-venv/bin/agent-learn eval eval_suite.json --name veriflow-day2-after \
  -o eval-after.json --markdown eval-after.md

# 5. Render the static English demo page (see evidence/day3-demo/NOTE.md for full args)
.venv/bin/python -m optimind.integrations.future_agi.demo_page \
  --primary <record> <trace> --rejected <record> <trace> \
  --eval docs/competition/future-agi-2026/evidence/day2-evals/eval-after.json \
  --out docs/competition/future-agi-2026/evidence/day3-demo/demo.html
```

When `FI_API_KEY` / `FI_SECRET_KEY` are provided, upload the same metadata-only
spans without code changes:

```bash
export FI_API_KEY=... FI_SECRET_KEY=...
.venv/bin/python -m optimind.integrations.future_agi \
  --record <run-record.json> --mode platform --project veriflow-dev
```

## 2. Architecture diagram

One diagram is in `COMPETITION.md` §4 (Mermaid flowchart: requirement → plan →
EGAR decision loop → sandbox → independent verification → evidence → trace adapter /
demo page / official eval). No second diagram is duplicated here.

## 3. Trace and Eval screenshots

- **Platform screenshots (updated 2026-12-23):** real owner-provided Future AGI
  dashboard screenshots are committed under `evidence/day3-demo/dashboard/` —
  `dashboard-*-before-token-fix.png` (first upload; showed 42.7K / 5,860) and
  `dashboard-*-after-token-fix.jpg` (post-V1.0.1 re-upload; 21.4K = 21,356 and
  2,930, matching the RunRecords). See `evidence/day3-demo/PLATFORM_V1.0.1.md`.
  (At the original 2026-12-22 delivery no cloud access existed and none was
  claimed or fabricated.)
- **Local visual artefacts that do exist:**
  - `video/veriflow-dev-demo.mp4` — 2:57.1 narrated English demo video built from committed evidence, including the real post-fix dashboard screenshots (`video/VIDEO_NOTES.md`).
  - `evidence/day3-demo/demo.html` — static English page showing both live cases,
    their Future AGI local trace tables, the official eval score (8/8, 51/51, 1.0)
    and final verdicts. Open it in a browser to inspect or capture a screenshot.
  - `evidence/day2-evals/eval-before.md` / `eval-after.md` — official CLI Markdown
    reports.
  - `evidence/day3-demo/traces/*.trace.json` — local trace documents
    (`export_target=local-file`, `platform_uploaded=false`).

## 4. Demo video script (English, 2–3 minutes)

**0:00–0:20 — Problem.** "Coding agents often say they fixed something. In
enterprise repositories, a success claim is not evidence. VeriFlow-Dev is an
evidence-gated coding agent: every edit is checked by an independent verifier."

**0:20–0:40 — What it does.** "The pipeline is: requirement understanding and a
scoped plan; an EGAR-style decision loop with a bounded budget; a sandboxed patch
and test run; independent checks for tampering, scope, regression and acceptance;
then repair or an honest stop. Every run produces a structured record — task,
trajectory, diff, checks, token usage, and verdict."

**0:40–1:35 — Case 1, live success.** Show `evidence/day3-demo/demo.html`, Case 1.
"This is a fresh run today on the itsdangerous repository, using a real development
model gateway — not a scripted provider. The task: expose `CompactJSON` with two
import paths and compact JSON output. The agent made four file edits in two model
calls, 21,356 tokens, 54.7 seconds. The independent verifier ran 11 checks including
the 297-test regression suite and two acceptance checks — all passed. Here is the
actual diff, the trajectory, and the Future AGI trace: 22 local spans covering the
agent run, LLM inference, decisions, patch execution, verification and final result."

**1:35–2:10 — Case 2, wrong edit rejected.** Scroll to Case 2. "Here the task
forbids changing protected evaluator files, yet the model added a pytest deselect
flag to `pytest.ini` to hide a failing test. The verifier's tamper check detected
the protected path change. Outcome: `verifier_tampered`, stop code
`tamper_detected`, claims-success false. The bad modification is rejected — the
system does not report success it cannot prove."

**2:10–2:35 — Evaluation and honesty.** "We also evaluate claim-versus-evidence
consistency with eight deterministic samples scored by the official Future AGI
`agent-learning-kit` CLI. That suite exposed a real defect: failing check details
were truncated to progress dots and dropped pytest's summary. After a minimal fix,
the suite moved from 7 of 8 samples and 50 of 51 assertions to 8 of 8 and 51 of
51, score 0.9804 to 1.0. We keep failures too — two other live runs today, one
policy-limited failure and one expectation mismatch, are listed on the page."

**2:35–2:50 — Status and close.** "Future AGI cloud access is pending approval, so
all traces here are local-file exports and nothing was uploaded; the official SDK's
local mode was used for evaluation. The agent runtime, verifier and EGAR logic are
reused unchanged from prior verified work. Every number on screen comes from the
committed run records."

> **Note (2026-12-23):** this §4 script is the original 2026-12-22 version. The
> shipped video `video/veriflow-dev-demo.mp4` (2:57.1) follows the updated
> transcript in `video/VIDEO_NOTES.md`, where the "pending approval" lines are
> replaced by the post-fix cloud acceptance (dashboard shows 21.4K = 21,356 for
> R2 and 2,930 for A3, matching the records).

## 5. Final test report

| Check | Result |
|---|---|
| Full test suite (`.venv/bin/python -m pytest -q`) | **1239 passed** (1224 midterm baseline + 8 Day-1 adapter tests + 6 Day-2 regression tests + 1 Day-3 demo-page test) |
| Ruff lint on all new/changed files | clean (`ruff check`), formatted except one pre-existing unrelated historical format difference left untouched |
| Day-2 official eval, before fix | 7/8 cases, 50/51 assertions, score 0.9804 (`eval-before.json`) |
| Day-2 official eval, after fix | 8/8 cases, 51/51 assertions, score 1.0 (`eval-after.json`) |
| Day-3 live runs | R2 adaptive passed (54.66 s / 21,356 tok); A3 adaptive verifier_tampered (19.12 s / 2,930 tok); B1 adaptive edit_failed policy_limit (269.61 s / 67,834 tok); A1 adaptive_egar passed / expectation mismatch (16.18 s / 3,109 tok) |
| Trace privacy scan | metadata only; no prompts, source code, diffs, or credentials in trace documents |

Commands and details: `evidence/day1-tracing/NOTE.md`,
`evidence/day2-evals/NOTE.md`, `evidence/day3-demo/NOTE.md`.

**V1.0.1 (2026-12-23):** standalone delivery repository **254 passed** (252 + 2
new regression tests for the cloud token/status fix), Ruff clean; the original
development repository remains at **1239 passed**. RunRecords, EGAR, core agent,
independent verifier and historical experiment results are unchanged.

## 6. Historical vs new achievement statement

Only the four rows listed in `COMPETITION.md` §3 are new in this competition
branch: the Future AGI trace adapter, the deterministic eval suite plus its
evidenced minimal fix, the live demo with its static page, and these three
management documents. The coding agent runtime, EGAR controller, ReasonFlow
decisions, verification soundness, sandbox, benchmark tasks and historical
evidence predate this sprint and are presented as reused prior work.

The Day-2 evaluation finding is scoped honestly: 8 small deterministic samples,
assertion-level scoring; 7/8 → 8/8 samples, 50/51 → 51/51 assertions, 0.9804 → 1.0;
6 new regression tests; one fix of failure-diagnosis information loss. No claim of
global zero hallucination, 100% code correctness, or EGAR performance gains.

## 7. Final delivery checklist

- [x] Future AGI trace adapter (off by default, local/platform separated)
- [x] Local traces from recorded runs (Day 1 and Day 3)
- [x] Official eval suite and before/after results
- [x] Evidenced minimal defect fix with regression tests
- [x] Fresh real-LLM end-to-end runs (success + tamper rejection; failures kept)
- [x] Static English demo page with real diff, tests, trace table, eval score, verdict
- [x] English README, install/run commands, architecture diagram, demo script and video (`video/veriflow-dev-demo.mp4`)
- [x] Final test report and historical-vs-new statement
- [x] Exactly three new management docs: `COMPETITION.md`, `PROGRESS.md`, `FINAL_DELIVERY.md`
- [x] Future AGI platform trace upload and dashboard screenshot — completed
      2026-12-23: first upload, V1.0.1 token/status fix, post-fix re-upload
      accepted (`evidence/day3-demo/PLATFORM_V1.0.1.md`; screenshots in
      `evidence/day3-demo/dashboard/`)
- [x] Git push / repository publication to independent repo `Wency-wbw/VeriFlow-Dev`
      (owner-confirmed; clean-clone verification passed)
- [ ] Competition submission — **not done, pending explicit user confirmation**
