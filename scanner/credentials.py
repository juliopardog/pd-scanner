"""Per-bot API credentials with a role (bot | owner).

Tokens are random, shown once, and stored only as a SHA-256 hash, so the
database never holds a usable token. Every write a bot makes is attributed to
its credential's name. `SCANNER_API_TOKENS` (name:token[:owner]) keeps working
for tokens set in .env.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from datetime import timedelta
from typing import Optional

from sqlalchemy import insert, select, update

from .config import settings
from .db import api_credentials, engine, utcnow

ROLES = ("bot", "owner")
NAME_RX = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,62}$")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create(name: str, role: str = "bot", rotate: bool = False) -> str:
    """Make a credential and return its token (the only time it is shown)."""
    name = (name or "").strip().lower()
    if not NAME_RX.match(name):
        raise ValueError("name: 2-63 characters, lowercase letters, digits, - _ .")
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    if name in settings.api_tokens.values():
        raise ValueError(f"{name} is already a token in SCANNER_API_TOKENS; pick another name")
    token = "pd_" + secrets.token_urlsafe(32)
    with engine.begin() as conn:
        row = conn.execute(select(api_credentials).where(api_credentials.c.name == name)).first()
        if row and not rotate and row.revoked_at is None:
            raise ValueError(f"{name} already has a credential; use --rotate to replace its token")
        values = dict(role=role, token_hash=hash_token(token), created_at=utcnow(),
                      revoked_at=None, last_used_at=None)
        if row:
            conn.execute(update(api_credentials).where(api_credentials.c.name == name).values(**values))
        else:
            conn.execute(insert(api_credentials).values(name=name, **values))
    clear_cache()          # after the commit, so the next read sees the change
    return token


def revoke(name: str) -> bool:
    with engine.begin() as conn:
        res = conn.execute(update(api_credentials)
                           .where(api_credentials.c.name == name.strip().lower(),
                                  api_credentials.c.revoked_at.is_(None))
                           .values(revoked_at=utcnow()))
    clear_cache()
    return bool(res.rowcount)


def list_all() -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(select(api_credentials.c.name, api_credentials.c.role, api_credentials.c.created_at,
                                   api_credentials.c.last_used_at, api_credentials.c.revoked_at)
                            .order_by(api_credentials.c.name)).all()
    out = [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r._mapping.items()} | {"source": "db"}
           for r in rows]
    for token, name in settings.api_tokens.items():
        out.append({"name": name, "role": "owner" if token in settings.owner_tokens else "bot",
                    "source": "env", "created_at": None, "last_used_at": None, "revoked_at": None})
    return out


def lookup(token: str, touch: bool = True) -> Optional[tuple[str, str]]:
    """(name, role) for a live token, else None. `touch=False` skips the
    last_used_at update (strictly read-only endpoints)."""
    if not token:
        return None
    if token in settings.api_tokens:
        return settings.api_tokens[token], ("owner" if token in settings.owner_tokens else "bot")
    if not token.startswith("pd_"):
        return None
    h = hash_token(token)
    with engine.connect() as conn:
        row = conn.execute(select(api_credentials).where(api_credentials.c.token_hash == h,
                                                         api_credentials.c.revoked_at.is_(None))).first()
    if not row:
        return None
    now = utcnow()
    last = row.last_used_at
    if last is not None and last.tzinfo is None:
        from datetime import timezone
        last = last.replace(tzinfo=timezone.utc)
    if touch and (last is None or now - last > timedelta(minutes=10)):      # not a write per request
        with engine.begin() as conn:
            conn.execute(update(api_credentials).where(api_credentials.c.id == row.id).values(last_used_at=now))
    return row.name, row.role


# Names by role from the database, reused for a short while. Most lead pages ask
# for them while already holding a pooled connection; opening a second one there
# ran the pool dry under load. Names from .env are never cached.
CACHE_SECONDS = 30.0
_cache: Optional[tuple[float, dict[str, frozenset[str]]]] = None    # (loaded at, names by role)
_cache_gen = 0                          # goes up on every clear, so a load already running can't store old names
_cache_lock = threading.Lock()          # guards the two values above; never held during a query
_refresh_lock = threading.Lock()        # held by the one thread loading the names


def clear_cache() -> None:
    """Forget the cached names (a credential changed in this process)."""
    global _cache, _cache_gen
    with _cache_lock:
        _cache = None
        _cache_gen += 1


def _load(conn=None) -> dict[str, frozenset[str]]:
    global _cache
    with _cache_lock:
        gen = _cache_gen
    started = time.monotonic()
    q = select(api_credentials.c.name, api_credentials.c.role)
    if conn is not None:
        rows = conn.execute(q).all()
    else:
        with engine.connect() as own:
            rows = own.execute(q).all()
    names = {role: frozenset(n for n, r in rows if r == role) for role in ROLES}
    with _cache_lock:
        if gen == _cache_gen:
            _cache = (started, names)
    return names


def _fresh(hit) -> bool:
    return hit is not None and time.monotonic() - hit[0] < CACHE_SECONDS


def _db_names(role: str, conn=None) -> frozenset[str]:
    """Names with this role in api_credentials, revoked ones included (what they
    decided before still counts). When the cache has expired one thread reloads it
    and the others keep the old names meanwhile, so nobody queues for a connection."""
    hit = _cache
    if _fresh(hit):
        return hit[1][role]
    if hit is None and conn is not None:
        return _load(conn)[role]        # don't wait on another thread while holding a connection
    if not _refresh_lock.acquire(blocking=hit is None):
        return hit[1][role]
    try:
        hit = _cache                    # another thread may have just loaded it
        return (hit[1] if _fresh(hit) else _load(conn))[role]
    finally:
        _refresh_lock.release()


def owner_names(conn=None) -> set[str]:
    """Authors whose labels are Julio's own answers. Pass `conn` when you already
    hold a connection, so a reload uses it instead of opening a second one."""
    names = {settings.dashboard_user}
    names.update(settings.api_tokens[t] for t in settings.owner_tokens if t in settings.api_tokens)
    return names | _db_names("owner", conn)


def bot_names(conn=None) -> set[str]:
    names = {n for t, n in settings.api_tokens.items() if t not in settings.owner_tokens}
    return names | _db_names("bot", conn)
