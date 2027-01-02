"""The corrected link (scanner/lead_link.py) in alert emails, webhooks, the digest and the calendar.

Three leads everywhere: `plain` (nobody edited the link), `over` (link_override) and `both`
(link_manual and link_override: manual wins). Email is captured at the SMTP connection, so the
text and HTML are what would really go out. Nothing is sent."""
import html
import re
from datetime import timedelta

import pytest
from sqlalchemy import event, insert, select

from scanner import calendar_feed, deadlines, gate, notify, watcher
from scanner.config import settings
from scanner.db import (
    contract_work_records, engine, feedback, metadata, notice_deadlines, opportunities, scores, utcnow, watch_events,
)

PID = "pardo-digital"
RAW = "https://sam.gov/opp/{}/view"
OVERRIDE = "https://portal.example.gov/bid?id={}&round=2"          # & must be escaped in the HTML
MANUAL = "https://julio.example.gov/bid/{}"
IDS = ("plain", "over", "both")
WANT = {"plain": RAW.format("plain"), "over": OVERRIDE.format("over"), "both": MANUAL.format("both")}
HIDDEN = (RAW.format("over"), RAW.format("both"), OVERRIDE.format("both"))


def profile(**alerts):
    modes = {"match": "instant", "deadline": "instant", "site_visit": "instant", "revalidation": "instant", **alerts}
    return {PID: {"thresholds": {"instant_alert": 70}, "deadlines": {"enabled": True},
                  "site_visit_alerts": {"enabled": True, "business_days": 3},
                  "notify": {"email": {"enabled": True, "to": ["a@example.test"], "daily_digest": True, "alerts": modes},
                             "webhook": {"enabled": True, "events": sorted(notify.WEBHOOK_EVENTS)}}}}


@pytest.fixture(autouse=True)
def leads():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    now = utcnow()
    with engine.begin() as c:
        for nid in IDS:
            c.execute(insert(opportunities).values(
                notice_id=nid, sam_notice_id=nid, solicitation_number=f"SOL-{nid}", title=f"Laptops {nid}",
                department="DEPT OF THE ARMY", type="Solicitation", base_type="Solicitation", set_aside_code="SDVOSBC",
                naics="334111", pop_state="GA", link=RAW.format(nid), active="Yes", source="bulk_csv",
                response_deadline=now + timedelta(days=20), version=1, alert_version=1, content_hash="h",
                posted_at=now - timedelta(days=1), first_seen_at=now, updated_at=now))
            c.execute(insert(scores).values(
                notice_id=nid, profile_id=PID, score=80, bucket="interested", track="it", resolved_state="GA",
                location_basis="pop", reasons=["+30 NAICS 334111"], notice_version=1, profile_hash="x",
                scored_at=now, lane="A", pursuit="bid", flags=[]))
            c.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label="bid", author="julio",
                                              created_at=now))
        c.execute(insert(contract_work_records).values(notice_id="plain", done="read it"))    # a record, no link edit
        c.execute(insert(contract_work_records).values(notice_id="over", link_override=OVERRIDE.format("over")))
        c.execute(insert(contract_work_records).values(
            notice_id="both", link_override=OVERRIDE.format("both"), link_manual=MANUAL.format("both")))
    before = stored()
    yield
    assert stored() == before               # no alert ever writes a link


def stored():
    w = contract_work_records.c
    with engine.connect() as c:
        return (c.execute(select(opportunities.c.notice_id, opportunities.c.link)).all(),
                c.execute(select(w.notice_id, w.link_override, w.link_manual)).all())


@pytest.fixture
def sent(monkeypatch):
    out = {"email": [], "webhook": []}

    class Smtp:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass

        def send_message(self, msg):
            out["email"].append({"subject": msg["Subject"],
                                 "text": msg.get_body(("plain",)).get_content(),
                                 "html": msg.get_body(("html",)).get_content()})

    monkeypatch.setattr(notify.smtplib, "SMTP", Smtp)
    monkeypatch.setattr(notify, "send_webhook", lambda body: out["webhook"].append(body) or (True, "HTTP 204"))
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "smtp_user", "scanner@example.test")
    monkeypatch.setattr(settings, "smtp_from", "")
    monkeypatch.setattr(settings, "alert_emails", "")
    return out


def check_text(text):
    for url in WANT.values():
        assert url in text
    for url in HIDDEN:
        assert url not in text


def check_email(mail):
    check_text(mail["text"])
    assert sorted(html.unescape(u) for u in re.findall(r"<a href='([^']*)'", mail["html"])) == sorted(WANT.values())
    assert html.escape(WANT["over"]) in mail["html"]
    for url in HIDDEN:
        assert url not in html.unescape(mail["html"])


def check_hooks(hooks, event_name):
    assert {h["notice_id"]: h["sam_link"] for h in hooks} == WANT
    assert len(hooks) == 3 and {h["event"] for h in hooks} == {event_name}


def add_deadlines(at):
    with engine.begin() as c:
        for nid in IDS:
            c.execute(insert(notice_deadlines).values(
                notice_id=nid, kind="QUESTIONS", slot="", at=at, label="Questions due", source="manual",
                confidence="HIGH", version=1, active=True, status="active", created_at=utcnow()))


def test_match_email_and_webhook(sent):
    notify.run(profile())
    assert len(sent["email"]) == 1
    check_email(sent["email"][0])
    check_hooks(sent["webhook"], "opportunity.match")


def test_daily_digest(sent):
    notify.run(profile(match="off"), digest=True)
    (mail,) = sent["email"]
    assert "Daily digest: 3 opportunities" in mail["subject"]
    check_email(mail)


def test_a_lead_without_edits_renders_as_before():
    with engine.connect() as c:
        rows = {r["notice_id"]: r for r in notify._pending(c, PID, "email", ("interested",))}
        raw = dict(c.execute(select(scores, opportunities)
                             .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
                             .where(scores.c.notice_id == "plain")).one()._mapping)
    plain = rows["plain"]
    assert not [k for k in plain if k.startswith("link_")]
    assert notify._line(plain) == notify._line(raw) and notify._html_item(plain) == notify._html_item(raw)
    sent, old = notify.payload(plain, PID), notify.payload(raw, PID)
    assert {**sent, "value": None} == {**old, "value": None} and sent["sam_link"] == RAW.format("plain")
    assert set(notify.payload(rows["over"], PID)) == set(sent)              # same fields for an edited lead


def test_one_link_query_for_the_whole_list():
    seen = []

    def count(conn, cursor, statement, *a):
        if "contract_work_records" in statement:
            seen.append(statement)
    event.listen(engine, "before_cursor_execute", count)
    try:
        with engine.connect() as c:
            assert len(notify._pending(c, PID, "email", ("interested",))) == 3
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(seen) == 1


def test_deadline_email_and_webhook(sent):
    now = utcnow()
    add_deadlines(now + timedelta(hours=20))
    deadlines.run_alerts(profile(), now=now)
    assert len(sent["email"]) == 1 and "Deadlines within" in sent["email"][0]["subject"]
    check_email(sent["email"][0])
    check_hooks(sent["webhook"], "opportunity.deadline")


def test_held_deadline_reminder_sent_when_close(sent):
    now = utcnow()
    add_deadlines(now + timedelta(hours=60))
    split = profile(deadline="split")
    deadlines.run_alerts(split, now=now)
    assert sent["email"] == []                                  # the 72h reminder is held
    window = timedelta(hours=61)
    deadlines._flush_held(PID, now, window, ["a@example.test"], ["bid"])
    (mail,) = sent["email"]
    assert "held reminder, now close" in mail["text"]
    check_email(mail)


def _visits(monkeypatch):
    day = utcnow().date()
    monkeypatch.setattr(gate, "upcoming_site_visits", lambda profiles, today=None: [
        {"notice_id": nid, "profile_id": PID, "tier": "mandatory", "status": "mandatory",
         "visit_date": day.isoformat(), "time": None, "business_days_until": 0, "snippet": None} for nid in IDS])
    return day


def test_site_visit_email_and_webhook(sent, monkeypatch):
    day = _visits(monkeypatch)
    gate.site_visit_alerts(profile(), today=day)
    (mail,) = sent["email"]
    check_email(mail)
    check_text(mail["text"].split("\n\n[80]")[0])               # the site-visit lines, above the match list
    check_hooks(sent["webhook"], "opportunity.site_visit")


def test_site_visit_digest_section(monkeypatch):
    day = _visits(monkeypatch)
    check_text(gate.digest_pending(profile(), PID, today=day)[0])


def test_revalidation_email_and_webhook(sent):
    diffs = [{"kind": "deadline", "text": "Due date moved"}]
    for nid in IDS:
        with engine.connect() as c:
            row = watcher._alert_row(c, nid, PID)
        assert watcher._send(profile()[PID], row, PID, diffs, {})[:2] == ("sent", "sent")
    for nid, mail in zip(IDS, sent["email"]):
        assert WANT[nid] in mail["text"] and f"<a href='{html.escape(WANT[nid])}'>" in mail["html"]
        assert not any(url in mail["text"] for url in HIDDEN)
    check_hooks(sent["webhook"], "opportunity.updated")


def test_revalidation_digest_section():
    with engine.begin() as c:
        for nid in IDS:
            c.execute(insert(watch_events).values(
                notice_id=nid, profile_id=PID, revalidate=True, email_status="digest",
                diffs=[{"kind": "deadline", "text": "Due date moved"}], created_at=utcnow()))
    text, _ = watcher.digest_pending(PID)
    check_text(text)
    assert ("Amendment to SOL-plain: Laptops plain\n  - Due date moved\n  " + WANT["plain"]) in text


def test_calendar_description():
    now = utcnow()
    add_deadlines(now + timedelta(days=2))
    got = {e["uid"].split("-")[0]: e["description"].split("\n")[-1] for e in calendar_feed.events(now)}
    assert got == {nid: f"SAM: {url}" for nid, url in WANT.items()}
    unfolded = calendar_feed.ics(now).replace("\r\n ", "")
    check_text(unfolded)
