"""Small helpers shared by the SDK: ids, time, safe serialisation and logging of the SDK itself."""

from __future__ import annotations

import json
import logging
import os
import random
import time
import uuid
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("loglize.sdk")
logger.addHandler(logging.NullHandler())
logger.propagate = False
_debug_handler: logging.Handler | None = None


def set_debug(enabled: bool) -> None:
    """Turns the SDK's own log lines on (stderr) or off."""
    global _debug_handler
    if enabled and _debug_handler is None:
        _debug_handler = logging.StreamHandler()
        _debug_handler.setFormatter(logging.Formatter("[loglize] %(levelname)s: %(message)s"))
        logger.addHandler(_debug_handler)
        logger.setLevel(logging.DEBUG)
    elif not enabled and _debug_handler is not None:
        logger.removeHandler(_debug_handler)
        _debug_handler = None
        logger.setLevel(logging.WARNING)


def uuid4_hex() -> str:
    return uuid.uuid4().hex


def span_id() -> str:
    return "%016x" % (random.getrandbits(64) or 1)


def trace_id() -> str:
    return uuid.uuid4().hex


def now() -> float:
    return time.time()


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


MAX_STRING = 8192
MAX_DEPTH = 8
MAX_ITEMS = 200


def normalize(value: Any, depth: int = MAX_DEPTH, _seen: set[int] | None = None) -> Any:
    """Turns any Python value into something json.dumps accepts, with bounded depth, size and no cycles."""
    if value is None or isinstance(value, (bool, int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return str(value)
        return value
    if isinstance(value, str):
        return value if len(value) <= MAX_STRING else value[:MAX_STRING] + "..."
    if isinstance(value, bytes):
        return normalize(value.decode("utf-8", "replace"), depth, _seen)
    if depth <= 0:
        return "[%s]" % type(value).__name__
    seen = _seen if _seen is not None else set()
    if id(value) in seen:
        return "[Circular]"
    if isinstance(value, dict):
        seen.add(id(value))
        out = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= MAX_ITEMS:
                out["..."] = "%d more" % (len(value) - MAX_ITEMS)
                break
            out[str(k)] = normalize(v, depth - 1, seen)
        seen.discard(id(value))
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        seen.add(id(value))
        items = list(value)
        out_list = [normalize(v, depth - 1, seen) for v in items[:MAX_ITEMS]]
        if len(items) > MAX_ITEMS:
            out_list.append("... %d more" % (len(items) - MAX_ITEMS))
        seen.discard(id(value))
        return out_list
    if isinstance(value, datetime):
        return value.isoformat()
    try:
        return normalize(repr(value), depth, seen)
    except Exception:
        return "[%s]" % type(value).__name__


def dumps(value: Any) -> bytes:
    return json.dumps(normalize(value), separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def env(name: str) -> str | None:
    v = os.environ.get(name)
    return v if v else None


def safe_repr(value: Any, limit: int = 512) -> str:
    try:
        r = repr(value)
    except Exception:
        r = "<unrepresentable %s>" % type(value).__name__
    return r if len(r) <= limit else r[:limit] + "..."
