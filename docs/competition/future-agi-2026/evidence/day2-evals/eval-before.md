# veriflow-day2-before

- Source: `docs/competition/future-agi-2026/evidence/day2-evals/eval_suite.json`
- Source status: failed
- Source score: 0.9804
- Source schema: agent-learning.cli.v1
- Findings: 1
- Cases: 8

## Harness Diagnosis

| Field | Value |
| --- | --- |
| Taxonomy | execution_tooling_context_lifecycle_observability_verification_governance |
| Primary layers | verification |
| Research sources | https://arxiv.org/abs/2606.06324, https://arxiv.org/abs/2606.05922, https://arxiv.org/abs/2606.06284, https://arxiv.org/abs/2606.06473 |

### Harness Layers

| Layer | Status | Confidence | Signals | Weak signals |
| --- | --- | --- | --- | --- |
| verification | verified | 0.5 | eval_assertion_failed | n/a |

### Repair Operators

| Layer | Operator | Status | Evidence |
| --- | --- | --- | --- |
| verification | tighten_verification_and_regression_gate | validated | eval_assertion_failed |

### Diagnosis Actions

| Action | Label | Target layers | Command |
| --- | --- | --- | --- |
| report_harness_diagnosis | Report Harness Diagnosis | verification | agent-learn report docs/competition/future-agi-2026/evidence/day2-evals/eval_suite.json --outpu... |

## Findings

| Level | Type | Metric | Check | Expected | Actual | Case |
| --- | --- | --- | --- | --- | --- | --- |
| error | eval_assertion_failed | n/a | n/a | FAILED | 退出码 1，失败 1 项（基线允许 0 项）；输出：........................................................................ [ 24%] .................................. | 8 |
