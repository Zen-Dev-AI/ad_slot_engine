"""Structured logging: one JSON object per line, for our code and libraries.

Standard-library ``logging`` (Uvicorn, SQLAlchemy, Alembic) goes through the
same processors, so every line has the same keys.
"""

import logging
import sys
from typing import Any

import structlog
from opentelemetry import trace
from structlog.typing import EventDict, Processor, WrappedLogger


def _add_trace_ids(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """Link log lines to traces in Grafana."""
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
        event_dict["span_id"] = format(ctx.span_id, "016x")
    return event_dict


def configure_logging(
    *,
    level: str = "INFO",
    json: bool = True,
    extra_handlers: list[logging.Handler] | None = None,
) -> None:
    """Send structlog and standard-library logs to stdout in one format."""
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        _add_trace_ids,
        structlog.processors.StackInfoRenderer(),
    ]
    structlog.configure(
        processors=[
            *shared,
            # Hand over to the formatter below, which renders.
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    render: list[Processor] = (
        [structlog.processors.format_exc_info, structlog.processors.JSONRenderer()]
        if json
        else [structlog.dev.ConsoleRenderer()]
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                *render,
            ],
        )
    )
    root = logging.getLogger()
    root.handlers = [handler, *(extra_handlers or [])]
    root.setLevel(level)

    # Uvicorn's records reach the root handler. Its access log is off: our
    # middleware writes one line per request, with more context.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lib = logging.getLogger(name)
        lib.handlers.clear()
        lib.propagate = True
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


# A structlog field with one of these names must not overwrite the record's own.
_RECORD_ATTRS = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}
# Fields the OpenTelemetry handler already takes from the record itself.
_FROM_RECORD = frozenset(
    {"event", "level", "logger", "timestamp", "trace_id", "span_id", "exc_info"}
)


class FlattenStructlogRecords(logging.Filter):
    """Turn a structlog record into a plain one, for the OpenTelemetry handler.

    structlog's records carry the event dict as ``msg``, a shape only its own
    formatter knows. A filter may return a new record: this handler gets that
    one, and the others still get the original.
    """

    def filter(self, record: logging.LogRecord) -> logging.LogRecord | bool:
        if not isinstance(record.msg, dict):
            return True  # a standard-library record: already plain
        fields: dict[str, Any] = record.msg
        flat = logging.makeLogRecord(
            {k: v for k, v in vars(record).items() if not k.startswith("_")}
        )
        flat.msg = str(fields.get("event", ""))
        flat.args = None
        flat.exc_info = _exc_info(fields.get("exc_info"))
        for key, value in fields.items():
            if key not in _FROM_RECORD:
                name = f"{key}_" if key in _RECORD_ATTRS else key
                plain = isinstance(value, str | int | float | bool)
                setattr(flat, name, value if plain else str(value))
        return flat


def _exc_info(value: object) -> Any:
    if isinstance(value, BaseException):
        return (type(value), value, value.__traceback__)
    if value is True:
        return sys.exc_info()
    return value if isinstance(value, tuple) else None
