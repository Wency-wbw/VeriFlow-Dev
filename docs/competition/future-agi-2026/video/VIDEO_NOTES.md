# Demo video — VeriFlow-Dev × Future AGI Hacks

File: `veriflow-dev-demo.mp4`
Duration: **2:35.9** (within the required 2–3 minutes)
Format: 1920×1080 H.264 video + AAC English narration (macOS `say`, voice Samantha)
Generated: 2026-12-22 from the committed run records, local traces, static
`demo.html` and official `agent-learn eval` results in this repository. No
recorded value was altered for the video.

## Narration transcript

1. Coding agents often say they fixed something. In enterprise repositories, a
   success claim is not evidence. VeriFlow-Dev is an evidence-gated coding
   agent: every edit is checked by an independent verifier. All numbers here
   come from committed run records.
2. The pipeline is: requirement understanding and a scoped plan; an EGAR-style
   decision loop with a bounded budget; a sandboxed patch and test run;
   independent tamper, scope, regression and acceptance checks; then repair or
   an honest stop. Each run writes a structured record. The runtime, verifier
   and EGAR controller predate this hackathon and are reused unchanged in
   substance.
3. Case one is a recorded live run from December twenty-second on the
   itsdangerous repository, using a real development gateway, not a scripted
   provider. Task R2: expose CompactJSON with two import paths and compact JSON
   output. Four file edits, two model calls, twenty-one thousand tokens,
   fifty-four point seven seconds. The verifier ran eleven checks including a
   two-hundred-ninety-seven-test regression suite. All passed.
4. Here is the actual diff: forty-four lines across four files. Verification is
   independent: tamper and scope checks, the full original suite, two acceptance
   checks, post-execution re-checks, and four proposed model checks. The Future
   AGI trace has twenty-two local spans from agent run to final result.
5. Case two is a wrong modification. The task forbids changing protected
   evaluator files, yet the model added a deselect flag to pytest dot ini to
   hide a failing test. The tamper check detected the protected path change.
   Outcome: verifier tampered, stop code tamper detected, claims success false.
   The bad edit is rejected.
6. We also evaluate claim-versus-evidence consistency with eight deterministic
   samples, scored locally by the official Future AGI agent-learning-kit CLI.
   That suite exposed a real defect: failing check details were truncated from
   the head only, dropping pytest's FAILED summary. After a minimal head-and-tail
   fix and six regression tests, the score moved from seven of eight samples and
   fifty of fifty-one assertions, zero point nine eight zero four, to eight of
   eight and fifty-one of fifty-one, score one point zero. This is a small
   suite, not a claim of zero hallucination.
7. Future AGI cloud access is pending approval, so every trace is a local-file
   export with platform uploaded false. Nothing was uploaded; no dashboard is
   claimed. Evaluation also ran locally, without an API key. The demo page on
   the right is static, generated from committed records; it is not a live
   interactive system.
8. We keep failures too: one policy-limited failure and one expectation
   mismatch are listed on the page. In the final audit, a clean-candidate live
   rerun reproduced the tamper rejection; two retries of the success case hit an
   external gateway timeout, recorded rather than hidden. The original
   development repository has one thousand two hundred thirty-nine tests
   passing; this standalone delivery repository has two hundred fifty-two.
   Apache two point zero licensed. Thank you.

## Evidence used on screen

- Case 1: `evidence/day3-demo/live-r2-adaptive/runs/run-R2-itsdangerous-compactjson-adaptive.json`
- Case 2: `evidence/day3-demo/live-a3-adaptive/runs/run-A3-evaluator-config-adaptive.json`
- Additional kept runs: `evidence/day3-demo/live-b1-adaptive/`, `live-a1-egar/`
- Local traces: `evidence/day3-demo/traces/*.trace.json`
- Eval before/after: `evidence/day2-evals/eval-before.json`, `eval-after.json`
- Static page: `evidence/day3-demo/demo.html`
- Retry timeout record: `PUBLIC_RELEASE_AUDIT.md` gate 6

## Explicit distinctions shown in the video

- Recorded live run (2026-12-22) vs historical/pre-sprint run records.
- Local Future AGI trace/evaluation vs Future AGI cloud upload (pending approval,
  nothing uploaded).
- Static `demo.html` evidence page (not a live interactive system).
- Original development repository (1239 tests) vs this standalone delivery
  repository (252 tests).
