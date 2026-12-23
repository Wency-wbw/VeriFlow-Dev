# VeriFlow-Dev × Future AGI Hacks — Competition Project Brief

- **Event:** Future AGI Hacks — Track 02 "Engineering at enterprise scale"
- **Team:** CW Nexus
- **Project:** VeriFlow-Dev — an evidence-gated coding agent with independent verification
- **Branch:** `competition/future-agi-2026`, started from frozen commit
  `5f679f996cc15bf6f1e806d3f6ee4dc7699f4b2e` (2026-12-22); delivery target 2026-12-25.
- **Strategy:** Maximum Reuse, Minimum Modification.

## 1. What VeriFlow-Dev is

A coding agent that edits a real repository, then proves the edit with an
*independent* verifier instead of trusting the model's claim:

1. **Requirement understanding** — the repository is indexed read-only and a plan
   with declared scope paths is produced.
2. **EGAR / ReasonFlow-style controlled execution** — each step's action
   (RETRIEVE / EDIT / TEST / REPAIR / ESCALATE / STOP) follows recorded decision
   rules and a bounded budget; model calls happen only inside the execution loop.
3. **Sandboxed execution & patching** — edits and test commands run in an isolated
   workspace copy with protected paths, scope checks, timeouts and truncation rules.
4. **Independent verification** — acceptance, regression, scope and tamper checks
   run outside the model's control; verdicts come from probe events and exit
   statuses, never from the model's self-report.
5. **Repair or honest stop** — failures feed verbatim diagnostics back for repair;
   rejected edits, tamper attempts, exhausted budgets and unresolved runs are
   reported as such, never as success.
6. **Evidence** — every run writes a `RunRecord` (task, plan, trajectory,
   verification checks, diff, usage, final verdict).

## 2. Reuse-first inventory (frozen, not rewritten)

Reused unchanged in substance from the pre-existing VeriFlow / OptiMind codebase:
Repository Understanding, Coding Agent Runtime, EGAR Controller, ReasonFlow
decision mechanisms, Independent Verification, Execution Sandbox, real-repository
Benchmark, Evidence Records, and the existing human-approval boundary.

Explicitly **not** done in this competition branch: no rewrite of Agent Runtime,
no change to EGAR mathematics or action space, no new agent roles, no new database,
no frontend/backend refactor, no benchmark expansion, no new large ablation study,
no self-hosted Future AGI platform deployment.

## 3. Historical vs new contributions (clear separation)

**Historical (pre-existing before 2026-12-22, not claimed as new):** everything
under `src/optimind/coding_agent/` (agent runtime, verification, sandbox, benchmark,
evidence model), the EGAR decision controller, the real-repo task set, and the
historical evidence under `docs/competition/infini2026/`.

**New in this competition branch (2026-12-22):**

| Area | Files | Nature |
|---|---|---|
| Future AGI trace adapter (Day 1) | `src/optimind/integrations/future_agi/{__init__,__main__,cli,config,exporter,trace}.py` | Converts a saved `RunRecord` into a metadata-only span tree (agent run, planning/LLM inference, EGAR decision, patch execution, independent verification, repair, final result); local-file and platform exports strictly separated; off by default |
| Evals + one minimal defect fix (Day 2) | `docs/.../evidence/day2-evals/`, `tests/test_coding_agent_failure_diagnosis.py`, `src/optimind/coding_agent/{sandbox,verification}.py` | 8 deterministic eval samples over real records, run by official `agent-learn eval`; found and fixed head-only output truncation that hid pytest's `FAILED` summary from recorded check details |
| Live demo + static page (Day 3) | `src/optimind/integrations/future_agi/demo_page.py`, `tests/test_future_agi_demo_page.py`, `docs/.../evidence/day3-demo/` | Four fresh live-gateway runs (success, tamper rejection, two honest non-success/mismatch runs kept), local traces, one self-contained English HTML page |
| Competition docs (Day 4) | `COMPETITION.md`, `PROGRESS.md`, `FINAL_DELIVERY.md` | This brief, progress log, delivery dossier |

No EGAR performance improvement is claimed. The Day-2 eval numbers are
assertion-level results on a small deterministic suite: 7/8 → 8/8 samples,
50/51 → 51/51 assertions, score 0.9804 → 1.0, plus 6 new regression tests. They do
not mean "zero hallucination" or "100% correct code".

## 4. Architecture

```mermaid
flowchart LR
    T[Requirement + real repo task] --> R[Repository understanding & plan]
    R --> L[Coding Agent Runtime / EGAR decision loop]
    L -->|EDIT / REPAIR| S[Execution Sandbox]
    S --> V[Independent Verification<br/>tamper · scope · regression · acceptance]
    V -->|fail: verbatim diagnostics| L
    V -->|pass / reject / stop| E[RunRecord evidence]
    E --> A[Future AGI trace adapter<br/>local file | platform]
    E --> P[Static English demo page]
    E --> Q[Official agent-learning-kit eval suite<br/>deterministic assertions]
    A --> D[Local trace JSON<br/>platform upload — accepted 2026-12-23]
    Q --> F[Eval JSON / Markdown]
```

Single-page source: `docs/competition/future-agi-2026/COMPETITION.md` (this file).
The runtime and verifier are pre-existing; only the adapter, eval suite, minimal
fix and static renderer are new.

## 5. Evidence map

| Claim | Evidence |
|---|---|
| Local traces from real recorded runs (not uploaded) | `evidence/day1-tracing/` and `evidence/day3-demo/traces/` |
| Real eval scores from official SDK | `evidence/day2-evals/eval-{before,after}.{json,md}` |
| Defect found and minimal fix | `evidence/day2-evals/NOTE.md`, `tests/test_coding_agent_failure_diagnosis.py` |
| Live end-to-end demo runs, including failures | `evidence/day3-demo/live-*/` and `NOTE.md` |
| Demo UI | `evidence/day3-demo/demo.html` |
| Delivery dossier | `FINAL_DELIVERY.md` |

## 6. Licensing, reuse and authorisation notes

- Third-party repositories used by the real-repo benchmark (itsdangerous, boltons,
  click) are only checked out into a local cache at pinned commits; they are not
  copied into this repository. Their license notes are carried in each task
  definition (`license_note`, e.g. itsdangerous BSD-3-Clause).
- Future AGI SDKs used: `fi-instrumentation-otel` and `agent-learning-kit 0.3.9`
  (Apache-2.0, official `github.com/future-agi/agent-learning-kit`, including the
  active `ai-evaluation` code under `src/fi/evals`). `agent-learning-kit` was
  installed into a separate `/tmp/alk-venv`; project dependencies were not changed.
- Team authorisation: CW Nexus members are the authors of this branch.
- Repository publication: the original repository remote and visibility are
  unchanged; this branch is **not pushed**. No private
  assets, credentials, prompts, model outputs or source code were uploaded to any
  external service in this sprint's evidence.
