"""Envelope encoding (PROTOCOL.md section 4) and the rate-limit category of each item type."""

from __future__ import annotations

from typing import Any, Iterable

from .utils import dumps

ITEM_CATEGORY = {
    "event": "error",
    "transaction": "transaction",
    "span": "span",
    "log": "log_item",
    "trace_metric": "metric",
    "attachment": "attachment",
    "session": "session",
    "sessions": "session",
    "check_in": "monitor",
    "feedback": "feedback",
    "replay_event": "replay",
    "replay_recording": "replay",
    "profile": "profile",
    "client_report": "internal",
}


class Item:
    __slots__ = ("type", "payload", "headers")

    def __init__(self, type: str, payload: Any, headers: dict[str, Any] | None = None) -> None:
        self.type = type
        self.payload = payload
        self.headers = headers or {}

    @property
    def category(self) -> str:
        return ITEM_CATEGORY.get(self.type, "default")

    def payload_bytes(self) -> bytes:
        if isinstance(self.payload, (bytes, bytearray)):
            return bytes(self.payload)
        if isinstance(self.payload, str):
            return self.payload.encode("utf-8")
        return dumps(self.payload)


class Envelope:
    __slots__ = ("headers", "items")

    def __init__(self, headers: dict[str, Any], items: Iterable[Item] = ()) -> None:
        self.headers = headers
        self.items = list(items)

    def serialize(self) -> bytes:
        parts = [dumps(self.headers)]
        for item in self.items:
            body = item.payload_bytes()
            header = dict(item.headers)
            header["type"] = item.type
            header["length"] = len(body)
            parts.append(dumps(header))
            parts.append(body)
        return b"\n".join(parts) + b"\n"


def parse(raw: bytes) -> tuple[dict[str, Any], list[tuple[dict[str, Any], bytes]]]:
    """Decodes an envelope (used by tests and the local debug server)."""
    import json

    pos = raw.find(b"\n")
    head = json.loads(raw[: pos if pos >= 0 else len(raw)])
    items = []
    while pos >= 0 and pos + 1 < len(raw):
        start = pos + 1
        end = raw.find(b"\n", start)
        if end < 0:
            break
        item_head = json.loads(raw[start:end])
        length = item_head.get("length")
        if length is None:
            stop = raw.find(b"\n", end + 1)
            stop = len(raw) if stop < 0 else stop
        else:
            stop = end + 1 + int(length)
        items.append((item_head, raw[end + 1 : stop]))
        pos = stop if stop < len(raw) and raw[stop : stop + 1] == b"\n" else (stop if stop < len(raw) else -1)
    return head, items
