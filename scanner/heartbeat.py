"""Dead-man's switch: tell an outside monitor that a scan just finished.

The laptop cannot email you that the laptop is off, so after every scan the
worker pings SCANNER_HEARTBEAT_URL (a healthchecks.io check, or any monitor that
works the same way). If the pings stop for longer than the check's period +
grace, that service alerts you. A failed scan pings `<url>/fail` with the error
so you hear about it right away instead of after the grace period.

Only the error message is sent: no notice text, no secrets. A heartbeat must
never break a scan, so every error here is swallowed and logged.
"""
from __future__ import annotations

import httpx

from .config import settings

TIMEOUT = 5.0


def ping(ok: bool, detail: str = "", url: str | None = None) -> bool:
    """Ping the monitor; returns True if it answered 2xx. Never raises."""
    url = (settings.heartbeat_url if url is None else url).strip().rstrip("/")
    if not url:
        return False
    target = url if ok else f"{url}/fail"
    try:
        r = httpx.post(target, content=(detail or "")[:10_000].encode("utf-8"), timeout=TIMEOUT)
        return 200 <= r.status_code < 300
    except Exception as e:  # network down, DNS, bad URL ...
        print(f"heartbeat: could not reach monitor: {type(e).__name__}: {e}", flush=True)
        return False
