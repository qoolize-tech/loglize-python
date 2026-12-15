from __future__ import annotations

from . import DidNotEnable, Integration

try:
    import fastapi  # noqa: F401
except ImportError:  # pragma: no cover
    raise DidNotEnable("fastapi is not installed")


class FastApiIntegration(Integration):
    """FastAPI runs on Starlette; the Starlette integration does the work. This one only marks FastAPI in use."""

    identifier = "fastapi"

    def setup_once(self) -> None:
        from .starlette import StarletteIntegration

        StarletteIntegration().setup_once() if "starlette" not in Integration._installed else None
        Integration._installed.add("starlette")
