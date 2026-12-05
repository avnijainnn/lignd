"""Stand-in for the server's database module: the engine only needs its clock and JSON helpers."""
from __future__ import annotations

import json
from datetime import datetime, timezone

_CLOCK: list[datetime] = []


class Database:  # the engine never opens a database inside the plugin
    pass


def now() -> datetime:
    return _CLOCK[0] if _CLOCK else datetime.now(timezone.utc)


def freeze(dt: datetime | None):
    _CLOCK.clear()
    if dt is not None:
        _CLOCK.append(dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace('Z', '+00:00'))


def dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def loads(s, default=None):
    if s is None or s == '':
        return default
    return json.loads(s)
