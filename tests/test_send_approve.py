"""One-approval sending, part 1 (Dec 30): the ready check, who approves, what an
approval locks, Undo, the switch and the stop list. Nothing here talks to Gmail."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from conftest import BOT_TOKEN, OWNER_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import credentials, mailbox_drafts, send_approve, send_rules
from scanner.config import settings
from scanner.db import (
    action_files, action_items, as_utc, contract_drafts, draft_send_events, draft_sends, engine, feedback,
    metadata, opportunities, outreach_contacts, outreach_messages, utcnow,
)

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
BOX = "julio@pardodigital.com"
GOOD = {"kind": "email", "to_addrs": ["co@va.gov"], "subject": "Question on SOL-N1",
        "body": "Hello Ms. Lee,\n\nIs Aruba or equal acceptable on SOL-N1?\n\nThanks,\nJulio"}


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    for k, v in (("drafts_mailbox", BOX), ("draft_mailboxes", ""), ("drafts_default_person", "julio"),
                 ("send_mode", "dry_run"), ("send_classifier", ""),
                 ("send_hold_minutes", 10), ("send_hours", "8-17"), ("send_daily_cap", 25),
                 ("send_expire_hours", 72.0), ("ready_check", "full")):
        monkeypatch.setattr(settings, k, v)
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        yield c


@pytest.fixture
def julio(client):
    """Julio's own dashboard login (a session cookie), not a token."""
    assert client.post("/auth/login", json={"username": "julio", "password": TEST_PASSWORD},
                       headers={"Origin": ORIGIN}).status_code == 200
    return {"Origin": ORIGIN}


def bot(name):
    return {"Authorization": f"Bearer {credentials.create(name)}"}


def add_notice(nid="N1", **kw):
    now = utcnow()
    row = {"notice_id": nid, "sam_notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": "Switches",
           "department": "VETERANS AFFAIRS", "posted_at": now - timedelta(days=1), "type": "Solicitation",
           "response_deadline": now + timedelta(days=10), "active": "Yes", "source": "bulk_csv",
           "contact_email": "co@va.gov", "first_seen_at": now - timedelta(days=1), "updated_at": now, "version": 1}
    row.update(kw)
    with engine.begin() as c:
        c.execute(insert(opportunities).values(**row))


def ready_draft(client, headers=BOT, **over):
    add_notice() if not _has("N1") else None
    r = client.post("/opportunities/N1/drafts", headers=headers, json={**GOOD, **over, "ready": True})
    assert r.status_code == 200, r.text
    return r.json()


def _has(nid):
    with engine.connect() as c:
        return c.execute(select(opportunities.c.notice_id).where(opportunities.c.notice_id == nid)).first()


def shown(client, draft_id, headers):
    q = client.get("/drafts/send-queue", headers=headers).json()
    return next(i for i in q["ready"] if i["id"] == draft_id)


def approve(client, draft_id, headers):
    item = shown(client, draft_id, headers)
    return client.post(f"/drafts/{draft_id}/approve-send", headers=headers, json={"hash": item["hash"]})


# ------------------------------------------------------------ ready check ---

def test_ready_check_refuses_ai_habits_and_unchecked_facts(client):
    add_notice()
    cases = [
        ({"body": "Hello Ms. Lee \u2014 is Aruba acceptable on SOL-N1?"}, "em dash"),
        ({"body": "Hello Ms. Lee, I wanted to reach out about SOL-N1."}, "banned list"),
        ({"body": "Hello Ms. Lee, I\u2019d love to bid SOL-N1."}, "I'd love to"),
        ({"body": "Hi. Honestly, is SOL-N1 still open?"}, "opens a sentence"),
        ({"subject": "Question"}, "put SOL-N1 in the subject"),
        ({"to_addrs": ["someone@else.com"]}, "isn't a contact on file"),
        ({"body": "Hello Ms. Lee, our price on SOL-N1 is $1,250.00."}, "isn't a written quote"),
        ({"body": "Hello Ms. Lee, " + "word " * 130}, "first email of"),
    ]
    for over, want in cases:
        r = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, **over, "ready": True})
        assert r.status_code == 422 and want in r.json()["detail"], (over, r.text)
    # A question to the CO isn't a cold email; a team address is always on file.
    ok = client.post("/opportunities/N1/drafts", headers=BOT, json={
        **GOOD, "kind": "question", "cc_addrs": ["paola@pardodigital.com"], "body": "Hello Ms. Lee, " + "word " * 130,
        "ready": True})
    assert ok.status_code == 200 and ok.json()["state"] == "ready"
    assert ok.json()["ready_by"] == "grok-test" and ok.json()["ready_at"]


def test_prices_must_come_from_a_written_quote(client):
    add_notice()
    now = utcnow()
    body = {**GOOD, "kind": "question", "body": "Hello Ms. Lee, the switches on SOL-N1 come to $1,250.00 total.",
            "ready": True}
    assert client.post("/opportunities/N1/drafts", headers=BOT, json=body).status_code == 422
    with engine.begin() as c:
        c.execute(insert(outreach_contacts).values(notice_id="N1", company="Acme", email="sales@acme.com",
                                                   role="Supplier", status="Quoted", quote_cents=125000,
                                                   created_at=now, updated_at=now))
    assert client.post("/opportunities/N1/drafts", headers=BOT, json=body).status_code == 200


def test_signature_is_stripped_and_does_not_trip_the_dash_check():
    body = "Hello Ms. Lee,\n\nIs Aruba fine?\n\nThanks,\nJulio\n-- \nJulio Pardo | Owner\nPardo Digital LLC\n(404) 555-0100"
    assert send_rules.strip_signature(body) == "Hello Ms. Lee,\n\nIs Aruba fine?\n\nThanks,\nJulio"
    assert send_rules.style_problem({"kind": "question", "subject": "SOL-N1", "body": body}) is None


def test_refused_ready_on_an_edit_shows_why_and_basic_mode_skips_the_new_checks(client, monkeypatch):
    add_notice()
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "body": "Hi \u2014 there, SOL-N1"}).json()
    r = client.patch(f"/drafts/{d['id']}", headers=BOT, json={"ready": True})
    assert r.status_code == 422
    rows = client.get("/opportunities/N1/drafts", headers=BOT).json()["items"]
    assert rows[0]["state"] == "draft" and "em dash" in rows[0]["needs_work"]
    monkeypatch.setattr(settings, "ready_check", "basic")
    assert client.patch(f"/drafts/{d['id']}", headers=BOT, json={"ready": True}).json()["state"] == "ready"
    assert client.get("/opportunities/N1/drafts", headers=BOT).json()["items"][0]["needs_work"] is None


# --------------------------------------------------------------- approval ---

def said(quote="Send it to Ms. Lee now.", ago=timedelta(minutes=5)):
    return {"quote": quote, "at": (utcnow() - ago).isoformat()}


def test_only_julio_approves_by_himself(client, julio):
    d = ready_draft(client)
    item = shown(client, d["id"], julio)
    # No other bot, owner token or lookalike, with or without Julio's instruction.
    for who in (BOT, OWNER, bot("bid-writer"), bot("partner-finder"), bot("geoffrey-2")):
        for extra in ({}, {"julio_instruction": said()}):
            r = client.post(f"/drafts/{d['id']}/approve-send", headers=who, json={"hash": item["hash"], **extra})
            assert r.status_code == 403, (who, r.text)
    r = approve(client, d["id"], julio)
    assert r.status_code == 200 and r.json()["dry_run"] is True and r.json()["approved_by"] == "Julio"
    with engine.connect() as c:
        s = c.execute(select(draft_sends)).one()
        ev = c.execute(select(draft_send_events)).one()
    assert (s.approved_by, s.approved_kind, s.on_behalf_of, s.state, s.dry_run) == ("julio", "human", None, "queued", True)
    assert not s.lane and not s.send_now and s.instruction_quote is None
    assert ev.event == "approved_dry_run" and ev.detail["wrote"] == "grok-test" and ev.rule_version.startswith("rules")
    # Dry run: the draft stays ready, so the 4 AM drop still takes it.
    with engine.connect() as c:
        assert [r.id for r in mailbox_drafts.due_drafts(c)] == [d["id"]]
    # A second dry-run approval of the same text is refused.
    assert approve(client, d["id"], julio).status_code == 409


def test_geoffrey_approves_only_with_julios_instruction(client, julio):
    geo = bot("geoffrey")
    d = ready_draft(client, headers=geo)            # his own draft is fine: it's Julio's word that counts
    h = shown(client, d["id"], geo)["hash"]
    url = f"/drafts/{d['id']}/approve-send"
    tomorrow = (utcnow() + timedelta(days=1)).isoformat()
    for bad, want in ((None, "only on Julio's word"), ({"quote": "  ", "at": said()["at"]}, "quote is empty"),
                      ({"quote": "Send it", "at": "this morning"}, "ISO date-time"),
                      ({"quote": "Send it", "at": tomorrow}, "in the future"),
                      ({"quote": "Send it", "at": "2026-12-01T09:00:00"}, "offset")):
        r = client.post(url, headers=geo, json={"hash": h, **({"julio_instruction": bad} if bad else {})})
        assert r.status_code == 422 and want in r.json()["detail"], (bad, r.text)
    assert client.post(url, headers=geo, json={"hash": h, "julio_instruction": {"quote": "Send it"}}).status_code == 422
    # Same lock as Julio's: the wrong hash is refused.
    assert client.post(url, headers=geo, json={"hash": "0" * 64, "julio_instruction": said()}).status_code == 409
    r = client.post(url, headers=geo, json={"hash": h, "julio_instruction": said()})
    assert r.status_code == 200 and r.json()["approved_by"] == "Geoffrey for Julio"
    with engine.connect() as c:
        s = c.execute(select(draft_sends)).one()
    assert (s.approved_by, s.approved_kind, s.on_behalf_of) == ("geoffrey", "bot", "julio")
    assert s.instruction_quote == "Send it to Ms. Lee now." and as_utc(s.instruction_at) < utcnow()
    ev = client.get(f"/drafts/{d['id']}/send-events", headers=julio).json()["items"][0]
    assert (ev["actor"], ev["actor_name"]) == ("geoffrey", "Geoffrey for Julio")
    assert ev["detail"]["julio_instruction"]["quote"] == "Send it to Ms. Lee now."
    log = next(a for a in client.get("/audit-log", headers=julio).json()["items"]
               if a["event"] == "POST /drafts/{draft_id}/approve-send" and a["status"] == 200)
    assert log["actor"] == "geoffrey" and log["response"]["approved_by"] == "Geoffrey for Julio"
    assert log["request"]["julio_instruction"]["quote"] == "Send it to Ms. Lee now."
    q = client.get("/drafts/send-queue", headers=julio).json()
    assert q["waiting"][0]["approved_by_name"] == "Geoffrey for Julio"


def test_an_edit_clears_geoffreys_approval_too(client, julio, monkeypatch):
    monkeypatch.setattr(settings, "send_mode", "live")
    client.put("/send/switch", headers=julio, json={"on": True})
    geo, d = bot("geoffrey"), ready_draft(client)
    h = shown(client, d["id"], geo)["hash"]
    assert client.post(f"/drafts/{d['id']}/approve-send", headers=geo,
                       json={"hash": h, "julio_instruction": said()}).status_code == 200
    e = client.patch(f"/drafts/{d['id']}", headers=geo, json={"body": GOOD["body"].replace("Aruba", "Cisco")})
    assert e.json()["state"] == "ready"
    with engine.connect() as c:
        assert c.execute(select(draft_sends.c.state)).scalar() == "cleared"
    # Julio's earlier word doesn't carry over: the old hash no longer matches.
    assert client.post(f"/drafts/{d['id']}/approve-send", headers=geo,
                       json={"hash": h, "julio_instruction": said()}).status_code == 409


def test_send_now_skips_the_hold_and_the_hours_and_batch_never_does(client, julio, monkeypatch):
    monkeypatch.setattr(settings, "send_hours", "0-1")
    late = (utcnow() + timedelta(days=(5 - utcnow().weekday()) % 7 + 7)).replace(hour=23, minute=0)  # a Saturday evening
    a, b = ready_draft(client), ready_draft(client, subject="Second on SOL-N1")
    with engine.begin() as c:       # keep the drafts and the notice fresh at that time
        c.execute(update(contract_drafts).values(ready_at=late - timedelta(hours=1)))
        c.execute(update(opportunities).values(response_deadline=late + timedelta(days=5)))
    who = SimpleNamespace(kind="human", name="julio")
    with engine.connect() as c:
        rows = {r.id: send_approve.hash_of(c, r) for r in c.execute(select(contract_drafts))}
    r = send_approve.approve(a["id"], rows[a["id"]], who, now=late, send_now=True)
    assert r["send_after"] == late.isoformat() and r["undo_until"] is None and r["send_now"] is True
    r = send_approve.approve_many([{"id": b["id"], "hash": rows[b["id"]]}], who, now=late)["items"][0]
    assert r["ok"] and datetime.fromisoformat(r["send_after"]) >= late + timedelta(minutes=10) and r["undo_until"]
    # A batch can't ask for it, and Geoffrey can with Julio's word.
    assert client.post("/drafts/send-queue/approve", headers=julio, json={"items": [
        {"id": b["id"], "hash": rows[b["id"]], "send_now": True}]}).status_code == 422
    c3 = ready_draft(client, subject="Third on SOL-N1")
    geo = bot("geoffrey")
    r = client.post(f"/drafts/{c3['id']}/approve-send", headers=geo, json={
        "hash": shown(client, c3["id"], geo)["hash"], "send_now": True, "julio_instruction": said()})
    assert r.status_code == 200 and datetime.fromisoformat(r.json()["send_after"]) <= utcnow()


def test_approval_is_locked_to_what_was_shown(client, julio):
    d = ready_draft(client)
    item = shown(client, d["id"], julio)
    client.patch(f"/drafts/{d['id']}", headers=BOT, json={"body": GOOD["body"].replace("Aruba", "Cisco")})
    r = client.post(f"/drafts/{d['id']}/approve-send", headers=julio, json={"hash": item["hash"]})
    assert r.status_code == 409 and "changed since" in r.json()["detail"]
    assert approve(client, d["id"], julio).status_code == 200


def test_mode_and_switch(client, julio, monkeypatch):
    d = ready_draft(client)
    monkeypatch.setattr(settings, "send_mode", "off")
    assert approve(client, d["id"], julio).status_code == 409
    monkeypatch.setattr(settings, "send_mode", "live")
    r = approve(client, d["id"], julio)
    assert r.status_code == 409 and "switch is off" in r.json()["detail"]
    # Only Julio's own login flips the switch.
    for who in (bot("geoffrey"), OWNER, BOT):
        assert client.put("/send/switch", headers=who, json={"on": True}).status_code == 403
    assert client.put("/send/switch", headers=julio, json={"on": True, "note": "dry run went fine"}).json()["on"]
    r = approve(client, d["id"], julio)
    assert r.status_code == 200 and r.json()["dry_run"] is False
    after = datetime.fromisoformat(r.json()["send_after"])
    assert after >= utcnow() + timedelta(minutes=9)
    local = after.astimezone(send_approve.ZoneInfo(settings.tz))
    assert local.weekday() < 5 and 8 <= local.hour < 17
    rows = client.get("/opportunities/N1/drafts", headers=BOT).json()["items"]
    assert rows[0]["state"] == "approved"
    with engine.connect() as c:   # approved drafts never go to the 4 AM drop as well
        assert mailbox_drafts.due_drafts(c) == []
    assert client.put("/send/switch", headers=julio, json={"on": False}).json()["on"] is False


def test_edit_clears_approval_and_undo_takes_it_back(client, julio, monkeypatch):
    monkeypatch.setattr(settings, "send_mode", "live")
    client.put("/send/switch", headers=julio, json={"on": True})
    d = ready_draft(client)
    assert approve(client, d["id"], julio).status_code == 200
    e = client.patch(f"/drafts/{d['id']}", headers=BOT, json={"subject": "Question on SOL-N1, part two"})
    assert e.status_code == 200 and e.json()["state"] == "ready"
    with engine.connect() as c:
        s = c.execute(select(draft_sends)).one()
    assert s.state == "cleared" and "edit" in s.result
    # Approve again, then Undo: back to ready, and nobody else can Undo.
    assert approve(client, d["id"], julio).status_code == 200
    assert client.post(f"/drafts/{d['id']}/undo-send", headers=BOT).status_code == 403
    u = client.post(f"/drafts/{d['id']}/undo-send", headers=bot("geoffrey"))
    assert u.status_code == 200
    assert client.get("/opportunities/N1/drafts", headers=BOT).json()["items"][0]["state"] == "ready"
    assert client.post(f"/drafts/{d['id']}/undo-send", headers=julio).status_code == 409
    # Skip on an approved draft clears it too.
    assert approve(client, d["id"], julio).status_code == 200
    assert client.post(f"/drafts/{d['id']}/skip", headers=BOT).json()["state"] == "skipped"
    with engine.connect() as c:
        assert {r.state for r in c.execute(select(draft_sends))} == {"cleared", "undone"}


def test_rechecks_at_approval(client, julio, monkeypatch):
    d = ready_draft(client)
    with engine.begin() as c:
        c.execute(update(opportunities).values(amended_at=utcnow() + timedelta(seconds=1)))
    assert "amended" in approve(client, d["id"], julio).json()["detail"]
    with engine.begin() as c:
        c.execute(update(opportunities).values(amended_at=None, sam_cancelled_at=utcnow()))
    assert "cancelled" in approve(client, d["id"], julio).json()["detail"]
    with engine.begin() as c:
        c.execute(update(opportunities).values(sam_cancelled_at=None))
        c.execute(insert(feedback).values(notice_id="N1", profile_id="pardo-digital", label="no_bid",
                                          author="julio", created_at=utcnow()))
    assert "no bid" in approve(client, d["id"], julio).json()["detail"]
    with engine.begin() as c:
        c.execute(feedback.delete())
        c.execute(update(contract_drafts).values(ready_at=utcnow() - timedelta(hours=73)))
    assert "mark it ready again" in approve(client, d["id"], julio).json()["detail"]
    with engine.begin() as c:
        c.execute(update(contract_drafts).values(ready_at=utcnow() - timedelta(hours=1)))
        cid = c.execute(insert(outreach_contacts).values(notice_id="N1", company="VA", email="co@va.gov",
                                                         role="Buyer", status="Replied", created_at=utcnow(),
                                                         updated_at=utcnow())).inserted_primary_key[0]
        c.execute(insert(outreach_messages).values(contact_id=cid, notice_id="N1", sent_at=utcnow(),
                                                   direction="inbound", summary="answered", created_at=utcnow()))
    assert "reply came in" in approve(client, d["id"], julio).json()["detail"]


def test_stop_list(client, julio):
    d = ready_draft(client)
    geo = bot("geoffrey")
    assert client.post("/send/stop-list", headers=BOT, json={"entry": "@va.gov"}).status_code == 403
    r = client.post("/send/stop-list", headers=geo, json={"entry": "@va.gov", "reason": "asked us to use the portal"})
    assert r.status_code == 200
    assert "stop list" in approve(client, d["id"], julio).json()["detail"]
    sid = r.json()["items"][0]["id"]
    assert client.delete(f"/send/stop-list/{sid}", headers=geo).status_code == 403
    assert client.delete(f"/send/stop-list/{sid}", headers=julio).status_code == 200
    assert approve(client, d["id"], julio).status_code == 200


def test_one_a_day_never_blocks_what_julio_approved_but_the_daily_cap_does(client, julio, monkeypatch):
    a, b = ready_draft(client), ready_draft(client, subject="Another on SOL-N1")
    c1 = ready_draft(client, subject="A third on SOL-N1")
    assert approve(client, a["id"], julio).status_code == 200
    assert approve(client, b["id"], julio).status_code == 200          # same person, same contract, same day
    geo = bot("geoffrey")
    assert client.post(f"/drafts/{c1['id']}/approve-send", headers=geo, json={
        "hash": shown(client, c1["id"], geo)["hash"], "julio_instruction": said()}).status_code == 200
    monkeypatch.setattr(settings, "send_daily_cap", 1)
    c2 = ready_draft(client, subject="Team note on SOL-N1", to_addrs=["paola@pardodigital.com"])
    assert "send limit" in approve(client, c2["id"], julio).json()["detail"]


def test_batch_approve_each_stands_alone(client, julio):
    a = ready_draft(client)
    b = ready_draft(client, subject="Team note on SOL-N1", to_addrs=["paola@pardodigital.com"])
    q = client.get("/drafts/send-queue", headers=julio).json()
    hashes = {i["id"]: i["hash"] for i in q["ready"]}
    assert q["mode"] == "dry_run" and q["approvers"] == ["julio"]
    r = client.post("/drafts/send-queue/approve", headers=julio, json={"items": [
        {"id": a["id"], "hash": hashes[a["id"]]}, {"id": b["id"], "hash": "0" * 64}]})
    assert r.status_code == 200
    assert (r.json()["approved"], r.json()["refused"]) == (1, 1)
    assert client.post("/drafts/send-queue/approve", headers=BOT, json={"items": []}).status_code == 403
    # From Geoffrey each item needs Julio's word; one without it doesn't stop the other.
    c1, d1 = ready_draft(client, subject="Two on SOL-N1"), ready_draft(client, subject="Three on SOL-N1")
    geo = bot("geoffrey")
    r2 = client.post("/drafts/send-queue/approve", headers=geo, json={"items": [
        {"id": c1["id"], "hash": shown(client, c1["id"], geo)["hash"]},
        {"id": d1["id"], "hash": shown(client, d1["id"], geo)["hash"], "julio_instruction": said("Send both")}]}).json()
    assert [i["ok"] for i in r2["items"]] == [False, True] and "Julio's word" in r2["items"][0]["reason"]
    assert r2["items"][1]["approved_by"] == "Geoffrey for Julio" and r2["items"][1]["undo_until"]
    day = client.get("/drafts/sends", headers=julio, params={"day": datetime.fromisoformat(
        r.json()["items"][0]["send_after"]).astimezone(send_approve.ET).date().isoformat()}).json()
    assert day["count"] == 2 and day["items"][0]["state"] == "queued"
    assert "send_key" not in day["items"][0]


def test_someone_elses_mailbox_is_not_in_the_queue(client, julio, monkeypatch):
    monkeypatch.setattr(settings, "draft_mailboxes", f"julio={BOX},paola=paola@pardodigital.com")
    add_notice()
    r = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "for_person": "paola", "ready": True})
    assert r.status_code == 200
    assert client.get("/drafts/send-queue", headers=julio).json()["ready"] == []
    assert approve_raw(client, r.json()["id"], julio).status_code == 422


def approve_raw(client, draft_id, headers):
    with engine.connect() as c:
        row = c.execute(select(contract_drafts).where(contract_drafts.c.id == draft_id)).one()
        h = send_approve.hash_of(c, row)
    return client.post(f"/drafts/{draft_id}/approve-send", headers=headers, json={"hash": h})


def test_business_hours():
    tz = send_approve.ZoneInfo("America/New_York")
    mon10 = datetime(2027, 3, 8, 10, 0, tzinfo=tz)     # a Monday with no holiday
    assert send_approve.next_send_time(mon10) == mon10.astimezone(timezone.utc)
    early = datetime(2027, 3, 8, 6, 30, tzinfo=tz)
    assert send_approve.next_send_time(early).astimezone(tz) == datetime(2027, 3, 8, 8, 0, tzinfo=tz)
    fri_late = datetime(2027, 3, 12, 17, 5, tzinfo=tz)
    assert send_approve.next_send_time(fri_late).astimezone(tz) == datetime(2027, 3, 15, 8, 0, tzinfo=tz)
    sat = datetime(2027, 3, 13, 11, 0, tzinfo=tz)
    assert send_approve.next_send_time(sat).astimezone(tz) == datetime(2027, 3, 15, 8, 0, tzinfo=tz)


def test_hash_covers_recipients_text_and_files():
    base = {"notice_id": "N1", "to_addrs": ["a@x.gov"], "cc_addrs": [], "subject": "s", "body": "b"}
    h = send_rules.content_hash(base)
    assert h != send_rules.content_hash({**base, "cc_addrs": ["c@x.gov"]})
    assert h != send_rules.content_hash({**base, "body": "b."})
    assert h != send_rules.content_hash(base, [{"id": 1, "sha256": "aa"}])
    assert send_rules.content_hash(base, [{"id": 1, "sha256": "aa"}]) != \
        send_rules.content_hash(base, [{"id": 1, "sha256": "bb"}])
    assert send_rules.amounts("$1,250.00 and $99") == [Decimal("1250.00"), Decimal("99.00")]


def test_files_can_be_added_to_a_draft_on_an_edit(client, julio):
    """The history row writes the file ids as text; it used to fail on numbers."""
    add_notice()
    now = utcnow()
    with engine.begin() as c:
        aid = c.execute(insert(action_items).values(
            notice_id="N1", action_type="other", title="Files", status="pending", created_by="grok-test",
            created_at=now, updated_at=now)).inserted_primary_key[0]
        fid = c.execute(insert(action_files).values(
            action_id=aid, filename="a.pdf", content_type="application/pdf", size_bytes=3, sha256="aa",
            uploaded_by="grok-test", created_at=now)).inserted_primary_key[0]
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True}).json()
    before = shown(client, d["id"], julio)["hash"]
    r = client.patch(f"/drafts/{d['id']}", headers=BOT, json={"attachment_ids": [fid]})
    assert r.status_code == 200 and r.json()["attachment_ids"] == [fid]
    item = shown(client, d["id"], julio)
    assert item["hash"] != before and [f["code"] for f in item["flags"] if f["code"] == "attachment"]
