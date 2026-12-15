"""The public functions. Everything here is safe to call before init (it does nothing)."""

from __future__ import annotations

import functools
import inspect
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Mapping, TypeVar

from . import scope as _scope
from . import tracing as _tracing
from .client import Client, get_client, set_client

F = TypeVar("F", bound=Callable[..., Any])
_last_event_id: str | None = None


def init(dsn: str | None = None, **options: Any) -> Client:
    """Starts the SDK. Reads LOGLIZE_DSN, LOGLIZE_RELEASE, LOGLIZE_ENVIRONMENT when not given.

    Without a DSN the SDK stays off and every call is a no-op.
    """
    from . import integrations

    if dsn is not None:
        options["dsn"] = dsn
    client = Client(**options)
    set_client(client)
    client.integrations = integrations.setup(client.options) if client.dsn else {}
    return client


def is_initialized() -> bool:
    client = get_client()
    return client is not None and client.enabled


def _remember(event_id: str | None) -> str | None:
    global _last_event_id
    if event_id:
        _last_event_id = event_id
    return event_id


def last_event_id() -> str | None:
    return _last_event_id


def capture_exception(error: BaseException | None = None, **scope_kwargs: Any) -> str | None:
    """Reports an exception (the one being handled when none is given)."""
    client = get_client()
    return _remember(client.capture_exception(error, **scope_kwargs)) if client else None


def capture_message(message: str, level: str = "info", **scope_kwargs: Any) -> str | None:
    client = get_client()
    return _remember(client.capture_message(message, level, **scope_kwargs)) if client else None


def capture_event(event: dict[str, Any], hint: dict[str, Any] | None = None, **scope_kwargs: Any) -> str | None:
    client = get_client()
    return _remember(client.capture_event(event, hint, **scope_kwargs)) if client else None


def capture_feedback(message: str, name: str | None = None, email: str | None = None,
                     associated_event_id: str | None = None) -> str | None:
    client = get_client()
    return client.capture_feedback(message, name, email, associated_event_id) if client else None


def add_breadcrumb(crumb: dict[str, Any] | None = None, hint: dict[str, Any] | None = None, **kwargs: Any) -> None:
    client = get_client()
    if client is None or not client.enabled:
        return
    data = dict(crumb or {})
    data.update(kwargs)
    before = client.options.get("before_breadcrumb")
    if before:
        data = before(data, hint or {})
        if not data:
            return
    _scope.get_isolation_scope().add_breadcrumb(data, int(client.options["max_breadcrumbs"]))


def set_user(user: dict[str, Any] | None) -> None:
    _scope.get_isolation_scope().set_user(user)


def set_tag(key: str, value: Any) -> None:
    _scope.get_isolation_scope().set_tag(key, value)


def set_tags(tags: Mapping[str, Any]) -> None:
    _scope.get_isolation_scope().set_tags(dict(tags))


def set_extra(key: str, value: Any) -> None:
    _scope.get_isolation_scope().set_extra(key, value)


def set_context(key: str, value: dict[str, Any] | None) -> None:
    _scope.get_isolation_scope().set_context(key, value)


def set_level(level: str) -> None:
    _scope.get_isolation_scope().set_level(level)


def add_attachment(bytes: bytes | None = None, filename: str | None = None, path: str | None = None,
                   content_type: str | None = None) -> None:
    _scope.get_isolation_scope().add_attachment(bytes, filename, path, content_type)


new_scope = _scope.new_scope
isolation_scope = _scope.isolation_scope
get_current_scope = _scope.get_current_scope
get_isolation_scope = _scope.get_isolation_scope
get_global_scope = _scope.get_global_scope
start_span = _tracing.start_span
get_traceparent = _tracing.get_traceparent
get_baggage = _tracing.get_baggage


def get_active_span() -> _tracing.Span | None:
    return _scope.active_span()


def start_transaction(name: str, op: str | None = None, **kwargs: Any) -> Any:
    """Starts a new root span even when another span is active."""
    return _tracing.start_span(name, op, force_transaction=True, **kwargs)


@contextmanager
def continue_trace(headers: Mapping[str, str]) -> Iterator[None]:
    """Continues the trace an incoming request carries (traceparent / baggage) for the block."""
    with _scope.isolation_scope() as iso:
        iso.propagation = _tracing.continue_trace(headers)
        yield


def trace(func: F | None = None, *, op: str | None = None, name: str | None = None) -> Any:
    """Decorator: runs the function inside a span (async functions too)."""

    def wrap(fn: F) -> F:
        span_name = name or getattr(fn, "__qualname__", fn.__name__)
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def aw(*a: Any, **kw: Any) -> Any:
                with _tracing.start_span(span_name, op or "function"):
                    return await fn(*a, **kw)

            return aw  # type: ignore[return-value]

        @functools.wraps(fn)
        def w(*a: Any, **kw: Any) -> Any:
            with _tracing.start_span(span_name, op or "function"):
                return fn(*a, **kw)

        return w  # type: ignore[return-value]

    return wrap(func) if func is not None else wrap


def flush(timeout: float | None = None) -> bool:
    client = get_client()
    return client.flush(timeout) if client else True


def close(timeout: float | None = None) -> bool:
    client = get_client()
    if client is None:
        return True
    ok = client.close(timeout)
    set_client(None)
    return ok


# cron monitors ------------------------------------------------------------------

def capture_check_in(monitor_slug: str, status: str, check_in_id: str | None = None, duration: float | None = None,
                     monitor_config: dict[str, Any] | None = None) -> str | None:
    client = get_client()
    return client.capture_check_in(monitor_slug, status, check_in_id, duration, monitor_config) if client else None


class monitor:
    """Reports a scheduled job's runs: in_progress when it starts, ok or error when it ends.

        @loglize.monitor("nightly-billing", schedule="0 3 * * *")
        def bill(): ...

        with loglize.monitor("sync"):
            sync()
    """

    def __init__(self, monitor_slug: str, schedule: str | dict[str, Any] | None = None,
                 checkin_margin: int | None = None, max_runtime: int | None = None, timezone: str | None = None) -> None:
        self.slug = monitor_slug
        cfg: dict[str, Any] = {}
        if isinstance(schedule, str):
            cfg["schedule"] = {"type": "crontab", "value": schedule}
        elif isinstance(schedule, dict):
            cfg["schedule"] = schedule
        if checkin_margin is not None:
            cfg["checkin_margin"] = checkin_margin
        if max_runtime is not None:
            cfg["max_runtime"] = max_runtime
        if timezone:
            cfg["timezone"] = timezone
        self.config = cfg or None
        self._id: str | None = None
        self._start = 0.0

    def __enter__(self) -> "monitor":
        self._start = time.monotonic()
        self._id = capture_check_in(self.slug, "in_progress", monitor_config=self.config)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        capture_check_in(self.slug, "error" if exc is not None else "ok", self._id,
                         time.monotonic() - self._start, self.config)

    def __call__(self, fn: F) -> F:
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def aw(*a: Any, **kw: Any) -> Any:
                m = monitor(self.slug)
                m.config = self.config
                with m:
                    return await fn(*a, **kw)

            return aw  # type: ignore[return-value]

        @functools.wraps(fn)
        def w(*a: Any, **kw: Any) -> Any:
            m = monitor(self.slug)
            m.config = self.config
            with m:
                return fn(*a, **kw)

        return w  # type: ignore[return-value]


# structured logs and metrics ---------------------------------------------------------

class _Logger:
    """loglize.logger.info("Order %s paid", 42, attributes={...}) -> Loglize Logs (needs enable_logs=True)."""

    def _log(self, level: str, template: str, *args: Any, attributes: Mapping[str, Any] | None = None,
             **kwargs: Any) -> None:
        client = get_client()
        if client is None:
            return
        attrs: dict[str, Any] = dict(attributes or {})
        attrs.update(kwargs)
        body = template
        if args:
            try:
                body = template % args
            except Exception:
                body = template + " " + " ".join(str(a) for a in args)
            attrs["loglize.message.template"] = template
            for i, a in enumerate(args):
                attrs["loglize.message.parameter.%d" % i] = a if isinstance(a, (bool, int, float, str)) else str(a)
        client.capture_log(level, body, attrs)

    def trace(self, template: str, *args: Any, **kw: Any) -> None:
        self._log("trace", template, *args, **kw)

    def debug(self, template: str, *args: Any, **kw: Any) -> None:
        self._log("debug", template, *args, **kw)

    def info(self, template: str, *args: Any, **kw: Any) -> None:
        self._log("info", template, *args, **kw)

    def warning(self, template: str, *args: Any, **kw: Any) -> None:
        self._log("warn", template, *args, **kw)

    warn = warning

    def error(self, template: str, *args: Any, **kw: Any) -> None:
        self._log("error", template, *args, **kw)

    def fatal(self, template: str, *args: Any, **kw: Any) -> None:
        self._log("fatal", template, *args, **kw)


class _Metrics:
    """loglize.metrics.count("checkout.completed"), .gauge("queue.depth", 12), .distribution("latency", 182, unit="millisecond")."""

    def count(self, name: str, value: float = 1, unit: str | None = None,
              attributes: Mapping[str, Any] | None = None) -> None:
        client = get_client()
        if client:
            client.capture_metric("counter", name, value, unit, dict(attributes or {}))

    def gauge(self, name: str, value: float, unit: str | None = None,
              attributes: Mapping[str, Any] | None = None) -> None:
        client = get_client()
        if client:
            client.capture_metric("gauge", name, value, unit, dict(attributes or {}))

    def distribution(self, name: str, value: float, unit: str | None = None,
                     attributes: Mapping[str, Any] | None = None) -> None:
        client = get_client()
        if client:
            client.capture_metric("distribution", name, value, unit, dict(attributes or {}))


logger = _Logger()
metrics = _Metrics()
