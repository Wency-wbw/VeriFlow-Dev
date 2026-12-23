# VeriFlow Skill Edition quickstart

Initial scope: trusted local Python 3.12+ Git repositories with pytest tests, flat or `src/` layout, clean green baseline, installed test dependencies in a fresh environment, no installed copy of the target application. POSIX (Linux/macOS); Windows native is unsupported. No separate LLM or Future AGI key required. Existing coding agent still uses its own model/plan. The verifier runs repository code, so review code and obtain permission before execution. It has best-effort subprocess limits, not OS-grade isolation.

## Install the preview

From a checkout of this feature branch (do not use the historic v1.0.1 tag):

```bash
python3.12 -m venv ~/.venvs/veriflow-skill
~/.venvs/veriflow-skill/bin/python -m pip install -e '.[dev]'
```

Run this in the **VeriFlow-Dev checkout**, not the target repository. The package keeps its historical `optimind` name; install also exposes the `veriflow` console command (`veriflow --help`). Use a clean environment and install the target's test dependencies after reviewing them; avoid installing the target project itself because imports may fall back to that installed copy. Set `PATH="$HOME/.venvs/veriflow-skill/bin:$PATH"` for the agent session or use the absolute interpreter path in both commands.

Copy the skill to the supported host:

```bash
# Claude Code (user scope)
mkdir -p ~/.claude/skills
cp -R skills/veriflow ~/.claude/skills/
# Codex (user scope)
mkdir -p ~/.agents/skills
cp -R skills/veriflow ~/.agents/skills/
```

Restart the agent. In Claude Code try `/veriflow` and the task; in Codex explicitly ask to use the `veriflow` skill. Host discovery/activation varies by version; these paths follow official documentation, not a certification of every host. Skill can also be used via the Python CLI without an agent.

## Worked example: verify an AI edit to a small calculator

In an already initialized and clean Git target containing `calc.py` with `add(a,b)` and existing passing `test_calc.py`, create a **new** directory outside the target for user-approved policy/evidence:

```bash
TARGET="$PWD"             # run from target Git root
STATE=$(mktemp -d)
POLICY="$STATE/policy.json"
CONTRACT="$STATE/contract.json"
cat > "$POLICY" <<'JSON'
{
  "scope": ["calc.py"],
  "acceptance": [
    {"id": "negative", "description": "Add a negative and positive integer", "code": "from calc import add; assert add(-2, 5) == 3"}
  ]
}
JSON
python -m optimind.coding_agent.skill_cli prepare --repo "$TARGET" --policy "$POLICY" --contract "$CONTRACT" --approve-execution
```

Use the actual output's `contract_sha256` as `APPROVED_DIGEST` and keep it separately; do not recalculate it from the file after editing. `baseline_passed` means the original pytest suite passed, not that the new feature exists. Candidate acceptance assertions are deliberately not run during prepare. Have the agent edit `calc.py`, then run:

```bash
python -m optimind.coding_agent.skill_cli verify --repo "$TARGET" --contract "$CONTRACT" --digest "$APPROVED_DIGEST" --approve-execution > "$STATE/report.json"
```

Check exit status immediately (`0` only for `passed`), then inspect the local JSON report. No report is uploaded. The CLI cannot determine whether your acceptance code represents the true business requirement; the owner must approve that before work starts. Keep the original digest and logs outside the writable checkout; for enforced gates, place the verifier, digest, and oracle in trusted CI or separate account custody.

## Compatibility limits

- Git-visible tracked + nonignored untracked files, bounded copy (5,000 paths, 32 MiB total, 512 KiB per file). Ignored untracked files are not part of the evidence; avoid relying on them. Unchanged small image/PDF assets are copied byte-for-byte. Media edits, Python source deletions/renames, executable files, symlinks/submodules, and incomplete snapshots fail closed. Staged paths must agree with the worktree. Contract and policy outside target. A clean baseline is required.
- Protected paths include existing tests and configuration; adding or editing tests as part of the same verified patch is not supported. No intentional lockfile, build config or dependency editing. Use a separate reviewed process for those cases.
- The baseline and candidate must use the same interpreter and distribution-version fingerprint; exact code identity of dependencies is not attested. Each regression/acceptance command has a 120-second limit (at most 10 acceptance commands; overall runtime can exceed 20 minutes).
- Local code runs with your user privileges; network suppression is best effort, not a firewall. Never test unknown/malicious repositories outside appropriate isolation. No claim of cryptographic attestation, absolute security or universal correctness.
