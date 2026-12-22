"""Local strict validation of model-produced JSON, with bounded repair.

The model service is an untrusted producer: its response is text until this
module re-parses it against a strict local Pydantic model. Two consequences
drive the design:

1. **Nothing self-reported is trusted.** A model claiming "valid": true in its
   own payload carries no weight; only ``model_validate`` decides.
2. **Enforcement must be local for InfiniLM.** The engine rejects
   ``strict: true`` and non-local JSON Schema references (see
   COMPETITION_REQUIREMENTS.md §5.4), so ``output_mode="json_schema"`` cannot be
   relied on. Structured output is asked for in the prompt and enforced here.

Repair is *bounded*: each retry costs one real model call and is capped by
``max_attempts``. A retry is only attempted for *malformed output*; transport
and budget failures propagate untouched, because re-asking cannot fix them.
"""

import json
import threading
import time
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from optimind.agent.trace import digest

DEFAULT_MAX_ATTEMPTS = 3
MAX_DETAIL_CHARS = 200


class OutputContractError(Exception):
    """Model output could not be turned into a schema-valid value.

    ``code`` is a stable, non-secret token: ``NOT_JSON``, ``SCHEMA_VIOLATION``
    when the output itself was the problem; the provider's own code (e.g.
    ``AUTH``, ``TIMEOUT``, ``BUDGET_EXHAUSTED``) when the service failed.
    """

    def __init__(self, code: str, detail: str, attempts: list["RepairAttempt"] | None = None):
        super().__init__(f"模型输出未通过本地校验（{code}）。")
        self.code = code
        self.detail = detail
        self.attempts = attempts or []


class RepairAttempt(BaseModel):
    """One audited attempt; part of the evidence chain, never of the payload."""

    model_config = {"extra": "forbid"}

    attempt: int = Field(ge=1)
    status: str
    detail: str
    text_digest: str = ""
    seconds: float = 0.0


class ValidatedResponse(BaseModel):
    model_config = {"extra": "forbid"}

    attempts: list[RepairAttempt]
    model_calls: int = Field(ge=0)
    repaired: bool

    def snapshot(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def _fenced_block(text: str) -> str | None:
    """Inner text of a ```-fenced block, if the model wrapped its JSON in one."""
    fence = text.find("```")
    if fence < 0:
        return None
    body = text[fence + 3 :]
    if body.startswith(("json", "JSON")):
        body = body[4:]
    end = body.find("```")
    return body if end < 0 else body[:end]


def _first_json_object(text: str) -> str | None:
    """Balanced ``{...}`` scan, string/escape aware, from the first brace."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Best-effort recovery of one JSON object from a chatty response.

    Returns None when no object is recoverable. Never raises on model noise:
    prose around the payload is expected from engines without grammar
    constraints, and rejecting it outright would waste a repair attempt on a
    purely cosmetic problem.
    """
    if not isinstance(text, str):
        return None
    for candidate in (_fenced_block(text), _first_json_object(text)):
        if not candidate or not candidate.strip():
            continue
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _format_errors(error: ValidationError) -> str:
    rows = []
    for item in error.errors(include_url=False):
        location = ".".join(str(part) for part in item["loc"]) or "(root)"
        rows.append(f"{location}: {item['msg']}")
    return ("; ".join(rows))[:MAX_DETAIL_CHARS]


def validate_local[M: BaseModel](text: str, model: type[M]) -> M:
    """Parse and strictly validate model text; raises OutputContractError."""
    payload = extract_json_object(text)
    if payload is None:
        raise OutputContractError("NOT_JSON", f"未见 JSON 对象：{digest(text, 120)}")
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        raise OutputContractError("SCHEMA_VIOLATION", _format_errors(error)) from None


def schema_instruction(schema: dict[str, Any]) -> str:
    """Prompt-side schema statement: the only schema channel in json_object mode."""
    return (
        "只输出一个 JSON 对象，不要输出解释文字、Markdown 代码块或前后缀。"
        "该对象必须严格符合以下 JSON Schema，且不得包含 Schema 之外的字段：\n"
        + json.dumps(schema, ensure_ascii=False, sort_keys=True)
    )


def repair_instruction(detail: str) -> str:
    """Corrective follow-up carrying the exact local validation failure."""
    return (
        f"上一条输出未通过本地 Schema 校验：{detail}。"
        "请只输出一个符合 Schema 的 JSON 对象，不要解释。"
    )


class ProviderMetrics:
    """Thread-safe call/token/latency accounting for evidence records.

    ``calls_without_usage`` is reported explicitly: an engine that omits the
    ``usage`` object would otherwise be indistinguishable from a free one.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls = 0
        self._failures = 0
        self._repairs = 0
        self._retries = 0
        self._tokens = 0
        self._calls_with_usage = 0
        self._seconds = 0.0
        self._codes: dict[str, int] = {}

    def record(self, *, seconds: float, tokens: int | None = None, code: str | None = None) -> None:
        with self._lock:
            self._calls += 1
            self._seconds += max(0.0, float(seconds))
            if code:
                self._failures += 1
                self._codes[code] = self._codes.get(code, 0) + 1
            if tokens is not None:
                self._calls_with_usage += 1
                self._tokens += max(0, int(tokens))

    def record_repair(self) -> None:
        with self._lock:
            self._repairs += 1

    def record_retry(self, count: int = 1) -> None:
        """Provider-internal retries for one returned response.

        Kept apart from ``model_calls`` — one ``generate`` is still one call —
        but added to ``billable_exchanges``, because each retry was a real
        request that cost tokens and time.
        """
        if count <= 0:
            return
        with self._lock:
            self._retries += int(count)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "model_calls": self._calls,
                "failures": self._failures,
                "repairs": self._repairs,
                "retries": self._retries,
                "billable_exchanges": self._calls + self._retries,
                "total_tokens": self._tokens,
                "calls_with_usage": self._calls_with_usage,
                "calls_without_usage": self._calls - self._calls_with_usage,
                "seconds_total": round(self._seconds, 3),
                "seconds_per_call": round(self._seconds / self._calls, 3) if self._calls else 0.0,
                "failure_codes": dict(sorted(self._codes.items())),
            }


def _usage_tokens(response: Any) -> int | None:
    usage = getattr(response, "usage", None)
    if not isinstance(usage, dict):
        return None
    total = usage.get("total_tokens")
    return total if type(total) is int else None


def generate_validated[M: BaseModel](
    provider,
    messages: list[dict],
    model: type[M],
    *,
    schema: dict[str, Any] | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    metrics: ProviderMetrics | None = None,
) -> tuple[M, ValidatedResponse]:
    """Ask the provider for schema-valid JSON, repairing malformed output.

    Returns the validated value and its audit record. Raises
    OutputContractError when the attempt budget is spent, carrying every
    attempt so a failed run is still fully evidenced.
    """
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")

    prompt = [dict(message) for message in messages]
    if schema is not None:
        prompt.append({"role": "user", "content": schema_instruction(schema)})

    attempts: list[RepairAttempt] = []
    last_text = ""
    lasts_error: OutputContractError | None = None

    for attempt in range(1, max_attempts + 1):
        started = time.monotonic()
        try:
            response = provider.generate(prompt, schema or {})
        except Exception as error:
            # Transport, auth, rate or budget failure: re-asking cannot help.
            if metrics is not None:
                metrics.record(
                    seconds=time.monotonic() - started,
                    code=str(getattr(error, "code", type(error).__name__)),
                )
            raise
        elapsed = time.monotonic() - started
        text = getattr(response, "text", "")
        last_text = text if isinstance(text, str) else ""
        if metrics is not None:
            metrics.record(seconds=elapsed, tokens=_usage_tokens(response))
            # The provider may have answered several transient failures before
            # this response; those exchanges cost too, and ``ProviderMetrics``
            # never saw them because they happened inside ``generate``.
            metrics.record_retry(getattr(response, "retries", 0) or 0)
        try:
            value = validate_local(last_text, model)
        except OutputContractError as error:
            attempts.append(
                RepairAttempt(
                    attempt=attempt,
                    status=error.code,
                    detail=error.detail,
                    text_digest=digest(last_text, 120),
                    seconds=round(elapsed, 3),
                )
            )
            lasts_error = error
            if attempt >= max_attempts:
                break
            if metrics is not None:
                metrics.record_repair()
            prompt.append({"role": "assistant", "content": last_text})
            prompt.append({"role": "user", "content": repair_instruction(error.detail)})
            continue
        attempts.append(
            RepairAttempt(
                attempt=attempt,
                status="ok",
                detail="",
                text_digest=digest(last_text, 120),
                seconds=round(elapsed, 3),
            )
        )
        return value, ValidatedResponse(
            attempts=attempts, model_calls=attempt, repaired=attempt > 1
        )

    code = lasts_error.code if lasts_error else "SCHEMA_VIOLATION"
    detail = lasts_error.detail if lasts_error else "no attempt produced output"
    raise OutputContractError(code, detail, attempts=attempts)
