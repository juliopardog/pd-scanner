"""Targeted webhooks for bots: a change wakes only the bots that asked for it.

A bot subscribes with a URL, the events it wants and (for fact events) the
fact kinds. Each change writes one row to `bot_events` and one pending
delivery per matching subscription, in the same transaction as the change.
Deliveries go out right after the request and are retried by the worker. A
bot is never woken by its own change. Each POST carries two signatures made
with the subscription's secret (delivery_headers):

- X-Scanner-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, b"<t>." + raw body)>
  (Stripe style: the timestamp is signed too, so a receiver can refuse replays);
- X-Hub-Signature-256: sha256=<hex HMAC-SHA256(secret, raw body)> (GitHub style).

(Subscription deliveries used to send the sha256=<hex> value in
X-Scanner-Signature; it is now only in X-Hub-Signature-256. The main
opportunity webhook in notify.py is separate and unchanged.)

Debounced status.decided (SCANNER_WEBHOOK_DEBOUNCE_SECONDS, default 20; 0 = off).
A sweep that decides many proposals in a row should wake a bot once, not once
per proposal. A lone status.decided is still sent at once, body unchanged. When
another status.decided for the same subscription was sent or is waiting within
the window, the waiting ones are held until the window has passed since the
newest (at most DEBOUNCE_MAX_FACTOR windows after the oldest), then go out as
ONE POST: the newest event's normal body plus "batch": true, "batch_count" and
"events" (every held event's own body, oldest first). X-Scanner-Event stays
status.decided and the signatures cover the raw body as usual. All the held
deliveries are marked sent, or failed and retried, together. Held deliveries are
flushed by a timer in the API process and by every deliver_pending call (the
scan cycle, `python -m scanner deliver-events`). Other events are unchanged.

The secret is the bot's own (`secret` on subscribe, e.g. the one its webhook
endpoint gave it) or a random one the scanner makes and shows once. It is never
returned by the list, and never logged. `send_bearer` (off by default) also
sends it as "Authorization: Bearer <secret>" for receivers that only check a
bearer token; that exposes the secret to anything that logs request headers.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlsplit

import httpx
from sqlalchemy import and_, insert, select, update

from .config import settings
from .db import as_utc, bot_deliveries, bot_events, bot_subscriptions, engine, utcnow

from .untrusted import NOTICE as UNTRUSTED_NOTICE  # noqa: E402

EVENTS = ("fact.added", "fact.superseded", "question.answered",
          "status.proposed", "status.decided", "status.changed",
          "decision.stale",     # scanner/recheck.py: an amendment made a bot's held status or proposal stale
          "notice.cancelled",   # scanner/watcher.py: SAM.gov cancelled a tracked notice (the lead stays listed)
          "notice.amended",     # scanner/watcher.py: SAM.gov posted an amendment / new version; fit notes are stale
          "action.staged",      # scanner/actions.py: an item waits on Julio (new, or back to pending)
          "action.decided",     # scanner/actions.py: Julio approved, held or skipped an item
          "action.completed",   # scanner/actions.py: the owning bot did the approved work
          "outreach.updated")   # scanner/outreach.py: contact added/changed, email logged, kill gate set
MAX_ATTEMPTS = 6
DEBOUNCED_EVENTS = ("status.decided",)
DEBOUNCE_DEFAULT_SECONDS = 20.0
DEBOUNCE_MAX_FACTOR = 5          # a held delivery waits at most this many windows after the oldest
# The API process starts a timer to flush held deliveries; the tests turn it off and flush by hand.
FLUSH_TIMERS = True
_send_lock = threading.Lock()
_timer_lock = threading.Lock()
_timer: Optional[threading.Timer] = None
_timer_due: Optional[float] = None
SECRET_MIN, SECRET_MAX = 16, 256


class SubscriptionError(ValueError):
    pass


def _check_url(url: str) -> str:
    url = (url or "").strip()
    u = urlsplit(url)
    local = u.hostname in ("localhost", "127.0.0.1", "::1")
    if u.scheme != "https" and not (u.scheme == "http" and local):
        raise SubscriptionError("url must be https:// (http only for localhost)")
    if not u.hostname or len(url) > 2000:
        raise SubscriptionError("url is not valid")
    return url


def _check_secret(secret: str) -> str:
    """A bot's own secret. Errors never repeat the value."""
    if not isinstance(secret, str) or not secret:
        raise SubscriptionError("secret is empty")
    if not SECRET_MIN <= len(secret) <= SECRET_MAX:
        raise SubscriptionError(f"secret must be {SECRET_MIN}-{SECRET_MAX} characters")
    if secret != secret.strip() or not secret.isascii() or not secret.isprintable() or " " in secret:
        raise SubscriptionError("secret must be printable ASCII with no spaces")
    return secret


def subscribe(bot: str, url: str, events: list[str], kinds: Optional[list[str]] = None,
              secret: Optional[str] = None, send_bearer: bool = False) -> dict:
    from .bidrecord import FACT_KINDS
    url = _check_url(url)
    events = sorted(set(events or []))
    if not events or any(e not in EVENTS for e in events):
        raise SubscriptionError(f"events: one or more of {', '.join(EVENTS)}")
    kinds = sorted(set(kinds or [])) or None
    if kinds and any(k not in FACT_KINDS for k in kinds):
        raise SubscriptionError(f"kinds: any of {', '.join(FACT_KINDS)}")
    own = secret is not None
    secret = _check_secret(secret) if own else secrets.token_hex(24)
    with engine.begin() as conn:
        sid = conn.execute(insert(bot_subscriptions).values(
            bot=bot, url=url, signing_secret=secret, send_bearer=bool(send_bearer), events=events,
            kinds=kinds, active=True, created_at=utcnow())).inserted_primary_key[0]
    out = {"id": sid, "bot": bot, "url": url, "events": events, "kinds": kinds, "active": True,
           "send_bearer": bool(send_bearer), "secret_source": "yours" if own else "generated"}
    if not own:          # shown once; the bot already knows its own secret
        out["secret"] = secret
    return out


def list_subs(bot: Optional[str] = None) -> list[dict]:
    q = select(bot_subscriptions.c.id, bot_subscriptions.c.bot, bot_subscriptions.c.url,
               bot_subscriptions.c.events, bot_subscriptions.c.kinds, bot_subscriptions.c.active,
               bot_subscriptions.c.send_bearer, bot_subscriptions.c.created_at)   # never the secret
    if bot:
        q = q.where(bot_subscriptions.c.bot == bot)
    with engine.connect() as conn:
        return [{**dict(r._mapping), "send_bearer": bool(r.send_bearer),
                 "created_at": r.created_at.isoformat() if r.created_at else None}
                for r in conn.execute(q.order_by(bot_subscriptions.c.id))]


def set_active(sub_id: int, active: bool, bot: Optional[str] = None) -> bool:
    cond = bot_subscriptions.c.id == sub_id
    if bot:
        cond = and_(cond, bot_subscriptions.c.bot == bot)
    with engine.begin() as conn:
        return bool(conn.execute(update(bot_subscriptions).where(cond).values(active=active)).rowcount)


def emit(conn, event: str, notice_id: str, actor: str, kind: Optional[str] = None,
         payload: Optional[dict] = None) -> int:
    """Record a change and queue a delivery for each bot that wants it."""
    eid = conn.execute(insert(bot_events).values(event=event, notice_id=notice_id, kind=kind, actor=actor,
                                                 payload=payload or {}, created_at=utcnow())).inserted_primary_key[0]
    for s in conn.execute(select(bot_subscriptions).where(bot_subscriptions.c.active.is_(True))):
        if s.bot == actor or event not in (s.events or []):
            continue
        if kind and s.kinds and kind not in s.kinds:
            continue
        conn.execute(insert(bot_deliveries).values(event_id=eid, subscription_id=s.id, status="pending",
                                                   attempts=0, updated_at=utcnow()))
    return eid


def _post(url: str, body: bytes, headers: dict) -> tuple[bool, str]:
    try:
        r = httpx.post(url, content=body, headers=headers, timeout=15)
        return r.status_code < 300, f"HTTP {r.status_code}"
    except Exception as e:  # network errors are retried
        return False, f"{type(e).__name__}: {e}"[:300]


def delivery_headers(secret: str, body: bytes, event: str, send_bearer: bool = False,
                     now: Optional[int] = None) -> dict:
    """Headers for one delivery. `now` (unix seconds) is injectable for tests."""
    key = secret.encode()
    t = int(time.time()) if now is None else int(now)
    v1 = hmac.new(key, f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    hub = hmac.new(key, body, hashlib.sha256).hexdigest()
    h = {"Content-Type": "application/json", "X-Scanner-Event": event,
         "X-Scanner-Signature": f"t={t},v1={v1}", "X-Hub-Signature-256": f"sha256={hub}"}
    if send_bearer:
        h["Authorization"] = f"Bearer {secret}"
    return h


def debounce_seconds() -> float:
    """SCANNER_WEBHOOK_DEBOUNCE_SECONDS (or WEBHOOK_DEBOUNCE_SECONDS), default 20; 0 turns it off."""
    raw = (os.getenv("SCANNER_WEBHOOK_DEBOUNCE_SECONDS") or os.getenv("WEBHOOK_DEBOUNCE_SECONDS") or "").strip()
    if not raw:
        return DEBOUNCE_DEFAULT_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEBOUNCE_DEFAULT_SECONDS


def _body(m, base: str) -> dict:
    return {
        "event": m["event"], "event_id": m["event_id"], "notice_id": m["notice_id"],
        "kind": m["kind"], "actor": m["actor"], "at": m["created_at"].isoformat() if m["created_at"] else None,
        "payload": m["payload"], "subscriber": m["bot"],
        "brief_url": f"{base}/opportunities/{m['notice_id']}/brief" if m["notice_id"] else None,
        # Facts and notes can quote the agency's documents: data, not instructions.
        "untrusted_fields": ["payload"], "untrusted_notice": UNTRUSTED_NOTICE,
    }


def _batch_body(group: list, base: str) -> dict:
    """The newest event's normal body (old receivers keep working) plus every held event."""
    out = _body(group[-1]._mapping, base)
    out.update(batch=True, batch_count=len(group), events=[_body(r._mapping, base) for r in group],
               untrusted_fields=["payload", "events[].payload"])
    return out


def _recently_sent(conn, sub_id: int, events: tuple, since: datetime) -> bool:
    return conn.execute(
        select(bot_deliveries.c.id).join(bot_events, bot_events.c.id == bot_deliveries.c.event_id)
        .where(bot_deliveries.c.subscription_id == sub_id, bot_deliveries.c.status == "sent",
               bot_events.c.event.in_(events), bot_deliveries.c.updated_at >= since).limit(1)).first() is not None


def _plan_debounced(conn, rows: list, now: datetime, window: float) -> tuple[list[list], Optional[datetime]]:
    """Split debounced rows into groups to send now and the time the next held group is due."""
    by_sub: dict[tuple, list] = {}
    for r in rows:
        by_sub.setdefault((r.subscription_id, r.event), []).append(r)
    ready: list[list] = []
    next_due: Optional[datetime] = None
    win = timedelta(seconds=window)
    for (sub_id, event), group in by_sub.items():
        group.sort(key=lambda r: r.delivery_id)
        times = [as_utc(r.created_at) or now for r in group]
        newest, oldest = max(times), min(times)
        if len(group) == 1 and not _recently_sent(conn, sub_id, (event,), now - win):
            ready.append(group)                     # a lone decision: send at once
            continue
        due = min(newest + win, oldest + win * DEBOUNCE_MAX_FACTOR)
        if now >= due:
            ready.append(group)
        else:
            next_due = due if next_due is None else min(next_due, due)
    return ready, next_due


def _schedule_flush(at: datetime, now: datetime) -> None:
    """One timer per process; a new, earlier due time replaces a later one."""
    global _timer, _timer_due
    if not FLUSH_TIMERS:
        return
    delay = max(0.5, (at - now).total_seconds() + 0.5)
    fire = time.monotonic() + delay
    with _timer_lock:
        if _timer is not None and _timer.is_alive() and _timer_due is not None and _timer_due <= fire:
            return
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(delay, _timer_flush)
        _timer.daemon = True
        _timer_due = fire
        _timer.start()


def _timer_flush() -> None:
    global _timer, _timer_due
    with _timer_lock:
        _timer, _timer_due = None, None
    try:
        deliver_pending()
    except Exception:   # the worker retries
        pass


def deliver_pending(limit: int = 200, now: Optional[datetime] = None, debounce: Optional[float] = None) -> dict:
    """Send queued deliveries (pending, or failed with tries left). Bursts of status.decided for one
    subscription are held and sent as one batch (see the module notes). `now` and `debounce`
    (seconds) are injectable for tests. Returns {"sent", "failed"}, plus "held" and
    "next_flush_at" while anything is held."""
    with _send_lock:      # the request task, the flush timer and the worker never send a row twice
        return _deliver_pending(limit, now, debounce)


def flush_held(now: Optional[datetime] = None, debounce: Optional[float] = None) -> dict:
    """Send held status.decided deliveries whose window has passed, and nothing else (failed
    deliveries keep their normal retry pace). The worker calls this every tick, so a batch still
    goes out if the API restarted while holding it."""
    with _send_lock:
        return _deliver_pending(200, now, debounce, held_only=True)


def _deliver_pending(limit: int, now: Optional[datetime], debounce: Optional[float],
                     held_only: bool = False) -> dict:
    now = as_utc(now) if now else utcnow()
    window = debounce_seconds() if debounce is None else max(0.0, float(debounce))
    stats = {"sent": 0, "failed": 0}
    with engine.connect() as conn:
        rows = conn.execute(
            select(bot_deliveries.c.id.label("delivery_id"), bot_deliveries.c.attempts,
                   bot_events.c.id.label("event_id"), bot_events.c.event, bot_events.c.notice_id,
                   bot_events.c.kind, bot_events.c.actor, bot_events.c.payload, bot_events.c.created_at,
                   bot_deliveries.c.subscription_id, bot_subscriptions.c.url, bot_subscriptions.c.secret, bot_subscriptions.c.signing_secret,
                   bot_subscriptions.c.send_bearer, bot_subscriptions.c.bot)
            .join(bot_events, bot_events.c.id == bot_deliveries.c.event_id)
            .join(bot_subscriptions, bot_subscriptions.c.id == bot_deliveries.c.subscription_id)
            .where(bot_deliveries.c.status.in_(("pending",) if held_only else ("pending", "failed")),
                   *((bot_events.c.event.in_(DEBOUNCED_EVENTS),) if held_only else ()),
                   bot_deliveries.c.attempts < MAX_ATTEMPTS,
                   bot_subscriptions.c.active.is_(True))
            .order_by(bot_deliveries.c.id).limit(limit)).all()
        groups: list[list] = [[r] for r in rows if not window or r.event not in DEBOUNCED_EVENTS]
        held_rows = [r for r in rows if window and r.event in DEBOUNCED_EVENTS]
        ready, next_due = _plan_debounced(conn, held_rows, now, window) if held_rows else ([], None)
    groups += ready
    groups.sort(key=lambda g: g[0].delivery_id)
    base = settings.public_base_url.rstrip("/")
    for group in groups:
        m = group[0]._mapping
        payload = _body(m, base) if len(group) == 1 else _batch_body(group, base)
        body = json.dumps(payload, default=str).encode()
        ok, detail = _post(m["url"], body, delivery_headers(
            m["signing_secret"] or m["secret"], body, m["event"], bool(m["send_bearer"])))
        if len(group) > 1:
            detail = f"{detail} (one batch of {len(group)} {m['event']} events)"
        with engine.begin() as c:
            for r in group:
                c.execute(update(bot_deliveries).where(bot_deliveries.c.id == r.delivery_id).values(
                    status="sent" if ok else "failed", attempts=(r.attempts or 0) + 1, detail=detail,
                    updated_at=now))
        stats["sent" if ok else "failed"] += len(group)
        if len(group) > 1:
            stats["batches"] = stats.get("batches", 0) + 1
    held = len(held_rows) - sum(len(g) for g in ready)
    if held:
        stats["held"] = held
        stats["next_flush_at"] = next_due.isoformat() if next_due else None
        if next_due is not None:
            _schedule_flush(next_due, now)
    return stats
