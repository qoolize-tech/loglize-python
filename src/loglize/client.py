"""The client: turns captured data into envelopes and hands them to the transport."""

from __future__ import annotations

import atexit
import os
import platform
import random
import socket
import sys
import threading
from collections import Counter
from typing import Any, Callable

from . import scope as _scope
from ._version import VERSION
from .dsn import Dsn
from .envelope import Envelope, Item
from .stacktrace import exceptions_from_error, frames_from_stack
from .transport import HttpTransport
from .utils import env, iso_now, logger, normalize, now, set_debug, to_iso, uuid4_hex

SDK_NAME = "loglize.python"
LEVELS = ("fatal", "error", "warning", "info", "debug")

DEFAULT_OPTIONS: dict[str, Any] = {
    "dsn": None,
    "release": None,
    "environment": None,
    "dist": None,
    "server_name": None,
    "sample_rate": 1.0,
    "traces_sample_rate": None,
    "traces_sampler": None,
    "before_send": None,
    "before_send_transaction": None,
    "before_breadcrumb": None,
    "before_send_log": None,
    "max_breadcrumbs": 100,
    "send_default_pii": False,
    "debug": False,
    "attach_stacktrace": False,
    "include_local_variables": True,
    "include_source_context": True,
    "in_app_include": [],
    "in_app_exclude": [],
    "ignore_errors": [],
    "integrations": [],
    "default_integrations": True,
    "auto_enabling_integrations": True,
    "disabled_integrations": [],
    "enable_logs": False,
    "send_client_reports": True,
    "auto_session_tracking": True,
    "shutdown_timeout": 2.0,
    "transport": None,
    "transport_queue_size": 30,
    "trace_propagation_targets": [".*"],
    "max_request_body_size": "medium",
}


class Client:
    def __init__(self, **options: Any) -> None:
        opts = dict(DEFAULT_OPTIONS)
        opts.update({k: v for k, v in options.items()})
        if not opts["dsn"]:
            opts["dsn"] = env("LOGLIZE_DSN")
        if not opts["release"]:
            opts["release"] = env("LOGLIZE_RELEASE") or _detect_release()
        if not opts["environment"]:
            opts["environment"] = env("LOGLIZE_ENVIRONMENT") or "production"
        if opts["traces_sample_rate"] is None and env("LOGLIZE_TRACES_SAMPLE_RATE"):
            opts["traces_sample_rate"] = float(env("LOGLIZE_TRACES_SAMPLE_RATE") or 0)
        if opts["server_name"] is None:
            opts["server_name"] = socket.gethostname()
        if opts["debug"] or env("LOGLIZE_DEBUG") in ("1", "true"):
            set_debug(True)
        self.options = opts
        self.dsn = Dsn.parse(opts["dsn"]) if opts["dsn"] else None
        self._dropped: Counter[tuple[str, str]] = Counter()
        self._dropped_lock = threading.Lock()
        if opts["transport"] is not None:
            self.transport = opts["transport"]
        elif self.dsn is not None:
            self.transport = HttpTransport(self.dsn, SDK_NAME, queue_size=opts["transport_queue_size"],
                                           on_drop=self.record_lost)
        else:
            self.transport = None
            logger.debug("no DSN: the SDK is disabled")
        self._logs: list[dict[str, Any]] = []
        self._metrics: list[dict[str, Any]] = []
        self._buf_lock = threading.Lock()
        self._sessions: Counter[str] = Counter()
        self._session_started: float | None = None
        self._flusher: threading.Thread | None = None
        self._stop = threading.Event()
        self.integrations: dict[str, Any] = {}
        self._closed = False

    # state -------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.transport is not None and not self._closed

    @property
    def tracing_enabled(self) -> bool:
        return self.options.get("traces_sample_rate") is not None or self.options.get("traces_sampler") is not None

    def record_lost(self, reason: str, category: str, quantity: int = 1) -> None:
        if category == "internal":
            return
        with self._dropped_lock:
            self._dropped[(reason, category)] += quantity

    def dsc(self, trace_id: str, sampled: bool | None = None, sample_rate: float | None = None,
            transaction: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"trace_id": trace_id}
        if self.dsn:
            out["public_key"] = self.dsn.public_key
        if self.options.get("release"):
            out["release"] = self.options["release"]
        if self.options.get("environment"):
            out["environment"] = self.options["environment"]
        if sample_rate is not None:
            out["sample_rate"] = str(sample_rate)
        if sampled is not None:
            out["sampled"] = "true" if sampled else "false"
        if transaction:
            out["transaction"] = transaction
        return out

    def _envelope_header(self, event_id: str | None = None, trace: dict[str, Any] | None = None) -> dict[str, Any]:
        h: dict[str, Any] = {"sent_at": iso_now(), "sdk": {"name": SDK_NAME, "version": VERSION}}
        if event_id:
            h["event_id"] = event_id
        if trace:
            h["trace"] = trace
        return h

    # events ------------------------------------------------------------------
    def capture_exception(self, error: BaseException | None = None, hint: dict[str, Any] | None = None,
                          **scope_kwargs: Any) -> str | None:
        if error is None:
            error = sys.exc_info()[1]
        if error is None:
            return None
        hint = dict(hint or {})
        mechanism = hint.pop("mechanism", None) or {"type": "generic", "handled": True}
        event: dict[str, Any] = {
            "level": "fatal" if mechanism.get("handled") is False and hint.get("fatal") else "error",
            "exception": {"values": exceptions_from_error(error, self.options, mechanism)},
        }
        hint["original_exception"] = error
        return self.capture_event(event, hint, **scope_kwargs)

    def capture_message(self, message: str, level: str = "info", **scope_kwargs: Any) -> str | None:
        event: dict[str, Any] = {"message": {"formatted": str(message)}, "level": level if level in LEVELS else "info"}
        if self.options.get("attach_stacktrace"):
            frames = frames_from_stack(self.options, skip=1)
            if frames:
                event["threads"] = {"values": [{"stacktrace": {"frames": frames}, "current": True}]}
        return self.capture_event(event, {"message": message}, **scope_kwargs)

    def _ignored(self, hint: dict[str, Any]) -> bool:
        exc = hint.get("original_exception")
        if exc is None:
            return False
        for rule in self.options.get("ignore_errors") or []:
            if isinstance(rule, type) and isinstance(exc, rule):
                return True
            if isinstance(rule, str) and (type(exc).__name__ == rule or type(exc).__qualname__ == rule):
                return True
        return False

    def prepare_event(self, event: dict[str, Any], hint: dict[str, Any] | None, tags: dict | None = None,
                      extra: dict | None = None, contexts: dict | None = None, user: dict | None = None,
                      level: str | None = None, fingerprint: list | None = None) -> dict[str, Any] | None:
        hint = hint or {}
        is_tx = event.get("type") == "transaction"
        event.setdefault("event_id", uuid4_hex())
        event.setdefault("timestamp", now())
        event.setdefault("platform", "python")
        for key in ("release", "environment", "dist", "server_name"):
            if self.options.get(key) and not event.get(key):
                event[key] = self.options[key]
        if tags:
            event["tags"] = {**(event.get("tags") or {}), **{k: str(v) for k, v in tags.items()}}
        if extra:
            event["extra"] = {**(event.get("extra") or {}), **extra}
        if contexts:
            event.setdefault("contexts", {}).update(contexts)
        if user:
            event["user"] = user
        if level:
            event["level"] = level
        if fingerprint:
            event["fingerprint"] = fingerprint
        # scopes: global < isolation < current, so apply current first (event keeps first value)
        cur = _scope.get_current_scope()
        iso = _scope.get_isolation_scope()
        glob = _scope.get_global_scope()
        for s in (cur, iso, glob):
            s.apply(event)
        if not is_tx and not level:
            scope_level = cur.level or iso.level or glob.level
            if scope_level:
                event["level"] = scope_level
        if not is_tx:
            crumbs = _scope.merged_breadcrumbs(int(self.options["max_breadcrumbs"]))
            if crumbs:
                event["breadcrumbs"] = {"values": crumbs}
        ctx = event.setdefault("contexts", {})
        ctx.setdefault("runtime", {"name": platform.python_implementation(), "version": platform.python_version(),
                                   "build": sys.version})
        ctx.setdefault("os", {"name": platform.system(), "version": platform.release()})
        if not is_tx and "trace" not in ctx:
            span = cur.span
            if span is not None:
                ctx["trace"] = {"trace_id": span.trace_id, "span_id": span.span_id,
                                **({"parent_span_id": span.parent_span_id} if span.parent_span_id else {}),
                                **({"op": span.op} if span.op else {})}
                if span.root.name and not event.get("transaction"):
                    event["transaction"] = span.root.name
            else:
                prop = cur.propagation or iso.propagation
                if prop:
                    ctx["trace"] = {"trace_id": prop["trace_id"], "span_id": prop["span_id"]}
                    if prop.get("parent_span_id"):
                        ctx["trace"]["parent_span_id"] = prop["parent_span_id"]
        event["sdk"] = {"name": SDK_NAME, "version": VERSION, "integrations": sorted(self.integrations),
                        "packages": [{"name": "pypi:loglize", "version": VERSION}]}
        if not self.options.get("send_default_pii"):
            _strip_pii(event)
        for processor in glob.event_processors + iso.event_processors + cur.event_processors:
            try:
                result = processor(event, hint)
            except Exception as e:
                logger.debug("event processor failed: %s", e)
                continue
            if result is None:
                self.record_lost("event_processor", "transaction" if is_tx else "error")
                return None
            event = result
        return event

    def capture_event(self, event: dict[str, Any], hint: dict[str, Any] | None = None,
                      scope: _scope.Scope | None = None, **scope_kwargs: Any) -> str | None:
        if not self.enabled:
            return None
        hint = hint or {}
        if self._ignored(hint):
            return None
        if scope is not None:
            with _scope.new_scope() as s:
                _merge_into(s, scope)
                return self.capture_event(event, hint, **scope_kwargs)
        rate = self.options.get("sample_rate", 1.0)
        if rate < 1.0 and random.random() >= rate:
            self.record_lost("sample_rate", "error")
            return None
        prepared = self.prepare_event(event, hint, **scope_kwargs)
        if prepared is None:
            return None
        before = self.options.get("before_send")
        if before:
            try:
                prepared = before(prepared, hint)
            except Exception as e:
                logger.debug("before_send raised: %s", e)
            if prepared is None:
                self.record_lost("before_send", "error")
                return None
        event_id = prepared["event_id"]
        items = [Item("event", prepared)]
        for att in _scope.merged_attachments():
            data = att.get("bytes")
            if data is None and att.get("path"):
                try:
                    with open(att["path"], "rb") as f:
                        data = f.read()
                except OSError:
                    continue
            if data is None:
                continue
            headers = {"filename": att.get("filename") or os.path.basename(att.get("path") or "attachment")}
            if att.get("content_type"):
                headers["content_type"] = att["content_type"]
            items.append(Item("attachment", data, headers))
        trace = self._trace_header()
        self.transport.send(Envelope(self._envelope_header(event_id, trace), items))
        self._mark_session(prepared)
        return event_id

    def _trace_header(self) -> dict[str, Any] | None:
        span = _scope.active_span()
        if span is not None:
            return span.root.dsc
        prop = _scope.get_current_scope().propagation or _scope.get_isolation_scope().propagation
        if prop:
            return prop.get("dsc") or self.dsc(prop["trace_id"])
        return None

    def capture_transaction(self, root: Any) -> str | None:
        if not self.enabled:
            return None
        tx: dict[str, Any] = {
            "type": "transaction",
            "transaction": root.name or "<unlabeled transaction>",
            "transaction_info": {"source": root.source},
            "start_timestamp": root.start_timestamp,
            "timestamp": root.timestamp,
            "contexts": {"trace": root.trace_context()},
            "spans": [c.to_json() for c in root._children if c.timestamp is not None],
        }
        if root.tags:
            tx["tags"] = dict(root.tags)
        if root.measurements:
            tx["measurements"] = dict(root.measurements)
        prepared = self.prepare_event(tx, {})
        if prepared is None:
            return None
        before = self.options.get("before_send_transaction")
        if before:
            try:
                prepared = before(prepared, {})
            except Exception as e:
                logger.debug("before_send_transaction raised: %s", e)
            if prepared is None:
                self.record_lost("before_send", "transaction")
                self.record_lost("before_send", "span", len(tx["spans"]) + 1)
                return None
        self.transport.send(Envelope(self._envelope_header(prepared["event_id"], root.dsc),
                                     [Item("transaction", prepared)]))
        return prepared["event_id"]

    # logs and metrics --------------------------------------------------------
    def capture_log(self, level: str, body: str, attributes: dict[str, Any] | None = None) -> None:
        if not self.enabled or not self.options.get("enable_logs"):
            return
        attrs = {
            "loglize.sdk.name": SDK_NAME,
            "loglize.sdk.version": VERSION,
        }
        for key, opt in (("loglize.release", "release"), ("loglize.environment", "environment"),
                         ("server.address", "server_name")):
            if self.options.get(opt):
                attrs[key] = self.options[opt]
        attrs.update(attributes or {})
        item: dict[str, Any] = {"timestamp": now(), "level": level, "body": str(body),
                                "attributes": _typed_attributes(attrs)}
        span = _scope.active_span()
        if span is not None:
            item["trace_id"] = span.trace_id
            item["span_id"] = span.span_id
        else:
            prop = _scope.get_current_scope().propagation or _scope.get_isolation_scope().propagation
            if prop:
                item["trace_id"] = prop["trace_id"]
        before = self.options.get("before_send_log")
        if before:
            try:
                item = before(item, {})
            except Exception:
                pass
            if item is None:
                self.record_lost("before_send", "log_item")
                return
        with self._buf_lock:
            self._logs.append(item)
            full = len(self._logs) >= 100
        self._ensure_flusher()
        if full:
            self._flush_buffers()

    def capture_metric(self, kind: str, name: str, value: float, unit: str | None = None,
                       attributes: dict[str, Any] | None = None) -> None:
        if not self.enabled:
            return
        attrs = {}
        for key, opt in (("loglize.release", "release"), ("loglize.environment", "environment")):
            if self.options.get(opt):
                attrs[key] = self.options[opt]
        attrs.update(attributes or {})
        item: dict[str, Any] = {"timestamp": now(), "name": name, "type": kind, "value": value,
                                "unit": unit or "none", "attributes": _typed_attributes(attrs)}
        span = _scope.active_span()
        if span is not None:
            item["trace_id"] = span.trace_id
            item["span_id"] = span.span_id
        with self._buf_lock:
            self._metrics.append(item)
            full = len(self._metrics) >= 100
        self._ensure_flusher()
        if full:
            self._flush_buffers()

    # check-ins and feedback ------------------------------------------------
    def capture_check_in(self, monitor_slug: str, status: str, check_in_id: str | None = None,
                         duration: float | None = None, monitor_config: dict[str, Any] | None = None) -> str | None:
        if not self.enabled:
            return None
        cid = check_in_id or uuid4_hex()
        body: dict[str, Any] = {"check_in_id": cid, "monitor_slug": monitor_slug, "status": status}
        if duration is not None:
            body["duration"] = duration
        if self.options.get("environment"):
            body["environment"] = self.options["environment"]
        if self.options.get("release"):
            body["release"] = self.options["release"]
        if monitor_config:
            body["monitor_config"] = monitor_config
        span = _scope.active_span()
        if span is not None:
            body["contexts"] = {"trace": {"trace_id": span.trace_id, "span_id": span.span_id}}
        self.transport.send(Envelope(self._envelope_header(), [Item("check_in", body)]))
        return cid

    def capture_feedback(self, message: str, name: str | None = None, email: str | None = None,
                         associated_event_id: str | None = None) -> str | None:
        if not self.enabled:
            return None
        fb: dict[str, Any] = {"message": message}
        if name:
            fb["name"] = name
        if email:
            fb["contact_email"] = email
        if associated_event_id:
            fb["associated_event_id"] = associated_event_id
        event = {"type": "feedback", "contexts": {"feedback": fb}, "level": "info"}
        prepared = self.prepare_event(event, {})
        if prepared is None:
            return None
        self.transport.send(Envelope(self._envelope_header(prepared["event_id"]), [Item("feedback", prepared)]))
        return prepared["event_id"]

    # sessions (server mode: aggregated per minute) ----------------------------
    def start_request_session(self) -> None:
        if not self.enabled or not self.options.get("auto_session_tracking"):
            return
        _scope.get_isolation_scope().session = {"status": "ok", "errored": False}

    def end_request_session(self) -> None:
        iso = _scope.get_isolation_scope()
        s = iso.session
        if not isinstance(s, dict) or s.get("done"):
            return
        s["done"] = True
        status = "crashed" if s["status"] == "crashed" else ("errored" if s["errored"] else "exited")
        with self._buf_lock:
            if self._session_started is None:
                self._session_started = now()
            self._sessions[status] += 1
        self._ensure_flusher()

    def _mark_session(self, event: dict[str, Any]) -> None:
        s = _scope.get_isolation_scope().session
        if not isinstance(s, dict):
            return
        values = (event.get("exception") or {}).get("values") or []
        if any((v.get("mechanism") or {}).get("handled") is False for v in values):
            s["status"] = "crashed"
        elif event.get("level") in ("error", "fatal"):
            s["errored"] = True

    # buffers -----------------------------------------------------------------
    def _ensure_flusher(self) -> None:
        if self._flusher is not None and self._flusher.is_alive():
            return
        self._flusher = threading.Thread(target=self._flush_loop, name="loglize.flusher", daemon=True)
        self._flusher.start()

    def _flush_loop(self) -> None:
        while not self._stop.wait(5.0):
            try:
                self._flush_buffers()
            except Exception as e:
                logger.debug("buffer flush failed: %s", e)

    def _flush_buffers(self) -> None:
        if self.transport is None:
            return
        with self._buf_lock:
            logs, self._logs = self._logs, []
            metrics, self._metrics = self._metrics, []
            sessions, self._sessions = self._sessions, Counter()
            started, self._session_started = self._session_started, None
        items = []
        if logs:
            items.append(Item("log", {"items": logs}, {"item_count": len(logs),
                                                       "content_type": "application/json"}))
        if metrics:
            items.append(Item("trace_metric", {"items": metrics}, {"item_count": len(metrics), "content_type": "application/json"}))
        if sessions and self.options.get("release"):
            bucket = int((started or now()) // 60 * 60)
            agg: dict[str, Any] = {"started": to_iso(bucket)}
            agg.update({k: v for k, v in sessions.items()})
            items.append(Item("sessions", {"aggregates": [agg], "attrs": {
                "release": self.options.get("release") or "unknown",
                "environment": self.options.get("environment")}}))
        if self.options.get("send_client_reports"):
            with self._dropped_lock:
                dropped, self._dropped = self._dropped, Counter()
            if dropped:
                items.append(Item("client_report", {"timestamp": now(), "discarded_events": [
                    {"reason": r, "category": c, "quantity": q} for (r, c), q in dropped.items()]}))
        for item in items:
            self.transport.send(Envelope(self._envelope_header(), [item]))

    def flush(self, timeout: float | None = None) -> bool:
        if self.transport is None:
            return True
        self._flush_buffers()
        return self.transport.flush(self.options["shutdown_timeout"] if timeout is None else timeout)

    def close(self, timeout: float | None = None) -> bool:
        if self.transport is None or self._closed:
            return True
        ok = self.flush(timeout)
        self._stop.set()
        self._closed = True
        close = getattr(self.transport, "close", None)
        if close:
            close(0.1)
        return ok


def _merge_into(target: _scope.Scope, source: _scope.Scope) -> None:
    target.tags.update(source.tags)
    target.extra.update(source.extra)
    target.contexts.update(source.contexts)
    if source.user:
        target.user = source.user
    if source.level:
        target.level = source.level
    if source.fingerprint:
        target.fingerprint = source.fingerprint
    target.breadcrumbs.extend(source.breadcrumbs)
    target.attachments.extend(source.attachments)
    target.event_processors.extend(source.event_processors)


_SENSITIVE_HEADERS = {"authorization", "cookie", "set-cookie", "x-api-key", "x-loglize-auth", "proxy-authorization",
                      "x-forwarded-for", "x-real-ip"}


def _strip_pii(event: dict[str, Any]) -> None:
    req = event.get("request")
    if isinstance(req, dict):
        headers = req.get("headers")
        if isinstance(headers, dict):
            req["headers"] = {k: v for k, v in headers.items() if k.lower() not in _SENSITIVE_HEADERS}
        req.pop("cookies", None)
        env_ = req.get("env")
        if isinstance(env_, dict):
            env_.pop("REMOTE_ADDR", None)
    user = event.get("user")
    if isinstance(user, dict) and user.get("ip_address") == "{{auto}}":
        user.pop("ip_address", None)


def _typed_attributes(attrs: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out = {}
    for k, v in attrs.items():
        if isinstance(v, bool):
            out[k] = {"value": v, "type": "boolean"}
        elif isinstance(v, int):
            out[k] = {"value": v, "type": "integer"}
        elif isinstance(v, float):
            out[k] = {"value": v, "type": "double"}
        elif isinstance(v, str):
            out[k] = {"value": v, "type": "string"}
        else:
            out[k] = {"value": str(normalize(v)), "type": "string"}
    return out


def _detect_release() -> str | None:
    for name in ("GIT_COMMIT", "GITHUB_SHA", "CI_COMMIT_SHA", "SOURCE_VERSION", "HEROKU_SLUG_COMMIT", "RENDER_GIT_COMMIT"):
        v = env(name)
        if v:
            return v
    return None


# the process-wide client ------------------------------------------------------
_client: Client | None = None
_client_lock = threading.Lock()


def get_client() -> Client | None:
    return _client


def set_client(client: Client | None) -> None:
    global _client
    with _client_lock:
        old = _client
        _client = client
    if old is not None and old is not client:
        old.close(0.5)


def _shutdown() -> None:
    c = _client
    if c is not None:
        c.close()


atexit.register(_shutdown)
