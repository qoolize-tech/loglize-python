from __future__ import annotations

import pytest

import loglize
from loglize.dsn import Dsn, InvalidDsn
from conftest import flushed


def test_dsn() -> None:
    d = Dsn.parse("https://abc@ingest.example.com/42")
    assert d.public_key == "abc" and d.project_id == "42"
    assert d.envelope_url == "https://ingest.example.com/api/42/envelope/"
    assert d.auth_header("loglize.python/0.1.0") == "Loglize key=abc, version=1, client=loglize.python/0.1.0"
    assert Dsn.parse("http://k@h:8080/sub/7").envelope_url == "http://h:8080/sub/api/7/envelope/"
    for bad in ("ftp://k@h/1", "https://h/1", "https://k@h/"):
        with pytest.raises(InvalidDsn):
            Dsn.parse(bad)


def test_no_dsn_is_a_noop(monkeypatch) -> None:
    monkeypatch.delenv("LOGLIZE_DSN", raising=False)
    loglize.init(default_integrations=False)
    assert loglize.capture_message("x") is None
    assert not loglize.is_initialized()
    loglize.close()


def test_exception_with_cause_chain(sdk, ingest) -> None:
    sdk()

    def inner():
        raise KeyError("missing")

    def outer():
        try:
            inner()
        except KeyError as e:
            raise ValueError("order 42 invalid") from e

    try:
        outer()
    except ValueError as e:
        event_id = loglize.capture_exception(e)
    events = flushed(ingest, "event")
    assert len(events) == 1
    ev = events[0]
    assert ev["event_id"] == event_id and ev["level"] == "error" and ev["platform"] == "python"
    assert ev["release"] == "test@1.0.0" and ev["environment"] == "test"
    values = ev["exception"]["values"]
    assert [v["type"] for v in values] == ["KeyError", "ValueError"]  # raised one last
    assert values[1]["mechanism"]["handled"] is True
    assert values[0]["mechanism"]["source"] == "__cause__" and values[0]["mechanism"]["parent_id"] == 0
    frames = values[1]["stacktrace"]["frames"]
    assert frames[-1]["function"].endswith("outer") and frames[-1]["in_app"] is True
    assert "raise ValueError" in frames[-1]["context_line"]
    assert ev["sdk"]["name"] == "loglize.python"
    head = ingest.requests[0]["headers"]
    assert head["X-Loglize-Auth"].startswith("Loglize key=testkey123, version=1, client=loglize.python/")


def test_message_scopes_and_breadcrumbs(sdk, ingest) -> None:
    sdk()
    loglize.set_user({"id": "u_1"})
    loglize.set_tag("tenant", "acme")
    loglize.add_breadcrumb(category="db", message="select 1")
    with loglize.new_scope() as scope:
        scope.set_tag("tenant", "inner")
        scope.set_level("warning")
        loglize.capture_message("inside")
    loglize.capture_message("outside", level="info")
    events = {e["message"]["formatted"]: e for e in flushed(ingest, "event")}
    assert events["inside"]["tags"]["tenant"] == "inner" and events["inside"]["level"] == "warning"
    assert events["outside"]["tags"]["tenant"] == "acme" and events["outside"]["level"] == "info"
    assert events["outside"]["user"] == {"id": "u_1"}
    assert events["outside"]["breadcrumbs"]["values"][0]["message"] == "select 1"


def test_isolation_scope_does_not_leak(sdk, ingest) -> None:
    sdk()
    with loglize.isolation_scope():
        loglize.set_tag("request", "a")
    loglize.capture_message("after")
    ev = flushed(ingest, "event")[0]
    assert "request" not in (ev.get("tags") or {})


def test_before_send_and_sample_rate(sdk, ingest) -> None:
    def before(event, hint):
        if "drop" in event["message"]["formatted"]:
            return None
        event["tags"] = {"seen": "yes"}
        return event

    sdk(before_send=before)
    loglize.capture_message("drop me")
    loglize.capture_message("keep me")
    events = flushed(ingest, "event")
    assert [e["message"]["formatted"] for e in events] == ["keep me"]
    assert events[0]["tags"]["seen"] == "yes"
    loglize.close()
    sdk(sample_rate=0.0, send_client_reports=True)
    loglize.capture_message("sampled out")
    items = flushed(ingest)
    assert not [i for i in items if i.get("message", {}).get("formatted") == "sampled out"]
    reasons = [d["reason"] for i in items if "discarded_events" in i for d in i["discarded_events"]]
    assert "sample_rate" in reasons


def test_pii_is_not_sent_by_default(sdk, ingest) -> None:
    sdk()
    loglize.capture_event({"message": {"formatted": "x"}, "request": {
        "url": "https://a/b", "headers": {"Authorization": "Bearer s", "Cookie": "c=1", "Accept": "*/*"},
        "cookies": {"c": "1"}}, "user": {"id": "1", "ip_address": "{{auto}}"}})
    ev = flushed(ingest, "event")[0]
    assert ev["request"]["headers"] == {"Accept": "*/*"} and "cookies" not in ev["request"]
    assert "ip_address" not in ev["user"]


def test_ignore_errors(sdk, ingest) -> None:
    sdk(ignore_errors=[KeyError, "ZeroDivisionError"])
    for exc in (KeyError("x"), ZeroDivisionError("y"), RuntimeError("z")):
        loglize.capture_exception(exc)
    assert [e["exception"]["values"][-1]["type"] for e in flushed(ingest, "event")] == ["RuntimeError"]


def test_attachments(sdk, ingest, tmp_path) -> None:
    sdk()
    p = tmp_path / "log.txt"
    p.write_text("hello")
    loglize.add_attachment(path=str(p), content_type="text/plain")
    loglize.capture_message("with file")
    loglize.flush(5)
    _, items = ingest.envelopes[0]
    att = [(h, b) for h, b in items if h["type"] == "attachment"]
    assert att and att[0][0]["filename"] == "log.txt" and att[0][1] == b"hello"


def test_rate_limit_stops_category(sdk, ingest) -> None:
    sdk()
    ingest.status = 429
    ingest.headers = {"X-Loglize-Rate-Limits": "60:error:project:quota"}
    loglize.capture_message("first")
    loglize.flush(5)
    ingest.status = 200
    ingest.headers = {}
    loglize.capture_message("second")
    loglize.flush(5)
    sent = [e["message"]["formatted"] for e in ingest.items("event")]
    assert sent == ["first"]  # not sent while limited
    reasons = [d["reason"] for i in ingest.items("client_report") for d in i["discarded_events"]]
    assert "ratelimit_backoff" in reasons


def test_gzip_for_large_payloads(sdk, ingest) -> None:
    sdk()
    loglize.capture_message("x" * 5000)
    loglize.flush(5)
    assert ingest.requests[0]["headers"].get("Content-Encoding") == "gzip"
    assert flushed(ingest, "event")[0]["message"]["formatted"] == "x" * 5000


def test_local_variables(sdk, ingest) -> None:
    sdk(include_local_variables=True)
    try:
        order_id = 42  # noqa: F841
        1 / 0
    except ZeroDivisionError as e:
        loglize.capture_exception(e)
    frame = flushed(ingest, "event")[0]["exception"]["values"][-1]["stacktrace"]["frames"][-1]
    assert frame["vars"]["order_id"] == "42"
