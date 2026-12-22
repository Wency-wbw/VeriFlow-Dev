"""Repository-level autonomous feature-development agent.

A separate package on purpose: the research-scheduling core
(``optimind.solver`` / ``validator`` / ``repair`` / …) is frozen for this work,
and nothing here is wired into it or into ``webapi/app.py``. Shared
infrastructure is *reused*, never re-implemented: provider, budget, rate limit,
redaction and the strict-model discipline all come from ``optimind.agent`` and
``optimind.schema``.

Design constraints carried over from the VeriFlow line (see
``docs/competition/infini2026/TECHNICAL_ARCHITECTURE.md`` §1):

* the model proposes; deterministic components decide;
* verification is independent of the producer and never trusts its own
  self-reported success;
* every ceiling is hard, and exhaustion is an outcome rather than an exception
  swallowed somewhere;
* a step that cannot be decided counts as **not** passed.
"""
