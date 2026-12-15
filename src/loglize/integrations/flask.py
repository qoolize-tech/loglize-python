from __future__ import annotations

from typing import Any

from .. import scope as _scope
from . import DidNotEnable, Integration

try:
    import flask
    from flask import signals
except ImportError:  # pragma: no cover
    raise DidNotEnable("flask is not installed")


class FlaskIntegration(Integration):
    """Flask: request transactions named by URL rule, unhandled view errors, the logged-in user (with PII)."""

    identifier = "flask"

    def __init__(self, transaction_style: str = "url") -> None:
        if transaction_style not in ("url", "endpoint"):
            raise ValueError("transaction_style must be 'url' or 'endpoint'")
        self.transaction_style = transaction_style

    def setup_once(self) -> None:
        from .wsgi import LoglizeWsgiMiddleware

        style = self.transaction_style
        original_call = flask.Flask.__call__

        def __call__(self_app: Any, environ: dict, start_response: Any) -> Any:
            return LoglizeWsgiMiddleware(lambda e, s: original_call(self_app, e, s), origin="flask")(environ, start_response)

        flask.Flask.__call__ = __call__  # type: ignore[method-assign]

        def on_request_started(sender: Any, **kw: Any) -> None:
            req = flask.request
            rule = req.url_rule
            if rule is None:
                return
            name = rule.rule if style == "url" else (req.endpoint or rule.rule)
            _scope.get_isolation_scope().set_transaction_name("%s %s" % (req.method, name) if style == "url" else name,
                                                              "route" if style == "url" else "component")
            span = _scope.active_span()
            if span is not None:
                span.root.set_attribute("http.route", rule.rule)

        def on_exception(sender: Any, exception: BaseException, **kw: Any) -> None:
            from ..client import get_client

            client = get_client()
            if client is not None:
                _attach_user(client)
                client.capture_exception(exception, {"mechanism": {"type": "flask", "handled": False}})

        signals.request_started.connect(on_request_started, weak=False)
        signals.got_request_exception.connect(on_exception, weak=False)


def _attach_user(client: Any) -> None:
    if not client.options.get("send_default_pii"):
        return
    try:
        from flask_login import current_user  # type: ignore

        if current_user and current_user.is_authenticated:
            user = dict(_scope.get_isolation_scope().user or {})
            user["id"] = str(current_user.get_id())
            _scope.get_isolation_scope().set_user(user)
    except Exception:
        pass
