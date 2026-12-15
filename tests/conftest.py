from __future__ import annotations

import gzip
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

import loglize
from loglize import scope as _scope
from loglize.envelope import parse


class FakeIngest:
    """Records every envelope; `status` and `headers` set the next answers."""

    def __init__(self) -> None:
        self.envelopes: list[tuple[dict, list[tuple[dict, bytes]]]] = []
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.headers: dict[str, str] = {}
        self.lock = threading.Lock()
        ingest = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                with ingest.lock:
                    ingest.requests.append({"path": self.path, "headers": dict(self.headers)})
                    ingest.envelopes.append(parse(body))
                    status, extra = ingest.status, dict(ingest.headers)
                self.send_response(status)
                for k, v in extra.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"id":"x"}')

            def log_message(self, *a: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def dsn(self) -> str:
        return "http://testkey123@127.0.0.1:%d/42" % self.port

    def items(self, type_: str | None = None) -> list[dict[str, Any]]:
        out = []
        with self.lock:
            for _, items in self.envelopes:
                for head, body in items:
                    if type_ is None or head["type"] == type_:
                        try:
                            out.append(json.loads(body))
                        except ValueError:
                            out.append({"_raw": body, "_head": head})
        return out


@pytest.fixture(scope="session")
def ingest() -> FakeIngest:
    return FakeIngest()


@pytest.fixture
def sdk(ingest: FakeIngest):
    """A fresh SDK pointed at the fake ingest; returns a function to flush and read items."""
    ingest.envelopes.clear()
    ingest.requests.clear()
    ingest.status = 200
    ingest.headers = {}
    _scope._reset_for_tests()

    def start(**options: Any):
        options.setdefault("dsn", ingest.dsn)
        options.setdefault("release", "test@1.0.0")
        options.setdefault("environment", "test")
        options.setdefault("default_integrations", False)
        return loglize.init(**options)

    yield start
    loglize.close(2)
    _scope._reset_for_tests()


def flushed(ingest: FakeIngest, type_: str | None = None) -> list[dict[str, Any]]:
    loglize.flush(5)
    return ingest.items(type_)
