"""Deadline ladder (Gap 7): every dated obligation on a notice, with alerts.

Kinds: DUE, QUESTIONS, SITE_VISIT, AMENDMENT_ACK, ORAL, OTHER. Fed from:

* DUE: SAM's response deadline. The amendment watcher's latest snapshot (Gap 2)
  wins over the CSV/API row when it is newer. Your hand-entered due date (the
  watcher's "Your own values") is a manual DUE.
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
(`thresholds`). Each threshold goes out once per deadline version, and only the
tightest one crossed is sent, so a deadline added at 30 h gets "24h" and later
"4h", never a burst of 7d+72h+24h. One email per profile per run and one
webhook per notice (`event: opportunity.deadline`) go through notify.py's
channels. A failed send is retried on the next run.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import notify
from .config import settings
from .db import (
    as_utc, deadline_alerts, document_gates, engine, notice_deadlines, notice_watch, opportunities, scores,
    utcnow,
)

ET = ZoneInfo("America/New_York")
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
    at, conf, note, source = as_utc(opp.get("response_deadline")), "HIGH", None, "sam"
    sam_at = snap.get("response_deadline")
    if sam_at and (at is None or (as_utc(w.get("last_ok_at")) or datetime.min.replace(tzinfo=timezone.utc))
                   >= (as_utc(opp.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc))):
        try:
            at = as_utc(datetime.fromisoformat(sam_at))
            conf, note, source = (w.get("deadline_confidence") or "HIGH"), w.get("deadline_note"), "watch"
        except ValueError:
            pass
    if at is None:
        return None
    return {"kind": "DUE", "slot": "", "at": at, "confidence": conf, "source": source,
            "label": LABEL["DUE"], "note": note, "amendment": w.get("manual_amendment_number")
            if w.get("manual_amendment_number") is not None else w.get("amendment_number"),
            "manual_at": as_utc(w.get("manual_deadline"))}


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
        open_ = or_(opportunities.c.response_deadline.is_(None),
                    opportunities.c.response_deadline >= now - timedelta(days=1))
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
                if wanted and r.notice_id not in out:
                    out.append(r.notice_id)
            # labelled bid with your own later due date, even if SAM's has passed
            for (nid,) in conn.execute(select(notice_watch.c.notice_id)
                                       .where(notice_watch.c.manual_deadline >= now)):
                if labels.get(nid) in cfg["alert_labels"] and nid not in out:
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


def due_alerts(profiles: dict[str, dict], now: Optional[datetime] = None) -> list[dict]:
    """[{deadline row, profile_id, threshold, left}] that need an alert now."""
    now = now or datetime.now(timezone.utc)
    out = []
    with engine.connect() as conn:
        for pid, p in profiles.items():
            cfg = config(p)
            if cfg is None:
                continue
            ladder = _thresholds(cfg)
            labels = _latest_labels(conn, pid)
            nids = [n for n, label in labels.items() if label in cfg["alert_labels"]]
            if not nids:
                continue
            done = {(r.deadline_id, r.threshold): r for r in conn.execute(
                select(deadline_alerts).where(deadline_alerts.c.profile_id == pid,
                                              deadline_alerts.c.notice_id.in_(nids)))}
            for r in conn.execute(select(notice_deadlines).where(notice_deadlines.c.notice_id.in_(nids),
                                                                 notice_deadlines.c.active.is_(True))):
                left = as_utc(r.at) - now
                if left <= timedelta(0):
                    continue
                crossed = [name for name, td in ladder if left <= td]
                if not crossed:
                    continue
                name = crossed[-1]                      # the tightest one crossed
                prev = done.get((r.id, name))
                if prev is not None and "failed" not in (prev.email_status, prev.webhook_status):
                    continue
                out.append({"deadline": dict(r._mapping), "profile_id": pid, "threshold": name,
                            "left": left, "retry_id": prev.id if prev is not None else None})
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


def run_alerts(profiles: dict[str, dict], now: Optional[datetime] = None, dry_run: bool = False) -> dict:
    """Send deadline alerts that are due (email + webhook, as configured)."""
    now = now or datetime.now(timezone.utc)
    todo = due_alerts(profiles, now)
    stats = {"due": len(todo), "notices": 0, "sent": 0, "failed": 0}
    if dry_run:
        stats["would_alert"] = [f"{a['deadline']['notice_id']}:{a['deadline']['kind']}:{a['threshold']}" for a in todo]
        return stats
    groups: dict[str, dict[str, list[dict]]] = {}
    for a in todo:
        groups.setdefault(a["profile_id"], {}).setdefault(a["deadline"]["notice_id"], []).append(a)
    for pid, by_notice in groups.items():
        cfg = profiles[pid].get("notify") or {}
        hook_on = notify.webhook_wants(cfg, "opportunity.deadline")
        email_cfg = cfg.get("email") or {}
        to = email_cfg.get("to") or []
        email_on = bool(email_cfg.get("enabled") and settings.smtp_host and to)
        rows, hook, intro = {}, {}, []
        for nid, items in by_notice.items():
            with engine.connect() as conn:
                r = conn.execute(select(scores, opportunities)
                                 .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
                                 .where(scores.c.notice_id == nid, scores.c.profile_id == pid)).first()
            if r is None:
                continue
            row = rows[nid] = dict(r._mapping)
            stats["notices"] += 1
            items.sort(key=lambda a: as_utc(a["deadline"]["at"]))
            label = ", ".join(f"{a['deadline']['kind']} in {a['threshold']}" for a in items)
            if hook_on:
                body = notify.payload(row, pid)
                body.update({"event": "opportunity.deadline", "alert_label": f"Deadline: {label}",
                             "priority": "high" if min(parse_threshold(a["threshold"]) for a in items)
                             <= timedelta(hours=24) else "normal",
                             "deadline_alerts": [{
                                 "kind": a["deadline"]["kind"], "label": a["deadline"]["label"],
                                 "at": as_utc(a["deadline"]["at"]).isoformat(), "threshold": a["threshold"],
                                 "hours_left": round(a["left"].total_seconds() / 3600, 1),
                                 "confidence": a["deadline"]["confidence"], "version": a["deadline"]["version"],
                                 "note": a["deadline"].get("note")} for a in items]})
                ok, _ = notify.send_webhook(body)
                hook[nid] = "sent" if ok else "failed"
            else:
                hook[nid] = "off"
            intro.append(f"{row['title']} ({row.get('solicitation_number') or nid})\n" +
                         "\n".join(f"  - {_line(a)}" for a in items))
        email_status = "off"
        if email_on and rows:
            tight = min(parse_threshold(a["threshold"]) for items in by_notice.values() for a in items)
            subject = f"[{pid}] Deadline{'s' if len(todo) > 1 else ''} within {_left(tight).replace(' 00 min', '')}: " + \
                      ", ".join(f"{a['deadline']['kind']}" for items in by_notice.values() for a in items)[:120]
            ok, _ = notify.send_email(to, subject, list(rows.values()),
                                      intro="Deadlines on notices you marked Bid:\n\n" + "\n\n".join(intro))
            email_status = "sent" if ok else "failed"
        for nid, items in by_notice.items():
            if nid not in rows:
                continue
            for a in items:
                values = dict(deadline_id=a["deadline"]["id"], notice_id=nid, profile_id=pid,
                              kind=a["deadline"]["kind"], threshold=a["threshold"], deadline_at=a["deadline"]["at"],
                              email_status=email_status, webhook_status=hook[nid], created_at=now)
                failed = "failed" in (email_status, hook[nid])
                stats["failed" if failed else "sent"] += 1
                with engine.begin() as conn:
                    if a.get("retry_id"):
                        conn.execute(update(deadline_alerts).where(deadline_alerts.c.id == a["retry_id"])
                                     .values(**values))
                    else:
                        try:
                            with conn.begin_nested():
                                conn.execute(insert(deadline_alerts).values(**values))
                        except IntegrityError:
                            pass
    return stats


def run(profiles: dict[str, dict], now: Optional[datetime] = None, dry_run: bool = False,
        echo: Optional[Callable[[str], None]] = None) -> dict:
    """Sync every candidate's deadlines, then send what is due."""
    s = sync(profiles, now=now)
    if s.get("disabled"):
        return s
    return {"sync": s, "alerts": run_alerts(profiles, now=now, dry_run=dry_run)}
