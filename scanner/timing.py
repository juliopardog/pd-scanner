"""Dec 26: how long each request takes.

Julio found pages slow (Brief 30 to 60 seconds, a lead page about 15). Every
request is timed, the time is sent back in a Server-Timing header (the
browser's network panel shows it), slow ones are logged, and the last few
hundred times per route are kept in memory for GET /timings. Nothing is
stored in the database and nothing leaves the server.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone

log = logging.getLogger("scanner.timing")

SLOW_MS = 1000      # logged as a warning at or above this
KEEP = 300          # durations kept per route
SKIP_PREFIXES = ("/app", "/static", "/favicon")

_lock = threading.Lock()
_stats: dict[str, deque] = {}
_since = datetime.now(timezone.utc)
_ID = re.compile(r"^(?=.*\d)[A-Za-z0-9_.:-]{6,}$|^\d+$")


def skip(path: str) -> bool:
    return path == "/" or path.startswith(SKIP_PREFIXES)


def route_name(method: str, scope: dict, path: str) -> str:
    """The route's template (GET /opportunities/{notice_id}), or the path with
    anything that looks like an id folded, so a lead's id never becomes a key."""
    route = scope.get("route")
    template = getattr(route, "path", None)
    if not template:
        template = "/".join("{id}" if _ID.match(part) else part for part in path.split("/"))
    return f"{method} {template}"


def record(name: str, ms: float, status: int) -> None:
    with _lock:
        _stats.setdefault(name, deque(maxlen=KEEP)).append(ms)
    if ms >= SLOW_MS:
        log.warning("slow request: %s took %.0f ms (status %s)", name, ms, status)
    else:
        log.debug("%s took %.0f ms (status %s)", name, ms, status)


def snapshot() -> dict:
    with _lock:
        copied = {k: list(v) for k, v in _stats.items()}
    routes = []
    for name, vals in copied.items():
        s = sorted(vals)
        n = len(s)
        routes.append({"route": name, "count": n, "median_ms": round(s[n // 2]),
                       "p90_ms": round(s[min(n - 1, int(n * 0.9))]), "max_ms": round(s[-1]),
                       "last_ms": round(vals[-1])})
    routes.sort(key=lambda r: -r["median_ms"])
    return {"since": _since.isoformat(), "slow_ms": SLOW_MS, "kept_per_route": KEEP, "routes": routes}


def clear() -> None:
    global _since
    with _lock:
        _stats.clear()
        _since = datetime.now(timezone.utc)


def now() -> float:
    return time.perf_counter()
