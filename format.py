"""Jinja template helpers."""
from __future__ import annotations

import datetime as _dt
import time as _time


def fmt_pric(sats: int | None) -> str:
    if sats is None:
        return "—"
    return f"{sats / 100_000_000:.8f} PRIC"


def fmt_time(unix: int | None) -> str:
    if unix is None:
        return "—"
    dt = _dt.datetime.fromtimestamp(int(unix), tz=_dt.timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def fmt_age(unix: int | None) -> str:
    if unix is None:
        return ""
    delta = int(_time.time()) - int(unix)
    if delta < 0:     return "just now"
    if delta < 60:    return f"{delta}s ago"
    if delta < 3600:  return f"{delta // 60}m ago"
    if delta < 86400: return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def short_hex(s: str | None, n: int = 12) -> str:
    if not s:
        return ""
    if len(s) <= 2 * n:
        return s
    return f"{s[:n]}…{s[-n:]}"


def fmt_difficulty(d: float | None) -> str:
    if d is None:
        return "—"
    if d < 1:
        return f"{d:.6f}"
    if d < 1000:
        return f"{d:.2f}"
    # SI prefixes once the network grows.
    for prefix, scale in (("T", 1e12), ("G", 1e9), ("M", 1e6), ("K", 1e3)):
        if d >= scale:
            return f"{d / scale:.2f} {prefix}"
    return f"{d:.2f}"


def fmt_size(b: int | None) -> str:
    if b is None:
        return "—"
    if b < 1024:
        return f"{b} B"
    if b < 1024 * 1024:
        return f"{b / 1024:.1f} KB"
    return f"{b / (1024 * 1024):.2f} MB"


def install(app):
    """Register filters on a Flask app's Jinja environment."""
    e = app.jinja_env
    e.filters["pric"] = fmt_pric
    e.filters["time"] = fmt_time
    e.filters["age"] = fmt_age
    e.filters["short"] = short_hex
    e.filters["difficulty"] = fmt_difficulty
    e.filters["size"] = fmt_size
