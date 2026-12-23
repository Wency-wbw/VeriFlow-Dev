# Future AGI Dashboard screenshots (owner-provided)

Real screenshots of the Future AGI project `veriflow-dev`. The traces behind
them are exports of the two 2026-12-22 historical live runs (`run-20261222T173031Z-4f134a`
= R2, `run-20261222T174753Z-f0a572` = A3) made over OTLP on 2026-12-23 during
cloud acceptance. They are metadata-only exports of already recorded runs, **not**
newly generated inference.

| File | Upload | Dashboard facts |
|---|---|---|
| `dashboard-r2-before-token-fix.png` | first upload | Status OK · `veriflow.outcome="passed"` · 54.7 s · Trace Tree + Agent Graph visible · **42.7K tokens shown** (root + children), original RunRecord 21,356 |
| `dashboard-a3-before-token-fix.png` | first upload | Status ERROR · `veriflow.outcome="verifier_tampered"` · 19.1 s · **5,860 tokens shown**, original RunRecord 2,930 |
| `dashboard-r2-after-token-fix.jpg` | post-fix re-upload | Status OK · `passed` · 54.7 s · **Total tokens 21.4K** (= 21,356, the recorded value) · Trace Tree + Agent Graph visible |
| `dashboard-a3-after-token-fix.jpg` | post-fix re-upload | Status ERROR · Error `verifier_tampered` · 19.1 s · **Total tokens 2,930** (= the recorded value) · tree children 2,022 + 908 = 2,930 · Trace Tree + Agent Graph visible |

Cross-checks between the post-fix screenshots and the committed traces:

- R2 shows `veriflow.diff_sha256` `979c7a588324f4a0ea1841872ff03516df70aa03fe21fb5e7ca3c0b8d6c3bc6`
  and `veriflow.repo_head` `096c8d42545d3b68ea21a4f890fb2b2d8979c0bd`, identical to the
  committed R2 record and to `../traces-v1.0.1/r2-platform-upload.trace.json`.
- A3 shows `veriflow.diff_sha256` `0418655bda72aa66c08e7f1da0a822a5592f3498c6a4be82a8e928ff57a512b7`,
  identical to the committed A3 record and to `../traces-v1.0.1/a3-platform-upload.trace.json`.
- Both screenshots list four `veriflow.agent_run` traces — the two pre-fix and the
  two post-fix uploads. Every historical cloud trace was kept; none was deleted.
- The UI abbreviates large totals (`21.4K` = 21,356; `#11.1K` = 11,128) and rounds
  leaf values; the committed RunRecords and trace files hold the exact numbers.

No credentials or secrets are visible, and the images carry no EXIF/GPS/author
metadata. The dashboard `Cost: $0.00` field is **not** an actual inference-cost
statement: the runs used an authorised development gateway and these records do
not track cost.

Post-fix platform acceptance details are in `../PLATFORM_V1.0.1.md`. Whether the
OpenTelemetry status-description warning still appears at upload time could not
be confirmed from a console log (none was retained); the code change that
removes it is covered by the unit test
`test_platform_status_omits_description_for_non_error`.
