# Future AGI cloud acceptance and V1.0.1 token/status fix

Date: 2026-12-23 · status: **closed** — the V1.0.1 fix is released, the fixed
traces were re-uploaded by the owner with their credentials and accepted on the
platform; post-fix screenshots and local mirrors of the uploads are committed.
Branch `release/v1.0.1`.

## 1. Cloud acceptance (owner-provided Dashboard evidence)

Future AGI API access was approved and the two historical live-run records were
uploaded to project `veriflow-dev`. Owner-provided screenshots of that **first
upload** are committed as `dashboard/dashboard-*-before-token-fix.png`:

- **R2** (`run-20261222T173031Z-4f134a`): Status **OK**, `veriflow.outcome`
  `passed`, duration **54.7 s**, Trace Tree and Agent Graph visible.
- **A3** (`run-20261222T174753Z-f0a572`): Status **ERROR**,
  `veriflow.outcome` `verifier_tampered`, duration **19.1 s**, Trace Tree and
  Agent Graph visible.
- API authentication and OTLP export worked. During upload an OpenTelemetry
  warning appeared about a status description on a non-ERROR status.
- **Token mismatch observed:** dashboard showed **42.7K** for R2 vs the original
  RunRecord **21,356**, and **5,860** for A3 vs the original RunRecord
  **2,930**. Both are exactly 2× the record (R2: 42,712 = 2 × 21,356; A3: 5,860
  = 2 × 2,930).
- The dashboard `$0.00` cost field is not a real inference cost: the runs were
  made through an authorised development gateway and cost is not tracked.
- These uploads are metadata-only exports of the 2026-12-22 live runs; they are
  **not** newly generated inference.

## 2. Root cause

The Future AGI dashboard aggregates the standard GenAI attribute
`gen_ai.usage.total_tokens` across every span in the trace tree. The adapter set
that attribute on the root `veriflow.agent_run` span (run total) **and** on the
leaf LLM spans (per-step deltas), so the aggregate counted the run twice:

- R2: root 21,356 + `llm_inference.planning` 11,128 + `llm_inference.step2.EDIT`
  10,228 = 42,712 → displayed 42.7K.
- A3: root 2,930 + `llm_inference.planning` 2,022 + `llm_inference.step2.EDIT`
  908 = 5,860 → displayed 5,860.

The leaf deltas sum to the recorded total by construction (planning is
`total_tokens - sum(step.tokens_delta)`), so the standard attribute belongs only
on the leaf LLM spans.

## 3. Minimal fix (V1.0.1)

No RunRecord, EGAR, verifier, benchmark or historical result was changed.

1. `src/optimind/integrations/future_agi/trace.py`: removed
   `gen_ai.usage.total_tokens` from the root span attributes. The root keeps the
   custom `veriflow.tokens` run total for display/inspection; standard
   `gen_ai.usage.total_tokens` remains only on LLM leaf spans.
2. `src/optimind/integrations/future_agi/exporter.py`: default status factory
   only passes a description for `ERROR`; non-error spans use
   `Status(StatusCode.OK)` with no description (removes the OpenTelemetry
   warning).
3. `tests/test_future_agi_adapter.py`: 2 new regression tests —
   `test_root_span_does_not_duplicate_gen_ai_token_total` and
   `test_platform_status_omits_description_for_non_error`.

Local verification:

- R2 fixed trace: root `veriflow.tokens` = 21,356; root standard usage attribute
  absent; LLM leaf sum = 21,356; 22 spans.
- A3 fixed trace: root `veriflow.tokens` = 2,930; root standard usage attribute
  absent; LLM leaf sum = 2,930; 12 spans.
- Fixed traces: `traces-v1.0.1/r2-adaptive-fixed.trace.json` and
  `traces-v1.0.1/a3-adaptive-fixed.trace.json` (local-file, not uploaded).
- Pre-fix traces remain untouched in `traces/` for comparison.
- Full delivery suite: **254 passed** (252 + 2 new regression tests).

## 4. Post-fix re-upload and platform acceptance

The re-upload was executed by the project owner with their own Future AGI
credentials (the keys were never present in the agent session or in this
repository). From the repository root:

```bash
pip install -e ".[future-agi]"

python -m optimind.integrations.future_agi \
  --record docs/competition/future-agi-2026/evidence/day3-demo/live-r2-adaptive/runs/run-R2-itsdangerous-compactjson-adaptive.json \
  --mode platform --project veriflow-dev \
  --out docs/competition/future-agi-2026/evidence/day3-demo/traces-v1.0.1/r2-platform-upload.trace.json

python -m optimind.integrations.future_agi \
  --record docs/competition/future-agi-2026/evidence/day3-demo/live-a3-adaptive/runs/run-A3-evaluator-config-adaptive.json \
  --mode platform --project veriflow-dev \
  --out docs/competition/future-agi-2026/evidence/day3-demo/traces-v1.0.1/a3-platform-upload.trace.json
```

**Observed on the real dashboard after the re-upload** (screenshots committed as
`dashboard/dashboard-r2-after-token-fix.jpg` and
`dashboard/dashboard-a3-after-token-fix.jpg`):

- **R2** — Status **OK**, duration **54.7 s**, **Total tokens 21.4K**
  (the platform's rendering of 21,356, the recorded value), `veriflow.outcome`
  `passed`, `veriflow.policy` `adaptive`, `veriflow.repo_head` `096c8d42…`,
  `veriflow.diff_sha256` `979c7a58…`; Trace Tree shows
  `veriflow.planning` → `llm_inference.planning` (#11.1K, the 11,128 delta),
  `decision.step1.RETRIEVE`, `patch_execution.step2` →
  `llm_inference.step2.EDIT` (the 10,228 delta), `decision.step2`; Agent Graph
  visible.
- **A3** — Status **ERROR**, Error `verifier_tampered`, duration **19.1 s**,
  **Total tokens 2,930** (exactly the recorded value), `veriflow.outcome`
  `verifier_tampered`, `veriflow.diff_sha256` `0418655b…`; tree shows
  `llm_inference.planning` (#2,022) and `llm_inference.step2.EDIT` (#908),
  which sum to the displayed 2,930; Trace Tree and Agent Graph visible.
- The 2× double count is gone: for A3 the displayed total equals the RunRecord
  exactly, and for R2 it equals the recorded 21,356 as far as the UI's `21.4K`
  rounding shows.
- **This is a display/accounting fix only.** It does not change inference
  speed, model calls or token usage: it removes a duplicate aggregation of the
  same numbers. It is not an inference-efficiency improvement.
- **Local mirrors of the two uploads are committed:**
  `traces-v1.0.1/r2-platform-upload.trace.json` (written 2026-12-23T14:25:36Z)
  and `traces-v1.0.1/a3-platform-upload.trace.json` (14:26:09Z). Both carry
  `export_target="future-agi-platform"`, `platform_uploaded=true`, 22 / 12
  spans, root `veriflow.tokens` 21,356 / 2,930 with **no** standard
  `gen_ai.usage.total_tokens` on the root, and LLM leaf deltas summing to those
  totals. Their `veriflow.diff_sha256` / `veriflow.repo_head` attributes match
  the dashboard screenshots, tying screenshot, upload and committed RunRecord
  together.
- The platform trace list shows four `veriflow.agent_run` traces — the two
  pre-fix and the two post-fix uploads. All historical cloud traces were
  retained; **none was deleted**.
- **OpenTelemetry warning:** no console log of the post-fix upload was retained
  in this environment, so the warning's disappearance is *not* claimed from
  observation. The code path is covered by
  `test_platform_status_omits_description_for_non_error`, which exercises the
  production default status factory (non-error → `Status(StatusCode.OK)` with no
  description; error → ERROR with description).
- The dashboard `Cost: $0.00` field is not an actual inference-cost statement,
  and these uploads remain exports of the 2026-12-22 recorded live runs, not
  newly generated inference.

What did not change: RunRecords, EGAR mathematics, the core agent, the
independent verifier and all historical experiment results are byte-identical to
the original private repository (RunRecord hashes re-verified for R2, A3, B1, A1
and the Day-2 after-fix record).
