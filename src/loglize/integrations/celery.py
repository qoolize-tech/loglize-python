from __future__ import annotations

from typing import Any

from .. import scope as _scope
from . import DidNotEnable, Integration

try:
    from celery import signals
except ImportError:  # pragma: no cover
    raise DidNotEnable("celery is not installed")


class CeleryIntegration(Integration):
    """Celery: a transaction per task (continuing the trace of the code that queued it), task failures as events,
    and trace headers on published tasks."""

    identifier = "celery"

    def __init__(self, propagate_traces: bool = True) -> None:
        self.propagate_traces = propagate_traces

    def setup_once(self) -> None:
        from ..tracing import continue_trace, create_span, trace_headers

        state: dict[str, Any] = {}

        if self.propagate_traces:
            @signals.before_task_publish.connect(weak=False)
            def on_publish(sender: Any = None, headers: dict | None = None, **kw: Any) -> None:
                if headers is None:
                    return
                for k, v in trace_headers().items():
                    headers.setdefault("loglize-" + k, v)

        @signals.task_prerun.connect(weak=False)
        def on_prerun(task_id: str = "", task: Any = None, **kw: Any) -> None:
            from ..client import get_client

            client = get_client()
            if client is None or not client.enabled:
                return
            iso = _scope.get_isolation_scope().fork()
            cur = _scope.get_current_scope().fork()
            tokens = (_scope._isolation.set(iso), _scope._current.set(cur))
            req = getattr(task, "request", None)
            hdrs = {}
            for k in ("traceparent", "baggage"):
                v = getattr(req, "loglize-" + k, None) or ((getattr(req, "headers", None) or {}).get("loglize-" + k))
                if v:
                    hdrs[k] = v
            prop = continue_trace(hdrs)
            iso.propagation = prop
            name = getattr(task, "name", "celery.task")
            iso.transaction_name = name
            iso.set_tag("celery_task_id", task_id)
            span = create_span(name, "queue.task.celery", force_transaction=True, source="task", propagation=prop,
                               attributes={"messaging.system": "celery", "messaging.message.id": task_id})
            cur.span = span
            state[task_id] = (span, tokens)

        @signals.task_failure.connect(weak=False)
        def on_failure(task_id: str = "", exception: BaseException | None = None, **kw: Any) -> None:
            from ..client import get_client

            client = get_client()
            entry = state.get(task_id)
            if entry is not None:
                entry[0].set_status("internal_error")
            if client is not None and exception is not None:
                client.capture_exception(exception, {"mechanism": {"type": "celery", "handled": False}})

        @signals.task_postrun.connect(weak=False)
        def on_postrun(task_id: str = "", state_name: Any = None, **kw: Any) -> None:
            entry = state.pop(task_id, None)
            if entry is None:
                return
            span, (t1, t2) = entry
            if span.status is None:
                span.set_status("ok" if kw.get("state") in (None, "SUCCESS") else "internal_error")
            span.finish()
            try:
                _scope._current.reset(t2)
                _scope._isolation.reset(t1)
            except ValueError:
                pass
