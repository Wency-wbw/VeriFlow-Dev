"""Replaceable LLM boundary. Fake is explicitly test-only; no tools are exposed."""

import os
from collections import deque
from collections.abc import Mapping
from typing import Literal, Protocol, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator

from optimind.schema import StrictModel


class ProviderConfig(StrictModel):
    api_key: SecretStr
    model: str = Field(min_length=1, max_length=200)
    base_url: str = "https://api.openai.com/v1"
    output_mode: Literal["json_schema", "json_object", "plain"] = "json_schema"
    # The ceiling was 120s while every prompt was a miniature-repo context.
    # A real-repository prompt (10–20k tokens) took more than 120s on a
    # reasoning model: the first live `real` run lost 19 of 35 records to
    # TIMEOUT at that cap. 600s leaves room for one call. It does NOT tighten
    # the run's clock: the wall budget is checked only at admission (see
    # KNOWN_LIMITATIONS L-2h), so one admitted call, with its attempts and
    # retries, can outlast ``max_wall_seconds``.
    timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    max_response_bytes: int = Field(default=200000, ge=100, le=1000000)
    # 0 keeps the historical finite, non-retrying behaviour; transient 429/5xx
    # responses are retried with backoff only when explicitly configured.
    max_retries: int = Field(default=0, ge=0, le=5)

    @model_validator(mode="after")
    def safe_endpoint(self) -> Self:
        u = urlsplit(self.base_url)
        local = u.hostname in {"localhost", "127.0.0.1", "::1"}
        if (u.scheme != "https" and not (u.scheme == "http" and local)) or not u.hostname:
            raise ValueError("模型服务地址须使用HTTPS；本机调试可用HTTP。")
        if (
            u.username
            or u.password
            or u.query
            or u.fragment
            or any(c.isspace() for c in self.base_url)
        ):
            raise ValueError("模型服务地址不能包含凭据、查询参数或片段。")
        if not self.api_key.get_secret_value().strip() or not self.model.strip():
            raise ValueError("请配置API密钥与模型名称。")
        return self

    @classmethod
    def from_environment(cls, environment: Mapping[str, str] | None = None) -> Self:
        env = os.environ if environment is None else environment
        # Never embed input values in configuration errors.
        try:
            return cls(
                api_key=env.get("OPTIMIND_LLM_API_KEY", ""),
                model=env.get("OPTIMIND_LLM_MODEL", ""),
                base_url=env.get("OPTIMIND_LLM_BASE_URL", "https://api.openai.com/v1"),
                output_mode=env.get("OPTIMIND_LLM_OUTPUT_MODE", "json_schema"),
                timeout_seconds=float(env.get("OPTIMIND_LLM_TIMEOUT_SECONDS", "30")),
                max_retries=int(env.get("OPTIMIND_LLM_MAX_RETRIES", "0")),
            )
        except (ValueError, TypeError):
            raise ValueError("模型服务未配置或配置无效，请检查环境变量。") from None


class ProviderError(Exception):
    """Model service failure mapped to a stable code.

    ``detail`` optionally carries a bounded, non-secret diagnostic snippet
    (e.g. the provider's error body) for evaluation traces; user-facing
    messages keep using the code only.
    """

    def __init__(self, code: str, detail: str | None = None):
        self.code = code
        self.detail = detail
        super().__init__(f"模型服务失败（{code}），未修改数据。")


class ProviderResponse(StrictModel):
    text: str
    provider: str
    model: str | None = None
    usage: dict[str, int] | None = None
    # Extra HTTP exchanges the provider made for this one response (transient
    # 5xx/429 backoff). Invisible without it: ``ProviderMetrics`` sees one
    # ``generate`` call, so a report quoting model calls would undercount the
    # real exchanges and the budget would not charge them.
    retries: int = 0


class LLMProvider(Protocol):
    def generate(self, messages: list[dict], output_schema: dict) -> ProviderResponse: ...


class FakeProvider:
    """Fixed test responses, not a language recognizer or production fallback."""

    def __init__(self, responses: list[str | Exception]):
        self.responses = deque(responses)
        self.calls = 0

    def generate(self, messages: list[dict], output_schema: dict) -> ProviderResponse:
        self.calls += 1
        if not self.responses:
            raise ProviderError("FAKE_EXHAUSTED")
        value = self.responses.popleft()
        if isinstance(value, Exception):
            raise value
        return ProviderResponse(text=value, provider="fake", model="fixture-not-LLM")
