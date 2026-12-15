from __future__ import annotations

from typing import Any

from .. import scope as _scope
from . import DidNotEnable, Integration

try:
    import django
    from django.core import signals
except ImportError:  # pragma: no cover
    raise DidNotEnable("django is not installed")


class DjangoIntegration(Integration):
    """Django (WSGI and ASGI): request transactions named by URL route, unhandled view errors, SQL spans,
    the logged-in user (with send_default_pii)."""

    identifier = "django"

    def __init__(self, transaction_style: str = "url", record_sql: bool = True) -> None:
        if transaction_style not in ("url", "function_name"):
            raise ValueError("transaction_style must be 'url' or 'function_name'")
        self.transaction_style = transaction_style
        self.record_sql = record_sql

    def setup_once(self) -> None:
        from django.core.handlers.base import BaseHandler
        from django.core.handlers.wsgi import WSGIHandler

        from .wsgi import LoglizeWsgiMiddleware

        style = self.transaction_style

        original_wsgi = WSGIHandler.__call__

        def wsgi_call(self_h: Any, environ: dict, start_response: Any) -> Any:
            return LoglizeWsgiMiddleware(lambda e, s: original_wsgi(self_h, e, s), origin="django")(environ, start_response)

        WSGIHandler.__call__ = wsgi_call  # type: ignore[method-assign]

        try:
            from django.core.handlers.asgi import ASGIHandler

            from .asgi import LoglizeAsgiMiddleware

            original_asgi = ASGIHandler.__call__

            async def asgi_call(self_h: Any, scope: dict, receive: Any, send: Any) -> None:
                async def inner(s: dict, r: Any, sn: Any) -> None:
                    await original_asgi(self_h, s, r, sn)

                await LoglizeAsgiMiddleware(inner, origin="django")(scope, receive, send)

            ASGIHandler.__call__ = asgi_call  # type: ignore[method-assign]
        except ImportError:  # pragma: no cover
            pass

        original_resolve = getattr(BaseHandler, "resolve_request", None)
        if original_resolve is not None:
            def resolve_request(self_h: Any, request: Any) -> Any:
                match = original_resolve(self_h, request)
                try:
                    _name_transaction(request, match, style)
                except Exception:
                    pass
                return match

            BaseHandler.resolve_request = resolve_request  # type: ignore[method-assign]

        def on_exception(sender: Any, request: Any = None, **kw: Any) -> None:
            import sys

            from ..client import get_client

            client = get_client()
            exc = sys.exc_info()[1]
            if client is None or exc is None:
                return
            if request is not None:
                _attach_user(client, request)
            client.capture_exception(exc, {"mechanism": {"type": "django", "handled": False}})

        signals.got_request_exception.connect(on_exception, weak=False, dispatch_uid="loglize.django")

        if self.record_sql:
            _install_sql_spans()


def _name_transaction(request: Any, match: Any, style: str) -> None:
    if match is None:
        return
    if style == "url":
        route = getattr(match, "route", None) or request.path_info
        if not route.startswith("/"):
            route = "/" + route
        name, source = "%s %s" % (request.method, route), "route"
    else:
        name, source = getattr(match, "_func_path", None) or str(match.func), "component"
    _scope.get_isolation_scope().set_transaction_name(name, source)
    span = _scope.active_span()
    if span is not None and style == "url":
        span.root.set_attribute("http.route", name.split(" ", 1)[1])


def _attach_user(client: Any, request: Any) -> None:
    if not client.options.get("send_default_pii"):
        return
    user = getattr(request, "user", None)
    try:
        if user is not None and user.is_authenticated:
            data = dict(_scope.get_isolation_scope().user or {})
            data["id"] = str(user.pk)
            email = getattr(user, "email", None)
            if email:
                data["email"] = email
            username = user.get_username() if hasattr(user, "get_username") else None
            if username:
                data["username"] = username
            _scope.get_isolation_scope().set_user(data)
    except Exception:
        pass


def _install_sql_spans() -> None:
    from django.db.backends.signals import connection_created

    def wrapper(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        parent = _scope.active_span()
        if parent is None:
            return execute(sql, params, many, context)
        conn = context.get("connection")
        span = parent.start_child(sql if len(sql) < 2000 else sql[:2000], "db.sql.query")
        span.set_attribute("db.system", getattr(conn, "vendor", "sql"))
        if conn is not None and getattr(conn, "alias", None):
            span.set_attribute("db.name", conn.settings_dict.get("NAME") if hasattr(conn, "settings_dict") else conn.alias)
        try:
            result = execute(sql, params, many, context)
            span.set_status("ok")
            return result
        except Exception:
            span.set_status("internal_error")
            raise
        finally:
            span.finish()

    def on_connect(sender: Any, connection: Any, **kw: Any) -> None:
        if wrapper not in connection.execute_wrappers:
            connection.execute_wrappers.append(wrapper)

    connection_created.connect(on_connect, weak=False, dispatch_uid="loglize.django.sql")
