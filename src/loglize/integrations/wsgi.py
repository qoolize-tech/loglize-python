"""WSGI middleware: one transaction and isolation scope per request, unhandled errors reported."""

from __future__ import annotations

from typing import Any, Callable, Iterable

from ._web import ServerRequest


def _headers(environ: dict[str, Any]) -> dict[str, str]:
    out = {}
    for k, v in environ.items():
        if k.startswith("HTTP_"):
            out[k[5:].replace("_", "-").title()] = v
    if environ.get("CONTENT_TYPE"):
        out["Content-Type"] = environ["CONTENT_TYPE"]
    if environ.get("CONTENT_LENGTH"):
        out["Content-Length"] = environ["CONTENT_LENGTH"]
    return out


def _url(environ: dict[str, Any]) -> str:
    scheme = environ.get("wsgi.url_scheme", "http")
    host = environ.get("HTTP_HOST") or "%s:%s" % (environ.get("SERVER_NAME", ""), environ.get("SERVER_PORT", ""))
    path = (environ.get("SCRIPT_NAME", "") + environ.get("PATH_INFO", "")) or "/"
    return "%s://%s%s" % (scheme, host, path)


class _ClosingIterator:
    def __init__(self, inner: Iterable[bytes], req: ServerRequest) -> None:
        self._inner = inner
        self._it = iter(inner)
        self._req = req

    def __iter__(self) -> "_ClosingIterator":
        return self

    def __next__(self) -> bytes:
        try:
            return next(self._it)
        except StopIteration:
            self._req.finish()
            raise
        except Exception as e:
            self._req.capture(e, "wsgi")
            raise

    def close(self) -> None:
        try:
            close = getattr(self._inner, "close", None)
            if close:
                close()
        finally:
            self._req.finish()


class LoglizeWsgiMiddleware:
    def __init__(self, app: Callable[..., Iterable[bytes]], origin: str = "wsgi") -> None:
        self.app = app
        self.origin = origin

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        from ..client import get_client

        client = get_client()
        if client is None or not client.enabled or environ.get("loglize.wrapped"):
            return self.app(environ, start_response)
        environ["loglize.wrapped"] = True
        path = environ.get("PATH_INFO") or "/"
        remote = environ.get("REMOTE_ADDR")
        req = ServerRequest(client, environ.get("REQUEST_METHOD", "GET"), path, _url(environ),
                            environ.get("QUERY_STRING", ""), _headers(environ), remote, self.origin)
        environ["loglize.request"] = req

        def _start_response(status: str, headers: list, exc_info: Any = None) -> Any:
            try:
                req.set_status(int(status.split(" ", 1)[0]))
            except ValueError:
                pass
            return start_response(status, headers, exc_info) if exc_info else start_response(status, headers)

        try:
            result = self.app(environ, _start_response)
        except BaseException as e:
            if isinstance(e, Exception):
                req.set_status(500)
                req.capture(e, self.origin)
            req.finish()
            raise
        return _ClosingIterator(result, req)
