# VeriFlow Skill Edition Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Expose the existing verification engine as a portable, evidence-backed skill.
**Architecture:** A pre-edit contract captures a trusted Git reference and a user-approved scope and criteria. A post-edit CLI constructs a baseline and candidate in a disposable workspace, delegates the verdict to `optimind.coding_agent.verification.verify`, and emits machine-readable evidence.
**Tech Stack:** Python 3.12+, Git, existing Pydantic and pytest; Agent Skills open format.
**Spec:** docs/superpowers/specs/2026-12-23-veriflow-skill-design.md

## Constraints
- Public repo feature branch only; preserve main/tag and private development repository. No model calls, cloud uploads, dependency or core rewrite.
- Initial supported target is ordinary Git Python/pytest repo on POSIX with already-installed dependencies. Reject unsupported inputs explicitly.
- Human approval before executing target code and before edits. Local report != security attestation.

## Review focus
- Contract/report local tampering, stale or missing baseline; do not call it tamper-proof.
- Dirty baseline, committed/untracked/deleted changes, symlinks, submodules, binary/large/skipped files; refuse unsupported or incomplete snapshot, not silently pass.
- Protected tests/config, nested test files, changes outside allowlist, tests that skip or exit zero early, zero-test collection.
- No acceptance criterion or blank command, failed acceptance/regression, missing dependency or timeout; no pass.
- Candidate/source changes while verification is running; report scoped to snapshot and reject observed drift. Never overwrite a user's files.

### Task 1: Baseline and contract
Files: create `src/optimind/coding_agent/skill_cli.py`, `tests/test_skill_cli.py`.
- [ ] Test clean vs dirty prepare, exact commit, missing/invalid policy, changed digest and outside-repo state.
- [ ] Implement `prepare` and `verify` CLI interface; SHA-256 contract bound to base, criteria, scope; validate input before execution. Use no shell interpolation; no unrelated changes. Fail closed for incompatible projects.
- [ ] Execute tests red then green; inspect source copy behavior and enforce fidelity; commit coherent changes.

### Task 2: Existing verifier adapter
- [ ] Test good patch, failed regression, failed acceptance, protected test/config edits, out-of-scope committed/untracked/deleted paths, early exit, skipped/zero tests, unsupported snapshots.
- [ ] Construct baseline and candidate copies from Git-tracked files and nonignored new paths, using existing `Workspace` and `verify`. Explicitly check input completeness and protect nested tests/config; use user approved pytest and acceptance. Baseline checks before edits, candidate checks after edits. Never mutate target or run arbitrary unauthorized commands.
- [ ] Verify structured verdict, nonzero CLI exit for all nonpass, evidence includes raw checks/identities and limitations. Test source remains unchanged. Commit.

### Task 3: Skill, documentation, competitive evaluation
- [ ] Add `skills/veriflow/SKILL.md` standard metadata/name, activation workflow, user approvals, honest status, installation for Claude Code and Codex. README quickstart/link, reproducible example and limitations.
- [ ] Run behavioral tests on real CLI with clean sample and bad changes. Compare same fixtures against raw pytest; report denominator, false accepts/rejects, time, limitations. Distinguish tests of engine from tests of host model activation.
- [ ] Document competitor feature comparison using official sources (CodeRabbit Verify, Qodo Reviewer, native review + protected CI); avoid superiority claims without head-to-head measurements.
- [ ] Run as much existing suite as the available environment supports, scan diff and check skill structure. Publish only a feature branch / draft PR for review, no merge/tag/release until gates proven.

## Execution rulings and evidence (2026-12-23)

- Direct Git clone failed SSL certificate verification; reconstructed the 35 public Python source files and 17 test files from the immutable v1.0.1 SHA via GitHub's connector. Historical binaries/evidence remained untouched in the remote tree. Local Git hashes describe the reconstruction, not the upstream commit.
- The original suite here had 251 passed and 3 cache-dependent skips. The 15 initial CLI cases passed after an import-error RED. Independent reviewer reproduced four false PASS cases; five targeted red cases (including a new real-project media compatibility case) failed before fixes and passed after fixes. Actual CLI round trip also passed. The final suite is reported in `docs/skill/COMPETITIVE_AUDIT.md`.
- Ruling: restore bounded **unchanged** inert media assets instead of refusing a complete repo merely because it has documentation PNGs. Existing large/binary omissions must never silently pass; media edits, source deletion/rename and unsupported file modes remain blocked.
- Ruling: add 11 lines to the existing verifier's optional probe/observation API to report test-node digest and counts. Existing serialized RunRecord schema unchanged. Compare against baseline to catch disappearing tests. No EGAR/runtime rewrite.
- Ruling: staged entries must agree with the worktree where staged changes exist; same-user process and installed import path limitations remain explicit. No full dependency attestation. Formal tag and stable release deferred pending external host/user feedback.
- Native implementation with one independent review and qualitative paired skill-guidance check through separate contexts. No actual Claude Code or Codex host session was run. No broad commercial superiority claim. Real package source archive tested locally, not published or vendored.
