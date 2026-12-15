from __future__ import annotations

from typing import Any

from .. import scope as _scope
from . import DidNotEnable, Integration
from .stdlib import should_propagate

try:
    import httpx
except ImportError:  # pragma: no cover
    raise DidNotEnable("httpx is not installed")


def _before(request: Any) -> Any:
    from ..client import get_client
    from ..tracing import trace_headers

    client = get_client()
    if client is None or not client.enabled:
        return None
    url = str(request.url)
    span = None
    parent = _scope.active_span()
    if parent is not None:
        span = parent.start_child("%s %s" % (request.method, url.split("?")[0]), "http.client")
        span.set_attributes({"http.request.method": request.method, "url.full": url.split("?")[0],
                             "server.address": request.url.host})
    if should_propagate(client, url):
        headers = trace_headers()
        if span is not None:
            headers["traceparent"] = span.to_traceparent()
        for k, v in headers.items():
            if k not in request.headers:
                request.headers[k] = v
    return client, span, url


def _after(state: Any, request: Any, status: int | None, error: BaseException | None) -> None:
    if state is None:
        return
    client, span, url = state
    if span is not None:
        if status is not None:
            span.set_http_status(status)
        else:
            span.set_status("internal_error")
        span.finish()
    crumb = {"type": "http", "category": "http", "level": "info" if (status or 500) < 400 else "warning",
             "data": {"method": request.method, "url": url.split("?")[0], **({"status_code": status} if status else {})}}
    _scope.get_isolation_scope().add_breadcrumb(crumb, int(client.options["max_breadcrumbs"]))


class HttpxIntegration(Integration):
    """httpx (sync and async): outgoing spans, breadcrumbs and trace headers."""

    identifier = "httpx"

    def setup_once(self) -> None:
        real_send = httpx.Client.send
        real_async_send = httpx.AsyncClient.send

        def send(self_client: Any, request: Any, *a: Any, **kw: Any) -> Any:
            state = _before(request)
            try:
                resp = real_send(self_client, request, *a, **kw)
            except BaseException as e:
                _after(state, request, None, e)
                raise
            _after(state, request, resp.status_code, None)
            return resp

        async def async_send(self_client: Any, request: Any, *a: Any, **kw: Any) -> Any:
            state = _before(request)
            try:
                resp = await real_async_send(self_client, request, *a, **kw)
            except BaseException as e:
                _after(state, request, None, e)
                raise
            _after(state, request, resp.status_code, None)
            return resp

        httpx.Client.send = send  # type: ignore[method-assign]
        httpx.AsyncClient.send = async_send  # type: ignore[method-assign]
