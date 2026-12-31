"""One-approval sending, part 2 (Dec 30): the sender. Gmail is a fake transport
here; no test can reach Google or send a real email."""
import email
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from conftest import BOT_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import credentials, send_approve, send_worker
from scanner.config import settings
from scanner.db import (
    contract_drafts, draft_send_events, draft_sends, engine, metadata, opportunities, outreach_contacts,
    outreach_messages, runs, utcnow,
)

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
BOX = "julio@pardodigital.com"
GOOD = {"kind": "question", "to_addrs": ["co@va.gov"], "cc_addrs": ["paola@pardodigital.com"],
        "subject": "Question on SOL-N1",
        "body": "Hello Ms. Lee,\n\nIs Aruba or equal acceptable on SOL-N1?\n\nThanks,\nJulio\n\n"
                "Julio Pardo | Owner\nPardo Digital LLC\n(404) 555-0100"}
FOOTER = '<table><tr><td><b>Julio Pardo</b><br>Pardo Digital LLC &amp; SDVOSB</td></tr></table>'


class FakeGoogle:
    """Answers the token, profile, thread and send calls; records every send."""

    def __init__(self, address=BOX, send_status=(200,), thread=None, send_exc=None):
        self.address, self.statuses, self.thread, self.send_exc = address, list(send_status), thread, send_exc
        self.sent: list[httpx.Request] = []
        self.thread_reads = 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            return httpx.Response(200, json={"access_token": "t"})
        if url.endswith("/users/me/profile"):
            return httpx.Response(200, json={"emailAddress": self.address})
        if "/threads/" in url:
            self.thread_reads += 1
            return httpx.Response(200, json=self.thread) if self.thread else httpx.Response(404)
        if "/messages/send" in url:
            self.sent.append(req)
            if self.send_exc:
                raise self.send_exc
            code = self.statuses.pop(0) if self.statuses else 200
            return httpx.Response(code, json={"id": "m1", "threadId": "t1"} if code == 200 else {})
        if "/drafts" in url:
            raise AssertionError("the sender never makes drafts")
        return httpx.Response(404)

    def client(self):
        return send_worker.GmailSender(client=httpx.Client(transport=httpx.MockTransport(self)))


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch, tmp_path):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    foot = tmp_path / "footer.html"
    foot.write_text(FOOTER, encoding="utf-8")
    for k, v in (("drafts_mailbox", BOX), ("draft_mailboxes", ""), ("drafts_default_person", "julio"),
                 ("gmail_client_id", "cid"), ("gmail_client_secret", "cs"), ("gmail_refresh_token", "rt"),
                 ("send_mode", "live"), ("send_classifier", ""),
                 ("send_hold_minutes", 10), ("send_hours", "8-17"), ("send_daily_cap", 25),
                 ("send_expire_hours", 1000.0), ("ready_check", "full"), ("send_footer_file", str(foot))):
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(send_worker, "RETRY_WAIT", 0)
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


def add_notice(**kw):
    now = utcnow()
    row = {"notice_id": "N1", "sam_notice_id": "N1", "solicitation_number": "SOL-N1", "title": "Switches",
           "posted_at": now - timedelta(days=1), "type": "Solicitation", "response_deadline": now + timedelta(days=30),
           "active": "Yes", "source": "bulk_csv", "contact_email": "co@va.gov", "first_seen_at": now,
           "updated_at": now, "version": 1}
    row.update(kw)
    with engine.begin() as c:
        c.execute(insert(opportunities).values(**row))


def approved(client, julio, **over):
    add_notice()
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, **over, "ready": True})
    assert d.status_code == 200, d.text
    d = d.json()
    item = next(i for i in client.get("/drafts/send-queue", headers=julio).json()["ready"] if i["id"] == d["id"])
    r = client.post(f"/drafts/{d['id']}/approve-send", headers=julio, json={"hash": item["hash"]})
    assert r.status_code == 200, r.text
    return d["id"], send_approve.datetime.fromisoformat(r.json()["send_after"])


def draft(did):
    with engine.connect() as c:
        return c.execute(select(contract_drafts).where(contract_drafts.c.id == did)).one()


def send_row():
    with engine.connect() as c:
        return c.execute(select(draft_sends).order_by(draft_sends.c.id.desc())).first()


def parsed(req: httpx.Request):
    raw = req.content
    if b"multipart/related" in req.headers.get("content-type", "").encode():
        raw = raw.split(b"Content-Type: message/rfc822\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
    return email.message_from_bytes(raw)


def test_nothing_goes_before_the_undo_hold_ends_then_it_sends(client, julio):
    did, after = approved(client, julio)
    g = FakeGoogle()
    assert send_worker.tick(now=after - timedelta(minutes=1), gmail=g.client()) == []
    out = send_worker.tick(now=after, gmail=g.client())
    assert out == [{"id": send_row().id, "state": "sent"}] and len(g.sent) == 1
    msg = parsed(g.sent[0])
    assert msg["From"] == BOX and msg["To"] == "co@va.gov" and msg["Cc"] == "paola@pardodigital.com"
    assert msg["X-PD-Send-Key"].startswith(f"pd-{did}-")
    plain = next(p for p in msg.walk() if p.get_content_type() == "text/plain").get_payload(decode=True).decode()
    html_part = next(p for p in msg.walk() if p.get_content_type() == "text/html").get_payload(decode=True).decode()
    assert "(404) 555-0100" not in plain and plain.count("Julio Pardo") == 1      # typed signature gone, footer in
    assert "Pardo Digital LLC & SDVOSB" in plain and FOOTER in html_part
    s, d = send_row(), draft(did)
    assert (s.state, s.gmail_message_id, s.gmail_thread_id, s.attempts) == ("sent", "m1", "t1", 1)
    assert d.state == "sent"
    with engine.connect() as c:
        assert [e.event for e in c.execute(select(draft_send_events).order_by(draft_send_events.c.id))] == \
            ["approved", "sent"]
    # It never goes twice.
    assert send_worker.tick(now=after + timedelta(minutes=5), gmail=g.client()) == [] and len(g.sent) == 1
    # The day it went out (finished_at, the real clock), not send_after: after 5 PM ET or on a
    # weekend/holiday, send_after is the next business morning, which is a different day.
    went_out = send_approve.as_utc(s.finished_at).astimezone(send_approve.ET).date().isoformat()
    day = client.get("/drafts/sends", headers=julio, params={"day": went_out}).json()
    assert day["by_state"] == {"sent": 1}


def test_one_retry_on_a_clear_temporary_error(client, julio):
    _, after = approved(client, julio)
    g = FakeGoogle(send_status=(503, 200))
    assert send_worker.tick(now=after, gmail=g.client())[0]["state"] == "sent" and len(g.sent) == 2
    g2 = FakeGoogle(send_status=(503, 503))
    with engine.begin() as c:
        c.execute(update(draft_sends).values(state="queued", gmail_message_id=None))
        c.execute(update(contract_drafts).values(state="approved"))
    assert send_worker.tick(now=after, gmail=g2.client())[0]["state"] == "failed" and len(g2.sent) == 2


def test_an_unclear_answer_is_never_retried(client, julio):
    did, after = approved(client, julio)
    g = FakeGoogle(send_exc=httpx.ReadTimeout("slow"))
    out = send_worker.tick(now=after, gmail=g.client())
    assert out[0]["state"] == "failed" and len(g.sent) == 1
    assert "check julio@'s Sent folder" in send_row().result
    assert draft(did).state == "send_failed"


def test_sent_back_when_the_notice_changes_after_approval(client, julio):
    did, after = approved(client, julio)
    with engine.begin() as c:
        c.execute(update(opportunities).values(version=2, amended_at=utcnow() + timedelta(seconds=5)))
    g = FakeGoogle()
    out = send_worker.tick(now=after, gmail=g.client())
    assert out[0]["state"] == "returned" and g.sent == []
    d = draft(did)
    assert d.state == "draft" and d.needs_work.startswith("sent back: the notice was amended")


def test_edit_after_approval_never_sends_the_old_text(client, julio):
    did, after = approved(client, julio)
    # Bypass the API (which clears the approval) to prove the sender checks the hash itself.
    with engine.begin() as c:
        c.execute(update(contract_drafts).where(contract_drafts.c.id == did).values(body=GOOD["body"] + " Also, X."))
    g = FakeGoogle()
    assert send_worker.tick(now=after, gmail=g.client())[0]["why"] == "the draft changed after it was approved"
    assert g.sent == []


def test_reply_lands_in_its_thread_and_waits_if_someone_wrote_back(client, julio):
    now_ms = int((utcnow() - timedelta(days=1)).timestamp() * 1000)
    thread = {"messages": [{"internalDate": str(now_ms), "payload": {"headers": [
        {"name": "From", "value": "Ms. Lee <co@va.gov>"}, {"name": "Subject", "value": "SOL-N1 question"},
        {"name": "Message-ID", "value": "<abc@va.gov>"}]}}]}
    _, after = approved(client, julio, gmail_thread_id="18c0ffee", reply_to_message_id="<abc@va.gov>",
                        subject="Re: SOL-N1 question")
    g = FakeGoogle(thread=thread)
    assert send_worker.tick(now=after, gmail=g.client())[0]["state"] == "sent"
    req = g.sent[0]
    assert "uploadType=multipart" in str(req.url) and b'"threadId": "18c0ffee"' in req.content
    msg = parsed(req)
    assert msg["In-Reply-To"] == "<abc@va.gov>" and msg["Subject"] == "Re: SOL-N1 question"
    # Same thread, but Ms. Lee wrote again after it was marked ready: sent back.
    later = int((utcnow() + timedelta(minutes=1)).timestamp() * 1000)
    thread["messages"].append({"internalDate": str(later), "payload": {"headers": [
        {"name": "From", "value": "co@va.gov"}, {"name": "Message-ID", "value": "<def@va.gov>"}]}})
    _, after2 = approved_again(client, julio, subject="Re: SOL-N1 question, one more")
    out = send_worker.tick(now=max(after, after2), gmail=FakeGoogle(thread=thread).client())
    assert out and out[0]["state"] == "returned" and "reply came in" in out[0]["why"]


def approved_again(client, julio, **over):
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={
        **GOOD, "to_addrs": ["paola@pardodigital.com"], "cc_addrs": [], "gmail_thread_id": "18c0ffee",
        "reply_to_message_id": "<abc@va.gov>", **over, "ready": True}).json()
    item = next(i for i in client.get("/drafts/send-queue", headers=julio).json()["ready"] if i["id"] == d["id"])
    r = client.post(f"/drafts/{d['id']}/approve-send", headers=julio, json={"hash": item["hash"]})
    assert r.status_code == 200, r.text
    return d["id"], send_approve.datetime.fromisoformat(r.json()["send_after"])


def test_switch_off_holds_it_and_no_footer_sends_it_back(client, julio, monkeypatch):
    did, after = approved(client, julio)
    client.put("/send/switch", headers=julio, json={"on": False})
    g = FakeGoogle()
    assert send_worker.tick(now=after, gmail=g.client()) == [] and send_row().state == "queued"
    client.put("/send/switch", headers=julio, json={"on": True})
    monkeypatch.setattr(settings, "send_footer_file", "/nonexistent/footer.html")
    out = send_worker.tick(now=after, gmail=g.client())
    assert out[0]["state"] == "returned" and "footer" in out[0]["why"] and g.sent == []


def test_wrong_google_account_never_sends(client, julio):
    did, after = approved(client, julio)
    g = FakeGoogle(address="someone@pardodigital.com")
    out = send_worker.tick(now=after, gmail=g.client())
    assert out[0]["state"] == "failed" and g.sent == [] and draft(did).state == "send_failed"


def test_dry_run_sends_nothing_and_keeps_the_4am_drop(client, julio, monkeypatch):
    monkeypatch.setattr(settings, "send_mode", "dry_run")
    did, after = approved(client, julio)
    g = FakeGoogle()
    out = send_worker.tick(now=after, gmail=g.client())
    assert out[0]["state"] == "dry_run" and g.sent == []
    s = send_row()
    assert s.result == "would have sent to co@va.gov, paola@pardodigital.com"
    assert draft(did).state == "ready"
    # The daily shadow check logs every ready draft too, once a day.
    res = send_worker.shadow()
    assert res == {"would_send": 1, "would_send_back": 0}
    with engine.connect() as c:
        ev = [e.event for e in c.execute(select(draft_send_events).order_by(draft_send_events.c.id))]
    assert ev == ["approved_dry_run", "dry_run_would_send", "dry_run_shadow"]


def test_shadow_tick_runs_once_a_day_in_dry_run(monkeypatch):
    monkeypatch.setattr(settings, "send_mode", "dry_run")
    tz = send_approve.ZoneInfo(settings.tz)
    five = utcnow().astimezone(tz).replace(hour=5, minute=0)
    assert send_worker.shadow_tick(now=five) == {"would_send": 0, "would_send_back": 0}
    assert send_worker.shadow_tick(now=five + timedelta(minutes=30)) is None
    with engine.connect() as c:
        assert c.execute(select(runs.c.job)).scalars().all() == ["send_shadow"]
    monkeypatch.setattr(settings, "send_mode", "off")
    assert send_worker.tick() == []


def test_a_row_is_claimed_only_once(client, julio):
    approved(client, julio)
    sid = send_row().id
    now = utcnow()
    assert send_worker._claim(sid, now) is True
    assert send_worker._claim(sid, now) is False
    assert send_worker.stuck(now + timedelta(minutes=20))[0]["id"] == sid


def test_outbound_is_logged_on_the_contact(client, julio):
    add_notice()
    with engine.begin() as c:
        c.execute(insert(outreach_contacts).values(notice_id="N1", company="VA", email="co@va.gov", role="Buyer",
                                                   status="Sent", created_at=utcnow(), updated_at=utcnow()))
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True}).json()
    item = next(i for i in client.get("/drafts/send-queue", headers=julio).json()["ready"] if i["id"] == d["id"])
    after = send_approve.datetime.fromisoformat(client.post(
        f"/drafts/{d['id']}/approve-send", headers=julio, json={"hash": item["hash"]}).json()["send_after"])
    send_worker.tick(now=after, gmail=FakeGoogle().client())
    with engine.connect() as c:
        m = c.execute(select(outreach_messages)).one()
    assert m.direction == "outbound" and "Question on SOL-N1" in m.summary


def test_personal_gmail_is_refused(client, julio, monkeypatch):
    add_notice()
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True}).json()
    monkeypatch.setattr(settings, "drafts_mailbox", "someone@gmail.com")
    with engine.connect() as c:
        h = send_approve.hash_of(c, draft(d["id"]))
    r = client.post(f"/drafts/{d['id']}/approve-send", headers=julio, json={"hash": h})
    assert r.status_code == 422 and "personal Gmail" in r.json()["detail"]


def test_send_queue_screen_is_precached_and_shown_on_approvals():
    from pathlib import Path
    static = Path(__file__).resolve().parent.parent / "scanner" / "static"
    files = (static / "sw.js").read_text().split("const FILES = [")[1].split("];")[0]
    assert '"./js/views/sendqueue.js"' in files
    assert 'from "./sendqueue.js"' in (static / "js" / "views" / "approvals.js").read_text()


# ------------------------------------- send now, files, Cc, threading (Dec 30) ---

def at_night():
    """A time outside business hours: the next Sunday, 3 AM Eastern."""
    now = utcnow().astimezone(send_approve.ET)
    return (now + timedelta(days=(6 - now.weekday()) % 7 + 7)).replace(hour=3, minute=0, second=0, microsecond=0)


def test_send_now_goes_out_at_any_hour_and_a_held_one_waits(client, julio):
    from types import SimpleNamespace
    add_notice()
    night = at_night()
    who = SimpleNamespace(kind="human", name="julio")
    ids = [client.post("/opportunities/N1/drafts", headers=BOT, json={
        **GOOD, "subject": f"Question {i} on SOL-N1", "ready": True}).json()["id"] for i in (1, 2)]
    with engine.connect() as c:
        hashes = {r.id: send_approve.hash_of(c, r) for r in c.execute(select(contract_drafts))}
    now_out = send_approve.approve(ids[0], hashes[ids[0]], who, now=night, send_now=True)
    held = send_approve.approve_many([{"id": ids[1], "hash": hashes[ids[1]]}], who, now=night)["items"][0]
    assert now_out["send_after"] == night.astimezone(send_approve.timezone.utc).isoformat() and held["undo_until"]
    g = FakeGoogle()
    assert [o["state"] for o in send_worker.tick(now=night, gmail=g.client())] == ["sent"]
    assert parsed(g.sent[0])["Subject"] == "Question 1 on SOL-N1"
    # Even when its hold was cut short by hand, a held one waits for business hours.
    with engine.begin() as c:
        c.execute(update(draft_sends).where(draft_sends.c.id == held["send_id"]).values(send_after=night))
    out = send_worker.tick(now=night, gmail=g.client())
    assert out[0]["why"] == "outside business hours" and len(g.sent) == 1


def test_geoffrey_for_julio_sends_now_with_a_file_cc_and_thread(client, julio, tmp_path):
    import hashlib
    from scanner.db import action_files, action_items
    add_notice()
    data = b"%PDF-1.4 capability statement"
    path = tmp_path / "statement.pdf"
    path.write_bytes(data)
    now = utcnow()
    with engine.begin() as c:
        aid = c.execute(insert(action_items).values(
            notice_id="N1", action_type="other", title="Files", status="pending", created_by="grok-test",
            created_at=now, updated_at=now)).inserted_primary_key[0]
        fid = c.execute(insert(action_files).values(
            action_id=aid, filename="statement.pdf", content_type="application/pdf; charset=binary", size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(), local_path=str(path), uploaded_by="grok-test",
            created_at=now)).inserted_primary_key[0]
    old = [int((now - timedelta(days=n)).timestamp() * 1000) for n in (3, 2, 1)]

    def m(at, frm, mid, refs=""):
        return {"internalDate": str(at), "payload": {"headers": [
            {"name": "From", "value": frm}, {"name": "Subject", "value": "SOL-N1 question"},
            {"name": "Message-ID", "value": mid}, {"name": "References", "value": refs}]}}
    thread = {"messages": [m(old[0], "co@va.gov", "<a@va.gov>"), m(old[1], "co@va.gov", "<b@va.gov>", "<a@va.gov>"),
                           m(old[2], BOX, "<c@pardodigital.com>", "<a@va.gov> <b@va.gov>")]}
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={
        **GOOD, "subject": "Re: SOL-N1 question", "attachment_ids": [fid], "gmail_thread_id": "18c0ffee",
        "reply_to_message_id": "<b@va.gov>", "ready": True})
    assert d.status_code == 200, d.text
    geo = {"Authorization": f"Bearer {credentials.create('geoffrey')}"}
    item = client.get("/drafts/send-queue", headers=julio).json()["ready"][0]
    assert "attachment" in [f["code"] for f in item["flags"]] and item["files"][0]["filename"] == "statement.pdf"
    r = client.post(f"/drafts/{item['id']}/approve-send", headers=geo, json={
        "hash": item["hash"], "send_now": True,
        "julio_instruction": {"quote": "Send her the statement now", "at": (now - timedelta(minutes=2)).isoformat()}})
    assert r.status_code == 200, r.text
    g = FakeGoogle(thread=thread)
    assert send_worker.tick(now=utcnow(), gmail=g.client())[0]["state"] == "sent"
    req = g.sent[0]
    msg = parsed(req)
    assert b'"threadId": "18c0ffee"' in req.content
    assert msg["Cc"] == "paola@pardodigital.com"
    # It answers the email the draft names, not simply the last one in the thread.
    assert msg["In-Reply-To"] == "<b@va.gov>" and msg["References"].split() == ["<a@va.gov>", "<b@va.gov>"]
    att = [p for p in msg.walk() if p.get_filename()]
    assert [(p.get_filename(), p.get_content_type(), p.get_payload(decode=True)) for p in att] == \
        [("statement.pdf", "application/pdf", data)]
    ev = client.get(f"/drafts/{item['id']}/send-events", headers=julio).json()["items"]
    assert [(e["event"], e["actor_name"]) for e in ev] == [("approved", "Geoffrey for Julio"), ("sent", "Geoffrey for Julio")]


def test_a_crash_mid_send_never_leaves_the_draft_looking_ready_to_go(client, julio, monkeypatch):
    did, after = approved(client, julio)
    monkeypatch.setattr(send_worker, "build_message", lambda *a, **k: 1 / 0)
    assert send_worker.tick(now=after, gmail=FakeGoogle().client())[0]["state"] == "failed"
    assert draft(did).state == "send_failed" and "Sent folder" in draft(did).needs_work
