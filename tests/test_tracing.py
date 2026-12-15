from __future__ import annotations

import loglize
from loglize.tracing import continue_trace, dsc_to_baggage, parse_baggage, parse_traceparent
from conftest import flushed


def test_transaction_with_children(sdk, ingest) -> None:
    sdk(traces_sample_rate=1.0)
    with loglize.start_span("POST /checkout", op="http.server") as root:
        with loglize.start_span("charge", op="payment") as child:
            child.set_attribute("amount", 12)
        try:
            with loglize.start_span("SELECT 1", op="db.query"):
                raise RuntimeError("db down")
        except RuntimeError:
            pass
        loglize.capture_message("inside tx")
    txs = flushed(ingest, "transaction")
    assert len(txs) == 1
    tx = txs[0]
    assert tx["transaction"] == "POST /checkout" and tx["contexts"]["trace"]["op"] == "http.server"
    assert tx["contexts"]["trace"]["status"] == "ok"
    assert tx["contexts"]["trace"]["data"]["loglize.sample_rate"] == 1.0
    spans = {s["description"]: s for s in tx["spans"]}
    assert spans["charge"]["parent_span_id"] == root.span_id and spans["charge"]["data"]["amount"] == 12
    assert spans["SELECT 1"]["status"] == "internal_error"
    ev = ingest.items("event")[0]
    assert ev["contexts"]["trace"]["trace_id"] == root.trace_id and ev["transaction"] == "POST /checkout"
    head = [h for h, items in ingest.envelopes if items[0][0]["type"] == "transaction"][0]
    assert head["trace"]["trace_id"] == root.trace_id and head["trace"]["public_key"] == "testkey123"
    assert head["trace"]["sampled"] == "true"


def test_unsampled_sends_nothing_but_propagates(sdk, ingest) -> None:
    sdk(traces_sample_rate=0.0)
    with loglize.start_span("job") as span:
        tp = loglize.get_traceparent()
        bg = loglize.get_baggage()
    assert tp == "00-%s-%s-00" % (span.trace_id, span.span_id)
    assert "loglize-sampled=false" in bg
    assert flushed(ingest, "transaction") == []


def test_tracing_disabled_without_rate(sdk, ingest) -> None:
    sdk()
    with loglize.start_span("job"):
        pass
    assert flushed(ingest, "transaction") == []


def test_traces_sampler(sdk, ingest) -> None:
    sdk(traces_sampler=lambda ctx: 1.0 if ctx["name"] == "keep" else 0.0)
    for n in ("keep", "drop"):
        with loglize.start_span(n):
            pass
    assert [t["transaction"] for t in flushed(ingest, "transaction")] == ["keep"]


def test_propagation_rule() -> None:
    tid, sid = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    assert parse_traceparent("00-%s-%s-01" % (tid, sid)) == (tid, sid, True)
    assert parse_traceparent("garbage") is None
    assert continue_trace({"traceparent": "00-%s-%s-01" % (tid, sid)})["sampled"] is True
    # flag 00 alone: this service decides
    assert continue_trace({"traceparent": "00-%s-%s-00" % (tid, sid)})["sampled"] is None
    # flag 00 + loglize-sampled=false: not sampled
    p = continue_trace({"traceparent": "00-%s-%s-00" % (tid, sid), "baggage": "loglize-sampled=false,other=1"})
    assert p["sampled"] is False and p["trace_id"] == tid and p["parent_span_id"] == sid
    assert parse_baggage(dsc_to_baggage({"release": "web@1 x", "sampled": True})) == {"release": "web@1 x", "sampled": "true"}


def test_continue_trace_into_transaction(sdk, ingest) -> None:
    sdk(traces_sample_rate=0.0)
    tid, sid = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    with loglize.continue_trace({"traceparent": "00-%s-%s-01" % (tid, sid), "baggage": "loglize-release=up@2"}):
        with loglize.start_span("child-service") as span:
            pass
    assert span.trace_id == tid and span.parent_span_id == sid and span.sampled is True
    tx = flushed(ingest, "transaction")[0]
    assert tx["contexts"]["trace"]["parent_span_id"] == sid


def test_trace_decorator(sdk, ingest) -> None:
    sdk(traces_sample_rate=1.0)

    @loglize.trace(op="task")
    def work():
        return 7

    assert work() == 7
    tx = flushed(ingest, "transaction")[0]
    assert tx["transaction"].endswith("work") and tx["contexts"]["trace"]["op"] == "task"
