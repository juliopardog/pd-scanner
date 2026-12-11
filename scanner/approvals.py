"""Julio's one-time approval codes: how a bot proves Julio told it to set a status.

Julio (dashboard session or an owner token) mints a code for one notice and one
label. He gives it to the bot (copy/paste in chat); the bot sends it as
`approval` with the status. The server checks, in order:

- the HMAC-SHA256 signature over (nonce, expiry, notice id, label), so a code
  cannot be edited, invented, or used for another lead or label;
- the expiry (default SCANNER_APPROVAL_TTL_MINUTES, 60);
- that it was minted here and not used before (status_approvals, single use).

Code format: `pda1.<expires unix seconds>.<nonce>.<signature>` (about 77
characters, URL-safe). Nothing here deletes or edits a lead: a used code row is
kept as the audit trail and links the feedback row it produced.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from .bidrecord import RecordError, _iso, _require_notice
from .config import settings
from .db import engine, server_secrets, status_approvals, utcnow

PREFIX = "pda1"
MAX_TTL_MINUTES = 24 * 60
# Every label Julio can give (api.FeedbackIn / record_api.StatusIn).
LABELS = ("bid", "no_bid", "research", "interested", "not_interested", "won", "lost", "not_useful")
_SECRET_NAME = "approval_secret"
_DERIVE = b"pd-scanner status-approval v1"


def _stored_secret() -> bytes:
    """A random key made once and kept in the database (survives restarts)."""
    q = select(server_secrets.c.value).where(server_secrets.c.name == _SECRET_NAME)
    with engine.connect() as conn:
        val = conn.execute(q).scalar()
    if val is None:
        try:
            with engine.begin() as conn:
                conn.execute(insert(server_secrets).values(name=_SECRET_NAME, value=secrets.token_urlsafe(48)))
        except IntegrityError:      # another process made it first
            pass
        with engine.connect() as conn:
            val = conn.execute(q).scalar()
    return val.encode()


def secret() -> bytes:
    if settings.approval_secret:
        return settings.approval_secret.encode()
    if settings.session_secret:
        # Domain-separated, so an approval signature is never a valid session one.
        return hmac.new(settings.session_secret.encode(), _DERIVE, hashlib.sha256).digest()
    return _stored_secret()


def _sign(nonce: str, exp: int, notice_id: str, label: str) -> str:
    msg = f"{PREFIX}|{nonce}|{exp}|{notice_id}|{label}".encode()
    return base64.urlsafe_b64encode(hmac.new(secret(), msg, hashlib.sha256).digest()).rstrip(b"=").decode()


def _row(r) -> dict:
    d = dict(r._mapping)
    for k in ("minted_at", "expires_at", "used_at"):
        d[k] = _iso(d.get(k))
    d.pop("nonce", None)
    return d


def _utc(v: datetime) -> datetime:
    return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v


# ------------------------------------------------------------------ mint ---

def mint(notice_id: str, label: str, minted_by: str, ttl_minutes: Optional[int] = None,
         now: Optional[datetime] = None) -> dict:
    """Make a one-time code for (notice, label). Callers check minted_by is Julio."""
    if label not in LABELS:
        raise RecordError(422, f"label must be one of: {', '.join(LABELS)}")
    ttl = ttl_minutes or settings.approval_ttl_minutes or 60
    if not 1 <= ttl <= MAX_TTL_MINUTES:
        raise RecordError(422, f"ttl_minutes must be 1-{MAX_TTL_MINUTES}")
    now = now or utcnow()
    expires = (now + timedelta(minutes=ttl)).replace(microsecond=0)
    exp = int(expires.timestamp())
    nonce = secrets.token_urlsafe(12)
    with engine.begin() as conn:
        _require_notice(conn, notice_id)
        aid = conn.execute(insert(status_approvals).values(
            nonce=nonce, notice_id=notice_id, label=label, minted_by=minted_by, minted_at=now,
            expires_at=expires)).inserted_primary_key[0]
        row = _row(conn.execute(select(status_approvals).where(status_approvals.c.id == aid)).one())
    row["code"] = f"{PREFIX}.{exp}.{nonce}.{_sign(nonce, exp, notice_id, label)}"
    return row


def list_for(notice_id: str) -> list[dict]:
    """Codes minted for a notice (without the codes themselves), newest first."""
    with engine.connect() as conn:
        return [_row(r) for r in conn.execute(select(status_approvals)
                                              .where(status_approvals.c.notice_id == notice_id)
                                              .order_by(status_approvals.c.id.desc()))]


# ---------------------------------------------------------------- verify ---

MISSING = ("Bots set a status only with Julio's one-time approval code for this lead and status. "
           'Ask Julio for one and send it as "approval" (e.g. {"label": "bid", "approval": "pda1...", '
           '"julio_said": "his words"}). Never make one up. Without a code, propose instead: '
           "POST /opportunities/{id}/status-proposals (docs/bots.md)")


def check(conn, code: Optional[str], notice_id: str, label: str, now: Optional[datetime] = None) -> dict:
    """Verify a code for this exact notice and label. Raises RecordError; claims nothing."""
    code = (code or "").strip()
    if not code:
        raise RecordError(403, MISSING)
    parts = code.split(".")
    if len(parts) != 4 or parts[0] != PREFIX or not parts[1].isdigit() or not parts[2] or not parts[3]:
        raise RecordError(403, "That is not a valid approval code. Copy it exactly as Julio gave it, "
                               "or ask him for a new one.")
    _, exp_s, nonce, sig = parts
    exp = int(exp_s)
    row = conn.execute(select(status_approvals).where(status_approvals.c.nonce == nonce)).first()
    if not hmac.compare_digest(sig, _sign(nonce, exp, notice_id, label)):
        if row is not None and (row.notice_id, row.label) != (notice_id, label):
            raise RecordError(403, f"This approval code is for {row.label!r} on {row.notice_id}, not "
                                   f"{label!r} on {notice_id}. Ask Julio for a code for this lead and status.")
        raise RecordError(403, "Approval code signature is invalid (changed or mistyped). "
                               "Ask Julio for a new one.")
    now = now or utcnow()
    if exp < now.timestamp():
        raise RecordError(403, f"This approval code expired at "
                               f"{datetime.fromtimestamp(exp, timezone.utc).isoformat()}. "
                               "Ask Julio for a new one.")
    if row is None:
        raise RecordError(403, "Unknown approval code. Ask Julio for a new one.")
    if (row.notice_id, row.label) != (notice_id, label) or _utc(row.expires_at) < now:
        raise RecordError(403, "Approval code does not match its record. Ask Julio for a new one.")
    if row.used_at is not None:
        raise RecordError(409, f"This approval code was already used ({_iso(row.used_at)} by {row.used_by}). "
                               "Each code works once; ask Julio for a new one.")
    return dict(row._mapping)


def claim(conn, approval: dict, bot: str, now: Optional[datetime] = None) -> None:
    """Mark the code used (atomically: a second, concurrent use gets 409)."""
    res = conn.execute(update(status_approvals).where(
        status_approvals.c.id == approval["id"], status_approvals.c.used_at.is_(None))
        .values(used_at=now or utcnow(), used_by=bot))
    if res.rowcount != 1:
        raise RecordError(409, "This approval code was already used. Each code works once; ask Julio for a new one.")


def link_feedback(conn, approval_id: int, feedback_id) -> None:
    conn.execute(update(status_approvals).where(status_approvals.c.id == approval_id)
                 .values(feedback_id=feedback_id))
