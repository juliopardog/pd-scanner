"""Recurring alerts go out once (regression for the hourly deadline-email repeat).

The "[pardo-digital] Deadline(s) within ..." email went out on every worker
pass for the same notices. Each Bid deadline milestone must be emailed at most
once: email and webhook are tracked apart (a failing webhook never re-sends the
email), deadline-row churn with the same time is the same milestone, and the
state lives in the database. Nothing is sent: email and webhook are captured."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import inspect, insert, select, text, update

from scanner import alerting, deadlines, notify
from scanner.config import load_profiles, settings
from scanner.db import (
    deadline_alerts, engine, ensure_schema, feedback, metadata, notice_deadlines, notification_failures,
    notifications, opportunities, scores,
)
from test_awards import notice, seed

PID = "pardo-digital"
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)          # Wed Dec 2 2026, 10:00 ET
HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    monkeypatch.setattr(settings, "alert_emails", "")
    monkeypatch.setattr(settings, "alert_max_attempts", 5)
    monkeypatch.setattr(settings, "alert_retry_minutes", 15.0)
    yield


@pytest.fixture
def channels(monkeypatch):
    """Capture sends. `fail` makes a channel fail until switched back."""
    sent = {"webhook": [], "email": [], "fail": set()}
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    # the bots get every event type in these tests (opportunity.deadline included)
    monkeypatch.setattr(notify, "webhook_wants", lambda cfg, ev: bool(
        settings.webhook_url and ((cfg or {}).get("webhook") or {}).get("enabled")))

    def hook(body):
        if "webhook" in sent["fail"]:
            return False, "HTTP 401 bad signature"
        sent["webhook"].append(body)
        return True, "HTTP 204"

    def email(to, subject, rows, intro=""):
        if "email" in sent["fail"]:
            return False, "SMTP down"
        sent["email"].append({"to": to, "subject": subject, "intro": intro, "rows": rows})
        return True, "sent"
    monkeypatch.setattr(notify, "send_webhook", hook)
    monkeypatch.setattr(notify, "send_email", email)
    return sent


def add(nid="d1", label="bid", due=NOW + timedelta(hours=20), **kw):
    seed(notice(nid, response_deadline=due, **kw))
    if label:
        with engine.begin() as conn:
            conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author="julio"))


def deadline_emails(sent):
    return [e for e in sent["email"] if "Deadline" in e["subject"]]


def alert_rows():
    with engine.connect() as conn:
        return conn.execute(select(deadline_alerts).order_by(deadline_alerts.c.id)).all()


# ------------------------------------------------------------------ the production bug

def test_hourly_passes_send_the_deadline_email_once(channels):
    add()
    p = load_profiles()
    for i in range(6):                                  # 10:00, 11:00, ... 15:00 ET: all inside the 24 h window
        deadlines.run(p, now=NOW + i * HOUR)
    assert len(deadline_emails(channels)) == 1
    assert len(channels["webhook"]) == 1
    assert "Deadlines on notices you marked Bid" in channels["email"][0]["intro"]


def test_failing_webhook_never_re_sends_the_email(channels):
    """The bots rejected signatures: webhook_status 'failed' used to re-send the email every pass."""
    add()
    p = load_profiles()
    channels["fail"].add("webhook")
    stats = [deadlines.run(p, now=NOW + i * HOUR)["alerts"] for i in range(8)]
    assert len(deadline_emails(channels)) == 1          # the email went out once
    assert stats[0]["failed"] == 1 and stats[0]["emails"] == 1
    assert all(s["emails"] == 0 for s in stats[1:])
    (r,) = alert_rows()
    assert r.email_status == "sent" and r.email_attempts == 1
    # webhook retried alone, capped (5 tries in all), then left as failed for the dashboard
    assert r.webhook_status == "failed" and r.webhook_attempts == 5
    assert deadlines.due_alerts(p, NOW + 9 * HOUR) == []


def test_webhook_retry_backs_off_and_then_succeeds_without_a_second_email(channels):
    add()
    p = load_profiles()
    channels["fail"].add("webhook")
    deadlines.run(p, now=NOW)
    # 5 min later (the worker ticks every 15 min; backoff is 15 min): nothing
    assert deadlines.run(p, now=NOW + timedelta(minutes=5))["alerts"]["due"] == 0
    channels["fail"].clear()
    st = deadlines.run(p, now=NOW + timedelta(minutes=15))["alerts"]
    assert st["due"] == 1 and st["webhooks"] == 1 and st["emails"] == 0
    assert len(channels["webhook"]) == 1 and len(deadline_emails(channels)) == 1
    (r,) = alert_rows()
    assert (r.email_status, r.webhook_status, r.webhook_attempts) == ("sent", "sent", 2)
    assert deadlines.run(p, now=NOW + 2 * HOUR)["alerts"]["due"] == 0


def test_failed_email_retries_only_the_email(channels):
    add()
    p = load_profiles()
    channels["fail"].add("email")
    assert deadlines.run(p, now=NOW)["alerts"]["failed"] == 1
    assert len(channels["webhook"]) == 1 and channels["email"] == []
    channels["fail"].clear()
    st = deadlines.run(p, now=NOW + timedelta(minutes=15))["alerts"]
    assert st["emails"] == 1 and st["webhooks"] == 0
    assert len(deadline_emails(channels)) == 1 and len(channels["webhook"]) == 1   # bots not woken twice
    (r,) = alert_rows()
    assert (r.email_status, r.email_attempts, r.webhook_status, r.webhook_attempts) == ("sent", 2, "sent", 1)
    for i in range(1, 5):
        deadlines.run(p, now=NOW + i * HOUR)
    assert len(deadline_emails(channels)) == 1


def test_email_failing_forever_gives_up_after_the_cap(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_max_attempts", 3)
    add()
    p = load_profiles()
    channels["fail"].add("email")
    for i in range(12):
        deadlines.run(p, now=NOW + i * HOUR)
    (r,) = alert_rows()
    assert r.email_status == "failed" and r.email_attempts == 3
    assert len(channels["webhook"]) == 1


def test_backoff_doubles():
    assert alerting.backoff(1) == timedelta(minutes=15)
    assert alerting.backoff(2) == timedelta(minutes=30)
    assert alerting.backoff(3) == timedelta(minutes=60)
    last = NOW
    assert not alerting.retry_due("failed", 2, last, NOW + timedelta(minutes=29))
    assert alerting.retry_due("failed", 2, last, NOW + timedelta(minutes=30))
    assert not alerting.retry_due("sent", 1, last, NOW + HOUR)
    assert alerting.retry_due("failed", None, None, NOW)          # rows from before attempts were counted


# ------------------------------------------------------------------ churn of deadline rows

def _churn(nid="d1", kind="DUE"):
    """Supersede the active row with a copy at the SAME time (what a re-sync / source flip does)."""
    with engine.begin() as conn:
        cur = conn.execute(select(notice_deadlines).where(notice_deadlines.c.notice_id == nid,
                                                          notice_deadlines.c.kind == kind,
                                                          notice_deadlines.c.active.is_(True))).first()
        conn.execute(update(notice_deadlines).where(notice_deadlines.c.id == cur.id)
                     .values(active=False, status="superseded"))
        conn.execute(insert(notice_deadlines).values(
            notice_id=nid, kind=kind, slot="", version=cur.version + 1, at=cur.at, confidence=cur.confidence,
            source="watch" if cur.source == "sam" else "sam", label=cur.label, active=True, status="active"))
        return cur.id


def test_deadline_row_churn_with_the_same_time_does_not_re_send(channels):
    add()
    p = load_profiles()
    deadlines.run(p, now=NOW)
    for i in range(1, 5):
        old = _churn()
        deadlines.run_alerts(p, now=NOW + i * HOUR)          # alerts only: a sync would not undo the churn
        assert deadlines.get("d1")["active"][0]["id"] != old
    assert len(deadline_emails(channels)) == 1 and len(channels["webhook"]) == 1


def test_manual_due_at_the_same_time_is_not_a_new_alert(channels):
    add()
    p = load_profiles()
    deadlines.run(p, now=NOW)
    deadlines.set_manual("d1", "DUE", NOW + timedelta(hours=20))     # new row (source manual), same instant
    for i in range(1, 4):
        deadlines.run(p, now=NOW + i * HOUR)
    assert len(deadline_emails(channels)) == 1


def test_sync_is_stable_across_passes():
    add(description="Oral presentations will be held on December 3, 2026 at 1:00 PM. "
                    "Offerors must acknowledge receipt of all amendments by December 2, 2026.")
    p = load_profiles()
    deadlines.sync(p, now=NOW)
    with engine.connect() as conn:
        before = conn.execute(select(notice_deadlines.c.id)).scalars().all()
    for i in range(1, 6):
        s = deadlines.sync(p, now=NOW + i * HOUR)
        assert (s["added"], s["superseded"], s["removed"]) == (0, 0, 0)
    with engine.connect() as conn:
        assert conn.execute(select(notice_deadlines.c.id)).scalars().all() == before


def test_rows_from_before_the_fix_still_count_after_a_restart(channels):
    """Old deadline_alerts rows (no slot/attempt columns, other deadline_id) block a re-send."""
    add()
    p = load_profiles()
    deadlines.sync(p, now=NOW)
    d = deadlines.get("d1")["active"][0]
    with engine.begin() as conn:
        conn.execute(insert(deadline_alerts).values(
            deadline_id=d["id"] + 1000, notice_id="d1", profile_id=PID, kind="DUE", threshold="24h",
            deadline_at=NOW + timedelta(hours=20), email_status="sent", webhook_status="failed", created_at=NOW))
    st = deadlines.run(p, now=NOW + timedelta(minutes=30))["alerts"]
    assert st["emails"] == 0 and channels["email"] == []
    assert st["webhooks"] == 1                         # only the failed webhook is retried


# ------------------------------------------------------------------ what still alerts

def test_changed_time_new_threshold_and_new_notice_still_alert(channels):
    add()
    p = load_profiles()
    deadlines.run(p, now=NOW)
    assert len(deadline_emails(channels)) == 1
    seed(notice("d1", response_deadline=NOW + timedelta(hours=22)))       # amendment moves the time
    deadlines.run(p, now=NOW + HOUR)
    assert len(deadline_emails(channels)) == 2
    assert "changed, version 2" in channels["email"][-1]["intro"]
    deadlines.run(p, now=NOW + 19 * HOUR)                                 # 3 h left: the tighter 4h milestone
    assert len(deadline_emails(channels)) == 3 and "4h" in channels["webhook"][-1]["alert_label"]
    add("d2", due=NOW + timedelta(hours=30), solicitation_number="36C24726Q0777")   # a new Bid notice
    deadlines.run(p, now=NOW + 19 * HOUR + timedelta(minutes=15))
    assert len(deadline_emails(channels)) == 4
    for i in range(2, 6):                                                  # and then quiet again
        deadlines.run(p, now=NOW + 19 * HOUR + i * timedelta(minutes=15))
    assert len(deadline_emails(channels)) == 4


# ------------------------------------------------------------------ email modes

def test_email_mode_resolution(monkeypatch):
    cfg = {"email": {"alerts": {"deadline": "digest", "default": "off"}}}
    assert alerting.email_mode(cfg, "deadline") == "digest"
    assert alerting.email_mode(cfg, "site_visit") == "off"
    assert alerting.email_mode({"email": {"alerts": "digest"}}, "match") == "digest"
    assert alerting.email_mode({}, "deadline") == "split"            # the deadline default
    assert alerting.email_mode({}, "match") == "instant"
    monkeypatch.setattr(settings, "alert_emails", "off")
    assert alerting.email_mode(cfg, "deadline") == "off"
    monkeypatch.setattr(settings, "alert_emails", "deadline:instant, site_visit:digest, bogus:off")
    assert alerting.email_mode(cfg, "deadline") == "instant"
    assert alerting.email_mode({}, "site_visit") == "digest"
    assert alerting.email_mode({}, "match") == "instant"


def test_profile_check_validates_alert_modes():
    assert alerting.check_alerts_block({"deadline": "digest", "match": "off"}) == []
    assert alerting.check_alerts_block("digest") == []
    assert alerting.check_alerts_block("sometimes")
    assert any("unknown kind" in e for e in alerting.check_alerts_block({"deadlines": "off"}))
    assert any("deadline" in e for e in alerting.check_alerts_block({"deadline": "weekly"}))


def test_deadline_emails_off_webhook_still_fires(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "deadline:off")
    add()
    deadlines.run(load_profiles(), now=NOW)
    assert channels["email"] == [] and len(channels["webhook"]) == 1
    (r,) = alert_rows()
    assert (r.email_status, r.webhook_status) == ("off", "sent")


def test_deadline_emails_digest_only_listed_once_in_the_daily_digest(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "deadline:digest")
    now = datetime.now(timezone.utc)                            # notify.run reads the real clock
    add(due=now + timedelta(hours=20))
    p = load_profiles()
    for i in range(4):
        deadlines.run(p, now=now + i * timedelta(minutes=20))
    assert channels["email"] == [] and len(channels["webhook"]) == 1
    assert alert_rows()[0].email_status == "digest"
    notify.run(p, digest=True)
    (dg,) = [e for e in channels["email"] if "Daily digest" in e["subject"]]
    assert "Offers due (DUE)" in dg["intro"] and "[24h reminder]" in dg["intro"]
    assert alert_rows()[0].email_status == "digested"
    channels["email"].clear()
    notify.run(p, digest=True)                                  # next day's digest: not listed again
    assert all("Offers due (DUE)" not in e["intro"] for e in channels["email"])


def test_held_digest_alerts_survive_a_failed_digest(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "deadline:digest")
    now = datetime.now(timezone.utc)
    add(due=now + timedelta(hours=20))
    p = load_profiles()
    deadlines.run(p, now=now)
    channels["fail"].add("email")
    notify.run(p, digest=True)
    assert alert_rows()[0].email_status == "digest"             # still held, not dropped
    channels["fail"].clear()
    notify.run(p, digest=True)
    assert alert_rows()[0].email_status == "digested"


# ------------------------------------------------------------------ strong-match emails / webhooks

def _match(nid="m1", score=80):
    seed(notice(nid, response_deadline=NOW + timedelta(days=20), solicitation_number="36C24726Q0555"))
    with engine.begin() as conn:
        conn.execute(update(scores).where(scores.c.notice_id == nid)
                     .values(score=score, bucket="interested", rejected_by=None))


def test_strong_match_email_once_across_passes(channels):
    _match()
    p = load_profiles()
    for _ in range(4):
        notify.run(p)
    assert len([e for e in channels["email"] if "strong opportunity match" in e["subject"]]) == 1


def test_strong_match_email_digest_mode_sends_no_instant_email(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "match:digest")
    _match()
    p = load_profiles()
    notify.run(p)
    notify.run(p)
    assert not [e for e in channels["email"] if "strong opportunity match" in e["subject"]]
    assert channels["webhook"]                                   # bots still told
    with engine.connect() as conn:
        assert conn.execute(select(notifications.c.status).where(notifications.c.channel == "email")).scalar() \
            == "skipped"
    notify.run(p, digest=True)
    assert [e for e in channels["email"] if "Daily digest" in e["subject"]]


def test_failing_match_webhook_gives_up_after_the_cap(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_max_attempts", 3)
    _match()
    p = load_profiles()
    channels["fail"].add("webhook")
    for _ in range(6):
        notify.run(p)
    with engine.connect() as conn:
        n = conn.execute(select(notification_failures).where(notification_failures.c.channel == "webhook")).all()
    assert len(n) == 3
    assert len([e for e in channels["email"] if "strong opportunity match" in e["subject"]]) == 1


# ------------------------------------------------------------------ schema: additive, both databases

def test_ensure_schema_adds_the_new_columns_to_an_old_table_and_keeps_rows():
    ts = "TIMESTAMP WITH TIME ZONE" if engine.dialect.name == "postgresql" else "DATETIME"
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE deadline_alerts"))
        conn.execute(text(
            "CREATE TABLE deadline_alerts (id INTEGER PRIMARY KEY, deadline_id INTEGER, notice_id VARCHAR(64), "
            "profile_id VARCHAR(64), kind VARCHAR(16), threshold VARCHAR(8), "
            f"deadline_at {ts}, email_status VARCHAR(16), webhook_status VARCHAR(16), created_at {ts})"))
        conn.execute(text("INSERT INTO deadline_alerts (id, deadline_id, notice_id, profile_id, kind, threshold, "
                          "email_status, webhook_status) VALUES (1, 7, 'old', 'p', 'DUE', '24h', 'sent', 'failed')"))
    ensure_schema()
    ensure_schema()                                              # safe to run on every start
    with engine.connect() as conn:
        cols = {c["name"] for c in inspect(conn).get_columns("deadline_alerts")}
        assert {"slot", "email_attempts", "webhook_attempts", "email_at", "webhook_at"} <= cols
        for t in ("site_visit_alerts", "watch_events"):
            assert {"email_attempts", "webhook_attempts", "email_at", "webhook_at"} <= \
                {c["name"] for c in inspect(conn).get_columns(t)}
        row = conn.execute(text("SELECT notice_id, email_status, webhook_status, slot FROM deadline_alerts")).one()
    assert tuple(row) == ("old", "sent", "failed", "")     # slot backfilled (no deadline row: "")


def test_alerts_never_touch_leads(channels, monkeypatch):
    add()
    _match()
    p = load_profiles()
    with engine.connect() as conn:
        before = (conn.execute(select(opportunities).order_by(opportunities.c.notice_id)).all(),
                  conn.execute(select(scores).order_by(scores.c.notice_id)).all(),
                  conn.execute(select(feedback.c.notice_id, feedback.c.label)).all())
    channels["fail"].add("webhook")
    for i in range(3):
        deadlines.run(p, now=NOW + i * HOUR)
        notify.run(p, digest=i == 2)
    with engine.connect() as conn:
        after = (conn.execute(select(opportunities).order_by(opportunities.c.notice_id)).all(),
                 conn.execute(select(scores).order_by(scores.c.notice_id)).all(),
                 conn.execute(select(feedback.c.notice_id, feedback.c.label)).all())
    assert before == after


def test_held_alert_whose_deadline_passed_is_not_listed(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "deadline:digest")
    add()                                                        # NOW is in the past for the real clock
    deadlines.run(load_profiles(), now=NOW)
    text, mark = deadlines.digest_pending(PID)
    assert text == ""
    mark()
    assert alert_rows()[0].email_status == "expired"
    assert deadlines.digest_pending(PID, now=NOW + HOUR)[0] == ""   # resolved: never listed later
