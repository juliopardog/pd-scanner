"""Regression tests for the PR #23 review findings (alert emails).

1. match emails held for the digest go out even with daily_digest off
2. a kind switched to "off" cancels what was held for the digest
3. a held deadline reminder is dropped if the notice is no longer labelled Bid
4. legacy deadline_alerts rows (slot NULL) never make a named-slot milestone look new,
   and an insert conflict can never turn into a resend loop
5. the match retry cap counts by alert version, not by content version
Nothing is sent: email and webhook are captured."""
import copy
from datetime import datetime, timedelta, timezone

from sqlalchemy import insert, select, text, update

from scanner import deadlines, notify
from scanner.config import load_profiles, settings
from scanner.db import (
    deadline_alerts, engine, ensure_schema, feedback, notice_deadlines, notification_failures, opportunities,
    scores, watch_events,
)
from test_alert_dedupe import PID, _match, add, alert_rows, channels, deadline_emails, fresh_db  # noqa: F401

NOW = datetime.now(timezone.utc).replace(microsecond=0)      # notify.run's digest reads the real clock
HOUR = timedelta(hours=1)


def digests(sent):
    return [e for e in sent["email"] if "Daily digest" in e["subject"]]


def no_daily_digest():
    p = copy.deepcopy(load_profiles())
    p[PID]["notify"]["email"]["daily_digest"] = False
    return p


# ------------------------------------------------------------------ 1

def test_match_digest_mode_without_daily_digest_still_emails_the_match(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "match:digest")
    _match()
    p = no_daily_digest()
    notify.run(p)
    assert not [e for e in channels["email"] if "strong opportunity match" in e["subject"]]
    notify.run(p, digest=True)
    (dg,) = digests(channels)
    assert [r["notice_id"] for r in dg["rows"]] == ["m1"]
    notify.run(p, digest=True)                                   # listed once
    assert len(digests(channels)) == 1


def test_no_digest_at_all_when_nothing_is_held_and_daily_digest_is_off(channels):
    _match()
    p = no_daily_digest()
    notify.run(p, digest=True)
    assert digests(channels) == []


# ------------------------------------------------------------------ 2

def test_held_deadline_reminders_are_cancelled_when_deadline_emails_go_off(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "deadline:digest")
    add(due=NOW + timedelta(days=2))
    p = load_profiles()
    deadlines.run(p, now=NOW)
    assert alert_rows()[0].email_status == "digest"
    monkeypatch.setattr(settings, "alert_emails", "deadline:off")
    notify.run(p, digest=True, now=NOW + HOUR)
    assert all("Upcoming deadlines" not in e["intro"] for e in channels["email"])
    assert alert_rows()[0].email_status == "off"


def test_deadline_tick_cancels_held_reminders_when_mode_is_off(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "deadline:digest")
    add(due=NOW + timedelta(days=2))
    p = load_profiles()
    deadlines.run(p, now=NOW)
    monkeypatch.setattr(settings, "alert_emails", "deadline:off")
    st = deadlines.run_alerts(p, now=NOW + timedelta(minutes=15))
    assert st["cancelled"] == 1 and alert_rows()[0].email_status == "off"


def test_held_revalidation_alerts_are_cancelled_when_turned_off(channels, monkeypatch):
    _match()
    with engine.begin() as conn:
        conn.execute(insert(watch_events).values(
            notice_id="m1", profile_id=PID, diffs=[{"kind": "x", "text": "New attachment: A1.pdf"}],
            revalidate=True, email_status="digest", webhook_status="sent", created_at=NOW))
    monkeypatch.setattr(settings, "alert_emails", "revalidation:off")
    notify.run(load_profiles(), digest=True, now=NOW)
    assert all("RE-VALIDATION" not in e["intro"] for e in channels["email"])
    with engine.connect() as conn:
        assert conn.execute(select(watch_events.c.email_status)).scalar() == "off"


# ------------------------------------------------------------------ 3

def _relabel(nid, label):
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author="julio",
                                             created_at=datetime.now(timezone.utc) + HOUR))


def test_held_reminder_is_dropped_when_the_notice_is_no_longer_bid(channels):
    add(due=NOW + timedelta(days=2))                              # 72h milestone: held by default (split)
    p = load_profiles()
    deadlines.run(p, now=NOW)
    assert alert_rows()[0].email_status == "digest"
    _relabel("d1", "no_bid")
    notify.run(p, digest=True, now=NOW + HOUR)
    assert all("Upcoming deadlines" not in e["intro"] for e in channels["email"])
    assert alert_rows()[0].email_status == "cancelled"


def test_relabelled_held_reminder_is_not_promoted_either(channels):
    p = copy.deepcopy(load_profiles())
    p[PID]["deadlines"]["thresholds"] = ["7d", "72h", "4h"]       # promotion path (nothing at 24h)
    add(due=NOW + timedelta(days=2))
    deadlines.run(p, now=NOW)
    _relabel("d1", "not_interested")
    deadlines.run_alerts(p, now=NOW + timedelta(hours=30))        # 18 h left: would be promoted
    assert deadline_emails(channels) == [] and alert_rows()[0].email_status == "cancelled"


# ------------------------------------------------------------------ 4

def _named_slot_deadline(at):
    return deadlines.set_manual("d1", "OTHER", at, "Bid bond from surety", slot="bond")


def test_legacy_rows_with_null_slot_never_resend_a_named_slot_milestone(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "deadline:instant")
    add(due=NOW + timedelta(days=20))
    p = load_profiles()
    deadlines.sync(p, now=NOW)
    at = NOW + timedelta(hours=20)
    d = _named_slot_deadline(at)
    with engine.begin() as conn:                                  # what the old code wrote (no slot column yet)
        conn.execute(insert(deadline_alerts).values(
            deadline_id=d["id"], notice_id="d1", profile_id=PID, kind="OTHER", threshold="24h", deadline_at=at,
            email_status="sent", webhook_status="sent", created_at=NOW - HOUR))
        conn.execute(update(deadline_alerts).values(slot=None))
    for i in range(6):                                            # several worker ticks
        deadlines.run_alerts(p, now=NOW + i * timedelta(minutes=15))
    assert deadline_emails(channels) == [] and channels["webhook"] == []
    assert len(alert_rows()) == 1


def test_ensure_schema_backfills_the_slot_of_legacy_rows(channels):
    add(due=NOW + timedelta(days=20))
    at = NOW + timedelta(hours=20)
    d = _named_slot_deadline(at)
    with engine.begin() as conn:
        conn.execute(insert(deadline_alerts).values(
            deadline_id=d["id"], notice_id="d1", profile_id=PID, kind="OTHER", threshold="24h", deadline_at=at,
            email_status="sent", webhook_status="sent", created_at=NOW))
        conn.execute(update(deadline_alerts).values(slot=None))
    ensure_schema()
    assert alert_rows()[0].slot == "bond"
    with engine.connect() as conn:                                # the deadline rows themselves are untouched
        assert conn.execute(select(notice_deadlines.c.slot).where(notice_deadlines.c.kind == "OTHER")).scalar() \
            == "bond"


def test_insert_conflict_updates_the_existing_row_instead_of_looping(channels, monkeypatch):
    """Even if the key lookup misses, a conflicting insert records the send on the existing row."""
    monkeypatch.setattr(settings, "alert_emails", "deadline:instant")
    add()                                                         # due in 20 h
    p = load_profiles()
    deadlines.run(p, now=datetime(2026, 12, 2, 15, tzinfo=timezone.utc))
    (r,) = alert_rows()
    d = deadlines.get("d1")["active"][0]
    deadlines._record_alert({"deadline": {**d, "id": r.deadline_id, "at": r.deadline_at}, "threshold": "24h",
                             "retry_id": None}, PID, "sent", "failed", NOW)
    (r2,) = alert_rows()
    assert r2.id == r.id and (r2.email_status, r2.webhook_status) == ("sent", "failed")


def test_due_alerts_falls_back_to_the_unique_row_key(channels, monkeypatch):
    """A recorded row whose milestone key no longer matches (e.g. odd legacy deadline_at) still counts."""
    monkeypatch.setattr(settings, "alert_emails", "deadline:instant")
    add()
    p = load_profiles()
    t0 = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)
    deadlines.run(p, now=t0)
    with engine.begin() as conn:
        conn.execute(update(deadline_alerts).values(deadline_at=None))
    for i in range(1, 5):
        deadlines.run_alerts(p, now=t0 + i * timedelta(minutes=15))
    assert len(deadline_emails(channels)) == 1 and len(channels["webhook"]) == 1


# ------------------------------------------------------------------ 5

def test_match_retry_cap_survives_a_description_only_edit(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_max_attempts", 3)
    _match()
    p = load_profiles()
    channels["fail"].add("webhook")
    notify.run(p)
    notify.run(p)
    with engine.begin() as conn:                                  # description-only edit: content version +1,
        conn.execute(update(opportunities).values(version=opportunities.c.version + 1))   # alert version kept
        conn.execute(update(scores).values(notice_version=scores.c.notice_version + 1))
    for _ in range(4):
        notify.run(p)
    with engine.connect() as conn:
        fails = conn.execute(select(notification_failures).where(notification_failures.c.channel == "webhook")).all()
    assert len(fails) == 3                                        # not 2 + 3
    assert {f.alert_version for f in fails} == {1}


def test_failures_logged_before_alert_version_still_count(channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_max_attempts", 3)
    _match()
    with engine.connect() as conn:
        nv = conn.execute(select(scores.c.notice_version).where(scores.c.notice_id == "m1")).scalar()
    with engine.begin() as conn:
        for _ in range(3):
            conn.execute(text("INSERT INTO notification_failures (notice_id, profile_id, channel, notice_version, "
                              "detail) VALUES ('m1', :p, 'webhook', :v, 'old')"), {"p": PID, "v": nv})
    channels["fail"].add("webhook")
    notify.run(load_profiles())
    with engine.connect() as conn:
        assert len(conn.execute(select(notification_failures)).all()) == 3      # gave up: no new try


def test_dry_run_digest_writes_no_alert_status(channels, monkeypatch):
    add(due=NOW + timedelta(days=2))
    p = load_profiles()
    deadlines.run(p, now=NOW)
    _relabel("d1", "no_bid")
    notify.run(p, digest=True, dry_run=True, now=NOW + HOUR)
    monkeypatch.setattr(settings, "alert_emails", "deadline:off")
    notify.run(p, digest=True, dry_run=True, now=NOW + HOUR)
    assert alert_rows()[0].email_status == "digest"
