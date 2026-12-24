"""Fix 1 (Dec 22): leads Julio marked bid, research or interested always get the
bot review, at any score. Nothing is sent: the webhook is captured."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import insert, update

from scanner import backlog, notify, review_gate
from scanner.config import load_profiles, settings
from scanner.db import engine, feedback, metadata, scores
from test_awards import notice, seed

PID = "pardo-digital"


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    SCORES.clear()
    monkeypatch.setattr(settings, "alert_emails", "")
    monkeypatch.setattr(settings, "smtp_host", "")
    yield


@pytest.fixture
def hook(monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(notify, "send_webhook", lambda body: (sent.append(body) or True, "HTTP 204"))
    return sent


SCORES: dict = {}     # each seed() rescores every notice, so test scores are set again after it


def lead(nid, score, bucket="maybe", label=None, author="julio", undone=False):
    seed(notice(nid, title=f"Flooring {nid}", solicitation_number=f"SOL-{nid}"))
    SCORES[nid] = (score, bucket)
    with engine.begin() as conn:
        for n, (sc, bk) in SCORES.items():
            conn.execute(update(scores).where(scores.c.notice_id == n).values(score=sc, bucket=bk))
        if label:
            now = datetime.now(timezone.utc)
            conn.execute(insert(feedback).values(
                notice_id=nid, profile_id=PID, label=label, author=author,
                **({"undone_at": now, "undone_by": "julio"} if undone else {})))


def sent_ids(sent):
    return [b["notice_id"] for b in sent if b.get("event", "").startswith("opportunity.")]


def test_marked_leads_under_the_bar_are_sent_and_say_why(hook):
    lead("bid1", 19, label="bid")
    lead("res1", 36, label="research")
    lead("int1", 43, label="interested")
    lead("plain", 43)                       # unmarked, under 55: not sent
    notify.run(load_profiles())
    assert sorted(sent_ids(hook)) == ["bid1", "int1", "res1"]
    by_id = {b["notice_id"]: b for b in hook}
    assert by_id["bid1"]["marked"] == "bid"
    assert by_id["res1"]["marked"] == "research"


def test_even_a_not_useful_bucket_is_sent_when_marked(hook):
    lead("nu", 12, bucket="not_useful", label="bid")
    lead("nu72", 72, bucket="not_useful", label="research")    # high score, sent only for its mark
    notify.run(load_profiles())
    assert sorted(sent_ids(hook)) == ["nu", "nu72"]
    assert {b["notice_id"]: b["marked"] for b in hook}["nu72"] == "research"


def test_an_ordinary_match_carries_marked_null(hook):
    lead("hi", 80, bucket="interested")
    notify.run(load_profiles())
    assert sent_ids(hook) == ["hi"]
    assert hook[0]["marked"] is None


def test_undone_or_rejection_labels_do_not_count(hook):
    lead("undone", 30, label="bid", undone=True)
    lead("nobid", 30, label="no_bid")
    notify.run(load_profiles())
    assert sent_ids(hook) == []


def test_marked_lead_alerts_once_per_version(hook):
    lead("once", 30, label="bid")
    notify.run(load_profiles())
    notify.run(load_profiles())
    assert sent_ids(hook) == ["once"]


def test_marked_helper_uses_the_latest_label():
    lead("m1", 30, label="research")
    lead("m2", 30, label="bid")
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="m2", profile_id=PID, label="no_bid", author="julio"))
        got = review_gate.marked(conn, PID)
    assert got == {"m1": "research"}


def test_research_leads_without_a_fit_note_are_in_the_backlog():
    lead("r1", 30, bucket="not_useful", label="research")
    rows = backlog.unscoped(PID, datetime.now(timezone.utc) + timedelta(minutes=1))
    assert [r["notice_id"] for r in rows] == ["r1"]
