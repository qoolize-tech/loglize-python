"""Integrations hook the SDK into Python and frameworks. Each is set up once per process."""

from __future__ import annotations

import importlib
from typing import Any

from ..utils import logger


class Integration:
    identifier = "base"
    _installed: set = set()

    def setup_once(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError


DEFAULT = [
    "loglize.integrations.dedupe.DedupeIntegration",
    "loglize.integrations.excepthook.ExcepthookIntegration",
    "loglize.integrations.threading_.ThreadingIntegration",
    "loglize.integrations.logging_.LoggingIntegration",
    "loglize.integrations.stdlib.StdlibIntegration",
    "loglize.integrations.modules.ModulesIntegration",
]

AUTO = [
    "loglize.integrations.django.DjangoIntegration",
    "loglize.integrations.flask.FlaskIntegration",
    "loglize.integrations.starlette.StarletteIntegration",
    "loglize.integrations.fastapi.FastApiIntegration",
    "loglize.integrations.httpx.HttpxIntegration",
    "loglize.integrations.celery.CeleryIntegration",
]


class DidNotEnable(Exception):
    """Raised by setup_once when the library it hooks is not installed."""


def _load(path: str) -> Any:
    mod, _, name = path.rpartition(".")
    return getattr(importlib.import_module(mod), name)


def setup(options: dict[str, Any]) -> dict[str, Integration]:
    chosen: dict[str, Integration] = {}
    explicit = list(options.get("integrations") or [])
    disabled = {getattr(i, "identifier", i) for i in options.get("disabled_integrations") or []}
    candidates: list[tuple[Any, bool]] = []
    if options.get("default_integrations", True):
        candidates += [(p, False) for p in DEFAULT]
        if options.get("auto_enabling_integrations", True):
            candidates += [(p, True) for p in AUTO]
    for integ in explicit:
        candidates.append((integ, False))
    for cand, auto in candidates:
        try:
            integ = _load(cand)() if isinstance(cand, str) else cand
        except DidNotEnable:
            continue
        except Exception as e:
            if not auto:
                logger.debug("integration %s failed to load: %s", cand, e)
            continue
        ident = integ.identifier
        if ident in disabled:
            continue
        # an explicitly passed instance replaces the default one with the same identifier
        chosen[ident] = integ
    for ident, integ in list(chosen.items()):
        if ident in Integration._installed:
            continue
        try:
            integ.setup_once()
            Integration._installed.add(ident)
        except DidNotEnable as e:
            logger.debug("integration %s not enabled: %s", ident, e)
            del chosen[ident]
        except Exception as e:
            logger.debug("integration %s setup failed: %s", ident, e)
            del chosen[ident]
    return chosen
