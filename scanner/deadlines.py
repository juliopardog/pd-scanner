"""Deadline ladder (Gap 7): every dated obligation on a notice, with alerts.

Kinds: DUE, QUESTIONS, SITE_VISIT, AMENDMENT_ACK, ORAL, OTHER. Fed from:

* DUE: SAM's response deadline (a wrong year is corrected, scanner/effective_deadline.py).
  The amendment watcher's latest snapshot (Gap 2) wins over the CSV/API row
  when it is newer. Your hand-entered due date (the watcher's "Your own values")
  is a manual DUE.
* QUESTIONS / SITE_VISIT: the document gate's extraction (Gap 4).
* ORAL / AMENDMENT_ACK: dates next to `deadlines.extract` regexes in the
  description + attachment text. When the watcher has seen an amendment and no
  explicit acknowledgement date, AMENDMENT_ACK = the due date: acknowledge
  amendment N (SF30) with the offer.
* OTHER (and any kind): added by hand on the notice page / API.

Each (notice, kind, slot) has one active row. A change supersedes it: the old
row stays as history (status "superseded") and a new row with version + 1
becomes active. A manual row is never replaced by a scanned value. A different
scanned value is logged as "reported" (SAM says X, your value kept). Scanned
dates that vanish from the text are marked "removed".

Alerts: for notices whose latest label is in `alert_labels` (default: bid),
each active deadline alerts at 7 days, 72 hours, 24 hours and 4 hours before
(`thresholds`). Each milestone (notice + kind + deadline time + threshold) goes
out at most once per channel, whatever happens to the deadline rows: a row that
is re-created with the same time is the same milestone. A changed time is a new
milestone. Only the tightest threshold crossed is sent, so a deadline added at
30 h gets "24h" and later "4h", never a burst of 7d+72h+24h. One email per
profile per run and one webhook per notice (`event: opportunity.deadline`) go
through notify.py's channels. Email and webhook are tracked apart: a failed
channel alone is retried (capped, with backoff; scanner/alerting.py). By default
("split") the 7d / 72h reminders are held for the daily digest and only the
24h / 4h ones are emailed at once (SCANNER_DEADLINE_EMAIL_INSTANT_WITHIN);
SCANNER_ALERT_EMAILS / notify.email.alerts.deadline can make it instant, digest
or off. The webhook fires at once for every milestone in every mode.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import alerting, lead_link, notify
from .config import settings
from .db import (
    as_utc, deadline_alerts, document_gates, engine, notice_deadlines, notice_watch, opportunities, scores,
    utcnow,
)
from .effective_deadline import DUE, NOTE, effective
from .erate import backfill

ET = ZoneInfo("America/New_York")


def today_et() -> date:
    """Julio's calendar day (the server itself runs on UTC)."""
    return datetime.now(ET).date()
KINDS = ("DUE", "QUESTIONS", "SITE_VISIT", "AMENDMENT_ACK", "ORAL", "OTHER")
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "alert_labels": ["bid"],
    "thresholds": ["7d", "72h", "24h", "4h"],
    # a date with no time read from a document: assume this ET time (early, to be safe), confidence LOW
    "date_only_time": "09:00",
    "extract_chars": 200,
    "extract": {
        "ORAL": r"oral (presentations?|interviews?|discussions?)|\binterviews? will be (held|conducted)",
        "AMENDMENT_ACK": r"acknowledg\w*\s+(receipt\s+of\s+)?(all\s+|any\s+)?amendments?",
    },
}
SITE_VISIT_STATUSES = {"mandatory": "Mandatory site visit", "optional": "Optional site visit",
                       "CONFLICT": "Site visit (wording says mandatory AND optional)",
                       "multiple": "Mandatory site visit (several dates)",
                       "SITE_VISIT_MISSED": "Mandatory site visit (missed)",
                       "mentioned": "Site visit (attendance not stated)"}
LABEL = {"DUE": "Offers due", "QUESTIONS": "Questions due", "SITE_VISIT": "Site visit",
         "AMENDMENT_ACK": "Acknowledge amendments", "ORAL": "Oral presentation", "OTHER": "Other deadline"}


# ------------------------------------------------------------------ config

def parse_threshold(t: Any) -> timedelta:
    """'7d' / '72h' / '30m' -> timedelta (ValueError otherwise)."""
    m = re.fullmatch(r"\s*(\d+)\s*([dhm])\s*", str(t))
    if not m or int(m.group(1)) <= 0:
        raise ValueError(f"bad threshold {t!r} (use e.g. 7d, 72h, 4h, 30m)")
    n, unit = int(m.group(1)), m.group(2)
    return timedelta(days=n) if unit == "d" else timedelta(hours=n) if unit == "h" else timedelta(minutes=n)


def config(profile: Optional[dict]) -> Optional[dict]:
    raw = (profile or {}).get("deadlines")
    raw = raw if isinstance(raw, dict) else {}
    if not raw.get("enabled", True):
        return None
    cfg = {**DEFAULTS, **raw}
    cfg["extract"] = {**DEFAULTS["extract"], **(raw.get("extract") or {})}
    return cfg


def _thresholds(cfg: dict) -> list[tuple[str, timedelta]]:
    return sorted(((str(t), parse_threshold(t)) for t in cfg["thresholds"]), key=lambda x: x[1], reverse=True)


def _clock(cfg: dict) -> dtime:
    h, m = (int(x) for x in str(cfg.get("date_only_time") or "09:00").split(":"))
    return dtime(h, m)


def _at(d: date, when: Optional[str], cfg: dict) -> tuple[datetime, str, Optional[str]]:
    """A document date (+ optional "9:00 AM") as a UTC instant, confidence, note."""
    if when:
        m = re.fullmatch(r"(\d{1,2}):(\d{2}) ([AP])M", when)
        if m:
            h = int(m.group(1)) % 12 + (12 if m.group(3) == "P" else 0)
            return datetime.combine(d, dtime(h, int(m.group(2))), ET).astimezone(timezone.utc), "MEDIUM", None
    c = _clock(cfg)
    return (datetime.combine(d, c, ET).astimezone(timezone.utc), "LOW",
            f"no time stated; assumed {c:%I:%M %p} ET (early, to be safe): verify")


# ------------------------------------------------------------------ what the sources say

def _due(conn, opp: dict) -> Optional[dict]:
    w = conn.execute(select(notice_watch).where(notice_watch.c.notice_id == opp["notice_id"])).first()
    w = dict(w._mapping) if w else {}
    snap = w.get("snapshot") or {}
    origin = "gpr" if (opp.get("source") or "") == "gpr" else "sam"
    raw, conf, note, source = as_utc(opp.get("response_deadline")), "HIGH", None, origin
    at, corrected = effective(raw, opp.get("posted_at"))
    sam_at = snap.get("response_deadline")
    if sam_at and (raw is None or (as_utc(w.get("last_ok_at")) or datetime.min.replace(tzinfo=timezone.utc))
                   >= (as_utc(opp.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc))):
        try:
            seen = as_utc(datetime.fromisoformat(sam_at))
            if seen != raw:         # a date the row does not have yet: judge it by its own posting date
                posted = snap.get("latest_posted")
                at, corrected = effective(seen, datetime.fromisoformat(posted) if posted else opp.get("posted_at"))
                raw = seen
            conf, note, source = (w.get("deadline_confidence") or "HIGH"), w.get("deadline_note"), "watch"
        except ValueError:
            pass
    if at is None:
        return None
    if corrected:
        said = f"{NOTE} (SAM.gov says {raw.astimezone(ET):%Y-%m-%d})"
        note = f"{note}; {said}" if note else said
    return {"kind": "DUE", "slot": "", "at": at, "confidence": conf, "source": source,
            "label": LABEL["DUE"], "note": note, "amendment": w.get("manual_amendment_number")
            if w.get("manual_amendment_number") is not None else w.get("amendment_number"),
            "manual_at": as_utc(w.get("manual_deadline")),
            "raw_at": raw, "year_corrected": corrected}


def _text_dates(text: str, rx: str, cfg: dict) -> Optional[tuple[datetime, str, Optional[str], str]]:
    from .gate import _snip, find_dates
    dates = find_dates(text)
    width = int(cfg.get("extract_chars", 200))
    for m in re.finditer(rx, text, re.I):
        for s, e, d, when in dates:
            if m.start() - 40 <= s <= m.end() + width:
                at, conf, note = _at(d, when, cfg)
                return at, conf, note, _snip(text, m.start(), e + 20)
    return None


def scanned(conn, notice_id: str, cfg: dict, now: Optional[datetime] = None) -> dict[tuple[str, str], Optional[dict]]:
    """{(kind, slot): deadline or None} from SAM, the watcher, the gate and the text.

    None means "this source has nothing (any more)"; keys not present are not
    managed by scanning at all (OTHER)."""
    opp = conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
    if opp is None:
        return {}
    opp = dict(opp._mapping)
    out: dict[tuple[str, str], Optional[dict]] = {}
    due = _due(conn, opp)
    out[("DUE", "")] = due
    g = conn.execute(select(document_gates).where(document_gates.c.notice_id == notice_id)).first()
    g = dict(g._mapping) if g else {}
    q = None
    if g.get("questions_deadline"):
        from .gate import find_dates
        d = as_utc(g["questions_deadline"]).date()
        when = next((t for _, _, dd, t in find_dates(g.get("questions_text") or "") if dd == d and t), None)
        at, conf, note = _at(d, when, cfg)
        q = {"kind": "QUESTIONS", "slot": "", "at": at, "confidence": conf, "source": "gate",
             "label": LABEL["QUESTIONS"], "note": note, "text": g.get("questions_text")}
    out[("QUESTIONS", "")] = q
    sv, s = g.get("site_visit") or {}, None
    days = sorted(sv.get("dates") or [])
    today = (now or utcnow()).astimezone(ET).date().isoformat()
    # several dates: the next one still ahead, else the first
    day = sv.get("date") or next((d for d in days if d >= today), days[0] if days else None)
    if g and sv.get("status") in SITE_VISIT_STATUSES and day:
        at, conf, note = _at(date.fromisoformat(day), sv.get("time") if sv.get("date") == day else
                             next((h["time"] for h in sv.get("hits") or [] if h.get("date") == day and h.get("time")),
                                  None), cfg)
        s = {"kind": "SITE_VISIT", "slot": "", "at": at, "confidence": conf, "source": "gate",
             "label": SITE_VISIT_STATUSES[sv["status"]], "note": note,
             "text": next((h.get("snippet") for h in sv.get("hits") or [] if h.get("date") == day), None)}
    out[("SITE_VISIT", "")] = s
    if g or opp.get("description"):        # only manage text-derived kinds once there is text to read
        from .documents import document_text
        text = f"{opp.get('description') or ''}\n{document_text(conn, notice_id) or ''}"
        for kind in ("ORAL", "AMENDMENT_ACK"):
            rx = (cfg.get("extract") or {}).get(kind)
            hit = _text_dates(text, rx, cfg) if rx else None
            out[(kind, "")] = None if not hit else {
                "kind": kind, "slot": "", "at": hit[0], "confidence": hit[1], "source": "text",
                "label": LABEL[kind], "note": hit[2], "text": hit[3]}
    if out.get(("AMENDMENT_ACK", "")) is None and due and (due.get("amendment") or 0) > 0:
        n = due["amendment"]
        out[("AMENDMENT_ACK", "")] = {
            "kind": "AMENDMENT_ACK", "slot": "", "at": due["manual_at"] or due["at"], "confidence": due["confidence"],
            "source": "watch", "label": f"Acknowledge amendment {n:04d} (SF30) with the offer", "note": None}
    return out


# ------------------------------------------------------------------ storage

def _active(conn, notice_id: str) -> dict[tuple[str, str], dict]:
    rows = conn.execute(select(notice_deadlines).where(notice_deadlines.c.notice_id == notice_id,
                                                       notice_deadlines.c.active.is_(True))).all()
    return {(r.kind, r.slot or ""): dict(r._mapping) for r in rows}


def _same(row: dict, new: dict) -> bool:
    return as_utc(row["at"]) == new["at"] and (row.get("label") or "") == (new.get("label") or "")


def _new_row(conn, notice_id: str, new: dict, version: int, now: datetime, status: str = "active",
             active: bool = True, author: Optional[str] = None) -> int:
    r = conn.execute(insert(notice_deadlines).values(
        notice_id=notice_id, kind=new["kind"], slot=new.get("slot") or "", version=version, at=new["at"],
        confidence=new.get("confidence"), source=new["source"], label=new.get("label"), note=new.get("note"),
        text=(new.get("text") or None) and str(new["text"])[:1000], active=active, status=status,
        author=author, created_at=now))
    return r.inserted_primary_key[0]


def _supersede(conn, row: dict, now: datetime, status: str = "superseded") -> None:
    conn.execute(update(notice_deadlines).where(notice_deadlines.c.id == row["id"])
                 .values(active=False, status=status, superseded_at=now))


def _last_scanned(conn, notice_id: str, kind: str, slot: str) -> Optional[dict]:
    r = conn.execute(select(notice_deadlines).where(
        notice_deadlines.c.notice_id == notice_id, notice_deadlines.c.kind == kind, notice_deadlines.c.slot == slot,
        notice_deadlines.c.source != "manual").order_by(notice_deadlines.c.id.desc())).first()
    return dict(r._mapping) if r else None


def _max_version(conn, notice_id: str, kind: str, slot: str) -> int:
    rows = conn.execute(select(notice_deadlines.c.version).where(
        notice_deadlines.c.notice_id == notice_id, notice_deadlines.c.kind == kind,
        notice_deadlines.c.slot == slot)).all()
    return max([r.version or 0 for r in rows], default=0)


def sync_notice(notice_id: str, cfg: dict, now: Optional[datetime] = None) -> dict:
    """Bring one notice's deadlines up to date. Returns counts of what changed."""
    now = now or utcnow()
    st = {"added": 0, "superseded": 0, "removed": 0, "reported": 0}
    with engine.begin() as conn:
        found = scanned(conn, notice_id, cfg, now)
        active = _active(conn, notice_id)
        # your hand-entered due date (the watcher's "Your own values") is the manual DUE
        w = conn.execute(select(notice_watch.c.manual_deadline, notice_watch.c.manual_by)
                         .where(notice_watch.c.notice_id == notice_id)).first()
        manual_due = as_utc(w.manual_deadline) if w else None
        cur = active.get(("DUE", ""))
        if manual_due is not None:
            new = {"kind": "DUE", "slot": "", "at": manual_due, "confidence": "HIGH", "source": "manual",
                   "label": LABEL["DUE"], "note": "entered by hand"}
            if cur is None or cur["source"] != "manual" or not _same(cur, new):
                if cur is not None:
                    _supersede(conn, cur, now)
                    st["superseded"] += 1
                _new_row(conn, notice_id, new, _max_version(conn, notice_id, "DUE", "") + 1, now,
                         author=(w.manual_by if w else None) or "julio")
                st["added"] += 1
                active[("DUE", "")] = dict(_active(conn, notice_id)[("DUE", "")])
        elif cur is not None and cur["source"] == "manual":
            _supersede(conn, cur, now, "cleared")          # you cleared it on the watcher form
            del active[("DUE", "")]
        for key, new in found.items():
            kind, slot = key
            cur = active.get(key)
            if cur is not None and cur["source"] == "manual":
                if new is not None:
                    last = _last_scanned(conn, notice_id, kind, slot)
                    if last is None or not _same(last, new):
                        new = {**new, "note": ((new.get("note") or "") + "; " if new.get("note") else "") +
                               f"your value {as_utc(cur['at']):%Y-%m-%d %H:%M} UTC was kept"}
                        _new_row(conn, notice_id, new, cur["version"], now, status="reported", active=False)
                        st["reported"] += 1
                continue
            if new is None:
                if cur is not None and cur["source"] in ("gate", "text", "watch") and kind != "DUE":
                    _supersede(conn, cur, now, "removed")
                    st["removed"] += 1
                continue
            if cur is not None and _same(cur, new):
                if (cur.get("confidence"), cur.get("note")) != (new.get("confidence"), new.get("note")):
                    conn.execute(update(notice_deadlines).where(notice_deadlines.c.id == cur["id"])
                                 .values(confidence=new.get("confidence"), note=new.get("note")))
                continue
            if cur is not None:
                _supersede(conn, cur, now)
                st["superseded"] += 1
            _new_row(conn, notice_id, new, _max_version(conn, notice_id, kind, slot) + 1, now)
            st["added"] += 1
    return st


def set_manual(notice_id: str, kind: str, at: datetime, label: Optional[str] = None, slot: str = "",
               author: str = "julio", now: Optional[datetime] = None) -> dict:
    """Add or change a hand-entered deadline. Scanned values never replace it."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    now = now or utcnow()
    at = as_utc(at)
    if kind == "DUE" and not slot:
        label = None                       # mirrors the watcher's single "your due date"
    new = {"kind": kind, "slot": slot or "", "at": at, "confidence": "HIGH", "source": "manual",
           "label": label or LABEL[kind], "note": "entered by hand"}
    with engine.begin() as conn:
        cur = _active(conn, notice_id).get((kind, slot or ""))
        if cur is not None and cur["source"] == "manual" and _same(cur, new):
            return cur
        if cur is not None:
            _supersede(conn, cur, now)
        rid = _new_row(conn, notice_id, new, _max_version(conn, notice_id, kind, slot or "") + 1, now, author=author)
        if kind == "DUE" and not slot:        # keep the watcher's "your own due date" in step
            exists = conn.execute(select(notice_watch.c.notice_id).where(notice_watch.c.notice_id == notice_id)).first()
            vals = {"manual_deadline": at, "manual_by": author, "manual_at": now}
            if exists:
                conn.execute(update(notice_watch).where(notice_watch.c.notice_id == notice_id).values(**vals))
            else:
                conn.execute(insert(notice_watch).values(notice_id=notice_id, **vals))
        return dict(conn.execute(select(notice_deadlines).where(notice_deadlines.c.id == rid)).first()._mapping)


def clear_manual(notice_id: str, kind: str, slot: str = "", now: Optional[datetime] = None) -> bool:
    """Drop a hand-entered deadline; the next sync puts the scanned value back."""
    now = now or utcnow()
    with engine.begin() as conn:
        cur = _active(conn, notice_id).get((kind, slot or ""))
        if cur is None or cur["source"] != "manual":
            return False
        _supersede(conn, cur, now, "cleared")
        if kind == "DUE" and not slot:
            conn.execute(update(notice_watch).where(notice_watch.c.notice_id == notice_id)
                         .values(manual_deadline=None))
    return True


# ------------------------------------------------------------------ which notices

def _latest_labels(conn, pid: str) -> dict[str, str]:
    from .gate import _latest_labels as ll
    return ll(conn, pid)


def candidates(profiles: dict[str, dict], now: Optional[datetime] = None) -> list[str]:
    """Open notices that matter (labelled interested/bid, or scoring interested/maybe)."""
    now = now or datetime.now(timezone.utc)
    out: list[str] = []
    with engine.connect() as conn:
        open_ = or_(DUE.is_(None),
                    DUE >= now - timedelta(days=1))
        hidden = backfill.hidden_ids(conn)      # E-Rate catch-up leads not shown yet
        for pid, p in profiles.items():
            cfg = config(p)
            if cfg is None:
                continue
            labels = _latest_labels(conn, pid)
            for r in conn.execute(select(scores.c.notice_id, scores.c.bucket, scores.c.rejected_by)
                                  .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
                                  .where(scores.c.profile_id == pid, open_)):
                label = labels.get(r.notice_id)
                wanted = label in ("interested", "bid", *cfg["alert_labels"]) or (
                    label is None and r.rejected_by is None and r.bucket in ("interested", "maybe"))
                if wanted and r.notice_id not in hidden and r.notice_id not in out:
                    out.append(r.notice_id)
            # labelled bid with your own later due date, even if SAM's has passed
            for (nid,) in conn.execute(select(notice_watch.c.notice_id)
                                       .where(notice_watch.c.manual_deadline >= now)):
                if labels.get(nid) in cfg["alert_labels"] and nid not in hidden and nid not in out:
                    out.append(nid)
    return out


def sync(profiles: dict[str, dict], notice_ids: Optional[list[str]] = None,
         now: Optional[datetime] = None) -> dict:
    cfg = next((c for c in (config(p) for p in profiles.values()) if c), None)
    if cfg is None:
        return {"disabled": True}
    todo = notice_ids if notice_ids is not None else candidates(profiles, now)
    st = {"notices": len(todo), "added": 0, "superseded": 0, "removed": 0, "reported": 0}
    for nid in todo:
        for k, v in sync_notice(nid, cfg, now).items():
            st[k] += v
    return st


# ------------------------------------------------------------------ reading

def _row(r: dict) -> dict:
    d = dict(r)
    for k in ("at", "created_at", "superseded_at"):
        d[k] = as_utc(d[k]).isoformat() if d.get(k) else None
    return d


def get(notice_id: str, history: bool = True) -> dict:
    with engine.connect() as conn:
        rows = conn.execute(select(notice_deadlines).where(notice_deadlines.c.notice_id == notice_id)
                            .order_by(notice_deadlines.c.at, notice_deadlines.c.id)).all()
        sent = conn.execute(select(deadline_alerts).where(deadline_alerts.c.notice_id == notice_id)
                            .order_by(deadline_alerts.c.id)).all()
    alerts: dict[int, list[dict]] = {}
    for a in sent:
        alerts.setdefault(a.deadline_id, []).append(
            {"threshold": a.threshold, "email": a.email_status, "webhook": a.webhook_status,
             "email_attempts": a.email_attempts, "webhook_attempts": a.webhook_attempts,
             "at": as_utc(a.created_at).isoformat() if a.created_at else None})
    active = [{**_row(r._mapping), "alerts": alerts.get(r.id, [])} for r in rows if r.active]
    out = {"active": active}
    if history:
        out["history"] = [_row(r._mapping) for r in sorted(rows, key=lambda r: r.id, reverse=True) if not r.active]
    return out


def summary(notice_id: str) -> list[dict]:
    """Active deadlines for webhook payloads."""
    return [{k: d.get(k) for k in ("kind", "label", "at", "confidence", "source", "version", "note")}
            for d in get(notice_id, history=False)["active"]]


# ------------------------------------------------------------------ alerts

def _left(td: timedelta) -> str:
    s = int(td.total_seconds())
    if s >= 2 * 86400:
        return f"{s // 86400} days"
    if s >= 3600:
        return f"{s // 3600} h {s % 3600 // 60:02d} min"
    return f"{max(s // 60, 0)} min"


def milestone_key(notice_id: str, kind: str, slot: Optional[str], at: Any, threshold: str) -> tuple:
    """What "this alert" means: notice + kind + slot + deadline time (to the minute) + threshold.

    Not the deadline row id: a row that is re-created with the same time (any
    supersede churn) is the same milestone and is not alerted again. A changed
    time, a new tighter threshold or a new notice is a new milestone."""
    t = as_utc(at)
    t = t.replace(second=0, microsecond=0).isoformat() if t is not None else None
    return (notice_id, kind, slot or "", t, str(threshold))


def _channel_due(rows: list, channel: str, now: datetime) -> bool:
    """Should this channel be (re)sent for a milestone with these earlier rows?"""
    if any(getattr(r, f"{channel}_status") not in ("failed", None) for r in rows):
        return False                    # it went out (or was off / held for the digest) once: never again
    last = max(rows, key=lambda r: r.id)
    return alerting.retry_due("failed", getattr(last, f"{channel}_attempts"),
                              getattr(last, f"{channel}_at") or last.created_at, now)


def due_alerts(profiles: dict[str, dict], now: Optional[datetime] = None) -> list[dict]:
    """[{deadline row, profile_id, threshold, left, email, webhook}] that need an alert now.

    `email` / `webhook` say which channel still has to go out: both for a new
    milestone, only the failed one for a retry (alerting.retry_due: capped, with
    backoff)."""
    now = now or datetime.now(timezone.utc)
    out = []
    with engine.connect() as conn:
        for pid, p in profiles.items():
            cfg = config(p)
            if cfg is None:
                continue
            ladder = _thresholds(cfg)
            labels = _latest_labels(conn, pid)
            from .db import sam_cancelled_ids
            cancelled = sam_cancelled_ids(conn)     # cancelled on SAM.gov: no deadline left to meet
            hidden = backfill.hidden_ids(conn)      # E-Rate catch-up leads not shown yet
            nids = [n for n, label in labels.items()
                    if label in cfg["alert_labels"] and n not in cancelled and n not in hidden]
            from .debrief import active_notice_ids
            extra = active_notice_ids(conn, pid) - set(nids) - hidden      # debrief deadlines alert whatever the label
            nids += sorted(extra)
            if not nids:
                continue
            done: dict[tuple, list] = {}
            by_row: dict[tuple, list] = {}       # (deadline_id, threshold): what uq_deadline_alert enforces
            for r in conn.execute(select(deadline_alerts, notice_deadlines.c.slot.label("row_slot"))
                                  .select_from(deadline_alerts.outerjoin(
                                      notice_deadlines, notice_deadlines.c.id == deadline_alerts.c.deadline_id))
                                  .where(deadline_alerts.c.profile_id == pid, deadline_alerts.c.notice_id.in_(nids))):
                # rows from before the slot column have slot NULL: take it from the deadline row they point at
                slot = r.slot if r.slot is not None else (r.row_slot or "")
                done.setdefault(milestone_key(r.notice_id, r.kind, slot, r.deadline_at, r.threshold), []).append(r)
                by_row.setdefault((r.deadline_id, r.threshold), []).append(r)
            for r in conn.execute(select(notice_deadlines).where(notice_deadlines.c.notice_id.in_(nids),
                                                                 notice_deadlines.c.active.is_(True))):
                if r.notice_id in extra and r.slot != "debrief":
                    continue                            # only the debrief row, for those
                left = as_utc(r.at) - now
                if left <= timedelta(0):
                    continue
                crossed = [name for name, td in ladder if left <= td]
                if not crossed:
                    continue
                name = crossed[-1]                      # the tightest one crossed
                prev = done.get(milestone_key(r.notice_id, r.kind, r.slot, r.at, name)) or by_row.get((r.id, name))
                last = None
                email = webhook = True
                if prev is not None:
                    email, webhook = _channel_due(prev, "email", now), _channel_due(prev, "webhook", now)
                    if not (email or webhook):
                        continue
                    last = max(prev, key=lambda x: x.id)
                out.append({"deadline": dict(r._mapping), "profile_id": pid, "threshold": name, "left": left,
                            "email": email, "webhook": webhook,
                            "retry_id": last.id if last is not None else None,
                            "email_attempts": (last.email_attempts or 1) if last is not None else 0,
                            "webhook_attempts": (last.webhook_attempts or 1) if last is not None else 0})
    return out


def _line(a: dict) -> str:
    d = a["deadline"]
    at = as_utc(d["at"]).astimezone(ET)
    s = f"{d['label'] or LABEL.get(d['kind'], d['kind'])} ({d['kind']}): {at:%a %b} {at.day} {at:%I:%M %p} ET, " \
        f"in {_left(a['left'])}"
    if d.get("confidence") == "LOW" and d.get("note"):
        s += f" [{d['note']}]"
    if (d.get("version") or 1) > 1:
        s += f" (changed, version {d['version']})"
    return s


def _lead_rows(pid: str, notice_ids: Iterable[str]) -> dict[str, dict]:
    """{notice_id: score + notice row} for an alert, with the link in force (lead_link.py)."""
    ids = list(notice_ids)
    if not ids:
        return {}
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(
            select(scores, opportunities)
            .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
            .where(scores.c.notice_id.in_(ids), scores.c.profile_id == pid))]
        return {r["notice_id"]: r for r in lead_link.attach(rows, conn)}


def _tried(status: Optional[str]) -> bool:
    return status in ("sent", "failed")


def run_alerts(profiles: dict[str, dict], now: Optional[datetime] = None, dry_run: bool = False) -> dict:
    """Send deadline alerts that are due (email + webhook, as configured).

    Each milestone goes out at most once per channel. Email and webhook are
    tracked apart: a failed webhook is retried alone (the email is not sent
    again), and the other way round. The email mode (alerting.email_mode) is
    "split" by default: milestones further out than the instant window (24h:
    the 7d / 72h reminders) are held and listed once in the next daily digest,
    the 24h / 4h ones are emailed at once (one email per profile per tick).
    "instant", "digest" and "off" apply to every milestone. Webhooks fire at
    once for every milestone in every mode."""
    now = now or datetime.now(timezone.utc)
    todo = due_alerts(profiles, now)
    stats = {"due": len(todo), "notices": 0, "sent": 0, "failed": 0, "emails": 0, "webhooks": 0,
             "retries": sum(1 for a in todo if a.get("retry_id"))}
    if dry_run:
        stats["would_alert"] = [
            f"{a['deadline']['notice_id']}:{a['deadline']['kind']}:{a['threshold']}"
            + ("" if a["email"] and a["webhook"] else f" ({'email' if a['email'] else 'webhook'} retry)")
            for a in todo]
        return stats
    stats.update(held=0, email_off=0, promoted=0, covered=0, expired=0, cancelled=0)
    groups: dict[str, dict[str, list[dict]]] = {pid: {} for pid, p in profiles.items() if config(p) is not None}
    for a in todo:
        groups.setdefault(a["profile_id"], {}).setdefault(a["deadline"]["notice_id"], []).append(a)
    for pid, by_notice in groups.items():
        cfg = profiles[pid].get("notify") or {}
        hook_on = notify.webhook_wants(cfg, "opportunity.deadline")
        email_cfg = cfg.get("email") or {}
        to = email_cfg.get("to") or []
        email_ready = bool(email_cfg.get("enabled") and settings.smtp_host and to)
        mode = alerting.email_mode(cfg, "deadline")
        window = alerting.instant_window(cfg)
        rows, intro = {}, []
        leads = _lead_rows(pid, by_notice)
        for nid, items in by_notice.items():
            row = leads.get(nid)
            if row is None:
                continue
            stats["notices"] += 1
            items.sort(key=lambda a: as_utc(a["deadline"]["at"]))
            hook_items = [a for a in items if a["webhook"]]
            if hook_items:
                status = "off"
                if hook_on:
                    label = ", ".join(f"{a['deadline']['kind']} in {a['threshold']}" for a in hook_items)
                    body = notify.payload(row, pid)
                    body.update({"event": "opportunity.deadline", "alert_label": f"Deadline: {label}",
                                 "priority": "high" if min(parse_threshold(a["threshold"]) for a in hook_items)
                                 <= timedelta(hours=24) else "normal",
                                 "deadline_alerts": [{
                                     "kind": a["deadline"]["kind"], "label": a["deadline"]["label"],
                                     "at": as_utc(a["deadline"]["at"]).isoformat(), "threshold": a["threshold"],
                                     "hours_left": round(a["left"].total_seconds() / 3600, 1),
                                     "confidence": a["deadline"]["confidence"], "version": a["deadline"]["version"],
                                     "note": a["deadline"].get("note")} for a in hook_items]})
                    ok, _ = notify.send_webhook(body)
                    status = "sent" if ok else "failed"
                    stats["webhooks"] += 1
                for a in hook_items:
                    a["webhook_status"] = status
            email_items = [a for a in items if a["email"]]
            for a in email_items:
                a["route"] = _route(mode, a["threshold"], window) if email_ready else "off"
            instant = [a for a in email_items if a["route"] == "instant"]
            if instant:
                rows[nid] = row
                intro.append(f"{row['title']} ({row.get('solicitation_number') or nid})\n" +
                             "\n".join(f"  - {_line(a)}" for a in instant))
            for a in email_items:
                if a["route"] in ("off", "digest"):
                    a["email_status"] = a["route"]     # digest: listed (once) in the next daily digest
                    stats["held" if a["route"] == "digest" else "email_off"] += 1
        instant = [a for nid in rows for a in by_notice[nid] if a.get("route") == "instant"]
        if instant:
            tight = min(parse_threshold(a["threshold"]) for a in instant)
            subject = f"[{pid}] Deadline{'s' if len(instant) > 1 else ''} within " \
                      f"{_left(tight).replace(' 00 min', '')}: " + \
                      ", ".join(a["deadline"]["kind"] for a in instant)[:120]
            ok, _ = notify.send_email(to, subject, list(rows.values()),
                                      intro="Deadlines on notices you marked Bid:\n\n" + "\n\n".join(intro))
            stats["emails"] += 1
            for a in instant:
                a["email_status"] = "sent" if ok else "failed"
        for items in by_notice.values():
            for a in items:
                es, hs = a.get("email_status"), a.get("webhook_status")
                if es is None and hs is None:
                    continue                     # nothing tried (no score row for this profile)
                stats["failed" if "failed" in (es, hs) else "sent"] += 1
                _record_alert(a, pid, es, hs, now)
        # held long-range milestones: drop the ones a tighter alert already covers; in
        # split mode, send the rest at once when the deadline is inside the instant window
        # and the digest has not listed them yet (so a held reminder is never lost)
        if mode == "off":
            stats["cancelled"] += cancel_held(pid, now)
            continue
        p_stats = _flush_held(pid, now, window if mode == "split" and email_ready else None, to,
                              config(profiles[pid])["alert_labels"])
        for k, v in p_stats.items():
            stats[k] += v
    return stats


def _route(mode: str, threshold: str, window: timedelta) -> str:
    """instant | digest | off for one milestone's email."""
    if mode != "split":
        return mode
    return "instant" if parse_threshold(threshold) <= window else "digest"


def _td(threshold: str) -> Optional[timedelta]:
    try:
        return parse_threshold(threshold)
    except ValueError:
        return None


def _resolve_held(conn, profile_id: str, now: datetime,
                  alert_labels: Optional[list] = None) -> tuple[list, list[int], list[int], list[int]]:
    """Held ("digest") deadline alerts -> (still to send, covered ids, expired ids, cancelled ids).

    Cancelled: the notice's latest label is no longer in `alert_labels` (e.g.
    relabelled No Bid after the reminder was held): it is never emailed.
    Covered: another alert for the same notice + kind + slot + deadline time with
    a TIGHTER threshold that was emailed, held or deliberately off: that one
    carries the news, so the looser reminder is not sent too; also a reminder
    for a date that is no longer the active one (the new date alerts on its
    own, so an outdated date is never emailed). Expired: the
    deadline passed before it went out (never emailed)."""
    held = conn.execute(
        select(deadline_alerts, notice_deadlines.c.label, notice_deadlines.c.confidence, notice_deadlines.c.note,
               notice_deadlines.c.version, opportunities.c.title, opportunities.c.solicitation_number)
        .select_from(deadline_alerts
                     .outerjoin(notice_deadlines, notice_deadlines.c.id == deadline_alerts.c.deadline_id)
                     .outerjoin(opportunities, opportunities.c.notice_id == deadline_alerts.c.notice_id))
        .where(deadline_alerts.c.profile_id == profile_id, deadline_alerts.c.email_status == "digest")
        .order_by(deadline_alerts.c.deadline_at, deadline_alerts.c.id)).all()
    if not held:
        return [], [], [], []
    labels = _latest_labels(conn, profile_id)
    wanted = set(alert_labels if alert_labels is not None else DEFAULTS["alert_labels"])
    from .debrief import SLOT as DEBRIEF_SLOT, active_notice_ids
    debriefs = active_notice_ids(conn, profile_id)    # a lost bid's debrief reminder still goes out
    tighter: dict[tuple, list[timedelta]] = {}
    for r in conn.execute(select(deadline_alerts.c.notice_id, deadline_alerts.c.kind, deadline_alerts.c.slot,
                                 deadline_alerts.c.deadline_at, deadline_alerts.c.threshold)
                          .where(deadline_alerts.c.profile_id == profile_id,
                                 deadline_alerts.c.notice_id.in_({h.notice_id for h in held}),
                                 deadline_alerts.c.email_status.in_(("sent", "digest", "digested", "off")))):
        td = _td(r.threshold)
        if td is not None:
            tighter.setdefault(milestone_key(r.notice_id, r.kind, r.slot, r.deadline_at, "")[:4], []).append(td)
    current = {milestone_key(r.notice_id, r.kind, r.slot, r.at, "")[:4] for r in conn.execute(
        select(notice_deadlines.c.notice_id, notice_deadlines.c.kind, notice_deadlines.c.slot, notice_deadlines.c.at)
        .where(notice_deadlines.c.notice_id.in_({h.notice_id for h in held}), notice_deadlines.c.active.is_(True)))}
    live, covered, expired, cancelled = [], [], [], []
    for h in held:
        if as_utc(h.deadline_at) <= now:
            expired.append(h.id)
            continue
        if labels.get(h.notice_id) not in wanted and not (h.slot == DEBRIEF_SLOT and h.notice_id in debriefs):
            cancelled.append(h.id)
            continue
        if milestone_key(h.notice_id, h.kind, h.slot, h.deadline_at, "")[:4] not in current:
            covered.append(h.id)           # the date changed (or was removed): the new date alerts on its own
            continue
        td = _td(h.threshold)
        others = tighter.get(milestone_key(h.notice_id, h.kind, h.slot, h.deadline_at, "")[:4], [])
        if td is not None and any(o < td for o in others):
            covered.append(h.id)
        else:
            live.append(h)
    return live, covered, expired, cancelled


def cancel_held(profile_id: str, now: Optional[datetime] = None) -> int:
    """Deadline emails turned off: held reminders are not emailed later (status "off")."""
    now = now or datetime.now(timezone.utc)
    with engine.begin() as conn:
        return conn.execute(update(deadline_alerts).where(
            deadline_alerts.c.profile_id == profile_id, deadline_alerts.c.email_status == "digest")
            .values(email_status="off", email_at=now)).rowcount or 0


def _held_line(h, now: datetime) -> str:
    return _line({"deadline": {"at": h.deadline_at, "label": h.label, "kind": h.kind, "confidence": h.confidence,
                               "note": h.note, "version": h.version},
                  "left": as_utc(h.deadline_at) - now}) + f" [{h.threshold} reminder]"


def _flush_held(pid: str, now: datetime, window: Optional[timedelta], to: list[str],
                alert_labels: Optional[list] = None) -> dict:
    """Resolve held milestones each tick (see run_alerts). `window` None: no promotion."""
    st = {"covered": 0, "promoted": 0, "expired": 0, "cancelled": 0}
    with engine.begin() as conn:
        live, covered, expired, cancelled = _resolve_held(conn, pid, now, alert_labels)
        for ids, status in ((covered, "covered"), (expired, "expired"), (cancelled, "cancelled")):
            if ids:
                conn.execute(update(deadline_alerts).where(deadline_alerts.c.id.in_(ids))
                             .values(email_status=status, email_at=now))
                st[status] = len(ids)
    if window is None:
        return st
    due = [h for h in live if as_utc(h.deadline_at) - now <= window and (
        not h.email_attempts or alerting.retry_due("failed", h.email_attempts, h.email_at or h.created_at, now))]
    if not due:
        return st
    rows, intro, by_notice = {}, [], {}
    for h in due:
        by_notice.setdefault(h.notice_id, []).append(h)
    leads = _lead_rows(pid, by_notice)
    for nid, hs in by_notice.items():
        if nid in leads:
            rows[nid] = leads[nid]
        intro.append(f"{hs[0].title or nid} ({hs[0].solicitation_number or nid})\n" +
                     "\n".join(f"  - {_held_line(h, now)}" for h in hs))
    left = min(as_utc(h.deadline_at) - now for h in due)
    subject = f"[{pid}] Deadline{'s' if len(due) > 1 else ''} within {_left(left).replace(' 00 min', '')}: " + \
        ", ".join(h.kind for h in due)[:120]
    ok, _ = notify.send_email(to, subject, list(rows.values()),
                              intro="Deadlines on notices you marked Bid (held reminder, now close):\n\n" +
                                    "\n\n".join(intro))
    with engine.begin() as conn:
        for h in due:
            conn.execute(update(deadline_alerts).where(deadline_alerts.c.id == h.id).values(
                email_status="sent" if ok else "digest", email_at=now, email_attempts=(h.email_attempts or 0) + 1))
    st["promoted"] = len(due) if ok else 0
    return st


def _record_alert(a: dict, pid: str, es: Optional[str], hs: Optional[str], now: datetime) -> None:
    """Store what happened, per channel. On a retry only the channel tried now is touched."""
    d = a["deadline"]
    with engine.begin() as conn:
        if a.get("retry_id"):
            values: dict[str, Any] = {}
            if es is not None:
                values.update(email_status=es, email_at=now,
                              email_attempts=a["email_attempts"] + (1 if _tried(es) else 0))
            if hs is not None:
                values.update(webhook_status=hs, webhook_at=now,
                              webhook_attempts=a["webhook_attempts"] + (1 if _tried(hs) else 0))
            conn.execute(update(deadline_alerts).where(deadline_alerts.c.id == a["retry_id"]).values(**values))
            return
        values = dict(deadline_id=d["id"], notice_id=d["notice_id"], profile_id=pid, kind=d["kind"],
                      slot=d.get("slot") or "", threshold=a["threshold"], deadline_at=d["at"],
                      email_status=es or "off", webhook_status=hs or "off",
                      email_attempts=1 if _tried(es) else 0, webhook_attempts=1 if _tried(hs) else 0,
                      email_at=now if es is not None else None, webhook_at=now if hs is not None else None,
                      created_at=now)
        try:
            with conn.begin_nested():
                conn.execute(insert(deadline_alerts).values(**values))
        except IntegrityError:
            # a row for this (deadline_id, profile, threshold) already exists: record the outcome
            # on it, so the milestone is never treated as new again (no resend loop)
            tried = {k: v for k, v in values.items()
                     if k.startswith(("email", "webhook")) and (k.startswith("email") and es is not None
                                                                or k.startswith("webhook") and hs is not None)}
            conn.execute(update(deadline_alerts).where(
                deadline_alerts.c.deadline_id == d["id"], deadline_alerts.c.profile_id == pid,
                deadline_alerts.c.threshold == a["threshold"]).values(slot=values["slot"], **tried))


def digest_pending(profile_id: str, now: Optional[datetime] = None, profile: Optional[dict] = None,
                   dry_run: bool = False) -> tuple[str, Callable[[], None]]:
    """(text for the daily digest, mark-as-digested) for deadline alerts held for the digest.

    Grouped by notice. Each held milestone is listed in one digest only; one a
    tighter alert already covered is left out ("covered"), and one whose deadline
    passed before a digest went out is never emailed ("expired")."""
    now = now or datetime.now(timezone.utc)
    if profile is None:
        from .config import load_profiles
        profile = load_profiles().get(profile_id) or {}
    cfg = config(profile) or DEFAULTS
    with engine.begin() as conn:
        live, covered, expired, cancelled = _resolve_held(conn, profile_id, now, cfg["alert_labels"])
        # final whether or not a digest goes out: never listed later
        for ids, status in ((covered, "covered"), (expired, "expired"), (cancelled, "cancelled")):
            if ids and not dry_run:
                conn.execute(update(deadline_alerts).where(deadline_alerts.c.id.in_(ids))
                             .values(email_status=status, email_at=now))
    by_notice: dict[str, list] = {}
    for h in live:
        by_notice.setdefault(h.notice_id, []).append(h)
    blocks = [f"{hs[0].title or nid} ({hs[0].solicitation_number or nid})\n" +
              "\n".join(f"  - {_held_line(h, now)}" for h in hs) for nid, hs in by_notice.items()]
    text = ("Upcoming deadlines on notices you marked Bid (7-day / 72-hour reminders):\n\n" +
            "\n\n".join(blocks)) if blocks else ""

    def mark() -> None:
        with engine.begin() as conn:
            if live:
                conn.execute(update(deadline_alerts).where(deadline_alerts.c.id.in_([h.id for h in live]))
                             .values(email_status="digested", email_at=now))
    return text, mark


def run(profiles: dict[str, dict], now: Optional[datetime] = None, dry_run: bool = False,
        echo: Optional[Callable[[str], None]] = None) -> dict:
    """Sync every candidate's deadlines, then send what is due."""
    s = sync(profiles, now=now)
    if s.get("disabled"):
        return s
    return {"sync": s, "alerts": run_alerts(profiles, now=now, dry_run=dry_run)}
