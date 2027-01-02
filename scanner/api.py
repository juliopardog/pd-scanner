"""JSON API for humans and bots, plus the dashboard web app at /app/.

Bots READ matches and full notice text, WRITE feedback labels and analysis,
and PROPOSE profile changes. They never edit the scoring rules directly;
a human reviews proposals and edits config/profiles/*.yaml.

Auth: bots send `Authorization: Bearer <token>` (SCANNER_API_TOKENS); the human
signs in on the dashboard and gets a session cookie. Every endpoint accepts either.

Interactive docs (/docs) are off unless SCANNER_PUBLIC_DOCS=1 or `serve --docs`.
"""
from __future__ import annotations

import logging
import math
import mimetypes
import secrets
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, Optional
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import yaml
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, func, insert, or_, select, update

from . import auth as authlib
from . import audit, buildinfo, effective_deadline, lead_link, timing
from .bidcall import apply_annotation, apply_opportunity
from . import samcalls
from .config import load_profiles, settings
from .db import (
    annotations, as_utc, document_checks, engine, feedback, init_db, jev_assessments, notice_linecard_tags, notice_aliases,
    notice_documents, notification_failures, notifications,
    opportunities, opportunity_versions, proposal_reviews, proposals, runs, score_history,
    rejections, scores, user_visits, utcnow, notice_watch, watch_events,
)
from .erate import backfill as erate_backfill

# Julio's pass. Distinct from scores.rejected_by, which is the scorer's automatic drop.
MANUAL_REJECTIONS = ("not_interested", "no_bid", "lost", "not_useful")

STATIC_DIR = Path(__file__).resolve().parent / "static"
# Windows' registry can map .js to text/plain, which breaks ES modules.
for _type, _ext in (("text/javascript", ".js"), ("text/css", ".css"), ("image/svg+xml", ".svg"),
                    ("application/manifest+json", ".webmanifest"), ("image/png", ".png")):
    mimetypes.add_type(_type, _ext)


@asynccontextmanager
async def _lifespan(_app):
    init_db()
    try:
        from .credentials import owner_names
        owner_names()          # load the names now, so the first burst of requests doesn't have to
    except Exception:
        log.warning("could not load the owner names at startup; the first request will", exc_info=True)
    yield


app = FastAPI(
    title="Opportunity Scanner",
    version="1.1",
    description="SAM.gov set-aside opportunities, scored per business profile.",
    lifespan=_lifespan,
    docs_url="/docs" if settings.public_docs else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.public_docs else None,
)

CSP = ("default-src 'self'; script-src 'self'; "
       "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
       "manifest-src 'self'; worker-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
       "form-action 'self'; object-src 'none'")


app.add_middleware(audit.AuditMiddleware)


@app.middleware("http")
async def _timing(request: Request, call_next):
    """Dec 26: time every API request (see scanner/timing.py)."""
    path = request.url.path
    if timing.skip(path):
        return await call_next(request)
    started = timing.now()
    resp = await call_next(request)
    ms = (timing.now() - started) * 1000
    timing.record(timing.route_name(request.method, request.scope, path), ms, resp.status_code)
    resp.headers["Server-Timing"] = f"app;dur={ms:.0f}"
    return resp


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    resp = await call_next(request)
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "no-referrer")
    h.setdefault("X-Frame-Options", "DENY")
    path = request.url.path
    if path.startswith("/app") or path == "/":
        h.setdefault("Content-Security-Policy", CSP)
        h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        h.setdefault("Cache-Control", "no-cache")
    elif path != "/docs":   # the Swagger page loads its own CDN assets
        h.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        h.setdefault("Cache-Control", "no-store")
    return resp


# ------------------------------------------------------------------ auth ---

@dataclass
class Who:
    name: str
    kind: Literal["bot", "human", "local", "owner", "member"]
    role: Optional[str] = None          # a team profile's role (scanner/profiles.py): viewer | member | admin

    @property
    def is_root(self) -> bool:
        """Julio himself: the dashboard user, an owner token, or local dev. Only root
        manages team profiles, and no profile can change root (Dec 26)."""
        return self.kind in ("human", "owner", "local")

    @property
    def is_owner(self) -> bool:
        """Julio's powers on contracts: root, or a team profile Julio made an admin."""
        return self.is_root or (self.kind == "member" and self.role == "admin")


_EPHEMERAL_SECRET = secrets.token_urlsafe(32)
limiter = authlib.LoginLimiter()


def _secret() -> str:
    # Without SCANNER_SESSION_SECRET sessions still work but end on restart.
    return settings.session_secret or _EPHEMERAL_SECRET


def _session_user(request: Request) -> Optional[str]:
    who = _session_who(request)
    return who.name if who else None


def _session_who(request: Request) -> Optional[Who]:
    """The signed-in person: Julio (root) or an active team profile. A profile's
    session is tied to its own password, so a new password, disabling or removing
    it signs that person out at once."""
    token = request.cookies.get(authlib.COOKIE_NAME)
    claimed = authlib.session_claimed_user(token)
    if not claimed:
        return None
    if claimed.lower() == (settings.dashboard_user or "julio").lower():
        user = authlib.read_session(token, _secret(), settings.dashboard_password_hash)
        return Who(user, "human") if user else None
    from . import profiles
    row = profiles.signin_row(claimed)
    if row is None:
        return None
    user = authlib.read_session(token, _secret(), row.password_hash)
    return Who(user, "member", row.role) if user else None


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return False
    o = urlsplit(origin)
    if o.netloc and o.netloc == request.headers.get("host"):
        return True
    pub = urlsplit(settings.public_base_url)
    return (o.scheme, o.netloc) == (pub.scheme, pub.netloc)


def auth(request: Request, authorization: Optional[str] = Header(default=None)) -> Who:
    """A valid bearer token (bots) or a valid session cookie (the human)."""
    return _authenticate(request, authorization, touch=True)


def auth_readonly(request: Request, authorization: Optional[str] = Header(default=None)) -> Who:
    """Same as auth, but writes nothing (no credential last_used_at update)."""
    return _authenticate(request, authorization, touch=False)


def _authenticate(request: Request, authorization: Optional[str], touch: bool) -> Who:
    token = (authorization or "").removeprefix("Bearer ").strip()
    if token:
        from . import credentials
        hit = credentials.lookup(token, touch=touch)
        if hit:
            name, role = hit
            audit.set_who(request, name, "owner" if role == "owner" else "bot")
            if role != "owner" and request.method == "DELETE":
                raise HTTPException(403, "bot credentials cannot delete anything")
            if role != "owner":
                _cross_contract_read(request, name)
            return Who(name, "owner" if role == "owner" else "bot")
    person = _session_who(request)
    if person:
        audit.set_who(request, person.name, person.kind)
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
            raise HTTPException(403, "cross-site request blocked")
        if person.kind == "member":
            if request.method == "DELETE":
                raise HTTPException(403, "team profiles can't delete anything")
            if person.role == "viewer" and request.method not in ("GET", "HEAD", "OPTIONS") \
                    and request.url.path not in ("/auth/seen", "/auth/logout"):
                raise HTTPException(403, "your profile can read only; Julio can change that on Settings > Team")
        return person
    if settings.dev_open and not settings.api_tokens and not settings.dashboard_password_hash:
        audit.set_who(request, "local", "local")
        return Who("local", "local")      # local dev, opened on purpose with SCANNER_DEV_OPEN=1
    if not settings.dashboard_password_hash and not token:
        # Fail closed: a missing password line must never open the dashboard.
        raise HTTPException(401, "Dashboard login is not set up. Run: python -m scanner dashboard-password")
    raise HTTPException(401, "invalid or missing bearer token")


def _cross_contract_read(request: Request, bot: str) -> None:
    """Dec 26, Julio: a bot reads one contract at a time, except a short, named list
    of read-only jobs that look across contracts (the brief, Penny's money summary).
    A bot GET that names no record is a cross-contract read: it gets an audit_log row
    (event "READ <route>", allowed or not on the list). With
    SCANNER_BOT_CROSS_READS=block, one that isn't on the list is refused."""
    if request.method not in ("GET", "HEAD") or request.path_params:
        return
    route = getattr(request.scope.get("route"), "path", None) or request.url.path
    allowed = route in settings.bot_cross_read_paths
    blocked = settings.bot_cross_reads == "block" and not allowed
    audit.write(dict(
        at=utcnow(), actor=bot[:64], actor_kind="bot", event=f"READ {route}"[:255], method=request.method,
        path=request.url.path[:1024], status=403 if blocked else 200,
        error=None if allowed else "cross-contract read not on SCANNER_BOT_CROSS_READ_PATHS",
        source_ip=request.client.host if request.client else None,
        user_agent=(request.headers.get("user-agent") or "")[:255] or None,
        request={"query": dict(request.query_params)} if request.query_params else None))
    if blocked:
        raise HTTPException(403, f"{route} reads across contracts and isn't on this bot's read list. "
                                 "Read one contract at /opportunities/{notice_id}/..., or ask Julio to add it.")


def caller(who: Who = Depends(auth)) -> str:
    return who.name


def owner(who: Who = Depends(auth)) -> Who:
    """Julio only (dashboard login or an owner token). Bots get a 403."""
    if not who.is_owner:
        raise HTTPException(403, "only Julio can do this; bots may propose (see docs/bots.md)")
    return who


def owner_or_answerer(who: Who = Depends(auth)) -> Who:
    """Julio, or a bot in SCANNER_BOT_ANSWERERS (Geoffrey) answering a question on his
    say-so. Only for POST /facts/{fact_id}/answer; every other decision stays owner/human."""
    if not (who.is_owner or (who.kind == "bot" and who.name.lower() in settings.bot_answerers)):
        raise HTTPException(403, "only Julio can do this; bots may propose (see docs/bots.md)")
    return who


def human(who: Who = Depends(auth)) -> Who:
    """A signed-in person who decides: Julio, or a team profile he made an admin."""
    if not (who.kind == "human" or (who.kind == "member" and who.role == "admin")):
        raise HTTPException(403, "only a signed-in person can do this (bots may propose, not decide)")
    return who


def _client_ip(request: Request) -> str:
    # The api only listens on 127.0.0.1 behind Tailscale Funnel; the proxy's own
    # entry is the last one in X-Forwarded-For.
    xff = request.headers.get("x-forwarded-for", "")
    if xff.strip():
        return xff.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


class LoginIn(BaseModel):
    password: str = Field(max_length=1024)
    username: Optional[str] = Field(default=None, max_length=64, description="leave out for Julio")


@app.post("/auth/login")
def login(body: LoginIn, request: Request, response: Response) -> dict:
    if request.headers.get("origin") and not _same_origin(request):
        raise HTTPException(403, "cross-site request blocked")
    if not settings.dashboard_password_hash:
        raise HTTPException(503, "Dashboard password not set up yet. Run: python -m scanner dashboard-password")
    key = _client_ip(request)
    wait = limiter.blocked(key)
    if wait:
        raise HTTPException(429, f"Too many wrong passwords. Try again in {math.ceil(wait / 60)} min.",
                            headers={"Retry-After": str(wait)})
    root_user = (settings.dashboard_user or "julio").lower()
    name = (body.username or "").strip().lower() or root_user
    if name == root_user:
        good, pw_hash, kind, role = (authlib.verify_password(body.password, settings.dashboard_password_hash),
                                     settings.dashboard_password_hash, "human", None)
    else:
        from . import profiles
        row = profiles.signin_row(name)
        # The same answer for a wrong name, a disabled profile and a wrong password.
        good = bool(row) and authlib.verify_password(body.password, row.password_hash)
        pw_hash, kind, role = (row.password_hash if row else ""), "member", (row.role if row else None)
    if not good:
        limiter.fail(key)
        raise HTTPException(401, "Wrong password.")
    limiter.reset(key)
    audit.set_who(request, name, kind)       # a wrong password stays anonymous
    if kind == "member":
        from . import profiles
        profiles.touch_login(name)
    token = authlib.make_session(name, _secret(), pw_hash)
    response.set_cookie(authlib.COOKIE_NAME, token, max_age=authlib.SESSION_DAYS * 86400, path="/",
                        httponly=True, secure=True, samesite="strict")
    return {"ok": True, "user": name, "role": role or "root"}


@app.post("/auth/logout")
def logout(request: Request, response: Response) -> dict:
    if request.headers.get("origin") and not _same_origin(request):
        raise HTTPException(403, "cross-site request blocked")
    user = _session_user(request)
    if user:
        audit.set_who(request, user, "human")
    response.delete_cookie(authlib.COOKIE_NAME, path="/", httponly=True, secure=True, samesite="strict")
    return {"ok": True}


@app.get("/auth/me")
def me(who: Who = Depends(auth)) -> dict:
    return {"user": who.name, "kind": who.kind, "role": "root" if who.is_root else who.role,
            "manages_team": who.is_root}


# ------------------------------------------------------------- helpers ---

def _profile_id(profile: Optional[str]) -> str:
    profiles = load_profiles()
    if profile is None:
        return next(iter(profiles))
    if profile not in profiles:
        raise HTTPException(404, f"unknown profile '{profile}'")
    return profile


def _iso(v: Optional[datetime]) -> Optional[str]:
    return as_utc(v).isoformat() if v else None


def _row(r) -> dict:
    d = dict(r._mapping)
    for k, v in d.items():
        if isinstance(v, datetime):   # stored as UTC; say so explicitly
            d[k] = _iso(v)
    return d


def _opp_row(r) -> dict:
    """A whole opportunities row for the API: the effective deadline, SAM's own next to it."""
    d = effective_deadline.apply(dict(r._mapping))
    return {k: _iso(v) if isinstance(v, datetime) else v for k, v in d.items()}


def _utc_param(dt: Optional[datetime]) -> Optional[datetime]:
    """Query params without an offset are taken as UTC."""
    return as_utc(dt) if dt else None


USEFUL = ("interested", "maybe")
TZ = ZoneInfo(settings.tz)

log = logging.getLogger(__name__)

SUMMARY_COLS = [
    opportunities.c.notice_id, opportunities.c.title, opportunities.c.solicitation_number,
    opportunities.c.source,
    opportunities.c.department, opportunities.c.subtier, opportunities.c.office,
    opportunities.c.type, opportunities.c.set_aside_code, opportunities.c.naics, opportunities.c.psc,
    opportunities.c.posted_at, *effective_deadline.API_COLUMNS, opportunities.c.pop_city,
    opportunities.c.link, opportunities.c.version, opportunities.c.updated_at,
    scores.c.score, scores.c.bucket, scores.c.track, scores.c.resolved_state,
    scores.c.location_basis, scores.c.reasons, scores.c.rejected_by,
    scores.c.lane, scores.c.pursuit, scores.c.flags, scores.c.location_confidence, scores.c.location_note,
]
EXTRA_COLS = [opportunities.c.first_seen_at, opportunities.c.pop_state, opportunities.c.set_aside,
               opportunities.c.ingest_origin, opportunities.c.ingest_portal,
               opportunities.c.manual_ingest, opportunities.c.ingested_by,
               # SAM.gov cancellation & amendment sync (watcher.py); added, bots can ignore
               opportunities.c.amendment_status, opportunities.c.sam_cancelled_at, opportunities.c.sam_archived_at,
               opportunities.c.sam_cancel_reason, opportunities.c.amended_at,
               # E-Rate catch-up leads (erate/backfill.py); null on every other lead
               opportunities.c.backfill, opportunities.c.backfill_reason, opportunities.c.backfill_promoted_at,
               opportunities.c.backfill_promoted_reason]


# Labels that close a lead for the board (hide_decided). Bid, research and
# interested stay: those are still being worked.
DECIDED_LABELS = ("no_bid", "not_interested", "lost", "cancelled")


def _latest_label(pid: str, authors: Optional[set[str]] = None):
    """(subquery of latest feedback id per notice, aliased feedback table).

    With `authors`, only their feedback counts: a bot's old Bid label is not
    Julio's answer."""
    from .botmoves import counts, live
    q = select(feedback.c.notice_id, func.max(feedback.c.id).label("fid")).where(feedback.c.profile_id == pid)
    if authors:   # a bot's label on Julio's say-so counts as his (a held bot no-bid does not yet)
        q = q.where(feedback.c.author.in_(sorted(authors)) | feedback.c.on_behalf_of.in_(sorted(authors)))
        q = q.where(counts())
    else:
        q = q.where(live())
    latest = q.group_by(feedback.c.notice_id).subquery("latest_fb")
    return latest, feedback.alias("fb_label")


def _annotation_cols():
    def latest_fit(col):
        return (select(col).where(annotations.c.notice_id == opportunities.c.notice_id,
                                  annotations.c.kind == "fit_assessment")
                .order_by(annotations.c.id.desc()).limit(1)
                .correlate(opportunities).scalar_subquery())
    count = (select(func.count()).select_from(annotations)
             .where(annotations.c.notice_id == opportunities.c.notice_id)
             .correlate(opportunities).scalar_subquery())
    return [count.label("annotation_count"),
            latest_fit(annotations.c.fit_score).label("fit_score"),
            latest_fit(annotations.c.author).label("fit_author"),
            latest_fit(func.substr(annotations.c.body, 1, 400)).label("fit_body"),
            # Full text is only used to read the bid call (often past the 400-char
            # preview). apply_opportunity drops these before the response.
            latest_fit(annotations.c.body).label("_fit_body_full"),
            latest_fit(annotations.c.data).label("_fit_data"),
            # For fit_stale (an amendment after the latest fit note); dropped by _fit_stale.
            latest_fit(annotations.c.created_at).label("_fit_at"),
            latest_fit(annotations.c.notice_version).label("_fit_version")]


def _fit_stale(items: list[dict]) -> list[dict]:
    """Add fit_stale / fit_stale_why / fit_stale_since (the latest fit note was written
    before SAM's latest amendment) and sam_cancelled to opportunity list rows."""
    from .research import note_freshness, notes_amended_at
    with_note = [i["notice_id"] for i in items if i.get("_fit_at") is not None]
    amended: dict = {}
    if with_note:
        with engine.connect() as conn:
            amended = notes_amended_at(conn, with_note)
    for i in items:
        at, ver = i.pop("_fit_at", None), i.pop("_fit_version", None)
        fr = (note_freshness(ver, at, i.get("version"), amended.get(i["notice_id"])) if at is not None
              else {"stale": False, "stale_why": None, "stale_since": None})
        i.update(fit_stale=fr["stale"], fit_stale_why=fr["stale_why"], fit_stale_since=fr["stale_since"])
        if "sam_cancelled_at" in i:
            i["sam_cancelled"] = i["sam_cancelled_at"] is not None
    return items


def _notes_stale(rows: list[dict]) -> list[dict]:
    """Add stale / stale_why / stale_since to bot notes (annotations): a note written
    before SAM's latest amendment is stale; a newer note is fresh."""
    from .research import current_versions, note_freshness, notes_amended_at
    if not rows:
        return rows
    ids = {r["notice_id"] for r in rows}
    with engine.connect() as conn:
        versions, amended = current_versions(conn, ids), notes_amended_at(conn, ids)
    for r in rows:
        fr = note_freshness(r.get("notice_version"), r.get("created_at"), versions.get(r["notice_id"]),
                            amended.get(r["notice_id"]))
        r.update(stale=fr["stale"], stale_why=fr["stale_why"], stale_since=fr["stale_since"])
    return rows


# --------------------------------------------------------------- health ---

@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/app/", status_code=307)


@app.get("/app", include_in_schema=False)
def app_without_slash() -> RedirectResponse:
    # Relative, so behind a proxy prefix /scanner/app lands on /scanner/app/
    # (Starlette's own slash redirect is absolute and would drop the prefix).
    return RedirectResponse("app/", status_code=307)


@app.get("/health")
def health() -> dict:
    """Public and minimal. Full detail is at /system (signed in)."""
    s = _system()
    return {"ok": True, "status": s["status"], "last_cycle_at": s["last_cycle_at"]}


def _latest_run(conn, job: str, status: Optional[str] = None):
    q = select(runs).where(runs.c.job == job)
    if status:
        q = q.where(runs.c.status == status)
    return conn.execute(q.order_by(runs.c.started_at.desc(), runs.c.id.desc()).limit(1)).first()


def _run_dict(r) -> Optional[dict]:
    return _row(r) if r else None


def _system(now: Optional[datetime] = None) -> dict:
    from .ingest import api_budget
    now = now or datetime.now(timezone.utc)
    interval = timedelta(hours=settings.interval_hours)
    pid = next(iter(load_profiles()))
    day_ago = now - timedelta(hours=24)
    with engine.connect() as conn:
        last_cycle = _latest_run(conn, "cycle")
        last_ok = _latest_run(conn, "cycle", "ok")
        last_failed = _latest_run(conn, "cycle", "failed")
        last_bulk = _latest_run(conn, "ingest_bulk")
        last_bulk_ok = _latest_run(conn, "ingest_bulk", "ok")
        last_api = _latest_run(conn, "ingest_api")
        local_midnight = now.astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        digest_today = conn.execute(select(runs).where(
            runs.c.job == "digest", runs.c.status == "ok",
            runs.c.started_at >= local_midnight.astimezone(timezone.utc))
            .order_by(runs.c.id.desc()).limit(1)).first()
        buckets = dict(conn.execute(select(scores.c.bucket, func.count())
                                    .where(scores.c.profile_id == pid,
                                           scores.c.notice_id.notin_(erate_backfill.hidden_select()))
                                    .group_by(scores.c.bucket)).all())
        sent_24h = dict(conn.execute(select(notifications.c.channel, func.count())
                                     .where(notifications.c.sent_at >= day_ago, notifications.c.status == "sent")
                                     .group_by(notifications.c.channel)).all())
        failed_24h = dict(conn.execute(select(notification_failures.c.channel, func.count())
                                       .where(notification_failures.c.failed_at >= day_ago)
                                       .group_by(notification_failures.c.channel)).all())
        total = conn.execute(select(func.count()).select_from(opportunities)
                             .where(erate_backfill.visible_clause())).scalar() or 0
        backfill_counts = erate_backfill.counts(conn)
        best_week = conn.execute(
            select(opportunities.c.notice_id, opportunities.c.title, scores.c.score, scores.c.bucket)
            .join(scores, and_(scores.c.notice_id == opportunities.c.notice_id, scores.c.profile_id == pid))
            .where(erate_backfill.NEW_SINCE >= now - timedelta(days=7), erate_backfill.visible_clause())
            .order_by(scores.c.score.desc()).limit(1)).first()

    # Before cycle logging existed only the ingest runs were recorded; use them
    # so a fresh deploy doesn't show "down" until its first cycle finishes.
    legacy = last_cycle is None
    if legacy:
        ok_ref = last_bulk if last_bulk is not None and last_bulk.status in ("ok", "skipped") else None
    else:
        ok_ref = last_ok
    last_ok_at = as_utc(ok_ref.started_at) if ok_ref is not None else None
    ref = last_cycle if last_cycle is not None else last_bulk
    last_cycle_at = as_utc(ref.started_at) if ref is not None else None
    last_cycle_end = as_utc(ref.finished_at or ref.started_at) if ref is not None else None

    problems: list[str] = []
    failed_alerts = sum(failed_24h.values())
    if last_ok_at is None or now - last_ok_at > 2 * interval:
        status = "down"
        if last_ok_at is None:
            problems.append("No scan has finished yet. If this lasts more than an hour, check that the "
                            "worker is running on pardo-cloud-lab.")
        else:
            hours = (now - last_ok_at).total_seconds() / 3600
            message = f"No successful scan for {hours:.0f} hours. "
            # A bulk check is evidence of activity, not proof that the worker
            # is still running. Keep the outage visible until a cycle succeeds.
            bulk_end = as_utc(last_bulk.finished_at) if last_bulk is not None and last_bulk.finished_at else None
            if (bulk_end and last_bulk.status in ("ok", "skipped") and bulk_end > last_cycle_end
                    and timedelta(0) <= now - bulk_end < timedelta(hours=1)):
                minutes = int((now - bulk_end).total_seconds() / 60)
                message += (f"The latest SAM.gov file check finished {minutes} min ago. "
                            "No full scan has finished since that check.")
            else:
                message += "Is the laptop on? Check pardo-cloud-lab in Tailscale."
            problems.append(message)
    else:
        status = "ok"
    if last_cycle is not None and last_cycle.status == "failed":
        status = "degraded" if status == "ok" else status
        err = (last_cycle.stats or {}).get("error", "unknown error")
        problems.append(f"The last scan failed: {err}. The next scan will try again.")
    if failed_alerts:
        status = "degraded" if status == "ok" else status
        problems.append(f"{failed_alerts} alert{'s' if failed_alerts != 1 else ''} failed to send in the "
                        "last 24 hours. Failed alerts are retried at the next scan.")

    # Problems the worker's health checks found (scanner.health). Scan and
    # alert failures are already described above in more detail.
    from . import health
    health_open = health.open_problems()
    for ev in health_open:
        if ev["check"] in ("cycle_failing", "alerts_failing"):
            continue
        status = "degraded" if status == "ok" else status
        problems.append(f"{ev['title']}: {ev['detail']}")
    last_backup = health.last_run("backup")
    last_backup_ok = health.last_run("backup", "ok")
    last_restore_test = health.last_run("restore_test")

    next_cycle = (last_cycle_end + interval) if last_cycle_end else None
    local_now = now.astimezone(TZ)
    today_digest = local_now.replace(hour=settings.digest_hour, minute=0, second=0, microsecond=0)
    if digest_today is not None:
        next_digest = today_digest + timedelta(days=1)
    elif local_now < today_digest:
        next_digest = today_digest
    else:
        next_digest = local_now          # due now: runs at the worker's next check

    # ---- GPR source ----
    try:
        from .gpr_run import system_status as _gpr_status
        gpr_status = _gpr_status(now)
    except Exception as e:  # GPR must never break /system
        gpr_status = {"enabled": None, "problem": f"GPR status unavailable ({type(e).__name__})"}
    if gpr_status.get("problem"):
        status = "degraded" if status == "ok" else status
        problems.append(gpr_status["problem"])
    # ---- end GPR ----
    # ---- Public NC / FL / PA / VA listings ----
    try:
        from .sled.schedule import system_status as _sled_status
        sled_status = _sled_status(now)
    except Exception as e:  # the state listings must never break /system
        sled_status = {"enabled": None, "problem": f"Public state listing status unavailable ({type(e).__name__})"}
    if sled_status.get("problem"):
        status = "degraded" if status == "ok" else status
        problems.append(sled_status["problem"])
    # ---- end public state listings ----

    budget = api_budget()
    budget["last_call"] = _iso(budget["last_call"])
    bulk_stats = (last_bulk.stats or {}) if last_bulk is not None else {}
    scan = health.scan_health(pid, now)
    return {
        "status": status,
        "problems": problems,
        "now": now.isoformat(),
        "profile": pid,
        "legacy_runs_only": legacy,
        "last_cycle_at": _iso(last_cycle_at),
        "last_cycle": _run_dict(last_cycle),
        "last_successful_cycle": _run_dict(last_ok),
        "last_failed_cycle": _run_dict(last_failed),
        "last_ingest_bulk": _run_dict(last_bulk),
        "sam_file_changed": (last_bulk is not None and last_bulk.status == "ok"),
        "sam_file_last_new_at": _iso(last_bulk_ok.started_at) if last_bulk_ok else None,
        "sam_file_skip_reason": bulk_stats.get("reason"),
        "last_ingest_api": _run_dict(last_api),
        "api_budget": budget,
        "sam_key": scan["sam_key"],
        "keyed_calls": scan["keyed_calls"],
        "keyless_calls": scan["keyless_calls"],
        "amendment_unknown": scan["amendment_unknown"],
        "csv": scan["csv"],
        "csv_ingested_at": scan["csv_ingested_at"],
        "tallies": scan["tallies"],
        "scan_warnings": scan["warnings"],
        "watch": scan["watch"],
        "site_visits": _site_visits(),
        "digest_sent_today": digest_today is not None,
        "digest_sent_at": _iso(digest_today.finished_at) if digest_today else None,
        "next_cycle_at": _iso(next_cycle),
        "next_digest_at": next_digest.astimezone(timezone.utc).isoformat(),
        "interval_hours": settings.interval_hours,
        "digest_hour": settings.digest_hour,
        "timezone": settings.tz,
        "buckets": {b: buckets.get(b, 0) for b in ("interested", "maybe", "not_useful")},
        "total_notices": total,
        # E-Rate catch-up leads: waiting (left out of every count here) and promoted
        "erate_backfill": backfill_counts,
        "best_this_week": _row(best_week) if best_week else None,
        "health_events": health_open,
        "backup": {"last": last_backup, "last_ok": last_backup_ok, "last_restore_test": last_restore_test},
        "heartbeat_configured": bool(settings.heartbeat_url),
        "alerts_24h": {"sent": sum(sent_24h.values()), "failed": failed_alerts,
                       "sent_by_channel": sent_24h, "failed_by_channel": failed_24h},
        "gpr": gpr_status,
        "sled": sled_status,
        # Which commit is running (scanner/buildinfo.py; ops/stamp-build.sh writes it).
        "build": buildinfo.get(),
    }


@app.get("/system")
def system(who: str = Depends(caller)) -> dict:
    return _system()


# ------------------------------------------------------------- activity ---

VISIT_GAP = timedelta(minutes=30)


def _visit_since(conn, user: str, now: datetime) -> Optional[datetime]:
    row = conn.execute(select(user_visits).where(user_visits.c.user == user)).first()
    if not row:
        return None
    last = as_utc(row.last_seen_at)
    # Still inside the same visit: keep measuring from the visit before it.
    return as_utc(row.prev_seen_at) if now - last < VISIT_GAP else last


@app.post("/auth/seen")
def mark_seen(who: Who = Depends(auth)) -> dict:
    """The Brief calls this after loading, to move "since your last visit"."""
    if who.kind not in ("human", "member"):
        raise HTTPException(403, "only a signed-in person can do this (bots may propose, not decide)")
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        row = conn.execute(select(user_visits).where(user_visits.c.user == who.name)).first()
        if not row:
            conn.execute(insert(user_visits).values(user=who.name, last_seen_at=now, prev_seen_at=None))
        elif now - as_utc(row.last_seen_at) >= VISIT_GAP:
            conn.execute(update(user_visits).where(user_visits.c.user == who.name)
                         .values(prev_seen_at=row.last_seen_at, last_seen_at=now))
        else:
            conn.execute(update(user_visits).where(user_visits.c.user == who.name).values(last_seen_at=now))
    return {"ok": True, "seen_at": now.isoformat()}


def _fmt_local(dt: datetime) -> str:
    d = as_utc(dt).astimezone(TZ)
    return f"{d:%b} {d.day} {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"


FIELD_LABELS = {"title": "title", "type": "notice type", "set_aside_code": "set-aside",
                "response_deadline": "deadline", "naics": "NAICS", "psc": "PSC",
                "pop_state": "place-of-performance state", "pop_city": "place-of-performance city",
                "description": "description", "active": "active flag"}


def _snapshot_of(opp: dict) -> dict:
    from .ingest import HASH_FIELDS
    out = {}
    for f in HASH_FIELDS:
        v = opp.get(f)
        if f == "response_deadline" and "raw_response_deadline" in opp:
            v = opp["raw_response_deadline"]     # history compares what SAM said, not the corrected year
        out[f] = _iso(v) if isinstance(v, datetime) else v
    return out


def _diff(old: dict, new: dict) -> list[dict]:
    changes = []
    for f, label in FIELD_LABELS.items():
        a, b = old.get(f), new.get(f)
        if f == "response_deadline":
            a = _iso(datetime.fromisoformat(a)) if a else None
            b = _iso(datetime.fromisoformat(b)) if b else None
        if (a or None) == (b or None):
            continue
        if f == "description":
            changes.append({"field": f, "label": label, "summary": "description changed"})
        elif f == "response_deadline":
            fa = _fmt_local(datetime.fromisoformat(a)) if a else "none"
            fb = _fmt_local(datetime.fromisoformat(b)) if b else "none"
            changes.append({"field": f, "label": label, "from": a, "to": b,
                            "summary": f"deadline moved {fa} → {fb}"})
        else:
            changes.append({"field": f, "label": label, "from": a, "to": b,
                            "summary": f"{label} changed: {a or 'none'} → {b or 'none'}"})
    return changes


def _versions(conn, opp: dict) -> list[dict]:
    """Version history, newest first, each with what changed from the one before."""
    snaps = conn.execute(select(opportunity_versions)
                         .where(opportunity_versions.c.notice_id == opp["notice_id"])
                         .order_by(opportunity_versions.c.version, opportunity_versions.c.id)).all()
    states = [(s.version, as_utc(s.captured_at), s.snapshot or {}) for s in snaps]
    states.append((opp["version"], as_utc(opp["updated_at"]), _snapshot_of(opp)))
    out = []
    for i, (ver, _, snap) in enumerate(states):
        if i == 0:
            out.append({"version": ver, "seen_at": _iso(opp["first_seen_at"]) if ver == 1 else None,
                        "changes": [], "summary": "first seen" if ver == 1 else "earliest version on record"})
            continue
        changes = _diff(states[i - 1][2], snap)
        # A snapshot is captured at the moment the next version overwrote it.
        out.append({"version": ver, "seen_at": _iso(states[i - 1][1]),
                    "changes": changes,
                    "summary": ", ".join(c["summary"] for c in changes) or "minor change"})
    if not snaps and opp["version"] > 1:
        out[0]["summary"] = "amended before history was kept"
    return list(reversed(out))


def _amend_summary(conn, opp: dict) -> str:
    v = _versions(conn, opp)
    return v[0]["summary"] if v else ""


DUE_LABELS = ("bid", "interested", "research")   # the Pursuing and Interested tabs


@app.get("/activity")
def activity(since: Optional[datetime] = None, profile: Optional[str] = None,
             who: Who = Depends(auth)) -> dict:
    """Everything that happened since `since` (default: your last visit, else 24 h)."""
    pid = _profile_id(profile)
    now = datetime.now(timezone.utc)
    source = "param"
    with engine.connect() as conn:
        if since is None:
            since = _visit_since(conn, who.name, now) if who.kind in ("human", "member") else None
            source = "last_visit" if since else "default"
            since = since or now - timedelta(hours=24)
        since = as_utc(since)
        cyc = conn.execute(select(runs).where(runs.c.started_at >= since)
                           .order_by(runs.c.started_at.desc(), runs.c.id.desc()).limit(300)).all()
        cols = SUMMARY_COLS + EXTRA_COLS
        join = scores.join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
        new = conn.execute(select(*cols).select_from(join).where(
            scores.c.profile_id == pid, scores.c.bucket.in_(USEFUL),
            erate_backfill.visible_clause(), erate_backfill.NEW_SINCE >= since)
            .order_by(scores.c.score.desc()).limit(200)).all()
        amended_rows = conn.execute(select(*cols, opportunities.c.description, opportunities.c.active).select_from(join).where(
            scores.c.profile_id == pid, scores.c.bucket.in_(USEFUL), opportunities.c.version > 1,
            opportunities.c.updated_at >= since, erate_backfill.NEW_SINCE < since,
            erate_backfill.visible_clause())
            .order_by(scores.c.score.desc()).limit(200)).all()
        amended = []
        for r in amended_rows:
            d = dict(r._mapping)
            summary = _amend_summary(conn, d)
            d.pop("description", None)
            d.pop("active", None)
            item = {k: (_iso(v) if isinstance(v, datetime) else v) for k, v in d.items()}
            item["change_summary"] = summary
            amended.append(item)
        lead_link.attach(amended, conn)
        dropped_rows = conn.execute(
            select(score_history, opportunities.c.title, *effective_deadline.API_COLUMNS,
                   scores.c.pursuit)
            .join(opportunities, opportunities.c.notice_id == score_history.c.notice_id)
            .join(scores, and_(scores.c.notice_id == score_history.c.notice_id,
                               scores.c.profile_id == score_history.c.profile_id))
            .where(score_history.c.profile_id == pid, score_history.c.scored_at >= since,
                   score_history.c.prev_bucket.in_(USEFUL), score_history.c.bucket == "not_useful",
                   erate_backfill.visible_clause())
            .order_by(score_history.c.id.desc()).limit(200)).all()
        seen, dropped = set(), []
        for r in dropped_rows:
            if r.notice_id not in seen:
                seen.add(r.notice_id)
                dropped.append(_row(r))
        title_of = opportunities.c.title.label("title")
        sent = conn.execute(select(notifications, title_of)
                            .join(opportunities, opportunities.c.notice_id == notifications.c.notice_id, isouter=True)
                            .where(notifications.c.sent_at >= since)
                            .order_by(notifications.c.id.desc()).limit(300)).all()
        failed = conn.execute(select(notification_failures, title_of)
                              .join(opportunities, opportunities.c.notice_id == notification_failures.c.notice_id,
                                    isouter=True)
                              .where(notification_failures.c.failed_at >= since)
                              .order_by(notification_failures.c.id.desc()).limit(300)).all()
        fb = conn.execute(select(feedback, title_of)
                          .join(opportunities, opportunities.c.notice_id == feedback.c.notice_id)
                          .where(feedback.c.created_at >= since).order_by(feedback.c.id.desc()).limit(300)).all()
        an = conn.execute(select(annotations, title_of)
                          .join(opportunities, opportunities.c.notice_id == annotations.c.notice_id)
                          .where(annotations.c.created_at >= since)
                          .order_by(annotations.c.id.desc()).limit(300)).all()
        props = conn.execute(select(proposals).where(proposals.c.created_at >= since)
                             .order_by(proposals.c.id.desc()).limit(100)).all()
        reviews = conn.execute(select(proposal_reviews).where(proposal_reviews.c.decided_at >= since)
                               .order_by(proposal_reviews.c.id.desc()).limit(100)).all()
        # Morning KPI counts are bids only. The match lists returned below stay
        # complete, including capture leads, so the activity log still shows them.
        bids_only = or_(scores.c.pursuit.is_(None), scores.c.pursuit != "capture")
        # Dec 24: "Due in 7 days" counts only the leads you chose, the ones on the
        # Pursuing and Interested tabs (live label bid, interested or research),
        # not every scored match. It was 68 when you had 27 chosen leads in all.
        from .gate import _latest_labels
        hidden = erate_backfill.hidden_ids(conn)
        chosen = [n for n, lab in _latest_labels(conn, pid).items() if lab in DUE_LABELS and n not in hidden]
        # Dec 24: Amended and "dropped off" count only those chosen leads too. An
        # amendment matters on a bid you are chasing, whatever its score bucket.
        amended_mine = 0
        if chosen:
            amended_mine = conn.execute(select(func.count()).select_from(join).where(
                scores.c.profile_id == pid, bids_only, opportunities.c.notice_id.in_(chosen),
                opportunities.c.version > 1, opportunities.c.updated_at >= since,
                opportunities.c.first_seen_at < since)).scalar() or 0
        chosen_set = set(chosen)
        due_soon = 0
        if chosen:
            due_soon = conn.execute(select(func.count()).select_from(join).where(
                scores.c.profile_id == pid, bids_only, opportunities.c.notice_id.in_(chosen),
                opportunities.c.sam_cancelled_at.is_(None),
                effective_deadline.DUE >= now,
                effective_deadline.DUE <= now + timedelta(days=7))).scalar() or 0

    cycles = [_row(r) for r in cyc]
    new_items = lead_link.attach([_row(r) for r in new])

    def _bid(row: dict) -> bool:
        return row.get("pursuit") != "capture"

    return {
        "since": since.isoformat(), "since_source": source, "now": now.isoformat(), "profile": pid,
        "summary": {
            "cycles": sum(1 for c in cycles if c["job"] == "cycle"),
            "cycles_failed": sum(1 for c in cycles if c["job"] == "cycle" and c["status"] == "failed"),
            "new_interested": sum(1 for r in new_items if r["bucket"] == "interested" and _bid(r)),
            "new_maybe": sum(1 for r in new_items if r["bucket"] == "maybe" and _bid(r)),
            "amended": amended_mine,
            "dropped": sum(1 for d in dropped if _bid(d) and d["notice_id"] in chosen_set),
            "due_7_days": due_soon,
            "emails_sent": sum(1 for r in sent if r.channel in ("email", "digest")),
            "webhooks_sent": sum(1 for r in sent if r.channel == "webhook" and r.status == "sent"),
            "alerts_failed": len(failed), "feedback": len(fb), "annotations": len(an),
            "proposals": len(props),
        },
        "runs": cycles,
        "new_matches": new_items,
        "amended_matches": amended,
        "dropped_matches": dropped,
        "notifications": {"sent": [_row(r) for r in sent], "failed": [_row(r) for r in failed]},
        "feedback": [_row(r) for r in fb],
        "annotations": _notes_stale([apply_annotation(_row(r)) for r in an]),
        "proposals": [_row(r) for r in props],
        "proposal_reviews": [_row(r) for r in reviews],
    }


@app.get("/runs")
def list_runs(job: Optional[str] = None, status: Optional[str] = None,
              since: Optional[datetime] = None, until: Optional[datetime] = None,
              limit: int = Query(default=50, le=500), who: str = Depends(caller)) -> list[dict]:
    q = select(runs)
    if job:
        q = q.where(runs.c.job == job)
    if status:
        q = q.where(runs.c.status == status)
    if since:
        q = q.where(runs.c.started_at >= _utc_param(since))
    if until:
        q = q.where(runs.c.started_at <= _utc_param(until))
    with engine.connect() as conn:
        return [_row(r) for r in conn.execute(q.order_by(runs.c.started_at.desc(), runs.c.id.desc()).limit(limit))]


@app.get("/notifications")
def list_notifications(since: Optional[datetime] = None, until: Optional[datetime] = None,
                       notice_id: Optional[str] = None,
                       channel: Optional[Literal["email", "webhook", "digest"]] = None,
                       status: Optional[Literal["sent", "failed"]] = None,
                       limit: int = Query(default=200, le=1000), who: str = Depends(caller)) -> list[dict]:
    """Every alert: sent ones (notifications) and failed attempts (retried later)."""
    title_of = opportunities.c.title.label("title")
    out: list[dict] = []
    with engine.connect() as conn:
        if status in (None, "sent"):
            q = (select(notifications, title_of)
                 .join(opportunities, opportunities.c.notice_id == notifications.c.notice_id, isouter=True))
            for col, val in ((notifications.c.notice_id, notice_id), (notifications.c.channel, channel)):
                if val:
                    q = q.where(col == val)
            if since:
                q = q.where(notifications.c.sent_at >= _utc_param(since))
            if until:
                q = q.where(notifications.c.sent_at <= _utc_param(until))
            out += [{**_row(r), "at": _iso(r.sent_at)} for r in
                    conn.execute(q.order_by(notifications.c.id.desc()).limit(limit))]
        if status in (None, "failed"):
            f = notification_failures
            q = select(f, title_of).join(opportunities, opportunities.c.notice_id == f.c.notice_id, isouter=True)
            for col, val in ((f.c.notice_id, notice_id), (f.c.channel, channel)):
                if val:
                    q = q.where(col == val)
            if since:
                q = q.where(f.c.failed_at >= _utc_param(since))
            if until:
                q = q.where(f.c.failed_at <= _utc_param(until))
            out += [{**_row(r), "status": "failed", "at": _iso(r.failed_at)} for r in
                    conn.execute(q.order_by(f.c.id.desc()).limit(limit))]
    out.sort(key=lambda d: d["at"] or "", reverse=True)
    return out[:limit]


# -------------------------------------------------------- opportunities ---

def _board_item(row):
    from .fast_win import enrich
    item = _row(row)
    enrich(item, item.get("flags"))
    item.pop("raw_json", None)
    return apply_opportunity(item)


# Statuses that keep a lead in the default lists whatever its score or SAM date says:
# someone chose it (BidSculper's note, Dec 2026). The same labels the scorer never
# rejects on judgement (Dec 24), so a lead you chose is never scored out of a list
# that would then pin it back.
from .scoring import KEEP_LABELS as PINNED_LABELS  # noqa: E402


@app.get("/opportunities")
def list_opportunities(
    fast_win: Optional[bool] = None,
    max_value: Optional[float] = None,
    who: str = Depends(caller),
    profile: Optional[str] = None,
    bucket: Optional[list[Literal["interested", "maybe", "not_useful"]]] = Query(default=None),
    track: Optional[str] = None,
    lane: Optional[list[str]] = Query(default=None, description="lanes, e.g. B or A* (profile intake.lanes)"),
    pursuit: Optional[Literal["bid", "capture"]] = Query(
        default=None, description="capture = Sources Sought/Presolicitation leads (not a bid yet)"),
    state: Optional[str] = None,
    min_score: float = 0,
    q: Optional[str] = Query(default=None, description="text search in title/description"),
    updated_since: Optional[datetime] = None,
    open_only: bool = True,
    include_description: bool = False,
    set_aside: Optional[list[str]] = Query(default=None, description="set-aside codes, e.g. SDVOSBC"),
    due_within_days: Optional[int] = Query(default=None, ge=0, le=3650),
    sort: Literal["score", "deadline", "posted", "updated", "jev"] = "score",
    labels: Optional[list[str]] = Query(default=None, description="latest feedback label, e.g. bid"),
    exclude_labels: Optional[list[str]] = Query(default=None, description="hide notices whose latest label is one of these, e.g. no_bid"),
    also_labels: Optional[list[str]] = Query(
        default=None, description="also list notices whose latest label is one of these, whatever their bucket, e.g. bid"),
    rejected: bool = Query(default=False, description="Julio's manual rejections only (every one, including closed)"),
    mine: bool = Query(default=False, description="labels mean the signed-in person's own answers; bot labels are ignored"),
    unanswered: bool = Query(default=False, description="only notices with no label yet (with mine: none of his own)"),
    linecard_match: Optional[bool] = Query(default=None, description="only notices matching (or not matching) the TD SYNNEX line card"),
    has_gap: Optional[bool] = Query(default=None, description="only notices flagging a known non-line-card OEM gap (e.g. Zebra, Bogen)"),
    credit_fit: Optional[Literal["fits", "borderline", "over", "unknown"]] = Query(default=None, description="$25K TD SYNNEX credit fit status"),
    line_card_tier: Optional[Literal["direct", "shared", "none"]] = Query(
        default=None,
        description="TD SYNNEX March 2026 tier: direct, shared (Shared/DLT), or none"),
    nmr_sweet_spot: bool = Query(
        default=False,
        description="1: only Total Small Business hardware under the $350,000 SAT (13 CFR 121.406(d))"),
    has_traps: bool = Query(
        default=False,
        description="1: only notices with an E-Rate, passed mandatory pre-bid, or bond trap. Off by default."),
    exclude_traps: bool = Query(
        default=False,
        description="1: hide notices that have a trap. Off by default, so nothing is hidden unless asked."),
    limit: int = Query(default=50, le=500),
    offset: int = 0,
    sam_cancelled: Optional[bool] = Query(
        default=None, description="true: only notices cancelled on SAM.gov; false: leave them out"),
    keep_pinned: bool = Query(
        default=False, description="true: also list leads whose status is bid or research whatever their "
                                   "bucket or SAM date (tracked by hand). The dashboard's lists send it"),
    brief_pursuit: bool = False,
    hide_decided: bool = Query(
        default=False, description="true: leave out leads anyone already decided against (no-bid, not "
                                   "interested, lost, cancelled), a bot's no-bid once its hold is over "
                                   "included. Off by default (bots see everything); the dashboard sends it"),
    notice_id: Optional[str] = Query(
        default=None, max_length=64,
        description="exact notice id (or an amendment alias). Returns only that notice, never other leads. "
                    "Unknown ids return an empty list. One lead is GET /opportunities/{notice_id}."),
    include_backfill: bool = False,         # true: also list E-Rate catch-up leads not shown yet
    backfill: Optional[Literal["only"]] = None,     # "only": just those leads
) -> dict:
    pid = _profile_id(profile)
    keep = keep_pinned is True
    # A manual rejection stays listed after the score drops and after the deadline.
    if rejected:
        bucket = ["interested", "maybe", "not_useful"]
        open_only = False
        pursuit = None
    buckets = bucket or ["interested", "maybe"]
    from .credentials import owner_names
    latest, fbl = _latest_label(pid, owner_names() if mine else None)
    latest_rej = (select(rejections.c.notice_id, func.max(rejections.c.id).label("rid"))
                  .where(rejections.c.profile_id == pid).group_by(rejections.c.notice_id).subquery("latest_rej"))
    rej = rejections.alias("rej")
    cols = (SUMMARY_COLS + EXTRA_COLS + [opportunities.c.estimated_value, opportunities.c.raw_json]
            + [fbl.c.label.label("label"), fbl.c.created_at.label("label_at"),
               fbl.c.author.label("label_author")]
            + [rej.c.reason.label("rejection_reason"), rej.c.note.label("rejection_note"),
               rej.c.author.label("rejection_author"), rej.c.created_at.label("rejection_at"),
               rej.c.notice_type.label("rejection_notice_type"), rej.c.score.label("rejection_score"),
               rej.c.profile_hash.label("rejection_profile_hash")]
            + _annotation_cols()
            + [jev_assessments.c.fit.label("jev_fit"), jev_assessments.c.flooring_main.label("jev_flooring_main"),
               jev_assessments.c.it_remote.label("jev_it_remote"), jev_assessments.c.line.label("jev_line"),
               jev_assessments.c.cots_it.label("jev_cots_it")]
            + ([opportunities.c.description] if include_description else []))
    # A notice Julio marked (e.g. Bid) stays listed even when the scorer rated it lower.
    in_bucket = scores.c.bucket.in_(buckets)
    if also_labels and not rejected:
        in_bucket = or_(in_bucket, fbl.c.label.in_(also_labels))
    # Tracked by hand (bid or research): never hidden by a low score or SAM's past date.
    pinned = fbl.c.label.in_(PINNED_LABELS) if keep and not rejected else None
    if pinned is not None:
        in_bucket = or_(in_bucket, pinned)
    conds = [scores.c.profile_id == pid, in_bucket, scores.c.score >= min_score]
    if isinstance(notice_id, str) and notice_id.strip():
        # A notice_id query used to be ignored, so the list returned unrelated leads.
        with engine.connect() as conn:
            exact = canonical_notice_id(conn, notice_id.strip())
        conds.append(opportunities.c.notice_id == (exact or "__no_such_notice__"))
        # An exact id lookup is not a board filter: keep the notice even if its
        # bucket or deadline would hide it from the default list.
        conds = [c for c in conds if c is not in_bucket]
    elif backfill == "only":
        conds.append(erate_backfill.hidden_clause())
    elif not include_backfill:
        conds.append(erate_backfill.visible_clause())
    if track:
        conds.append(scores.c.track == track)
    if lane:
        conds.append(scores.c.lane.in_(lane))
    if rejected:
        conds.append(fbl.c.label.in_(MANUAL_REJECTIONS))
    elif pursuit:
        match = scores.c.pursuit == pursuit
        if pursuit == "bid":
            # Early hard filters return before a pursuit is chosen.
            match = or_(match, scores.c.pursuit.is_(None))
        if brief_pursuit:
            # An RFQ can mention an RFI deliverable. Check both types for
            # amendments, giving explicit market research precedence.
            current = func.lower(func.trim(func.coalesce(opportunities.c.type, "")))
            base = func.lower(func.trim(func.coalesce(opportunities.c.base_type, "")))
            solicitations = ("solicitation", "combined synopsis/solicitation")
            research = ("sources sought", "presolicitation", "special notice")
            move = and_(
                scores.c.pursuit == "capture",
                func.coalesce(fbl.c.label, "").in_(("bid", "won")),
                or_(current.in_(solicitations), base.in_(solicitations)),
                current.notin_(research), base.notin_(research),
            )
            match = or_(match, move) if pursuit == "bid" else and_(match, ~move)
        conds.append(match)
    if state:
        conds.append(scores.c.resolved_state == state.upper())
    if q:
        like = f"%{q}%"
        alias_of = select(notice_aliases.c.notice_id).where(notice_aliases.c.sam_notice_id == q.strip())
        conds.append(or_(opportunities.c.title.ilike(like), opportunities.c.description.ilike(like),
                         opportunities.c.solicitation_number.ilike(like),
                         opportunities.c.notice_id == q.strip(),
                         opportunities.c.notice_id.in_(alias_of)))
    if updated_since:
        # A promoted catch-up lead is new to whoever polls, though its text did not change.
        conds.append(or_(opportunities.c.updated_at >= _utc_param(updated_since),
                         opportunities.c.backfill_promoted_at >= _utc_param(updated_since)))
    if open_only and not (isinstance(notice_id, str) and notice_id.strip()):
        conds.append(or_(effective_deadline.DUE.is_(None),
                         effective_deadline.DUE >= func.now(),
                         *((pinned,) if pinned is not None else ())))
    if set_aside:
        conds.append(opportunities.c.set_aside_code.in_([s.upper() for s in set_aside]))
    if due_within_days is not None:
        conds.append(effective_deadline.DUE <= datetime.now(timezone.utc) + timedelta(days=due_within_days))
        conds.append(effective_deadline.DUE >= datetime.now(timezone.utc))
    if labels:
        conds.append(fbl.c.label.in_(labels))
    if exclude_labels:
        conds.append(or_(fbl.c.label.is_(None), fbl.c.label.notin_(exclude_labels)))
    if unanswered:
        conds.append(fbl.c.label.is_(None))
    if hide_decided:
        # Dec 22: the board was full of leads a bot (or Julio) had already passed
        # on. "mine" lists ignore a bot's label, so check every label that counts.
        from .botmoves import counts
        last = (select(feedback.c.notice_id, func.max(feedback.c.id).label("fid"))
                .where(feedback.c.profile_id == pid, counts()).group_by(feedback.c.notice_id).subquery("last_any"))
        decided = (select(feedback.c.notice_id).join(last, last.c.fid == feedback.c.id)
                   .where(feedback.c.label.in_(DECIDED_LABELS)))
        conds.append(scores.c.notice_id.notin_(decided))
    if sam_cancelled is not None:
        conds.append(opportunities.c.sam_cancelled_at.isnot(None) if sam_cancelled
                     else opportunities.c.sam_cancelled_at.is_(None))
    joined = (scores.join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
              .outerjoin(latest, latest.c.notice_id == scores.c.notice_id)
              .outerjoin(fbl, fbl.c.id == latest.c.fid)
              .outerjoin(latest_rej, latest_rej.c.notice_id == scores.c.notice_id)
              .outerjoin(rej, rej.c.id == latest_rej.c.rid)
              .outerjoin(jev_assessments, jev_assessments.c.notice_id == scores.c.notice_id))
    dl = effective_deadline.DUE
    order = {
        "score": [scores.c.score.desc(), dl.is_(None), dl],
        "deadline": [dl.is_(None), dl, scores.c.score.desc()],
        "posted": [opportunities.c.posted_at.desc(), scores.c.score.desc()],
        "updated": [opportunities.c.updated_at.desc(), scores.c.score.desc()],
        "jev": [jev_assessments.c.fit.is_(None), jev_assessments.c.fit.desc(), scores.c.score.desc()],
    }[sort]
    from . import linecard
    if linecard_match is not None or has_gap is not None or credit_fit is not None or line_card_tier is not None:
        with engine.connect() as conn:
            cand_ids = list(conn.execute(select(scores.c.notice_id).select_from(joined).where(and_(*conds))).scalars())
        linecard.ensure_tagged(cand_ids)
        joined = joined.outerjoin(notice_linecard_tags, notice_linecard_tags.c.notice_id == scores.c.notice_id)
        if linecard_match is not None:
            conds.append(notice_linecard_tags.c.linecard_match.is_(linecard_match))
        if has_gap is not None:
            conds.append(notice_linecard_tags.c.has_gap.is_(has_gap))
        if credit_fit is not None:
            conds.append(notice_linecard_tags.c.credit_fit_status == credit_fit)
        if line_card_tier is not None:
            conds.append(notice_linecard_tags.c.line_card_tier == line_card_tier)
    if fast_win is not None or max_value is not None:
        # Decode legacy text snapshots in Python before counting and paging.
        from .fast_win import enrich
        candidates = select(opportunities.c.notice_id, opportunities.c.estimated_value,
                            opportunities.c.raw_json, scores.c.flags).select_from(joined).where(and_(*conds))
        matches = []
        with engine.connect() as conn:
            for row in conn.execute(candidates):
                item = enrich(dict(row._mapping), row.flags)
                value = item["estimated_value"]
                if fast_win is not None and item["fast_win"] != fast_win:
                    continue
                if max_value is None or (value is not None and 0 < value <= max_value):
                    matches.append(row.notice_id)
        conds.append(opportunities.c.notice_id.in_(matches))
    if nmr_sweet_spot or has_traps or exclude_traps:
        with engine.connect() as conn:
            cand_ids = list(conn.execute(select(scores.c.notice_id).select_from(joined).where(and_(*conds))).scalars())
        keep = set(cand_ids)
        if nmr_sweet_spot:
            from . import nmr
            keep &= set(nmr.sweet_spot_ids(cand_ids))
        if has_traps or exclude_traps:
            from . import traps
            flagged = set(traps.flagged_ids(cand_ids))
            if has_traps:
                keep &= flagged
            if exclude_traps:
                keep -= flagged
        # An empty IN () is not valid SQL on every engine. A sentinel matches nothing.
        conds.append(opportunities.c.notice_id.in_(sorted(keep) or ["__no_such_notice__"]))
    with engine.connect() as conn:
        total = conn.execute(select(func.count()).select_from(joined).where(and_(*conds))).scalar()
        rows = conn.execute(select(*cols).select_from(joined).where(and_(*conds))
                            .order_by(*order).limit(limit).offset(offset)).all()
    items = lead_link.attach([_board_item(r) for r in rows])
    # Pricing comps (USAspending, stored): batched for the whole page, read-only.
    from . import awards
    def _comps_page():
        with engine.connect() as c:
            return awards.comps_for(c, items, awards.COMPS_LIST)
    comps = _safe_comps(_comps_page)
    for i in items:
        i["comps"] = comps.get(i["notice_id"]) if comps is not None else awards.comps_state(
            "error", error="comps unavailable")
    lc_map = linecard.for_notices([it["notice_id"] for it in items])
    for it in items:
        it["linecard"] = lc_map.get(it["notice_id"])
    try:
        from . import sourcing
        sourcing.attach(items)
    except Exception:            # a verdict never breaks the list
        for it in items:
            it["sourcing"] = None
    from . import actions
    waiting = actions.pending_for([it["notice_id"] for it in items])
    for it in items:
        w = waiting.get(it["notice_id"]) or {"count": 0, "items": []}
        it["pending_actions_count"], it["pending_actions"] = w["count"], w["items"]
    from . import nmr, status_box, traps
    nmr.attach(items)
    traps.attach(items)
    status_box.attach(items)          # Dec 27: last action / waiting on / next step for Pursuing and Interested
    from .untrusted import label
    return label({"profile": pid, "total": total, "limit": limit, "offset": offset,
                  "items": _fit_stale(items)},
                 ("items[].erate_bom", "items[].title", "items[].description", "items[].solicitation_number", "items[].department",
                  "items[].subtier", "items[].office", "items[].fit_body", "items[].rejection_note",
                  "items[].jev_line", "items[].comps", "items[].traps[].evidence", "items[].status_box",
                  "items[].link_override_note"))


def _safe_comps(build):
    """Comps never break a list or a lead page: on any error, None."""
    try:
        return build()
    except Exception:
        log.exception("pricing comps failed")
        return None


ALL_BUCKETS = ["interested", "maybe", "not_useful"]
BID_FIELDS = ("notice_id", "title", "solicitation_number", "source", "type", "set_aside_code", "naics",
              "response_deadline", "deadline_year_corrected", "raw_response_deadline", "link", "score", "bucket",
              "track", "lane", "resolved_state",
              "label", "label_at", "label_author", "fit_score", "fit_author", "fit_bid_call",
              "sam_cancelled", "sam_cancelled_at", "fit_stale")


@app.get("/command-center")
def command_center(profile: Optional[str] = None,
                   needs_limit: int = Query(default=25, ge=1, le=100),
                   bids_limit: int = Query(default=25, ge=1, le=100),
                   research_limit: int = Query(default=10, ge=1, le=50),
                   who: Who = Depends(auth_readonly)) -> dict:
    """One strictly read-only call for a command-center page (bots or Julio):

    - `needs_julio`: pending status proposals and open questions (GET /needs-julio);
    - `active_bids`: open leads Julio marked bid (his own answer or any bot's,
      which counts as his), soonest deadline first (the dashboard's Pursuing list, open only);
    - `research`: newest award_history / awards_check / competitor / partner facts and
      the newest USAspending award lookups.

    Writes nothing, not even the credential's last-used time or a "last seen" mark."""
    from . import bidrecord
    pid = _profile_id(profile)
    bids = list_opportunities(
        who=who.name, profile=pid, bucket=ALL_BUCKETS, track=None, lane=None, pursuit=None, state=None,
        min_score=0, q=None, updated_since=None, open_only=True, include_description=False, set_aside=None,
        due_within_days=None, sort="deadline", labels=["bid"], exclude_labels=None, also_labels=None,
        rejected=False, mine=True, unanswered=False, linecard_match=None, has_gap=None, credit_fit=None,
        line_card_tier=None, nmr_sweet_spot=False, has_traps=False, exclude_traps=False,
        limit=bids_limit, offset=0, sam_cancelled=None, keep_pinned=False, notice_id=None)
    return {
        "profile": pid,
        "generated_at": utcnow().isoformat(),
        "needs_julio": bidrecord.needs_julio(limit=needs_limit),
        "active_bids": {"total": bids["total"], "limit": bids_limit,
                        "items": [{**{k: i.get(k) for k in BID_FIELDS},
                                   **{k: i[k] for k in lead_link.EXTRA_FIELDS if k in i}} for i in bids["items"]]},
        "research": {"limit": research_limit, **bidrecord.recent_research(research_limit)},
    }


def canonical_notice_id(conn, notice_id: str) -> Optional[str]:
    """Our permanent id for a SAM notice id, including an amendment's new id."""
    hit = conn.execute(select(opportunities.c.notice_id)
                       .where(opportunities.c.notice_id == notice_id)).scalar()
    if hit:
        return hit
    return conn.execute(select(notice_aliases.c.notice_id)
                        .where(notice_aliases.c.sam_notice_id == notice_id)).scalar()


@app.get("/opportunities/{notice_id}")
def get_opportunity(notice_id: str, profile: Optional[str] = None, who: str = Depends(caller)) -> dict:
    pid = _profile_id(profile)
    with engine.connect() as conn:
        requested = notice_id
        notice_id = canonical_notice_id(conn, notice_id) or notice_id
        opp = conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
        if not opp:
            raise HTTPException(404, "notice not found")
        # An id that is itself a stored notice must never resolve to a different lead.
        if opp.notice_id != requested and conn.execute(
                select(opportunities.c.notice_id).where(opportunities.c.notice_id == requested)).scalar():
            raise HTTPException(404, "notice not found")
        if opp.notice_id != notice_id:
            raise HTTPException(404, "notice not found")
        sc = conn.execute(select(scores).where(scores.c.notice_id == notice_id, scores.c.profile_id == pid)).first()
        fb = conn.execute(select(feedback).where(feedback.c.notice_id == notice_id)
                          .order_by(feedback.c.id)).all()
        from .bidrecord import julio_status
        from .botmoves import is_held
        status_now = julio_status(conn, notice_id)
        an = conn.execute(select(annotations).where(annotations.c.notice_id == notice_id)
                          .order_by(annotations.c.id)).all()
        versions = _versions(conn, dict(opp._mapping))
        hist = conn.execute(select(score_history).where(score_history.c.notice_id == notice_id,
                                                        score_history.c.profile_id == pid)
                            .order_by(score_history.c.id)).all()
    alerts = list_notifications(notice_id=notice_id, since=None, until=None, channel=None, status=None,
                                limit=200, who=who)
    docs = _documents(notice_id, include_text=False)
    with engine.connect() as conn:
        jv = conn.execute(select(jev_assessments).where(jev_assessments.c.notice_id == notice_id)).first()
    from .untrusted import label
    notes = _notes_stale([apply_annotation(_row(r)) for r in an])
    fit = next((n for n in reversed(notes) if n.get("kind") == "fit_assessment"), None)
    from .fast_win import enrich
    lead = lead_link.attach([_opp_row(opp)])[0]        # the corrected link, when someone set one
    return label({"opportunity": enrich(lead, sc.flags if sc else None), "score": _row(sc) if sc else None,
            "feedback": [{**_row(r), "held": is_held(r)} for r in fb],
            # What counts now: undone rows and a bot's rejection on hold are left out.
            "status_now": status_now,
            "annotations": notes,
            # Added: the latest fit note predates SAM's latest amendment; SAM.gov cancelled it.
            "fit_stale": bool(fit and fit["stale"]), "fit_stale_why": fit["stale_why"] if fit else None,
            "fit_stale_since": fit["stale_since"] if fit else None,
            "sam_cancelled": opp.sam_cancelled_at is not None,
            # added for the dashboard (bots can ignore these)
            "versions": versions, "score_history": [_row(r) for r in hist], "alerts": alerts,
            "documents": docs["documents"], "document_check": docs["check"],
            "jev": ({**_row(jv), "mode": ((load_profiles().get(pid) or {}).get("jev") or {}).get("mode", "shadow")}
                    if jv else None),
            "summary": _summary(notice_id),
            "awards": _awards_item(notice_id),
            "award_intel": _award_intel_item(notice_id),
            "comps": _comps_item(notice_id),
            "watch": _watch_item(notice_id),
            "gate": _gate_item(notice_id),
            "value": _value_item(notice_id),
            "linecard": _linecard_item(notice_id),
            "deadlines": _deadlines_item(notice_id),
            **_nmr_and_traps(notice_id),
            **_staged_actions(notice_id),
            **_outreach_items(notice_id)}, OPPORTUNITY_UNTRUSTED_FIELDS)


def _staged_actions(notice_id: str) -> dict:
    """Waiting on Julio for the lead page: every staged item tied to this lead (not
    archived, any status), plus how many still wait on his decision."""
    from . import actions
    items = actions.for_notice(notice_id)
    return {"staged_actions": items,
            "pending_actions_count": sum(1 for i in items if i["waiting_on_julio"])}


# Agency-written text (and things built from its attachments) on GET /opportunities/{id}.
OPPORTUNITY_UNTRUSTED_FIELDS = (
    "opportunity.erate_bom", "opportunity.title", "opportunity.description", "opportunity.solicitation_number", "opportunity.department",
    "opportunity.subtier", "opportunity.office", "opportunity.contact_name", "opportunity.contact_email",
    "opportunity.contact_phone", "opportunity.award_amount", "annotations", "versions", "documents",
    "document_check", "jev", "summary", "awards", "award_intel", "comps", "watch", "gate", "value", "deadlines", "outreach",
    "outreach_summary", "opportunity.pdf_traps_json", "opportunity.pdf_brands_json", "traps[].evidence",
    "opportunity.link_override_note")


def _outreach_items(notice_id: str) -> dict:
    """Outreach & Quotes for the lead page: `outreach` = {contacts (oldest first,
    each with `messages` oldest first), gate}; `outreach_summary` = the summary."""
    from . import outreach
    o = outreach.for_notice(notice_id)
    return {"outreach": {"contacts": o["contacts"], "gate": o["gate"]}, "outreach_summary": o["summary"]}


def _deadlines_item(notice_id: str, sync: bool = True) -> Optional[dict]:
    """Deadline ladder (Gap 7): active deadlines + history, synced on view (local, cheap)."""
    try:
        from . import deadlines
        if sync:
            cfg = next((c for c in (deadlines.config(p) for p in load_profiles().values()) if c), None)
            if cfg:
                deadlines.sync_notice(notice_id, cfg)
        return deadlines.get(notice_id)
    except Exception:
        return None


def _value_item(notice_id: str) -> Optional[dict]:
    """Contract value scoping ladder (Gap 5), computed on first view if missing."""
    try:
        from . import value
        return value.current(notice_id)
    except Exception:
        return None


def _nmr_and_traps(notice_id: str) -> dict:
    """NMR sweet spot and trap badges for one notice. Reads only; the lead is not written."""
    from . import nmr, traps
    row = nmr.for_notice(notice_id)
    return {"nmr_exempt_sweet_spot": row["nmr_exempt_sweet_spot"],
            "nmr_exempt_reason": row["nmr_exempt_reason"],
            "traps": traps.for_notice(notice_id)}


def _linecard_item(notice_id: str) -> Optional[dict]:
    """TD SYNNEX line card tags and $25K credit fit, computed on first view if
    missing, with the Dec 22 sourcing verdict as `sourcing`."""
    try:
        from . import linecard, sourcing
        lc = linecard.for_notice(notice_id, fresh=True)
    except Exception:
        return None
    try:
        lc["sourcing"] = sourcing.for_notices([notice_id], {notice_id: lc}).get(notice_id)
    except Exception:
        lc["sourcing"] = None
    return lc


def _gate_item(notice_id: str) -> Optional[dict]:
    """Solicitation-document gate (Gap 4) for one notice, or None if not evaluated."""
    try:
        from . import gate
        return gate.get(notice_id)
    except Exception:
        return None


def _site_visits() -> list[dict]:
    """Site visits / pre-bids today or within the alert window (mandatory first)."""
    try:
        from . import gate
        items = gate.upcoming_site_visits(load_profiles())
    except Exception:
        return []
    if not items:
        return []
    with engine.connect() as conn:
        titles = dict(conn.execute(select(opportunities.c.notice_id, opportunities.c.title)
                                   .where(opportunities.c.notice_id.in_([a["notice_id"] for a in items]))).all())
    return [{**a, "title": titles.get(a["notice_id"])} for a in items]


def _watch_item(notice_id: str) -> Optional[dict]:
    """The SAM amendment watcher's state for one notice (Gap 2), or None if never checked."""
    with engine.connect() as conn:
        w = conn.execute(select(notice_watch).where(notice_watch.c.notice_id == notice_id)).first()
        events = conn.execute(select(watch_events).where(watch_events.c.notice_id == notice_id)
                              .order_by(watch_events.c.id.desc()).limit(20)).all()
    if w is None and not events:
        return None
    d = _row(w) if w else {"notice_id": notice_id}
    snap = d.pop("snapshot", None) or {}
    manual_n = d.get("manual_amendment_number")
    d["amendment"] = {"number": manual_n if manual_n is not None else d.get("amendment_number"),
                      "source": "manual" if manual_n is not None else d.get("amendment_basis"),
                      "verify": bool(d.get("amendment_verify")) and manual_n is None,
                      "sam_number": d.get("amendment_number")}
    d["sam_deadline"] = snap.get("response_deadline")
    d["sam_deadline_tz"] = snap.get("response_tz")
    d["cancelled"] = bool(snap.get("cancelled"))
    d["cancel_reason"] = snap.get("cancel_reason")
    d["archived"] = bool(snap.get("archived"))
    d["attachments"] = len(snap.get("attachments") or {})
    d["versions"] = len(snap.get("version_ids") or [])
    d["events"] = [_row(e) for e in events]
    return d


@app.get("/opportunities/{notice_id}/gate")
def get_gate(notice_id: str, who: str = Depends(caller)) -> dict:
    """Solicitation-document gate: result PASS/REVIEW/FAIL, reason codes, plain-English notes,
    confidence, site visit (status/date/time), questions deadline, stated magnitude,
    Davis-Bacon / SCA, other flags, multi-trade count, and Jev's second opinion if asked."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _gate_item(notice_id)}


@app.get("/opportunities/{notice_id}/watch")
def get_watch(notice_id: str, who: str = Depends(caller)) -> dict:
    """SAM amendment/cancellation watch: status (OK | CHANGED | CANCELLED | UNKNOWN),
    amendment number (manual value wins; `verify` when only versions were counted),
    SAM's deadline, and the change log."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _watch_item(notice_id)}


@app.post("/opportunities/{notice_id}/watch/check")
def check_watch(notice_id: str, who: Who = Depends(human)) -> dict:
    """Check this notice on SAM.gov now (cancellation, amendments, attachments) instead of
    waiting for the next scan. About 3 keyless SAM calls. Only a signed-in person can ask."""
    from . import scoring, watcher
    notice_id = _require_notice(notice_id)
    profiles = load_profiles()
    stats = watcher.run(profiles, notice_ids=[notice_id])
    if stats.get("rescore"):
        scoring.score_all(profiles)
    return {"ok": True, "notice_id": notice_id,
            "result": {k: stats.get(k) for k in ("checked", "ok", "changed", "cancelled", "unknown",
                                                  "newly_cancelled", "amended", "revalidation_alerts")},
            "item": _watch_item(notice_id)}


class ManualIn(BaseModel):
    response_deadline: Optional[datetime] = None
    amendment_number: Optional[int] = Field(default=None, ge=0, le=999)
    clear: list[Literal["response_deadline", "amendment_number"]] = []


@app.put("/opportunities/{notice_id}/manual")
def set_manual(notice_id: str, body: ManualIn, who: Who = Depends(human)) -> dict:
    """Your own due date / amendment number. The watcher reports SAM's changes next
    to these and never overwrites them. Only a signed-in person can set them."""
    notice_id = _require_notice(notice_id)
    values: dict = {"manual_by": who.name, "manual_at": datetime.now(timezone.utc)}
    if body.response_deadline is not None:
        dt = body.response_deadline
        values["manual_deadline"] = (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None
                                     else dt.astimezone(timezone.utc))
    if body.amendment_number is not None:
        values["manual_amendment_number"] = body.amendment_number
    if "response_deadline" in body.clear:
        values["manual_deadline"] = None
    if "amendment_number" in body.clear:
        values["manual_amendment_number"] = None
    with engine.begin() as conn:
        if conn.execute(select(notice_watch.c.notice_id).where(notice_watch.c.notice_id == notice_id)).first():
            conn.execute(update(notice_watch).where(notice_watch.c.notice_id == notice_id).values(**values))
        else:
            conn.execute(insert(notice_watch).values(notice_id=notice_id, **values))
    _deadlines_item(notice_id)          # your due date becomes the manual DUE deadline now
    return {"ok": True, "item": _watch_item(notice_id)}


DeadlineKind = Literal["DUE", "QUESTIONS", "SITE_VISIT", "AMENDMENT_ACK", "ORAL", "OTHER"]


class DeadlineIn(BaseModel):
    kind: DeadlineKind
    at: datetime
    label: Optional[str] = Field(default=None, max_length=200)
    slot: str = Field(default="", max_length=64)


@app.get("/opportunities/{notice_id}/deadlines")
def get_deadlines(notice_id: str, who: str = Depends(caller)) -> dict:
    """Deadline ladder: `active` deadlines (kind DUE | QUESTIONS | SITE_VISIT |
    AMENDMENT_ACK | ORAL | OTHER, instant `at`, confidence, source sam | watch |
    gate | text | manual, version, alerts sent) and `history` (superseded /
    removed / reported / cleared versions). Notices you label Bid get alerts at
    7 days, 72 h, 24 h and 4 h before each one."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _deadlines_item(notice_id)}


@app.post("/opportunities/{notice_id}/deadlines")
def add_deadline(notice_id: str, body: DeadlineIn, who: Who = Depends(human)) -> dict:
    """Add or change a deadline by hand. Scans never replace it (a different
    scanned date is only logged as "reported"). Only a signed-in person."""
    from . import deadlines
    notice_id = _require_notice(notice_id)
    at = body.at if body.at.tzinfo else body.at.replace(tzinfo=timezone.utc)
    deadlines.set_manual(notice_id, body.kind, at, body.label, body.slot, author=who.name)
    return {"ok": True, "item": _deadlines_item(notice_id)}


@app.delete("/opportunities/{notice_id}/deadlines/{kind}")
def clear_deadline(notice_id: str, kind: DeadlineKind, slot: str = "", who: Who = Depends(human)) -> dict:
    """Drop your hand-entered deadline; the scanned one (if any) comes back."""
    from . import deadlines
    notice_id = _require_notice(notice_id)
    if not deadlines.clear_manual(notice_id, kind, slot):
        raise HTTPException(404, "no hand-entered deadline of that kind")
    return {"ok": True, "item": _deadlines_item(notice_id)}


def _awards_item(notice_id: str) -> Optional[dict]:
    from . import awards
    return awards.get(notice_id)


def _comps_item(notice_id: str) -> dict:
    """Pricing comps for one notice (top awards.COMPS_DETAIL); never breaks the page."""
    from . import awards
    out = _safe_comps(lambda: awards.comps_one(notice_id, awards.COMPS_DETAIL))
    return out if out is not None else awards.comps_state("error", error="comps unavailable")


AWARDS_UNTRUSTED_FIELDS = ("item", "intel", "comps")


def _awards_payload(notice_id: str) -> dict:
    from . import award_intel
    from .untrusted import label
    return label({"notice_id": notice_id, "item": _awards_item(notice_id),
                  "intel": award_intel.notice_view(notice_id), "comps": _comps_item(notice_id)},
                 AWARDS_UNTRUSTED_FIELDS)


def _award_intel_item(notice_id: str) -> dict:
    from . import award_intel
    try:
        return award_intel.notice_view(notice_id)
    except Exception as e:      # never break the lead page
        return {"status": "error", "error": f"{type(e).__name__}: {e}"[:300]}


@app.get("/opportunities/{notice_id}/awards")
def get_awards(notice_id: str, who: str = Depends(caller)) -> dict:
    """Who won this kind of work before (USAspending.gov): past awards at this
    buying office with the same NAICS, the likely current contract (incumbent),
    and price range / SDVOSB share / top winners for the same NAICS in the same
    state (or at the same agency when the work is remote). `item` is null until
    looked up; each scan looks up open matches.

    `intel` (award intelligence, scanner/award_intel.py): `status` ok | partial |
    error | not looked up | not applicable (state/local leads: USAspending is
    federal only). `incumbent` = {status found|none, message "no incumbent found",
    candidates[]: recipient, UEI, obligated, base + all options, start / end /
    potential end, extent competed, set-aside, offers, usaspending.gov link,
    `confidence` HIGH|MEDIUM|LOW and the `reason`, `recompete` flag};
    `top_recipients` (NAICS + agency, last 3 fiscal years; sdvosb / vosb / small
    true|false|null = unknown); `subcontracting` (subawards of the incumbent
    candidates + primes that subcontract and their subs; self-reported, may be
    incomplete).

    `comps` (pricing comps, scanner/awards.py `comps`): {status ok | none |
    pending | error | not applicable, count, median_amount, as_of, more,
    items[] (top 5): award_id, recipient, amount, date, date_kind awarded|start,
    set_aside (short label or null = unknown), set_aside_text, basis
    predecessor|likely_current|office|office_psc|similar|agency_psc,
    basis_label, url}. Recipient names come from USAspending: outside text,
    listed in untrusted_fields."""
    notice_id = _require_notice(notice_id)
    return _awards_payload(notice_id)


@app.post("/opportunities/{notice_id}/awards")
def refresh_awards(notice_id: str, who: str = Depends(caller)) -> dict:
    """Look up the award history + award intel now (USAspending, free, no key;
    about 8-25 polite requests). State / local leads: `not applicable`, no request."""
    from . import award_intel, awards
    notice_id = _require_notice(notice_id)
    try:
        row = awards.refresh(notice_id)
    except awards.BudgetExhausted as e:
        raise HTTPException(503, f"award lookup postponed: {e}")
    if row.get("status") == award_intel.NOT_APPLICABLE:
        return {**_awards_payload(notice_id), "item": None}
    if row["error"]:
        raise HTTPException(502, f"award lookup failed: {row['error']}")
    try:
        from . import value
        value.refresh(notice_id)          # new history can move the value ladder
    except Exception:
        pass
    return _awards_payload(notice_id)


@app.get("/recompete-watch")
def recompete_watch(naics: Optional[str] = Query(default=None, pattern=r"^\d{6}$"),
                    limit: int = Query(default=200, ge=1, le=1000),
                    who: str = Depends(caller)) -> dict:
    """Federal awards under Pardo's NAICS (profile) whose potential end date
    (base + all options) is inside the recompete window (award_intel.recompete_watch,
    default 6-18 months out), soonest first, each with the notices whose likely
    incumbent it is. From cached USAspending data (no request made here).
    Awards without a potential end date are counted, never flagged."""
    from . import award_intel
    from .untrusted import label
    profile, cfg = award_intel.profile_config()
    # Award descriptions, recipient names and linked notice titles are outside text.
    return label(award_intel.watch_list(profile, cfg, naics=naics, limit=limit), ("items",))


@app.get("/opportunities/{notice_id}/value")
def get_value(notice_id: str, who: str = Depends(caller)) -> dict:
    """Contract value scoping ladder (Gap 5): `est_value_low` / `est_value_high`
    (rounded), `est_value_basis`, `est_value_confidence` (HIGH stated magnitude /
    MEDIUM predecessor or office history / LOW thin office or agency-wide proxy /
    UNKNOWN), `rung`, and when unknown `needed` (what would price it) plus any
    `history` shown as "history, not an estimate". Never a made-up number."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _value_item(notice_id)}


@app.get("/linecard")
def get_linecard_info(who: str = Depends(caller)) -> dict:
    """TD SYNNEX line card metadata, known non-line-card gaps, and tagging counts."""
    from . import linecard
    return {**linecard.info(), "stats": linecard.stats()}


@app.get("/opportunities/{notice_id}/linecard")
def get_opportunity_linecard(notice_id: str, who: str = Depends(caller)) -> dict:
    """TD SYNNEX line card vendor matches, non-line-card gaps, and $25K credit fit."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _linecard_item(notice_id)}


@app.post("/opportunities/{notice_id}/linecard/refresh")
def refresh_opportunity_linecard(notice_id: str, who: str = Depends(caller)) -> dict:
    """Recompute TD SYNNEX line card tags and $25K credit fit for one notice."""
    from . import linecard
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": linecard.refresh(notice_id, force=True)}


@app.post("/linecard/backfill")
def backfill_linecard(
    force: bool = False,
    limit: int = Query(default=0, ge=0, le=5000),
    who: str = Depends(caller),
) -> dict:
    """Backfill or recompute TD SYNNEX line card tags and $25K credit fit (local only)."""
    from . import linecard
    return linecard.run(load_profiles(), force=force, limit=limit)


def _summary(notice_id: str) -> dict:
    from . import summaries
    return {"enabled": summaries.enabled(), "item": summaries.get(notice_id)}


@app.get("/opportunities/{notice_id}/summary")
def get_summary(notice_id: str, who: str = Depends(caller)) -> dict:
    """Plain-English "What this job is" summary (Claude), if one has been written."""
    with engine.connect() as conn:
        if not conn.execute(select(opportunities.c.notice_id).where(opportunities.c.notice_id == notice_id)).first():
            raise HTTPException(404, "notice not found")
    return _summary(notice_id)


@app.post("/opportunities/{notice_id}/summary")
def make_summary(notice_id: str, who: str = Depends(caller)) -> dict:
    """Write (or rewrite) the plain-English summary now. Costs one Claude call."""
    from . import summaries
    if not summaries.enabled():
        raise HTTPException(503, "summaries are off: no ANTHROPIC_API_KEY on the server")
    try:
        row = summaries.summarize(notice_id)
    except KeyError:
        raise HTTPException(404, "notice not found")
    if row["error"]:
        raise HTTPException(502, f"summary failed: {row['error']}")
    return _summary(notice_id)


@app.get("/jev")
def jev_report(profile: Optional[str] = None, who: str = Depends(caller)) -> dict:
    """Jev second opinion (shadow mode): `rescues` = rejected by the rules but Jev
    rates a fit of 60+; `doubts` = current matches Jev rates under 40; how Jev's
    fit lines up with Julio's labels; tokens and estimated cost."""
    from . import jev
    pid = _profile_id(profile)
    out = jev.report(pid)
    prof = load_profiles().get(pid) or {}
    out.update(enabled=bool(settings.jev_api_key) and bool((prof.get("jev") or {}).get("enabled", False)),
               mode=(prof.get("jev") or {}).get("mode", "shadow"), model=settings.jev_model)
    return out


DOC_DOWNLOAD = "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{}/download"


def _documents(notice_id: str, include_text: bool, max_chars: int = 100_000) -> dict:
    cols = [notice_documents.c[c] for c in ("resource_id", "name", "kind", "file_type", "size",
                                             "posted_at", "uri", "status", "detail", "chars")]
    if include_text:
        cols.append(notice_documents.c.text)
    with engine.connect() as conn:
        check = conn.execute(select(document_checks).where(document_checks.c.notice_id == notice_id)).first()
        rows = conn.execute(select(*cols).where(notice_documents.c.notice_id == notice_id)
                            .order_by(notice_documents.c.posted_at.desc(), notice_documents.c.id)).all()
    out, budget = [], max_chars
    for r in rows:
        d = _row(r)
        d["url"] = r.uri if r.kind == "link" else DOC_DOWNLOAD.format(r.resource_id)
        if include_text:
            text = (r.text or "")[:max(budget, 0)]
            budget -= len(text)
            d["text"] = text
            d["text_truncated"] = len(text) < (r.chars or 0)
        out.append(d)
    return {"check": _row(check) if check else None, "documents": out}


@app.get("/calendar/{token}.ics", include_in_schema=False)
def calendar_feed(token: str) -> Response:
    """Deadlines for notices Julio marked Bid or Interested, as an .ics feed for
    Google Calendar. No login (calendar apps can't send one): the token in the
    address is the key. 404 when SCANNER_CALENDAR_TOKEN is unset or wrong."""
    from . import calendar_feed as cal
    if not cal.token_ok(token):
        raise HTTPException(404, "not found")
    return Response(cal.ics(), media_type="text/calendar; charset=utf-8",
                    headers={"Cache-Control": "private, max-age=900"})


@app.get("/calendar/link")
def calendar_link(who: Who = Depends(owner)) -> dict:
    """Julio only: the address to paste into Google Calendar, or null while it is off."""
    t = settings.calendar_token
    return {"url": f"{settings.public_base_url.rstrip('/')}/calendar/{t}.ics" if t else None,
            "labels": list(settings.calendar_labels),
            "how": "Google Calendar > Other calendars > + > From URL. Google refreshes it every few hours."}


@app.get("/opportunities/{notice_id}/documents")
def get_documents(notice_id: str, include_text: bool = True,
                  max_chars: int = Query(default=100_000, ge=0, le=400_000),
                  fenced: bool = Query(default=True, description="wrap each text in AGENCY TEXT markers"),
                  who: str = Depends(caller)) -> dict:
    """The notice's attachments and their extracted text (statement of work etc.).
    `check` is null until the scanner has read this notice's files."""
    from .untrusted import fence, label
    notice_id = _require_notice(notice_id)
    out = {"notice_id": notice_id, **_documents(notice_id, include_text, max_chars)}
    if include_text and fenced:
        for d in out["documents"]:
            d["text"] = fence(d.get("text") or "")
    return label(out, ("documents[].name", "documents[].text", "check"))


class IngestIn(BaseModel):
    """One lead a bot discovered. Send a notice id, a solicitation number, or both.

    `source` is the portal: `sam` (or `sam.gov`), `fedconnect`, `gpr` (Georgia GPR / DOAS),
    `dibbs`, or `other`. `agency` and `department` are the same thing. `lookup` asks
    SAM.gov to fill blanks (default true for `sam`, false otherwise). Fields you send
    are kept; SAM only fills what you left out. A lead already stored comes back with
    `duplicate: true` and is not changed.
    """
    source: str = Field(min_length=1, max_length=64)
    notice_id: Optional[str] = Field(default=None, max_length=64)
    solicitation_number: Optional[str] = Field(default=None, max_length=128)
    title: Optional[str] = Field(default=None, max_length=4000)
    agency: Optional[str] = Field(default=None, max_length=255)
    department: Optional[str] = Field(default=None, max_length=255)
    subtier: Optional[str] = Field(default=None, max_length=255)
    office: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = Field(default=None, max_length=20000)
    deadline: Optional[datetime] = None
    posted_at: Optional[datetime] = None
    url: Optional[str] = Field(default=None, max_length=2000)
    notice_type: Optional[str] = Field(default=None, max_length=64)
    set_aside_code: Optional[str] = Field(default=None, max_length=16)
    set_aside: Optional[str] = Field(default=None, max_length=128)
    naics: Optional[str] = Field(default=None, max_length=8)
    psc: Optional[str] = Field(default=None, max_length=8)
    pop_city: Optional[str] = Field(default=None, max_length=128)
    pop_state: Optional[str] = Field(default=None, max_length=8)
    pop_zip: Optional[str] = Field(default=None, max_length=16)
    pop_country: Optional[str] = Field(default=None, max_length=32)
    portal: Optional[str] = Field(default=None, max_length=64,
                                  description="Label to show, such as DOAS or FedConnect. Defaults from source.")
    lookup: Optional[bool] = Field(
        default=None,
        description="Look the lead up on SAM.gov. Defaults to true for source sam, false for other portals.")


@app.post("/opportunities/ingest")
def ingest_opportunity(body: IngestIn, response: Response, who: str = Depends(caller)) -> dict:
    """Store a lead from SAM.gov or another portal and score it.

    Auth is the same bearer token (or dashboard session) as the rest of the API.
    A missing or unknown token is 401.

    New lead (`201`):

        POST /opportunities/ingest
        {"source": "sam", "solicitation_number": "1333MJ27Q0012", "title": "NOAA Video Wall"}

        POST /opportunities/ingest
        {"source": "fedconnect", "solicitation_number": "PANMCC27P0000060009",
         "title": "Army Aruba wireless", "agency": "Dept of the Army",
         "notice_type": "Solicitation", "naics": "423430", "pop_state": "GA",
         "deadline": "2026-12-30T23:59:00Z", "lookup": false}

    The response includes `notice_id`, `score` (the normal fit score), `line_card`
    (TD SYNNEX brands named in the text), and `sam_lookup` (`enriched`, `skipped`,
    `not_found`, or `unavailable`). Titles and solicitation numbers are agency text
    (`untrusted_fields`).

    Already stored (`200`), whether the match is the notice id or the solicitation
    number with spaces and dashes ignored:

        {"ok": true, "created": false, "duplicate": true, "matched_on": "solicitation_number",
         "notice_id": "<canonical id>", "message": "Already in the scanner. Nothing was changed."}

    The existing notice, its score, and any bid / no-bid are left as they are.
    """
    from .manual_ingest import IngestError, ingest_lead
    try:
        status, payload = ingest_lead(body.model_dump(), who)
    except IngestError as e:
        raise HTTPException(e.status, e.message) from None
    response.status_code = status
    return payload


class Erate470In(BaseModel):
    """Form 470 application numbers: `numbers` (a list), or a single `number`."""
    model_config = ConfigDict(extra="forbid")
    numbers: list[Annotated[str, Field(max_length=64)] | int] = Field(default_factory=list, max_length=50)
    number: Optional[Annotated[str, Field(max_length=64)] | int] = None

    @model_validator(mode="after")
    def _some_numbers(self):
        if self.number is not None:
            self.numbers = [*self.numbers, self.number]
            self.number = None
        if not 1 <= len(self.numbers) <= 50:
            raise ValueError("send 1 to 50 Form 470 numbers, like {\"numbers\": [\"270008789\"]}")
        return self


@app.post("/opportunities/erate-470")
def add_erate_470(body: Erate470In, request: Request, who: Who = Depends(auth)) -> dict:
    """Add E-Rate Form 470s to the board by number (any bot, Julio, or an admin profile).

        POST /opportunities/erate-470
        {"numbers": ["270008789", "270006090"]}

    The scanner reads each form from USAC, stores it as `erate-470-<number>` and scores it
    like any other lead. A lead already stored comes back as `exists`, unchanged. Each
    number gets its own `outcome` (docs/bots.md), so the call is 200 even when some fail.
    """
    from .erate import intake
    from .untrusted import label
    if not (who.kind == "bot" or who.is_owner):
        raise HTTPException(403, "only a bot, Julio or an admin profile can add Form 470s; "
                                 "ask Julio to make your profile an admin")
    results = intake.intake(body.numbers, who.name)
    for r in results:
        if r["outcome"] == "created":
            audit.write_item(request, event="POST /opportunities/erate-470 (lead added)",
                             path=request.url.path, notice_id=r["notice_id"], status=200,
                             sent={"number": r["number"]}, response=r)
    created, exists = (sum(r["outcome"] == o for r in results) for o in ("created", "exists"))
    return label({"results": results, "created": created, "exists": exists,
                  "failed": len(results) - created - exists},
                 ("results[].title", "results[].department", "results[].pop_state", "results[].link"))


class ManualPin(BaseModel):
    """A lead tracked by hand: stored if new, then pinned with a label and a note."""
    model_config = ConfigDict(extra="forbid")
    notice_id: Optional[str] = Field(default=None, max_length=64)
    solicitation_number: Optional[str] = Field(default=None, max_length=128)
    title: Optional[str] = Field(default=None, max_length=4000)
    agency: Optional[str] = Field(default=None, max_length=255)
    source: str = Field(description="sam_rfi | sam | email | sled_manual | vendor_portal | fedconnect | gpr | dibbs | other")
    notice_type: Optional[str] = Field(default=None, description="rfi | sources_sought | rfq | rfb | rfp | other")
    due_date: Optional[datetime] = None
    url: Optional[str] = Field(default=None, max_length=2000)
    label: Optional[str] = Field(default=None, description="bid | research | market_research | tracking")
    naics: Optional[str] = Field(default=None, max_length=8)
    set_aside: Optional[str] = Field(default=None, max_length=16)
    bot_note: Optional[str] = Field(default=None, max_length=4000)
    lookup: bool = Field(default=False, description="ask SAM.gov to fill blanks (uses the small daily allowance)")


@app.post("/opportunities/manual", status_code=201)
def pin_manual_lead(body: ManualPin, response: Response, background: BackgroundTasks,
                    who: Who = Depends(auth)) -> dict:
    """Pin a lead tracked by hand (Sources Sought / RFI, an email or SLED bid, a vendor
    portal posting). New: stored and scored like POST /opportunities/ingest (201).
    Already stored, matched by notice id or solicitation number: left as it is (200).
    Either way `label` becomes its status and `bot_note` a note under your name, unless
    they are already there. Scans never clear either, and a lead labelled bid or
    research stays in the default lists even when rated not useful or past SAM's date.

        POST /opportunities/manual
        {"notice_id": "1301433178", "solicitation_number": "1301433178", "source": "sam_rfi",
         "notice_type": "rfi", "title": "NAVSUP KVM Sources Sought", "agency": "NAVSUP",
         "due_date": "2027-01-09T17:00:00-05:00", "label": "research",
         "bot_note": "Real response date is Jan 9 per the RFI attachment; SAM shows Dec 18."}
    """
    from .manual_pin import PinError, pin
    from .record_api import _deliver
    try:
        code, out = pin(body.model_dump(), who)
    except PinError as e:
        raise HTTPException(e.status, e.message) from None
    response.status_code = code
    background.add_task(_deliver)
    return out


class ManualLead(BaseModel):
    title: str = Field(min_length=1, max_length=4000)
    notice_id: Optional[str] = Field(default=None, max_length=64)
    agency: Optional[str] = Field(default=None, max_length=255)
    deadline: Optional[datetime] = None
    url: Optional[str] = None
    notice_type: Optional[str] = Field(default=None, max_length=64)
    solicitation_number: Optional[str] = Field(default=None, max_length=128)


@app.post("/opportunities", status_code=201)
def create_lead(body: ManualLead, who: str = Depends(caller)) -> dict:
    """Add a lead that did not come from SAM.gov. Safe to repeat for the same id."""
    from .leads import upsert_lead
    notice_id = (body.notice_id or "").strip() or f"lead-{uuid.uuid4().hex[:12]}"
    try:
        return upsert_lead(
            notice_id, title=body.title, source="manual", department=body.agency,
            deadline=body.deadline, url=body.url, notice_type=body.notice_type,
            solicitation_number=body.solicitation_number,
        )
    except ValueError as e:
        raise HTTPException(409, str(e)) from None


class FeedbackIn(BaseModel):
    profile_id: Optional[str] = None
    label: Literal["interested", "not_interested", "bid", "no_bid", "won", "lost", "not_useful", "research",
                   "cancelled"]
    note: Optional[str] = Field(default=None, max_length=4000)
    approval: Optional[str] = Field(default=None, max_length=200)   # ignored (old approval codes are gone)
    julio_said: Optional[str] = Field(default=None, max_length=1000)
    notice_version: Optional[int] = Field(default=None, ge=1)   # bots: the version you read (brief notice.version)


@app.post("/opportunities/{notice_id}/feedback", status_code=201)
def add_feedback(notice_id: str, body: FeedbackIn, background: BackgroundTasks,
                 who: Who = Depends(auth)) -> dict:
    """Set a bid's real status. Julio or any bot: a bot's label counts as Julio's
    answer (stored with on_behalf_of = julio). `julio_said` is optional."""
    from . import bidrecord
    from .record_api import _deliver
    pid = _profile_id(body.profile_id)
    notice_id = _require_notice(notice_id)
    out: dict = {"ok": True}
    if who.is_owner:
        bidrecord.set_status(notice_id, body.label, who.name, body.note, profile_id=pid)
    else:
        try:
            bidrecord.set_status_by_bot(notice_id, body.label, who.name, body.note, profile_id=pid,
                                        julio_said=body.julio_said, notice_version=body.notice_version)
        except bidrecord.RecordError as e:
            raise HTTPException(e.status, e.message)
    background.add_task(_deliver)
    return out


@app.get("/rejects/new-rules")
def new_rule_rejects(profile: Optional[str] = None, limit: int = Query(default=20, ge=1, le=200),
                     who: str = Depends(caller)) -> dict:
    """Open leads rejected by the Dec 22 rules (clearance in the description,
    holders-only contract vehicle, the AI finalist check), with counts by rule,
    so a false reject is easy to spot. Read only."""
    from . import rejects
    return rejects.recent(_profile_id(profile), limit=limit)


@app.get("/buyers")
def buyer_offices_list(limit: int = Query(default=50, ge=1, le=200), who: str = Depends(caller)) -> dict:
    """Buying offices that award small IT hardware to SDVOSBs and VOSBs (USAspending,
    last 3 years, $1K-$250K), ranked by number of awards. Read only."""
    from . import buyers
    return buyers.listing(limit)


@app.post("/buyers/refresh")
def buyer_offices_refresh(who: Who = Depends(owner)) -> dict:
    """Julio: refresh the buying offices list now (USAspending only, never SAM.gov)."""
    from . import buyers
    return buyers.refresh()


@app.get("/bot-moves")
def bot_moves(hours: float = Query(default=24, gt=0, le=168), profile: Optional[str] = None,
              who: Who = Depends(owner)) -> dict:
    """Julio's recap: every status a bot set in the last `hours`, newest first, plus
    every bot no-bid still on its one-day hold ("Bot decided"). Each has an `id` for undo."""
    from . import botmoves
    return botmoves.recent(hours, _profile_id(profile) if profile else None)


@app.post("/bot-moves/{feedback_id}/undo")
def bot_move_undo(feedback_id: int, background: BackgroundTasks, who: Who = Depends(owner)) -> dict:
    """Take back one bot status in one tap. The bid goes back to what it was before
    (the row stays as history). Doing it twice is harmless."""
    from . import botmoves
    from .record_api import _deliver
    try:
        out = botmoves.undo(feedback_id, who.name)
    except botmoves.UndoError as e:
        raise HTTPException(e.status, e.message)
    background.add_task(_deliver)
    return out


class AnnotationIn(BaseModel):
    profile_id: Optional[str] = None
    kind: Literal["summary", "fit_assessment", "risk", "action_items", "other"] = "other"
    fit_score: Optional[float] = Field(default=None, ge=0, le=100)
    body: str = Field(max_length=20000)
    data: Optional[dict[str, Any]] = None


@app.post("/opportunities/{notice_id}/annotations", status_code=201)
def add_annotation(notice_id: str, body: AnnotationIn, background: BackgroundTasks,
                   who: str = Depends(caller)) -> dict:
    pid = _profile_id(body.profile_id)
    notice_id = _require_notice(notice_id)
    from .recheck import current_version
    with engine.begin() as conn:
        version = current_version(conn, notice_id)    # a later amendment makes this note stale
        aid = conn.execute(insert(annotations).values(notice_id=notice_id, profile_id=pid, author=who,
                                                      kind=body.kind, fit_score=body.fit_score,
                                                      body=body.body, data=body.data,
                                                      notice_version=version)).inserted_primary_key[0]
    out = {"ok": True, "id": aid, "notice_version": version}
    # Dec 24 rule: a bot's LEAN BID fit assessment waits on Julio as a bid proposal.
    # Runs after the note is committed and never raises, so the note always saves.
    from . import bidrecord
    lean = bidrecord.propose_lean_from_note(notice_id, who, body.kind, body.body, body.data)
    if lean:
        out["lean_bid_proposal_id"] = lean["id"]
        from .record_api import _deliver
        background.add_task(_deliver)
    return out


# ------------------------------------------------------------- profiles ---

@app.get("/profiles")
def list_profiles(who: str = Depends(caller)) -> list[dict]:
    return [{k: v for k, v in p.items() if not k.startswith("_")} for p in load_profiles().values()]


@app.get("/profiles/{profile_id}")
def get_profile(profile_id: str, who: str = Depends(caller)) -> dict:
    p = load_profiles().get(profile_id)
    if not p:
        raise HTTPException(404, "unknown profile")
    return {k: v for k, v in p.items() if not k.startswith("_")}


class ProposalIn(BaseModel):
    summary: str = Field(max_length=2000)
    change: dict[str, Any] = Field(description='dotted path -> new value, e.g. {"tracks.cloud_it.keywords.sharepoint": 8}')
    evidence: Optional[list[str]] = Field(default=None, description="notice ids that motivated the change")


@app.post("/profiles/{profile_id}/proposals", status_code=201)
def propose(profile_id: str, body: ProposalIn, who: str = Depends(caller)) -> dict:
    _profile_id(profile_id)
    with engine.begin() as conn:
        res = conn.execute(insert(proposals).values(profile_id=profile_id, author=who, summary=body.summary,
                                                    change=body.change, evidence=body.evidence))
    return {"ok": True, "id": res.inserted_primary_key[0]}


@app.get("/profiles/{profile_id}/proposals")
def list_proposals(profile_id: str, status: str = "pending", who: str = Depends(caller)) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(select(proposals).where(proposals.c.profile_id == profile_id,
                                                    proposals.c.status == status)
                            .order_by(proposals.c.id.desc())).all()
    return [_row(r) for r in rows]


def _lookup(profile: dict, path: str):
    d: Any = profile
    for part in path.split("."):
        if not isinstance(d, dict):
            return None
        if part in d:
            d = d[part]
        elif part.isdigit() and int(part) in d:
            d = d[int(part)]
        else:
            return None
    return d


def yaml_for_change(change: dict) -> str:
    """The YAML edit a proposal asks for, nested the way the profile file is."""
    root: dict = {}
    for path, value in (change or {}).items():
        parts = str(path).split(".")
        d = root
        for p in parts[:-1]:
            if not isinstance(d.get(p), dict):
                d[p] = {}
            d = d[p]
        d[parts[-1]] = value
    return yaml.safe_dump(root, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _proposal_out(r, reviews: dict) -> dict:
    d = _row(r)
    profile = load_profiles().get(d["profile_id"]) or {}
    d["yaml"] = yaml_for_change(d.get("change") or {})
    d["current_values"] = {k: _lookup(profile, k) for k in (d.get("change") or {})}
    d["profile_file"] = f"config/profiles/{Path(profile.get('_path', d['profile_id'] + '.yaml')).name}"
    d["review"] = reviews.get(d["id"])
    return d


@app.get("/proposals")
def all_proposals(status: Literal["pending", "accepted", "rejected", "all"] = "all",
                  profile: Optional[str] = None, limit: int = Query(default=100, le=500),
                  who: str = Depends(caller)) -> list[dict]:
    q = select(proposals)
    if status != "all":
        q = q.where(proposals.c.status == status)
    if profile:
        q = q.where(proposals.c.profile_id == profile)
    with engine.connect() as conn:
        rows = conn.execute(q.order_by(proposals.c.id.desc()).limit(limit)).all()
        reviews = {}
        for r in conn.execute(select(proposal_reviews).order_by(proposal_reviews.c.id)):
            reviews[r.proposal_id] = _row(r)
    return [_proposal_out(r, reviews) for r in rows]


class ProposalDecision(BaseModel):
    status: Literal["accepted", "rejected"]
    note: Optional[str] = Field(default=None, max_length=4000)


@app.patch("/proposals/{proposal_id}")
def decide_proposal(proposal_id: int, body: ProposalDecision, who: Who = Depends(human)) -> dict:
    """Accept or reject a bot proposal. Accepting does NOT edit the YAML: the
    response includes the exact edit to make in the profile file."""
    with engine.begin() as conn:
        r = conn.execute(select(proposals).where(proposals.c.id == proposal_id)).first()
        if not r:
            raise HTTPException(404, "proposal not found")
        conn.execute(update(proposals).where(proposals.c.id == proposal_id).values(status=body.status))
        conn.execute(insert(proposal_reviews).values(proposal_id=proposal_id, status=body.status,
                                                     note=body.note, reviewer=who.name, decided_at=utcnow()))
        r = conn.execute(select(proposals).where(proposals.c.id == proposal_id)).first()
        rev = conn.execute(select(proposal_reviews).where(proposal_reviews.c.proposal_id == proposal_id)
                           .order_by(proposal_reviews.c.id.desc()).limit(1)).first()
    out = _proposal_out(r, {proposal_id: _row(rev)})
    if body.status == "accepted":
        out["next_step"] = f"Accepted. Apply it by editing {out['profile_file']} (the scanner does not edit it for you)."
    return out


# ---------------------------------------------------------------- stats ---

@app.get("/stats")
def stats(profile: Optional[str] = None, who: str = Depends(caller)) -> dict:
    pid = _profile_id(profile)
    with engine.connect() as conn:
        def group(col):
            return {str(k): v for k, v in conn.execute(
                select(col, func.count()).where(scores.c.profile_id == pid,
                                                scores.c.notice_id.notin_(erate_backfill.hidden_select()))
                .group_by(col)).all()}
        base = {"profile": pid, "by_bucket": group(scores.c.bucket), "by_track": group(scores.c.track),
                "by_lane": group(scores.c.lane), "by_pursuit": group(scores.c.pursuit),
                "by_state": group(scores.c.resolved_state), "rejected_by": group(scores.c.rejected_by),
                "feedback": {str(k): v for k, v in conn.execute(
                    select(feedback.c.label, func.count()).where(feedback.c.profile_id == pid)
                    .group_by(feedback.c.label)).all()}}
    from . import linecard, nmr
    base["nmr_exempt_sweet_spot"] = nmr.count_for_profile(pid)
    base["linecard"] = linecard.stats()
    return base


@app.get("/tuning/{profile_id}")
def tuning(profile_id: str, who: str = Depends(caller)) -> dict:
    """Where the rules and human/bot judgement disagree. The raw material for proposals.

    Dec 22: each labelled lead is compared with a rules-only score (the same
    rules and Jev answers, without the label). The stored bucket is not enough:
    a Bid or Interested label itself keeps a lead at maybe, so after the next
    rescore the leads the rules missed stopped showing as misses. Research is
    its own group: it is neither a yes nor a no."""
    pid = _profile_id(profile_id)
    profile = load_profiles()[pid]
    from .botmoves import counts
    from .db import value_estimates
    from .documents import document_text
    from .leads import LEAD_SOURCES
    from .scoring import score_notice
    latest = (select(feedback.c.notice_id, func.max(feedback.c.id).label("fid"))
              .where(feedback.c.profile_id == profile_id, counts()).group_by(feedback.c.notice_id).subquery())
    q = (select(feedback.c.notice_id, feedback.c.label, feedback.c.note, feedback.c.author,
                feedback.c.created_at.label("labelled_at"),
                scores.c.score, scores.c.bucket, scores.c.track, scores.c.reasons, scores.c.rejected_by,
                scores.c.lane, opportunities.c.title, opportunities.c.naics, opportunities.c.psc)
         .join(latest, latest.c.fid == feedback.c.id)
         .join(scores, and_(scores.c.notice_id == feedback.c.notice_id, scores.c.profile_id == profile_id))
         .join(opportunities, opportunities.c.notice_id == feedback.c.notice_id))
    misses, false_positives, research, hits = [], [], [], []
    with engine.connect() as conn:
        rows = [_row(r) for r in conn.execute(q)]
        opps = {r.notice_id: dict(r._mapping) for r in conn.execute(
            select(opportunities).where(opportunities.c.notice_id.in_([d["notice_id"] for d in rows])))} \
            if rows else {}
        ests = {r.notice_id: dict(r._mapping) for r in conn.execute(
            select(value_estimates.c.notice_id, value_estimates.c.rung, value_estimates.c.est_value_low,
                   value_estimates.c.est_value_high).where(value_estimates.c.notice_id.in_(list(opps))))} \
            if opps else {}
        jevs = {r.notice_id: {"fit": r.fit, "it_remote": r.it_remote, "line": r.line, "cots_it": r.cots_it}
                for r in conn.execute(select(jev_assessments).where(
                    jev_assessments.c.notice_id.in_(list(opps)), jev_assessments.c.error.is_(None)))} \
            if opps else {}
        for d in rows:
            if d["label"] == "cancelled":   # the agency cancelled it: says nothing about the scorer
                continue
            opp = opps.get(d["notice_id"])
            rules = None
            # GPR / hand-added leads keep their stored comparison: score_all never
            # drops one that is shown, so a rules-only rescore would list them all
            if opp is not None and (opp.get("source") or "") not in LEAD_SOURCES:
                opp["est"] = ests.get(d["notice_id"])
                try:
                    rules = score_notice(opp, profile, doc_text=document_text(conn, d["notice_id"]),
                                         jev=jevs.get(d["notice_id"]), label=None)
                except Exception:   # one odd row never breaks the report
                    rules = None
            d["rules_bucket"] = rules["bucket"] if rules else d["bucket"]
            d["rules_score"] = rules["score"] if rules else d["score"]
            d["rules_rejected_by"] = rules["rejected_by"] if rules else d["rejected_by"]
            rules_reasons = rules["reasons"] if rules else d.get("reasons")
            if d["label"] == "research":
                research.append(d)
                continue
            positive = d["label"] in ("interested", "bid", "won", "lost")
            if positive and d["rules_bucket"] == "not_useful":
                misses.append(d)
            elif not positive and d["rules_bucket"] == "interested":
                false_positives.append({**d, "rules_reasons": rules_reasons})
            elif positive:
                hits.append({"track": d.get("track"), "rules_reasons": rules_reasons})
    from . import decisions, proposals
    props = proposals.with_decisions(profile_id, proposals.build(false_positives, hits, misses, profile))
    for d in false_positives:     # used for the proposals above; not part of the reply
        d.pop("rules_reasons", None)
    return {"profile": profile_id, "missed_good_opportunities": misses, "false_positives": false_positives,
            "research": research, "proposals": props, "decisions": decisions.summary(profile_id)}


class ProposalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["accepted", "dismissed"]
    note: Optional[str] = Field(default=None, max_length=1000)


@app.post("/tuning/{profile_id}/proposals/{key}")
def decide_proposal(profile_id: str, key: str, body: ProposalDecision, who: Who = Depends(owner)) -> dict:
    """Julio accepts or dismisses one weight proposal. Accepting records the
    decision only: the profile change itself goes in a reviewed pull request."""
    pid = _profile_id(profile_id)
    current = {p["key"]: p for p in tuning(pid, who.name)["proposals"]}
    if key not in current:
        raise HTTPException(404, "no such proposal now (the labels behind it may have changed)")
    from . import proposals
    return proposals.decide(pid, key, body.decision, who.name, current[key]["cases"], current[key]["text"],
                            body.note)


class SubmittedIn(BaseModel):
    submitted_on: date
    total_price: Optional[float] = Field(default=None, ge=0, le=1e10)
    proposal_file: Optional[str] = Field(default=None, max_length=255)
    contracting_officer: Optional[str] = Field(default=None, max_length=255)
    profile_id: Optional[str] = None


def _submit_reader(who: Who = Depends(auth)) -> Who:
    """Julio, or one of the bots that may mark bids submitted and read them back."""
    from . import submitted
    if not who.is_owner and not (who.kind == "bot" and submitted.can_mark(who.name)):
        raise HTTPException(403, f"{who.name} can't mark or read submitted bids; only Julio and his "
                                 f"bots listed in SCANNER_BOT_SUBMIT_MARKERS can")
    return who


@app.put("/opportunities/{notice_id}/submitted")
def mark_submitted(notice_id: str, body: SubmittedIn, background: BackgroundTasks, request: Request,
                   who: Who = Depends(_submit_reader)) -> dict:
    """Mark submitted (bid tracking part 1). Records the day sent, the total price,
    the proposal file and the contracting officer; sets the status to bid (or to
    research when the notice is market research: `kind` is then "response"). Julio,
    or one of his bots (SCANNER_BOT_SUBMIT_MARKERS) on his behalf: a bot's mark
    shows in his Brief's "Bots changed" card with Undo. The audit log keeps the
    record as it was before."""
    from . import submitted
    from .record_api import _deliver
    nid = _require_notice(notice_id)
    audit.set_before(request, {"submitted": submitted.get(nid)})
    try:
        out = submitted.mark(nid, who.name, body.submitted_on, body.total_price,
                             body.proposal_file, body.contracting_officer,
                             _profile_id(body.profile_id), by_bot=not who.is_owner)
    except submitted.SubmitError as e:
        raise HTTPException(e.status, e.message)
    background.add_task(_deliver)
    return out if who.is_owner else submitted.for_bot(out)


@app.get("/opportunities/{notice_id}/submitted")
def get_submitted(notice_id: str, who: Who = Depends(_submit_reader)) -> dict:
    from . import submitted
    out = submitted.get(_require_notice(notice_id))
    return {"submitted": out if who.is_owner or out is None else submitted.for_bot(out)}


@app.delete("/opportunities/{notice_id}/submitted")
def unmark_submitted(notice_id: str, background: BackgroundTasks, request: Request,
                     who: Who = Depends(owner)) -> dict:
    """Take back a Mark submitted entered by mistake. The status stays as it is."""
    from . import submitted
    from .record_api import _deliver
    nid = _require_notice(notice_id)
    audit.set_before(request, {"submitted": submitted.get(nid)})
    ok = submitted.unmark(nid, who.name)
    if ok:
        background.add_task(_deliver)
    return {"ok": ok}


@app.post("/opportunities/{notice_id}/submitted/undo-bot")
def undo_bot_submitted(notice_id: str, background: BackgroundTasks, request: Request,
                       who: Who = Depends(owner)) -> dict:
    """Undo a bot's Mark submitted (the Brief's "Bots changed" card). A record the bot
    made goes; a record of Julio's that the bot changed goes back to how he left it."""
    from . import submitted
    from .record_api import _deliver
    nid = _require_notice(notice_id)
    audit.set_before(request, {"submitted": submitted.get(nid)})
    done = submitted.undo_bot_mark(nid, who.name)
    if done is None:
        raise HTTPException(409, "there's no bot mark on this bid to undo")
    background.add_task(_deliver)
    return {"ok": True, "result": done, "submitted": submitted.get(nid)}


class StaleIn(BaseModel):
    note: Optional[str] = Field(default=None, max_length=500)


@app.put("/opportunities/{notice_id}/submitted/stale")
def mark_submitted_stale(notice_id: str, background: BackgroundTasks, request: Request,
                         body: Optional[StaleIn] = None, who: Who = Depends(_submit_reader)) -> dict:
    """Stale, no award found: the bid leaves the Submitted count. Its status, its record
    and its award watch stay."""
    from . import submitted
    return _change_stale(notice_id, background, request, who,
                         lambda nid: submitted.mark_stale(nid, who.name, body.note if body else None))


@app.delete("/opportunities/{notice_id}/submitted/stale")
def clear_submitted_stale(notice_id: str, background: BackgroundTasks, request: Request,
                          who: Who = Depends(_submit_reader)) -> dict:
    """Not stale after all: the bid goes back in the Submitted list."""
    from . import submitted
    return _change_stale(notice_id, background, request, who, lambda nid: submitted.clear_stale(nid, who.name))


def _change_stale(notice_id: str, background: BackgroundTasks, request: Request, who: Who, change) -> dict:
    from . import submitted
    from .record_api import _deliver
    nid = _require_notice(notice_id)
    audit.set_before(request, {"submitted": submitted.get(nid)})
    try:
        out = change(nid)
    except submitted.SubmitError as e:
        raise HTTPException(e.status, e.message)
    background.add_task(_deliver)
    return out if who.is_owner else submitted.for_bot(out)


@app.get("/audit-log")
def audit_log_list(since: Optional[datetime] = None, until: Optional[datetime] = None,
                   actor: Optional[str] = Query(default=None, max_length=64),
                   notice_id: Optional[str] = Query(default=None, max_length=64),
                   failed: bool = False, limit: int = Query(default=200, ge=1, le=1000),
                   who: Who = Depends(owner)) -> dict:
    """The audit log (like AWS CloudTrail): every change anyone asked the API for,
    bots and Julio, allowed or refused, newest first. Owner only."""
    return {"items": audit.recent(_utc_param(since), _utc_param(until), actor, notice_id, failed, limit)}


@app.get("/submitted-bids")
def submitted_bids_list(who: Who = Depends(_submit_reader)) -> dict:
    """Everything marked submitted, newest first, prices included (Julio and his bots):
    `items` are Revenue bids, `responses` market research responses, and `stale` bids
    marked stale with no award found."""
    from . import submitted
    lists = {"items": submitted.list_all(), "responses": submitted.list_responses(), "stale": submitted.list_stale()}
    return lists if who.is_owner else {k: [submitted.for_bot(i) for i in v] for k, v in lists.items()}


class DebriefIn(BaseModel):
    received_on: date
    kind: str = Field(default="award", pattern="^(award|exclusion)$")
    stated_deadline: Optional[date] = None


class DebriefSentIn(BaseModel):
    sent_on: Optional[date] = None


def _debrief(fn, *args):
    from . import debrief
    try:
        return fn(*args)
    except debrief.DebriefError as e:
        raise HTTPException(e.status, e.message)


@app.put("/opportunities/{notice_id}/debrief")
def set_debrief(notice_id: str, body: DebriefIn, who: Who = Depends(owner)) -> dict:
    """Julio: the award (or exclusion) notice reached him on this day. Sets the
    "Debrief request due" deadline (the notice's own date, else 3 days later) and
    returns a request drafted for him to send himself."""
    from . import debrief
    return {"debrief": _debrief(debrief.set_notice, _require_notice(notice_id), who.name,
                                body.received_on, body.kind, body.stated_deadline)}


@app.get("/opportunities/{notice_id}/debrief")
def get_debrief(notice_id: str, who: Who = Depends(owner)) -> dict:
    from . import debrief
    return {"debrief": debrief.get(_require_notice(notice_id))}


@app.post("/opportunities/{notice_id}/debrief/sent")
def debrief_sent(notice_id: str, body: Optional[DebriefSentIn] = None, who: Who = Depends(owner)) -> dict:
    """Julio sent the request himself: the deadline comes off and the alerts stop."""
    from . import debrief
    return {"debrief": _debrief(debrief.mark_sent, _require_notice(notice_id), body.sent_on if body else None)}


@app.delete("/opportunities/{notice_id}/debrief")
def delete_debrief(notice_id: str, who: Who = Depends(owner)) -> dict:
    from . import debrief
    return {"ok": debrief.remove(_require_notice(notice_id))}


@app.get("/opportunities/{notice_id}/award-watch")
def get_award_watch(notice_id: str, who: Who = Depends(owner)) -> dict:
    """Award watch (bid tracking part 2): who SAM or USAspending says won this
    submitted bid, and the Won or Lost it suggests. Confirm with the usual status."""
    from . import award_watch
    return {"award_watch": award_watch.get(_require_notice(notice_id))}


@app.post("/opportunities/{notice_id}/award-watch/check")
def check_award_watch(notice_id: str, who: Who = Depends(owner)) -> dict:
    """Look now instead of waiting for the daily pass (a few USAspending requests)."""
    from . import award_intel, award_watch, awards
    notice_id = _require_notice(notice_id)
    profile, cfg = award_intel.profile_config()
    try:
        award_watch.check(notice_id, profile, awards.client_for(cfg), cfg)
    except LookupError:
        raise HTTPException(409, "mark the bid submitted first")
    return {"award_watch": award_watch.get(notice_id)}


@app.post("/opportunities/{notice_id}/award-watch/dismiss")
def dismiss_award_watch(notice_id: str, who: Who = Depends(owner)) -> dict:
    """The award found isn't this bid's: forget it and keep watching."""
    from . import award_watch
    out = award_watch.dismiss(_require_notice(notice_id))
    if out is None:
        raise HTTPException(404, "nothing found for this bid yet")
    return {"award_watch": out}


@app.post("/opportunities/{notice_id}/award-watch/stop")
def stop_award_watch(notice_id: str, who: Who = Depends(owner)) -> dict:
    """Stop watching this bid."""
    from . import award_watch
    return {"award_watch": award_watch.stop(_require_notice(notice_id))}


@app.get("/opportunities/{notice_id}/decisions")
def notice_decisions(notice_id: str, who: Who = Depends(owner)) -> dict:
    """Every Jev call and bot status or proposal on this bid, oldest first:
    what was offered, the pick, whether it stuck and how the bid ended."""
    from . import decisions
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "items": decisions.for_notice(notice_id)}


@app.get("/bots")
def bots(who: str = Depends(caller)) -> dict:
    """What each author (bot or person) has written, for the Bots screen."""
    out: dict[str, dict] = {}
    with engine.connect() as conn:
        for table, key, ts in ((feedback, "feedback", feedback.c.created_at),
                               (annotations, "annotations", annotations.c.created_at),
                               (proposals, "proposals", proposals.c.created_at)):
            for author, n, last in conn.execute(select(table.c.author, func.count(), func.max(ts))
                                                .group_by(table.c.author)):
                d = out.setdefault(author or "unknown", {"feedback": 0, "annotations": 0,
                                                         "proposals": 0, "last_active": None})
                d[key] = n
                last = _iso(last)
                if last and (d["last_active"] is None or last > d["last_active"]):
                    d["last_active"] = last
        pending = conn.execute(select(func.count()).select_from(proposals)
                               .where(proposals.c.status == "pending")).scalar() or 0
    from .credentials import bot_names
    known = sorted(bot_names())
    for name in known:
        out.setdefault(name, {"feedback": 0, "annotations": 0, "proposals": 0, "last_active": None})
    return {"authors": [{"name": k, "is_bot": k in known, **v} for k, v in sorted(out.items())],
            "pending_proposals": pending}


def _mask_email(addr: str) -> str:
    user, _, domain = addr.partition("@")
    return (user[:1] + "•••@" + domain) if domain else "•••"


@app.get("/settings")
def settings_view(who: str = Depends(caller)) -> dict:
    """Read-only view of how the scanner is set up. Never includes secrets."""
    from .ingest import api_budget
    profiles = load_profiles()
    pid = next(iter(profiles))
    p = profiles[pid]
    notify_cfg = p.get("notify") or {}
    email = notify_cfg.get("email") or {}
    webhook = notify_cfg.get("webhook") or {}
    budget = api_budget()
    budget["last_call"] = _iso(budget["last_call"])
    return {
        "profile": {k: v for k, v in p.items() if not k.startswith("_")},
        "profile_file": f"config/profiles/{Path(p['_path']).name}",
        "system": {
            "interval_hours": settings.interval_hours, "digest_hour": settings.digest_hour,
            "timezone": settings.tz, "public_url": settings.public_base_url,
            "email": {"enabled": bool(email.get("enabled")), "daily_digest": bool(email.get("daily_digest")),
                      "recipients": [_mask_email(a) for a in email.get("to") or []],
                      "smtp_configured": bool(settings.smtp_host and settings.smtp_user)},
            "webhook": {"enabled": bool(webhook.get("enabled")), "configured": bool(settings.webhook_url),
                        "signed": bool(settings.webhook_secret), "min_score": webhook.get("min_score")},
            "sam_api": {"key_configured": bool(settings.sam_api_key),
                        "daily_calls": settings.sam_api_daily_calls, "budget": budget,
                        "key_daily_cap": settings.sam_api_key_daily_cap,
                        "max_per_run": settings.sam_api_max_per_run,
                        "status": samcalls.key_status()["status"]},
            "bots": sorted(set(settings.api_tokens.values())),
            "docs_public": settings.public_docs,
            "session_secret_set": bool(settings.session_secret),
            "build": buildinfo.get(),
        },
    }


def _require_notice(notice_id: str) -> str:
    """Return the permanent notice id, accepting an amendment's SAM notice id."""
    with engine.connect() as conn:
        canon = canonical_notice_id(conn, notice_id)
    if not canon:
        raise HTTPException(404, "notice not found")
    return canon


# ---- GPR source: /gpr/* (scanner/gpr_api.py) ----
from .gpr_api import make_board_router as _gpr_board_router  # noqa: E402
from .gpr_api import make_router as _gpr_router  # noqa: E402
app.include_router(_gpr_router(caller))
app.include_router(_gpr_board_router(caller))
# ---- end GPR ----

# ---- Shared bid record: facts, brief, status proposals, subscriptions (docs/bots.md) ----
from .record_api import make_router as _record_router  # noqa: E402
app.include_router(_record_router(auth, owner, owner_or_answerer, lambda nid: _require_notice(nid)))

# ---- Outreach & Quotes: contacts, email trail, kill gate (scanner/outreach.py) ----
from .outreach_api import make_router as _outreach_router  # noqa: E402
app.include_router(_outreach_router(auth, lambda nid: _require_notice(nid)))

# ---- Distributor credit lines and quote requests (scanner/distributors.py) ----
from .distributors_api import make_router as _distributors_router  # noqa: E402
app.include_router(_distributors_router(auth))

from .portals_api import make_router as _portals_router  # noqa: E402
app.include_router(_portals_router(auth))

# ---- Expiring-contract re-compete radar (scanner/recompetes.py) ----
from .recompetes_api import make_router as _recompetes_router  # noqa: E402
app.include_router(_recompetes_router(auth))
# ---- Bid readiness countdown and hygiene archive (scanner/readiness.py) ----
from .readiness_api import make_router as _readiness_router  # noqa: E402
app.include_router(_readiness_router(auth, lambda nid: _require_notice(nid)))

# ---- Attachment PDF trap pre-parser (scanner/attachments.py) ----
from .attachments_api import make_router as _attachments_router  # noqa: E402
app.include_router(_attachments_router(auth))

from .portal_email_api import make_router as _portal_email_router  # noqa: E402
app.include_router(_portal_email_router(auth))

# ---- Waiting on Julio: staged work that needs his yes (scanner/actions.py) ----
from .actions_api import make_router as _actions_router  # noqa: E402
app.include_router(_actions_router(auth, lambda nid: _require_notice(nid)))

# ---- Contract work record: the 12 fields per contract being worked (scanner/work_record.py) ----
from .work_record import make_router as _work_record_router  # noqa: E402
app.include_router(_work_record_router(auth, auth_readonly, lambda nid: _require_notice(nid)))

# ---- Status box on Pursuing and Interested (scanner/status_box.py, Dec 27) ----
from .portal_guard import make_router as _portal_guard_router  # noqa: E402
app.include_router(_portal_guard_router(auth_readonly))

from .status_box import make_router as _status_box_router  # noqa: E402
app.include_router(_status_box_router(auth, auth_readonly, lambda nid: _require_notice(nid)))

# ---- Team profiles: Julio's own IAM (scanner/profiles.py) ----
def root(who: Who = Depends(auth)) -> Who:
    """Julio only: the root account manages the team. No profile can, admin or not."""
    if not who.is_root:
        raise HTTPException(403, "only Julio (the root account) manages team profiles")
    return who


class ProfileIn(BaseModel):
    model_config = {"extra": "forbid"}
    username: Optional[str] = Field(default=None, max_length=32)
    display_name: Optional[str] = Field(default=None, max_length=120)
    email: Optional[str] = Field(default=None, max_length=254)
    role: Optional[str] = Field(default=None, description="viewer (default) | member | admin")
    active: Optional[bool] = None


def _team(fn, *a):
    from . import profiles
    try:
        return fn(*a)
    except profiles.ProfileError as e:
        raise HTTPException(e.status, e.message) from None


@app.get("/timings")
def timings(who: Who = Depends(owner)) -> dict:
    """Dec 26: how long each route has taken since the server started (or the
    last reset): median, 90th percentile and slowest, in milliseconds."""
    return timing.snapshot()


@app.post("/timings/reset")
def timings_reset(who: Who = Depends(owner)) -> dict:
    """Start the timings over, e.g. right before checking a page after a change."""
    timing.clear()
    return timing.snapshot()


@app.get("/team")
def team_list(include_removed: bool = False, who: Who = Depends(owner)) -> dict:
    """Everyone with a profile. Julio and admins can read it; only Julio changes it."""
    from . import profiles
    items = profiles.listing(include_removed)
    return {"root": settings.dashboard_user, "roles": list(profiles.ROLES), "count": len(items), "items": items}


@app.post("/team", status_code=201)
def team_create(body: ProfileIn, who: Who = Depends(root)) -> dict:
    """Make a profile. It starts as a viewer unless Julio picks a role, and it can't
    sign in until he sets its password on the laptop: python -m scanner team set-password NAME"""
    from . import profiles
    return _team(profiles.create, body.model_dump(exclude_unset=True), who.name)


@app.patch("/team/{username}")
def team_change(username: str, body: ProfileIn, who: Who = Depends(root)) -> dict:
    """Change a profile's name, email, role, or turn it off (active: false) and on again."""
    from . import profiles
    data = body.model_dump(exclude_unset=True)
    data.pop("username", None)
    return _team(profiles.change, username, data, who.name)


@app.post("/team/{username}/remove")
def team_remove(username: str, who: Who = Depends(root)) -> dict:
    """Remove a profile for good. It can't sign in again; its log lines stay."""
    from . import profiles
    return _team(profiles.remove, username, who.name)


# ---- Blockers and drafts per contract (scanner/contract_items.py, scanner/mailbox_drafts.py) ----
from .mailbox_drafts import make_router as _mailbox_router  # noqa: E402
app.include_router(_mailbox_router(auth, auth_readonly))      # /drafts/ready before /drafts/{id}
from .send_approve import make_router as _send_router  # noqa: E402
app.include_router(_send_router(auth, auth_readonly))         # /drafts/send-queue before /drafts/{id}
from .send_digest import make_router as _digest_router  # noqa: E402
app.include_router(_digest_router(auth_readonly))
from .send_lane import make_router as _lane_router  # noqa: E402
app.include_router(_lane_router(auth, auth_readonly, lambda nid: _require_notice(nid)))
from .contract_items import make_router as _items_router  # noqa: E402
app.include_router(_items_router(auth, auth_readonly, lambda nid: _require_notice(nid)))

# The dashboard (installable web app). Mounted last so API routes win.
if STATIC_DIR.is_dir():
    app.mount("/app", StaticFiles(directory=STATIC_DIR, html=True), name="app")
