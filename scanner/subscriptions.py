"""Targeted webhooks for bots: a change wakes only the bots that asked for it.

A bot subscribes with a URL, the events it wants and (for fact events) the
fact kinds. Each change writes one row to `bot_events` and one pending
delivery per matching subscription, in the same transaction as the change.
Deliveries go out right after the request and are retried by the worker. A
bot is never woken by its own change. Each POST is signed like the main
webhook: X-Scanner-Signature: sha256=HMAC(subscription secret, body).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Optional
from urllib.parse import urlsplit

import httpx
from sqlalchemy import and_, insert, select, update

from .config import settings
from .db import bot_deliveries, bot_events, bot_subscriptions, engine, utcnow

EVENTS = ("fact.added", "fact.superseded", "question.answered",
          "status.proposed", "status.decided", "status.changed")
MAX_ATTEMPTS = 6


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


def subscribe(bot: str, url: str, events: list[str], kinds: Optional[list[str]] = None) -> dict:
    from .bidrecord import FACT_KINDS
    url = _check_url(url)
    events = sorted(set(events or []))
    if not events or any(e not in EVENTS for e in events):
        raise SubscriptionError(f"events: one or more of {', '.join(EVENTS)}")
    kinds = sorted(set(kinds or [])) or None
    if kinds and any(k not in FACT_KINDS for k in kinds):
        raise SubscriptionError(f"kinds: any of {', '.join(FACT_KINDS)}")
    secret = secrets.token_hex(24)
    with engine.begin() as conn:
        sid = conn.execute(insert(bot_subscriptions).values(
            bot=bot, url=url, secret=secret, events=events, kinds=kinds, active=True,
            created_at=utcnow())).inserted_primary_key[0]
    return {"id": sid, "bot": bot, "url": url, "events": events, "kinds": kinds, "active": True,
            "secret": secret}


def list_subs(bot: Optional[str] = None) -> list[dict]:
    q = select(bot_subscriptions.c.id, bot_subscriptions.c.bot, bot_subscriptions.c.url,
               bot_subscriptions.c.events, bot_subscriptions.c.kinds, bot_subscriptions.c.active,
               bot_subscriptions.c.created_at)
    if bot:
        q = q.where(bot_subscriptions.c.bot == bot)
    with engine.connect() as conn:
        return [{**dict(r._mapping), "created_at": r.created_at.isoformat() if r.created_at else None}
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


def deliver_pending(limit: int = 200) -> dict:
    """Send queued deliveries (pending, or failed with tries left)."""
    stats = {"sent": 0, "failed": 0}
    with engine.connect() as conn:
        rows = conn.execute(
            select(bot_deliveries.c.id.label("delivery_id"), bot_deliveries.c.attempts,
                   bot_events.c.id.label("event_id"), bot_events.c.event, bot_events.c.notice_id,
                   bot_events.c.kind, bot_events.c.actor, bot_events.c.payload, bot_events.c.created_at,
                   bot_subscriptions.c.url, bot_subscriptions.c.secret, bot_subscriptions.c.bot)
            .join(bot_events, bot_events.c.id == bot_deliveries.c.event_id)
            .join(bot_subscriptions, bot_subscriptions.c.id == bot_deliveries.c.subscription_id)
            .where(bot_deliveries.c.status.in_(("pending", "failed")),
                   bot_deliveries.c.attempts < MAX_ATTEMPTS,
                   bot_subscriptions.c.active.is_(True))
            .order_by(bot_deliveries.c.id).limit(limit)).all()
    base = settings.public_base_url.rstrip("/")
    for r in rows:
        m = r._mapping
        body = json.dumps({
            "event": m["event"], "event_id": m["event_id"], "notice_id": m["notice_id"],
            "kind": m["kind"], "actor": m["actor"], "at": m["created_at"].isoformat() if m["created_at"] else None,
            "payload": m["payload"], "subscriber": m["bot"],
            "brief_url": f"{base}/opportunities/{m['notice_id']}/brief",
        }, default=str).encode()
        sig = hmac.new(m["secret"].encode(), body, hashlib.sha256).hexdigest()
        ok, detail = _post(m["url"], body, {"Content-Type": "application/json",
                                            "X-Scanner-Event": m["event"],
                                            "X-Scanner-Signature": f"sha256={sig}"})
        with engine.begin() as c:
            c.execute(update(bot_deliveries).where(bot_deliveries.c.id == m["delivery_id"]).values(
                status="sent" if ok else "failed", attempts=(m["attempts"] or 0) + 1, detail=detail,
                updated_at=utcnow()))
        stats["sent" if ok else "failed"] += 1
    return stats
