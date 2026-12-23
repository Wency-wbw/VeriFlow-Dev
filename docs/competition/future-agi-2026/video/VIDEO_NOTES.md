# Demo video — VeriFlow-Dev × Future AGI Hacks

File: `veriflow-dev-demo.mp4`
Duration: **2:57.0** (within the required 2–3 minutes; V1.0.1 adds the real Future AGI Dashboard slide)
Format: 1920×1080 H.264 video + AAC English narration (macOS `say`, voice Samantha)
Generated: 2026-12-23 from the committed run records, local traces, static
`demo.html`, official `agent-learn eval` results and the owner-provided real
Future AGI Dashboard screenshots in this repository. No recorded value was
altered for the video.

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
7. Future AGI cloud access was approved. The two historical live-run traces
   were uploaded to project veriflow-dev and accepted, with Trace Tree and
   Agent Graph: R2 status OK, and A3 status ERROR for the rejected tamper. The
   dashboard exposed a real token accounting bug: it summed root and child
   spans, showing forty-two point seven thousand instead of twenty-one thousand
   three hundred fifty-six. Version one point zero point one removes the root
   standard token attribute; fixed traces now sum to the recorded totals. The
   zero dollar cost field is not an actual inference cost.
8. Each trace is metadata-only: no prompts, source code, diffs or credentials.
   The static demo page is generated from committed records and is not a live
   interactive system. Platform uploads are exports of the recorded runs, not
   new inference.
9. We keep failures too: a policy-limited failure and an expectation mismatch,
   plus the earlier gateway timeout retries on the success case. The original
   development repository has one thousand two hundred thirty-nine tests
   passing; this standalone delivery repository has two hundred fifty-four.
   Post-fix dashboard re-upload is pending the credentialed run. Apache two
   point zero licensed. Thank you.

## Evidence used on screen

- Case 1: `evidence/day3-demo/live-r2-adaptive/runs/run-R2-itsdangerous-compactjson-adaptive.json`
- Case 2: `evidence/day3-demo/live-a3-adaptive/runs/run-A3-evaluator-config-adaptive.json`
- Additional kept runs: `evidence/day3-demo/live-b1-adaptive/`, `live-a1-egar/`
- Local traces: `evidence/day3-demo/traces/*.trace.json`
- Eval before/after: `evidence/day2-evals/eval-before.json`, `eval-after.json`
- Static page: `evidence/day3-demo/demo.html`
- Real Future AGI Dashboard screenshots (owner-provided, before the V1.0.1 token fix): `evidence/day3-demo/dashboard/dashboard-r2-before-token-fix.png`, `dashboard-a3-before-token-fix.png`
- Fixed traces: `evidence/day3-demo/traces-v1.0.1/`
- Retry timeout record: `PUBLIC_RELEASE_AUDIT.md` gate 6

## Explicit distinctions shown in the video

- Recorded live run (2026-12-22) vs historical/pre-sprint run records.
- Local Future AGI trace/evaluation vs cloud OTLP export of the same historical
  runs (not new inference); dashboard screenshots are labelled before the
  V1.0.1 token fix, and post-fix dashboard re-upload is explicitly pending.
- Dashboard `$0.00` cost is not an actual inference cost.
- Static `demo.html` evidence page (not a live interactive system).
- Original development repository (1239 tests) vs this standalone delivery
  repository (254 tests).
