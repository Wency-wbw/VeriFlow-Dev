"""CLI: turn a saved ``RunRecord`` JSON into a Future AGI trace.

    python -m optimind.integrations.future_agi --record runs/run-....json --mode local
    python -m optimind.integrations.future_agi --record runs/run-....json --mode platform

``local`` writes a trace document next to the record and uploads nothing;
``platform`` requires ``FI_API_KEY``/``FI_SECRET_KEY`` and submits through the
official SDK. The command prints a one-line JSON receipt saying exactly which
of the two happened.
"""

import argparse
import json
import sys
from pathlib import Path

from pydantic import ValidationError

from optimind.coding_agent.evidence import RunRecord
from optimind.integrations.future_agi.config import (
    TRACE_MODE_ENV,
    VALID_MODES,
    FutureAGIConfig,
    FutureAGIConfigError,
)
from optimind.integrations.future_agi.exporter import (
    FutureAGIExportError,
    export_to_platform,
    write_local_trace,
)
from optimind.integrations.future_agi.trace import build_trace_document


def _resolve_out(out: Path | None, record_path: Path) -> Path:
    if out is None:
        return record_path.with_suffix(".trace.json")
    return out if out.suffix.lower() == ".json" else out / "trace.json"


def _load_record(path: Path) -> RunRecord:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"cannot read run record {path}: {type(error).__name__}") from error
    return RunRecord.model_validate(payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="optimind.future_agi",
        description="Trace one RunRecord into Future AGI (local file or platform upload).",
    )
    parser.add_argument("--record", type=Path, required=True, help="path to a RunRecord JSON")
    parser.add_argument(
        "--mode",
        choices=VALID_MODES,
        default=None,
        help=f"override {TRACE_MODE_ENV} (default: that variable, else 'off')",
    )
    parser.add_argument("--project", default=None, help="Future AGI project name")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="trace JSON path or directory; default <record>.trace.json",
    )
    args = parser.parse_args(argv)

    try:
        environment = FutureAGIConfig.from_environment()
    except FutureAGIConfigError as error:
        print(str(error), file=sys.stderr)
        return 2
    mode = args.mode or environment.mode
    config = FutureAGIConfig(
        mode=mode,
        project_name=args.project or environment.project_name,
        api_key_present=environment.api_key_present,
        secret_key_present=environment.secret_key_present,
    )
    if mode == "off":
        print(
            f"Future AGI tracing is off ({TRACE_MODE_ENV} unset or 'off'); "
            "nothing was written. Pass --mode local or --mode platform."
        )
        return 0

    try:
        record = _load_record(args.record)
    except (ValueError, ValidationError) as error:
        print(f"invalid run record: {error}", file=sys.stderr)
        return 2

    if mode == "local":
        document = build_trace_document(
            record, export_target="local-file", project_name=config.project_name
        )
        target = write_local_trace(document, _resolve_out(args.out, args.record))
        print(
            json.dumps(
                {
                    "export_target": "local-file",
                    "platform_uploaded": False,
                    "project_name": config.project_name,
                    "run_id": document.run_id,
                    "spans": len(document.spans),
                    "path": str(target),
                },
                ensure_ascii=False,
            )
        )
        return 0

    try:
        document = build_trace_document(
            record, export_target="future-agi-platform", project_name=config.project_name
        )
        receipt = export_to_platform(document, config)
    except FutureAGIExportError as error:
        print(str(error), file=sys.stderr)
        return 2
    document = document.model_copy(update={"platform_uploaded": True})
    if args.out is not None:
        mirror = write_local_trace(document, _resolve_out(args.out, args.record))
        receipt["local_mirror"] = str(mirror)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
