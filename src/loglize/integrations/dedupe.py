from __future__ import annotations

import weakref

from .. import scope as _scope
from . import Integration


class DedupeIntegration(Integration):
    """Drops a second report of the same exception object (e.g. logged and then re-raised)."""

    identifier = "dedupe"

    def setup_once(self) -> None:
        seen: "weakref.WeakSet[BaseException]" = weakref.WeakSet()

        def processor(event, hint):
            exc = hint.get("original_exception")
            if exc is None:
                return event
            try:
                if exc in seen:
                    return None
                seen.add(exc)
            except TypeError:
                pass
            return event

        _scope.get_global_scope().add_event_processor(processor)
