from __future__ import annotations

import logging
from typing import Any

from .. import scope as _scope
from . import Integration

_IGNORED = {"loglize", "loglize.sdk", "urllib3.connectionpool"}
_LEVELS = {
    logging.CRITICAL: "fatal", logging.ERROR: "error", logging.WARNING: "warning",
    logging.INFO: "info", logging.DEBUG: "debug",
}
_LOG_LEVELS = {"fatal": "fatal", "error": "error", "warning": "warn", "info": "info", "debug": "debug"}
_RECORD_FIELDS = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime", "taskName"}


def _level(levelno: int) -> str:
    for threshold in (logging.CRITICAL, logging.ERROR, logging.WARNING, logging.INFO):
        if levelno >= threshold:
            return _LEVELS[threshold]
    return "debug"


def ignore_logger(name: str) -> None:
    """Stops a logger's records from becoming breadcrumbs, events or Loglize logs."""
    _IGNORED.add(name)


class LoggingIntegration(Integration):
    """stdlib logging: INFO+ become breadcrumbs, ERROR+ become events, INFO+ go to Loglize Logs when enable_logs."""

    identifier = "logging"

    def __init__(self, level: int | None = logging.INFO, event_level: int | None = logging.ERROR,
                 logs_level: int | None = logging.INFO) -> None:
        self.level = level
        self.event_level = event_level
        self.logs_level = logs_level

    def setup_once(self) -> None:
        integ = self
        original = logging.Logger.callHandlers

        def call_handlers(self_logger: logging.Logger, record: logging.LogRecord) -> None:
            try:
                integ._handle(record)
            except Exception:
                pass
            original(self_logger, record)

        logging.Logger.callHandlers = call_handlers  # type: ignore[method-assign]

    def _handle(self, record: logging.LogRecord) -> None:
        from ..client import get_client

        if record.name in _IGNORED or record.name.split(".")[0] in _IGNORED:
            return
        if getattr(record, "_loglize_seen", False):
            return
        record._loglize_seen = True  # type: ignore[attr-defined]
        client = get_client()
        if client is None or not client.enabled:
            return
        level = _level(record.levelno)
        extra = {k: v for k, v in vars(record).items() if k not in _RECORD_FIELDS and not k.startswith("_")}

        if self.event_level is not None and record.levelno >= self.event_level:
            message = _message(record)
            event: dict[str, Any] = {"level": level, "logger": record.name,
                                     "logentry": {"message": str(record.msg), "params": _params(record.args),
                                                  "formatted": message}}
            hint: dict[str, Any] = {"log_record": record}
            if record.exc_info and record.exc_info[1] is not None:
                from ..stacktrace import exceptions_from_error

                exc = record.exc_info[1]
                event["exception"] = {"values": exceptions_from_error(exc, client.options,
                                                                      {"type": "logging", "handled": True})}
                hint["original_exception"] = exc
            else:
                event["message"] = {"formatted": message}
            if extra:
                event["extra"] = extra
            client.capture_event(event, hint)
        elif self.level is not None and record.levelno >= self.level:
            crumb = {"type": "log", "category": record.name, "level": level, "message": _message(record),
                     "timestamp": record.created}
            if extra:
                crumb["data"] = {k: str(v) for k, v in extra.items()}
            before = client.options.get("before_breadcrumb")
            if before:
                crumb = before(crumb, {"log_record": record})
            if crumb:
                _scope.get_isolation_scope().add_breadcrumb(crumb, int(client.options["max_breadcrumbs"]))

        if client.options.get("enable_logs") and self.logs_level is not None and record.levelno >= self.logs_level:
            attrs: dict[str, Any] = {"logger.name": record.name, "code.file.path": record.pathname,
                                     "code.line.number": record.lineno, "code.function.name": record.funcName,
                                     "thread.name": record.threadName}
            if isinstance(record.msg, str) and record.args:
                attrs["loglize.message.template"] = record.msg
            for k, v in extra.items():
                attrs[k] = v
            client.capture_log(_LOG_LEVELS[level] if record.levelno >= logging.INFO else "debug", _message(record), attrs)


def _message(record: logging.LogRecord) -> str:
    try:
        return record.getMessage()
    except Exception:
        return str(record.msg)


def _params(args: Any) -> list:
    if isinstance(args, tuple):
        return [str(a) for a in args]
    if isinstance(args, dict):
        return [str(args)]
    return []
