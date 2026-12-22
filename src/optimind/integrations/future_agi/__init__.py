"""Optional Future AGI adapter: config, span builder, exporters and CLI.

Configuration is environment-driven and disabled by default::

    OPTIMIND_FUTURE_AGI_TRACING=off|local|platform   (default: off)
    OPTIMIND_FUTURE_AGI_PROJECT=veriflow-dev
    FI_API_KEY=...  FI_SECRET_KEY=...                (platform mode only)

``local`` writes a trace document next to the caller's output and uploads
nothing. ``platform`` submits the spans through the official
``fi-instrumentation-otel`` SDK. The two are labelled differently in every
artifact and never presented as one another.

Credentials are read by the official SDK directly from the environment; this
adapter only records whether the variables are present, never their values.
Only structured metadata (task/run ids, counts, outcomes, digests) is exported
— no prompts, model outputs, source code, diffs or credentials.
"""

from optimind.integrations.future_agi.config import (
    API_KEY_ENV,
    PROJECT_ENV,
    SECRET_KEY_ENV,
    TRACE_MODE_ENV,
    FutureAGIConfig,
    FutureAGIConfigError,
)
from optimind.integrations.future_agi.exporter import (
    FutureAGIExportError,
    emit_spans,
    export_to_platform,
    write_local_trace,
)
from optimind.integrations.future_agi.trace import (
    SCHEMA_VERSION,
    TraceDocument,
    TraceSpan,
    build_spans,
    build_trace_document,
)

__all__ = [
    "API_KEY_ENV",
    "PROJECT_ENV",
    "SCHEMA_VERSION",
    "SECRET_KEY_ENV",
    "TRACE_MODE_ENV",
    "FutureAGIConfig",
    "FutureAGIConfigError",
    "FutureAGIExportError",
    "TraceDocument",
    "TraceSpan",
    "build_spans",
    "build_trace_document",
    "emit_spans",
    "export_to_platform",
    "write_local_trace",
]
