# Future AGI Dashboard screenshots (owner-provided)

These are real screenshots of the Future AGI project `veriflow-dev` after the
first OTLP upload of the two historical live-run traces (2026-12-22 runs,
uploaded during the 2026-12-23 cloud acceptance).

| File | Trace shown | Dashboard facts | Note |
|---|---|---|---|
| `dashboard-r2-before-token-fix.png` | R2 `run-20261222T173031Z-4f134a` | Status OK · `veriflow.outcome="passed"` · 54.7 s · Trace Tree + Agent Graph visible | **Before the V1.0.1 token fix**: dashboard shows 42.7K tokens (root + children), original RunRecord 21,356 |
| `dashboard-a3-before-token-fix.png` | A3 `run-20261222T174753Z-f0a572` | Status ERROR · `veriflow.outcome="verifier_tampered"` · 19.1 s · Trace Tree + Agent Graph visible | **Before the V1.0.1 token fix**: dashboard shows 5,860 tokens (root + children), original RunRecord 2,930 |

No credentials or secrets are visible. The dashboard `Cost: $0.00` field is not
an actual inference-cost statement (the runs used an authorised development
gateway and these records do not track cost).

V1.0.1 fixes the token aggregation; post-fix re-upload and a post-fix dashboard
screenshot are still pending the owner's credentialed run. See
`../PLATFORM_V1.0.1.md`.
