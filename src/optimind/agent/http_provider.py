"""Finite OpenAI-compatible chat request: explicit output mode, optional paced retries."""

import copy
import json
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from optimind.agent.budget import BudgetExceeded
from optimind.agent.provider import ProviderConfig, ProviderError, ProviderResponse

# Only these transient statuses are retried, and only when max_retries > 0.
RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
BACKOFF_BASE_SECONDS = 1.5
BACKOFF_CAP_SECONDS = 30.0


def strict_output_schema(schema: dict) -> dict:
    schema = copy.deepcopy(schema)

    def visit(node):
        if isinstance(node, dict):
            node.pop("default", None)
            # The runtime still validates these strict Pydantic unions.
            node.pop("discriminator", None)
            if "oneOf" in node:
                node["anyOf"] = node.pop("oneOf")
            if node.get("type") == "object":
                node["required"] = list(node.get("properties", {}))
                node["additionalProperties"] = False
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(schema)
    return schema


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProviderError("REDIRECT")


class _Transient(Exception):
    """Internal marker: a retryable provider failure with its mapped code."""

    def __init__(self, code: str, retry_after: float | None, detail: str | None = None):
        self.code = code
        self.retry_after = retry_after
        self.detail = detail
        super().__init__(code)


class HTTPProvider:
    def __init__(self, config: ProviderConfig, *, transport=None, limiter=None, budget=None):
        self.config = config
        self.transport = transport or build_opener(NoRedirect())
        # None keeps the historic unpaced behaviour for tests and local runs;
        # production callers pass a shared limiter (agent.rate_limit.shared_limiter).
        self.limiter = limiter
        # Optional host-wide budget (agent.budget.GlobalLlmBudget): counts
        # REAL HTTP exchanges (retries included) and reported tokens.
        self.budget = budget

    def generate(self, messages: list[dict], output_schema: dict) -> ProviderResponse:
        config = self.config
        payload = {"model": config.model, "messages": messages, "temperature": 0}
        if config.output_mode == "json_schema":
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "constraint_draft",
                    "strict": True,
                    "schema": strict_output_schema(output_schema),
                },
            }
        elif config.output_mode == "json_object":
            payload["response_format"] = {"type": "json_object"}
        request = Request(
            config.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={
                "Authorization": "Bearer " + config.api_key.get_secret_value(),
                "Content-Type": "application/json",
            },
            method="POST",
        )
        last_transient: ProviderError | None = None
        for attempt in range(config.max_retries + 1):
            if self.budget is not None:
                # Admission control before EVERY real exchange (retries count).
                try:
                    self.budget.check_exchange()
                except BudgetExceeded as error:
                    raise ProviderError("BUDGET_EXHAUSTED", error.detail) from None
            if self.limiter is not None:
                try:
                    self.limiter.acquire()
                except TimeoutError:
                    raise ProviderError("RATE_LIMIT") from None
            try:
                response = self._exchange(request)
            except _Transient as error:
                if self.budget is not None:
                    self.budget.record_exchange(None)  # failed exchange still costs a call
                last_transient = ProviderError(error.code, error.detail)
                if attempt >= config.max_retries:
                    break
                sleep(self._backoff(attempt, error.retry_after))
                continue
            if self.budget is not None:
                tokens = response.usage.get("total_tokens") if response.usage else None
                self.budget.record_exchange(tokens)
            # How many exchanges it actually took. ``attempt`` is the count of
            # transients already answered, so the caller's metrics can charge
            # every real exchange instead of only the successful one.
            return response.model_copy(update={"retries": attempt})
        raise last_transient or ProviderError("SERVICE")

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None and retry_after > 0:
            return min(retry_after, BACKOFF_CAP_SECONDS)
        return min(BACKOFF_BASE_SECONDS * (2**attempt), BACKOFF_CAP_SECONDS)

    def _exchange(self, request: Request) -> ProviderResponse:
        config = self.config
        deadline = monotonic() + config.timeout_seconds
        body_snippet = None  # bound before the read loop: any early failure in
        # the catch-all below must not raise UnboundLocalError about it.
        try:
            with self.transport.open(request, timeout=config.timeout_seconds) as response:
                raw = bytearray()
                while True:
                    if monotonic() >= deadline:
                        raise ProviderError("TIMEOUT")
                    chunk = response.read1(min(8192, config.max_response_bytes + 1 - len(raw)))
                    raw.extend(chunk)
                    if len(raw) > config.max_response_bytes:
                        raise ProviderError("RESPONSE_TOO_LARGE")
                    if not chunk:
                        break
            if monotonic() > deadline:
                raise ProviderError("TIMEOUT")
            body_text = bytes(raw).decode("utf-8", "replace")
            body_snippet = body_text[:300] if body_text.strip() else "(empty response body)"
            try:
                data = json.loads(body_text)
            except ValueError:
                # 200 with a non-JSON body (HTML login page, plain-text error...)
                raise ProviderError("INVALID_RESPONSE", body_snippet) from None
            try:
                choice = data["choices"][0]
                message = choice["message"]
                finish_reason = choice.get("finish_reason")
                refusal = message.get("refusal") if isinstance(message, dict) else None
                content = message.get("content") if isinstance(message, dict) else None
                usage = data.get("usage")
                usage = (
                    {
                        k: v
                        for k, v in usage.items()
                        if k in {"prompt_tokens", "completion_tokens", "total_tokens"}
                        and type(v) is int
                        and v >= 0
                    }
                    if isinstance(usage, dict)
                    else None
                )
            except (KeyError, IndexError, TypeError, AttributeError):
                # 200 with a JSON body that is not an OpenAI chat envelope -
                # e.g. a gateway auth error returned as {"error": ...}, or a
                # malformed message object. Any structural anomaly carries the
                # bounded body snippet so one live run reveals the cause.
                raise ProviderError("INVALID_RESPONSE", body_snippet) from None
            if finish_reason != "stop" or refusal:
                raise ProviderError(
                    "INCOMPLETE_OR_REFUSED",
                    f"finish_reason={finish_reason} body={body_snippet}",
                )
            if not isinstance(content, str) or not content.strip():
                raise ProviderError("EMPTY_RESPONSE", body_snippet)
            return ProviderResponse(
                text=content, model=config.model, provider="openai-compatible", usage=usage
            )
        except HTTPError as error:
            body_snippet = None
            try:
                raw_body = error.read() if hasattr(error, "read") else b""
                body_snippet = raw_body.decode("utf-8", "replace")[:300] if raw_body else None
            except Exception:  # noqa: BLE001 - body is diagnostic only
                body_snippet = None
            code = (
                "AUTH"
                if error.code in {401, 403}
                else (
                    "RATE_LIMIT"
                    if error.code == 429
                    else ("REDIRECT" if 300 <= error.code < 400 else "SERVICE")
                )
            )
            if error.code in RETRYABLE_STATUS and self.config.max_retries > 0:
                retry_after = None
                header = error.headers.get("Retry-After") if error.headers else None
                if header is not None:
                    try:
                        retry_after = float(header)
                    except ValueError:
                        retry_after = None  # HTTP-date forms are not parsed; fall back.
                raise _Transient(code, retry_after, body_snippet) from None
            raise ProviderError(code, body_snippet) from None
        except TimeoutError:
            raise ProviderError("TIMEOUT") from None
        except URLError as error:
            raise ProviderError(
                "TIMEOUT" if isinstance(error.reason, TimeoutError) else "NETWORK"
            ) from None
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            RecursionError,
        ) as error:
            # body_snippet is always bound now (None if we failed before the
            # body arrived). Keep the original exception chained so the
            # traceback shows the real network/parse cause.
            detail = (
                body_snippet
                if body_snippet is not None
                else (f"(failure before body read: {type(error).__name__}: {error})")
            )
            raise ProviderError("INVALID_RESPONSE", detail) from error
