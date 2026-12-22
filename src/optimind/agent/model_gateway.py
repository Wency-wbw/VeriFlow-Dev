"""A live, OpenAI-compatible **development** model service, described by environment.

This module is **not** InfiniLM. ``agent.infinilm`` models the competition
engine and deliberately leaves its questions open — whether it rejects
``strict: true``, which ``--tool-call-parser`` it needs, and above all *which
model the organisers will designate* (Q1, still unanswered). Nothing here
answers any of those, and **no run produced through this module may be labelled
an InfiniLM run**. It exists for the other thing the work order asks for: a real,
currently reachable model service, driven through the same provider stack, so
that the closed loop is exercised by an actual model rather than by the scripted
provider.

Three things it exists to enforce:

1. **No invented configuration.** The base URL and the model name come from the
   environment and have **no defaults**. An unset model is an error, not a guess:
   silently substituting a plausible model name is how a "development model run"
   becomes a claim about the competition's designated model.
2. **The credential is read in process, and only its *origin* is recorded.** A
   second channel exists for reusing a credential this machine already holds
   (the shared gateway token this editor is configured with), and it is
   **explicitly opt-in** — ``OPTIMIND_ALLOW_SHARED_GATEWAY_CREDENTIAL=1``. The
   value is never returned in a label, never logged, and never written to an
   artifact; ``Credential.source`` is the only field a record may carry. Claude
   Code's own model configuration is not automatically this runtime's provider
   configuration, so borrowing it has to be a deliberate, recorded act.
3. **The label travels with the result.** ``LiveModelService.label`` and
   ``honesty_note`` are built here and handed to the benchmark, so a development
   model run cannot be re-read two documents later as a dry run or as an
   InfiniLM measurement.

Probed externally (2026-12-21, by hand, not by this module): ``GET <base>/v1/models``
returned HTTP 200 listing 49 models, ``POST <base>/v1/chat/completions`` was
served, and ``response_format={"type":"json_object"}`` returned valid JSON. The
service is a **reasoning** model: it spends ``completion_tokens`` on
``reasoning_tokens``, and with a small completion ceiling the whole budget can
go to reasoning and come back as *empty content* with HTTP 200. ``max_tokens``
is therefore a real parameter for this service, not a formality — see
``output_contract`` for the empty-content path, which is reported rather than
retried as a repair.
"""

import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import SecretStr

from optimind.agent.output_contract import extract_json_object
from optimind.agent.provider import ProviderConfig, ProviderError

# Same variable names as the rest of the project: one place credentials are read.
DIRECT_KEY_ENV = "OPTIMIND_LLM_API_KEY"
BASE_URL_ENV = "OPTIMIND_LLM_BASE_URL"
MODEL_ENV = "OPTIMIND_LLM_MODEL"
OUTPUT_MODE_ENV = "OPTIMIND_LLM_OUTPUT_MODE"
TIMEOUT_ENV = "OPTIMIND_LLM_TIMEOUT_SECONDS"
MAX_RETRIES_ENV = "OPTIMIND_LLM_MAX_RETRIES"

# The opt-in second channel: a credential this machine already holds for the
# shared gateway. Borrowing it requires an explicit, recorded decision.
ALLOW_SHARED_ENV = "OPTIMIND_ALLOW_SHARED_GATEWAY_CREDENTIAL"
SHARED_CREDENTIAL_ENV = "ANTHROPIC_AUTH_TOKEN"
SHARED_BASE_URL_ENV = "ANTHROPIC_BASE_URL"
SHARED_CREDENTIAL_SOURCE = (
    f"env:{SHARED_CREDENTIAL_ENV}（经 {ALLOW_SHARED_ENV}=1 显式授权复用本机共享网关凭据）"
)

DEFAULT_OUTPUT_MODE = "json_object"
# A reasoning model can take a while on a non-trivial prompt. ``ProviderConfig``
# now admits timeouts up to 600s, but the default stays at 120s because that is
# what every run before the real-repository suite was measured under. The first
# live `real` run lost 19 of 35 records to TIMEOUT at 120s (a ~20k-token prompt
# takes ~70-100s when the service is healthy, and the service also stalls
# intermittently), so a real-repository run passes
# ``OPTIMIND_LLM_TIMEOUT_SECONDS=300`` on its command line — long enough for a
# healthy call, short enough that a stalled one costs five minutes, not ten.
DEFAULT_TIMEOUT_SECONDS = 120.0
# Bounded, and every attempt is re-admitted through the limiter and counted.
DEFAULT_MAX_RETRIES = 2

LIVE_MODEL_LABEL = (
    "真实模型实测（**开发模型**）：由下方 provider 字段指名的真实服务与模型作答，"
    "非脚本作答、非 InfiniLM；该模型是本项目在授权范围内可访问的开发模型，"
    "**不是组委会指定模型**（Q1 至今未公布）。"
    "结果与 dry-run、InfiniLM 结果分开保存，不得混算。"
)


@dataclass(frozen=True)
class Credential:
    """A credential together with where it came from.

    ``source`` is the only field that may be recorded. ``token`` is a
    ``SecretStr`` so that even an accidental ``repr``/``str`` of this object —
    or of the ``ProviderConfig`` built from it — prints ``**********``.
    """

    token: SecretStr
    source: str


@dataclass(frozen=True)
class LiveModelService:
    """A configured live service, described for a record, minus the secret."""

    config: ProviderConfig
    service: str
    label: str
    credential_source: str
    honesty_note: str


def _env(environment: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environment is None else environment


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes"}


def resolve_credential(environment: Mapping[str, str] | None = None) -> Credential:
    """Read the credential in process and name its origin. Never returns a loggable value.

    Order: the project's own ``OPTIMIND_LLM_API_KEY`` first; then, **only** with
    the explicit opt-in flag, the machine's shared gateway token.
    """
    env = _env(environment)
    direct = env.get(DIRECT_KEY_ENV, "").strip()
    if direct:
        return Credential(SecretStr(direct), f"env:{DIRECT_KEY_ENV}")
    if not _flag(env.get(ALLOW_SHARED_ENV)):
        raise ValueError(
            f"模型服务凭据未配置：需要 {DIRECT_KEY_ENV}；"
            f"若要复用本机已有的共享网关凭据，必须显式设置 {ALLOW_SHARED_ENV}=1。"
        )
    shared = env.get(SHARED_CREDENTIAL_ENV, "").strip()
    if not shared:
        raise ValueError(f"{ALLOW_SHARED_ENV}=1，但 {SHARED_CREDENTIAL_ENV} 为空。")
    return Credential(SecretStr(shared), SHARED_CREDENTIAL_SOURCE)


def resolve_base_url(environment: Mapping[str, str] | None = None) -> str:
    """The OpenAI-compatible base URL, explicitly configured or derived opt-in.

    The derived form appends ``/v1`` to ``ANTHROPIC_BASE_URL``. That "the gateway
    mounts its OpenAI-compatible routes one segment below its Anthropic-shaped
    base" is an **assumption about a host**, so it is admissible only on the same
    explicit opt-in as the credential — and it is confirmed by the smoke probe
    before any task is run.
    """
    env = _env(environment)
    explicit = env.get(BASE_URL_ENV, "").strip()
    if explicit:
        return explicit
    if _flag(env.get(ALLOW_SHARED_ENV)):
        shared = env.get(SHARED_BASE_URL_ENV, "").strip().rstrip("/")
        if shared:
            return shared + "/v1"
    raise ValueError(
        f"模型服务地址未配置：需要 {BASE_URL_ENV}（OpenAI 兼容 base URL，"
        f"例如 https://<host>/<path>/v1）。"
    )


def config_from_environment(environment: Mapping[str, str] | None = None) -> LiveModelService:
    """Build the live-service description, or raise naming exactly what is missing."""
    env = _env(environment)
    credential = resolve_credential(env)
    base_url = resolve_base_url(env)
    model = env.get(MODEL_ENV, "").strip()
    if not model:
        raise ValueError(f"模型名未配置：需要 {MODEL_ENV}（不设默认值，不猜测模型）。")
    try:
        config = ProviderConfig(
            api_key=credential.token.get_secret_value(),
            model=model,
            base_url=base_url,
            output_mode=env.get(OUTPUT_MODE_ENV, DEFAULT_OUTPUT_MODE),
            timeout_seconds=float(env.get(TIMEOUT_ENV, str(DEFAULT_TIMEOUT_SECONDS))),
            max_retries=int(env.get(MAX_RETRIES_ENV, str(DEFAULT_MAX_RETRIES))),
        )
    except (ValueError, TypeError):
        raise ValueError(
            "模型服务配置无效：请检查 base URL（远端必须为 HTTPS 且不含凭据）与输出模式。"
        ) from None
    host = config.base_url.split("//", 1)[-1].split("/", 1)[0]
    return LiveModelService(
        config=config,
        service=host,
        # Host + model only: a label that a report can print verbatim.
        label=f"gateway:{config.model}@{host}",
        credential_source=credential.source,
        honesty_note=LIVE_MODEL_LABEL,
    )


def probe_service(
    config: ProviderConfig,
    *,
    service_label: str = "",
    credential_source: str = "",
    paced: bool = False,
    transport: Any = None,
    budget: Any = None,
) -> dict[str, Any]:
    """One minimal **real** call, through the same provider stack the tasks use.

    Run before spending budget on tasks: it is the difference between "the harness
    is wired correctly" and "the harness is wired correctly *for this service*".
    It exercises the real request shape (``json_object``), the real usage parsing,
    and the local JSON extraction, and it reports a failure as a named code rather
    than as an exception — a probe that crashes teaches nothing about the service.

    Failure codes worth knowing before they appear: ``EMPTY_RESPONSE`` is the
    provider layer's own verdict for HTTP 200 with no content (the
    reasoning-token case, and it carries a bounded body snippet saying so),
    ``INCOMPLETE_OR_REFUSED`` means ``finish_reason`` was not ``stop``, and
    ``PROBE_UNPARSED`` (this module's) means the reply arrived but was not the
    JSON object the request asked for.

    The returned dict is **safe to write into an evidence file**: it names the
    service, the model, the outcome, the measured seconds and the reported usage.
    It never contains the credential, and the response preview is bounded.
    """
    from optimind.agent.infinilm import PROBE_PROMPT, PROBE_SCHEMA, build_provider

    provider = build_provider(config, budget=budget, paced=paced, transport=transport)
    result: dict[str, Any] = {
        "service": service_label or config.base_url,
        "model": config.model,
        "base_url": config.base_url,
        "output_mode": config.output_mode,
        "credential_source": credential_source,
        "status": "error",
        "model_calls": 1,
        "seconds": 0.0,
        "usage": None,
        "parsed_ok": False,
        "text_preview": "",
        "error_code": "",
        "error_detail": "",
    }
    started = time.monotonic()
    try:
        response = provider.generate(
            [{"role": "user", "content": PROBE_PROMPT}],
            PROBE_SCHEMA,
        )
    except ProviderError as error:
        result["seconds"] = round(time.monotonic() - started, 3)
        result["error_code"] = error.code
        result["error_detail"] = (error.detail or "")[:300]
        return result
    result["seconds"] = round(time.monotonic() - started, 3)
    text = getattr(response, "text", "") or ""
    usage = getattr(response, "usage", None)
    result["usage"] = dict(usage) if isinstance(usage, dict) else None
    result["text_preview"] = text[:300]
    parsed = extract_json_object(text)
    result["parsed_ok"] = isinstance(parsed, dict) and parsed.get("ok") is True
    # A reply that arrives but does not parse is a *usable* finding (the mode or
    # the model is wrong); a reply that never arrives is a different one. Both
    # are failures, and both keep the code that says which.
    result["status"] = "ok" if result["parsed_ok"] else "error"
    if not result["parsed_ok"]:
        result["error_code"] = "PROBE_UNPARSED"
        result["error_detail"] = "响应不是含 {\"ok\": true} 的 JSON 对象。"
    return result
