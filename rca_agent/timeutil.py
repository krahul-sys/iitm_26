"""Timestamps are ISO-8601 UTC strings (`2026-12-21T17:00:00Z`) everywhere, so they sort as text."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache

FMT = "%Y-%m-%dT%H:%M:%SZ"


@lru_cache(maxsize=200_000)
def parse(ts: str) -> datetime:
    return datetime(int(ts[0:4]), int(ts[5:7]), int(ts[8:10]), int(ts[11:13]), int(ts[14:16]), int(ts[17:19]))


def fmt(dt: datetime) -> str:
    return dt.strftime(FMT)


def shift(ts: str, **delta) -> str:
    return fmt(parse(ts) + timedelta(**delta))


def hour_of(ts: str) -> str:
    return ts[:13] + ":00:00Z"


def hours_between(a: str, b: str) -> float:
    return (parse(b) - parse(a)).total_seconds() / 3600


def normalise(value) -> str:
    """Accepts what other systems export: epoch seconds or milliseconds, ISO with or without an offset, or
    'YYYY-MM-DD HH:MM[:SS]'. Values without an offset are taken as UTC."""
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.replace(".", "", 1).isdigit()):
        n = float(value)
        return fmt(datetime.fromtimestamp(n / 1000 if n > 1e11 else n, tz=timezone.utc).replace(tzinfo=None))
    text = str(value).strip().replace(" ", "T", 1).replace("/", "-")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    if "," in text:                       # Python logging writes 12:00:00,123
        text = text.replace(",", ".", 1)
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return fmt(dt)
