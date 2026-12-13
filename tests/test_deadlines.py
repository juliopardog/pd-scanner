"""Deadline ladder (Gap 7): sources (SAM, watcher, gate, text, manual),
supersede-with-history, manual values kept, alert thresholds once per
deadline version, channels, API, profile validation. Nothing is sent: email
and webhook are captured."""
import copy
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from conftest import BOT_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import deadlines, notify, profile_check
from scanner.config import load_profiles, settings
from scanner.db import (
    deadline_alerts, document_gates, engine, feedback, metadata, notice_documents, notice_deadlines, notice_watch,
    opportunities, scores,
)
from test_awards import notice, seed

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
ORIGIN = "https://testserver"
PID = "pardo-digital"
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)          # Wed Dec 2 2026, 10:00 ET
DUE = NOW + timedelta(days=20)
CFG = deadlines.config({})


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


def add(nid="d1", label=None, **kw):
    seed(notice(nid, response_deadline=kw.pop("response_deadline", DUE), **kw))
    if label:
        with engine.begin() as conn:
            conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author="julio"))


def active(nid="d1"):
    return {d["kind"]: d for d in deadlines.get(nid)["active"]}


def history(nid="d1"):
    return deadlines.get(nid)["history"]


def gate_row(nid="d1", **kw):
    vals = dict(notice_id=nid, profile_id=PID, result="PASS", reasons=[], notes=[], confidence="MEDIUM",
                text_read=True, site_visit={"status": "none"}, site_visit_status="none")
    vals.update(kw)
    with engine.begin() as conn:
        conn.execute(document_gates.delete().where(document_gates.c.notice_id == nid))
        conn.execute(insert(document_gates).values(**vals))


def iso(dt):
    return dt.isoformat()


# ------------------------------------------------------------------ sources

def test_due_from_sam_and_supersede_keeps_history():
    add()
    st = deadlines.sync_notice("d1", CFG, NOW)
    assert st["added"] == 1
    d = active()["DUE"]
    assert d["at"] == iso(DUE) and d["source"] == "sam" and d["version"] == 1 and d["confidence"] == "HIGH"
    assert deadlines.sync_notice("d1", CFG, NOW) == {"added": 0, "superseded": 0, "removed": 0, "reported": 0}
    later = DUE + timedelta(days=3)
    seed(notice("d1", response_deadline=later))                      # SAM moves the due date
    st = deadlines.sync_notice("d1", CFG, NOW)
    assert st["superseded"] == 1 and st["added"] == 1
    d = active()["DUE"]
    assert d["at"] == iso(later) and d["version"] == 2
    h = history()
    assert len(h) == 1 and h[0]["status"] == "superseded" and h[0]["at"] == iso(DUE) and h[0]["superseded_at"]


def test_watcher_snapshot_wins_when_newer_and_keeps_low_confidence():
    add()
    sam_iso = "2026-12-24T04:59:00+00:00"                            # 11:59 PM ET, date-only on SAM
    with engine.begin() as conn:
        conn.execute(insert(notice_watch).values(
            notice_id="d1", status="CHANGED", snapshot={"response_deadline": sam_iso},
            deadline_confidence="LOW", deadline_note="SAM gave a date with no time; assumed 11:59 PM ET",
            last_ok_at=datetime.now(timezone.utc) + timedelta(minutes=5)))
    deadlines.sync_notice("d1", CFG, NOW)
    d = active()["DUE"]
    assert d["source"] == "watch" and d["at"] == sam_iso and d["confidence"] == "LOW" and "11:59 PM" in d["note"]


def test_questions_and_site_visit_from_the_gate():
    add()
    gate_row(questions_deadline=datetime(2026, 12, 10, tzinfo=timezone.utc),
             questions_text="Questions are due no later than December 10, 2026 at 2:00 PM Eastern",
             site_visit={"status": "mandatory", "date": "2026-12-08", "time": "9:30 AM", "dates": ["2026-12-08"],
                         "hits": [{"date": "2026-12-08", "snippet": "A mandatory site visit ..."}]},
             site_visit_status="mandatory")
    deadlines.sync_notice("d1", CFG, NOW)
    a = active()
    q, sv = a["QUESTIONS"], a["SITE_VISIT"]
    assert q["at"] == "2026-12-10T19:00:00+00:00" and q["confidence"] == "MEDIUM"        # 2 PM ET
    assert sv["at"] == "2026-12-08T14:30:00+00:00" and sv["label"] == "Mandatory site visit"
    assert sv["text"].startswith("A mandatory site visit")


def test_date_only_document_dates_assume_an_early_time_and_say_so():
    add()
    gate_row(questions_deadline=datetime(2026, 12, 10, tzinfo=timezone.utc),
             questions_text="Questions due December 10, 2026.")
    deadlines.sync_notice("d1", CFG, NOW)
    q = active()["QUESTIONS"]
    assert q["at"] == "2026-12-10T14:00:00+00:00" and q["confidence"] == "LOW"           # 9:00 AM ET
    assert "assumed 09:00 AM ET" in q["note"]


def test_site_visit_removed_by_amendment_is_marked_removed():
    add()
    gate_row(site_visit={"status": "optional", "date": "2026-12-08", "dates": ["2026-12-08"]},
             site_visit_status="optional")
    deadlines.sync_notice("d1", CFG, NOW)
    assert "SITE_VISIT" in active()
    gate_row()                                                     # the new text has no visit
    assert deadlines.sync_notice("d1", CFG, NOW)["removed"] == 1
    assert "SITE_VISIT" not in active() and history()[0]["status"] == "removed"


def test_oral_and_amendment_ack_from_the_text():
    add(description="Oral presentations will be held on December 15, 2026 at 1:00 PM. "
                    "Offerors must acknowledge receipt of all amendments by December 11, 2026.")
    deadlines.sync_notice("d1", CFG, NOW)
    a = active()
    assert a["ORAL"]["at"] == "2026-12-15T18:00:00+00:00" and a["ORAL"]["source"] == "text"
    assert a["AMENDMENT_ACK"]["at"] == "2026-12-11T14:00:00+00:00" and a["AMENDMENT_ACK"]["confidence"] == "LOW"


def test_attachment_text_counts_too():
    add()
    with engine.begin() as conn:
        conn.execute(insert(notice_documents).values(notice_id="d1", name="RFP.pdf", status="ok", resource_id="r1",
                                                     text="Oral interviews will be conducted on 12/16/2026 at 10:00 AM.",
                                                     fetched_at=NOW))
    deadlines.sync_notice("d1", CFG, NOW)
    assert active()["ORAL"]["at"] == "2026-12-16T15:00:00+00:00"


def test_watcher_amendment_means_acknowledge_with_the_offer():
    add()
    with engine.begin() as conn:
        conn.execute(insert(notice_watch).values(notice_id="d1", status="CHANGED", amendment_number=2))
    deadlines.sync_notice("d1", CFG, NOW)
    ack = active()["AMENDMENT_ACK"]
    assert ack["at"] == iso(DUE) and ack["label"] == "Acknowledge amendment 0002 (SF30) with the offer"
    with engine.begin() as conn:
        conn.execute(update(notice_watch).values(amendment_number=3))
    deadlines.sync_notice("d1", CFG, NOW)                          # new amendment: new version (re-arms alerts)
    assert active()["AMENDMENT_ACK"]["version"] == 2 and "0003" in active()["AMENDMENT_ACK"]["label"]


# ------------------------------------------------------------------ manual values

def test_manual_due_wins_sam_changes_are_reported_not_applied():
    add()
    mine = NOW + timedelta(days=18)
    with engine.begin() as conn:
        conn.execute(insert(notice_watch).values(notice_id="d1", manual_deadline=mine, manual_by="julio"))
    deadlines.sync_notice("d1", CFG, NOW)
    d = active()["DUE"]
    assert d["source"] == "manual" and d["at"] == iso(mine) and d["author"] == "julio"
    seed(notice("d1", response_deadline=DUE + timedelta(days=5)))
    st = deadlines.sync_notice("d1", CFG, NOW)
    assert st["reported"] == 1 and st["superseded"] == 0
    assert active()["DUE"]["at"] == iso(mine)                       # your value kept
    rep = [h for h in history() if h["status"] == "reported"]
    assert rep[0]["at"] == iso(DUE + timedelta(days=5)) and "was kept" in rep[0]["note"]
    assert deadlines.sync_notice("d1", CFG, NOW)["reported"] == 0   # reported once, not every scan
    with engine.begin() as conn:                                     # you clear your date on the watcher form
        conn.execute(update(notice_watch).values(manual_deadline=None))
    deadlines.sync_notice("d1", CFG, NOW)
    d = active()["DUE"]
    assert d["source"] == "sam" and d["at"] == iso(DUE + timedelta(days=5))
    assert any(h["status"] == "cleared" for h in history())


def test_manual_other_kind_is_never_replaced_by_a_scan():
    add(description="Oral presentations will be held on December 15, 2026 at 1:00 PM.")
    deadlines.set_manual("d1", "ORAL", datetime(2026, 12, 14, 20, tzinfo=timezone.utc), "Orals moved (CO email)")
    deadlines.sync_notice("d1", CFG, NOW)
    o = active()["ORAL"]
    assert o["source"] == "manual" and o["at"] == "2026-12-14T20:00:00+00:00" and o["label"] == "Orals moved (CO email)"
    assert deadlines.clear_manual("d1", "ORAL")
    deadlines.sync_notice("d1", CFG, NOW)
    assert active()["ORAL"]["source"] == "text"


def test_deadlines_never_touch_labels():
    add(label="bid")
    deadlines.run(load_profiles(), now=NOW)
    with engine.connect() as conn:
        fb = conn.execute(select(feedback.c.label, feedback.c.author)).all()
    assert [(f.label, f.author) for f in fb] == [("bid", "julio")]


# ------------------------------------------------------------------ alerts

@pytest.fixture
def channels(monkeypatch):
    sent = {"webhook": [], "email": []}
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    # these tests cover what the webhook carries: send every event type
    monkeypatch.setattr(notify, "webhook_wants", lambda cfg, ev: bool(
        settings.webhook_url and ((cfg or {}).get("webhook") or {}).get("enabled")))
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(notify, "send_webhook", lambda body: sent["webhook"].append(body) or (True, "HTTP 204"))
    monkeypatch.setattr(notify, "send_email", lambda to, subject, rows, intro="": sent["email"].append(
        {"to": to, "subject": subject, "intro": intro}) or (True, "sent"))
    return sent


def hooks(sent):
    return [(a["kind"], a["threshold"]) for b in sent["webhook"] for a in b["deadline_alerts"]]


def test_alert_ladder_each_threshold_once(channels):
    add(label="bid", response_deadline=NOW + timedelta(days=10))
    p = load_profiles()
    assert deadlines.run(p, now=NOW)["alerts"]["due"] == 0          # 10 days out: nothing yet
    steps = [(NOW + timedelta(days=3, hours=1), "7d"), (NOW + timedelta(days=8), "72h"),
             (NOW + timedelta(days=9, hours=1), "24h"), (NOW + timedelta(days=9, hours=21), "4h")]
    for when, th in steps:
        assert deadlines.run(p, now=when)["alerts"]["sent"] == 1
        assert hooks(channels)[-1] == ("DUE", th)
        assert deadlines.run(p, now=when + timedelta(minutes=15))["alerts"]["due"] == 0     # once per threshold
    # webhooks: every milestone at once. Email (default "split"): only 24h and 4h are
    # instant; 7d / 72h are held for the daily digest (then covered by the 24h email)
    assert len(channels["webhook"]) == 4 and len(channels["email"]) == 2
    body = channels["webhook"][-1]
    assert body["event"] == "opportunity.deadline" and body["alert_label"] == "Deadline: DUE in 4h"
    assert body["priority"] == "high" and body["notice_id"] == "d1" and body["deadline_alerts"][0]["hours_left"] == 3.0
    assert "deadlines" in body and body["deadlines"][0]["kind"] == "DUE"
    assert "Offers due (DUE)" in channels["email"][-1]["intro"] and channels["email"][-1]["subject"].startswith("[pardo-digital] Deadline")
    assert deadlines.run(p, now=NOW + timedelta(days=11))["alerts"]["due"] == 0   # passed: silent
    with engine.connect() as conn:
        got = conn.execute(select(deadline_alerts.c.threshold, deadline_alerts.c.email_status)
                           .order_by(deadline_alerts.c.id)).all()
    assert [tuple(r) for r in got] == [("7d", "covered"), ("72h", "covered"), ("24h", "sent"), ("4h", "sent")]


def test_only_the_tightest_threshold_fires(channels):
    add(label="bid", response_deadline=NOW + timedelta(hours=2))
    deadlines.run(load_profiles(), now=NOW)
    assert hooks(channels) == [("DUE", "4h")]


def test_only_bid_labelled_notices_alert(channels):
    add("d1", label="interested", response_deadline=NOW + timedelta(hours=20))
    add("d2", response_deadline=NOW + timedelta(hours=20), solicitation_number="36C24726Q0999")
    st = deadlines.run(load_profiles(), now=NOW)
    assert st["sync"]["notices"] >= 1 and st["alerts"]["due"] == 0 and channels["webhook"] == []
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="d1", profile_id=PID, label="bid", author="julio"))
    assert deadlines.run(load_profiles(), now=NOW)["alerts"]["sent"] == 1


def test_changed_deadline_rearms_the_thresholds(channels):
    add(label="bid", response_deadline=NOW + timedelta(hours=20))
    p = load_profiles()
    deadlines.run(p, now=NOW)
    assert hooks(channels) == [("DUE", "24h")]
    seed(notice("d1", response_deadline=NOW + timedelta(hours=22)))     # amendment moves it 2 h
    deadlines.run(p, now=NOW)
    assert hooks(channels) == [("DUE", "24h"), ("DUE", "24h")]          # version 2 alerts again
    assert "changed, version 2" in channels["email"][-1]["intro"]


def test_several_deadlines_on_one_notice_go_in_one_message(channels):
    add(label="bid", response_deadline=NOW + timedelta(hours=20))
    with engine.begin() as conn:
        conn.execute(insert(notice_watch).values(notice_id="d1", amendment_number=1))
    deadlines.run(load_profiles(), now=NOW)
    assert len(channels["webhook"]) == 1 and sorted(hooks(channels)) == [("AMENDMENT_ACK", "24h"), ("DUE", "24h")]
    assert len(channels["email"]) == 1


def test_failed_sends_are_retried(monkeypatch, channels):
    add(label="bid", response_deadline=NOW + timedelta(hours=20))
    monkeypatch.setattr(notify, "send_webhook", lambda body: (False, "HTTP 500"))
    st = deadlines.run(load_profiles(), now=NOW)["alerts"]
    assert st["failed"] == 1
    monkeypatch.setattr(notify, "send_webhook", lambda body: channels["webhook"].append(body) or (True, "HTTP 204"))
    st = deadlines.run(load_profiles(), now=NOW + timedelta(minutes=15))["alerts"]
    assert st["sent"] == 1 and hooks(channels) == [("DUE", "24h")]
    assert len(channels["email"]) == 1                   # the email that worked is not sent again
    with engine.connect() as conn:
        rows = conn.execute(select(deadline_alerts)).all()
    assert len(rows) == 1 and rows[0].webhook_status == "sent" and rows[0].email_status == "sent"


def test_channels_off_still_records(monkeypatch):
    add(label="bid", response_deadline=NOW + timedelta(hours=20))
    monkeypatch.setattr(settings, "webhook_url", "")
    monkeypatch.setattr(settings, "smtp_host", "")
    st = deadlines.run(load_profiles(), now=NOW)["alerts"]
    assert st["sent"] == 1
    with engine.connect() as conn:
        r = conn.execute(select(deadline_alerts)).first()
    assert (r.email_status, r.webhook_status) == ("off", "off")


def test_dry_run_sends_and_records_nothing(channels):
    add(label="bid", response_deadline=NOW + timedelta(hours=20))
    st = deadlines.run(load_profiles(), now=NOW, dry_run=True)["alerts"]
    assert st["would_alert"] and channels["webhook"] == []
    with engine.connect() as conn:
        assert conn.execute(select(deadline_alerts)).first() is None


# ------------------------------------------------------------------ API

def test_api_reads_and_people_can_add_and_clear():
    add()
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        r = c.get("/opportunities/d1/deadlines", headers=BOT)
        assert r.status_code == 200 and r.json()["item"]["active"][0]["kind"] == "DUE"
        assert c.get("/opportunities/d1", headers=BOT).json()["deadlines"]["active"][0]["source"] == "sam"
        body = {"kind": "OTHER", "at": "2026-12-12T17:00:00Z", "label": "Bid bond from surety"}
        assert c.post("/opportunities/d1/deadlines", json=body, headers=BOT).status_code == 403
        api_mod.limiter.reset("testclient")
        c.post("/auth/login", json={"password": TEST_PASSWORD}, headers={"Origin": ORIGIN})
        r = c.post("/opportunities/d1/deadlines", json=body, headers={"Origin": ORIGIN})
        assert r.status_code == 200, r.text
        other = next(d for d in r.json()["item"]["active"] if d["kind"] == "OTHER")
        assert other["label"] == "Bid bond from surety" and other["source"] == "manual" and other["author"]
        assert c.post("/opportunities/d1/deadlines", json={"kind": "NOPE", "at": "2026-12-12T17:00:00Z"},
                      headers={"Origin": ORIGIN}).status_code == 422
        r = c.delete("/opportunities/d1/deadlines/OTHER", headers={"Origin": ORIGIN})
        assert r.status_code == 200 and all(d["kind"] != "OTHER" for d in r.json()["item"]["active"])
        assert c.delete("/opportunities/d1/deadlines/OTHER", headers={"Origin": ORIGIN}).status_code == 404
        # your due date on the watcher form becomes the manual DUE at once
        r = c.put("/opportunities/d1/manual", headers={"Origin": ORIGIN},
                  json={"response_deadline": "2026-12-20T12:00:00-05:00"})
        assert r.status_code == 200
        due = c.get("/opportunities/d1/deadlines", headers=BOT).json()["item"]["active"]
        assert next(d for d in due if d["kind"] == "DUE")["source"] == "manual"


def test_manual_due_via_deadlines_api_mirrors_the_watcher_field():
    add()
    deadlines.set_manual("d1", "DUE", datetime(2026, 12, 21, 17, tzinfo=timezone.utc), "ignored label")
    with engine.connect() as conn:
        w = conn.execute(select(notice_watch.c.manual_deadline)).scalar()
    assert w is not None
    deadlines.sync_notice("d1", CFG, NOW)
    d = active()["DUE"]
    assert d["source"] == "manual" and d["version"] == 1 and d["label"] == "Offers due"


# ------------------------------------------------------------------ config

def test_thresholds_parse():
    assert deadlines.parse_threshold("7d") == timedelta(days=7)
    assert deadlines.parse_threshold("72h") == timedelta(hours=72)
    assert deadlines.parse_threshold("30m") == timedelta(minutes=30)
    for bad in ("0h", "4 hours", "", "h"):
        with pytest.raises(ValueError):
            deadlines.parse_threshold(bad)


def _errors(block):
    p = copy.deepcopy(load_profiles()[PID])
    p["deadlines"] = block
    return profile_check.check(p)[0]


def test_profile_deadlines_block_is_valid_and_validated():
    assert _errors(load_profiles()[PID]["deadlines"]) == []
    assert any("thresholds" in e for e in _errors({"thresholds": ["7 days"]}))
    assert any("repeats" in e for e in _errors({"thresholds": ["72h", "3d"]}))
    assert any("alert_labels: unknown" in e for e in _errors({"alert_labels": ["bidding"]}))
    assert any("date_only_time" in e for e in _errors({"date_only_time": "9am"}))
    assert any("extract: unknown kind" in e for e in _errors({"extract": {"DUE": "x"}}))
    assert any("deadlines.extract.ORAL" in e for e in _errors({"extract": {"ORAL": "(unclosed"}}))
    assert any("unknown key" in e for e in _errors({"tresholds": []}))


def test_disabled():
    p = copy.deepcopy(load_profiles())
    for prof in p.values():
        prof["deadlines"] = {"enabled": False}
    assert deadlines.run(p, now=NOW) == {"disabled": True}


def test_visit_with_unstated_attendance_gets_a_reminder():
    add(label="bid")
    gate_row(site_visit={"status": "mentioned", "date": "2026-12-10", "dates": ["2026-12-10"], "time": "10:00 AM"},
             site_visit_status="mentioned")
    deadlines.sync_notice("d1", CFG, NOW)
    d = active()["SITE_VISIT"]
    assert d["label"] == "Site visit (attendance not stated)"
    assert d["at"] == iso(datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc))
    due = deadlines.due_alerts({PID: {}}, datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc))
    assert [(a["deadline"]["kind"], a["threshold"]) for a in due if a["deadline"]["kind"] == "SITE_VISIT"] \
        == [("SITE_VISIT", "24h")]


def test_several_visit_dates_use_the_next_one_ahead():
    add(label="bid")
    gate_row(site_visit={"status": "multiple", "date": None, "dates": ["2026-12-01", "2026-12-03"],
                         "hits": [{"date": "2026-12-03", "time": "1:00 PM", "snippet": "x"}]},
             site_visit_status="multiple")
    deadlines.sync_notice("d1", CFG, NOW)
    assert active()["SITE_VISIT"]["at"] == iso(datetime(2026, 12, 3, 18, 0, tzinfo=timezone.utc))
