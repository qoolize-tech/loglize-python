from __future__ import annotations

from .. import scope as _scope
from . import Integration


class ModulesIntegration(Integration):
    """Adds installed distributions to events, so an issue shows which package versions were running."""

    identifier = "modules"

    def setup_once(self) -> None:
        cache: dict[str, str] = {}

        def processor(event, hint):
            if event.get("type") == "transaction":
                return event
            if not cache:
                try:
                    from importlib import metadata

                    for dist in metadata.distributions():
                        name = dist.metadata.get("Name")
                        if name:
                            cache[name.lower()] = dist.version
                except Exception:
                    cache["?"] = "?"
            event["modules"] = {k: v for k, v in cache.items() if k != "?"}
            return event

        _scope.get_global_scope().add_event_processor(processor)
