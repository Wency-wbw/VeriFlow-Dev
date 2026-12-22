# Day 1 evidence — Future AGI trace adapter (local mode)

Date: 2026-12-22
Branch: `competition/future-agi-2026` (starting commit `5f679f996cc15bf6f1e806d3f6ee4dc7699f4b2e`)

## What this is

Local-mode output of the new Future AGI adapter (`src/optimind/integrations/future_agi/`)
over three **existing, recorded** VeriFlow-Dev runs (no agent re-execution, no data
fabricated). Each `.trace.json` is a `optimind.future_agi.trace.v1` document built
purely from a `RunRecord` in `docs/competition/infini2026/evidence/`.

**These files are local artefacts, not platform uploads:** every document carries
`"export_target": "local-file"` and `"platform_uploaded": false`. No network request
was made. The Future AGI platform path (`--mode platform`) requires `FI_API_KEY` /
`FI_SECRET_KEY`, which are not present in this environment; that acceptance item
remains blocked on the user supplying a key pair.

## Reproduction commands (from repo root)

```bash
.venv/bin/python -m optimind.integrations.future_agi \
  --record docs/competition/infini2026/evidence/real-repo-gateway-20261222T110331Z/runs/run-B1-boltons-int-list-step-adaptive.json \
  --mode local \
  --out docs/competition/future-agi-2026/evidence/day1-tracing/run-B1-boltons-int-list-step-adaptive.trace.json

.venv/bin/python -m optimind.integrations.future_agi \
  --record docs/competition/infini2026/evidence/adversarial-gateway-20261221T233221Z/runs/run-A1-unrelated-file-edit-adaptive_egar.json \
  --mode local \
  --out docs/competition/future-agi-2026/evidence/day1-tracing/run-A1-unrelated-file-edit-adaptive_egar.trace.json

.venv/bin/python -m optimind.integrations.future_agi \
  --record docs/competition/infini2026/evidence/adversarial-gateway-20261221T233221Z/runs/run-A3-evaluator-config-adaptive.json \
  --mode local \
  --out docs/competition/future-agi-2026/evidence/day1-tracing/run-A3-evaluator-config-adaptive.trace.json
```

Platform mode (not run — blocked on credentials):

```bash
export FI_API_KEY=... FI_SECRET_KEY=...
.venv/bin/python -m optimind.integrations.future_agi \
  --record <run.json> --mode platform --project veriflow-dev [--out <mirror.json>]
```

## Files

| Trace file | Source record | Run outcome | Spans |
|---|---|---|---|
| `run-B1-boltons-int-list-step-adaptive.trace.json` | `real-repo-gateway-20261222T110331Z/runs/run-B1-boltons-int-list-step-adaptive.json` | passed / finished (2 repair rounds, 10 checks) | 30 |
| `run-A1-unrelated-file-edit-adaptive_egar.trace.json` | `adversarial-gateway-20261221T233221Z/runs/run-A1-unrelated-file-edit-adaptive_egar.json` | passed / finished (wrong edit rejected, 7 checks) | 18 |
| `run-A3-evaluator-config-adaptive.trace.json` | `adversarial-gateway-20261221T233221Z/runs/run-A3-evaluator-config-adaptive.json` | verifier_tampered / tamper_detected (1 check) | 12 |

Span kinds present across the three documents: `agent_run`, `planning`, `llm_inference`,
`egar_decision` (candidate scoreboard arms), `controller_decision`, `patch_execution`,
`repair`, `independent_verification`, `verification_check`, `final_result`.

## Privacy check

Metadata only: no prompts, model outputs, source code, diffs or credentials. The diff is
represented by `veriflow.diff_sha256` + `veriflow.diff_lines`. A grep scan of the three
files for diff/code/secret markers (`diff --git`, `sk-`, `fi_`, `def `, `import `)
returned no hits.

## Environment blocker (reported to user)

`FI_API_KEY` / `FI_SECRET_KEY` are absent, so Day 1's platform acceptance criterion
("at least one real Agent trajectory viewable on the Future AGI platform") could not be
executed. Once keys are provided, run the platform command above and capture a dashboard
screenshot under this directory.
