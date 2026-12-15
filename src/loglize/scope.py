"""Scopes: data merged into every event (tags, user, contexts, breadcrumbs, the active span).

Three layers are merged at capture time, later wins:
  global scope      process-wide (set_tag before any request)
  isolation scope   one per request / task (frameworks fork it), held in a ContextVar
  current scope     forked by `new_scope()` for a block of code, held in a ContextVar
"""

from __future__ import annotations

import contextvars
import copy
from collections import deque
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Callable, Iterator

from .utils import now

if TYPE_CHECKING:
    from .tracing import Span

EventProcessor = Callable[[dict, dict], "dict | None"]


class Scope:
    def __init__(self) -> None:
        self.tags: dict[str, str] = {}
        self.extra: dict[str, Any] = {}
        self.contexts: dict[str, dict] = {}
        self.user: dict[str, Any] | None = None
        self.level: str | None = None
        self.fingerprint: list[str] | None = None
        self.transaction_name: str | None = None
        self.request: dict[str, Any] | None = None
        self.breadcrumbs: deque = deque(maxlen=100)
        self.attachments: list[dict[str, Any]] = []
        self.event_processors: list[EventProcessor] = []
        self.span: "Span | None" = None
        self.propagation: dict[str, Any] | None = None  # trace_id/span_id/dsc when no span is active
        self.session: Any = None

    def fork(self) -> "Scope":
        s = Scope.__new__(Scope)
        s.tags = dict(self.tags)
        s.extra = dict(self.extra)
        s.contexts = copy.deepcopy(self.contexts)
        s.user = dict(self.user) if self.user else None
        s.level = self.level
        s.fingerprint = list(self.fingerprint) if self.fingerprint else None
        s.transaction_name = self.transaction_name
        s.request = dict(self.request) if self.request else None
        s.breadcrumbs = deque(self.breadcrumbs, maxlen=self.breadcrumbs.maxlen)
        s.attachments = list(self.attachments)
        s.event_processors = list(self.event_processors)
        s.span = self.span
        s.propagation = dict(self.propagation) if self.propagation else None
        s.session = self.session
        return s

    # setters ---------------------------------------------------------------
    def set_tag(self, key: str, value: Any) -> None:
        self.tags[str(key)] = str(value)

    def remove_tag(self, key: str) -> None:
        self.tags.pop(key, None)

    def set_tags(self, tags: dict[str, Any]) -> None:
        for k, v in tags.items():
            self.set_tag(k, v)

    def set_extra(self, key: str, value: Any) -> None:
        self.extra[key] = value

    def set_context(self, key: str, value: dict[str, Any] | None) -> None:
        if value is None:
            self.contexts.pop(key, None)
        else:
            self.contexts[key] = dict(value)

    def set_user(self, user: dict[str, Any] | None) -> None:
        self.user = dict(user) if user else None

    def set_level(self, level: str | None) -> None:
        self.level = level

    def set_fingerprint(self, fingerprint: list[str] | None) -> None:
        self.fingerprint = list(fingerprint) if fingerprint else None

    def set_transaction_name(self, name: str | None, source: str = "custom") -> None:
        self.transaction_name = name
        span = self.span or get_current_scope().span
        if span is not None and name:
            root = span.root
            if root.source != "custom" or source == "custom":
                root.name = name
                root.source = source

    def add_breadcrumb(self, crumb: dict[str, Any], max_breadcrumbs: int = 100) -> None:
        if self.breadcrumbs.maxlen != max_breadcrumbs:
            self.breadcrumbs = deque(self.breadcrumbs, maxlen=max_breadcrumbs)
        if max_breadcrumbs <= 0:
            return
        crumb = dict(crumb)
        crumb.setdefault("timestamp", now())
        self.breadcrumbs.append(crumb)

    def clear_breadcrumbs(self) -> None:
        self.breadcrumbs.clear()

    def add_attachment(self, bytes: bytes | None = None, filename: str | None = None, path: str | None = None,
                       content_type: str | None = None) -> None:
        self.attachments.append({"bytes": bytes, "filename": filename, "path": path, "content_type": content_type})

    def add_event_processor(self, fn: EventProcessor) -> None:
        self.event_processors.append(fn)

    def clear(self) -> None:
        self.__init__()  # type: ignore[misc]

    # merge -----------------------------------------------------------------
    def apply(self, event: dict[str, Any]) -> None:
        """Copies this scope's data into the event, keeping what the event already has."""
        if self.tags:
            event["tags"] = {**self.tags, **(event.get("tags") or {})}
        if self.extra:
            event["extra"] = {**self.extra, **(event.get("extra") or {})}
        if self.contexts:
            ctx = event.setdefault("contexts", {})
            for k, v in self.contexts.items():
                ctx.setdefault(k, v)
        if self.user and not event.get("user"):
            event["user"] = dict(self.user)
        if self.fingerprint and not event.get("fingerprint"):
            event["fingerprint"] = list(self.fingerprint)
        if self.transaction_name and not event.get("transaction"):
            event["transaction"] = self.transaction_name
        if self.request and not event.get("request"):
            event["request"] = dict(self.request)


_global = Scope()
_isolation: contextvars.ContextVar[Scope | None] = contextvars.ContextVar("loglize_isolation", default=None)
_current: contextvars.ContextVar[Scope | None] = contextvars.ContextVar("loglize_current", default=None)
_default_isolation = Scope()
_default_current = Scope()


def get_global_scope() -> Scope:
    return _global


def get_isolation_scope() -> Scope:
    return _isolation.get() or _default_isolation


def get_current_scope() -> Scope:
    return _current.get() or _default_current


@contextmanager
def new_scope() -> Iterator[Scope]:
    """Forks the current scope for the block: changes inside do not leak out."""
    scope = get_current_scope().fork()
    token = _current.set(scope)
    try:
        yield scope
    finally:
        _current.reset(token)


@contextmanager
def isolation_scope() -> Iterator[Scope]:
    """Forks both the isolation and current scope: what frameworks do per request."""
    iso = get_isolation_scope().fork()
    cur = get_current_scope().fork()
    t1 = _isolation.set(iso)
    t2 = _current.set(cur)
    try:
        yield iso
    finally:
        _current.reset(t2)
        _isolation.reset(t1)


def merged_breadcrumbs(limit: int) -> list[dict[str, Any]]:
    crumbs = list(_global.breadcrumbs) + list(get_isolation_scope().breadcrumbs) + list(get_current_scope().breadcrumbs)
    crumbs.sort(key=lambda c: c.get("timestamp", 0))
    return crumbs[-limit:] if limit > 0 else []


def merged_attachments() -> list[dict[str, Any]]:
    return _global.attachments + get_isolation_scope().attachments + get_current_scope().attachments


def active_span() -> "Span | None":
    return get_current_scope().span


def _reset_for_tests() -> None:
    global _global, _default_isolation, _default_current
    _global = Scope()
    _default_isolation = Scope()
    _default_current = Scope()
    _isolation.set(None)
    _current.set(None)
