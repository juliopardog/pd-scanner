"""Keyless SAM.gov amendment / cancellation watcher (Gap 2).

The bulk CSV and the keyed API only show a change when a changed notice is
posted again. They never show a cancellation, an attachment swap, or the full
version chain, and they can't say "we could not check". Once a day this module
re-checks every tracked notice on SAM.gov's public endpoints (no key, no quota):

  detail     /opps/v2/opportunities/{id}               deadline, set-aside, title, text
  history    /opps/v2/opportunities/{id}/history       every version, cancel flag
  resources  /opps/v3/opportunities/{id}/resources     attachments + links
  download   /opps/v3/opportunities/resources/files/{rid}/download (via documents.py)

Rules (docs/SCAN_GAPS_SPEC.md, Gap 2):

* Tracked = latest label in `watch.track_labels`, or no label and the notice
  scores "interested"; at most `grace_days` past its deadline.
* The current posting is the `latest="1"` version with the HIGHEST `index`
  (history can hold two chains both flagged latest, e.g. a presolicitation and
  the solicitation). SAM's `+00` timestamps are normalized before parsing.
* A version is not an amendment. The amendment number comes from attachment
  names or the title ("Amendment 0002", "... 0001.docx"). If none is visible
  the `modify` versions are counted and marked "verify".
* Each good check stores a snapshot; the next one is diffed against it (new
  version, deadline as an instant, set-aside, title, description hash,
  attachments by resourceId: new / size changed / removed, new link, cancelled).
* On changes: new attachments are read again (documents.py), and for notices
  labelled in `watch.alert_labels` a "RE-VALIDATION REQUIRED" email + webhook
  (`opportunity.updated`, alert_label "Amendment to <sol#>", diff list) is sent.
  Other notices are only logged (`watch_events`).
* Manual values (deadline, amendment number in `notice_watch.manual_*`) and
  labels are never overwritten; a SAM change is reported next to them.
* A failed or 404 history / detail / resources call sets the notice UNKNOWN
  ("... not 'no change'"), keeps the last good snapshot, and is retried on the
  next scan. A failed check never reports "no change".
* A deadline given as a date with no time is taken as 11:59 PM ET, LOW confidence.

Calls go >= 1 s apart, are retried up to 3 times, and are counted by kind with
`samcalls.CallCounter(KEYLESS)`.
"""
from __future__ import annotations

import hashlib
import html
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import and_, func, insert, or_, select, update

from .leads import LEAD_SOURCES, is_lead_source

from . import alerting, documents, notify
from .config import load_profiles, settings
from .db import (
    as_utc, engine, feedback, notice_documents, notice_watch, opportunities, runs, scores, utcnow,
    watch_events,
)
from .merge import remember_alias
from .samcalls import KEYLESS, CallCounter

BASE = "https://sam.gov/api/prod/opps"
DETAIL_URL = BASE + "/v2/opportunities/{id}"
HISTORY_URL = BASE + "/v2/opportunities/{id}/history"
RESOURCES_URL = BASE + "/v3/opportunities/{id}/resources"
ACCEPT = "application/hal+json, application/json"
PACE_SECONDS = 1.0          # at least this long between two SAM calls
RETRIES = 3                 # retries after the first try (so up to 4 calls)
TIME_BUDGET_SECONDS = 20 * 60
ET = ZoneInfo("America/New_York")

DEFAULTS = {"enabled": True, "track_labels": ["interested", "bid"], "alert_labels": ["interested", "bid"],
            "grace_days": 1, "max_notices": 150}

UNKNOWN_TEXT = {
    "history": "SAM history unavailable, amendment state UNKNOWN, not 'no change'",
    "detail": "SAM notice details unavailable, state UNKNOWN, not 'no change'",
    "resources": "SAM attachment list unavailable, attachment state UNKNOWN, not 'no change'",
}


def config(profile: dict) -> dict:
    return {**DEFAULTS, **(profile.get("watch") or {})}


# --------------------------------------------------------------- parsing ---

def parse_sam_dt(s: Optional[str]) -> Optional[datetime]:
    """SAM timestamps: '2026-12-01T17:10:12.107+00' (no minutes), '...Z', '...-05:00'."""
    if not s:
        return None
    v = str(s).strip().replace("Z", "+00:00")
    v = re.sub(r"([+-]\d{2})$", r"\1:00", v)          # '+00' -> '+00:00'
    v = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", v)   # '+0000' -> '+00:00'
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_deadline(response: Optional[str], tz: Optional[str] = None) -> tuple[Optional[datetime], Optional[str],
                                                                               Optional[str]]:
    """(instant in UTC, confidence, note) for SAM's response deadline."""
    if not response:
        return None, None, None
    v = str(response).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        local = datetime.fromisoformat(v).replace(hour=23, minute=59, tzinfo=ET)
        return (local.astimezone(timezone.utc), "LOW",
                "SAM gave a date with no time; assumed 11:59 PM ET, verify the real cutoff")
    dt = parse_sam_dt(v) if re.search(r"(Z|[+-]\d{2}(:?\d{2})?)$", v) else None
    if dt is not None:
        return dt, "HIGH", None
    try:
        naive = datetime.fromisoformat(v)
    except ValueError:
        return None, None, f"could not read SAM's deadline '{v[:40]}'"
    try:
        zone = ZoneInfo(tz) if tz else ET
    except Exception:
        zone = ET
    return (naive.replace(tzinfo=zone).astimezone(timezone.utc), "MEDIUM",
            f"SAM gave a time with no offset; read as {zone.key}")


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _flag(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes")


def current_version(history: list[dict]) -> Optional[dict]:
    """The `latest="1"` version with the highest index (several chains can be 'latest')."""
    latest = [h for h in history if _flag(h.get("latest")) and not _flag(h.get("deleted"))]
    if not latest:
        return None
    return max(latest, key=lambda h: int(h.get("index") or 0))


_AMEND_RX = re.compile(r"\bamend(?:ment)?s?\b[\s_#:.\-]*(?:no\.?|number|num\.?)?[\s_#:.\-]*[a-z]?0*(\d{1,4})\b",
                       re.I)
# "... 0001.docx": a zero-padded number standing alone right before the extension
_PADDED_RX = re.compile(r"(?:^|[\s_\-])0{2,3}([1-9]\d{0,2})(?=\.[a-z0-9]{2,5}$)", re.I)


def amendment_number(names: list[str], title: str = "", sol: str = "") -> tuple[Optional[int], Optional[str]]:
    """Highest official amendment number visible in attachment names, else the title.

    Matches "Amendment 9.pdf", "Amendment _7.pdf", "Amendment P0002.pdf",
    "36C24626B0031 0005.pdf", "... 0001.docx", "Amendment No. 3"."""
    sol_rx = re.compile(rf"{re.escape(sol)}[\s_\-]+[ap]?0*(\d{{1,4}})\b", re.I) if sol else None

    def scan(texts: list[str]) -> Optional[int]:
        found = []
        for t in texts:
            t = (t or "").strip()
            for rx in filter(None, (_AMEND_RX, sol_rx, _PADDED_RX)):
                found += [int(m) for m in rx.findall(t) if 0 < int(m) < 1000]
        return max(found) if found else None

    n = scan(names)
    if n:
        return n, "attachment"
    n = scan([title])
    if n:
        return n, "title"
    return None, None


def _desc_hash(detail: dict) -> Optional[str]:
    bodies = [d.get("body") or "" for d in detail.get("description") or [] if isinstance(d, dict)]
    if not bodies:
        return None
    text = html.unescape(re.sub(r"<[^>]+>", " ", "\n".join(bodies)))
    text = re.sub(r"\s+", " ", text).strip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def resources_list(body: dict) -> list[dict]:
    out = []
    for group in ((body or {}).get("_embedded") or {}).get("opportunityAttachmentList") or []:
        for a in group.get("attachments") or []:
            out.append(a)
    return out


def snapshot(history: list[dict], detail: dict, resources: list[dict], sol: str = "") -> dict:
    """What the next check is compared against. Attachments are keyed by resourceId."""
    cur = current_version(history) or {}
    d2 = detail.get("data2") or {}
    sol = sol or d2.get("solicitationNumber") or cur.get("solicitationNumber") or ""
    deadlines = ((d2.get("solicitation") or {}).get("deadlines") or {})
    due, confidence, note = parse_deadline(deadlines.get("response"), deadlines.get("responseTz"))
    files, links = {}, {}
    for a in resources:
        rid = a.get("resourceId") or a.get("attachmentId")
        if not rid or _flag(a.get("deletedFlag")):
            continue
        if (a.get("type") or "file") == "link":
            links[rid] = {"name": a.get("name") or a.get("description") or "", "uri": a.get("uri")}
        else:
            files[rid] = {"name": a.get("name") or "", "size": int(a.get("size") or 0),
                          "posted": a.get("postedDate")}
    chain_type = cur.get("procurementType")
    modifies = sum(1 for h in history if h.get("requestType") == "modify"
                   and (chain_type is None or h.get("procurementType") == chain_type) and not _flag(h.get("deleted")))
    title = d2.get("title") or cur.get("title") or ""
    number, basis = amendment_number([f["name"] for f in files.values()], title, sol)
    cancelled = bool(detail.get("cancelled")) or _flag(cur.get("cancelNotice"))
    return {
        "latest_id": cur.get("opportunityId") or detail.get("opportunityId") or detail.get("id"),
        "latest_index": int(cur.get("index") or 0) if cur else None,
        "latest_posted": _iso(parse_sam_dt(cur.get("postedDate"))),
        "version_ids": [h.get("opportunityId") for h in sorted(history, key=lambda h: int(h.get("index") or 0))],
        "modify_count": modifies,
        "solicitation_number": sol,
        "response_deadline": due.isoformat() if due else None,
        "response_tz": deadlines.get("responseTz"),
        "deadline_confidence": confidence,
        "deadline_note": note,
        "title": title,
        "set_aside": (d2.get("solicitation") or {}).get("setAside"),
        "description_sha256": _desc_hash(detail),
        "attachments": files,
        "links": links,
        "cancelled": cancelled,
        "amendment_number": number if number else modifies,
        "amendment_basis": basis or "versions",
        "amendment_verify": number is None,
    }


# ----------------------------------------------------------------- diffs ---

def _local(iso: Optional[str]) -> str:
    dt = parse_sam_dt(iso) if iso else None
    if dt is None:
        return "none"
    d = dt.astimezone(ET)
    return f"{d:%Y-%m-%d} {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'} ET"


def diff(old: Optional[dict], new: dict, manual_deadline: Optional[datetime] = None) -> list[dict]:
    """Changes between two snapshots, oldest first. An empty old snapshot is a baseline."""
    out: list[dict] = []

    def add(kind, text, before=None, after=None, rid=None):
        d = {"kind": kind, "text": text, "old": before, "new": after}
        if rid:
            d["rid"] = rid
        out.append(d)

    if not old:
        if new.get("cancelled"):
            add("cancelled", "Notice is CANCELLED on SAM.gov", False, True)
        return out
    old_ids = set(old.get("version_ids") or [])
    added = [v for v in new.get("version_ids") or [] if v not in old_ids]
    if added or old.get("latest_id") != new.get("latest_id"):
        add("new_version", f"New SAM version posted (index {new.get('latest_index')}, "
                           f"{_local(new.get('latest_posted'))}); a version is not always an amendment",
            old.get("latest_id"), new.get("latest_id"))
    o, n = parse_sam_dt(old.get("response_deadline")), parse_sam_dt(new.get("response_deadline"))
    if o != n:                                   # instants, not strings
        text = f"Response deadline changed: {_local(old.get('response_deadline'))} -> " \
               f"{_local(new.get('response_deadline'))}"
        if new.get("deadline_confidence") == "LOW":
            text += f" ({new.get('deadline_note')})"
        if manual_deadline is not None:
            text += f"; your hand-entered date {_local(manual_deadline.isoformat())} was kept"
        add("deadline_changed", text, old.get("response_deadline"), new.get("response_deadline"))
    if (old.get("set_aside") or None) != (new.get("set_aside") or None):
        add("set_aside_changed", f"Set-aside changed: {old.get('set_aside') or 'none'} -> "
                                 f"{new.get('set_aside') or 'none'}", old.get("set_aside"), new.get("set_aside"))
    if (old.get("title") or "") != (new.get("title") or ""):
        add("title_changed", f"Title changed: '{old.get('title')}' -> '{new.get('title')}'",
            old.get("title"), new.get("title"))
    if old.get("description_sha256") != new.get("description_sha256"):
        add("description_changed", "Description text changed", old.get("description_sha256"),
            new.get("description_sha256"))
    oa, na = old.get("attachments") or {}, new.get("attachments") or {}
    for rid, a in na.items():
        if rid not in oa:
            add("attachment_added", f"New attachment: {a['name']}", None, a.get("size"), rid)
        elif int(oa[rid].get("size") or 0) != int(a.get("size") or 0):
            add("attachment_size_changed", f"Attachment changed: {a['name']} "
                                           f"({oa[rid].get('size')} -> {a.get('size')} bytes)",
                oa[rid].get("size"), a.get("size"), rid)
    for rid, a in oa.items():
        if rid not in na:
            add("attachment_removed", f"Attachment removed: {a['name']}", a.get("size"), None, rid)
    ol = old.get("links") or {}
    for rid, link in (new.get("links") or {}).items():
        if rid not in ol:
            add("link_added", f"New link: {link.get('name') or link.get('uri')}", None, link.get("uri"), rid)
    if new.get("cancelled") and not old.get("cancelled"):
        add("cancelled", "Notice is CANCELLED on SAM.gov", False, True)
    return out


# ------------------------------------------------------------------ HTTP ---

class CheckFailed(Exception):
    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail = kind, detail


class SamClient:
    """Keyless SAM calls: Accept header, >= PACE_SECONDS apart, up to RETRIES retries, counted."""

    def __init__(self, client: httpx.Client, counter: CallCounter,
                 sleep: Callable[[float], None] = time.sleep, pace: Optional[float] = None):
        self.client, self.counter, self.sleep = client, counter, sleep
        self.pace = PACE_SECONDS if pace is None else pace
        self._last = 0.0

    def _wait(self) -> None:
        gap = time.monotonic() - self._last
        if self._last and gap < self.pace:
            self.sleep(self.pace - gap)
        self._last = time.monotonic()

    def get_json(self, kind: str, url: str) -> dict:
        last = "no response"
        for attempt in range(RETRIES + 1):
            self._wait()
            try:
                r = self.client.get(url, headers={"Accept": ACCEPT})
            except httpx.HTTPError as e:
                self.counter.record(kind, ok=False)
                last = type(e).__name__
                continue
            if r.status_code == 200:
                try:
                    body = r.json()
                except ValueError:
                    self.counter.record(kind, ok=False)
                    last = "not JSON"
                    continue
                self.counter.record(kind, ok=True)
                return body
            self.counter.record(kind, ok=False)
            last = f"HTTP {r.status_code}"
            if r.status_code in (400, 401, 403, 404, 410):   # retrying won't help
                break
        raise CheckFailed(kind, last)


# ------------------------------------------------------------- tracking ---

def _latest_labels(conn, pid: str) -> dict[str, str]:
    from .botmoves import counts   # undone rows and held bot no-bids do not count yet
    latest = (select(feedback.c.notice_id, func.max(feedback.c.id).label("fid"))
              .where(feedback.c.profile_id == pid, counts()).group_by(feedback.c.notice_id).subquery())
    return dict(conn.execute(select(feedback.c.notice_id, feedback.c.label)
                             .join(latest, feedback.c.id == latest.c.fid)).all())


def tracked(profiles: dict[str, dict], now: Optional[datetime] = None,
            notice_ids: Optional[list[str]] = None, only_unknown: bool = False) -> list[dict]:
    """Notices to check: [{notice_id, profile_id, stage, alert}], label-tracked first."""
    now = now or datetime.now(timezone.utc)
    out: dict[str, dict] = {}
    with engine.connect() as conn:
        for pid, profile in profiles.items():
            cfg = config(profile)
            if not cfg["enabled"] and notice_ids is None:
                continue
            labels = _latest_labels(conn, pid)
            cutoff = now - timedelta(days=int(cfg["grace_days"]))
            q = (select(opportunities.c.notice_id, opportunities.c.response_deadline, scores.c.bucket,
                        scores.c.rejected_by, scores.c.score, notice_watch.c.manual_deadline,
                        notice_watch.c.status)
                 .join(scores, and_(scores.c.notice_id == opportunities.c.notice_id, scores.c.profile_id == pid))
                 .outerjoin(notice_watch, notice_watch.c.notice_id == opportunities.c.notice_id)
                 .where(or_(opportunities.c.source.is_(None),
                            opportunities.c.source.notin_(LEAD_SOURCES))))
            if notice_ids is not None:
                q = q.where(opportunities.c.notice_id.in_(notice_ids))
            rows = []
            for r in conn.execute(q):
                label = labels.get(r.notice_id)
                if notice_ids is None:
                    if label is not None and label not in cfg["track_labels"]:
                        continue
                    if label is None and not (r.bucket == "interested" and r.rejected_by is None):
                        continue
                    due = as_utc(r.manual_deadline) or as_utc(r.response_deadline)
                    if due is not None and due < cutoff:
                        continue
                    if only_unknown and r.status != "UNKNOWN":
                        continue
                rows.append((0 if label in cfg["track_labels"] else 1, -(r.score or 0), r.notice_id,
                             label, label in cfg["alert_labels"]))
            for _, _, nid, label, alert in sorted(rows)[: int(cfg["max_notices"])]:
                out.setdefault(nid, {"notice_id": nid, "profile_id": pid, "stage": label or "score",
                                     "alert": alert})
    return sorted(out.values(), key=lambda t: (not t["alert"], t["stage"] == "score"))


# ----------------------------------------------------------------- check ---

def _watch_row(conn, notice_id: str) -> Optional[dict]:
    r = conn.execute(select(notice_watch).where(notice_watch.c.notice_id == notice_id)).first()
    return dict(r._mapping) if r else None


def _save_watch(conn, notice_id: str, values: dict) -> None:
    if conn.execute(select(notice_watch.c.notice_id).where(notice_watch.c.notice_id == notice_id)).first():
        conn.execute(update(notice_watch).where(notice_watch.c.notice_id == notice_id).values(**values))
    else:
        conn.execute(insert(notice_watch).values(notice_id=notice_id, first_checked_at=values.get(
            "last_checked_at"), **values))


def check_notice(sam: SamClient, notice_id: str, now: Optional[datetime] = None) -> dict:
    """Check one notice. Returns {status, diffs, snapshot?, detail}; stores the outcome."""
    now = now or utcnow()
    with engine.connect() as conn:
        opp = conn.execute(select(opportunities.c.sam_notice_id, opportunities.c.solicitation_number,
                                  opportunities.c.source)
                           .where(opportunities.c.notice_id == notice_id)).first()
        prev = _watch_row(conn, notice_id) or {}
    if opp is not None and is_lead_source(opp.source):
        return {"status": "OK", "diffs": [], "detail": "not a SAM notice; not checked",
                "snapshot": prev.get("snapshot")}
    sam_id = prev.get("sam_latest_id") or (opp.sam_notice_id if opp else None) or notice_id
    sol = (opp.solicitation_number if opp else None) or ""
    try:
        hist = sam.get_json("history", HISTORY_URL.format(id=sam_id)).get("history") or []
        cur = current_version(hist)
        if cur is None:
            raise CheckFailed("history", "no current version in the history")
        latest_id = cur["opportunityId"]
        detail = sam.get_json("detail", DETAIL_URL.format(id=latest_id))
        res = resources_list(sam.get_json("resources", RESOURCES_URL.format(id=latest_id)))
    except CheckFailed as e:
        text = f"{UNKNOWN_TEXT.get(e.kind, 'SAM check failed, state UNKNOWN, not no change')} ({e.detail})"
        with engine.begin() as conn:
            _save_watch(conn, notice_id, {"status": "UNKNOWN", "status_detail": text, "last_checked_at": now,
                                          "failures": int(prev.get("failures") or 0) + 1})
            conn.execute(update(opportunities).where(opportunities.c.notice_id == notice_id)
                         .values(amendment_status="UNKNOWN"))
        return {"status": "UNKNOWN", "diffs": [], "detail": text}

    snap = snapshot(hist, detail, res, sol)
    manual = as_utc(prev.get("manual_deadline"))
    changes = diff(prev.get("snapshot"), snap, manual)
    status = "CANCELLED" if snap["cancelled"] else ("CHANGED" if changes else "OK")
    summary = "; ".join(c["text"] for c in changes) if changes else (
        "first check (baseline)" if not prev.get("snapshot") else "no change")
    with engine.begin() as conn:
        _save_watch(conn, notice_id, {
            "sam_latest_id": snap["latest_id"], "status": status, "status_detail": summary[:4000],
            "snapshot": snap, "amendment_number": snap["amendment_number"],
            "amendment_basis": snap["amendment_basis"], "amendment_verify": snap["amendment_verify"],
            "deadline_confidence": snap["deadline_confidence"], "deadline_note": snap["deadline_note"],
            "failures": 0, "last_checked_at": now, "last_ok_at": now})
        conn.execute(update(opportunities).where(opportunities.c.notice_id == notice_id)
                     .values(amendment_status=status))
        if snap["latest_id"]:
            remember_alias(conn, snap["latest_id"], notice_id)
    return {"status": status, "diffs": changes, "snapshot": snap, "detail": summary}


# ---------------------------------------------------------------- alerts ---

def _alert_row(conn, notice_id: str, pid: str) -> Optional[dict]:
    r = conn.execute(select(scores, opportunities)
                     .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
                     .where(scores.c.notice_id == notice_id, scores.c.profile_id == pid)).first()
    return dict(r._mapping) if r else None


def revalidation_payload(row: dict, pid: str, diffs: list[dict], watch: dict) -> dict:
    body = notify.payload(row, pid)
    sol = (row.get("solicitation_number") or "").strip() or row["notice_id"]
    manual_n = watch.get("manual_amendment_number")
    body.update({
        "event": "opportunity.updated",
        "alert_label": f"Amendment to {sol}",
        "revalidation_required": True,
        "headline": "RE-VALIDATION REQUIRED",
        "diffs": [{"kind": d["kind"], "text": d["text"]} for d in diffs],
        "sam_notice_id": watch.get("sam_latest_id") or body.get("sam_notice_id"),
        "amendment_status": watch.get("status"),
        "amendment": {"number": manual_n if manual_n is not None else watch.get("amendment_number"),
                      "source": "manual" if manual_n is not None else watch.get("amendment_basis"),
                      "verify": bool(watch.get("amendment_verify")) and manual_n is None,
                      "sam_number": watch.get("amendment_number")},
    })
    return body


def _send(profile: dict, row: dict, pid: str, diffs: list[dict], watch: dict,
          email: bool = True, webhook: bool = True) -> tuple[str, str, str]:
    """(email_status, webhook_status, detail). 'off' = channel not set up.

    `email` / `webhook` False: that channel is not tried (status None), so a
    retry of a failed webhook never sends the email again, and the other way round."""
    cfg = profile.get("notify") or {}
    details = []
    webhook_status = None
    if webhook:
        webhook_status = "off"
        if notify.webhook_wants(cfg, "opportunity.updated"):
            ok, d = notify.send_webhook(revalidation_payload(row, pid, diffs, watch))
            webhook_status = "sent" if ok else "failed"
            details.append(f"webhook {d}")
    email_status = None
    if email:
        email_status = "off"
        em = cfg.get("email") or {}
        to = em.get("to") or []
        mode = alerting.email_mode(cfg, "revalidation")
        if em.get("enabled") and settings.smtp_host and to and mode == "digest":
            email_status = "digest"          # listed once in the next daily digest
        elif em.get("enabled") and settings.smtp_host and to and mode == "instant":
            sol = (row.get("solicitation_number") or "").strip() or row["notice_id"]
            intro = "RE-VALIDATION REQUIRED. SAM.gov changed this notice you are tracking:\n" + \
                    "\n".join(f"- {d['text']}" for d in diffs)
            r = {**row, "title": row["title"], "alert_version": 1}      # plain headline in the email body
            ok, d = notify.send_email(to, f"[{pid}] RE-VALIDATION REQUIRED: Amendment to {sol}", [r], intro=intro)
            email_status = "sent" if ok else "failed"
            details.append(f"email {d}")
    return email_status, webhook_status, "; ".join(details)


def _attempt_values(email: Optional[str], hook: Optional[str], now: datetime, prev=None) -> dict:
    """Per-channel status / attempts / last try for a watch_events row (only channels tried)."""
    values: dict = {}
    for channel, status in (("email", email), ("webhook", hook)):
        if status is None:
            continue
        before = (getattr(prev, f"{channel}_attempts") or 1) if prev is not None else 0
        values.update({f"{channel}_status": status, f"{channel}_at": now,
                       f"{channel}_attempts": before + (1 if status in ("sent", "failed") else 0)})
    return values


def _retry_failed_alerts(profiles: dict[str, dict], since: datetime) -> int:
    """Alerts that failed to send on an earlier run are sent again: only the failed
    channel, at most SCANNER_ALERT_MAX_ATTEMPTS tries in all (scanner/alerting.py)."""
    sent = 0
    now = utcnow()
    with engine.connect() as conn:
        rows = conn.execute(select(watch_events).where(
            watch_events.c.revalidate.is_(True), watch_events.c.created_at >= since,
            or_(watch_events.c.email_status == "failed", watch_events.c.webhook_status == "failed"))).all()
    for ev in rows:
        profile = profiles.get(ev.profile_id)
        if profile is None:
            continue
        want_email = alerting.retry_due(ev.email_status, ev.email_attempts, ev.email_at or ev.created_at, now,
                                        use_backoff=False)
        want_hook = alerting.retry_due(ev.webhook_status, ev.webhook_attempts, ev.webhook_at or ev.created_at, now,
                                       use_backoff=False)
        if not (want_email or want_hook):
            continue                         # gave up: stays "failed" on the dashboard
        with engine.connect() as conn:
            row = _alert_row(conn, ev.notice_id, ev.profile_id)
            watch = _watch_row(conn, ev.notice_id) or {}
        if row is None:
            continue
        email, hook, detail = _send(profile, row, ev.profile_id, ev.diffs or [], watch,
                                    email=want_email, webhook=want_hook)
        values = {"detail": f"resent: {detail}"[:2000], **_attempt_values(email, hook, now, ev)}
        with engine.begin() as conn:
            conn.execute(update(watch_events).where(watch_events.c.id == ev.id).values(**values))
        sent += 1
    return sent


def cancel_held(profile_id: str, now: Optional[datetime] = None) -> int:
    """Re-validation emails turned off: alerts held for the digest are not emailed later."""
    now = now or utcnow()
    with engine.begin() as conn:
        return conn.execute(update(watch_events).where(
            watch_events.c.profile_id == profile_id, watch_events.c.email_status == "digest")
            .values(email_status="off", email_at=now)).rowcount or 0


def digest_pending(profile_id: str, now: Optional[datetime] = None) -> tuple[str, Callable[[], None]]:
    """(text, mark) for RE-VALIDATION REQUIRED alerts held for the daily digest
    (notify.email.alerts.revalidation: digest). Each one is listed in one digest."""
    now = now or utcnow()
    with engine.connect() as conn:
        held = conn.execute(select(watch_events, opportunities.c.title, opportunities.c.solicitation_number,
                                   opportunities.c.link)
                            .select_from(watch_events.outerjoin(
                                opportunities, opportunities.c.notice_id == watch_events.c.notice_id))
                            .where(watch_events.c.profile_id == profile_id, watch_events.c.email_status == "digest")
                            .order_by(watch_events.c.id)).all()
    if not held:
        return "", lambda: None
    blocks = []
    for h in held:
        sol = (h.solicitation_number or "").strip() or h.notice_id
        blocks.append(f"Amendment to {sol}: {h.title or h.notice_id}\n" +
                      "\n".join(f"  - {d.get('text')}" for d in (h.diffs or [])) + (f"\n  {h.link}" if h.link else ""))
    text = "RE-VALIDATION REQUIRED (SAM.gov changed notices you are tracking):\n\n" + "\n\n".join(blocks)

    def mark() -> None:
        with engine.begin() as conn:
            conn.execute(update(watch_events).where(watch_events.c.id.in_([h.id for h in held]))
                         .values(email_status="digested", email_at=now))
    return text, mark


# ------------------------------------------------------------------- run ---

def due(now: Optional[datetime] = None) -> bool:
    """True when today's (ET) full check hasn't run yet."""
    now = now or datetime.now(timezone.utc)
    midnight = now.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0)
    with engine.connect() as conn:
        done = conn.execute(select(runs.c.id).where(
            runs.c.job == "watch", runs.c.status == "ok",
            runs.c.started_at >= midnight.astimezone(timezone.utc))).first()
    return done is None


def run(profiles: Optional[dict[str, dict]] = None, notice_ids: Optional[list[str]] = None,
        only_unknown: bool = False, client: Optional[httpx.Client] = None,
        sleep: Callable[[float], None] = time.sleep, pace: Optional[float] = None,
        budget_seconds: float = TIME_BUDGET_SECONDS, echo: Optional[Callable[[str], None]] = None) -> dict:
    """Check tracked notices (or exactly `notice_ids`). `only_unknown` re-tries UNKNOWN ones only."""
    profiles = profiles if profiles is not None else load_profiles()
    started = utcnow()
    todo = tracked(profiles, notice_ids=notice_ids, only_unknown=only_unknown)
    counter = CallCounter(KEYLESS)
    stats = {"mode": "notices" if notice_ids else ("unknown_retry" if only_unknown else "daily"),
             "tracked": len(todo), "checked": 0, "ok": 0, "changed": 0, "cancelled": 0, "unknown": 0,
             "baseline": 0, "revalidation_alerts": 0, "logged_only": 0, "alerts_failed": 0,
             "attachments_reread": 0, "stopped_early": False, "resent": 0}
    own = client is None
    client = client or httpx.Client(timeout=60, follow_redirects=True,
                                    headers={"User-Agent": documents.USER_AGENT})
    sam = SamClient(client, counter, sleep=sleep, pace=pace)
    t0 = time.monotonic()
    reread: dict[str, str] = {}
    try:
        stats["resent"] = _retry_failed_alerts(profiles, started - timedelta(days=3))
        for t in todo:
            if time.monotonic() - t0 > budget_seconds:
                stats["stopped_early"] = True
                break
            nid, pid = t["notice_id"], t["profile_id"]
            with engine.connect() as conn:
                had = (_watch_row(conn, nid) or {}).get("snapshot") is not None
            out = check_notice(sam, nid)
            stats["checked"] += 1
            st = out["status"]
            stats[{"OK": "ok", "CHANGED": "changed", "CANCELLED": "cancelled", "UNKNOWN": "unknown"}[st]] += 1
            if st != "UNKNOWN" and not had:
                stats["baseline"] += 1
            if echo:
                echo(f"{nid}: {st} {out['detail'][:160]}")
            if not out["diffs"]:
                continue
            snap = out["snapshot"]
            kinds = {d["kind"] for d in out["diffs"]}
            if kinds & {"attachment_added", "attachment_size_changed", "attachment_removed", "new_version"}:
                sized = [d["rid"] for d in out["diffs"] if d["kind"] == "attachment_size_changed"]
                if sized:   # same resourceId, new file: drop the old text so it is read again
                    with engine.begin() as conn:
                        conn.execute(notice_documents.delete().where(
                            notice_documents.c.notice_id == nid, notice_documents.c.resource_id.in_(sized)))
                reread[nid] = snap["latest_id"]
            with engine.connect() as conn:
                row = _alert_row(conn, nid, pid)
                watch = _watch_row(conn, nid) or {}
            revalidate = bool(t["alert"])
            email = hook = "skipped"
            detail = "logged only (not labelled " + "/".join(config(profiles[pid])["alert_labels"]) + ")"
            if revalidate and row is not None:
                email, hook, detail = _send(profiles[pid], row, pid, out["diffs"], watch)
                stats["revalidation_alerts"] += 1
                if "failed" in (email, hook):
                    stats["alerts_failed"] += 1
            else:
                stats["logged_only"] += 1
            tries = _attempt_values(email, hook, utcnow()) if revalidate and row is not None else {}
            with engine.begin() as conn:
                conn.execute(insert(watch_events).values(
                    notice_id=nid, profile_id=pid, sam_latest_id=snap["latest_id"], diffs=out["diffs"],
                    stage=t["stage"], revalidate=revalidate, email_status=email, webhook_status=hook,
                    detail=detail[:2000], created_at=utcnow(), **{k: v for k, v in tries.items()
                                                                  if k.endswith(("_attempts", "_at"))}))
        if reread:
            try:
                docs = documents.run(profiles, notice_ids=list(reread), client=client, sam_ids=reread)
                stats["attachments_reread"] = docs.get("files_read", 0)
                stats["documents"] = {k: docs.get(k) for k in ("checked", "files_read", "errors", "keyless")}
                from . import gate     # re-run the document gate on the amended text (Gap 4)
                g = gate.run(profiles, notice_ids=list(reread))
                stats["gate"] = {k: g.get(k) for k in ("evaluated", "PASS", "REVIEW", "FAIL")}
            except Exception as e:     # attachments are a bonus; the diff is already recorded
                stats["documents"] = f"error: {type(e).__name__}: {e}"[:300]
    finally:
        if own:
            client.close()
        stats["keyless"] = counter.stats()
        stats["rescore"] = bool(stats["attachments_reread"])
        with engine.begin() as conn:
            conn.execute(insert(runs).values(job="watch", started_at=started, finished_at=utcnow(),
                                             status="ok" if stats["mode"] == "daily" else stats["mode"],
                                             stats=stats))
    return stats


def unknown_count() -> int:
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(opportunities)
                            .where(opportunities.c.amendment_status == "UNKNOWN")).scalar() or 0
