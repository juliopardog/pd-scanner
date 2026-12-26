"""Team profiles: everyone who signs in to the dashboard gets one (Dec 26).

Julio's idea: "my own IAM on AWS on my app." So it works like IAM:

- **Julio is root.** SCANNER_DASHBOARD_USER signs in with the dashboard password, as
  today. He is not a row in team_profiles, so no profile, admin or not, can edit,
  limit or remove him. Only he adds, changes, disables and removes profiles.
- **Least privilege.** A new profile starts as `viewer` (reads only). Julio picks:
    viewer  reads only
    member  works the way the bots do: a status change becomes a proposal, Julio's
            decisions (approve, accept, Release-type steps) stay his
    admin   everything Julio can do on contracts, but not the team list
- **Everything is logged** under the person's own name in the audit log, like
  CloudTrail. A removed profile keeps its row so old log lines still name someone.
- **Passwords are set on the laptop** (`python -m scanner team set-password NAME`),
  never through the API or chat, and changing one signs that person out.

Bots keep their API tokens (scanner/credentials.py) and are not profiles.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from sqlalchemy import select, update

from .config import settings
from .db import api_credentials, engine, team_profiles, utcnow

ROLES = ("viewer", "member", "admin")
DEFAULT_ROLE = "viewer"
USERNAME = re.compile(r"^[a-z][a-z0-9._-]{1,31}$")
PERSONAL_DOMAINS = ("gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com",
                    "aol.com", "proton.me", "protonmail.com")


class ProfileError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def root_name() -> str:
    return (settings.dashboard_user or "julio").strip().lower()


def team_domain() -> str:
    return (settings.team_email_domain or "").strip().lower()


def _out(r) -> dict:
    d = dict(r._mapping)
    d.pop("password_hash", None)
    d["password_set"] = bool(r.password_hash)
    for k in ("created_at", "updated_at", "last_login_at", "removed_at"):
        d[k] = d[k].isoformat() if d.get(k) else None
    d["removed"] = d["removed_at"] is not None
    return d


def _username(v: Any) -> str:
    u = str(v or "").strip().lower()
    if not USERNAME.match(u):
        raise ProfileError(422, "username: 2 to 32 lower-case letters, digits, dot, dash or underscore, "
                                "starting with a letter")
    if u == root_name():
        raise ProfileError(409, f"{u} is the root account and can't be a profile")
    return u


def _email(v: Any) -> Optional[str]:
    e = str(v or "").strip().lower()
    if not e:
        return None
    if not re.match(r"^[^@\s]+@[a-z0-9-]+(\.[a-z0-9-]+)+$", e):
        raise ProfileError(422, "email: not an email address")
    domain = e.rsplit("@", 1)[1]
    if domain in PERSONAL_DOMAINS:
        raise ProfileError(422, "email: use the person's Pardo Digital address, not a personal one")
    if team_domain() and domain != team_domain():
        raise ProfileError(422, f"email: must be an @{team_domain()} address")
    return e


def _role(v: Any) -> str:
    r = str(v or DEFAULT_ROLE).strip().lower()
    if r not in ROLES:
        raise ProfileError(422, f"role must be one of: {', '.join(ROLES)}")
    return r


def _name(v: Any) -> str:
    n = str(v or "").strip()
    if not n or len(n) > 120:
        raise ProfileError(422, "display_name: 1 to 120 characters")
    return n


def listing(include_removed: bool = False) -> list[dict]:
    with engine.connect() as conn:
        q = select(team_profiles).order_by(team_profiles.c.username)
        if not include_removed:
            q = q.where(team_profiles.c.removed_at.is_(None))
        return [_out(r) for r in conn.execute(q)]


def get(username: str) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(select(team_profiles).where(team_profiles.c.username == username.lower())).first()
    return _out(r) if r else None


def signin_row(username: str):
    """The row a sign-in may use: active, not removed, with a password. Else None."""
    with engine.connect() as conn:
        return conn.execute(select(team_profiles).where(
            team_profiles.c.username == (username or "").strip().lower(), team_profiles.c.active.is_(True),
            team_profiles.c.removed_at.is_(None), team_profiles.c.password_hash.is_not(None))).first()


def create(data: dict, by: str) -> dict:
    u = _username(data.get("username"))
    vals = {"username": u, "display_name": _name(data.get("display_name")), "email": _email(data.get("email")),
            "role": _role(data.get("role")), "active": True}
    now = utcnow()
    with engine.begin() as conn:
        bots = {str(n).lower() for n in (settings.api_tokens or {}).values()}     # names from .env tokens
        if u in bots or conn.execute(select(api_credentials.c.name).where(api_credentials.c.name == u)).first():
            raise ProfileError(409, f"{u} is a bot's name; pick another username")
        if conn.execute(select(team_profiles.c.id).where(team_profiles.c.username == u)).first():
            raise ProfileError(409, f"{u} already has a profile (a removed one keeps its name for the log)")
        conn.execute(team_profiles.insert().values(created_by=by, created_at=now, updated_by=by, updated_at=now,
                                                   **vals))
        return _out(conn.execute(select(team_profiles).where(team_profiles.c.username == u)).one())


def change(username: str, data: dict, by: str) -> dict:
    """Change name, email, role or active. Removing is remove()."""
    bad = set(data) - {"display_name", "email", "role", "active"}
    if bad:
        raise ProfileError(422, f"not editable here: {', '.join(sorted(bad))}")
    vals: dict = {}
    if "display_name" in data:
        vals["display_name"] = _name(data["display_name"])
    if "email" in data:
        vals["email"] = _email(data["email"])
    if "role" in data:
        vals["role"] = _role(data["role"])
    if "active" in data:
        vals["active"] = bool(data["active"])
    with engine.begin() as conn:
        r = conn.execute(select(team_profiles).where(team_profiles.c.username == username.lower())
                         .with_for_update()).first()
        if r is None:
            raise ProfileError(404, "no such profile")
        if r.removed_at is not None:
            raise ProfileError(409, "this profile was removed")
        if vals:
            conn.execute(update(team_profiles).where(team_profiles.c.id == r.id)
                         .values(updated_by=by, updated_at=utcnow(), **vals))
        return _out(conn.execute(select(team_profiles).where(team_profiles.c.id == r.id)).one())


def remove(username: str, by: str) -> dict:
    """Take a profile away for good: it can't sign in again and its name can't be
    reused, but the row stays so the audit log still says who did what."""
    now = utcnow()
    with engine.begin() as conn:
        r = conn.execute(select(team_profiles).where(team_profiles.c.username == username.lower())).first()
        if r is None:
            raise ProfileError(404, "no such profile")
        if r.removed_at is None:
            conn.execute(update(team_profiles).where(team_profiles.c.id == r.id).values(
                active=False, password_hash=None, removed_at=now, updated_by=by, updated_at=now))
        return _out(conn.execute(select(team_profiles).where(team_profiles.c.id == r.id)).one())


def set_password(username: str, password: str, by: str) -> None:
    """Laptop only (CLI). A new password signs the person out everywhere."""
    from .auth import hash_password
    if len(password) < 12:
        raise ProfileError(422, "use at least 12 characters")
    with engine.begin() as conn:
        r = conn.execute(select(team_profiles).where(team_profiles.c.username == username.lower())).first()
        if r is None or r.removed_at is not None:
            raise ProfileError(404, "no such profile")
        conn.execute(update(team_profiles).where(team_profiles.c.id == r.id).values(
            password_hash=hash_password(password), updated_by=by, updated_at=utcnow()))


def touch_login(username: str) -> None:
    with engine.begin() as conn:
        conn.execute(update(team_profiles).where(team_profiles.c.username == username)
                     .values(last_login_at=utcnow()))


def mailboxes() -> dict[str, str]:
    """{username: email} of active profiles, for routing drafts (mailbox_drafts.people)."""
    with engine.connect() as conn:
        return {r.username: r.email for r in conn.execute(
            select(team_profiles.c.username, team_profiles.c.email).where(
                team_profiles.c.active.is_(True), team_profiles.c.removed_at.is_(None),
                team_profiles.c.email.is_not(None)))}
