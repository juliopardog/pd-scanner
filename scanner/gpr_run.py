"""The daily Georgia Procurement Registry check (weekdays ~7:40 AM ET).

  1. Read every open event from the GPR search (scanner.gpr), save the raw
     listing, and update `gpr_events`: new / still open / dropped.
  2. Read the event page of every new or changed event, every event already
     shown to Julio that is still open, and every event with an upcoming
     conference; detect changes (due date, conference, attachments ...).
  3. Decide fit (scanner.gpr_fit, optional Jev pass) and compare the GPR close
     time with the time in the solicitation document when GPR hosts one.
  4. Report through the existing channels: one email, one webhook per item,
     and a line in the daily digest. Mandatory pre-bid conferences today or in
     the next 3 business days are flagged every day while in the window
     (optional conferences at a lower tier). Nothing new and no mandatory
     pre-bid in the window = no email.

`python -m scanner gpr` runs it once; the worker runs it on schedule.
"""
from __future__ import annotations

import json
import re
import shutil
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import and_, func, insert, select, true, update
from sqlalchemy.exc import IntegrityError

from . import business_days, gpr, gpr_fit
from .config import load_profiles, settings
from .db import as_utc, engine, gpr_alerts, gpr_events, runs, utcnow

JOB = "gpr"
MAX_FAILED_RUNS_PER_DAY = 3
DROP_GUARD = 0.8          # a listing with < 80% of yesterday's open events is treated as incomplete
DOC_NAME_FIRST = re.compile(r"addend|amend", re.I)
DOC_NAME_MAIN = re.compile(r"\b(itb|ifb|rfp|rfq|rfs|bid|solicitation|invitation|proposal|quote)\b", re.I)
DOC_TYPES = {"pdf", "docx", "doc", "txt", "rtf", "htm", "html"}


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.tz or "America/New_York")


def _day(now: datetime) -> str:
    return now.astimezone(_tz()).date().isoformat()


def _gpr_dir(*parts: str) -> Path:
    p = settings.data_dir / "gpr"
    for part in parts:
        p = p / part
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:120]


def _fit_columns(values: dict) -> dict:
    """Trim strings to their column size (Postgres rejects longer values; SQLite would not)."""
    out = dict(values)
    for k, v in values.items():
        col = gpr_events.c.get(k)
        n = getattr(getattr(col, "type", None), "length", None)
        if n and isinstance(v, str) and len(v) > n:
            out[k] = v[:n]
    return out


def _ev(row) -> dict:
    d = dict(row._mapping) if hasattr(row, "_mapping") else dict(row)
    for k in ("posting_at", "closing_at", "conference_at", "first_seen", "last_seen", "dropped_at",
              "surfaced_at", "detail_fetched_at", "changed_at", "changes_reported_at", "drop_reported_at",
              "updated_at"):
        if k in d:
            d[k] = as_utc(d[k])
    return d


# ------------------------------------------------------------- step 1 ---

def sync_listing(conn, rows: list[dict], info: dict, now: datetime) -> dict:
    """Upsert the open events. Returns ids that are new / changed / dropped."""
    parsed = [gpr.parse_listing_row(r) for r in rows]
    parsed = [p for p in parsed if p["esource_number"]]
    known = {r.esource_number: r for r in conn.execute(
        select(gpr_events.c.esource_number, gpr_events.c.last_payload_hash, gpr_events.c.closing_at,
               gpr_events.c.dropped_at))}
    new_ids, changed_ids, reopened = [], [], []
    for p in parsed:
        values = {k: p[k] for k in ("source_id", "title", "agency_code", "agency_name", "government_type",
                                    "bid_process_type", "status", "posting_at", "closing_at", "closing_str",
                                    "url")}
        values.update(last_payload_hash=p["payload_hash"], last_seen=now, updated_at=now)
        old = known.get(p["esource_number"])
        if old is None:
            conn.execute(insert(gpr_events).values(esource_number=p["esource_number"], first_seen=now,
                                                   fit=0, **_fit_columns(values)))
            new_ids.append(p["esource_number"])
            continue
        if old.dropped_at is not None:
            reopened.append(p["esource_number"])
        values["dropped_at"] = None
        conn.execute(update(gpr_events).where(gpr_events.c.esource_number == p["esource_number"])
                     .values(**_fit_columns(values)))
        if old.last_payload_hash != p["payload_hash"]:
            changed_ids.append(p["esource_number"])

    # Dropped = open at the last run, not in today's list. Only trust that when
    # the listing looks complete; a short read must not "close" half the registry.
    listed = {p["esource_number"] for p in parsed}
    prev_open = [r.esource_number for r in known.values() if r.dropped_at is None]
    gone = [e for e in prev_open if e not in listed]
    drop_ok = bool(parsed) and (len(listed) >= DROP_GUARD * len(prev_open)
                                or (info.get("complete") and len(listed) >= 0.5 * len(prev_open)))
    dropped = []
    if gone and drop_ok:
        for e in gone:
            conn.execute(update(gpr_events).where(gpr_events.c.esource_number == e)
                         .values(dropped_at=now, updated_at=now))
        dropped = gone
    return {"new": new_ids, "changed": changed_ids, "dropped": dropped, "reopened": reopened,
            "drop_check": "ok" if drop_ok else f"skipped: listing has {len(listed)} of {len(prev_open)} "
                                                 "previously open events"}


# ------------------------------------------------------------- step 2 ---

def detail_targets(conn, sync: dict, cfg: dict, now: datetime) -> list[dict]:
    """Events whose page must be (re)read this run."""
    q = select(gpr_events).where(gpr_events.c.dropped_at.is_(None), gpr_events.c.last_seen >= now)
    out = []
    want = set(sync["new"]) | set(sync["changed"]) | set(sync["reopened"])
    for r in conn.execute(q):
        e = _ev(r)
        reason = None
        if e["esource_number"] in want:
            reason = "new" if e["esource_number"] in sync["new"] else "changed"
        elif e["detail_fetched_at"] is None or e["detail_error"]:
            reason = "missing"
        elif (cfg.get("refetch_tracked", True) and e["surfaced_at"] is not None
              and (e["closing_at"] is None or e["closing_at"] >= now - timedelta(days=1))):
            reason = "tracked"
        elif (cfg.get("refetch_tracked", True) and e["conference_at"] is not None
              and e["conference_at"] >= now - timedelta(days=1) and not e["excluded_by"]):
            reason = "conference"
        if reason:
            e["_why"] = reason
            out.append(e)
    order = {"new": 0, "changed": 1, "tracked": 2, "conference": 3, "missing": 4}
    out.sort(key=lambda e: order.get(e["_why"], 9))
    return out


def fetch_details(conn, gc: gpr.GprClient, targets: list[dict], now: datetime,
                  echo: Callable[[str], None] | None = None) -> dict:
    day_dir = _gpr_dir("html", _day(now))
    stats = {"fetched": 0, "failed": 0, "changes": 0, "errors": []}
    for i, e in enumerate(targets):
        es = e["esource_number"]
        try:
            text = gc.detail(es, e["source_id"])
        except gpr.GprError as err:
            stats["failed"] += 1
            if len(stats["errors"]) < 10:
                stats["errors"].append(f"{es}: {err}"[:200])
            conn.execute(update(gpr_events).where(gpr_events.c.esource_number == es)
                         .values(detail_error=str(err)[:500], updated_at=now))
            continue
        path = day_dir / f"{_safe(es)}.html"
        try:
            path.write_text(text, encoding="utf-8")
        except OSError:
            path = None
        d = gpr.parse_detail(text)
        conf = d.get("conference") or {}
        conf_at = datetime.fromisoformat(conf["at"]) if conf.get("at") else None
        old = e.get("detail") or None
        changes = gpr.diff_details(old, d) if old else []
        h = gpr.detail_hash(d)
        values = dict(
            category_type=d.get("category_type"), event_type=d.get("event_type"),
            description=d.get("description"), nigp=d.get("nigp"), attachments=d.get("attachments"),
            buyer=d.get("buyer"), conference=conf or None, conference_at=conf_at,
            conference_mandatory=1 if conf.get("mandatory") else 0, links=d.get("links"),
            external_url=d.get("external_url"), portal=d.get("portal"),
            detail=d,
            detail_hash=h, detail_fetched_at=now, detail_error=None,
            raw_html_path=str(path) if path else None, updated_at=now)
        if changes:
            stats["changes"] += 1
            prior = e.get("changes") if e.get("changes_reported_at") is None else None
            values.update(changes=(prior or []) + changes, changed_at=now)
        conn.execute(update(gpr_events).where(gpr_events.c.esource_number == es).values(**_fit_columns(values)))
        stats["fetched"] += 1
        if echo and (i + 1) % 50 == 0:
            echo(f"  read {i + 1}/{len(targets)} event pages")
    return stats


def record_closing_changes(conn, before: dict[str, Optional[datetime]], now: datetime) -> int:
    """Due date moved in the listing -> a change on that event."""
    n = 0
    for es, old in before.items():
        row = conn.execute(select(gpr_events.c.closing_at, gpr_events.c.changes,
                                  gpr_events.c.changes_reported_at)
                           .where(gpr_events.c.esource_number == es)).first()
        if row is None:
            continue
        new = as_utc(row.closing_at)
        old = as_utc(old)
        if old and new and old != new:
            prior = (row.changes or []) if row.changes_reported_at is None else []
            msg = f"Due date changed: {gpr.fmt_et(old)} -> {gpr.fmt_et(new)}"
            if msg not in prior:
                conn.execute(update(gpr_events).where(gpr_events.c.esource_number == es)
                             .values(changes=prior + [msg], changed_at=now, changes_reported_at=None))
                n += 1
    return n


# ------------------------------------------------------------- step 3 ---

def apply_fit(conn, profile: dict, cfg: dict, now: datetime, only: Optional[set[str]] = None,
              jev_client: Optional[httpx.Client] = None) -> dict:
    fit_cfg = cfg["fit"]
    q = select(gpr_events).where(gpr_events.c.dropped_at.is_(None), gpr_events.c.detail_fetched_at.is_not(None))
    events = [_ev(r) for r in conn.execute(q)]
    if only is not None:
        events = [e for e in events if e["esource_number"] in only]
    results = {}
    for e in events:
        results[e["esource_number"]] = (e, gpr_fit.evaluate(e, fit_cfg))

    # Jev second opinion (optional, needs JEV_API_KEY).
    jcfg = fit_cfg.get("jev") or {}
    jev_stats = {"asked": 0, "errors": 0}
    if jcfg.get("enabled") and settings.jev_api_key:
        from . import jev
        qs = {"fit": jev.questions(profile)["fit"]}
        todo = [(e, r) for e, r in results.values()
                if not r["excluded_by"] and r["points"] >= float(jcfg.get("min_points", 5))
                and e.get("jev_hash") != e.get("detail_hash")]
        todo.sort(key=lambda er: -er[1]["points"])
        client = jev_client or httpx.Client(timeout=45)
        for e, r in todo[: int(jcfg.get("max_per_run", 60))]:
            try:
                answers = jev.ask(gpr_fit.jev_state(e), qs, client)
                fit = jev.parse(answers.get("answers")).get("fit")
            except Exception:
                jev_stats["errors"] += 1
                continue
            jev_stats["asked"] += 1
            e["jev_fit"] = fit
            e["jev_hash"] = e.get("detail_hash")
            conn.execute(update(gpr_events).where(gpr_events.c.esource_number == e["esource_number"])
                         .values(jev_fit=fit, jev_hash=e.get("detail_hash")))

    fit_count = 0
    for es, (e, r) in results.items():
        fit, reasons = r["fit"], list(r["reasons"])
        jf = e.get("jev_fit")
        if jf is not None and not r["excluded_by"] and jcfg.get("enabled"):
            if not fit and jf >= float(jcfg.get("promote_at", 75)):
                fit = True
                reasons.append(f"Jev fit {jf:.0f} >= {jcfg.get('promote_at', 75)}: promoted")
            elif fit and jf < float(jcfg.get("drop_below", 25)) and r["points"] - r["keyword_points"] < float(
                    fit_cfg.get("min_points", 15)):
                fit = False
                reasons.append(f"Jev fit {jf:.0f} < {jcfg.get('drop_below', 25)}: keyword match dropped")
            else:
                reasons.append(f"Jev fit {jf:.0f}")
        fit_count += int(fit)
        conn.execute(update(gpr_events).where(gpr_events.c.esource_number == es).values(
            fit=1 if fit else 0, fit_points=r["points"], fit_reasons=reasons, fit_lanes=r["lanes"],
            excluded_by=(r["excluded_by"] or None) and r["excluded_by"][:128]))
    return {"evaluated": len(results), "fit": fit_count, "jev": jev_stats}


def check_close_times(conn, gc: gpr.GprClient, cfg: dict, now: datetime) -> dict:
    """GPR close time vs the time printed in the solicitation document."""
    from .documents import extract_text, file_type

    pc = cfg.get("pdf_check") or {}
    stats = {"checked": 0, "files": 0, "discrepancies": 0, "errors": 0}
    if not pc.get("enabled", True):
        return stats
    max_files = int(pc.get("max_files", 3))
    max_bytes = int(float(pc.get("max_mb", 8)) * 1_000_000)
    rows = conn.execute(select(gpr_events).where(
        gpr_events.c.dropped_at.is_(None), gpr_events.c.fit == 1,
        gpr_events.c.closing_at.is_not(None))).all()
    for r in rows:
        e = _ev(r)
        atts = [a for a in (e.get("attachments") or []) if file_type(a.get("name"), None) in DOC_TYPES]
        ids = sorted(a["id"] for a in atts)
        prev = e.get("pdf_close") or {}
        if not atts or prev.get("checked_ids") == ids:
            continue
        atts.sort(key=lambda a: (0 if DOC_NAME_FIRST.search(a["name"]) else
                                 1 if DOC_NAME_MAIN.search(a["name"]) else 2, a["name"]))
        found = None
        for a in atts[:max_files]:
            try:
                data, _ = gc.attachment(a["url"], max_bytes)
                stats["files"] += 1
                text = extract_text(data, file_type(a.get("name"), None))
            except Exception:
                stats["errors"] += 1
                continue
            hit = gpr_fit.find_pdf_close_time(text, e["closing_at"])
            if hit:
                found = {**hit, "file": a["name"]}
                break
        stats["checked"] += 1
        disc = gpr_fit.discrepancy(e["closing_at"], found)
        values = {"pdf_close": {**(found or {}), "checked_ids": ids, "checked_at": now.isoformat()},
                  "close_discrepancy": disc}
        if disc:
            stats["discrepancies"] += 1
            if disc != e.get("close_discrepancy") and e.get("surfaced_at") is not None:
                prior = (e.get("changes") or []) if e.get("changes_reported_at") is None else []
                values.update(changes=prior + [disc], changed_at=now, changes_reported_at=None)
        conn.execute(update(gpr_events).where(gpr_events.c.esource_number == e["esource_number"])
                     .values(**values))
    return stats


# ------------------------------------------------------------- step 4 ---

def _conf_local_date(e: dict) -> Optional[date]:
    at = e.get("conference_at")
    return at.astimezone(_tz()).date() if at else None


def prebids(conn, cfg: dict, now: datetime) -> dict[str, list[dict]]:
    """Open events with a conference today or within the next N business days."""
    pa = cfg.get("prebid_alert") or {}
    n = int(pa.get("business_days", 3))
    scope = pa.get("scope", "not_excluded")
    today = now.astimezone(_tz()).date()
    hol = business_days.holidays()
    end = business_days.window_end(today, n, hol)
    start_utc = datetime.combine(today, datetime.min.time(), _tz()).astimezone(timezone.utc)
    end_utc = datetime.combine(end + timedelta(days=1), datetime.min.time(), _tz()).astimezone(timezone.utc)
    rows = conn.execute(select(gpr_events).where(
        gpr_events.c.dropped_at.is_(None), gpr_events.c.conference_at.is_not(None),
        gpr_events.c.conference_at >= start_utc, gpr_events.c.conference_at < end_utc)).all()
    out = {"mandatory": [], "optional": []}
    for r in rows:
        e = _ev(r)
        if e.get("closing_at") and e["closing_at"] < now:
            continue
        if scope == "fit" and not e.get("fit"):
            continue
        if scope == "not_excluded" and e.get("excluded_by"):
            continue
        cd = _conf_local_date(e)
        n_bd = business_days.business_days_until(cd, today, hol) if cd else None
        e["business_days_until"] = n_bd
        e["when_text"] = ("TODAY" if cd == today else "next business day" if n_bd == 1
                          else f"in {n_bd} business days" if n_bd else "on a non-business day")
        e["window_end"] = end.isoformat()
        (out["mandatory"] if e.get("conference_mandatory") else out["optional"]).append(e)
    for k in out:
        out[k].sort(key=lambda e: (-int(e.get("fit") or 0), e["conference_at"]))   # fit first, then soonest
    return out


def _sent_today(conn, day: str, channel: str) -> set[tuple[str, str]]:
    return {(r.esource_number, r.kind) for r in conn.execute(
        select(gpr_alerts.c.esource_number, gpr_alerts.c.kind)
        .where(gpr_alerts.c.day == day, gpr_alerts.c.channel == channel))}


def build_report(conn, cfg: dict, now: datetime) -> dict:
    pb = prebids(conn, cfg, now)
    new = [_ev(r) for r in conn.execute(select(gpr_events).where(
        gpr_events.c.dropped_at.is_(None), gpr_events.c.fit == 1, gpr_events.c.surfaced_at.is_(None))
        .order_by(gpr_events.c.closing_at))]
    in_prebid = {e["esource_number"] for e in pb["mandatory"]}
    new = [e for e in new if (not e.get("closing_at") or e["closing_at"] >= now)
           and e["esource_number"] not in in_prebid]
    changed = [_ev(r) for r in conn.execute(select(gpr_events).where(
        gpr_events.c.dropped_at.is_(None), gpr_events.c.surfaced_at.is_not(None),
        gpr_events.c.changed_at.is_not(None), gpr_events.c.changes_reported_at.is_(None)))]
    changed = [e for e in changed if e.get("changes")]
    closed = [_ev(r) for r in conn.execute(select(gpr_events).where(
        gpr_events.c.dropped_at.is_not(None), gpr_events.c.surfaced_at.is_not(None),
        gpr_events.c.drop_reported_at.is_(None)))]
    items = ([("prebid", e) for e in pb["mandatory"]] + [("new", e) for e in new] +
             [("changed", e) for e in changed] + [("closed", e) for e in closed])
    listed = {e["esource_number"] for _, e in items}
    optional = [("prebid_optional", e) for e in pb["optional"] if e["esource_number"] not in listed]
    if not (cfg.get("prebid_alert") or {}).get("optional_conferences", True):
        optional = []
    for _, e in items + optional:
        e["conference_passed"] = bool(e.get("conference_at") and e["conference_at"] < now)
    return {"items": items, "optional": optional, "day": _day(now),
            "window_end": (pb["mandatory"] or pb["optional"] or [{}])[0].get("window_end")
            or business_days.window_end(now.astimezone(_tz()).date(),
                                        int((cfg.get("prebid_alert") or {}).get("business_days", 3))).isoformat()}


# ------------------------------------------------------------- rendering ---

LABELS = {"prebid": "MANDATORY PRE-BID", "prebid_optional": "Optional pre-bid", "new": "New match",
          "changed": "Changed", "closed": "Closed / removed"}


def _bd_text(e: dict) -> str:
    return e.get("when_text") or ""


def alert_label(kind: str, e: dict) -> str:
    if kind in ("prebid", "prebid_optional"):
        tier = "Mandatory" if kind == "prebid" else "Optional"
        return f"{tier} pre-bid {gpr.fmt_et(e.get('conference_at'))} ({_bd_text(e)})"
    if kind == "changed":
        return f"GPR change: {'; '.join((e.get('changes') or [])[:3])}"
    if kind == "closed":
        return "GPR event closed or removed"
    return "New GPR match"


ITEM_EVENTS = {"prebid": "gpr.prebid", "prebid_optional": "gpr.prebid", "new": "gpr.match",
               "changed": "gpr.updated", "closed": "gpr.closed"}
DAILY_KEY = "_daily"   # gpr_alerts.esource_number for the one summary webhook per day


def item_payload(kind: str, e: dict, profile_id: str) -> dict:
    conf = e.get("conference") or {}
    return {
        "event": ITEM_EVENTS[kind],
        "source": "gpr",
        "tier": {"prebid": "mandatory", "prebid_optional": "optional"}.get(kind),
        "alert_label": alert_label(kind, e),
        "profile_id": profile_id,
        "notice_id": f"gpr:{e['esource_number']}",
        "esource_number": e["esource_number"],
        "source_system": e.get("source_id"),
        "title": e.get("title"),
        "agency": e.get("agency_name"),
        "government_type": e.get("government_type"),
        "category_type": e.get("category_type"),
        "closing_at": e["closing_at"].isoformat() if e.get("closing_at") else None,
        "closing_gpr": e.get("closing_str"),
        "close_discrepancy": e.get("close_discrepancy"),
        "conference": {**conf, "business_days_until": e.get("business_days_until"),
                       "passed": e.get("conference_passed")} if conf else None,
        "fit": bool(e.get("fit")),
        "fit_reasons": e.get("fit_reasons") or [],
        "excluded_by": e.get("excluded_by"),
        "changes": e.get("changes") or [],
        "attachments": len(e.get("attachments") or []),
        "external_url": e.get("external_url"),
        "portal": e.get("portal"),
        "gpr_link": e.get("url") or gpr.display_url(e["esource_number"], e.get("source_id") or "gpr20"),
        "api_link": f"{settings.public_base_url}/gpr/events/{e['esource_number']}",
    }


def _item_text(kind: str, e: dict) -> str:
    conf = e.get("conference") or {}
    lines = [f"[{LABELS[kind]}] {e.get('title')}",
             f"    {e.get('agency_name') or '?'} ({e.get('government_type') or '?'}) · "
             f"{e.get('category_type') or 'category ?'} · {'FIT' if e.get('fit') else 'not a fit match'}"]
    if kind in ("prebid", "prebid_optional") or (conf and kind == "new"):
        if conf and kind == "new" and e.get("conference_passed") and conf.get("mandatory"):
            lines.append(f"    !! MANDATORY pre-bid was already held {gpr.fmt_et(e.get('conference_at'))}: "
                         "you likely cannot bid unless the buyer schedules another one")
        elif conf:
            lines.append(f"    Conference: {conf.get('attendance') or '?'} · {gpr.fmt_et(e.get('conference_at'))}"
                         + (f" ({_bd_text(e)})" if e.get("business_days_until") is not None else ""))
            venue = ", ".join(x for x in (conf.get("location"), conf.get("address")) if x)
            if venue:
                lines.append(f"    Where: {venue}")
            if conf.get("comments"):
                lines.append("    Comments (verbatim): " + conf["comments"].replace("\n", " / "))
    lines.append(f"    Due: {gpr.fmt_et(e.get('closing_at'))}")
    if e.get("close_discrepancy"):
        lines.append(f"    !! {e['close_discrepancy']}")
    if kind == "changed":
        for c in e.get("changes") or []:
            lines.append(f"    - {c}")
    if kind == "new" and e.get("fit_reasons"):
        lines.append(f"    Why: {'; '.join(e['fit_reasons'][:4])}")
    lines.append(f"    GPR: {e.get('url')}")
    if e.get("external_url"):
        lines.append(f"    Bid portal ({e.get('portal') or 'agency site'}): {e['external_url']} (view only)")
    return "\n".join(lines)


def _item_html(kind: str, e: dict) -> str:
    text = _item_text(kind, e).split("\n")
    head, rest = text[0], text[1:]
    link = escape(e.get("url") or "")
    strong = "color:#b00020;" if kind == "prebid" else ""
    return (f"<li style='margin-bottom:10px'><b style='{strong}'><a href='{link}'>{escape(head)}</a></b><br>"
            + "<br>".join(escape(x.strip()) for x in rest) + "</li>")


def summary_payload(report: dict, items: list[tuple[str, dict]], optional: list[tuple[str, dict]],
                    profile_id: str, subject: str) -> dict:
    """The one "gpr.daily" webhook: counts plus a short line per item."""
    def brief(k: str, e: dict) -> dict:
        p = item_payload(k, e, profile_id)
        return {key: p.get(key) for key in ("esource_number", "title", "agency", "alert_label", "tier",
                                            "closing_at", "closing_gpr", "close_discrepancy",
                                            "gpr_link", "api_link")}
    by = {k: [brief(kk, e) for kk, e in items if kk == k] for k in ("prebid", "new", "changed", "closed")}
    return {
        "event": "gpr.daily",
        "source": "gpr",
        "profile_id": profile_id,
        "notice_id": f"gpr:daily:{report['day']}",
        "day": report["day"],
        "alert_label": subject,
        "counts": {"mandatory_prebids": len(by["prebid"]), "optional_prebids": len(optional),
                   "new": len(by["new"]), "changed": len(by["changed"]), "closed": len(by["closed"])},
        "mandatory_prebids": by["prebid"],
        "optional_prebids": [brief(k, e) for k, e in optional],
        "new": by["new"],
        "changed": by["changed"],
        "closed": by["closed"],
        "dashboard_link": f"{settings.public_base_url}/app/#/gpr",
    }


def render(report: dict, items: list[tuple[str, dict]], optional: list[tuple[str, dict]],
           profile_id: str) -> tuple[str, str, str]:
    counts = {k: sum(1 for kk, _ in items if kk == k) for k in ("prebid", "new", "changed", "closed")}
    bits = []
    if counts["prebid"]:
        bits.append(f"{counts['prebid']} mandatory pre-bid{'s' if counts['prebid'] != 1 else ''}")
    if counts["new"]:
        bits.append(f"{counts['new']} new match{'es' if counts['new'] != 1 else ''}")
    if counts["changed"]:
        bits.append(f"{counts['changed']} changed")
    if counts["closed"]:
        bits.append(f"{counts['closed']} closed")
    subject = f"[{profile_id}] GPR: {', '.join(bits) or 'update'}"
    intro = (f"Georgia Procurement Registry check, {report['day']}. Pre-bid window: today through "
             f"{report['window_end']} (business days skip weekends and GA/federal holidays). Times are Eastern.")
    sections = []
    html_sections = []
    groups = [("prebid", "Mandatory pre-bid conferences (attend or you cannot bid)"),
              ("new", "New GPR events that fit"), ("changed", "Changes on events you were shown"),
              ("closed", "Closed or removed since the last check")]
    for kind, title in groups:
        group = [e for k, e in items if k == kind]
        if group:
            sections.append(f"== {title} ==\n\n" + "\n\n".join(_item_text(kind, e) for e in group))
            html_sections.append(f"<h3>{escape(title)}</h3><ul>"
                                 + "".join(_item_html(kind, e) for e in group) + "</ul>")
    if optional:
        sections.append("== Optional pre-bid conferences (lower priority) ==\n\n"
                        + "\n\n".join(_item_text("prebid_optional", e) for _, e in optional))
        html_sections.append("<h3>Optional pre-bid conferences (lower priority)</h3><ul>"
                             + "".join(_item_html("prebid_optional", e) for _, e in optional) + "</ul>")
    text = intro + "\n\n" + "\n\n".join(sections) + (
        "\n\nThe scanner never logs in to GPR or bid portals. Register / download there yourself.")
    html_body = (f"<p>{escape(intro)}</p>" + "".join(html_sections)
                 + "<p><small>The scanner never logs in to GPR or bid portals.</small></p>")
    return subject, text, html_body


def _record(conn, es: str, kind: str, day: str, channel: str, status: str, detail: str = "") -> None:
    try:
        with conn.begin_nested():
            conn.execute(insert(gpr_alerts).values(esource_number=es, kind=kind, day=day, channel=channel,
                                                   status=status, detail=detail[:500], sent_at=utcnow()))
    except IntegrityError:
        pass


def send_report(conn, profile_id: str, profile: dict, cfg: dict, now: datetime, dry_run: bool = False) -> dict:
    from . import notify

    report = build_report(conn, cfg, now)
    day = report["day"]
    ncfg = profile.get("notify") or {}
    email_cfg = ncfg.get("email") or {}
    to = email_cfg.get("to") or []
    email_on = bool(email_cfg.get("enabled") and to and settings.smtp_host)
    mode = cfg.get("webhook", "summary")
    if mode == "summary":
        hook_on = notify.webhook_wants(ncfg, "gpr.daily")
    elif mode == "per_event":
        hook_on = any(notify.webhook_wants(ncfg, ev) for ev in ITEM_EVENTS.values())
    else:
        hook_on = False

    sent_email = _sent_today(conn, day, "email")
    items = [(k, e) for k, e in report["items"] if (e["esource_number"], k) not in sent_email]
    optional = [(k, e) for k, e in report["optional"] if (e["esource_number"], k) not in sent_email]
    out: dict = {"mandatory_prebids_in_window": sum(1 for k, _ in report["items"] if k == "prebid"),
                 "optional_prebids_in_window": len(report["optional"]),
                 "new": sum(1 for k, _ in report["items"] if k == "new"),
                 "changed": sum(1 for k, _ in report["items"] if k == "changed"),
                 "closed": sum(1 for k, _ in report["items"] if k == "closed")}
    if not items:
        out["sent"] = "silent: nothing new and no mandatory pre-bid in the window (or already sent today)"
        return out
    subject, text, html_body = render(report, items, optional, profile_id)
    out["subject"] = subject
    if dry_run:
        out["sent"] = "dry run"
        out["preview"] = text[:4000]
        return out

    delivered = False
    if email_on:
        ok, detail = notify.send_message(to, subject, text, html_body)
        out["email"] = {"ok": ok, "detail": detail}
        if ok:
            delivered = True
            for k, e in items + optional:
                _record(conn, e["esource_number"], k, day, "email", "sent", detail)
    else:
        out["email"] = "not configured (notify.email / SMTP)"
    if hook_on and mode == "summary":
        # one webhook for the whole run (one bot run), not one per event
        if (DAILY_KEY, "daily") in _sent_today(conn, day, "webhook"):
            out["webhook"] = {"mode": "summary", "sent": 0, "failed": 0, "note": "already sent today"}
        else:
            ok, detail = notify.send_webhook(summary_payload(report, items, optional, profile_id, subject))
            if ok:
                delivered = True
                _record(conn, DAILY_KEY, "daily", day, "webhook", "sent", detail)
            out["webhook"] = {"mode": "summary", "sent": int(ok), "failed": int(not ok)}
    elif hook_on:
        sent_hook = _sent_today(conn, day, "webhook")
        ok_n = fail_n = skipped = 0
        for k, e in items + optional:
            if (e["esource_number"], k) in sent_hook:
                continue
            body = item_payload(k, e, profile_id)
            if not notify.webhook_wants(ncfg, body["event"]):
                skipped += 1
                continue
            ok, detail = notify.send_webhook(body)
            if ok:
                ok_n += 1
                delivered = True
                _record(conn, e["esource_number"], k, day, "webhook", "sent", detail)
            else:
                fail_n += 1
        out["webhook"] = {"mode": "per_event", "sent": ok_n, "failed": fail_n, "not_in_events": skipped}
    else:
        out["webhook"] = "off" if mode == "off" else "not sent (webhook off or gpr.daily not in notify.webhook.events)"
    if not email_on and not hook_on:
        # Nowhere to send: mark as shown so it lists in the app instead of piling up.
        delivered = True
        for k, e in items + optional:
            _record(conn, e["esource_number"], k, day, "email", "skipped", "no channel configured")
    if delivered:
        for k, e in items:
            col = {"new": "surfaced_at", "changed": "changes_reported_at", "closed": "drop_reported_at"}.get(k)
            if col:
                conn.execute(update(gpr_events).where(gpr_events.c.esource_number == e["esource_number"])
                             .values(**{col: now}))
            if k == "prebid" and e.get("fit") and e.get("surfaced_at") is None:
                conn.execute(update(gpr_events).where(gpr_events.c.esource_number == e["esource_number"])
                             .values(surfaced_at=now))
        out["sent"] = "ok"
    else:
        out["sent"] = "failed: will retry at the next run"
    return out


# ------------------------------------------------------------- housekeeping ---

def save_listing(rows: list[dict], now: datetime) -> Optional[str]:
    try:
        path = _gpr_dir("listing") / f"{_day(now)}.json"
        path.write_text(json.dumps(rows, default=str), encoding="utf-8")
        return str(path)
    except OSError:
        return None


def purge_html(keep_days: int, now: datetime) -> int:
    root = settings.data_dir / "gpr"
    cutoff = now.astimezone(_tz()).date() - timedelta(days=keep_days)
    removed = 0
    for sub in ("html", "listing"):
        base = root / sub
        if not base.exists():
            continue
        for p in base.iterdir():
            stem = p.stem if p.is_file() else p.name
            try:
                d = date.fromisoformat(stem[:10])
            except ValueError:
                continue
            if d < cutoff:
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
                removed += 1
    return removed


def _log_run(started: datetime, status: str, stats: dict) -> None:
    with engine.begin() as conn:
        conn.execute(insert(runs).values(job=JOB, started_at=started, finished_at=utcnow(), status=status,
                                         stats=json.loads(json.dumps(stats, default=str))))


# ------------------------------------------------------------- entry points ---

def run(profiles: Optional[dict] = None, dry_run: bool = False, force: bool = False,
        gc: Optional[gpr.GprClient] = None, now: Optional[datetime] = None,
        echo: Optional[Callable[[str], None]] = None, jev_client: Optional[httpx.Client] = None,
        trigger: str = "cli") -> dict:
    """One full GPR check. Logged as a `runs` row (job "gpr") unless dry_run."""
    profiles = profiles or load_profiles()
    pid, profile = gpr_fit.gpr_profile(profiles)
    if profile is None:
        if not force:
            return {"skipped": "gpr.enabled is false in every profile"}
        pid, profile = next(iter(profiles.items()))
    cfg = gpr_fit.settings_of(profile)
    now = now or utcnow()
    started = utcnow()
    gc = gc or gpr.GprClient()
    say = echo or (lambda _m: None)
    stats: dict = {"profile": pid, "trigger": trigger}
    status = "ok"
    try:
        t0 = time.monotonic()
        rows, info = gc.list_open()
        stats["listing"] = info
        say(f"GPR: {info['unique']} open events (site says {info['records_total']})")
        stats["listing_file"] = save_listing(rows, now)
        if not rows:
            raise gpr.GprError("the GPR search returned no events (session or site problem)")
        with engine.begin() as conn:
            before = {r.esource_number: r.closing_at for r in conn.execute(
                select(gpr_events.c.esource_number, gpr_events.c.closing_at)
                .where(gpr_events.c.surfaced_at.is_not(None), gpr_events.c.dropped_at.is_(None)))}
            sync = sync_listing(conn, rows, info, now)
            stats["new"], stats["dropped"] = len(sync["new"]), len(sync["dropped"])
            stats["changed_listing"] = len(sync["changed"])
            stats["drop_check"] = sync["drop_check"]
            stats["due_date_changes"] = record_closing_changes(conn, before, now)
            targets = detail_targets(conn, sync, cfg, now)
        say(f"GPR: {len(sync['new'])} new, {len(sync['dropped'])} dropped; reading {len(targets)} event pages")
        with engine.begin() as conn:
            stats["details"] = fetch_details(conn, gc, targets, now, echo=say)
        with engine.begin() as conn:
            stats["fit"] = apply_fit(conn, profile, cfg, now, jev_client=jev_client)
        with engine.begin() as conn:
            try:
                stats["close_time_check"] = check_close_times(conn, gc, cfg, now)
            except Exception as e:  # a bonus check; never block the alert
                stats["close_time_check"] = f"error: {type(e).__name__}: {e}"[:300]
        with engine.begin() as conn:
            stats["open_events"] = conn.execute(select(func.count()).select_from(gpr_events)
                                                .where(gpr_events.c.dropped_at.is_(None))).scalar() or 0
            stats["open_fit"] = conn.execute(select(func.count()).select_from(gpr_events).where(
                gpr_events.c.dropped_at.is_(None), gpr_events.c.fit == 1)).scalar() or 0
            stats["report"] = send_report(conn, pid, profile, cfg, now, dry_run=dry_run)
        stats["purged_files"] = purge_html(int(cfg.get("keep_html_days") or 45), now)
        stats["calls"] = dict(gc.calls)
        stats["call_failures"] = dict(gc.failures)
        stats["seconds"] = round(time.monotonic() - t0, 1)
        try:   # same backlog signal as a SAM cycle; never fails this run
            from . import backlog
            stats["backlog"] = backlog.consider(profiles, now=now, dry_run=dry_run)
        except Exception as e:
            stats["backlog"] = f"error: {type(e).__name__}: {e}"[:300]
        if stats["details"]["failed"] and stats["details"]["failed"] > max(5, len(targets) // 4):
            status = "partial"
        return stats
    except Exception as e:
        status = "failed"
        stats["error"] = f"{type(e).__name__}: {e}"[:1000]
        stats["traceback"] = "\n".join(traceback.format_exc().strip().splitlines()[-8:])[:3000]
        stats["calls"] = dict(gc.calls)
        stats["call_failures"] = dict(gc.failures)
        raise
    finally:
        if not dry_run:
            try:
                _log_run(started, status, stats)
            except Exception:
                traceback.print_exc()


def due(now: Optional[datetime] = None, profiles: Optional[dict] = None) -> bool:
    """Should the worker run the GPR check now? (weekday, after the set time, not done today)"""
    profiles = profiles or load_profiles()
    _, profile = gpr_fit.gpr_profile(profiles)
    if profile is None:
        return False
    cfg = gpr_fit.settings_of(profile)
    now = now or utcnow()
    local = now.astimezone(_tz())
    sched = cfg.get("schedule") or {}
    if sched.get("weekdays_only", True) and local.weekday() >= 5:
        return False
    hh, mm = (int(x) for x in str(sched.get("time", "07:40")).split(":"))
    if (local.hour, local.minute) < (hh, mm):
        return False
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    with engine.connect() as conn:
        counts = dict(conn.execute(select(runs.c.status, func.count()).where(
            runs.c.job == JOB, runs.c.started_at >= midnight).group_by(runs.c.status)).all())
    if counts.get("ok", 0) or counts.get("partial", 0):
        return False
    return counts.get("failed", 0) < MAX_FAILED_RUNS_PER_DAY


def next_run_at(now: Optional[datetime] = None, cfg: Optional[dict] = None, ran_today: bool = False) -> datetime:
    now = now or utcnow()
    cfg = cfg or {}
    sched = cfg.get("schedule") or {}
    hh, mm = (int(x) for x in str(sched.get("time", "07:40")).split(":"))
    local = now.astimezone(_tz())
    cand = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if ran_today:
        cand += timedelta(days=1)
    elif local > cand:
        cand = local          # due now: runs at the worker's next check
    while sched.get("weekdays_only", True) and cand.weekday() >= 5:
        cand = (cand + timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    return cand.astimezone(timezone.utc)


def system_status(now: Optional[datetime] = None) -> dict:
    """For /system: last GPR run, next run, counts, and a problem line if any."""
    now = now or utcnow()
    try:
        profiles = load_profiles()
    except SystemExit:
        profiles = {}
    pid, profile = gpr_fit.gpr_profile(profiles)
    cfg = gpr_fit.settings_of(profile or {})
    with engine.connect() as conn:
        last = conn.execute(select(runs).where(runs.c.job == JOB)
                            .order_by(runs.c.started_at.desc(), runs.c.id.desc()).limit(1)).first()
        last_ok = conn.execute(select(runs.c.started_at).where(runs.c.job == JOB, runs.c.status.in_(("ok", "partial")))
                               .order_by(runs.c.started_at.desc()).limit(1)).first()
        open_n = conn.execute(select(func.count()).select_from(gpr_events)
                              .where(gpr_events.c.dropped_at.is_(None))).scalar() or 0
        fit_n = conn.execute(select(func.count()).select_from(gpr_events).where(
            gpr_events.c.dropped_at.is_(None), gpr_events.c.fit == 1)).scalar() or 0
        pb = prebids(conn, cfg, now) if profile else {"mandatory": [], "optional": []}
    st = (last.stats or {}) if last is not None else {}
    local = now.astimezone(_tz())
    ran_today = last_ok is not None and as_utc(last_ok.started_at).astimezone(_tz()).date() == local.date()
    problem = None
    if profile is not None:
        if last is not None and last.status == "failed":
            problem = f"The last GPR check failed: {st.get('error', 'unknown error')}. It retries at the next check."
        elif last_ok is None:
            problem = None if last is None else "No GPR check has succeeded yet."
        elif now - as_utc(last_ok.started_at) > timedelta(days=4):
            problem = f"No successful GPR check since {as_utc(last_ok.started_at):%Y-%m-%d}."
    report = st.get("report") if isinstance(st.get("report"), dict) else {}
    return {
        "enabled": profile is not None,
        "profile": pid,
        "schedule": cfg.get("schedule"),
        "last_run": None if last is None else {
            "started_at": as_utc(last.started_at).isoformat(),
            "finished_at": as_utc(last.finished_at).isoformat() if last.finished_at else None,
            "status": last.status,
            "open_events": st.get("open_events"),
            "new": st.get("new"), "dropped": st.get("dropped"),
            "fit": (st.get("fit") or {}).get("fit") if isinstance(st.get("fit"), dict) else None,
            "details_failed": (st.get("details") or {}).get("failed") if isinstance(st.get("details"), dict) else None,
            "sent": report.get("sent"),
            "error": st.get("error"),
        },
        "last_ok_at": as_utc(last_ok.started_at).isoformat() if last_ok else None,
        "next_run_at": next_run_at(now, cfg, ran_today).isoformat() if profile else None,
        "open_events": open_n,
        "open_fit": fit_n,
        "mandatory_prebids_in_window": len(pb["mandatory"]),
        "optional_prebids_in_window": len(pb["optional"]),
        "problem": problem,
    }


def digest_line(now: Optional[datetime] = None) -> str:
    """One line for the daily digest email ('' when GPR is off)."""
    s = system_status(now)
    if not s["enabled"]:
        return ""
    m = s["mandatory_prebids_in_window"]
    last = s["last_run"] or {}
    when = ""
    if last.get("started_at"):
        when = f"; last check {gpr.fmt_et(datetime.fromisoformat(last['started_at']))} ({last.get('status')})"
    pre = (f"{m} MANDATORY pre-bid conference{'s' if m != 1 else ''} in the next 3 business days"
           if m else "no mandatory pre-bid in the next 3 business days")
    return f"GPR: {pre}; {s['open_fit']} open events fit of {s['open_events']}{when}."


# ------------------------------------------------------------- read side ---

PUBLIC_FIELDS = ("esource_number", "source_id", "title", "agency_name", "government_type", "category_type",
                 "event_type", "status", "posting_at", "closing_at", "closing_str", "url", "conference",
                 "conference_at", "conference_mandatory", "external_url", "portal", "fit", "fit_points",
                 "fit_lanes", "fit_reasons", "excluded_by", "jev_fit", "close_discrepancy", "changes",
                 "changed_at", "first_seen", "last_seen", "dropped_at", "surfaced_at", "detail_fetched_at",
                 "detail_error")


def event_out(e: dict, full: bool = False) -> dict:
    out = {k: e.get(k) for k in PUBLIC_FIELDS}
    out["fit"] = bool(out["fit"])
    out["conference_mandatory"] = bool(out["conference_mandatory"])
    out["attachments"] = len(e.get("attachments") or [])
    if full:
        out.update(description=e.get("description"), nigp=e.get("nigp"), attachments=e.get("attachments"),
                   buyer=e.get("buyer"), links=e.get("links"), pdf_close=e.get("pdf_close"),
                   purchase_type=(e.get("detail") or {}).get("purchase_type"),
                   agency_site=(e.get("detail") or {}).get("agency_site"))
    for k, v in list(out.items()):
        if isinstance(v, datetime):
            out[k] = v.isoformat()
    return out


def list_events(status: str = "open", fit: Optional[bool] = None, prebid: Optional[str] = None,
                q: Optional[str] = None, limit: int = 100, offset: int = 0,
                now: Optional[datetime] = None) -> dict:
    """Events for the API. status: open | closed | all; prebid: mandatory | any (in the window)."""
    now = now or utcnow()
    with engine.connect() as conn:
        if prebid:
            _, profile = gpr_fit.gpr_profile(load_profiles())
            pb = prebids(conn, gpr_fit.settings_of(profile or {}), now)
            items = pb["mandatory"] + ([] if prebid == "mandatory" else pb["optional"])
            items.sort(key=lambda e: e["conference_at"])
            if fit is not None:
                items = [e for e in items if bool(e.get("fit")) == fit]
            total = len(items)
            rows = items[offset: offset + limit]
            return {"total": total, "items": [event_out(e) | {"business_days_until": e.get("business_days_until"),
                                                               "when": e.get("when_text")} for e in rows]}
        cond = []
        if status == "open":
            cond.append(gpr_events.c.dropped_at.is_(None))
        elif status == "closed":
            cond.append(gpr_events.c.dropped_at.is_not(None))
        if fit is not None:
            cond.append(gpr_events.c.fit == (1 if fit else 0))
        if q:
            like = f"%{q.lower()}%"
            cond.append(func.lower(gpr_events.c.title).like(like) | func.lower(gpr_events.c.agency_name).like(like))
        where = and_(*cond) if cond else true()
        total = conn.execute(select(func.count()).select_from(gpr_events).where(where)).scalar() or 0
        rows = conn.execute(select(gpr_events).where(where)
                            .order_by(gpr_events.c.fit.desc(), gpr_events.c.closing_at.asc())
                            .limit(limit).offset(offset)).all()
    return {"total": total, "items": [event_out(_ev(r)) for r in rows]}


def get_event(esource_number: str) -> Optional[dict]:
    with engine.connect() as conn:
        r = conn.execute(select(gpr_events).where(gpr_events.c.esource_number == esource_number)).first()
    return event_out(_ev(r), full=True) if r else None


def cli_prebids(now: Optional[datetime] = None) -> dict:
    res = list_events(prebid="any", limit=500, now=now)
    return {"window": "today through the next 3 business days (see gpr.prebid_alert)",
            "items": [{"when": i.get("when"), "conference": (i.get("conference") or {}).get("raw"),
                       "attendance": (i.get("conference") or {}).get("attendance"), "fit": i["fit"],
                       "title": i["title"], "agency": i["agency_name"], "due": i["closing_str"], "url": i["url"]}
                      for i in res["items"]]}
