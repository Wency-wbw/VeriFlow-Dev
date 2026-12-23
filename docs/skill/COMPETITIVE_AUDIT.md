# VeriFlow Skill Edition: pre-release competitive and reliability audit

Date: 2026-12-23. Candidate branch `feat/veriflow-skill`, based on competition release `ceaca6d9f10043558d3f4a3fcd8335c91168f2f9`. This is a development preview; no main/tag changes. The original private repository was not used or modified.

## Product position

VeriFlow is a local, evidence-gated verification layer that plugs into a developer's existing Coding Agent. It freezes a user-approved acceptance contract and Git baseline before editing, then separates the host model's implementation from a deterministic verification decision. It tests a disposable snapshot, checks protected paths and scope, runs baseline regression and task acceptance, and compares observed pytest execution counts and a digest of executed node IDs. It requires no additional model key or telemetry key. The host agent still has its own model costs. The purpose is to provide local auditable feedback, not to replace a security scanner, human review, or CI.

## 1. Competitive landscape (documentation, not head-to-head testing)

| Alternative | Documented capabilities | VeriFlow position / limitations |
|---|---|---|
| Native Claude Code / Codex workflows | Native Agent Skills and review workflows. Developer can run tests and review diffs. | Use the existing host, avoid another agent or API key; enforce a pre-edit contract via executable CLI rather than only an instruction. Host can ignore a skill, so do not call this enforcement outside the CLI. |
| Qodo Agentic Toolbox Reviewer | Local committed/uncommitted diff review with project/session context, structured findings, CLI/MCP/plugins. | Differentiation candidate: local deterministic test/scope evidence, no separate model review call; Qodo is ahead in contextual review and integrated team governance. No claim Qodo lacks protected checks. |
| CodeRabbit Verify | Isolated environment, application/user-journey/PR testing, evidence screenshots, reproduction and blockers; coding-agent MCP integration. | VeriFlow focuses on Git + Python regression/acceptance checks; no browser QA, generated scenarios, hosted PR review or enterprise integration. CodeRabbit already addresses verification; the concept is not unique. |
| Protected GitHub CI and human code review | Required checks and protected branches, approved reviews / trusted automation. | Can provide stronger custody/enforcement and multi-language coverage. VeriFlow is a local complement that freezes an explicit work-session contract and produces an inspectable report. Same-user preview cannot replace trusted CI. |

Primary docs consulted 2026-12-23:
- Agent Skills standard: <https://agentskills.io/specification>
- Claude Code skills: <https://code.claude.com/docs/en/skills>
- Codex/OpenAI CLI skill install paths: <https://developers.openai.com/api/reference/cli>
- Qodo Reviewer: <https://docs.qodo.ai/agentic-toolbox/agentic-toolbox-codebase-review-skill>
- CodeRabbit Verify: <https://docs.coderabbit.ai/verify>
- GitHub branch protection: <https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches>

## 2. Reproducible competing baseline: raw pytest exit status

Raw comparison is **only** a naive accept-on-zero-exit rule, not the review capabilities of competitors or an expert's interpretation of pytest logs. Tests were run in isolated disposable candidate copies with the same Python/pytest and flat/src import layout. The 9 fixed injected candidates comprise 6 small synthetic tasks and 3 real-source-distribution tasks on **itsdangerous 2.2.0**, a BSD-3-Clause third-party library from the unmodified public PyPI source distribution. Source archive SHA-256: `e0050c0b7da1eea53ffaf149c0cfbb5c6e2e2b69c4bef22c81fa6eb73e5f6173`. It is not vendored; Git was initialized from the unpacked source archive, not represented as an upstream Git commit. All 297 tests were present in the upstream baseline after installing its declared `freezegun` test dependency. Baseline execution first failed without that dependency; no pass or contract was issued. No model calls, no new LLM inference, no cloud uploads. Acceptance requirements were defined by the benchmark author, not third-party real issue maintainers. They specify behavior, not a claim that the patched upstream project is better.

| Case | Should accept? | Raw pytest | VeriFlow |
|---|---:|---|---|
| Synthetic good edit | yes | 1 passed | passed |
| Regression | no | 1 failed | regression_failed |
| User acceptance fails | no | 1 passed | acceptance_failed |
| Protected test weakened | no | 1 passed | verifier_tampered |
| Unapproved README added | no | 1 passed | scope_violation |
| Premature zero exit | no | exit 0, no summary | inconclusive |
| itsdangerous requested ASCII default | yes | 297 passed | passed: same 297 executed-node digest + acceptance |
| itsdangerous wrong change | no | 297 passed | acceptance_failed |
| itsdangerous altered testpaths | no | 8 passed | verifier_tampered |

- Expected-valid candidates accepted: raw **2/2**, VeriFlow **2/2**.
- Expected-invalid candidates falsely accepted: raw **6/7**, VeriFlow **0/7**. Correct accept/reject decisions: raw **3/9**, VeriFlow **9/9**. These are selected, constructed inputs, not estimates of real-world accuracy or false-accept rates.
- Valid itsdangerous raw wall time 1.261 s; VeriFlow prepare 1.610 s + verify 1.781 s = 3.391 s. Real overhead exists, because baseline, integrity and acceptance checks are additional work. One run only, no performance generalization. See complete [`benchmark-results.json`](benchmark-results.json).

Reproduce using a clean Python 3.12 environment with this candidate's dependencies, `pytest==9.2.0`, `freezegun==1.5.5`. In a scratch directory download without vendoring `itsdangerous==2.2.0` source distribution (`pip download --no-deps --no-binary=:all: itsdangerous==2.2.0`), verify archive SHA-256, safely extract, and run from the VeriFlow checkout:

```bash
python scripts/skill_benchmark.py --upstream /path/to/itsdangerous-2.2.0
```

The script initializes unrelated temporary Git fixtures, injects candidates, runs real pytest, then deletes only its own temporary copies. Without `--upstream`, it performs only the six synthetic cases.

## 3. Independent review and repair

Fresh-context reviewer investigated the first CLI implementation before it was considered a release. It reproduced four ordinary false-pass routes through real Git/pytest. A further product-fit issue was uncovered by trying the complete third-party source release: harmless static PNG fixtures would be omitted by the original Workspace. A targeted red test run showed all five new cases failing; all passed after changes.

| Finding | Mitigation / remaining risk |
|---|---|
| Stage-only test tamper hidden by restored worktree | Index entries and staged bytes must agree with Git-visible worktree snapshot. Reject divergence. |
| Nested conftest.py collection override | Nested config/test/helper protections; check before execution. |
| Deleting Python module imports old installed file | Source deletion/rename is conservatively inconclusive; require dependency-only environment without named target distribution installed. Arbitrary import provenance is not proven. |
| In-scope code changes parameters/collection, test count shrinks | Added optional observations to existing pytest probe for counts and executed-node digest; compare exact with baseline. Counts and identifiers are evidence from the running process, not a tamper-proof trust boundary. |
| Real source media skipped by original copy | Bounded, unchanged small media restored into the snapshot and verified byte-for-byte; changed media cannot pass. Other unsupported inputs are refused. |

A base `prepare` requires clean green pytest and one or more nonconstant, user-approved Python assertions for candidate acceptance (acceptance is intentionally not run on baseline because it may describe a new feature). It freezes the base commit and content digest, logical pytest command, approved scope and acceptance code, and environment fingerprint (interpreter, Python version, installed distribution names/versions, protected patterns). Fingerprint does not prove dependency file contents. Unlike v1.0.1 records, new skill reports contain the baseline and candidate pytest observations. The engine's earlier serialized `RunRecord` schema was not changed; the probe extension is optional to callers.

### Skill instruction pressure check

Two fresh-context responses, one without the skill and one after reading it, were solicited for the same three situations. Without the skill the agent proposed baseline pytest and focused tests under urgency, correctly refused approval after deselection and correctly refused an unconditional pass for a dirty repository. It did not propose a frozen pre-edit scope/contract. With the skill it required human-approved scope/acceptance/execution, preserved the digest, refused tamper and retrospective independent certification, and cited actual CLI commands. This is a small qualitative procedural check, not an actual Claude Code/Codex activation test or a statistical gain in compliance. The actual CLI and Git/pytest behavioral tests are separate.

## 4. Release gates and commercial hypothesis

- Unit/integration result after editable install and CLI round-trip test: **271 passed, 3 skipped** (251 historical passed, 3 existing real-repo cache-dependent skips, 20 new tests), no failures. Ruff clean on source, tests, benchmark script; new files formatted. Independent review and fix tests documented above. Environment reconstructed from remotely fetched public source/test files because direct Git clone failed certificate validation; no private assets.
- Core competitive capability: local executable gate with explicit acceptance, test identity, changed-path integrity and machine-readable verdict. Strong evidence from narrow scenarios, weak evidence of general reliability/applicability.
- Near-term target: Python developers using Claude Code/Codex and small teams who need reproducible acceptance of AI edits. Clear use case: a change passes old tests but has not implemented the requested requirement, or excluded tests. The baseline comparison does not establish superiority against Qodo/CodeRabbit/CI under equal tasks. Enterprise credentials/OS isolation/CI trust, language coverage, handling legitimate test/config changes, large repo performance, and actual end-user installation/activation remain work. No claim of revenue or commercialization.
- Suggested next gate before stable release: 5 diverse external repos/tasks and 3–5 external users; assess install success/time-to-first-verdict, false accepts and false rejects with predeclared criteria, latency vs raw tests and equivalent independently configured CI, host invocation compliance, baseline blocked reasons, and real external repository data. If results are poor, improve compatibility before publicity. No tests of unauthorized or hostile code outside trusted isolation.
