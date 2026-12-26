"""Waiting on Julio: bots stage items, only Julio approves, holds or skips them,
approval sends nothing, a bot completes approved work with a note, changes and
amendments send an item back to Julio, every change is logged, and nothing is
erased."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from conftest import BOT_TOKEN, OWNER_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import ingest, scoring
from scanner.config import load_profiles
from scanner.db import action_events, action_items, audit_log, bot_events, engine, metadata, opportunities

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}          # "grok-test", role bot
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}      # "julio", role owner
NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        yield c


def notice(nid, **kw):
    row = {
        "notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": f"Lead {nid}",
        "department": "VA", "subtier": None, "office": "Atlanta VAMC",
        "posted_at": NOW - timedelta(days=1), "type": "Solicitation", "base_type": "Solicitation",
        "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB", "response_deadline": NOW + timedelta(days=20),
        "naics": "541512", "psc": "D399", "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None,
        "office_state": "GA", "active": "Yes", "contact_name": None, "contact_email": None,
        "contact_phone": None, "link": f"https://sam.gov/opp/{nid}/view",
        "description": "IT support services.", "source": "bulk_csv",
    }
    row.update(kw)
    return row


def seed(*nids):
    ingest.upsert([notice(n) for n in nids], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())


RFQ = {"external_key": "columbus-27-0015-rfqs", "notice_id": "n1", "title": "Columbus 27-0015: send 4 supplier RFQs",
       "action_type": "supplier_rfq", "owner_bot": "Bid Writer",
       "summary": "Four RFQs drafted. Send them from Outlook? Yes or no.",
       "recipients": "a@sup.example, b@sup.example", "artifact_paths": ["/workspace/pardo/bids/c/rfq-a.pdf"],
       "qa_status": "pass", "qa_note": "0E/0W PASS by BidSculper",
       "deadline_at": (NOW + timedelta(days=3)).isoformat()}


def stage(client, headers=BOT, expect=201, **body):
    r = client.post("/actions", headers=headers, json=body or RFQ)
    assert r.status_code == expect, r.text
    return r.json()


def patch(client, aid, headers=OWNER, expect=200, **body):
    r = client.patch(f"/actions/{aid}", headers=headers, json=body)
    assert r.status_code == expect, r.text
    return r.json()


def events(aid):
    with engine.connect() as c:
        return c.execute(select(action_events).where(action_events.c.action_id == aid)
                         .order_by(action_events.c.id)).all()


# ---------------------------------------------------------------- staging ---

def test_bot_stages_an_item_and_it_waits_on_julio(client):
    seed("n1")
    a = stage(client)
    assert a["status"] == "pending" and a["waiting_on_julio"] and a["created"]
    assert a["recipients"] == ["a@sup.example", "b@sup.example"]
    assert a["created_by"] == "grok-test" and a["owner_bot"] == "Bid Writer"
    assert a["notice_title"] == "Lead n1"
    got = client.get("/actions", headers=BOT).json()
    assert got["pending_count"] == 1 and [i["id"] for i in got["items"]] == [a["id"]]
    assert [e.event for e in events(a["id"])] == ["created"]


def test_same_external_key_updates_instead_of_duplicating(client):
    seed("n1")
    a = stage(client)
    again = stage(client, expect=200, **RFQ)
    assert again["id"] == a["id"] and not again["created"] and not again["changed"]
    changed = stage(client, expect=200, **{**RFQ, "summary": "Five RFQs now."})
    assert changed["changed"] and changed["content_version"] == 2
    with engine.connect() as c:
        assert c.execute(select(func.count()).select_from(action_items)).scalar() == 1


def test_standalone_item_without_a_lead(client):
    a = stage(client, external_key="w9", title="Reply to vendor W-9 request", action_type="vendor_admin",
              summary="Send our W-9 to Acme AP?")
    assert a["notice_id"] is None and a["owner_bot"] == "grok-test"


def test_unknown_lead_and_bad_values_are_refused(client):
    stage(client, expect=404, title="x", summary="y", notice_id="nope")
    stage(client, expect=422, title="x", summary="y", action_type="wire_money")
    stage(client, expect=422, title="x", summary="y", qa_status="great")
    stage(client, expect=422, title="x")
    # Dec 26: a bot names the contract; only company paperwork goes without one
    r = client.post("/actions", headers=BOT, json={"title": "t", "summary": "s", "action_type": "supplier_rfq"})
    assert r.status_code == 422 and "Name the contract" in r.json()["detail"]
    stage(client, title="W-9 for a new vendor", summary="Send it?", action_type="vendor_admin")
    r = client.post("/actions", headers=BOT, json={"title": "x", "summary": "y", "status": "approved"})
    assert r.status_code == 422     # status can't be set on create


# --------------------------------------------------------------- deciding ---

@pytest.mark.parametrize("status", ["approved", "held", "skipped", "pending"])
def test_only_julio_decides(client, status):
    seed("n1")
    a = stage(client)
    if status == "pending":
        patch(client, a["id"], status="held")
    r = patch(client, a["id"], headers=BOT, expect=403, status=status)
    assert "Only Julio" in r["detail"]


@pytest.mark.parametrize("status", ["approved", "held", "skipped"])
def test_julio_decides_by_token_or_dashboard(client, status):
    seed("n1")
    a = stage(client)
    d = patch(client, a["id"], status=status, note="ok")
    assert d["status"] == status and d["decided_by"] == "julio" and d["decision_note"] == "ok"
    b = stage(client, external_key="k2", notice_id="n1", title="t", summary="s")
    assert client.post("/auth/login", json={"username": "julio", "password": TEST_PASSWORD}).status_code == 200
    r = client.patch(f"/actions/{b['id']}", json={"status": status}, headers={"Origin": ORIGIN})
    assert r.status_code == 200 and r.json()["status"] == status


def test_approval_sends_nothing_and_the_bot_completes_with_a_note(client):
    seed("n1")
    a = stage(client)
    ap = patch(client, a["id"], status="approved")
    assert ap["approved_version"] == 1 and ap["notice_version"] == 1 and ap["completed_at"] is None
    with engine.connect() as c:
        kinds = [r.event for r in c.execute(select(bot_events).order_by(bot_events.c.id))]
    assert kinds == ["action.staged", "action.decided"]
    patch(client, a["id"], headers=BOT, expect=422, status="completed")      # note required
    done = patch(client, a["id"], headers=BOT, status="completed", note="Sent 4 RFQs from Outlook")
    assert done["status"] == "completed" and done["completed_by"] == "grok-test"
    assert done["completion_note"] == "Sent 4 RFQs from Outlook" and not done["waiting_on_julio"]


def test_bot_cannot_complete_what_julio_has_not_approved(client):
    seed("n1")
    a = stage(client)
    patch(client, a["id"], headers=BOT, expect=409, status="completed", note="sent")
    patch(client, a["id"], status="skipped")
    patch(client, a["id"], headers=BOT, expect=409, status="completed", note="sent")


def test_a_change_after_approval_sends_it_back_to_julio(client):
    seed("n1")
    a = stage(client)
    patch(client, a["id"], status="approved")
    back = stage(client, expect=200, **{**RFQ, "recipients": ["a@sup.example", "c@new.example"]})
    assert back["status"] == "pending" and back["approved_version"] is None and back["content_version"] == 2
    patch(client, a["id"], headers=BOT, expect=409, status="completed", note="sent")
    ev = events(a["id"])
    assert ev[-1].event == "updated" and ev[-1].from_status == "approved" and ev[-1].to_status == "pending"
    assert "recipients" in ev[-1].changes


def test_held_item_changed_by_bot_waits_again_but_skipped_is_final(client):
    seed("n1")
    a = stage(client)
    patch(client, a["id"], status="held")
    assert patch(client, a["id"], headers=BOT, summary="Revised")["status"] == "pending"
    patch(client, a["id"], status="skipped")
    patch(client, a["id"], headers=BOT, expect=409, summary="Try again")


def test_an_amendment_after_approval_blocks_the_send(client):
    seed("n1")
    a = stage(client)
    patch(client, a["id"], status="approved")
    with engine.begin() as c:
        c.execute(update(opportunities).where(opportunities.c.notice_id == "n1").values(version=2))
    r = patch(client, a["id"], headers=BOT, expect=409, status="completed", note="sent")
    assert "changed after Julio approved" in r["detail"]
    now = client.get(f"/actions/{a['id']}", headers=BOT).json()
    assert now["status"] == "pending"
    assert now["history"][-1]["event"] == "reset" and now["history"][-1]["actor"] == "scanner"


def test_stale_content_version_is_refused(client):
    seed("n1")
    a = stage(client)
    stage(client, expect=200, **{**RFQ, "summary": "v2"})
    patch(client, a["id"], expect=409, status="approved", content_version=1)
    assert patch(client, a["id"], status="approved", content_version=2)["approved_version"] == 2


def test_content_and_status_go_in_separate_requests(client):
    seed("n1")
    a = stage(client)
    patch(client, a["id"], expect=422, status="approved", summary="sneaky")


# ------------------------------------------------------ archive and audit ---

def test_delete_archives_and_bots_cannot_delete(client):
    seed("n1")
    a = stage(client)
    assert client.delete(f"/actions/{a['id']}", headers=BOT).status_code == 403
    r = client.delete(f"/actions/{a['id']}", headers=OWNER)
    assert r.status_code == 200 and r.json()["archived"]
    assert client.get("/actions", headers=OWNER).json()["items"] == []
    assert len(client.get("/actions?include_archived=true", headers=OWNER).json()["items"]) == 1
    assert client.get("/actions?include_archived=true", headers=BOT).json()["items"] == []
    with engine.connect() as c:
        assert c.execute(select(func.count()).select_from(action_items)).scalar() == 1
    assert events(a["id"])[-1].event == "archived"


def test_bot_withdraws_only_what_still_waits(client):
    seed("n1")
    a = stage(client)
    r = client.post(f"/actions/{a['id']}/withdraw", headers=BOT, json={"note": "obsolete"})
    assert r.status_code == 200 and r.json()["archived"]
    b = stage(client, external_key="k2", notice_id="n1", title="t", summary="s")
    patch(client, b["id"], status="approved")
    assert client.post(f"/actions/{b['id']}/withdraw", headers=BOT, json={}).status_code == 403


def test_every_change_is_logged_with_who_and_status(client):
    seed("n1")
    a = stage(client)
    patch(client, a["id"], status="approved", note="go")
    patch(client, a["id"], headers=BOT, status="completed", note="Sent")
    hist = client.get(f"/actions/{a['id']}", headers=BOT).json()["history"]
    assert [(h["event"], h["actor"], h["from_status"], h["to_status"]) for h in hist] == [
        ("created", "grok-test", None, "pending"),
        ("status", "julio", "pending", "approved"),
        ("status", "grok-test", "approved", "completed"),
    ]
    with engine.connect() as c:
        rows = c.execute(select(audit_log.c.actor, audit_log.c.method, audit_log.c.status, audit_log.c.before)
                         .where(audit_log.c.path.like("/actions%")).order_by(audit_log.c.id)).all()
    assert [(r.actor, r.method, r.status) for r in rows] == [
        ("grok-test", "POST", 201), ("julio", "PATCH", 200), ("grok-test", "PATCH", 200)]
    assert rows[1].before["status"] == "pending"


# ------------------------------------------------------- lists and leads ---

def test_sorted_soonest_deadline_first_then_newest(client):
    seed("n1")
    late = stage(client, external_key="late", notice_id="n1", title="late", summary="s",
                 deadline_at=(NOW + timedelta(days=9)).isoformat())
    none = stage(client, external_key="none", notice_id="n1", title="none", summary="s")
    soon = stage(client, external_key="soon", notice_id="n1", title="soon", summary="s",
                 deadline_at=(NOW + timedelta(days=1)).isoformat())
    ids = [i["id"] for i in client.get("/actions", headers=BOT).json()["items"]]
    assert ids == [soon["id"], late["id"], none["id"]]


def test_filters(client):
    seed("n1", "n2")
    a = stage(client)
    stage(client, external_key="k2", notice_id="n2", title="t", summary="s", action_type="buyer_qa",
          owner_bot="Geoffrey")
    patch(client, a["id"], status="held")
    assert len(client.get("/actions?status=held", headers=BOT).json()["items"]) == 1
    assert len(client.get("/actions?notice_id=n2", headers=BOT).json()["items"]) == 1
    assert len(client.get("/actions?action_type=buyer_qa", headers=BOT).json()["items"]) == 1
    assert len(client.get("/actions?owner_bot=geoffrey", headers=BOT).json()["items"]) == 1
    assert client.get("/actions?status=nope", headers=BOT).status_code == 422


def test_leads_show_what_waits_on_julio(client):
    seed("n1", "n2")
    a = stage(client)
    stage(client, external_key="k2", notice_id="n1", title="Ask the buyer", summary="s", action_type="buyer_qa")
    patch(client, a["id"], status="approved")
    board = {i["notice_id"]: i for i in client.get("/opportunities?open_only=false&min_score=0",
                                                    headers=BOT).json()["items"]}
    assert board["n1"]["pending_actions_count"] == 1
    assert [p["title"] for p in board["n1"]["pending_actions"]] == ["Ask the buyer"]
    assert board["n2"]["pending_actions_count"] == 0 and board["n2"]["pending_actions"] == []
    detail = client.get("/opportunities/n1", headers=BOT).json()
    assert detail["pending_actions_count"] == 1
    assert {i["status"] for i in detail["staged_actions"]} == {"approved", "pending"}


def test_events_reach_subscribed_bots_without_a_lead(client):
    a = stage(client, external_key="w9", title="W-9", summary="s", action_type="vendor_admin")
    patch(client, a["id"], status="approved")
    with engine.connect() as c:
        ev = c.execute(select(bot_events.c.event, bot_events.c.notice_id).order_by(bot_events.c.id)).all()
    assert [(e.event, e.notice_id) for e in ev] == [("action.staged", None), ("action.decided", None)]
