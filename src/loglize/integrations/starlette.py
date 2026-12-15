from __future__ import annotations

from typing import Any

from . import DidNotEnable, Integration

try:
    from starlette.applications import Starlette
except ImportError:  # pragma: no cover
    raise DidNotEnable("starlette is not installed")


class StarletteIntegration(Integration):
    """Starlette (and FastAPI on top of it): transactions named by route, unhandled errors."""

    identifier = "starlette"

    def setup_once(self) -> None:
        from .asgi import LoglizeAsgiMiddleware

        original_call = Starlette.__call__

        async def __call__(self_app: Any, scope: dict, receive: Any, send: Any) -> None:
            async def inner(s: dict, r: Any, sn: Any) -> None:
                await original_call(self_app, s, r, sn)

            origin = "fastapi" if type(self_app).__module__.startswith("fastapi") else "starlette"
            await LoglizeAsgiMiddleware(inner, origin=origin)(scope, receive, send)

        Starlette.__call__ = __call__  # type: ignore[method-assign]
