"""Julio's email rules, section 2 (Dec 30): the flag check on every draft, and the
small replies a bot may send without his OK. This file covers the decision; nothing
here sends anything or talks to Gmail."""
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, inspect, select, text, update

from conftest import BOT_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import credentials, send_approve, send_lane, send_rules
from scanner.config import settings
from scanner.db import (
    contract_drafts, contract_work_records, distributor_lines, draft_send_events, draft_sends, engine, ensure_schema,
    feedback, inbound_emails, metadata, notice_deadlines, opportunities, outreach_contacts, outreach_messages, send_digests, utcnow,
)

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
BOX = "julio@pardodigital.com"
THREAD = "18c0ffee"
THANKS = "Hi Ms. Lee,\n\nGot the answer on SOL-N1, thank you.\n\nThanks,\nJulio"
QUESTION = "Hello Ms. Lee,\n\nOn SOL-N1, does the switch have to be TAA compliant?\n\nThanks,\nJulio"


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    for k, v in (("drafts_mailbox", BOX), ("draft_mailboxes", ""), ("drafts_default_person", "julio"),
                 ("send_mode", "dry_run"), ("send_classifier", ""), ("send_classifier_timeout", 5.0),
                 ("send_hold_minutes", 10), ("send_hours", "0-24"), ("send_daily_cap", 25),
                 ("send_expire_hours", 72.0), ("ready_check", "full")):
        monkeypatch.setattr(settings, k, v)
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        yield c


@pytest.fixture
def julio(client):
    assert client.post("/auth/login", json={"username": "julio", "password": TEST_PASSWORD},
                       headers={"Origin": ORIGIN}).status_code == 200
    return {"Origin": ORIGIN}


def put(table, **vals):
    with engine.begin() as c:
        return c.execute(insert(table).values(**vals)).inserted_primary_key[0]


def contract(nid="N1", owner="grok-test", label="bid", co="co@va.gov", record=True, **opp):
    """A contract we're working: notice, live label, work record owned by the test bot."""
    now = utcnow()
    put(opportunities, **{**dict(
        notice_id=nid, sam_notice_id=nid, solicitation_number=f"SOL-{nid}", title="Network Switch Refresh",
        type="Solicitation", response_deadline=now + timedelta(days=20), active="Yes", source="bulk_csv",
        contact_email=co, first_seen_at=now - timedelta(days=9), updated_at=now, version=1), **opp})
    if label:
        put(feedback, notice_id=nid, profile_id="pardo-digital", label=label, author="julio", created_at=now)
    if record:
        put(contract_work_records, notice_id=nid, team_owner=owner, question_channel="email",
            created_at=now - timedelta(days=5), updated_at=now)
    put(notice_deadlines, notice_id=nid, kind="QUESTIONS", slot="", version=1, at=now + timedelta(days=5),
        confidence="HIGH", source="manual", active=True, status="active", created_at=now)


def wrote(nid="N1", thread=THREAD, mid="<abc@va.gov>", frm="co@va.gov", ago=timedelta(hours=3), body="Yes, that works."):
    put(inbound_emails, notice_id=nid, message_id=mid, gmail_thread_id=thread, from_addr=frm, subject="SOL-N1",
        body=body, received_at=utcnow() - ago, logged_by="grok-test", created_at=utcnow())


def draft(nid="N1", **over):
    now = utcnow()
    return put(contract_drafts, **{**dict(
        notice_id=nid, state="ready", kind="thanks", to_addrs=["co@va.gov"], cc_addrs=[], subject=f"Re: SOL-{nid}",
        body=THANKS.replace("N1", nid), reply_to_message_id="<abc@va.gov>", gmail_thread_id=THREAD,
        created_by="grok-test", content_by="grok-test", ready_by="grok-test", ready_at=now, created_at=now,
        updated_at=now), **over})


def reasons(did, bot="grok-test", **kw):
    with engine.connect() as c:
        row = c.execute(select(contract_drafts).where(contract_drafts.c.id == did)).one()
        return send_lane.decide(c, row, bot, utcnow(), dry_run=kw.pop("dry_run", True), **kw)


def codes(did, **kw):
    return [r["code"] for r in reasons(did, **kw)]


def good():
    contract()
    wrote()
    return draft()


# ------------------------------------------------------------ flag check ---

@pytest.mark.parametrize("line,code", [
    ("Our price is $1,250.00.", "price"), ("The total is 1,250.00 for all.", "price"), ("We gave a 5% discount.", "price"),
    ("El precio es correcto.", "price"),
    ("We have 40 units ready.", "quantity"), ("That is for ten switches.", "quantity"), ("The quantity looks right.", "quantity"),
    ("Delivery is January 5.", "delivery"), ("The lead time is short.", "delivery"), ("La entrega es el lunes.", "delivery"),
    ("We will send it over.", "promise"), ("We\u2019ll have it ready.", "promise"), ("We can deliver that.", "promise"),
    ("I'll get back to you.", "promise"), ("We certainly will.", "promise"), ("Entregaremos todo.", "promise"),
    ("Our teaming partner agrees.", "teaming"), ("The supplier confirmed.", "teaming"), ("TD SYNNEX confirmed it.", "teaming"),
    ("Ingram Micro has it.", "teaming"), ("Acme Cabling is on it.", "teaming"), ("El proveedor confirma.", "teaming"),
    ("We are an SDVOSB.", "certification"), ("We're 8(a) certified.", "certification"), ("We are a small business.", "certification"),
    ("It is a VOSB set-aside.", "certification"), ("We're in a HUBZone.", "certification"), ("We're a WOSB too.", "certification"),
    ("Our past performance is strong.", "certification"), ("We have done similar work.", "certification"),
    ("This answers the RFI.", "rfi"), ("On the sources sought notice, yes.", "rfi"),
    ("Please send it by Friday.", "asks_date"), ("Can you reply by January 5?", "asks_date"),
    ("I need it no later than noon.", "asks_date"), ("Could you answer tomorrow?", "asks_date"),
    ("Please confirm within two days.", "asks_date"), ("Por favor responda antes del viernes.", "asks_date"),
    ("AI wrote this.", "ai_words"), ("This is automated.", "ai_words"), ("A bot sent it.", "ai_words"),
    ("ChatGPT helped.", "ai_words"), ("It uses a language model.", "ai_words"), ("It uses A.I. today.", "ai_words"),
])
def test_flag_check_catches_each_thing_that_goes_to_julio(line, code):
    contract()
    wrote()
    put(outreach_contacts, notice_id="N1", company="Acme Cabling LLC", role="Installer", status="Sent",
        created_at=utcnow(), updated_at=utcnow())
    with engine.connect() as c:
        got = send_rules.flags(c, "N1", {"kind": "thanks", "to_addrs": ["co@va.gov"], "subject": "Re: SOL-N1",
                                         "body": f"Hi Ms. Lee,\n\n{line}\n\nThanks,\nJulio"})
    assert code in [f["code"] for f in got], got
    assert all(f["reason"] and set(f) == {"code", "reason", "urgent"} for f in got)


@pytest.mark.parametrize("body", [
    THANKS, QUESTION,
    "Hi Ms. Lee,\n\nWe got your email on SOL-N1. Thank you for the quick answer.\n\nThanks,\nJulio",
    "Hi Ms. Lee,\n\nOur UEI is ABC123DEF456 and our CAGE is 9XYZ1.\n\nThanks,\nJulio",
    "Hi Ms. Lee,\n\nOur tax ID is 12-3456789 and we're active in SAM.\n\nThanks,\nJulio",
    # "aim", "maintain" and "robotics" aren't AI words, and a typed signature isn't a claim.
    "Hi Ms. Lee,\n\nWe aim to maintain the same contact.\n\nThanks,\nJulio\n\nJulio Pardo | Owner\nPardo Digital LLC, SDVOSB",
])
def test_flag_check_leaves_plain_small_replies_alone(body):
    contract()
    wrote()
    with engine.connect() as c:
        assert send_rules.flags(c, "N1", {"kind": "thanks", "to_addrs": ["co@va.gov"], "body": body,
                                          "subject": "Re: SOL-N1"}) == []


def test_flag_check_on_the_draft_itself_not_its_words():
    contract(title="SDVOSB Set-Aside: 40 Network Switches")
    wrote()
    d = {"kind": "thanks", "to_addrs": ["co@va.gov"], "subject": "Re: SDVOSB Set-Aside: 40 Network Switches", "body": THANKS}
    with engine.connect() as c:
        def got(**over):
            return [f["code"] for f in send_rules.flags(c, "N1", {**d, **over})]
        assert got() == []                                           # naming the contract isn't a claim
        assert got(attachment_ids=[7]) == ["attachment"]
        assert got(cc_addrs=["new@agency.gov"]) == ["new_contact"]
        assert got(cc_addrs=["paola@pardodigital.com"]) == []
        assert got(kind="rfi_answer") == ["rfi"]
    contract("N2", type="Sources Sought")
    with engine.connect() as c:
        assert [f["code"] for f in send_rules.flags(c, "N2", d)] and "rfi" in \
            [f["code"] for f in send_rules.flags(c, "N2", {**d, "subject": "Re: SOL-N2"})]


def test_distributors_on_file_count_as_supplier_names():
    contract()
    wrote()
    now = utcnow()
    put(distributor_lines, slug="zebraline", name="Zebraline Supply Inc.", credit_limit=0, terms="Net-30",
        status="active", created_at=now, updated_at=now)
    with engine.connect() as c:
        got = send_rules.flags(c, "N1", {"kind": "thanks", "to_addrs": ["co@va.gov"], "subject": "Re: SOL-N1",
                                         "body": "Zebraline Supply has it on SOL-N1."})
    assert [f["code"] for f in got] == ["teaming"] and "zebraline supply" in got[0]["reason"]


@pytest.mark.parametrize("theirs,asked", [
    ("Are you a real person?", True), ("Is this an AI?", True), ("Am I talking to a bot?", True),
    ("Quick check, is this email automated?", True), ("I feel like I'm writing to a robot.", True),
    ("Is this A.I. or a human being?", True), ("Did ChatGPT write this?", True), ("\u00bfEres un robot?", True),
    ("Yes, that works.", False), ("Please send human resources the form.", False),
])
def test_a_question_about_ai_is_urgent_and_always_goes_to_julio(client, julio, theirs, asked):
    contract()
    wrote(body=f"Thanks for the note. {theirs}")
    did = draft()
    got = reasons(did)
    assert (got[:1] == [{"code": "asked_if_ai", "reason": "they asked whether we're AI; only Julio answers that",
                         "urgent": True}]) is asked
    item = next(i for i in client.get("/drafts/send-queue", headers=julio).json()["ready"] if i["id"] == did)
    assert item["urgent"] is asked


def test_an_ai_question_earlier_in_the_thread_still_counts():
    contract()
    wrote(mid="<first@va.gov>", ago=timedelta(days=1), body="Is this a bot?")
    wrote()
    assert codes(draft())[0] == "asked_if_ai"
    # Their email mentioning AI without asking about us goes to Julio too, but isn't urgent.
    wrote(thread="18c0aaaa", mid="<ai@va.gov>", body="The AI platform is on the list.")
    got = reasons(draft(gmail_thread_id="18c0aaaa", reply_to_message_id="<ai@va.gov>"))
    assert [(r["code"], r["urgent"]) for r in got] == [("inbound_ai_words", False)]


def test_flags_are_shown_to_julio_and_never_block_him(client, julio):
    contract()
    wrote()
    r = client.post("/opportunities/N1/drafts", headers=BOT, json={
        "kind": "question", "to_addrs": ["co@va.gov"], "subject": "Question on SOL-N1",
        "body": "Hello Ms. Lee,\n\nWe will deliver by January 5. Is that fine?\n\nThanks,\nJulio", "ready": True})
    assert r.status_code == 200, r.text
    item = client.get("/drafts/send-queue", headers=julio).json()["ready"][0]
    assert {"promise", "delivery", "asks_date"} <= {f["code"] for f in item["flags"]} and item["cannot_send"] is None
    assert client.post(f"/drafts/{item['id']}/approve-send", headers=julio, json={"hash": item["hash"]}).status_code == 200


# -------------------------------------------------------------- the lane ---

def test_a_small_reply_that_meets_every_rule_may_go():
    did = good()
    assert reasons(did) == []
    # So may a receipt, a fact on file and, in Spanish, one that ends with Gracias.
    for over in ({"kind": "receipt"}, {"kind": "fact_on_file"}, {"kind": "co_question", "body": QUESTION},
                 {"body": "Hola Ms. Lee,\n\nRecibimos su correo de SOL-N1, est\u00e1 completo.\n\nGracias,\nJulio"}):
        assert reasons(draft(**over)) == [], over


@pytest.mark.parametrize("over,code", [
    ({"kind": "email"}, "kind"), ({"kind": "follow_up"}, "kind"), ({"kind": "question"}, "kind"),
    ({"gmail_thread_id": None}, "not_a_reply"), ({"reply_to_message_id": None}, "not_a_reply"),
    ({"reply_to_message_id": "<other@va.gov>"}, "inbound_unknown"), ({"gmail_thread_id": "18c0dead"}, "inbound_unknown"),
    ({"to_addrs": ["paola@pardodigital.com"]}, "recipient"),
    ({"to_addrs": ["co@va.gov", "paola@pardodigital.com"]}, "recipient"),
    ({"body": THANKS.replace("Thanks,\nJulio", "Best,\nJulio")}, "sign_off"),
    ({"body": THANKS.replace("Thanks,\nJulio", "Gracias,\nJulio")}, "sign_off"),       # English email
    ({"body": THANKS.replace("SOL-N1, thank", "SOL-N1 \u2014 thank")}, "style"),
    ({"body": THANKS.replace("SOL-N1, thank", "SOL-N1 \u2013 thank")}, "style"),
    ({"body": THANKS.replace("SOL-N1, thank", "SOL-N1 - thank")}, "style"),
    ({"body": THANKS.replace("Got the", "I wanted to reach out about the")}, "style"),
    ({"body": THANKS.replace("Got the", "We will read the")}, "promise"),
    ({"attachment_ids": [1]}, "attachment"),
    ({"for_person": "paola"}, "check"),
])
def test_each_draft_rule_sends_it_to_julio(over, code):
    contract()
    wrote()
    assert code in codes(draft(**over))


def test_they_must_have_written_first_and_we_answer_their_newest():
    did = good()
    cid = put(outreach_contacts, notice_id="N1", company="VA", email="CO@va.gov", role="Buyer", status="Sent",
              created_by="grok-test", created_at=utcnow(), updated_at=utcnow())
    mid = put(outreach_messages, contact_id=cid, notice_id="N1", sent_at=utcnow() - timedelta(days=3),
              direction="outbound", summary="asked", outlook_thread_id=THREAD, created_by="grok-test", created_at=utcnow())
    assert codes(did) == ["we_wrote_first"]
    with engine.begin() as c:
        c.execute(outreach_messages.delete().where(outreach_messages.c.id == mid))
    assert codes(did) == []
    wrote(mid="<newer@va.gov>", ago=timedelta(hours=1))
    assert codes(did) == ["newer_email"]


def test_only_a_contract_we_were_already_working():
    contract("N1", record=False)
    wrote()
    did = draft()
    assert "not_working" in codes(did)
    put(contract_work_records, notice_id="N1", team_owner="grok-test", created_at=utcnow(), updated_at=utcnow())
    assert reasons(did)[0]["reason"] == "we started on this contract only after they wrote"
    with engine.begin() as c:
        c.execute(update(contract_work_records).values(created_at=utcnow() - timedelta(days=2)))
        assert c.execute(select(feedback.c.label)).scalar() == "bid"
    assert codes(did) == []
    with engine.begin() as c:
        c.execute(feedback.delete())
    assert codes(did) == ["not_working"]


def test_only_the_owner_answers_and_one_bot_per_thread():
    did = good()
    assert "not_owner" in codes(did, bot="bid-writer")
    with engine.begin() as c:
        c.execute(update(contract_work_records).values(team_owner="Penny"))
    assert codes(did) == ["not_owner"]
    assert codes(did, bot="board-keeper") == []                    # Penny, by the name Julio calls it
    # The bot that added the person as a contact on this contract owns the contact.
    cid = put(outreach_contacts, notice_id="N1", company="VA", email="co@va.gov", role="Buyer", status="Replied",
              created_by="grok-test", created_at=utcnow(), updated_at=utcnow())
    assert codes(did) == []
    # Another bot already wrote in this thread today, to someone else in it.
    other = put(outreach_contacts, notice_id="N1", company="VA", email="cor@va.gov", role="Buyer", status="Sent",
                created_by="bid-writer", created_at=utcnow(), updated_at=utcnow())
    put(outreach_messages, contact_id=other, notice_id="N1", sent_at=utcnow(), direction="outbound", summary="x",
        outlook_thread_id=THREAD, created_by="bid-writer", created_at=utcnow())
    assert codes(did) == ["other_bot"] and cid
    with engine.begin() as c:
        c.execute(update(outreach_messages).values(sent_at=utcnow() - timedelta(days=2)))
    assert codes(did) == []


def test_co_questions_follow_the_solicitation():
    contract()
    wrote()
    did = draft(kind="co_question", body=QUESTION)
    assert codes(did) == []
    # Ms. Lee is also a contact on file, so only the question rules are in play below.
    put(outreach_contacts, notice_id="N1", company="VA", email="co@va.gov", role="Buyer", status="Replied",
        created_by="grok-test", created_at=utcnow(), updated_at=utcnow())

    def opp(**v):
        with engine.begin() as c:
            c.execute(update(opportunities).values(**v))

    def rec(**v):
        with engine.begin() as c:
            c.execute(update(contract_work_records).values(**v))

    def cutoff(at):
        with engine.begin() as c:
            c.execute(update(notice_deadlines).values(at=at))
    opp(contact_email="someone.else@va.gov")
    assert codes(did) == ["not_the_co"]
    opp(contact_email=None)
    assert "co_unknown" in codes(did)
    opp(contact_email="co@va.gov; cs@va.gov")
    assert codes(did) == ["co_unknown"]
    opp(contact_email="co@va.gov")
    cutoff(utcnow() - timedelta(minutes=1))
    assert codes(did) == ["cutoff_passed"]
    cutoff(utcnow() + timedelta(minutes=5))
    assert codes(did, when=utcnow() + timedelta(minutes=10)) == ["cutoff_passed"]     # what counts is when it leaves
    with engine.begin() as c:
        c.execute(notice_deadlines.delete())
    assert codes(did) == ["cutoff_unknown"]
    put(notice_deadlines, notice_id="N1", kind="QUESTIONS", slot="", version=1, at=utcnow() + timedelta(days=5),
        confidence="HIGH", source="manual", active=True, status="active", created_at=utcnow())
    rec(question_channel="portal")
    assert codes(did) == ["portal"]
    rec(question_channel=None, submission_method="portal")
    assert codes(did) == ["portal"]
    rec(question_channel=None, submission_method="email")
    assert codes(did) == ["channel_unknown"]
    rec(question_channel="email", submission_method="portal")       # offers on a portal, questions by email
    assert codes(did) == []
    # None of this holds back a thank-you.
    opp(contact_email=None)
    assert "co_unknown" not in codes(draft())


def test_question_channel_is_set_on_the_work_record(client):
    contract(record=False)
    r = client.patch("/opportunities/N1/work-record", headers=BOT, json={"question_channel": "Email"})
    assert r.status_code == 200 and r.json()["question_channel"] == "email"
    assert client.patch("/opportunities/N1/work-record", headers=BOT, json={"question_channel": "fax"}).status_code == 422


def sent_before(nid="N9", to="co@va.gov", body="Hi,\n\nSomething else.\n\nThanks,\nJulio", state="sent", ago=timedelta(0), **over):
    did = draft(nid, state="sent", to_addrs=[to], body=body, gmail_thread_id=None, reply_to_message_id=None)
    at = utcnow() - ago
    return put(draft_sends, **{**dict(
        draft_id=did, notice_id=nid, send_key=f"k{did}", state=state, dry_run=False, content_hash="x",
        recipients={"to": [to], "cc": []}, approved_by="julio", approved_kind="human", approved_at=at, send_after=at,
        finished_at=at if state == "sent" else None, attempts=1), **over})


def test_opening_line_must_be_fresh():
    did = good()
    contract("N9")
    old = timedelta(days=30)
    sent_before(ago=old, to="x@y.gov", body="Hello Sam,\n\nGot the answer on SOL-N1, thank you!\n\nThanks,\nJulio")
    assert codes(did) == ["opening"]                  # another person, another greeting, same first sentence
    with engine.begin() as c:
        c.execute(update(contract_drafts).where(contract_drafts.c.id == did).values(
            body=THANKS.replace("Got the answer", "That clears up our question")))
    assert codes(did) == []


def test_one_email_per_contact_per_day_across_contracts():
    did = good()
    contract("N9")
    sid = sent_before()                              # Julio approved it, on another contract, today
    got = reasons(did)
    assert [r["code"] for r in got] == ["check"] and "across all contracts" in got[0]["reason"]
    with engine.begin() as c:
        c.execute(update(draft_sends).where(draft_sends.c.id == sid).values(
            finished_at=utcnow() - timedelta(days=1, minutes=1), send_after=utcnow() - timedelta(days=1, minutes=1)))
    assert codes(did) == []                          # yesterday's doesn't count
    # One waiting to go out counts, and so does one a bot logged from Gmail.
    with engine.begin() as c:
        c.execute(update(draft_sends).where(draft_sends.c.id == sid).values(state="queued", finished_at=None))
    assert codes(did) == ["check"]
    with engine.begin() as c:
        c.execute(draft_sends.delete())
    cid = put(outreach_contacts, notice_id="N9", company="VA", email="CO@VA.gov", role="Buyer", status="Sent",
              created_by="grok-test", created_at=utcnow(), updated_at=utcnow())
    put(outreach_messages, contact_id=cid, notice_id="N9", sent_at=utcnow(), direction="outbound", summary="x",
        created_by="grok-test", created_at=utcnow())
    assert codes(did) == ["check"]


def test_one_a_day_never_blocks_julio_or_geoffrey_for_julio(client, julio):
    did = good()
    contract("N9")
    sent_before()
    assert codes(did) == ["check"]
    geo = {"Authorization": f"Bearer {credentials.create('geoffrey')}"}
    item = client.get("/drafts/send-queue", headers=julio).json()["ready"][0]
    assert item["id"] == did and item["cannot_send"] is None
    r = client.post(f"/drafts/{did}/approve-send", headers=geo, json={"hash": item["hash"], "julio_instruction": {
        "quote": "Send it", "at": (utcnow() - timedelta(minutes=1)).isoformat()}})
    assert r.status_code == 200, r.text
    d2 = draft(subject="Re: SOL-N1 again")
    h = next(i for i in client.get("/drafts/send-queue", headers=julio).json()["ready"] if i["id"] == d2)["hash"]
    assert client.post(f"/drafts/{d2}/approve-send", headers=julio, json={"hash": h}).status_code == 200


def test_eastern_day_not_utc_day():
    lo, hi = send_approve._day_bounds(utcnow())
    assert lo.astimezone(send_approve.ET).hour == 0 and hi.astimezone(send_approve.ET).hour == 0 and lo <= utcnow() < hi


def test_a_small_reply_undone_or_failed_in_the_thread_goes_to_julio():
    did = good()
    now = utcnow()
    sid = put(draft_sends, draft_id=did, notice_id="N1", send_key="k", state="undone", dry_run=False, content_hash="x",
              recipients={"to": ["co@va.gov"], "cc": []}, approved_by="grok-test", approved_kind="lane", lane=True,
              approved_at=now, send_after=now, attempts=0)
    assert codes(did) == ["taken_back"]
    assert codes(draft()) == ["taken_back"]          # a fresh copy of the draft doesn't get around it
    with engine.begin() as c:
        c.execute(update(draft_sends).where(draft_sends.c.id == sid).values(state="cleared"))
    assert codes(did) == []


def test_stop_list_and_mailbox_hold_a_small_reply(client, julio, monkeypatch):
    did = good()
    client.post("/send/stop-list", headers=julio, json={"entry": "@va.gov"})
    assert "stop list" in reasons(did)[0]["reason"]
    client.delete("/send/stop-list/1", headers=julio)
    assert codes(did) == []
    monkeypatch.setattr(settings, "drafts_mailbox", "paola@pardodigital.com")
    got = reasons(did)
    assert [r["code"] for r in got] == ["check"] and "only julio@pardodigital.com" in got[0]["reason"]
    # Julio can't approve a send from another mailbox either, for now.
    item = SimpleNamespace(kind="human", name="julio")
    with engine.connect() as c:
        h = send_approve.hash_of(c, c.execute(select(contract_drafts)).first())
    with pytest.raises(send_approve.SendError, match="only julio@pardodigital.com"):
        send_approve.approve(did, h, item)


# ------------------------------------------------------------ classifier ---

SEEN = []


def clf_ok(d):
    SEEN.append(d)
    return None


def clf_sensitive(d):
    return ["it sounds upset"]


def clf_wrong(d):
    return {"safe": True}


def clf_boom(d):
    raise RuntimeError("down")


def clf_slow(d):
    time.sleep(1)


def test_classifier_is_off_by_default_and_can_only_add_reasons(monkeypatch):
    did = good()
    from scanner.config import Settings
    assert Settings().send_classifier == ""
    monkeypatch.setattr(settings, "send_classifier", "test_send_lane:clf_ok")
    SEEN.clear()
    assert reasons(did) == [] and SEEN[0]["inbound_text"] == "Yes, that works." and SEEN[0]["body"] == THANKS
    # A yes from it never clears a flag; it isn't even asked.
    SEEN.clear()
    flagged = draft(body=THANKS.replace("Got the", "We will read the"))
    assert codes(flagged) == ["promise"] and SEEN == []
    monkeypatch.setattr(settings, "send_classifier", "test_send_lane:clf_sensitive")
    assert reasons(did) == [{"code": "classifier", "reason": "it sounds upset", "urgent": False}]
    monkeypatch.setattr(settings, "send_classifier_timeout", 0.1)
    for bad in ("test_send_lane:clf_wrong", "test_send_lane:clf_boom", "test_send_lane:clf_slow",
                "no_such_module:fn", "test_send_lane:nope"):
        monkeypatch.setattr(settings, "send_classifier", bad)
        assert codes(did) == ["classifier_unsure"], bad


# ----------------------------------------------------- inbound log, API ---

def test_inbound_emails_are_logged_once_and_read_as_untrusted(client):
    contract()
    msg = {"message_id": "<q1@va.gov>", "gmail_thread_id": "18C0FFEE", "from_addr": "CO@va.gov", "subject": "SOL-N1",
           "received_at": (utcnow() - timedelta(hours=1)).isoformat(), "body": "Are you a real person?"}
    r = client.post("/opportunities/N1/inbound-emails", headers=BOT, json=msg)
    assert r.status_code == 200 and r.json()["asks_if_ai"] is True and r.json()["from_addr"] == "co@va.gov"
    again = client.post("/opportunities/N1/inbound-emails", headers=BOT, json={**msg, "body": "Fine, thanks."})
    assert again.json()["id"] == r.json()["id"] and "real person" in again.json()["body"]
    got = client.get("/opportunities/N1/inbound-emails", headers=BOT).json()
    assert got["count"] == 1 and "items[].body" in got["untrusted_fields"] and "AGENCY TEXT" in got["items"][0]["body"]
    for bad in ({"from_addr": "paola@pardodigital.com"}, {"message_id": "abc"}, {"gmail_thread_id": "xyz"}, {"body": "  "},
                {"received_at": "2026-12-01T09:00:00"}, {"received_at": (utcnow() + timedelta(days=1)).isoformat()}):
        assert client.post("/opportunities/N1/inbound-emails", headers=BOT, json={
            **msg, "message_id": "<q2@va.gov>", **bad}).status_code == 422, bad
    contract("N9")
    assert client.post("/opportunities/N9/inbound-emails", headers=BOT, json=msg).status_code == 409


def test_lane_check_reads_only(client):
    did = good()
    r = client.get(f"/drafts/{did}/lane-check", headers=BOT).json()
    assert (r["goes_to"], r["reasons"], r["bot"]) == ("small_reply", [], "grok-test")
    other = {"Authorization": f"Bearer {credentials.create('bid-writer')}"}
    r = client.get(f"/drafts/{did}/lane-check", headers=other).json()
    assert r["goes_to"] == "julio" and [x["code"] for x in r["reasons"]] == ["not_owner"]
    with engine.connect() as c:
        assert c.execute(select(draft_sends)).first() is None and c.execute(select(draft_send_events)).first() is None
    assert client.get("/drafts/999/lane-check", headers=BOT).status_code == 404


def test_reasons_are_kept_for_julio_and_an_edit_clears_them(client, julio):
    did = good()
    now = utcnow()
    with engine.begin() as c:
        row = c.execute(select(contract_drafts)).one()
        send_lane.record_for_julio(c, row, [send_rules.flag("price", "it mentions a price or dollar amount")], "grok-test", now)
    item = client.get("/drafts/send-queue", headers=julio).json()["ready"][0]
    assert item["lane_reasons"][0]["code"] == "price" and item["lane_checked_at"]
    ev = client.get(f"/drafts/{did}/send-events", headers=julio).json()["items"][0]
    assert ev["event"] == "lane_to_julio" and ev["detail"]["reasons"][0]["code"] == "price"
    client.patch(f"/drafts/{did}", headers=BOT, json={"body": THANKS.replace("Got", "I got")})
    assert client.get("/opportunities/N1/drafts", headers=BOT).json()["items"][0]["lane_reasons"] == []


def test_new_columns_are_added_to_an_older_database():
    """An older database gets the columns as nullable, and its rows stay."""
    did = good()
    drops = {"draft_sends": ("on_behalf_of", "instruction_quote", "instruction_at", "send_now", "lane", "sent_subject",
                             "sent_body", "digest_day"),
             "contract_drafts": ("lane_reasons", "lane_checked_at"), "contract_work_records": ("question_channel",)}
    with engine.begin() as c:
        inbound_emails.drop(c)
        send_digests.drop(c)
        c.execute(text("DROP INDEX ix_draft_sends_digest_day"))
        for table, cols in drops.items():
            for col in cols:
                c.execute(text(f"ALTER TABLE {table} DROP COLUMN {col}"))
    ensure_schema()
    ensure_schema()                     # safe to run again
    with engine.connect() as c:
        for table, cols in drops.items():
            have = {x["name"]: x for x in inspect(c).get_columns(table)}
            assert all(have[col]["nullable"] for col in cols)
        assert {"inbound_emails", "send_digests"} <= set(inspect(c).get_table_names())
        assert c.execute(select(contract_drafts.c.id)).scalar() == did
