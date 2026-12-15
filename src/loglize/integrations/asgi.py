"""ASGI middleware: one transaction and isolation scope per HTTP request or websocket."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from ._web import ServerRequest

Receive = Callable[[], Awaitable[dict]]
Send = Callable[[dict], Awaitable[None]]


def _headers(scope: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in scope.get("headers") or []:
        key = k.decode("latin-1").title()
        out[key] = (out[key] + ", " if key in out else "") + v.decode("latin-1")
    return out


def _url(scope: dict[str, Any], headers: dict[str, str]) -> str:
    scheme = scope.get("scheme") or ("wss" if scope["type"] == "websocket" else "http")
    host = headers.get("Host")
    if not host and scope.get("server"):
        h, p = scope["server"][0], scope["server"][1]
        host = h if p in (80, 443, None) else "%s:%s" % (h, p)
    return "%s://%s%s%s" % (scheme, host or "", scope.get("root_path", ""), scope.get("path", "/"))


def route_name(scope: dict[str, Any]) -> str | None:
    route = scope.get("route")
    if route is not None:
        for attr in ("path_format", "path"):
            p = getattr(route, attr, None)
            if isinstance(p, str):
                return p
    endpoint = scope.get("endpoint")
    if endpoint is not None:
        return getattr(endpoint, "__qualname__", None)
    return None


class LoglizeAsgiMiddleware:
    def __init__(self, app: Callable[..., Awaitable[None]], origin: str = "asgi") -> None:
        self.app = app
        self.origin = origin

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        from ..client import get_client

        client = get_client()
        if scope.get("type") not in ("http", "websocket") or client is None or not client.enabled \
                or scope.get("loglize.wrapped"):
            await self.app(scope, receive, send)
            return
        scope["loglize.wrapped"] = True
        headers = _headers(scope)
        client_addr = scope.get("client")
        method = scope.get("method", "GET") if scope["type"] == "http" else "WEBSOCKET"
        req = ServerRequest(client, method, scope.get("path", "/"), _url(scope, headers),
                            (scope.get("query_string") or b"").decode("latin-1"), headers,
                            client_addr[0] if client_addr else None, self.origin)

        async def _send(message: dict) -> None:
            if message.get("type") == "http.response.start":
                req.set_status(int(message.get("status", 200)))
            await send(message)

        def _name() -> None:
            name = route_name(scope)
            if name:
                req.iso.transaction_name = "%s %s" % (method, name)
                if req.span is not None:
                    req.span.set_name(req.iso.transaction_name, "route")

        try:
            await self.app(scope, receive, _send)
        except Exception as e:
            _name()
            req.set_status(500)
            req.capture(e, self.origin)
            raise
        finally:
            _name()
            req.finish()
