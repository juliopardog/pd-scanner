"""The audit log, like AWS CloudTrail.

Every request that can change something (anything but GET, HEAD and OPTIONS)
gets one audit_log row: who sent it (bot, Julio or anonymous), what it asked for,
when, from where, what it sent and what came back, and whether it was allowed.
Refused and failed requests are logged too. It sits around the whole app, so
every write any bot makes is covered, whatever route it uses.

Passwords, tokens, keys and secrets are redacted before anything is stored.
Routes that know the record as it was before the change can hand it over with
set_before(request, ...); Mark submitted does. Nothing in the app edits or
deletes these rows; GET /audit-log (owner only) reads them.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from starlette.concurrency import run_in_threadpool

from .config import settings
from .db import audit_log, engine, utcnow
from .sensitive import FORBIDDEN, contains_secret

log = logging.getLogger(__name__)

READS = {"GET", "HEAD", "OPTIONS"}
CAP = 16_384          # bytes kept of each request and response body
_SECRET_KEY = re.compile(rf"{FORBIDDEN.pattern}|pass|authori[sz]ation|cookie|session", re.I)
REDACTED = "[redacted]"


def _secret_loc(loc: Any) -> bool:
    return isinstance(loc, (list, tuple)) and any(isinstance(p, str) and _SECRET_KEY.search(p) for p in loc)


def redact(v: Any) -> Any:
    if isinstance(v, dict):
        if "input" in v and ("loc" in v or "type" in v):
            # A validation error echoes what was sent: drop it where the field is a secret,
            # and anywhere the echo itself is a dict holding one.
            v = {**v, "input": REDACTED if _secret_loc(v.get("loc")) else v["input"]}
        return {k: (REDACTED if isinstance(k, str) and _SECRET_KEY.search(k) else redact(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [redact(x) for x in v]
    if isinstance(v, str) and contains_secret(v):
        return REDACTED
    return v


def _body(raw: bytes, content_type: str, truncated: bool) -> Optional[Any]:
    if not raw:
        return None
    if "json" in content_type:
        try:
            return redact(json.loads(raw))
        except ValueError:
            if truncated:
                # The cut may hide the end of a credential or its URL delimiter.
                return {"_note": "Truncated JSON (not stored)"}
    if "multipart" in content_type:
        return {"_note": f"file upload, {len(raw)} bytes{' or more' if truncated else ''} (not stored)"}
    if "text" in content_type or "json" in content_type or "urlencoded" in content_type:
        text = raw.decode("utf-8", "replace")
        if _SECRET_KEY.search(text) or contains_secret(text):
            return {"_note": f"{len(raw)} bytes of text that may hold a secret (not stored)"}
        return {"_text": text + (" [cut]" if truncated else "")}
    return {"_note": f"{len(raw)} bytes{' or more' if truncated else ''} of {content_type or 'data'} (not stored)"}


def set_before(request, before: Any) -> None:
    """A route's record of how things stood before its change, for the audit row."""
    try:
        request.state.audit_before = redact(before)
    except Exception:       # never let auditing break a request
        pass


def set_who(request, name: str, kind: str) -> None:
    try:
        request.state.audit_who = (name, kind)
    except Exception:
        pass


def write_item(request, *, event: str, path: str, notice_id: Optional[str], status: int,
               sent: Any, response: Any, error: Optional[str] = None) -> None:
    """One audit row for one item of a group request (Accept all on Needs Julio), so
    each item is logged as if it had been its own request: same who, where and when.
    The group request itself still gets its own row from the middleware."""
    try:
        state = getattr(request, "state", None)
        who = getattr(state, "audit_who", None) or ("anonymous", "anonymous")
        scope = request.scope
        write(dict(
            at=utcnow(), actor=str(who[0])[:64], actor_kind=str(who[1])[:16], event=event[:255],
            method=event.split(" ", 1)[0][:10], path=path[:1024],
            notice_id=str(notice_id)[:64] if notice_id else None, status=status,
            error=error[:2000] if error else None, source_ip=_client_ip(scope),
            user_agent=_header(scope, b"user-agent")[:255] or None,
            request=redact(sent), response=redact(response), before=None,
        ))
    except Exception:       # never let auditing break a request
        log.exception("audit item write failed for %s", path)


def _client_ip(scope) -> Optional[str]:
    for k, v in scope.get("headers") or []:
        if k == b"x-forwarded-for" and v.strip():
            return v.decode("latin-1").split(",")[-1].strip()[:64]
    c = scope.get("client")
    return c[0][:64] if c else None


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or []:
        if k == name:
            return v.decode("latin-1")
    return ""


def write(row: dict) -> None:
    try:
        with engine.begin() as c:
            c.execute(audit_log.insert().values(**row))
    except Exception:
        log.exception("audit log write failed for %s %s", row.get("method"), row.get("path"))


class AuditMiddleware:
    """Pure ASGI, so it can see the request and response bodies without consuming them."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method", "GET") in READS:
            return await self.app(scope, receive, send)
        req, resp = bytearray(), bytearray()
        seen = {"req_more": False, "resp_more": False, "status": None, "ctype": ""}

        async def recv():
            msg = await receive()
            if msg.get("type") == "http.request":
                chunk = msg.get("body", b"")
                room = CAP - len(req)
                req.extend(chunk[:max(room, 0)])
                if len(chunk) > room:
                    seen["req_more"] = True
            return msg

        async def snd(msg):
            if msg.get("type") == "http.response.start":
                seen["status"] = msg.get("status")
                for k, v in msg.get("headers") or []:
                    if k.lower() == b"content-type":
                        seen["ctype"] = v.decode("latin-1")
            elif msg.get("type") == "http.response.body":
                chunk = msg.get("body", b"")
                room = CAP - len(resp)
                resp.extend(chunk[:max(room, 0)])
                if len(chunk) > room:
                    seen["resp_more"] = True
            await send(msg)

        try:
            await self.app(scope, recv, snd)
        finally:
            state = scope.get("state") or {}
            who = state.get("audit_who") or ("anonymous", "anonymous")
            route = scope.get("route")
            event = f"{scope.get('method')} {getattr(route, 'path', None) or scope.get('path', '')}"
            params = scope.get("path_params") or {}
            status = seen["status"] or 500
            response = _body(bytes(resp), seen["ctype"], seen["resp_more"])
            error = None
            if status >= 400:
                d = response.get("detail") if isinstance(response, dict) else None
                error = (d if isinstance(d, str) else json.dumps(d) if d is not None else f"HTTP {status}")[:2000]
            row = dict(
                at=utcnow(), actor=str(who[0])[:64], actor_kind=str(who[1])[:16], event=event[:255],
                method=scope.get("method"), path=scope.get("path", "")[:1024],
                notice_id=(str(params["notice_id"])[:64] if params.get("notice_id") else None),
                status=status, error=error, source_ip=_client_ip(scope),
                user_agent=_header(scope, b"user-agent")[:255] or None,
                request=_body(bytes(req), _header(scope, b"content-type"), seen["req_more"]),
                response=response, before=state.get("audit_before"),
            )
            await run_in_threadpool(write, row)


def recent(since=None, until=None, actor: Optional[str] = None, notice_id: Optional[str] = None,
           failed: bool = False, limit: int = 200) -> list[dict]:
    from sqlalchemy import select
    from .db import as_utc
    q = select(audit_log).order_by(audit_log.c.at.desc(), audit_log.c.id.desc()).limit(max(1, min(limit, 1000)))
    if since is not None:
        q = q.where(audit_log.c.at >= since)
    if until is not None:
        q = q.where(audit_log.c.at <= until)
    if actor:
        q = q.where(audit_log.c.actor == actor)
    if notice_id:
        q = q.where(audit_log.c.notice_id == notice_id)
    if failed:
        q = q.where(audit_log.c.status >= 400)
    with engine.connect() as c:
        rows = c.execute(q).all()
    out = []
    for r in rows:
        d = dict(r._mapping)
        at = as_utc(d["at"])
        d["at"] = at.isoformat() if at else None
        d["actor_name"] = settings.display_name(d["actor"])
        out.append(d)
    return out
