"""Environment configuration for the optional Future AGI adapter.

The adapter is **off by default**: an environment with no Future AGI variables
runs the agent exactly as before. Credentials are never stored in this config
object — only whether the two environment variables are present — so the
object is safe to print, log or attach to an evidence record.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

TraceMode = Literal["off", "local", "platform"]

TRACE_MODE_ENV = "OPTIMIND_FUTURE_AGI_TRACING"
PROJECT_ENV = "OPTIMIND_FUTURE_AGI_PROJECT"
API_KEY_ENV = "FI_API_KEY"
SECRET_KEY_ENV = "FI_SECRET_KEY"
DEFAULT_PROJECT_NAME = "veriflow-dev"
VALID_MODES: tuple[str, ...] = ("off", "local", "platform")


class FutureAGIConfigError(ValueError):
    """Invalid adapter configuration. Messages never contain credential values."""


@dataclass(frozen=True)
class FutureAGIConfig:
    mode: TraceMode = "off"
    project_name: str = DEFAULT_PROJECT_NAME
    api_key_present: bool = False
    secret_key_present: bool = False

    @classmethod
    def from_environment(cls, environment: Mapping[str, str] | None = None) -> "FutureAGIConfig":
        env = os.environ if environment is None else environment
        raw_mode = (env.get(TRACE_MODE_ENV) or "off").strip().lower()
        if raw_mode not in VALID_MODES:
            raise FutureAGIConfigError(
                f"{TRACE_MODE_ENV} must be one of {', '.join(VALID_MODES)}; got {raw_mode!r}."
            )
        project = (env.get(PROJECT_ENV) or DEFAULT_PROJECT_NAME).strip() or DEFAULT_PROJECT_NAME
        return cls(
            mode=raw_mode,  # type: ignore[arg-type]
            project_name=project,
            api_key_present=bool((env.get(API_KEY_ENV) or "").strip()),
            secret_key_present=bool((env.get(SECRET_KEY_ENV) or "").strip()),
        )

    def enabled(self) -> bool:
        return self.mode != "off"

    def require_platform_credentials(self) -> None:
        """Fail before any span is emitted when platform credentials are missing."""
        missing = [
            name
            for name, present in (
                (API_KEY_ENV, self.api_key_present),
                (SECRET_KEY_ENV, self.secret_key_present),
            )
            if not present
        ]
        if missing:
            raise FutureAGIConfigError(
                "Future AGI platform export requires "
                + " and ".join(missing)
                + " to be set in the environment; nothing was uploaded."
            )
