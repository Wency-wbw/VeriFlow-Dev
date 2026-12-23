---
name: veriflow
description: Use when a coding agent is about to edit a Python/pytest Git repository, or when a user requests an evidence-backed verdict for AI-generated code, a regression check, or detection of test tampering and out-of-scope edits.
---

# VeriFlow

Verify AI-authored changes against a human-approved contract using the real VeriFlow engine. A green test command alone is insufficient evidence of compliance with the task.

## Before editing: establish the contract

1. Locate the target Git root and check `git status --short`. If dirty and no original approved contract exists, stop and explain that a trustworthy pre-edit contract cannot be reconstructed retrospectively. If a valid original contract exists, go directly to verification. Never discard the user's work, stash, reset, or commit it on their behalf. For retrospective review, report ordinary test results as unverified by this skill.
2. Read requirements, inspect the existing tests and identify exact editable paths. Ask the user to approve scope, concrete acceptance assertions and execution of trusted Python code. Do not treat your own generated assertions as independent until the user approves them.
3. Confirm the engine and pytest are installed using the same Python 3.12+ environment that will run both phases. Read [installation and a worked example](references/quickstart.md) if needed. Do not install dependencies, download code, upload traces or run target code without permission. Use an isolated container for untrusted code; the engine is not a hardened sandbox.
4. Write an approved policy JSON **outside the target repository**, with an explicit `scope` and one or more Python assertion criteria. Place the new contract outside the repository as well. Run:

```bash
python -m optimind.coding_agent.skill_cli prepare \
  --repo "$TARGET" --policy "$POLICY" --contract "$CONTRACT" --approve-execution
```

Require exit 0 and `outcome: baseline_passed` (original pytest, not acceptance of a feature that may not exist yet). Save the exact `contract_sha256` in the conversation or user-controlled storage. Never regenerate, silently widen, replace or rehash the contract to make an edit pass. If baseline cannot be prepared, stop and report the blocker.

## Edit and verify

Make the smallest approved changes using the host coding agent. Preserve the original tests, test configuration and harness; do not remove tests, add deselection/skip hooks, or edit protected files to obtain a passing result. If a legitimate task needs a protected file changed, tell the user this first version does not support that verified workflow; do not weaken protection. Additional tests can be proposed separately but cannot replace the approved oracle.

With the same interpreter, original contract and original digest, run the actual verifier after editing:

```bash
python -m optimind.coding_agent.skill_cli verify \
  --repo "$TARGET" --contract "$CONTRACT" --digest "$APPROVED_DIGEST" --approve-execution
```

Use the actual process exit status and JSON, not a fresh test run or your own judgment, for the VeriFlow verdict. If a check fails, report it, and repair only within the original approved scope; rerun against the same contract. If the contract is invalid, the baseline is missing, the stage differs from the worktree, the case is unsupported, or verification cannot run, do not claim success. Do not fabricate a report or simulate its execution.

## Return to the user

| Output | Meaning |
|---|---|
| `passed` | The captured candidate satisfies this contract's measured regression and acceptance checks, within the declared scope and protection policy. |
| `verifier_tampered` / `scope_violation` | Changes violate protected paths or approved scope. Stop and disclose. |
| `regression_failed` / `acceptance_failed` | Evidence shows a check failed. Repair within scope or report failure. |
| `inconclusive` / `execution_error` | Evidence was incomplete, contradictory or unavailable. No verified pass. |

Report the base commit, candidate SHA-256, contract SHA-256, verdict, changed paths, check summaries and limitations. Keep evidence local by default. Never state that a pass proves bug-free or secure code, cryptographic attestation, or that the host agent consumed no tokens. This local gate is cooperative: a malicious same-user process can compromise policy, probes or evidence. Human/CI custody and OS isolation are required for hostile inputs.
