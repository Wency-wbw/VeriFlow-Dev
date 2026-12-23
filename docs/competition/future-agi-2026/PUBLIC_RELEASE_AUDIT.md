# Public Release Audit — VeriFlow-Dev × Future AGI Hacks

Date: 2026-12-22 · branch `competition/future-agi-2026` (pre-audit HEAD `48fde0c`)
Scope: final public-delivery gate review only. No feature work, no EGAR/Agent
architecture change, no push / remote creation / repository publication /
competition submission.

Candidate release copy (outside this repository, isolated):
an isolated directory outside this repository (fresh single-commit git repo, no remote).

## Gate summary

| # | Gate | Status | Evidence / notes |
|---|---|---|---|
| 1 | Original repo and branches intact | **PASS** | Branch chain `5f679f9` → `055cdf6` → `d1da292` → `c1c9bb5` → `48fde0c` verified; `main` and `competition/infini-agent-2026` unchanged; user's unstaged `.gitignore` (mtime/sha unchanged) and untracked `uv.lock` preserved; audit added only this file, `tool-provenance.json` and one NOTE line in a separate commit |
| 2 | Official Future AGI tool usage is provable | **PASS (local)** | `evidence/day2-evals/tool-provenance.json`: `agent-learning-kit 0.3.9`, author Future AGI, Apache-2.0, Project-URL `github.com/future-agi/agent-learning-kit`, `agent-learn doctor` exit 0 with consolidation claims; eval schema `agent-learning.cli.v1` / suite `agent-learning.eval.v1`. Official repo states the kit is Future AGI's local-first SDK/CLI and consolidates the active `ai-evaluation` code under `src/fi/evals`. The suite ran unmodified through `agent-learn eval` |
| 2b | Event-specific written rules / cloud-upload requirement | **UNCONFIRMED** | The hackathon rule text was not retrievable from this environment; cannot confirm whether judges additionally require a platform dashboard or a specific legacy SDK name. Cloud dashboard is absent (keys pending approval), not fabricated |
| 3 | Secrets / credentials audit | **PASS** | Working tree + all 235 historical commits (added lines) scanned for `sk-ant-*`/`sk-*`, `ghp_*`, `AKIA*`, private keys, long Bearer tokens, credential assignments: no real key found. Historical hits are benign (docs placeholder `replace-locally-never-commit-real-key`, a secret-scanner code line, base64 in old bundled venv). Candidate scan clean; test files contain only synthetic fixtures (`"sk-ant-api03-" + "A"*40`, `sk-ABCDEFGHIJKLMNOPQRST`) for redaction/execution tests |
| 3b | Personal information / local paths | **PASS (candidate)** | Candidate: absolute home-directory paths in four eval output files sanitized; individual member names and GitHub handle removed from candidate docs (team credited as "CW Nexus"). Remaining `@` strings are `*.example.invalid`, the public model label `deepseek-v4.1-flash@open.bohrium.com`, and Future AGI package metadata. Note: **the original branch still contains local home-directory paths in its committed eval outputs** — publish the candidate, not the original branch |
| 3c | Unauthorised code / private research data | **PASS (candidate)** | Candidate contains only coding-agent + agent + Future AGI integration source (35 modules), the relevant 17 test files, and sprint evidence. Excluded: historical scheduling core, `experiments/`, `outputs/`, `finals_*`, `competition_delivery/`, `competition_release/`, `surveys/`, `web/`, historical competition docs/evidence, `.env`, old videos, parent workspace (2.1 GB) |
| 3d | Third-party copyright / license of dependencies | **PASS (with license gate below)** | Benchmarked repos (itsdangerous, boltons, click) are not vendored; pinned commit + license notes live in task definitions. Evidence diffs contain only small patch hunks. Future AGI SDKs are Apache-2.0 |
| 4 | Minimal independent public repo designed & created | **PASS** | Candidate = README + `pyproject.toml` + `src/optimind` (35 modules) + `tests` (17 files) + 3 management docs + sanitized evidence + this audit; own single local commit, no remote |
| 5 | Clean-environment install and run | **PASS** | Fresh `/tmp/veriflow-candidate-venv`: `pip install -e ".[dev]"` + `pytest -q` → **252 passed**. Audit fix in candidate only: `dev` extra adds `opentelemetry-api>=1.20` so the platform-emission unit test works in a minimal environment (original repo untouched) |
| 6 | Demo cases and evidence reproduce | **PASS (offline) / PARTIAL (live)** | Offline from committed records in clean env: regenerated R2/A3 local traces identical except `generated_at`; `demo.html` byte-identical; `agent-learn eval` rerun → 8/8 cases, 51/51 assertions, score 1.0. Live from clean candidate: A3 re-ran to `verifier_tampered/tamper_detected` (matches author expectation); R2 live retried twice hit external `ProviderError(TIMEOUT)` from the development gateway (probe itself OK) — recorded R2 pass is preserved, live re-run not confirmed this pass. Live runs need authorised gateway credentials and are non-deterministic |
| 7 | README historical-vs-new / claim accuracy | **PASS** | README (candidate root) and `FINAL_DELIVERY.md` separate reused historical work from the four sprint deliverables; Day-2 numbers stated as 7/8→8/8 samples, 50/51→51/51 assertions, 0.9804→1.0, 6 regression tests; no EGAR performance-gain claim; traces explicitly local-file, `platform_uploaded=false`; platform pending approval |
| 8 | Final English 2–3 minute demo video | **FAIL — 视频未完成** | No English Future AGI demo video exists in the repo or candidate; only the script in `FINAL_DELIVERY.md` §4. Existing 30 s/60 s Chinese videos under `finals_research/` belong to a previous competition and are excluded. No claim of a generated video is made |
| 9 | License for public release | **FAIL (blocking)** | No root `LICENSE`/`COPYING` in the source repository and no license grant recorded; candidate intentionally ships without a license. Project owner must choose a license before any public release |
| 10 | Publication / push / submission | **PASS (held)** | Nothing pushed, no remote created, repository visibility unchanged, no competition submission sent; Future AGI cloud upload not attempted |

## Publication blockers (in order)

1. **License** — choose and add a license (and any required third-party notices).
2. **Demo video** — record the 2–3 minute English video from `demo.html`/live
   records and verify duration, readability and consistency with `RunRecord`.
3. **Platform evidence (pending approval)** — if required by judges, provide
   `FI_API_KEY`/`FI_SECRET_KEY`, run `--mode platform`, and save real dashboard
   screenshots + trace/run id mapping; configuration only, no architecture change.
4. **Event rule confirmation** — confirm the hackathon's official evaluation tool
   wording and whether local `agent-learn eval` plus cloud trace evidence is
   sufficient.
5. Optional: retry live R2 when the development gateway is responsive, or keep the
   recorded pass with the timeout attempts documented.

## Overall verdict

**NOT READY to publish yet** — code, evidence, clean install and offline
reproduction pass; blocked by license, missing English demo video, pending
Future AGI platform keys, and unconfirmed event-specific rule text. Candidate copy
is ready for owner review in the isolated release-candidate directory.
Nothing was pushed or published.


## Post-audit release addendum (2026-12-22)

The release blockers above were handled after the owner's explicit confirmation:

- **License (gate 9): RESOLVED.** The project owner confirmed Apache License 2.0
  and contributor authorization for CW Nexus contributors (Wency-wbw, liuchang).
  `LICENSE` (full Apache 2.0 text), `NOTICE` and author information in `README.md`
  were added to the release candidate. Third-party packages remain external
  dependencies and are not relicensed or vendored.
- **Demo video (gate 8): RESOLVED.** English narrated 1080p video produced from
  the committed evidence: `video/veriflow-dev-demo.mp4` (2:35.9; transcript and
  data sources in `video/VIDEO_NOTES.md`).
- **README (gate 7):** finalized with the required sections and explicit
  distinctions between 1239 original-repo tests and 252 standalone tests,
  historical records and live reruns (including the R2 gateway timeout retries),
  local Future AGI evaluation and pending cloud upload, and the static nature of
  `demo.html`.
- **Publication (gate 10):** candidate pushed only to the independent repository
  `Wency-wbw/VeriFlow-Dev` after setting it Private; verification from a clean
  remote clone; then changed to Public. The original `Wency-wbw/optimind`
  repository and all its branches remain Private and were not pushed to.
- **Still pending / unconfirmed:** Future AGI cloud access (no upload, no
  dashboard claimed) and the unconfirmed event-specific written rule text.
  *(2026-12-23: the cloud-access item is superseded — see the V1.0.1 addendum
  below; the event-rule text remains unconfirmed.)*


## V1.0.1 addendum (2026-12-23)

- **Future AGI cloud access: RESOLVED / ACCEPTED.** Access was approved; the two
  historical live-run traces (R2, A3) were uploaded to project `veriflow-dev` and
  the dashboard shows Trace Tree + Agent Graph (R2 Status OK / `passed` / 54.7 s;
  A3 Status ERROR / `verifier_tampered` / 19.1 s).
- **Token double count found and fixed (V1.0.1).** The first upload aggregated
  `gen_ai.usage.total_tokens` across root and leaf spans (R2 displayed 42.7K vs
  record 21,356; A3 5,860 vs 2,930 — exactly 2×). The fix keeps the run total
  only in the custom root attribute `veriflow.tokens` and stops setting an
  OpenTelemetry status description on non-error spans; 2 regression tests. This
  is a display-accounting fix, not an inference-efficiency improvement.
- **Post-fix re-upload accepted.** The owner re-uploaded the fixed traces; the
  dashboard now shows **21.4K (= 21,356)** for R2 and **2,930** for A3, matching
  the RunRecords, with all four traces (pre- and post-fix) retained. Real
  screenshots (before/after) and upload mirrors are committed under
  `evidence/day3-demo/dashboard/` and `evidence/day3-demo/traces-v1.0.1/`;
  details in `evidence/day3-demo/PLATFORM_V1.0.1.md`. The post-fix upload
  console log was not retained, so the OpenTelemetry warning's removal is
  evidenced by the unit test, not by a log.
- **Deliverables refreshed:** `video/veriflow-dev-demo.mp4` (2:57.1; dashboard
  slide uses post-fix screenshots), `demo.html` banner regenerated (generator +
  test updated), `README.md`, `FINAL_DELIVERY.md`, `PROGRESS.md` Day 5.
  Standalone suite **254 passed**, Ruff clean; RunRecords, EGAR, core agent,
  independent verifier and historical experiment results unchanged.
- **Still unconfirmed:** the event-specific written rule text and competition
  submission (not sent, awaiting explicit user confirmation).
