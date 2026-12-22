"""InfiniLM (OpenAI-compatible) provider wiring for the coding agent.

``agent.http_provider.HTTPProvider`` is reused unchanged: the engine serves
``/chat/completions`` with an OpenAI-shaped envelope, and the existing client
already pins the behaviours that matter here (HTTPS-unless-localhost, no
redirects, byte caps, bounded timeouts, optional paced retries, host-wide
exchange/token budget, credentials never logged).

What this module adds is the part whose defaults differ from a hosted API:

* **Endpoint.** A locally served engine, so the default base URL is the local
  port and therefore HTTP (``ProviderConfig`` admits plain HTTP for loopback).
* **Output mode.** ``json_schema`` with ``strict: true`` is documented as
  rejected by the engine, so the default is ``json_object`` and schema
  enforcement happens locally in ``output_contract``. See the honesty note
  below — this is a *documented* limitation, not yet a locally reproduced one.
* **Probe definitions.** The compatibility probes live here, next to the
  config, so ``scripts/infinilm_probe.py`` and the report cannot drift apart.

Honesty note (required by the work order): the claim "InfiniLM rejects
``strict: true`` and non-local JSON Schema ``$ref``s" comes from the engine's
published tool-calling documentation, **not** from a request this project has
observed. Until ``scripts/infinilm_probe.py`` runs against a live engine and
its raw responses are recorded, every such statement is marked
**待验证（未本地实证）** in this project's documents — see
``KNOWN_LIMITATIONS.md``. No competition-designated model or
``--tool-call-parser`` is assumed anywhere in this module.
"""

import os
from collections.abc import Mapping
from typing import Any

from optimind.agent.budget import GlobalLlmBudget
from optimind.agent.http_provider import HTTPProvider
from optimind.agent.provider import ProviderConfig

DEFAULT_BASE_URL = "http://127.0.0.1:8000/v1"
# Local engines commonly accept any bearer token; this is a placeholder, not a
# credential, and is never accepted from the environment for a remote host.
LOCAL_API_KEY_PLACEHOLDER = "EMPTY"
DEFAULT_OUTPUT_MODE = "json_object"


def local_config(
    model: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
    api_key: str = LOCAL_API_KEY_PLACEHOLDER,
    output_mode: str = DEFAULT_OUTPUT_MODE,
    timeout_seconds: float = 60.0,
    max_retries: int = 2,
) -> ProviderConfig:
    """Config for a locally served InfiniLM endpoint.

    ``max_retries`` defaults to 2 here (unlike the historic 0) because a local
    engine under load returns transient 503s; retries stay bounded and each one
    is re-admitted through the host budget.
    """
    return ProviderConfig(
        api_key=api_key,
        model=model,
        base_url=base_url,
        output_mode=output_mode,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
    )


def config_from_environment(environment: Mapping[str, str] | None = None) -> ProviderConfig:
    """Build a config from ``OPTIMIND_LLM_*``, defaulting to a local engine.

    Uses the same variable names as the rest of the project so there is exactly
    one place credentials are read from. A non-loopback base URL still has to
    satisfy ``ProviderConfig`` (HTTPS, no credentials in the URL).
    """
    env = os.environ if environment is None else environment
    try:
        return ProviderConfig(
            api_key=env.get("OPTIMIND_LLM_API_KEY", LOCAL_API_KEY_PLACEHOLDER),
            model=env.get("OPTIMIND_LLM_MODEL", ""),
            base_url=env.get("OPTIMIND_LLM_BASE_URL", DEFAULT_BASE_URL),
            output_mode=env.get("OPTIMIND_LLM_OUTPUT_MODE", DEFAULT_OUTPUT_MODE),
            timeout_seconds=float(env.get("OPTIMIND_LLM_TIMEOUT_SECONDS", "60")),
            max_retries=int(env.get("OPTIMIND_LLM_MAX_RETRIES", "2")),
        )
    except (ValueError, TypeError):
        raise ValueError("模型服务未配置或配置无效，请检查环境变量。") from None


def build_provider(
    config: ProviderConfig,
    *,
    budget: GlobalLlmBudget | None = None,
    paced: bool = True,
    transport=None,
) -> HTTPProvider:
    """Wire an HTTPProvider with the project's shared pacing and budget.

    ``paced=True`` attaches the process-wide rate limiter
    (``agent.rate_limit.shared_limiter``) so a coding-agent run cannot outrun
    the operator's configured RPM. Tests and offline runs pass
    ``paced=False`` and inject a transport.
    """
    limiter = None
    if paced:
        from optimind.agent.rate_limit import shared_limiter

        limiter = shared_limiter()
    return HTTPProvider(config, transport=transport, limiter=limiter, budget=budget)


PROBE_PROMPT = "Reply with a JSON object containing exactly one key: ok, set to true."

PROBE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}

PROBE_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read one repository file by relative path.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    }
]


def probe_requests(model: str) -> list[dict[str, Any]]:
    """The compatibility probes, defined once for both the script and the report.

    Each probe isolates one capability question so a failure is attributable:
    ``plain_chat`` proves the endpoint speaks at all, ``json_object`` proves the
    response-format flag is accepted, ``json_schema_strict`` is the *specific*
    request the documented ``strict: true`` limitation concerns, and
    ``chat_with_tools`` probes native tool calling without assuming any
    ``--tool-call-parser``.
    """
    chat = [{"role": "user", "content": PROBE_PROMPT}]
    base: dict[str, Any] = {"model": model, "messages": chat, "temperature": 0}
    return [
        {"name": "plain_chat", "method": "POST", "path": "/chat/completions", "body": base},
        {
            "name": "json_object",
            "method": "POST",
            "path": "/chat/completions",
            "body": {**base, "response_format": {"type": "json_object"}},
        },
        {
            "name": "json_schema_strict",
            "method": "POST",
            "path": "/chat/completions",
            "body": {
                **base,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "probe", "strict": True, "schema": PROBE_SCHEMA},
                },
            },
        },
        {
            "name": "chat_with_tools",
            "method": "POST",
            "path": "/chat/completions",
            "body": {**base, "tools": PROBE_TOOLS, "tool_choice": "auto"},
        },
        {"name": "list_models", "method": "GET", "path": "/models", "body": None},
    ]


def probe_plan(model: str, base_url: str) -> list[tuple[dict[str, Any], str]]:
    """Request spec plus absolute URL, for the probe runner.

    Paths are appended to ``base_url`` as given, so a base URL that already
    ends in ``/v1`` (the documented shape) yields ``/v1/chat/completions``.
    """
    root = base_url.rstrip("/")
    return [(spec, root + spec["path"]) for spec in probe_requests(model)]
