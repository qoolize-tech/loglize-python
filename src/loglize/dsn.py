"""DSN parsing: https://<public_key>@<host>/<project_id> (PROTOCOL.md section 1)."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit


class InvalidDsn(ValueError):
    pass


@dataclass(frozen=True)
class Dsn:
    scheme: str
    public_key: str
    host: str
    port: int | None
    path: str
    project_id: str

    @classmethod
    def parse(cls, raw: str) -> "Dsn":
        parts = urlsplit(raw.strip())
        if parts.scheme not in ("http", "https"):
            raise InvalidDsn("DSN must start with https:// or http://")
        if not parts.username:
            raise InvalidDsn("DSN has no key (https://<key>@host/<project>)")
        if not parts.hostname:
            raise InvalidDsn("DSN has no host")
        segments = [s for s in parts.path.split("/") if s]
        if not segments:
            raise InvalidDsn("DSN has no project id")
        project_id = segments[-1]
        prefix = "/" + "/".join(segments[:-1]) if len(segments) > 1 else ""
        return cls(parts.scheme, parts.username, parts.hostname, parts.port, prefix, project_id)

    @property
    def origin(self) -> str:
        port = "" if self.port is None else ":%d" % self.port
        return "%s://%s%s" % (self.scheme, self.host, port)

    @property
    def envelope_url(self) -> str:
        return "%s%s/api/%s/envelope/" % (self.origin, self.path, self.project_id)

    def auth_header(self, client: str) -> str:
        return "Loglize key=%s, version=1, client=%s" % (self.public_key, client)

    def __str__(self) -> str:
        port = "" if self.port is None else ":%d" % self.port
        return "%s://%s@%s%s%s/%s" % (self.scheme, self.public_key, self.host, port, self.path, self.project_id)
