"""Export Future AGI trace documents — local file or official platform SDK.

Two paths, never blended:

* :func:`write_local_trace` writes the trace JSON to a local file. It performs
  no network request and the document says ``export_target="local-file"``,
  ``platform_uploaded=false``.
* :func:`export_to_platform` submits the same spans through the official
  ``fi-instrumentation-otel`` SDK (OTLP). It refuses to run without
  ``FI_API_KEY``/``FI_SECRET_KEY`` and only the caller may mark the document
  ``platform_uploaded=true`` after the dispatch call returns.

Span parentage is emitted with OpenTelemetry's context API so the Future AGI
UI renders the run → step → decision/LLM/patch/verification → final-result
tree. Start/end times are reconstructed from the record's timestamps, so the
dashboard shows the recorded durations rather than export time.
"""

import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from optimind.integrations.future_agi.config import FutureAGIConfig, FutureAGIConfigError
from optimind.integrations.future_agi.trace import SpanStatus, TraceDocument, TraceSpan

OTEL_TRACER_NAME = "optimind.future_agi"


class FutureAGIExportError(RuntimeError):
    """Raised when a Future AGI export cannot be performed. Message is safe to show."""


def _base_time(run_started_at: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(run_started_at)
    except (TypeError, ValueError):
        return datetime.now(UTC)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _to_ns(moment: datetime) -> int:
    return int(moment.timestamp() * 1_000_000_000)


def _status_description(span: TraceSpan) -> str:
    for key in (
        "veriflow.error",
        "veriflow.step.outcome",
        "veriflow.verification.outcome",
        "veriflow.outcome",
    ):
        value = span.attributes.get(key)
        if value:
            return str(value)[:160]
    return span.kind


def emit_spans(
    tracer: Any,
    spans: Sequence[TraceSpan],
    *,
    run_started_at: str,
    status_factory: Callable[[SpanStatus, str], Any] | None = None,
    context_factory: Callable[[Any], Any] | None = None,
) -> int:
    """Emit a span tree through *tracer* and return the number of spans emitted.

    ``status_factory``/``context_factory`` are injectable so unit tests can
    verify hierarchy and status without requiring the optional OpenTelemetry
    packages. Production defaults lazily import the standard OTel API.
    """
    if status_factory is None or context_factory is None:
        try:
            from opentelemetry import trace as otel_trace
        except ImportError as error:  # pragma: no cover - production has the SDK
            raise FutureAGIExportError(
                "Emitting spans requires opentelemetry-api (installed with "
                "fi-instrumentation-otel)."
            ) from error
        if status_factory is None:
            status_code = otel_trace.StatusCode
            status_class = otel_trace.Status

            def status_factory(status: SpanStatus, description: str) -> Any:
                # OpenTelemetry only defines a status description for ERROR; passing
                # one with OK makes the SDK/exporters warn ("description is only
                # valid for ERROR status"), so non-error spans stay description-free.
                if status == "error":
                    return status_class(status_code.ERROR, description)
                return status_class(status_code.OK)

        if context_factory is None:
            context_factory = otel_trace.set_span_in_context

    children: dict[str, list[TraceSpan]] = {}
    roots: list[TraceSpan] = []
    for span in spans:
        if span.parent_id is None:
            roots.append(span)
        else:
            children.setdefault(span.parent_id, []).append(span)
    base = _base_time(run_started_at)
    emitted = 0

    def _emit(span: TraceSpan, parent: Any | None) -> None:
        nonlocal emitted
        start = base + timedelta(seconds=span.start_offset_seconds)
        end = start + timedelta(seconds=span.duration_seconds)
        context = context_factory(parent) if parent is not None else None
        otel_span = tracer.start_span(
            span.name,
            context=context,
            attributes=dict(span.attributes),
            start_time=_to_ns(start),
        )
        emitted += 1
        if span.status != "unset":
            otel_span.set_status(status_factory(span.status, _status_description(span)))
        for child in children.get(span.span_id, []):
            _emit(child, otel_span)
        otel_span.end(end_time=_to_ns(end))

    for root in roots:
        _emit(root, None)
    return emitted


def write_local_trace(document: TraceDocument, path: Path | str) -> Path:
    """Write the trace document to *path* as JSON. No network request is made."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = document.model_dump(mode="json")
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def _default_provider_factory(config: FutureAGIConfig) -> Any:
    try:
        from fi_instrumentation import register
        from fi_instrumentation.fi_types import ProjectType
    except ImportError as error:
        raise FutureAGIExportError(
            "Future AGI platform export requires the official SDK: "
            "pip install fi-instrumentation-otel"
        ) from error
    try:
        return register(
            project_type=ProjectType.OBSERVE,
            project_name=config.project_name,
            verbose=False,
        )
    except Exception as error:  # noqa: BLE001 - surfaced as a stable, secret-free message
        raise FutureAGIExportError(
            "Future AGI register() failed "
            f"({type(error).__name__}); no span was submitted. Check FI_API_KEY/FI_SECRET_KEY "
            "and the FI_BASE_URL/FI_TRACES_URL settings."
        ) from None


def export_to_platform(
    document: TraceDocument,
    config: FutureAGIConfig,
    *,
    provider_factory: Callable[[FutureAGIConfig], Any] | None = None,
) -> dict[str, Any]:
    """Submit the trace via the Future AGI SDK (OTLP) and flush before returning.

    Returns a receipt describing what was dispatched. Future AGI ingestion is
    asynchronous; the receipt deliberately does not claim the dashboard already
    shows the trace.
    """
    try:
        config.require_platform_credentials()
    except FutureAGIConfigError as error:
        raise FutureAGIExportError(str(error)) from error
    factory = provider_factory or _default_provider_factory
    provider = factory(config)
    try:
        tracer = provider.get_tracer(OTEL_TRACER_NAME)
        count = emit_spans(
            tracer,
            document.spans,
            run_started_at=document.run_started_at,
        )
    finally:
        shutdown = getattr(provider, "shutdown", None)
        if callable(shutdown):
            shutdown()
    return {
        "export_target": "future-agi-platform",
        "project_name": config.project_name,
        "spans": count,
        "note": (
            "spans dispatched over OTLP and provider flushed; confirm in the Future AGI dashboard"
        ),
    }


__all__ = [
    "OTEL_TRACER_NAME",
    "FutureAGIExportError",
    "emit_spans",
    "export_to_platform",
    "write_local_trace",
]
