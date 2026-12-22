"""Auditable tool-call trace: what the agent ran, with what, and what came out."""

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

CallStatus = Literal["ok", "invalid_tool", "invalid_args", "error", "refused"]

# --- why-the-loop-stopped vocabulary -----------------------------------------
# The trace outlives the process: it is serialized into evidence records and
# read back (webapi, benchmarks/veriflow_agent/run_eval.py). An out-of-
# vocabulary value therefore fails re-validation at read time, not at write
# time — Pydantic does not validate plain attribute assignment. Every value the
# orchestrator can write is declared here as a constant and used by name at the
# assignment site, so the Literal and its producers cannot drift apart again
# (regression: tests/test_trace_contract.py).
STOP_FINISHED = "finished"
STOP_MAX_STEPS = "max_steps"
STOP_MAX_MODEL_CALLS = "max_model_calls"
STOP_MAX_WALL_SECONDS = "max_wall_seconds"
STOP_BUDGET_EXHAUSTED = "budget_exhausted"
STOP_MODEL_ERROR = "model_error"
STOP_REFUSED = "refused"

StopReason = Literal[
    "finished",
    "max_steps",
    "max_model_calls",
    "max_wall_seconds",
    "budget_exhausted",
    "model_error",
    "refused",
]

# All of the above in one enumerable place, so downstream consumers (evidence
# renderers, evaluation records) can iterate the vocabulary instead of
# re-listing the strings and drifting from it.
STOP_REASONS: tuple[str, ...] = (
    STOP_FINISHED,
    STOP_MAX_STEPS,
    STOP_MAX_MODEL_CALLS,
    STOP_MAX_WALL_SECONDS,
    STOP_BUDGET_EXHAUSTED,
    STOP_MODEL_ERROR,
    STOP_REFUSED,
)


def digest(value: Any, limit: int = 160) -> str:
    """Stable compact summary for trace lines (never raw payloads)."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= limit else text[:limit] + f"…({len(text)} chars)"


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step: int
    tool: str
    args_summary: str
    status: CallStatus = Field(default="ok")
    output_summary: str = ""
    seconds: float = 0.0
    error: str | None = None

    def args_fingerprint(self) -> str:
        return hashlib.sha256(self.args_summary.encode()).hexdigest()[:12]


class OrchestratorTrace(BaseModel):
    """Mutable by design: the orchestrator appends while a task runs, then the
    finished trace is serialized into the evidence record."""

    model_config = ConfigDict(extra="forbid")

    goal: str
    calls: list[ToolCall] = Field(default_factory=list)
    finish_summary: str = ""
    steps_used: int = 0
    model_calls: int = 0
    stopped_reason: StopReason | None = None

    def round_trip(self) -> "OrchestratorTrace":
        """Serialize and re-parse, the way evidence consumers read this back.

        Raises ``ValidationError`` if any field drifted outside its declared
        type — the failure mode that silently produced a trace the evidence
        layer could not reload.
        """
        return OrchestratorTrace.model_validate(self.model_dump(mode="json"))

    @property
    def tools_used(self) -> list[str]:
        """Distinct tools that actually EXECUTED (refused/invalid calls excluded)."""
        seen: list[str] = []
        for call in self.calls:
            if call.status == "ok" and call.tool not in seen:
                seen.append(call.tool)
        return seen
