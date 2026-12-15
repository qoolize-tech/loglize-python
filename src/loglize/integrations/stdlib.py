from __future__ import annotations

import re
from http.client import HTTPConnection
from typing import Any

from .. import scope as _scope
from . import Integration


def should_propagate(client: Any, url: str) -> bool:
    targets = client.options.get("trace_propagation_targets") or []
    for t in targets:
        if isinstance(t, str) and (t in url or re.search(t, url)):
            return True
    return False


def outgoing_url(conn: HTTPConnection, path: str) -> str:
    if path.startswith("http://") or path.startswith("https://"):
        return path
    scheme = "https" if conn.__class__.__name__ == "HTTPSConnection" or conn.port == 443 else "http"
    port = "" if conn.port in (None, 80, 443) else ":%s" % conn.port
    return "%s://%s%s%s" % (scheme, conn.host, port, path)


class StdlibIntegration(Integration):
    """Outgoing HTTP through http.client (urllib, requests, urllib3 use it): spans, breadcrumbs, trace headers."""

    identifier = "stdlib"

    def setup_once(self) -> None:
        real_putrequest = HTTPConnection.putrequest
        real_getresponse = HTTPConnection.getresponse

        def putrequest(self_conn: HTTPConnection, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
            from ..client import get_client
            from ..transport import is_sdk_request
            from ..tracing import trace_headers

            rv = real_putrequest(self_conn, method, url, *args, **kwargs)
            client = get_client()
            if client is None or not client.enabled or is_sdk_request():
                return rv
            full = outgoing_url(self_conn, url)
            span = None
            parent = _scope.active_span()
            if parent is not None:
                span = parent.start_child("%s %s" % (method, full.split("?")[0]), "http.client")
                span.set_attributes({"http.request.method": method, "url.full": full.split("?")[0],
                                     "server.address": self_conn.host})
            self_conn._loglize = {"method": method, "url": full, "span": span}  # type: ignore[attr-defined]
            if should_propagate(client, full):
                headers = trace_headers()
                if span is not None:
                    headers["traceparent"] = span.to_traceparent()
                for k, v in headers.items():
                    try:
                        self_conn.putheader(k, v)
                    except Exception:
                        pass
            return rv

        def getresponse(self_conn: HTTPConnection, *args: Any, **kwargs: Any) -> Any:
            from ..client import get_client

            info = getattr(self_conn, "_loglize", None)
            try:
                resp = real_getresponse(self_conn, *args, **kwargs)
            except Exception:
                if info and info.get("span") is not None:
                    info["span"].set_status("internal_error")
                    info["span"].finish()
                raise
            if info:
                self_conn._loglize = None  # type: ignore[attr-defined]
                span = info.get("span")
                if span is not None:
                    span.set_http_status(resp.status)
                    span.finish()
                client = get_client()
                if client is not None:
                    crumb = {"type": "http", "category": "http", "level": "info" if resp.status < 400 else "warning",
                             "data": {"method": info["method"], "url": info["url"].split("?")[0],
                                      "status_code": resp.status}}
                    before = client.options.get("before_breadcrumb")
                    if before:
                        crumb = before(crumb, {"response": resp})
                    if crumb:
                        _scope.get_isolation_scope().add_breadcrumb(crumb, int(client.options["max_breadcrumbs"]))
            return resp

        HTTPConnection.putrequest = putrequest  # type: ignore[method-assign]
        HTTPConnection.getresponse = getresponse  # type: ignore[method-assign]
