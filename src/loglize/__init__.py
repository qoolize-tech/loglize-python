"""Loglize SDK for Python: errors, tracing, logs, metrics and cron monitors.

    import loglize
    loglize.init(dsn="https://<key>@<ingest-host>/<project>", traces_sample_rate=0.2)
"""

from ._version import VERSION, __version__
from .api import (
    add_attachment,
    add_breadcrumb,
    capture_check_in,
    capture_event,
    capture_exception,
    capture_feedback,
    capture_message,
    close,
    continue_trace,
    flush,
    get_active_span,
    get_baggage,
    get_current_scope,
    get_global_scope,
    get_isolation_scope,
    get_traceparent,
    init,
    is_initialized,
    isolation_scope,
    last_event_id,
    logger,
    metrics,
    monitor,
    new_scope,
    set_context,
    set_extra,
    set_level,
    set_tag,
    set_tags,
    set_user,
    start_span,
    start_transaction,
    trace,
)
from .client import Client, get_client
from .scope import Scope
from .tracing import Span

__all__ = [
    "VERSION", "__version__", "Client", "Scope", "Span", "add_attachment", "add_breadcrumb", "capture_check_in",
    "capture_event", "capture_exception", "capture_feedback", "capture_message", "close", "continue_trace", "flush",
    "get_active_span", "get_baggage", "get_client", "get_current_scope", "get_global_scope", "get_isolation_scope",
    "get_traceparent", "init", "is_initialized", "isolation_scope", "last_event_id", "logger", "metrics", "monitor",
    "new_scope", "set_context", "set_extra", "set_level", "set_tag", "set_tags", "set_user", "start_span",
    "start_transaction", "trace",
]
