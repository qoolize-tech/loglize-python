"""Shared request handling for WSGI and ASGI servers: request data, the server transaction, request sessions."""

from __future__ import annotations

from typing import Any, Mapping
from urllib.parse import urlsplit

from .. import scope as _scope
from ..tracing import Span, continue_trace, create_span

_SKIP_PATHS = ("/health", "/healthz", "/ready", "/readyz", "/livez", "/ping", "/metrics", "/favicon.ico")


def ignored_path(path: str, client: Any) -> bool:
    ignored = client.options.get("ignore_transactions_paths")
    paths = _SKIP_PATHS if ignored is None else tuple(ignored)
    return path in paths


def request_data(method: str, url: str, query: str, headers: Mapping[str, str], client: Any,
                 remote_addr: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"method": method, "url": url, "headers": dict(headers)}
    if query:
        data["query_string"] = query
    if client.options.get("send_default_pii"):
        if remote_addr:
            data["env"] = {"REMOTE_ADDR": remote_addr}
        cookie = {k.lower(): v for k, v in headers.items()}.get("cookie")
        if cookie:
            data["cookies"] = dict(p.strip().split("=", 1) for p in cookie.split(";") if "=" in p)
    return data


class ServerRequest:
    """Holds the per-request state between start and finish (works for sync and async servers)."""

    def __init__(self, client: Any, method: str, path: str, url: str, query: str, headers: Mapping[str, str],
                 remote_addr: str | None, origin: str) -> None:
        self.client = client
        self.span: Span | None = None
        self._done = False
        self._tokens: Any = None
        self._prev_span: Span | None = None
        iso = _scope.get_isolation_scope().fork()
        cur = _scope.get_current_scope().fork()
        self._tokens = (_scope._isolation.set(iso), _scope._current.set(cur))
        self.iso = iso
        prop = continue_trace(headers)
        iso.propagation = prop
        iso.request = request_data(method, url, query, headers, client, remote_addr)
        if client.options.get("send_default_pii") and remote_addr:
            iso.user = {"ip_address": remote_addr}
        client.start_request_session()
        if not ignored_path(path, client):
            self.span = create_span("%s %s" % (method, path), "http.server", force_transaction=True, source="url",
                                    propagation=prop, attributes={
                                        "http.request.method": method, "url.path": path, "loglize.origin": origin})
            if url:
                self.span.set_attribute("url.full", url.split("?")[0])
            cur.span = self.span
        iso.transaction_name = "%s %s" % (method, path)

    def set_status(self, code: int) -> None:
        if self.span is not None:
            self.span.set_http_status(code)
        if code >= 500 and isinstance(self.iso.session, dict):
            self.iso.session["errored"] = True

    def capture(self, exc: BaseException, mechanism: str) -> None:
        if self.span is not None:
            self.span.set_status("internal_error")
        self.client.capture_exception(exc, {"mechanism": {"type": mechanism, "handled": False}})

    def finish(self) -> None:
        if self._done:
            return
        self._done = True
        try:
            if self.span is not None:
                self.span.finish()
            self.client.end_request_session()
        finally:
            if self._tokens is not None:
                t1, t2 = self._tokens
                self._tokens = None
                try:
                    _scope._current.reset(t2)
                    _scope._isolation.reset(t1)
                except ValueError:  # finished in another context (generator closed elsewhere)
                    pass


def split_url(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.path or "/", parts.query
