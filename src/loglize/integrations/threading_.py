from __future__ import annotations

import contextvars
import threading

from . import Integration


class ThreadingIntegration(Integration):
    """Reports exceptions that kill a thread, and carries the scope (trace, tags) into threads it starts."""

    identifier = "threading"

    def __init__(self, propagate_scope: bool = True) -> None:
        self.propagate_scope = propagate_scope

    def setup_once(self) -> None:
        previous = threading.excepthook

        def hook(args):
            from ..client import get_client

            client = get_client()
            if client is not None and args.exc_value is not None and not isinstance(args.exc_value, SystemExit):
                try:
                    client.capture_exception(args.exc_value, {"mechanism": {"type": "threading", "handled": False}})
                except Exception:
                    pass
            previous(args)

        threading.excepthook = hook

        if not self.propagate_scope:
            return
        original_start = threading.Thread.start

        def start(self_thread, *a, **kw):
            ctx = contextvars.copy_context()
            run = self_thread.run

            def run_in_context():
                def body():
                    from ..scope import isolation_scope

                    with isolation_scope():
                        run()

                ctx.run(body)

            self_thread.run = run_in_context  # type: ignore[method-assign]
            return original_start(self_thread, *a, **kw)

        threading.Thread.start = start  # type: ignore[method-assign]
