"""SAM.gov call accounting and API-key hygiene (scan health, Gap 6).

Two things every SAM.gov caller in the scanner shares:

1. ``CallCounter``: counts calls by kind for one run (its ``stats()`` go in the
   run's stats) and adds every call to ``api_call_counts`` for the UTC day, so
   the daily totals survive a crash and show in /system.

   * ``sam_keyed`` kinds: ``search`` (opportunities search), ``description``.
   * ``sam_keyless`` kinds: ``detail``, ``history``, ``resources``, ``download``
     (public endpoints, no key, no quota; the attachment reader uses
     resources/download today, the amendment watcher adds detail/history).

2. The API key's state, persisted in ``api_key_state``. A personal key without
   an entity role gets 10 calls a day, reset 00:00 UTC. A 429 stores
   ``blocked_until`` (Retry-After, else next UTC midnight). A 401/403 means the
   key is invalid or revoked: keyed calls stop for the rest of the UTC day
   unless a retry is asked for (``python -m scanner ingest --api --retry-key``).

Nothing here ever reads, logs or returns the key itself.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Iterator, Optional

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from .config import settings
from .db import api_call_counts, api_key_state, as_utc, engine, utcnow

KEYED = "sam_keyed"
KEYLESS = "sam_keyless"
KEYLESS_KINDS = ("detail", "history", "resources", "download")
KEYED_KINDS = ("search", "description")
KEY_NAME = "sam_api"


def utc_day(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")


def next_utc_midnight(now: Optional[datetime] = None) -> datetime:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)


# ------------------------------------------------------------- counting ---

def _bump(source: str, kind: str, ok: bool, now: datetime) -> None:
    day = utc_day(now)
    fail = 0 if ok else 1
    for _attempt in range(2):
        with engine.begin() as conn:
            row = conn.execute(select(api_call_counts.c.id).where(
                api_call_counts.c.day == day, api_call_counts.c.source == source,
                api_call_counts.c.kind == kind)).first()
            if row is not None:
                conn.execute(update(api_call_counts).where(api_call_counts.c.id == row.id).values(
                    calls=api_call_counts.c.calls + 1, failures=api_call_counts.c.failures + fail,
                    updated_at=now))
                return
            try:
                with conn.begin_nested():
                    conn.execute(insert(api_call_counts).values(day=day, source=source, kind=kind, calls=1,
                                                                failures=fail, updated_at=now))
                return
            except IntegrityError:   # another process inserted the day's row first
                continue


class CallCounter:
    """Calls by kind for one run, also added to the day's totals in the DB."""

    def __init__(self, source: str):
        self.source = source
        self.calls: dict[str, int] = {}
        self.failures: dict[str, int] = {}

    def record(self, kind: str, ok: bool = True, now: Optional[datetime] = None) -> None:
        self.calls[kind] = self.calls.get(kind, 0) + 1
        if not ok:
            self.failures[kind] = self.failures.get(kind, 0) + 1
        _bump(self.source, kind, ok, now or utcnow())

    @contextmanager
    def call(self, kind: str, now: Optional[datetime] = None) -> Iterator[None]:
        """Count one call; an exception inside counts as a failure (and is re-raised)."""
        try:
            yield
        except Exception:
            self.record(kind, ok=False, now=now)
            raise
        self.record(kind, ok=True, now=now)

    def stats(self) -> dict:
        return {"calls": dict(self.calls), "failures": dict(self.failures),
                "total": sum(self.calls.values()), "failed": sum(self.failures.values())}


def usage(day: Optional[str] = None) -> dict:
    """{source: {kind: {"calls": n, "failures": n}}} for one UTC day (default today)."""
    day = day or utc_day()
    out: dict[str, dict] = {KEYED: {}, KEYLESS: {}}
    with engine.connect() as conn:
        for r in conn.execute(select(api_call_counts).where(api_call_counts.c.day == day)):
            out.setdefault(r.source, {})[r.kind] = {"calls": r.calls or 0, "failures": r.failures or 0}
    return out


def calls_today(source: str, now: Optional[datetime] = None) -> int:
    return sum(v["calls"] for v in usage(utc_day(now)).get(source, {}).values())


# ------------------------------------------------------------ key state ---

def key_state() -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(select(api_key_state).where(api_key_state.c.name == KEY_NAME)).first()
    if r is None:
        return None
    d = dict(r._mapping)
    d["blocked_until"] = as_utc(d["blocked_until"])
    d["updated_at"] = as_utc(d["updated_at"])
    return d


def _retry_after(headers, now: datetime) -> Optional[datetime]:
    v = (headers or {}).get("retry-after") or (headers or {}).get("Retry-After")
    if not v:
        return None
    v = str(v).strip()
    if v.isdigit():
        return now + timedelta(seconds=int(v))
    try:
        return as_utc(parsedate_to_datetime(v))
    except (TypeError, ValueError):
        return None


def record_key_response(status_code: int, headers=None, now: Optional[datetime] = None) -> Optional[dict]:
    """Update the key's state from a keyed call's HTTP status. Returns the new state.

    2xx -> ok (clears a block). 429 -> throttled until Retry-After (else the
    next 00:00 UTC). 401/403 -> invalid until the next 00:00 UTC. Other codes
    (400, 5xx) say nothing about the key and leave the state alone."""
    now = now or utcnow()
    if 200 <= status_code < 300:
        values = dict(status="ok", blocked_until=None, http_status=status_code, detail=None)
    elif status_code == 429:
        until = _retry_after(headers, now) or next_utc_midnight(now)
        values = dict(status="throttled", blocked_until=until, http_status=429,
                      detail="SAM.gov daily request limit reached (HTTP 429)")
    elif status_code in (401, 403):
        values = dict(status="invalid", blocked_until=next_utc_midnight(now), http_status=status_code,
                      detail=f"SAM.gov rejected the API key (HTTP {status_code}): expired, revoked or wrong")
    else:
        return key_state()
    with engine.begin() as conn:
        if conn.execute(select(api_key_state.c.name).where(api_key_state.c.name == KEY_NAME)).first():
            conn.execute(update(api_key_state).where(api_key_state.c.name == KEY_NAME)
                         .values(updated_at=now, **values))
        else:
            conn.execute(insert(api_key_state).values(name=KEY_NAME, updated_at=now, **values))
    return key_state()


def key_block(now: Optional[datetime] = None, retry: bool = False) -> Optional[tuple[str, str]]:
    """(kind, reason) when keyed calls must not run now, else None.
    kind: no_key | invalid | throttled. `retry` lifts an `invalid` block (not a 429)."""
    now = now or datetime.now(timezone.utc)
    if not settings.sam_api_key:
        return "no_key", "key not set"
    st = key_state()
    if st and st["blocked_until"] and now < st["blocked_until"]:
        if st["status"] == "invalid" and retry:
            return None
        until = st["blocked_until"].strftime("%Y-%m-%d %H:%M UTC")
        if st["status"] == "invalid":
            return "invalid", f"key invalid (HTTP {st['http_status']}); keyed calls halted until {until}"
        return "throttled", f"key throttled until {until}"
    return None


def key_status(now: Optional[datetime] = None) -> dict:
    """What /system, the Brief and the digest show about the key. Never the key itself."""
    from .ingest import api_budget
    now = now or datetime.now(timezone.utc)
    st = key_state() or {}
    used = calls_today(KEYED, now)
    budget = api_budget()
    if not settings.sam_api_key:
        status = "not_set"
    elif st.get("blocked_until") and now < st["blocked_until"]:
        status = st.get("status") or "ok"
    elif st.get("status") in ("invalid", "throttled"):
        status = "unknown"          # block expired: the next call will tell
    else:
        status = st.get("status") or "unknown"
    out = {
        "key_set": bool(settings.sam_api_key),
        "status": status,
        "blocked_until": st["blocked_until"].isoformat() if st.get("blocked_until") else None,
        "http_status": st.get("http_status"),
        "detail": st.get("detail"),
        "checked_at": st["updated_at"].isoformat() if st.get("updated_at") else None,
        "calls_used_today": max(used, budget["used"]),
        "cap": settings.sam_api_key_daily_cap,
        "allowance": budget["limit"],
        "allowance_left": budget["left"],
        "resets_at": next_utc_midnight(now).isoformat(),
    }
    out["warning"] = scan_incomplete_warning(out)
    return out


def scan_incomplete_warning(status: dict) -> Optional[str]:
    """The explicit warning when the same-day keyed search can't run."""
    why = None
    if status["status"] == "not_set":
        why = "key not set"
    elif status["status"] == "invalid":
        why = f"key invalid (HTTP {status.get('http_status')}), halted until 00:00 UTC"
    elif status["status"] == "throttled":
        why = f"key throttled until {status.get('blocked_until')}"
    elif not status.get("allowance"):
        why = "keyed search turned off (SAM_API_DAILY_CALLS=0)"
    elif status.get("allowance_left") == 0:
        why = f"today's allowance used ({status['calls_used_today']}/{status['allowance']})"
    if not why:
        return None
    return f"SCAN INCOMPLETE: same-day keyed search skipped — {why}; postings arrive with next CSV"
