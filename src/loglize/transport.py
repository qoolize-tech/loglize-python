"""HTTP transport: a bounded queue drained by one daemon thread (PROTOCOL.md sections 10 and 11).

The application thread only serialises and enqueues; network I/O, gzip and retries happen on the worker.
"""

from __future__ import annotations

import gzip
import queue
import threading
import time
import urllib.error
import urllib.request
from typing import Callable

from ._version import VERSION
from .dsn import Dsn
from .envelope import Envelope
from .utils import logger

_local = threading.local()


def is_sdk_request() -> bool:
    """True while the transport itself is sending, so HTTP instrumentation can skip it."""
    return getattr(_local, "sending", False)


class RateLimits:
    def __init__(self) -> None:
        self._until: dict[str, float] = {}
        self._lock = threading.Lock()

    def is_limited(self, category: str) -> bool:
        t = time.monotonic()
        with self._lock:
            return self._until.get(category, 0) > t or self._until.get("all", 0) > t

    def update(self, status: int, header_limits: str | None, retry_after: str | None) -> None:
        t = time.monotonic()
        with self._lock:
            if header_limits:
                for entry in header_limits.split(","):
                    fields = entry.strip().split(":")
                    if not fields or not fields[0]:
                        continue
                    try:
                        seconds = float(fields[0])
                    except ValueError:
                        continue
                    cats = [c for c in (fields[1].split(";") if len(fields) > 1 else []) if c]
                    for c in cats or ["all"]:
                        self._until[c] = max(self._until.get(c, 0), t + seconds)
            elif status in (429, 503):
                try:
                    seconds = float(retry_after) if retry_after else 60.0
                except ValueError:
                    seconds = 60.0
                self._until["all"] = max(self._until.get("all", 0), t + seconds)


class HttpTransport:
    """Sends envelopes to the ingest. `on_drop(reason, category, quantity)` reports what was lost."""

    def __init__(
        self,
        dsn: Dsn,
        client_name: str,
        queue_size: int = 30,
        timeout: float = 10.0,
        on_drop: Callable[[str, str, int], None] | None = None,
        compress: bool = True,
    ) -> None:
        self.dsn = dsn
        self.client_name = client_name
        self.timeout = timeout
        self.rate_limits = RateLimits()
        self._compress = compress
        self._queue: "queue.Queue[Envelope | None]" = queue.Queue(maxsize=queue_size)
        self._on_drop = on_drop or (lambda *_: None)
        self._pending = 0
        self._cond = threading.Condition()
        self._warned_auth = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False

    def _ensure_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="loglize.transport", daemon=True)
                self._thread.start()

    def send(self, envelope: Envelope) -> None:
        if self._closed:
            return
        kept = []
        for item in envelope.items:
            if self.rate_limits.is_limited(item.category):
                self._on_drop("ratelimit_backoff", item.category, 1)
            else:
                kept.append(item)
        if not kept:
            return
        envelope.items = kept
        self._ensure_worker()
        with self._cond:
            self._pending += 1
        try:
            self._queue.put_nowait(envelope)
        except queue.Full:
            with self._cond:
                self._pending -= 1
                self._cond.notify_all()
            for item in kept:
                self._on_drop("queue_overflow", item.category, 1)

    def _run(self) -> None:
        while True:
            env = self._queue.get()
            if env is None:
                return
            try:
                self._send_now(env)
            except Exception as e:  # never let the worker die
                logger.debug("send failed: %s", e)
            finally:
                with self._cond:
                    self._pending -= 1
                    self._cond.notify_all()

    def _send_now(self, envelope: Envelope) -> None:
        body = envelope.serialize()
        headers = {
            "Content-Type": "application/x-loglize-envelope",
            "X-Loglize-Auth": self.dsn.auth_header("%s/%s" % (self.client_name, VERSION)),
            "User-Agent": "%s/%s" % (self.client_name, VERSION),
        }
        if self._compress and len(body) > 1024:
            body = gzip.compress(body, 6)
            headers["Content-Encoding"] = "gzip"
        req = urllib.request.Request(self.dsn.envelope_url, data=body, headers=headers, method="POST")
        _local.sending = True
        status = 0
        resp_headers = None
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = resp.status
                resp_headers = resp.headers
                resp.read()
        except urllib.error.HTTPError as e:
            status = e.code
            resp_headers = e.headers
        except Exception as e:
            logger.debug("network error: %s", e)
            for item in envelope.items:
                self._on_drop("network_error", item.category, 1)
            return
        finally:
            _local.sending = False

        limits = resp_headers.get("X-Loglize-Rate-Limits") if resp_headers else None
        retry = resp_headers.get("Retry-After") if resp_headers else None
        if limits or status in (429, 503):
            self.rate_limits.update(status, limits, retry)
        if 200 <= status < 300:
            logger.debug("sent envelope (%d items)", len(envelope.items))
            return
        error = resp_headers.get("X-Loglize-Error") if resp_headers else None
        if status == 415 and self._compress:
            self._compress = False
            self._send_now(envelope)
            return
        if status in (401, 403) and not self._warned_auth:
            self._warned_auth = True
            logger.warning("ingest rejected the key (%d): %s. Check LOGLIZE_DSN.", status, error or "")
        reason = "ratelimit_backoff" if status == 429 else "send_error"
        for item in envelope.items:
            self._on_drop(reason, item.category, 1)
        logger.debug("ingest answered %d %s", status, error or "")

    def flush(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(timeout, 0)
        with self._cond:
            while self._pending > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True

    def close(self, timeout: float) -> bool:
        ok = self.flush(timeout)
        self._closed = True
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        return ok
