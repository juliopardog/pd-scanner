"""Small replies without Julio's OK, end to end (Dec 30): the bot's request, the sender's
second look at the rules and the Gmail thread, the audit row, the Brief list and the
daily digest. Gmail is a fake transport; nothing can reach Google."""
import email
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from conftest import BOT_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import credentials, scheduler, send_approve, send_digest, send_worker
from scanner.config import settings
from scanner.db import (
    audit_log, contract_drafts, contract_work_records, draft_send_events, draft_sends, engine, feedback, inbound_emails,
    metadata, notice_deadlines, opportunities, outreach_contacts, outreach_messages, send_digests, utcnow,
)
from test_send_worker import FOOTER, FakeGoogle, parsed

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
BOX = "julio@pardodigital.com"
THREAD = "18c0ffee"
BODY = "Hi Ms. Lee,\n\nGot the answer on SOL-N1, thank you.\n\nThanks,\nJulio"
# Noon Eastern today, whatever the clock says, so no test crosses midnight or six o'clock.
NOON = utcnow().astimezone(send_approve.ET).replace(hour=12, minute=0, second=0, microsecond=0).astimezone(
    send_approve.timezone.utc)


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch, tmp_path):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    foot = tmp_path / "footer.html"
    foot.write_text(FOOTER, encoding="utf-8")
    for k, v in (("drafts_mailbox", BOX), ("draft_mailboxes", ""), ("drafts_default_person", "julio"),
                 ("gmail_client_id", "cid"), ("gmail_client_secret", "cs"), ("gmail_refresh_token", "rt"),
                 ("send_mode", "live"), ("send_classifier", ""), ("send_hold_minutes", 10), ("send_hours", "0-24"),
                 ("send_daily_cap", 25), ("send_expire_hours", 72.0), ("ready_check", "full"),
                 ("send_footer_file", str(foot)), ("send_digest_time", "18:00")):
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(send_worker, "RETRY_WAIT", 0)
    # Every module reads the clock through utcnow; hold it at noon, on a business day.
    from scanner import business_days, contract_items, send_lane
    for mod in (send_approve, send_lane, send_worker, send_digest, contract_items):
        monkeypatch.setattr(mod, "utcnow", lambda: NOON)
    monkeypatch.setattr(business_days, "is_business_day", lambda d, hol=None: True)
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        yield c


@pytest.fixture
def julio(client):
    assert client.post("/auth/login", json={"username": "julio", "password": TEST_PASSWORD},
                       headers={"Origin": ORIGIN}).status_code == 200
    client.put("/send/switch", headers={"Origin": ORIGIN}, json={"on": True})
    return {"Origin": ORIGIN}


def put(table, **vals):
    with engine.begin() as c:
        return c.execute(insert(table).values(**vals)).inserted_primary_key[0]


def setup(nid="N1", thread=THREAD, mid="<abc@va.gov>", co="co@va.gov", **over):
    """A contract we're working, the email they sent this morning, and a ready thank-you."""
    old = NOON - timedelta(days=9)
    put(opportunities, notice_id=nid, sam_notice_id=nid, solicitation_number=f"SOL-{nid}", title="Network Switch Refresh",
        type="Solicitation", response_deadline=NOON + timedelta(days=20), active="Yes", source="bulk_csv",
        contact_email=co, first_seen_at=old, updated_at=old, version=1)
    put(feedback, notice_id=nid, profile_id="pardo-digital", label="bid", author="julio", created_at=old)
    put(contract_work_records, notice_id=nid, team_owner="grok-test", question_channel="email", created_at=old, updated_at=old)
    put(notice_deadlines, notice_id=nid, kind="QUESTIONS", slot="", version=1, at=NOON + timedelta(days=5),
        confidence="HIGH", source="manual", active=True, status="active", created_at=old)
    put(inbound_emails, notice_id=nid, message_id=mid, gmail_thread_id=thread, from_addr=co, subject="SOL-N1",
        body="Yes, that works.", received_at=NOON - timedelta(hours=3), logged_by="grok-test", created_at=NOON)
    at = NOON - timedelta(hours=1)
    return put(contract_drafts, **{**dict(
        notice_id=nid, state="ready", kind="thanks", to_addrs=[co], cc_addrs=["paola@pardodigital.com"],
        subject=f"Re: SOL-{nid} question", body=BODY.replace("N1", nid), reply_to_message_id=mid, gmail_thread_id=thread,
        created_by="grok-test", content_by="grok-test", ready_by="grok-test", ready_at=at, created_at=at, updated_at=at), **over})


def msg(hours_ago, frm="Ms. Lee <co@va.gov>", mid="<abc@va.gov>", snippet=None):
    m = {"internalDate": str(int((NOON - timedelta(hours=hours_ago)).timestamp() * 1000)), "payload": {"headers": [
        {"name": "From", "value": frm}, {"name": "Subject", "value": "SOL-N1 question"},
        {"name": "Message-ID", "value": mid}]}}
    return {**m, "snippet": snippet} if snippet else m


def google(*msgs, **kw):
    return FakeGoogle(thread={"messages": list(msgs) or [msg(3)]}, **kw)


def ask(client, did, headers=BOT):
    return client.post(f"/drafts/{did}/small-reply", headers=headers)


def draft(did):
    with engine.connect() as c:
        return c.execute(select(contract_drafts).where(contract_drafts.c.id == did)).one()


def sends():
    with engine.connect() as c:
        return c.execute(select(draft_sends).order_by(draft_sends.c.id)).all()


LATER = NOON + timedelta(minutes=11)


def test_a_small_reply_goes_out_without_approval_and_is_logged(client, julio):
    did = setup()
    put(outreach_contacts, notice_id="N1", company="VA", email="co@va.gov", role="Buyer", status="Replied",
        created_by="grok-test", created_at=NOON, updated_at=NOON)
    r = ask(client, did)
    assert r.status_code == 200 and (r.json()["goes_to"], r.json()["state"], r.json()["reasons"]) == \
        ("small_reply", "small_reply", []), r.text
    q = client.get("/drafts/send-queue", headers=julio).json()
    assert q["ready"] == [] and q["waiting"][0]["approved_by_name"] == "grok-test, small reply without approval"
    g = google()
    assert send_worker.tick(now=NOON + timedelta(minutes=9), gmail=g.client()) == []       # the Undo hold
    assert send_worker.tick(now=LATER, gmail=g.client())[0]["state"] == "sent"
    m = parsed(g.sent[0])
    assert (m["From"], m["To"], m["Cc"], m["In-Reply-To"]) == (BOX, "co@va.gov", "paola@pardodigital.com", "<abc@va.gov>")
    assert b'"threadId": "18c0ffee"' in g.sent[0].content
    plain = next(p for p in m.walk() if p.get_content_type() == "text/plain").get_payload(decode=True).decode()
    s = sends()[0]
    assert plain.replace("\r\n", "\n").rstrip("\n") == s.sent_body and s.sent_body.startswith(BODY)
    assert "Pardo Digital LLC & SDVOSB" in s.sent_body                         # the branded footer
    assert (s.lane, s.approved_by, s.approved_kind, draft(did).state) == (True, "grok-test", "lane", "sent")
    with engine.connect() as c:
        a = c.execute(select(audit_log).where(audit_log.c.method == "SEND")).one()
        ev = [(e.event, e.actor) for e in c.execute(select(draft_send_events).order_by(draft_send_events.c.id))]
        note = c.execute(select(outreach_messages.c.summary)).scalar()
    assert (a.actor, a.actor_kind, a.notice_id, a.path) == ("grok-test", "bot", "N1", f"/drafts/{did}/small-reply")
    assert a.request["to"] == ["co@va.gov"] and a.request["draft_id"] == did and a.request["contract"] == "N1"
    assert a.request["text_sha256"] == send_worker.text_hash(s.sent_body) and a.at
    assert ev == [("lane_queued", "grok-test"), ("lane_sent", "scanner")] and "without approval" in note


def test_a_refused_one_waits_for_julio_with_every_reason(client, julio):
    did = setup(body=BODY.replace("Got the answer", "We will ship 40 units by Friday"))
    r = ask(client, did).json()
    assert r["goes_to"] == "julio" and r["queued"] is False
    assert {"quantity", "delivery", "promise", "asks_date"} <= {x["code"] for x in r["reasons"]}
    assert draft(did).state == "ready" and sends() == []
    item = client.get("/drafts/send-queue", headers=julio).json()["ready"][0]
    assert item["lane_reasons"] == r["reasons"] and item["cannot_send"] is None
    # He can still approve it.
    assert client.post(f"/drafts/{did}/approve-send", headers=julio, json={"hash": item["hash"]}).status_code == 200


def test_asked_if_we_are_ai_is_never_sent_and_is_urgent_for_julio(client, julio):
    did = setup()
    with engine.begin() as c:
        c.execute(update(inbound_emails).values(body="Thanks. Am I talking to a real person?"))
    r = ask(client, did).json()
    assert r["goes_to"] == "julio" and r["urgent"] is True and r["reasons"][0]["code"] == "asked_if_ai"
    assert client.get("/drafts/send-queue", headers=julio).json()["ready"][0]["urgent"] is True


def test_only_a_bot_asks_and_only_while_sending_is_on(client, julio, monkeypatch):
    did = setup()
    assert ask(client, did, julio).status_code == 403
    client.put("/send/switch", headers=julio, json={"on": False})
    assert ask(client, did).status_code == 409
    client.put("/send/switch", headers=julio, json={"on": True})
    monkeypatch.setattr(settings, "send_mode", "off")
    assert ask(client, did).status_code == 409 and sends() == []
    monkeypatch.setattr(settings, "send_mode", "live")
    monkeypatch.setattr(settings, "send_footer_file", "/nonexistent.html")
    assert [x["code"] for x in ask(client, did).json()["reasons"]] == ["no_footer"]
    with engine.begin() as c:
        c.execute(update(contract_drafts).values(state="draft"))
    assert ask(client, did).status_code == 409


def test_sending_is_off_by_default():
    import os
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if not k.startswith("SCANNER_SEND")}
    out = subprocess.run([sys.executable, "-c", "from scanner.config import Settings as S; s = S(); "
                          "print(s.send_mode, s.send_digest_time, repr(s.send_classifier))"],
                         env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["off", "18:00", "''"]


def test_switch_off_holds_a_queued_one_and_julio_can_undo_it(client, julio):
    did = setup()
    ask(client, did)
    client.put("/send/switch", headers=julio, json={"on": False})
    g = google()
    assert send_worker.tick(now=LATER, gmail=g.client()) == [] and sends()[0].state == "queued"
    client.put("/send/switch", headers=julio, json={"on": True})
    assert client.post(f"/drafts/{did}/undo-send", headers=BOT).status_code == 403
    assert client.post(f"/drafts/{did}/undo-send", headers=julio).status_code == 200
    assert draft(did).state == "ready" and send_worker.tick(now=LATER, gmail=g.client()) == []
    # The bot can't just ask again: he took it back.
    assert [x["code"] for x in ask(client, did).json()["reasons"]] == ["taken_back"]


def test_an_edit_takes_it_out_of_the_queue(client, julio):
    did = setup()
    ask(client, did)
    r = client.patch(f"/drafts/{did}", headers=BOT, json={"body": BODY.replace("Got", "I got")})
    assert r.status_code == 200 and r.json()["state"] == "ready" and sends()[0].state == "cleared"
    assert send_worker.tick(now=LATER, gmail=google().client()) == []


@pytest.mark.parametrize("change,code", [
    (lambda c: c.execute(update(contract_work_records).values(team_owner="bid-writer")), "not_owner"),
    (lambda c: c.execute(update(inbound_emails).values(body="Is this a bot?")), "asked_if_ai"),
    (lambda c: c.execute(update(feedback).values(label="maybe")), "not_working"),
    (lambda c: c.execute(update(opportunities).values(version=2)), "check"),
    (lambda c: c.execute(update(contract_drafts).values(body=BODY + " Also this.")), "check"),
])
def test_everything_is_checked_again_right_before_it_goes(client, julio, change, code):
    did = setup()
    assert ask(client, did).json()["queued"]
    with engine.begin() as c:
        change(c)
    g = google()
    out = send_worker.tick(now=LATER, gmail=g.client())
    assert out[0]["state"] == "returned" and g.sent == []
    d = draft(did)
    assert d.state == "ready" and code in [r["code"] for r in d.lane_reasons]


@pytest.mark.parametrize("msgs,code", [
    ([msg(50, BOX, "<us@pardodigital.com>"), msg(3)], "we_wrote_first"),
    ([msg(4), msg(2, mid="<newer@va.gov>")], "newer_email"),
    ([msg(4), msg(3, "cor@va.gov", "<cor@va.gov>")], "newer_email"),
    ([msg(3, "someone@else.com")], "we_wrote_first"),
    ([msg(3), msg(1, "Paola <paola@pardodigital.com>", "<p@pardodigital.com>")], "other_bot"),
    ([msg(3, snippet="Are you a real person?")], "asked_if_ai"),
    ([msg(3), msg(0.5, mid="<again@va.gov>")], "check"),                 # wrote again after it was ready
])
def test_gmail_has_the_last_word_on_the_thread(client, julio, msgs, code):
    did = setup()
    assert ask(client, did).json()["queued"]
    g = google(*msgs)
    assert send_worker.tick(now=LATER, gmail=g.client())[0]["state"] == "returned" and g.sent == []
    assert code in [r["code"] for r in draft(did).lane_reasons], draft(did).lane_reasons


def test_no_footer_or_a_gmail_refusal_goes_to_julio_and_an_unclear_one_is_never_retried(client, julio, monkeypatch):
    did = setup()
    ask(client, did)
    g = google(send_status=(400,))
    assert send_worker.tick(now=LATER, gmail=g.client())[0]["state"] == "returned"
    assert draft(did).state == "ready" and draft(did).lane_reasons[0]["code"] == "send_failed"
    d2 = setup("N2", "18c0bbbb", "<n2@va.gov>", "two@va.gov", body=BODY.replace("Got the answer", "Thanks for the note"))
    assert ask(client, d2).json()["queued"], draft(d2).lane_reasons
    monkeypatch.setattr(settings, "send_footer_file", "/nonexistent.html")
    g2 = google(msg(3, "two@va.gov", "<n2@va.gov>"))
    assert send_worker.tick(now=LATER, gmail=g2.client())[0]["state"] == "returned" and g2.sent == []
    assert "footer" in draft(d2).lane_reasons[0]["reason"]


def test_an_unclear_answer_from_gmail_is_not_offered_again(client, julio):
    did = setup()
    ask(client, did)
    g = google(send_exc=httpx.ReadTimeout("slow"))
    assert send_worker.tick(now=LATER, gmail=g.client())[0]["state"] == "failed" and len(g.sent) == 1
    assert draft(did).state == "send_failed" and "Sent folder" in draft(did).needs_work


def test_one_email_per_contact_per_day_across_contracts(client, julio):
    first = setup()
    second = setup("N2", "18c0bbbb", "<n2@va.gov>", body=BODY.replace("Got the answer", "That helps").replace("N1", "N2"))
    assert ask(client, first).json()["queued"]
    r = ask(client, second).json()
    assert r["goes_to"] == "julio" and "across all contracts" in r["reasons"][0]["reason"]
    # Two that got queued anyway: the first goes, the second goes to Julio.
    with engine.begin() as c:
        c.execute(update(contract_drafts).where(contract_drafts.c.id == second).values(state="small_reply"))
        row = c.execute(select(contract_drafts).where(contract_drafts.c.id == second)).one()
        c.execute(insert(draft_sends).values(
            draft_id=second, notice_id="N2", send_key="k2", state="queued", dry_run=False, notice_version=1,
            content_hash=send_approve.hash_of(c, row), recipients={"to": ["co@va.gov"], "cc": []}, approved_by="grok-test",
            approved_kind="lane", lane=True, approved_at=NOON, send_after=NOON + timedelta(minutes=10), attempts=0))
    g = google()
    assert [o["state"] for o in send_worker.tick(now=LATER, gmail=g.client())] == ["sent", "returned"] and len(g.sent) == 1
    # Julio can still send that second one himself the same day.
    item = client.get("/drafts/send-queue", headers=julio).json()["ready"][0]
    assert item["id"] == second and item["cannot_send"] is None
    assert client.post(f"/drafts/{second}/approve-send", headers=julio,
                       json={"hash": item["hash"], "send_now": True}).status_code == 200
    g2 = google(msg(3, mid="<n2@va.gov>"))
    assert send_worker.tick(now=LATER, gmail=g2.client())[0]["state"] == "sent"


# ------------------------------------------------- the Brief and the digest ---

SIX = NOON + timedelta(hours=6)


def went_out(client):
    did = setup()
    assert ask(client, did).json()["queued"]
    assert send_worker.tick(now=LATER, gmail=google().client())[0]["state"] == "sent"
    return did


def digest_row():
    with engine.connect() as c:
        return c.execute(select(send_digests)).first()


def test_brief_lists_the_exact_text(client, julio):
    assert client.get("/send/small-replies", headers=julio).json()["count"] == 0
    did = went_out(client)
    got = client.get("/send/small-replies", headers=julio, params={"days": 2}).json()
    x = got["items"][0]
    assert got["count"] == 1 and got["digest_to"] == BOX and got["digest"] is None
    assert (x["draft_id"], x["sent_by"], x["to"], x["cc"], x["subject"]) == \
        (did, "grok-test", ["co@va.gov"], ["paola@pardodigital.com"], "Re: SOL-N1 question")
    assert x["body"] == sends()[0].sent_body and x["solicitation_number"] == "SOL-N1"
    yesterday = (NOON.astimezone(send_approve.ET) - timedelta(days=1)).date().isoformat()
    assert client.get("/send/small-replies", headers=julio, params={"day": yesterday}).json()["count"] == 0
    assert client.get("/send/small-replies", headers=julio, params={"day": "soon"}).status_code == 422
    assert client.get("/send/small-replies").status_code == 200 and \
        TestClient(api_mod.app, base_url=ORIGIN).get("/send/small-replies").status_code == 401


def test_an_approved_email_is_not_in_the_list(client, julio):
    did = setup()
    item = client.get("/drafts/send-queue", headers=julio).json()["ready"][0]
    client.post(f"/drafts/{did}/approve-send", headers=julio, json={"hash": item["hash"], "send_now": True})
    assert send_worker.tick(now=LATER, gmail=google().client())[0]["state"] == "sent"
    assert client.get("/send/small-replies", headers=julio).json()["count"] == 0
    assert send_digest.tick(now=SIX, gmail=google().client())["state"] == "skipped"


def test_digest_goes_to_julio_once_a_day_with_the_exact_text(client, julio):
    went_out(client)
    g = google()
    assert send_digest.tick(now=SIX - timedelta(minutes=1), gmail=g.client()) is None and digest_row() is None
    assert send_digest.tick(now=SIX, gmail=g.client()) == {
        "day": NOON.astimezone(send_approve.ET).date().isoformat(), "state": "sent", "count": 1}
    m = email.message_from_bytes(g.sent[0].content)
    assert (m["From"], m["To"], m["Cc"], m["Bcc"]) == (BOX, BOX, None, None) and "1 small reply" in m["Subject"]
    text = m.get_payload(decode=True).decode()
    assert sends()[0].sent_body in text.replace("\r\n", "\n") and "To: co@va.gov" in text and "Subject: Re: SOL-N1 question" in text
    assert "Cc: paola@pardodigital.com" in text and "grok-test" in text
    # Not again that day, whatever restarts.
    assert send_digest.tick(now=SIX + timedelta(minutes=1), gmail=g.client()) is None
    assert send_digest.tick(now=SIX + timedelta(hours=3), gmail=g.client()) is None and len(g.sent) == 1
    # Tomorrow doesn't list it twice: nothing new, so no email.
    assert send_digest.tick(now=SIX + timedelta(days=1), gmail=g.client())["state"] == "skipped" and len(g.sent) == 1
    assert client.get("/send/small-replies", headers=julio).json()["digest"]["state"] == "sent"


def test_digest_recipient_is_not_a_setting(client, julio, monkeypatch):
    went_out(client)
    assert send_digest.DIGEST_TO == BOX
    assert not [k for k in vars(settings) if "digest" in k and ("to" in k.split("_") or "recipient" in k)]
    # The wrong mailbox or Google account sends nothing.
    g = google(address="someone@pardodigital.com")
    assert send_digest.tick(now=SIX, gmail=g.client())["state"] == "failed" and g.sent == []


def test_digest_catches_up_on_one_sent_after_it(client, julio):
    assert send_digest.tick(now=SIX, gmail=google().client())["state"] == "skipped"
    went_out(client)
    with engine.begin() as c:
        c.execute(update(draft_sends).values(finished_at=SIX + timedelta(hours=1)))
    g = google()
    assert send_digest.tick(now=SIX + timedelta(hours=2), gmail=g.client()) is None
    assert send_digest.tick(now=SIX + timedelta(days=1), gmail=g.client())["count"] == 1 and len(g.sent) == 1


def test_digest_obeys_the_mode_and_the_switch(client, julio, monkeypatch):
    went_out(client)
    g = google()
    monkeypatch.setattr(settings, "send_mode", "off")
    assert send_digest.tick(now=SIX, gmail=g.client()) is None and digest_row() is None
    monkeypatch.setattr(settings, "send_mode", "live")
    client.put("/send/switch", headers=julio, json={"on": False})
    assert send_digest.tick(now=SIX, gmail=g.client()) is None and digest_row() is None and g.sent == []
    client.put("/send/switch", headers=julio, json={"on": True})
    assert send_digest.tick(now=SIX + timedelta(minutes=5), gmail=g.client())["state"] == "sent"


def test_dry_run_checks_lists_and_builds_the_digest_but_sends_nothing(client, julio, monkeypatch):
    monkeypatch.setattr(settings, "send_mode", "dry_run")
    did = setup()
    r = ask(client, did).json()
    assert r["dry_run"] is True and r["state"] == "ready" and ask(client, did).status_code == 409
    g = google()
    assert send_worker.tick(now=LATER, gmail=g.client())[0]["why"] is None and draft(did).state == "ready"
    x = client.get("/send/small-replies", headers=julio).json()["items"][0]
    assert x["dry_run"] is True and x["body"].startswith(BODY)
    assert send_digest.tick(now=SIX, gmail=g.client())["state"] == "dry_run" and g.sent == []
    assert BODY in digest_row().body and digest_row().subject.startswith("Dry run")
    with engine.connect() as c:
        assert c.execute(select(audit_log).where(audit_log.c.method == "SEND")).first() is None


def test_dry_run_says_what_would_have_gone_to_julio(client, julio, monkeypatch):
    monkeypatch.setattr(settings, "send_mode", "dry_run")
    did = setup()
    ask(client, did)
    out = send_worker.tick(now=LATER, gmail=google(msg(3, snippet="Is this a bot?")).client())
    assert out[0]["state"] == "dry_run" and "would have gone to Julio" in sends()[0].result
    assert draft(did).state == "ready" and draft(did).lane_reasons[0]["code"] == "asked_if_ai"
    assert client.get("/send/small-replies", headers=julio).json()["count"] == 0


def test_digest_retries_a_clear_failure_with_a_pause_and_not_an_unclear_one(client, julio):
    went_out(client)
    bad = google(send_status=(400,))
    assert send_digest.tick(now=SIX, gmail=bad.client())["state"] == "failed"
    assert send_digest.tick(now=SIX + timedelta(minutes=5), gmail=bad.client()) is None
    slow = google(send_exc=httpx.ReadTimeout("slow"))
    assert send_digest.tick(now=SIX + timedelta(minutes=10), gmail=slow.client())["state"] == "unclear"
    assert send_digest.tick(now=SIX + timedelta(hours=2), gmail=google().client()) is None
    # Tomorrow's lists them again, so he never misses one.
    assert send_digest.tick(now=SIX + timedelta(days=1), gmail=google().client())["count"] == 1


def test_digest_time_setting(monkeypatch):
    for raw, want in (("17:30", (17, 30)), ("nonsense", (18, 0)), ("25:00", (18, 0)), ("7", (18, 0))):
        monkeypatch.setattr(settings, "send_digest_time", raw)
        assert send_digest._digest_time() == want


def test_the_worker_runs_the_digest(monkeypatch, capsys):
    monkeypatch.setattr(send_digest, "tick", lambda: {"day": "2027-01-04", "state": "sent", "count": 2})
    scheduler.send_digest_tick()
    assert "small-reply digest" in capsys.readouterr().out
    monkeypatch.setattr(send_digest, "tick", lambda: 1 / 0)
    scheduler.send_digest_tick()                        # a failure never stops the worker


def test_screens_show_reasons_send_now_and_the_brief_list():
    from pathlib import Path
    js = Path(__file__).resolve().parent.parent / "scanner" / "static" / "js" / "views"
    queue, brief = (js / "sendqueue.js").read_text(), (js / "brief.js").read_text()
    assert "lane_reasons" in queue and "x.flags" in queue and "send_now: true" in queue and "x.urgent" in queue
    assert '"/send/small-replies"' in brief and "smallReplies(small)" in brief
    assert credentials and settings
