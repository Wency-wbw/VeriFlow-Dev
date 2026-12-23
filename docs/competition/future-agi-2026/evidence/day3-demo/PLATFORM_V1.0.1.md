# Future AGI cloud acceptance and V1.0.1 token/status fix

Date: 2026-12-23 · status: code fix verified locally; post-fix platform re-upload
pending credentialed run · release branch `release/v1.0.1` (not pushed yet)

## 1. Cloud acceptance (owner-provided Dashboard evidence)

Future AGI API access was approved and the two historical live-run records were
uploaded to project `veriflow-dev`. Owner-provided screenshots are under
`dashboard/`:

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

## 4. Post-fix re-upload (requires owner's Future AGI credentials)

The API keys are not present in the agent shell (only the owner has them), so
the post-fix upload has not been performed in this session. From the repo root,
with `FI_API_KEY` / `FI_SECRET_KEY` exported:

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

Expected dashboard token totals after re-upload: **21,356 (≈21.4K)** for R2 and
**2,930 (≈2.9K)** for A3, matching the original RunRecords; no OpenTelemetry
status-description warning should appear. Post-fix trace IDs and screenshots
must come from that real upload and are intentionally not fabricated here.
