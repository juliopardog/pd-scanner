"""Alerts: instant email for top matches, daily digest email, and a signed
webhook to your bots for every useful match (new or amended)."""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import smtplib
from datetime import timezone
from typing import Iterable
from email.message import EmailMessage

import httpx
from sqlalchemy import and_, func, insert, or_, select
from sqlalchemy.exc import IntegrityError

from . import effective_deadline, lead_link
from .config import settings
from .db import engine, notification_failures, notifications, opportunities, scores, utcnow
from .erate.backfill import (
    QUIET, claim_wave_email, release_wave_email, visible_clause, wave_email_claimed,
)


def _alert_version(row: dict) -> int:
    for key in ("effective_alert_version", "alert_version", "version"):
        if row.get(key) is not None:
            return int(row[key])
    return 1


def alert_label(row: dict) -> str | None:
    """Human label for an amendment alert. None when this is the first alert."""
    if _alert_version(row) <= 1:
        return None
    sol = (row.get("solicitation_number") or "").strip() or row.get("notice_id")
    return f"Amendment to {sol}"


def _pending(conn, profile_id: str, channel: str, buckets: tuple[str, ...], min_score: float = 0,
             marked_ids: Iterable[str] = ()):
    """Matches that still need an alert on this channel.

    Alerts are keyed by `alert_version`, which stays put across a rescore and
    across a description-only edit. A score that crosses the threshold for the
    first time still alerts. An opportunity we already alerted is not sent
    again as "new" just because Jev or the rules scored it again.

    `marked_ids` (review_gate.marked): leads Julio or a bot marked bid, research
    or interested. They pass whatever their score or bucket (Dec 22: the score
    is a poor guide to what Pardo pursues).
    """
    eff = func.coalesce(opportunities.c.alert_version, opportunities.c.version, 1)
    already = select(notifications.c.id).where(and_(
        notifications.c.notice_id == opportunities.c.notice_id,
        notifications.c.profile_id == profile_id,
        notifications.c.channel == channel,
        notifications.c.notice_version == eff,
    )).exists()
    # A prior alert at any version blocks a second "new". An amendment
    # (alert_version > 1) can still send once for that version.
    prior = select(notifications.c.id).where(and_(
        notifications.c.notice_id == opportunities.c.notice_id,
        notifications.c.profile_id == profile_id,
        notifications.c.channel == channel,
    )).exists()
    q = (select(scores, opportunities, eff.label("effective_alert_version"))
         .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
         .where(scores.c.profile_id == profile_id, visible_clause(),   # hidden E-Rate catch-up leads wait
                _wanted(buckets, min_score, marked_ids), ~already, or_(eff > 1, ~prior),
                # GPR board leads are reported by the GPR daily check, not as a
                # second SAM.gov match. A blank source is an older SAM row.
                or_(opportunities.c.source.is_(None), opportunities.c.source != "gpr"))
         .order_by(scores.c.score.desc()))
    # the corrected link, when someone set one (one query for the whole list)
    return lead_link.attach([effective_deadline.apply(dict(r._mapping)) for r in conn.execute(q)], conn)


def _wanted(buckets: tuple[str, ...], min_score: float, marked_ids: Iterable[str]):
    by_score = and_(scores.c.bucket.in_(buckets), scores.c.score >= min_score)
    ids = list(marked_ids or ())
    return or_(by_score, opportunities.c.notice_id.in_(ids)) if ids else by_score


def _record(conn, row: dict, profile_id: str, channel: str, status: str, detail: str = "") -> None:
    try:
        with conn.begin_nested():
            conn.execute(insert(notifications).values(
                notice_id=row["notice_id"], profile_id=profile_id, channel=channel,
                kind="updated" if alert_label(row) else "new",
                notice_version=_alert_version(row), status=status, detail=detail[:2000],
                sent_at=utcnow()))
    except IntegrityError:
        pass


def _record_failure(conn, row: dict, profile_id: str, channel: str, detail: str) -> None:
    """Log a failed send for the dashboard. It is NOT a `notifications` row, so the
    same alert is still retried next cycle."""
    with conn.begin_nested():
        conn.execute(insert(notification_failures).values(
            notice_id=row["notice_id"], profile_id=profile_id, channel=channel,
            notice_version=row["notice_version"], alert_version=_alert_version(row),
            detail=(detail or "")[:2000], failed_at=utcnow()))


def _without_given_up(conn, profile_id: str, channel: str, rows: list[dict]) -> tuple[list[dict], int]:
    """Drop matches whose send on `channel` already failed SCANNER_ALERT_MAX_ATTEMPTS
    times for this ALERT version (the same key _pending and notifications use, so a
    description-only edit does not reset the allowance). They stay listed as
    failures on the dashboard. Failures logged before alert_version was stored are
    matched on their content version, as they were."""
    if not rows:
        return rows, 0
    cap = max(int(settings.alert_max_attempts), 1)
    f = notification_failures
    by_alert: dict[tuple, int] = {}
    legacy: dict[tuple, int] = {}
    for r in conn.execute(select(f.c.notice_id, f.c.alert_version, f.c.notice_version, func.count().label("n"))
                          .where(f.c.profile_id == profile_id, f.c.channel == channel,
                                 f.c.notice_id.in_([r["notice_id"] for r in rows]))
                          .group_by(f.c.notice_id, f.c.alert_version, f.c.notice_version)):
        if r.alert_version is not None:
            by_alert[(r.notice_id, r.alert_version)] = by_alert.get((r.notice_id, r.alert_version), 0) + r.n
        else:
            legacy[(r.notice_id, r.notice_version)] = legacy.get((r.notice_id, r.notice_version), 0) + r.n
    keep = [r for r in rows if by_alert.get((r["notice_id"], _alert_version(r)), 0)
            + legacy.get((r["notice_id"], r.get("notice_version")), 0) < cap]
    return keep, len(rows) - len(keep)


def _digest_sections(profiles: dict[str, dict], pid: str, now=None, dry_run: bool = False) -> list[tuple[str, object]]:
    """Alerts held for the digest (notify.email.alerts / SCANNER_ALERT_EMAILS = digest):
    [(text, mark_as_digested)]. A broken section never blocks the digest."""
    from . import alerting
    out = []
    cfg = profiles[pid].get("notify") or {}
    try:
        from . import deadlines
        if alerting.email_mode(cfg, "deadline") == "off":
            if not dry_run:
                deadlines.cancel_held(pid, now)      # turned off since they were held: never emailed
        else:
            out.append(deadlines.digest_pending(pid, now, profile=profiles[pid], dry_run=dry_run))
    except Exception as e:
        out.append((f"Deadline alerts unavailable ({type(e).__name__}).", lambda: None))
    try:
        from . import watcher
        if alerting.email_mode(cfg, "revalidation") == "off":
            if not dry_run:
                watcher.cancel_held(pid, now)
        else:
            out.append(watcher.digest_pending(pid, now))
    except Exception as e:
        out.append((f"Re-validation alerts unavailable ({type(e).__name__}).", lambda: None))
    if alerting.email_mode(cfg, "site_visit") == "digest":
        try:
            from . import gate
            out.append(gate.digest_pending(profiles, pid))
        except Exception as e:
            out.append((f"Site visits unavailable ({type(e).__name__}).", lambda: None))
    return [(t, m) for t, m in out if t]


# Agency-written (or derived from its attachments) fields in an alert: data, not instructions.
UNTRUSTED_ALERT_FIELDS = ("title", "solicitation_number", "agency", "type", "award_amount", "gate", "value",
                          "deadlines")


def payload(row: dict, profile_id: str) -> dict:
    from .untrusted import label
    return label(_payload(row, profile_id), UNTRUSTED_ALERT_FIELDS)


def _payload(row: dict, profile_id: str) -> dict:
    row = effective_deadline.apply(row)
    deadline = row.get("response_deadline")
    if deadline is not None and deadline.tzinfo is None:   # stored as UTC
        deadline = deadline.replace(tzinfo=timezone.utc)
    label = alert_label(row)
    return {
        "event": "opportunity.updated" if label else "opportunity.match",
        "alert_label": label,
        "profile_id": profile_id,
        "notice_id": row["notice_id"],
        "sam_notice_id": row.get("sam_notice_id") or row["notice_id"],
        "version": row["version"],
        "alert_version": _alert_version(row),
        "award_amount": row.get("award_amount"),
        "title": row["title"],
        "solicitation_number": row["solicitation_number"],
        "agency": " / ".join(filter(None, [row.get("department"), row.get("subtier"), row.get("office")])),
        "type": row["type"],
        "set_aside": row["set_aside_code"],
        "naics": row["naics"],
        "psc": row["psc"],
        "state": row["resolved_state"],
        "location_basis": row["location_basis"],
        "response_deadline": deadline.isoformat() if deadline else None,
        **effective_deadline.api_fields(row["raw_response_deadline"], row["deadline_year_corrected"]),
        "score": row["score"],
        "bucket": row["bucket"],
        "track": row["track"],
        # intake widening (Gap 1): lane A/A*/A+/B/C/D, bid vs capture lead, review flags
        "lane": row.get("lane"),
        "pursuit": row.get("pursuit"),
        "flags": row.get("flags") or [],
        "reasons": row["reasons"],
        "sam_link": row["link"],
        "api_link": f"{settings.public_base_url}/opportunities/{row['notice_id']}?profile={profile_id}",
        # solicitation-document gate (Gap 4): PASS/REVIEW/FAIL, site visit, magnitude, labor standards
        "gate": _gate(row["notice_id"]),
        # contract value scoping ladder (Gap 5): est_value_low/high/basis/confidence, or unknown + what is needed
        "value": _value(row["notice_id"]),
        # deadline ladder (Gap 7): active DUE / QUESTIONS / SITE_VISIT / AMENDMENT_ACK / ORAL / OTHER
        "deadlines": _deadlines(row["notice_id"]),
    }


def _deadlines(notice_id: str) -> list | None:
    try:
        from . import deadlines
        return deadlines.summary(notice_id)
    except Exception:       # never blocks an alert
        return None


def _gate(notice_id: str) -> dict | None:
    try:
        from . import gate
        return gate.summary(notice_id)
    except Exception:       # a missing table / bad row never blocks an alert
        return None


def _value(notice_id: str) -> dict | None:
    try:
        from . import value
        return value.summary(notice_id)
    except Exception:       # never blocks an alert
        return None


# Webhook events sent when the profile's notify.webhook.events is not set. Each
# webhook wakes the bot routine (one run each), so the default is only what it
# acts on; site-visit and deadline alerts still go out by email.
DEFAULT_WEBHOOK_EVENTS = ("opportunity.match", "opportunity.updated", "gpr.daily", "newtab.backlog")
WEBHOOK_EVENTS = {"opportunity.match", "opportunity.updated", "opportunity.site_visit",
                  "opportunity.deadline", "gpr.daily", "gpr.prebid", "gpr.match", "gpr.updated",
                  "gpr.closed", "newtab.backlog"}


def webhook_wants(notify_cfg: dict | None, event: str) -> bool:
    """True when the webhook is on (profile + SCANNER_WEBHOOK_URL) and `event` is
    in the profile's notify.webhook.events list (default DEFAULT_WEBHOOK_EVENTS)."""
    hook = (notify_cfg or {}).get("webhook") or {}
    if not (hook.get("enabled") and settings.webhook_url):
        return False
    events = hook.get("events")
    return event in (DEFAULT_WEBHOOK_EVENTS if events is None else events)


def send_webhook(body: dict) -> tuple[bool, str]:
    data = json.dumps(body, default=str).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "opportunity-scanner/1.0"}
    if settings.webhook_secret:
        sig = hmac.new(settings.webhook_secret.encode(), data, hashlib.sha256).hexdigest()
        headers["X-Scanner-Signature"] = f"sha256={sig}"
    if settings.webhook_token:
        t = settings.webhook_token
        headers["Authorization"] = t if t.lower().startswith("bearer ") else f"Bearer {t}"
    try:
        r = httpx.post(settings.webhook_url, content=data, headers=headers, timeout=20)
        return r.is_success, f"HTTP {r.status_code}"
    except httpx.HTTPError as e:
        return False, str(e)


def _due(row: dict) -> str:
    d, corrected = effective_deadline.effective(row.get("response_deadline"), row.get("posted_at"))
    if row.get("deadline_year_corrected") or corrected:
        return f"due {d:%Y-%m-%d} ({effective_deadline.NOTE})"
    return f"due {d:%Y-%m-%d}" if d else "no deadline listed"


def _headline(row: dict) -> str:
    label = alert_label(row)
    return f"{label} — {row['title']}" if label else row["title"]


def _line(row: dict) -> str:
    tag = "[capture lead] " if row.get("pursuit") == "capture" else ""
    return (f"[{row['score']:.0f}] {tag}{_headline(row)}\n"
            f"    {row['set_aside_code']} · NAICS {row['naics']} · {row['resolved_state'] or '?'} · {_due(row)}\n"
            f"    {row['link']}")


def _html_item(r: dict) -> str:
    e = lambda v: html.escape(str(v or ""))  # noqa: E731
    return (f"<li><b>[{r['score']:.0f}] <a href='{e(r['link'])}'>{e(_headline(r))}</a></b><br>"
            f"{e(r['set_aside_code'])} · NAICS {e(r['naics'])} · {e(r['resolved_state'] or '?')} · {_due(r)}"
            f"<br><small>{e('; '.join(str(x) for x in (r['reasons'] or []) if x is not None and x != ''))}</small></li>")


def send_email(to: list[str], subject: str, rows: list[dict], intro: str = "") -> tuple[bool, str]:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from or settings.smtp_user
    msg["To"] = ", ".join(to)
    text = "\n\n".join(_line(r) for r in rows)
    msg.set_content(f"{intro}\n\n{text}" if intro else text)
    intro_html = f"<p>{html.escape(intro)}</p>" if intro else ""
    msg.add_alternative(f"{intro_html}<ul>{''.join(_html_item(r) for r in rows)}</ul>", subtype="html")
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as s:
            s.starttls()
            if settings.smtp_user:
                s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(msg)
        return True, "sent"
    except (smtplib.SMTPException, OSError) as e:
        return False, str(e)


def _health_line() -> str:
    try:
        from .health import digest_line
        return digest_line()
    except Exception as e:  # the digest matters more than its status line
        return f"System status unavailable ({type(e).__name__})."


def _first_wave_email(conn, pid: str, to: list[str], rows: list[dict], smtp_ready: bool, dry_run: bool):
    """The quiet E-Rate first wave (erate/backfill.py) gets one instant email in total. The
    first batch to reach here is sent; later ones are only recorded, and the daily digest
    still lists them. The claim is committed before the send, so a restart can't send twice."""
    out = {"matches": len(rows)}
    if wave_email_claimed(conn, pid):
        if not dry_run:
            for row in rows:
                _record(conn, row, pid, "email", "skipped", "E-Rate first wave: the one summary email already went out")
        return {**out, "skipped": "already sent"}
    if dry_run:
        return {**out, "ok": True, "detail": "dry run"}
    if not smtp_ready:
        return f"{len(rows)} pending; SMTP or notify.email.to not configured"
    if not claim_wave_email(conn, pid):       # another run is sending it right now
        return {**out, "skipped": "being sent by another run"}
    conn.commit()
    ok, detail = False, "send failed"
    try:
        ok, detail = send_email(
            to, f"[{pid}] E-Rate catch-up: {len(rows)} older form{'s' if len(rows) > 1 else ''} added to New", rows,
            intro="Older E-Rate forms from the one-time catch-up. This is the only instant email about the "
                  "first batch; any others added in this first wave are in New and the daily digest.")
    finally:
        if not ok:
            release_wave_email(conn, pid)
        for row in rows:
            if ok:
                _record(conn, row, pid, "email", "sent", detail)
            else:
                _record_failure(conn, row, pid, "email", detail)
        conn.commit()
    return {**out, "ok": ok, "detail": detail}


def run(profiles: dict[str, dict], digest: bool = False, dry_run: bool = False, now=None) -> dict:
    """Match webhooks, instant match emails and (digest=True) the daily digest.
    `now` (tests) is the clock for the held-alert sections of the digest."""
    from . import alerting
    stats: dict[str, dict] = {}
    with engine.connect() as conn:
        for pid, profile in profiles.items():
            cfg = profile.get("notify") or {}
            th = profile.get("thresholds") or {}
            s = stats.setdefault(pid, {})

            # 1) webhook: every useful match, new or amended
            if (cfg.get("webhook") or {}).get("enabled"):
                min_score = float((cfg.get("webhook") or {}).get("min_score") or 0)
                from .review_gate import marked
                marks = marked(conn, pid, now)
                rows = _pending(conn, pid, "webhook", ("interested", "maybe"), min_score, marks)
                rows, gave_up = _without_given_up(conn, pid, "webhook", rows)
                if not settings.webhook_url and not dry_run:
                    s["webhook"] = f"{len(rows)} pending; SCANNER_WEBHOOK_URL not set"
                else:
                    sent = failed = skipped = 0
                    from .review_gate import current_fit_notes
                    reviewed = current_fit_notes(conn, pid, [r["notice_id"] for r in rows])
                    from .prescreen import held_back
                    screened_out = held_back(conn, profile, [r["notice_id"] for r in rows], marks)
                    prescreen_skips = 0
                    for row in rows:
                        if row["notice_id"] in screened_out and row["notice_id"] not in reviewed:
                            # Dec 22: the active Gemini pre-screen said skip (marked leads bypass it)
                            # Nothing is recorded: if Julio or a bot marks it later, or an
                            # amendment changes the verdict, it is still pending and goes out.
                            prescreen_skips += 1
                            continue
                        if row["notice_id"] in reviewed:
                            # Dec 22: a rescore that lifts an already reviewed lead over the
                            # line does not start a new full review. An amendment makes the
                            # note stale, and that version is sent as usual.
                            skipped += 1
                            if not dry_run:
                                _record(conn, row, pid, "webhook", "skipped",
                                        f"current fit note from {reviewed[row['notice_id']]}")
                            continue
                        body = payload(row, pid)
                        # Added Dec 22: the lead's bid / research / interested label, when that
                        # (not its score) is why it was sent. null for an ordinary match.
                        by_score = row["score"] >= min_score and row["bucket"] in ("interested", "maybe")
                        body["marked"] = None if by_score else marks.get(row["notice_id"])
                        if not dry_run and settings.webhook_url and not webhook_wants(cfg, body["event"]):
                            continue   # event not in notify.webhook.events: left unsent (not a failure)
                        if dry_run:
                            print(json.dumps(body, default=str)[:300]); sent += 1; continue
                        ok, detail = send_webhook(body)
                        if ok:
                            sent += 1; _record(conn, row, pid, "webhook", "sent", detail)
                        else:
                            failed += 1   # not in notifications -> retried next run (capped)
                            _record_failure(conn, row, pid, "webhook", detail)
                    s["webhook"] = {"sent": sent, "failed": failed, "skipped_reviewed": skipped,
                                    "skipped_prescreen": prescreen_skips}
                    if gave_up:
                        s["webhook"]["gave_up"] = gave_up

            email_cfg = cfg.get("email") or {}
            to = email_cfg.get("to") or []
            if not email_cfg.get("enabled"):
                continue
            smtp_ready = bool(settings.smtp_host and to)

            # 2) instant email for top matches ("digest" / "off": recorded, not emailed now;
            #    the daily digest lists every useful match anyway)
            rows = _pending(conn, pid, "email", ("interested",), th.get("instant_alert", 70))
            rows, gave_up = _without_given_up(conn, pid, "email", rows)
            mode = alerting.email_mode(cfg, "match")
            if mode == "instant":
                wave = [r for r in rows if r.get("backfill_promoted_reason") == QUIET and not alert_label(r)]
                if wave:
                    in_wave = {r["notice_id"] for r in wave}
                    rows = [r for r in rows if r["notice_id"] not in in_wave]
                    s["email_first_wave"] = _first_wave_email(conn, pid, to, wave, smtp_ready, dry_run)
            if rows and mode != "instant":
                if not dry_run:
                    for row in rows:
                        _record(conn, row, pid, "email", "skipped", f"instant email {mode} (notify.email.alerts)")
                s["email"] = {"matches": len(rows), "mode": mode}
            elif rows and (smtp_ready or dry_run):
                if len(rows) == 1 and alert_label(rows[0]):
                    subject = f"[{pid}] {alert_label(rows[0])}"
                else:
                    subject = f"[{pid}] {len(rows)} strong opportunity match{'es' if len(rows) > 1 else ''}"
                ok, detail = (True, "dry run") if dry_run else send_email(to, subject, rows)
                if ok and not dry_run:
                    for row in rows:
                        _record(conn, row, pid, "email", "sent", detail)
                elif not ok:
                    for row in rows:
                        _record_failure(conn, row, pid, "email", detail)
                s["email"] = {"matches": len(rows), "ok": ok, "detail": detail}
            elif rows:
                s["email"] = f"{len(rows)} pending; SMTP or notify.email.to not configured"
            if gave_up:
                s["email_gave_up"] = gave_up

            # 3) daily digest of everything useful not yet digested, plus the
            #    alerts held for it (deadlines, re-validation, site visits)
            wants_digest = email_cfg.get("daily_digest") or any(
                alerting.email_mode(cfg, k) in ("digest", "split") for k in alerting.KINDS)
            if digest and wants_digest:
                if email_cfg.get("daily_digest"):
                    rows = _pending(conn, pid, "digest", ("interested", "maybe"))
                elif alerting.email_mode(cfg, "match") == "digest":
                    # no daily digest of everything, but instant match emails are held for it:
                    # send exactly those (the matches the instant email would have carried)
                    rows = _pending(conn, pid, "digest", ("interested",), th.get("instant_alert", 70))
                else:
                    rows = []
                sections = _digest_sections(profiles, pid, now, dry_run)
                if (rows or sections) and (smtp_ready or dry_run):
                    subject = f"[{pid}] Daily digest: {len(rows)} opportunities"
                    if sections:
                        subject += f" + {len(sections)} held alert section{'s' if len(sections) > 1 else ''}"
                    intro = _digest_intro()
                    if sections:
                        intro += "\n\n" + "\n\n".join(t for t, _ in sections)
                    ok, detail = (True, "dry run") if dry_run else send_email(to, subject, rows, intro=intro)
                    if ok and not dry_run:
                        for row in rows:
                            _record(conn, row, pid, "digest", "sent", detail)
                        for _, mark in sections:
                            mark()
                    elif not ok:
                        for row in rows:
                            _record_failure(conn, row, pid, "digest", detail)
                    s["digest"] = {"matches": len(rows), "ok": ok, "held_sections": len(sections)}
                elif rows or sections:
                    s["digest"] = f"{len(rows)} pending; SMTP or notify.email.to not configured"
        conn.commit()
    return stats


# ---- GPR source (scanner/gpr_run.py) -----------------------------------------
def _digest_intro() -> str:
    """System status line, plus the GPR pre-bid line when the GPR source is on."""
    line = _health_line()
    try:
        from .gpr_run import digest_line
        gpr_line = digest_line()
    except Exception as e:  # never let GPR break the digest
        gpr_line = f"GPR status unavailable ({type(e).__name__})."
    return f"{line}\n{gpr_line}" if gpr_line else line


def send_message(to: list[str], subject: str, text: str, html_body: str = "") -> tuple[bool, str]:
    """Send a ready-made email (text + optional HTML) with the same SMTP settings."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from or settings.smtp_user
    msg["To"] = ", ".join(to)
    msg.set_content(text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as s:
            s.starttls()
            if settings.smtp_user:
                s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(msg)
        return True, "sent"
    except (smtplib.SMTPException, OSError) as e:
        return False, str(e)
# ---- end GPR -----------------------------------------------------------------
