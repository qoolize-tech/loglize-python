"""Tracing: spans, transactions (root spans), sampling and W3C propagation (PROTOCOL.md sections 6 and 9)."""

from __future__ import annotations

import random
import re
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator, Mapping
from urllib.parse import quote, unquote

from . import scope as _scope
from .utils import now, span_id as new_span_id, trace_id as new_trace_id

if TYPE_CHECKING:
    from .client import Client

TRACEPARENT_RE = re.compile(r"^\s*([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})\s*$")
MAX_SPANS = 1000

_HTTP_STATUS = {
    400: "invalid_argument", 401: "unauthenticated", 403: "permission_denied", 404: "not_found",
    409: "already_exists", 429: "resource_exhausted", 499: "cancelled", 501: "unimplemented",
    503: "unavailable", 504: "deadline_exceeded",
}


def status_from_http(code: int) -> str:
    if code < 400:
        return "ok"
    if code in _HTTP_STATUS:
        return _HTTP_STATUS[code]
    return "invalid_argument" if code < 500 else "internal_error"


class Span:
    """One timed operation. The root span of a trace in this process is sent as a transaction."""

    def __init__(
        self,
        name: str = "",
        op: str | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        sampled: bool | None = None,
        root: "Span | None" = None,
        source: str = "custom",
        attributes: Mapping[str, Any] | None = None,
        start_timestamp: float | None = None,
    ) -> None:
        self.name = name
        self.op = op
        self.trace_id = trace_id or new_trace_id()
        self.span_id = new_span_id()
        self.parent_span_id = parent_span_id
        self.sampled = sampled
        self.source = source
        self.status: str | None = None
        self.data: dict[str, Any] = dict(attributes or {})
        self.tags: dict[str, str] = {}
        self.start_timestamp = start_timestamp if start_timestamp is not None else now()
        self.timestamp: float | None = None
        self.root: Span = root or self
        self.measurements: dict[str, dict[str, Any]] = {}
        self.dsc: dict[str, Any] | None = None  # dynamic sampling context, on the root only
        self.sample_rate: float | None = None
        self._children: list[Span] = []
        self._client: "Client | None" = None
        self._token: Any = None
        self._prev_span: Span | None = None

    # data ------------------------------------------------------------------
    @property
    def is_root(self) -> bool:
        return self.root is self

    @property
    def description(self) -> str:
        return self.name

    def set_attribute(self, key: str, value: Any) -> "Span":
        self.data[key] = value
        return self

    set_data = set_attribute

    def set_attributes(self, values: Mapping[str, Any]) -> "Span":
        self.data.update(values)
        return self

    def set_tag(self, key: str, value: Any) -> "Span":
        self.tags[key] = str(value)
        return self

    def set_status(self, status: str) -> "Span":
        self.status = status
        return self

    def set_http_status(self, code: int) -> "Span":
        self.data["http.response.status_code"] = code
        self.status = status_from_http(code)
        return self

    def set_measurement(self, name: str, value: float, unit: str = "") -> "Span":
        self.root.measurements[name] = {"value": value, "unit": unit}
        return self

    def set_name(self, name: str, source: str = "custom") -> "Span":
        self.name = name
        self.source = source
        return self

    # children ----------------------------------------------------------------
    def start_child(self, name: str = "", op: str | None = None, **attrs: Any) -> "Span":
        child = Span(name=name, op=op, trace_id=self.trace_id, parent_span_id=self.span_id,
                     sampled=self.sampled, root=self.root, attributes=attrs or None)
        child._client = self._client
        return child

    # propagation -------------------------------------------------------------
    def to_traceparent(self) -> str:
        flag = "01" if self.sampled else "00"
        return "00-%s-%s-%s" % (self.trace_id, self.span_id, flag)

    def to_baggage(self) -> str:
        return dsc_to_baggage(self.root.dsc or {})

    # lifecycle ---------------------------------------------------------------
    def finish(self, end_timestamp: float | None = None) -> None:
        if self.timestamp is not None:
            return
        self.timestamp = end_timestamp if end_timestamp is not None else now()
        if not self.sampled:
            return
        if self.is_root:
            if self._client is not None:
                self._client.capture_transaction(self)
        else:
            root = self.root
            if root.timestamp is None and len(root._children) < MAX_SPANS:
                root._children.append(self)

    end = finish

    def __enter__(self) -> "Span":
        cur = _scope.get_current_scope()
        self._prev_span = cur.span
        cur.span = self
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc is not None and self.status is None:
            self.status = "internal_error"
        elif self.status is None:
            self.status = "ok"
        _scope.get_current_scope().span = self._prev_span
        self.finish()

    # wire --------------------------------------------------------------------
    def trace_context(self) -> dict[str, Any]:
        ctx: dict[str, Any] = {"trace_id": self.trace_id, "span_id": self.span_id}
        if self.parent_span_id:
            ctx["parent_span_id"] = self.parent_span_id
        if self.op:
            ctx["op"] = self.op
        if self.status:
            ctx["status"] = self.status
        if self.data:
            ctx["data"] = dict(self.data)
        return ctx

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "description": self.name,
            "start_timestamp": self.start_timestamp,
            "timestamp": self.timestamp,
        }
        if self.parent_span_id:
            out["parent_span_id"] = self.parent_span_id
        if self.op:
            out["op"] = self.op
        if self.status:
            out["status"] = self.status
        if self.data:
            out["data"] = dict(self.data)
        if self.tags:
            out["tags"] = dict(self.tags)
        return out

    def __repr__(self) -> str:
        return "<Span %s op=%s trace=%s sampled=%s>" % (self.name, self.op, self.trace_id, self.sampled)


# propagation helpers ---------------------------------------------------------

def parse_traceparent(value: str | None) -> tuple[str, str, bool] | None:
    if not value:
        return None
    m = TRACEPARENT_RE.match(value.lower())
    if not m or m.group(1) == "ff" or m.group(2) == "0" * 32 or m.group(3) == "0" * 16:
        return None
    return m.group(2), m.group(3), bool(int(m.group(4), 16) & 1)


def parse_baggage(value: str | None) -> dict[str, str]:
    dsc: dict[str, str] = {}
    for part in (value or "").split(","):
        key, sep, val = part.strip().partition("=")
        if not sep:
            continue
        key = key.strip()
        if key.startswith("loglize-"):
            dsc[key[len("loglize-"):]] = unquote(val.split(";")[0].strip())
    return dsc


def dsc_to_baggage(dsc: Mapping[str, Any]) -> str:
    parts = []
    for k, v in dsc.items():
        if v is None:
            continue
        if isinstance(v, bool):
            v = "true" if v else "false"
        parts.append("loglize-%s=%s" % (k, quote(str(v), safe="")))
    return ",".join(parts)


def continue_trace(headers: Mapping[str, str] | None) -> dict[str, Any]:
    """Reads traceparent/baggage from incoming headers into a propagation context.

    Rule shared by every Loglize SDK: flag 01 means sampled; flag 00 means "not sampled" only when baggage carries
    loglize-sampled=false, otherwise this service decides for itself.
    """
    h = {k.lower(): v for k, v in (headers or {}).items()}
    parsed = parse_traceparent(h.get("traceparent"))
    dsc = parse_baggage(h.get("baggage"))
    if not parsed:
        return {"trace_id": new_trace_id(), "span_id": new_span_id(), "parent_span_id": None,
                "sampled": None, "dsc": None}
    tid, parent, flag = parsed
    sampled: bool | None = True if flag else (False if dsc.get("sampled") == "false" else None)
    return {"trace_id": tid, "span_id": new_span_id(), "parent_span_id": parent, "sampled": sampled,
            "dsc": dsc or None}


def sample(client: "Client", name: str, op: str | None, parent_sampled: bool | None,
           attributes: Mapping[str, Any]) -> tuple[bool, float | None]:
    opts = client.options
    if opts.get("traces_sampler"):
        try:
            rate = opts["traces_sampler"]({"name": name, "op": op, "parent_sampled": parent_sampled,
                                           "attributes": dict(attributes)})
        except Exception:
            rate = 0.0
        if isinstance(rate, bool):
            rate = 1.0 if rate else 0.0
    elif parent_sampled is not None:
        return parent_sampled, None
    else:
        rate = opts.get("traces_sample_rate")
    if rate is None:
        return False, None
    rate = float(rate)
    return random.random() < rate, rate


@contextmanager
def start_span(name: str = "", op: str | None = None, *, attributes: Mapping[str, Any] | None = None,
               force_transaction: bool = False, source: str = "custom") -> Iterator[Span]:
    """Starts a span as a child of the active one, or a new transaction when none is active."""
    span = create_span(name, op, attributes=attributes, force_transaction=force_transaction, source=source)
    with span:
        yield span


def create_span(name: str = "", op: str | None = None, *, attributes: Mapping[str, Any] | None = None,
                force_transaction: bool = False, source: str = "custom",
                propagation: dict[str, Any] | None = None) -> Span:
    from .client import get_client

    client = get_client()
    parent = _scope.active_span()
    if parent is not None and not force_transaction:
        span = parent.start_child(name, op)
        if attributes:
            span.set_attributes(attributes)
        return span

    prop = propagation or _scope.get_current_scope().propagation or _scope.get_isolation_scope().propagation
    if prop is None and parent is not None:
        prop = {"trace_id": parent.trace_id, "parent_span_id": parent.span_id, "sampled": parent.sampled,
                "dsc": parent.root.dsc}
    attrs = dict(attributes or {})
    parent_sampled = prop.get("sampled") if prop else None
    if client is None or not client.tracing_enabled:
        sampled, rate = False, None
    else:
        sampled, rate = sample(client, name, op, parent_sampled, attrs)
    span = Span(name=name, op=op, trace_id=prop.get("trace_id") if prop else None,
                parent_span_id=prop.get("parent_span_id") if prop else None, sampled=sampled,
                source=source, attributes=attrs)
    span._client = client
    span.sample_rate = rate
    if rate is not None:
        span.data["loglize.sample_rate"] = rate
    if prop and prop.get("dsc"):
        span.dsc = dict(prop["dsc"])  # frozen: the head of the trace already decided
    elif client is not None:
        span.dsc = client.dsc(span.trace_id, sampled=sampled, sample_rate=rate, transaction=name)
    return span


def get_traceparent() -> str | None:
    span = _scope.active_span()
    if span is not None:
        return span.to_traceparent()
    prop = _scope.get_current_scope().propagation or _scope.get_isolation_scope().propagation
    if prop:
        flag = "01" if prop.get("sampled") else "00"
        return "00-%s-%s-%s" % (prop["trace_id"], prop["span_id"], flag)
    return None


def get_baggage() -> str | None:
    from .client import get_client

    span = _scope.active_span()
    if span is not None:
        return span.to_baggage() or None
    prop = _scope.get_current_scope().propagation or _scope.get_isolation_scope().propagation
    if prop:
        if prop.get("dsc"):
            return dsc_to_baggage(prop["dsc"])
        client = get_client()
        if client is not None:
            return dsc_to_baggage(client.dsc(prop["trace_id"])) or None
    return None


def trace_headers() -> dict[str, str]:
    out = {}
    tp = get_traceparent()
    if tp:
        out["traceparent"] = tp
    bg = get_baggage()
    if bg:
        out["baggage"] = bg
    return out
