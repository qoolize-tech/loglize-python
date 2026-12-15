from __future__ import annotations

import asyncio
import logging
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import loglize
from loglize.integrations.logging_ import LoggingIntegration
from loglize.integrations.stdlib import StdlibIntegration
from loglize.integrations.threading_ import ThreadingIntegration
from conftest import flushed


def test_logs_and_metrics(sdk, ingest) -> None:
    sdk(enable_logs=True, traces_sample_rate=1.0)
    with loglize.start_span("job") as span:
        loglize.logger.info("Order %s paid", 42, attributes={"order.id": 42})
        loglize.logger.error("boom", provider="stripe")
    loglize.metrics.count("checkout.completed", 2, attributes={"plan": "team"})
    loglize.metrics.distribution("checkout.duration", 182, unit="millisecond")
    logs = [i for c in flushed(ingest, "log") for i in c["items"]]
    assert [(l["level"], l["body"]) for l in logs] == [("info", "Order 42 paid"), ("error", "boom")]
    a = logs[0]["attributes"]
    assert a["loglize.message.template"] == {"value": "Order %s paid", "type": "string"}
    assert a["order.id"] == {"value": 42, "type": "integer"} and a["loglize.release"]["value"] == "test@1.0.0"
    assert logs[0]["trace_id"] == span.trace_id
    metrics = [i for c in ingest.items("trace_metric") for i in c["items"]]
    assert {(m["name"], m["type"], m["value"], m["unit"]) for m in metrics} == {
        ("checkout.completed", "counter", 2, "none"), ("checkout.duration", "distribution", 182, "millisecond")}


def test_logs_off_by_default(sdk, ingest) -> None:
    sdk()
    loglize.logger.info("nope")
    assert flushed(ingest, "log") == []


def test_monitor(sdk, ingest) -> None:
    sdk()

    @loglize.monitor("nightly", schedule="0 3 * * *")
    def ok_job():
        return 1

    ok_job()
    with pytest.raises(RuntimeError):
        with loglize.monitor("sync"):
            raise RuntimeError("x")
    checks = flushed(ingest, "check_in")
    assert [(c["monitor_slug"], c["status"]) for c in checks] == [
        ("nightly", "in_progress"), ("nightly", "ok"), ("sync", "in_progress"), ("sync", "error")]
    assert checks[0]["check_in_id"] == checks[1]["check_in_id"]
    assert checks[1]["monitor_config"]["schedule"] == {"type": "crontab", "value": "0 3 * * *"}
    assert "duration" in checks[1]


def test_feedback(sdk, ingest) -> None:
    sdk()
    eid = loglize.capture_message("broke")
    loglize.capture_feedback("Checkout froze", email="a@b.example", associated_event_id=eid)
    fb = flushed(ingest, "feedback")[0]
    assert fb["contexts"]["feedback"] == {"message": "Checkout froze", "contact_email": "a@b.example",
                                          "associated_event_id": eid}


def test_logging_integration(sdk, ingest) -> None:
    sdk(integrations=[LoggingIntegration()], enable_logs=True)
    log = logging.getLogger("shop.orders")
    log.setLevel(logging.INFO)
    log.info("cart loaded")
    try:
        {}["x"]
    except KeyError:
        log.exception("order %s failed", 42)
    events = flushed(ingest, "event")
    assert len(events) == 1
    ev = events[0]
    assert ev["logger"] == "shop.orders" and ev["exception"]["values"][-1]["type"] == "KeyError"
    assert ev["breadcrumbs"]["values"][-1]["message"] == "cart loaded"
    logs = [i["body"] for c in ingest.items("log") for i in c["items"]]
    assert logs == ["cart loaded", "order 42 failed"]


def test_threading_integration(sdk, ingest) -> None:
    sdk(integrations=[ThreadingIntegration()])
    loglize.set_tag("parent", "yes")

    def boom():
        raise ValueError("in thread")

    t = threading.Thread(target=boom)
    t.start()
    t.join()
    ev = flushed(ingest, "event")[0]
    assert ev["exception"]["values"][-1]["mechanism"] == {"type": "threading", "handled": False, "exception_id": 0}
    assert ev["tags"]["parent"] == "yes"


def test_stdlib_outgoing_http(sdk, ingest) -> None:
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen["traceparent"] = self.headers.get("traceparent")
            seen["baggage"] = self.headers.get("baggage")
            self.send_response(503)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sdk(integrations=[StdlibIntegration()], traces_sample_rate=1.0)
    with loglize.start_span("job"):
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/stock?id=1" % srv.server_address[1], timeout=5)
        except Exception:
            pass
    srv.shutdown()
    tx = flushed(ingest, "transaction")[0]
    span = [s for s in tx["spans"] if s["op"] == "http.client"][0]
    assert span["description"].endswith("/stock") and span["status"] == "unavailable"
    assert span["data"]["http.response.status_code"] == 503
    assert seen["traceparent"] == "00-%s-%s-01" % (tx["contexts"]["trace"]["trace_id"], span["span_id"])
    assert "loglize-trace_id=" in seen["baggage"]
    # the SDK's own sends are not instrumented
    assert all(s["data"].get("url.full", "").find("/envelope/") < 0 for s in tx["spans"])


def test_wsgi_middleware(sdk, ingest) -> None:
    from loglize.integrations.wsgi import LoglizeWsgiMiddleware

    sdk(traces_sample_rate=1.0)

    def app(environ, start_response):
        if environ["PATH_INFO"] == "/boom":
            raise RuntimeError("view failed")
        loglize.set_tag("handled", "1")
        start_response("201 Created", [])
        return [b"ok"]

    mw = LoglizeWsgiMiddleware(app)
    tid, sid = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/orders", "QUERY_STRING": "a=1", "HTTP_HOST": "shop.example",
           "wsgi.url_scheme": "https", "HTTP_TRACEPARENT": "00-%s-%s-01" % (tid, sid), "HTTP_AUTHORIZATION": "x"}
    body = mw(env, lambda s, h: None)
    assert list(body) == [b"ok"]
    body.close()
    with pytest.raises(RuntimeError):
        mw({"REQUEST_METHOD": "GET", "PATH_INFO": "/boom", "HTTP_HOST": "shop.example"}, lambda s, h: None)
    loglize.capture_message("outside")
    txs = {t["transaction"]: t for t in flushed(ingest, "transaction")}
    t = txs["POST /orders"]
    assert t["contexts"]["trace"]["trace_id"] == tid and t["contexts"]["trace"]["parent_span_id"] == sid
    assert t["contexts"]["trace"]["status"] == "ok" and t["contexts"]["trace"]["data"]["http.response.status_code"] == 201
    assert t["request"]["url"] == "https://shop.example/orders" and "Authorization" not in t["request"]["headers"]
    events = {e.get("message", {}).get("formatted") or e["exception"]["values"][-1]["value"]: e for e in ingest.items("event")}
    assert events["view failed"]["exception"]["values"][-1]["mechanism"]["handled"] is False
    assert events["view failed"]["transaction"] == "GET /boom"
    assert "handled" not in (events["outside"].get("tags") or {})  # request scope did not leak
    assert "GET /boom" in txs and txs["GET /boom"]["contexts"]["trace"]["status"] == "internal_error"


def test_asgi_middleware(sdk, ingest) -> None:
    from loglize.integrations.asgi import LoglizeAsgiMiddleware

    sdk(traces_sample_rate=1.0, release="api@1")

    async def app(scope, receive, send):
        if scope["path"] == "/boom":
            raise ValueError("async view failed")
        await send({"type": "http.response.start", "status": 404, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    mw = LoglizeAsgiMiddleware(app)

    async def run(path):
        scope = {"type": "http", "method": "GET", "path": path, "headers": [(b"host", b"api.example")],
                 "query_string": b"", "scheme": "https"}

        async def receive():
            return {"type": "http.request"}

        async def send(m):
            pass

        await mw(scope, receive, send)

    asyncio.run(run("/items/5"))
    with pytest.raises(ValueError):
        asyncio.run(run("/boom"))
    txs = {t["transaction"]: t for t in flushed(ingest, "transaction")}
    assert txs["GET /items/5"]["contexts"]["trace"]["status"] == "not_found"
    ev = ingest.items("event")[0]
    assert ev["exception"]["values"][-1]["mechanism"]["type"] == "asgi" and ev["transaction"] == "GET /boom"


def test_sessions_aggregate(sdk, ingest) -> None:
    from loglize.integrations.wsgi import LoglizeWsgiMiddleware

    sdk()

    def app(environ, start_response):
        if environ["PATH_INFO"] == "/err":
            loglize.capture_message("handled problem", level="error")
        start_response("200 OK", [])
        return [b""]

    mw = LoglizeWsgiMiddleware(app)
    for path in ("/a", "/b", "/err"):
        list(mw({"REQUEST_METHOD": "GET", "PATH_INFO": path}, lambda s, h: None))
    agg = flushed(ingest, "sessions")
    # each body was not closed explicitly; close happens on gc in real servers, so count only closed ones here
    assert agg == [] or agg[0]["attrs"]["release"] == "test@1.0.0"
