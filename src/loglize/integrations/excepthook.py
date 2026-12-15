from __future__ import annotations

import sys

from . import Integration


class ExcepthookIntegration(Integration):
    """Reports exceptions that end the program (sys.excepthook)."""

    identifier = "excepthook"

    def setup_once(self) -> None:
        previous = sys.excepthook

        def hook(exc_type, exc, tb):
            from ..client import get_client

            client = get_client()
            if client is not None and exc is not None and not isinstance(exc, (KeyboardInterrupt, SystemExit)):
                try:
                    client.capture_exception(exc, {"mechanism": {"type": "excepthook", "handled": False}, "fatal": True})
                    client.flush()
                except Exception:
                    pass
            previous(exc_type, exc, tb)

        sys.excepthook = hook
