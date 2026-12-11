"""Deadline emails: long-range reminders go in the daily digest, close ones go at once.

Replays Julio's inbox on Fri Dec 11 2026: five "[pardo-digital] Deadline ..."
emails between 10:08 and 14:12 ET, one per hour. They were not duplicates:
each was a different 72-hour / 7-day crossing, and SAM deadlines sit on
different clock hours, so they trickled in. Default now ("split"): 7d / 72h
reminders are held and listed once in the next daily digest, grouped by
notice; 24h / 4h stay instant; webhooks fire at once for every milestone."""
import copy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import insert, select

from scanner import alerting, deadlines, notify
from scanner.config import load_profiles, settings
from scanner.db import deadline_alerts, engine, feedback, metadata, notice_watch
from test_awards import notice, seed
from test_deadlines import gate_row

ET = ZoneInfo("America/New_York")
PID = "pardo-digital"
Q59, Q43, PR20, MW = "36C24927Q0059", "1305M327Q0043", "20150PR270000020", "MW-2026-0007"


def et(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=ET)


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    for name, value in (("alert_emails", ""), ("deadline_email_instant_within", ""),
                        ("alert_max_attempts", 5), ("alert_retry_minutes", 15.0)):
        monkeypatch.setattr(settings, name, value)
    yield


@pytest.fixture
def channels(monkeypatch):
    sent = {"webhook": [], "email": []}
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(notify, "webhook_wants", lambda cfg, ev: bool(
        settings.webhook_url and ((cfg or {}).get("webhook") or {}).get("enabled")))
    monkeypatch.setattr(notify, "send_webhook", lambda body: sent["webhook"].append(body) or (True, "HTTP 204"))
    monkeypatch.setattr(notify, "send_email", lambda to, subject, rows, intro="": sent["email"].append(
        {"subject": subject, "intro": intro}) or (True, "sent"))
    return sent


def bid(nid, sol, due, title=None):
    seed(notice(nid, solicitation_number=sol, response_deadline=due.astimezone(timezone.utc),
                title=title or f"Notice {sol}"))
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label="bid", author="julio"))


def questions(nid, when):
    gate_row(nid, questions_deadline=datetime(when.year, when.month, when.day, tzinfo=timezone.utc),
             questions_text=f"Questions are due no later than December {when.day}, 2026 at "
                            f"{when:%I}:{when:%M} {when:%p} Eastern")


def dec11_notices():
    bid("n59", Q59, et(18, 11))                    # offers due Fri Dec 18 11:00 AM
    questions("n59", et(14, 10))                   # questions Mon Dec 14 10:00 AM
    bid("n43", Q43, et(14, 12))                    # due Mon Dec 14 12:00 PM, amendment 1 -> AMENDMENT_ACK
    with engine.begin() as conn:
        conn.execute(insert(notice_watch).values(notice_id="n43", status="CHANGED", amendment_number=1))
    bid("n20", PR20, et(18, 13))                   # due Fri Dec 18 1:00 PM
    questions("n20", et(14, 14))                   # questions Mon Dec 14 2:00 PM
    bid("mw", MW, et(14, 14), title="MathWorks MATLAB licenses")   # due Mon Dec 14 2:00 PM


def deadline_emails(sent):
    return [e for e in sent["email"] if "] Deadline" in e["subject"]]


def hook_milestones(sent):
    return [(b["solicitation_number"], a["kind"], a["threshold"]) for b in sent["webhook"]
            for a in b["deadline_alerts"]]


def worker_day(p, start, end):
    """The worker: a scan (sync + alerts) every hour, deadline ticks every 15 min between."""
    t, i = start, 0
    while t <= end:
        if i % 4 == 0:
            deadlines.run(p, now=t)
        else:
            deadlines.run_alerts(p, now=t)
        t += timedelta(minutes=15)
        i += 1


def digest_section(sent):
    digests = [e for e in sent["email"] if "Daily digest" in e["subject"]]
    assert len(digests) <= 1
    if not digests:
        return ""
    dg = digests[0]
    head = "Upcoming deadlines on notices you marked Bid"
    return dg["intro"][dg["intro"].index(head):] if head in dg["intro"] else ""


# ------------------------------------------------------------------ the Dec 11 replay

def test_dec11_long_range_reminders_wait_for_the_digest(channels):
    dec11_notices()
    p = load_profiles()
    deadlines.run(p, now=et(10, 9))                # the day before: the 7d reminders for Mon Dec 14
    notify.run(p, digest=True, now=et(11, 7))      # Fri 7 AM digest lists them
    channels["email"].clear()
    channels["webhook"].clear()

    worker_day(p, et(11, 9), et(11, 15))           # Fri 09:00 -> 15:00 ET, every 15 min

    assert deadline_emails(channels) == []         # was 5 emails (10:08, 11:11, 12:11, 13:12, 14:12)
    expected = {(Q59, "QUESTIONS", "72h"), (Q59, "DUE", "7d"), (Q43, "DUE", "72h"), (Q43, "AMENDMENT_ACK", "72h"),
                (PR20, "DUE", "7d"), (PR20, "QUESTIONS", "72h"), (MW, "DUE", "72h")}
    got = hook_milestones(channels)
    assert sorted(got) == sorted(expected)         # every milestone to the bots, at once, once each
    assert len(channels["webhook"]) == 6           # Q43's DUE + ACK went in one webhook

    notify.run(p, digest=True, now=et(12, 7))      # Sat 7 AM digest: each held reminder once, by notice
    sec = digest_section(channels)
    for sol in (Q59, Q43, PR20, MW):
        assert sec.count(f"({sol})") == 1          # one block per notice
    assert sec.count("[72h reminder]") == 5 and sec.count("[7d reminder]") == 2
    assert "Questions due (QUESTIONS): Mon Dec 14 10:00 AM ET" in sec
    assert "Offers due (DUE): Fri Dec 18 11:00 AM ET" in sec
    assert "[7d reminder]" not in sec.split(f"({Q43})")[1].split("\n\n")[0]   # 7d for Mon covered by 72h

    channels["email"].clear()
    worker_day(p, et(12, 7, 15), et(12, 12))       # more passes: nothing re-sent
    notify.run(p, digest=True, now=et(13, 7))
    assert deadline_emails(channels) == [] and digest_section(channels) == ""


def test_24h_and_4h_still_email_at_once_and_only_once(channels):
    dec11_notices()
    p = load_profiles()
    worker_day(p, et(11, 9), et(11, 15))
    notify.run(p, digest=True, now=et(12, 7))
    channels["email"].clear()
    worker_day(p, et(13, 9), et(13, 11))           # Sun: Q59 questions 24h out at 10:00
    (e,) = deadline_emails(channels)
    assert e["subject"] == "[pardo-digital] Deadline within 24 h: QUESTIONS"
    assert "Questions due (QUESTIONS): Mon Dec 14 10:00 AM ET" in e["intro"]
    worker_day(p, et(13, 11, 15), et(13, 11, 45))
    assert len(deadline_emails(channels)) == 1
    worker_day(p, et(14, 6), et(14, 6, 15))        # Mon 6:00: Q59 questions 4h out
    last = deadline_emails(channels)[-1]          # batched with the Mon 24h ones crossed since Sun 11:00
    assert last["subject"].startswith("[pardo-digital] Deadlines within 4 h: QUESTIONS")
    assert "Questions due (QUESTIONS): Mon Dec 14 10:00 AM ET, in 4 h" in last["intro"]


def test_several_close_deadlines_in_one_tick_share_one_email(channels):
    bid("a", "SOL-A", et(14, 12))
    bid("b", "SOL-B", et(14, 12, 30))
    deadlines.run(load_profiles(), now=et(13, 13))
    (e,) = deadline_emails(channels)
    assert "SOL-A" in e["intro"] and "SOL-B" in e["intro"] and len(channels["webhook"]) == 2


# ------------------------------------------------------------------ never lost, never stale

def test_held_reminder_covered_by_the_24h_email_is_not_in_the_digest(channels):
    bid("a", "SOL-A", et(14, 12))
    p = load_profiles()
    deadlines.run(p, now=et(11, 12, 15))           # 72h held
    deadlines.run(p, now=et(13, 12, 15))           # no digest in between: the 24h email covers it
    assert len(deadline_emails(channels)) == 1
    notify.run(p, digest=True, now=et(13, 13))
    assert digest_section(channels) == ""
    with engine.connect() as conn:
        assert dict(conn.execute(select(deadline_alerts.c.threshold, deadline_alerts.c.email_status)).all()) == \
            {"72h": "covered", "24h": "sent"}


def test_held_reminder_goes_at_once_when_no_tighter_threshold_covers_it(channels):
    p = copy.deepcopy(load_profiles())
    p[PID]["deadlines"]["thresholds"] = ["7d", "72h", "4h"]       # nothing at 24h
    bid("a", "SOL-A", et(14, 12))
    deadlines.run(p, now=et(11, 12, 15))            # 72h held for the digest
    assert deadline_emails(channels) == []
    deadlines.run_alerts(p, now=et(13, 11))         # 25 h left: still waiting
    assert deadline_emails(channels) == []
    deadlines.run_alerts(p, now=et(13, 12, 15))     # inside 24 h and never digested: sent now, once
    (e,) = deadline_emails(channels)
    assert "held reminder, now close" in e["intro"] and "[72h reminder]" in e["intro"]
    for m in (30, 45):
        deadlines.run_alerts(p, now=et(13, 12, m))
    assert len(deadline_emails(channels)) == 1
    notify.run(p, digest=True, now=et(13, 13))
    assert digest_section(channels) == ""


def test_held_reminder_whose_deadline_passed_is_never_emailed(channels):
    bid("a", "SOL-A", et(14, 12))
    p = copy.deepcopy(load_profiles())
    p[PID]["deadlines"]["thresholds"] = ["7d", "72h"]
    deadlines.run(p, now=et(11, 12, 15))
    deadlines.run_alerts(p, now=et(14, 13))         # passed
    notify.run(p, digest=True, now=et(15, 7))
    assert deadline_emails(channels) == [] and digest_section(channels) == ""
    with engine.connect() as conn:
        assert conn.execute(select(deadline_alerts.c.email_status)).scalar() == "expired"


def test_held_reminder_for_a_date_that_changed_is_not_listed(channels):
    bid("a", "SOL-A", et(14, 12))
    p = load_profiles()
    deadlines.run(p, now=et(11, 12, 15))            # 72h held for Mon Dec 14
    seed(notice("a", solicitation_number="SOL-A", response_deadline=et(17, 12).astimezone(timezone.utc),
                title="Notice SOL-A"))
    deadlines.run(p, now=et(11, 13))                # amendment: due Thu Dec 17 (7d crossing -> held)
    notify.run(p, digest=True, now=et(12, 7))
    sec = digest_section(channels)
    assert "Thu Dec 17" in sec and "Dec 14" not in sec


# ------------------------------------------------------------------ first deploy

def test_first_deploy_does_not_resend_or_flood_the_digest(channels):
    """Rows written by the old code (all instant, already 'sent') stay done."""
    dec11_notices()
    p = load_profiles()
    deadlines.sync(p, now=et(11, 8))
    with engine.connect() as conn:
        active = conn.execute(select(deadlines.notice_deadlines).where(
            deadlines.notice_deadlines.c.active.is_(True))).all()
    with engine.begin() as conn:                    # what production already sent today (old schema values)
        for d in active:
            left = d.at.replace(tzinfo=d.at.tzinfo or timezone.utc) - et(11, 8)
            th = "72h" if left <= timedelta(hours=72) else "7d" if left <= timedelta(days=7) else None
            if th:
                conn.execute(insert(deadline_alerts).values(
                    deadline_id=d.id, notice_id=d.notice_id, profile_id=PID, kind=d.kind, threshold=th,
                    deadline_at=d.at, email_status="sent", webhook_status="off", created_at=et(10, 9)))
    worker_day(p, et(11, 8), et(11, 9))
    with engine.connect() as conn:
        held_before = conn.execute(select(deadline_alerts).where(deadline_alerts.c.email_status == "digest")).all()
    assert held_before == []                        # nothing already sent became "held"
    notify.run(p, digest=True, now=et(11, 9, 30))
    assert digest_section(channels) == "" and deadline_emails(channels) == []


# ------------------------------------------------------------------ overrides

def test_explicit_instant_override_restores_the_old_behaviour(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "deadline:instant")
    bid("a", "SOL-A", et(14, 12))
    deadlines.run(load_profiles(), now=et(11, 12, 15))
    (e,) = deadline_emails(channels)
    assert "within 3 days" in e["subject"]


def test_instant_window_env_and_profile(channels, monkeypatch):
    assert alerting.instant_window({}) == timedelta(hours=24)
    assert alerting.instant_window({"email": {"deadline_instant_within": "72h"}}) == timedelta(hours=72)
    monkeypatch.setattr(settings, "deadline_email_instant_within", "4h")
    assert alerting.instant_window({"email": {"deadline_instant_within": "72h"}}) == timedelta(hours=4)
    bid("a", "SOL-A", et(14, 12))
    deadlines.run(load_profiles(), now=et(13, 13))  # 24h milestone, window 4h: held
    assert deadline_emails(channels) == [] and len(channels["webhook"]) == 1
    deadlines.run(load_profiles(), now=et(14, 9))   # 4h: instant
    assert len(deadline_emails(channels)) == 1


def test_split_is_only_for_deadlines_and_is_validated():
    assert alerting.email_mode({"email": {"alerts": "split"}}, "match") == "instant"
    assert alerting.email_mode({"email": {"alerts": {"deadline": "instant"}}}, "deadline") == "instant"
    assert alerting.check_alerts_block({"deadline": "split"}) == []
    assert alerting.check_alerts_block({"site_visit": "split"})
    assert alerting.check_instant_within("24h") == [] and alerting.check_instant_within("a day")


def test_dec11_with_the_old_instant_mode_reproduces_the_hourly_trickle(channels, monkeypatch):
    """The root cause, pinned: every 7d / 72h crossing emailed at once = one email per clock hour."""
    monkeypatch.setattr(settings, "alert_emails", "deadline:instant")
    dec11_notices()
    p = load_profiles()
    deadlines.run(p, now=et(10, 9))
    channels["email"].clear()
    worker_day(p, et(11, 9), et(11, 15))
    subjects = [e["subject"] for e in deadline_emails(channels)]
    assert subjects == ["[pardo-digital] Deadline within 3 days: QUESTIONS",            # 10:00 (inbox 10:08)
                        "[pardo-digital] Deadline within 7 days: DUE",                  # 11:00 (11:11)
                        "[pardo-digital] Deadlines within 3 days: DUE, AMENDMENT_ACK",  # 12:00 (12:11)
                        "[pardo-digital] Deadline within 7 days: DUE",                  # 13:00 (13:12)
                        "[pardo-digital] Deadlines within 3 days: QUESTIONS, DUE"]      # 14:00 (14:12)
