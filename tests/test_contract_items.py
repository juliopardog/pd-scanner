"""Blockers and drafts per contract, the 4 AM mailbox drop, the merge and the
stray-rows report (Dec 26)."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, select, update

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import mailbox_drafts, merge, orphans
from scanner.config import settings
from scanner.db import (
    action_items, contract_blockers, contract_drafts, contract_item_history, engine, lead_attachments, metadata,
    notice_deadlines, opportunities, opportunity_readiness, runs, utcnow, watch_events,
)

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
BOX = "julio@pardodigital.com"


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    for k, v in (("drafts_mailbox", ""), ("gmail_client_id", ""), ("gmail_client_secret", ""),
                 ("gmail_refresh_token", ""), ("mailbox_bot", ""), ("drafts_hour", 4), ("draft_mailboxes", ""),
                 ("drafts_default_person", "julio")):
        monkeypatch.setattr(settings, k, v)
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        yield c


def add_notice(nid="N1", **kw):
    now = utcnow()
    row = {"notice_id": nid, "sam_notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": "Switches",
           "department": "VETERANS AFFAIRS", "posted_at": now - timedelta(days=1), "type": "Solicitation",
           "contact_email": "co@va.gov",
           "response_deadline": now + timedelta(days=10), "active": "Yes", "source": "bulk_csv",
           "first_seen_at": now - timedelta(days=1), "updated_at": now, "version": 1}
    row.update(kw)
    with engine.begin() as c:
        c.execute(insert(opportunities).values(**row))


GOOD = {"kind": "email", "to_addrs": ["co@va.gov"], "subject": "Question on SOL-N1",
        "body": "Hi Ms. Lee,\n\nIs Aruba or equal acceptable?\n\nJulio"}


def mailbox_on(monkeypatch):
    for k, v in (("drafts_mailbox", BOX), ("gmail_client_id", "cid"), ("gmail_client_secret", "cs"),
                 ("gmail_refresh_token", "rt")):
        monkeypatch.setattr(settings, k, v)


class FakeGoogle:
    """Answers the token, profile and drafts calls; records every URL."""
    def __init__(self, address=BOX):
        self.address, self.calls, self.raws = address, [], []
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.method, str(req.url)))
        if req.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "at"})
        if req.url.path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": self.address})
        if req.url.path.endswith("/drafts") and req.method == "POST":
            self.raws.append(json.loads(req.content)["message"]["raw"])
            return httpx.Response(200, json={"id": f"r{len(self.raws)}"})
        return httpx.Response(404)


# ---- blockers ----

def test_blocker_open_clear_and_on_work_record(client):
    add_notice()
    r = client.post("/opportunities/N1/blockers", headers=BOT,
                    json={"text": "No USAC SPIN yet", "owner": "Julio"})
    assert r.status_code == 200 and r.json()["open"] and r.json()["owner"] == "Julio"
    again = client.post("/opportunities/N1/blockers", headers=BOT, json={"text": "No USAC SPIN yet"})
    assert again.json()["id"] == r.json()["id"]                       # no duplicate
    wr = client.get("/opportunities/N1/work-record", headers=BOT).json()
    assert [b["text"] for b in wr["open_blockers"]] == ["No USAC SPIN yet"]
    assert wr["draft_counts"]["ready"] == 0
    c = client.post(f"/blockers/{r.json()['id']}/clear", headers=BOT, json={"note": "SPIN filed"})
    assert c.json()["open"] is False and c.json()["cleared_note"] == "SPIN filed"
    assert client.get("/opportunities/N1/blockers", headers=BOT).json()["count"] == 0
    assert client.get("/opportunities/N1/blockers?include_cleared=true", headers=BOT).json()["count"] == 1


def test_blocker_needs_a_real_lead(client):
    assert client.post("/opportunities/NOPE/blockers", headers=BOT, json={"text": "x"}).status_code == 404


# ---- drafts ----

def test_draft_ready_needs_everything(client):
    add_notice()
    gap = {**GOOD, "body": "Our price is [price].", "ready": True}
    r = client.post("/opportunities/N1/drafts", headers=BOT, json=gap)
    assert r.status_code == 422 and "[price]" in r.json()["detail"]
    r = client.post("/opportunities/N1/drafts", headers=BOT, json={"kind": "email", "subject": "Hi", "ready": True})
    assert r.status_code == 422 and "To address" in r.json()["detail"]
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "external_key": "g:1"}).json()
    assert d["state"] == "draft"
    ready = client.patch(f"/drafts/{d['id']}", headers=BOT, json={"ready": True}).json()
    assert ready["state"] == "ready" and ready["changed"] == ["state"]
    same = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "external_key": "g:1"}).json()
    assert same["id"] == d["id"]
    with engine.connect() as c:
        assert c.execute(select(func.count()).select_from(contract_item_history)).scalar() == 2


def test_draft_addresses_are_checked(client):
    add_notice()
    r = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "to_addrs": ["the technical contact"]})
    assert r.status_code == 422


def test_skip_and_no_edit_after_mailbox(client):
    add_notice()
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True}).json()
    with engine.begin() as c:
        c.execute(update(contract_drafts).values(state="in_mailbox"))
    assert client.patch(f"/drafts/{d['id']}", headers=BOT, json={"subject": "x"}).status_code == 409
    assert client.post(f"/drafts/{d['id']}/skip", headers=BOT).status_code == 409


# ---- the 4 AM drop ----

def test_drop_puts_ready_drafts_in_and_never_sends(client, monkeypatch):
    mailbox_on(monkeypatch)
    add_notice()
    client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True})
    client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "subject": "not ready"})
    later = (utcnow() + timedelta(days=9)).isoformat()
    client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True, "not_before": later})
    g = FakeGoogle()
    out = mailbox_drafts.drop(gmail=mailbox_drafts.Gmail(g.client))
    assert out["due"] == 1 and out["put"] == 1 and out["failed"] == 0
    assert not any("send" in url for _, url in g.calls)
    import base64
    msg = base64.urlsafe_b64decode(g.raws[0]).decode()
    assert f"From: {BOX}" in msg and "To: co@va.gov" in msg and "Is Aruba or equal acceptable?" in msg
    with engine.connect() as c:
        states = sorted(r.state for r in c.execute(select(contract_drafts)))
    assert states == ["draft", "in_mailbox", "ready"]
    again = mailbox_drafts.drop(gmail=mailbox_drafts.Gmail(FakeGoogle().client))
    assert again["due"] == 0                                         # nothing goes in twice


def test_drop_refuses_personal_gmail(monkeypatch):
    mailbox_on(monkeypatch)
    monkeypatch.setattr(settings, "drafts_mailbox", "someone@gmail.com")
    with pytest.raises(mailbox_drafts.MailboxError, match="personal Gmail"):
        mailbox_drafts.drop()


def test_drop_refuses_a_different_signed_in_account(client, monkeypatch):
    mailbox_on(monkeypatch)
    add_notice()
    client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True})
    g = FakeGoogle(address="julio.personal@gmail.com")
    with pytest.raises(mailbox_drafts.MailboxError, match="not julio@pardodigital.com"):
        mailbox_drafts.drop(gmail=mailbox_drafts.Gmail(g.client))
    assert not any(url.endswith("/drafts") for _, url in g.calls)


def test_tick_runs_once_after_the_hour(client, monkeypatch):
    mailbox_on(monkeypatch)
    add_notice()
    calls = []
    monkeypatch.setattr(mailbox_drafts, "drop", lambda: calls.append(1) or {"due": 0, "put": 0, "failed": 0})
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    today = datetime.now(et)
    assert mailbox_drafts.tick(today.replace(hour=3, minute=59)) is None and not calls
    if today.hour >= 4:                       # can't record a run "earlier today" before 4 AM
        mailbox_drafts.tick(today)
        mailbox_drafts.tick(today)
        assert calls == [1]
        with engine.connect() as c:
            assert c.execute(select(runs.c.status).where(runs.c.job == "mailbox_drafts")).scalar() == "ok"


def test_tick_off_without_google_sign_in():
    assert mailbox_drafts.tick() is None


def test_ready_list_and_head_bot_report(client, monkeypatch):
    monkeypatch.setattr(settings, "drafts_mailbox", BOX)
    add_notice()
    d = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True}).json()
    lst = client.get("/drafts/ready", headers=BOT).json()
    assert lst["count"] == 1 and lst["mailbox"] == BOX and lst["items"][0]["lead_title"] == "Switches"
    assert client.post(f"/drafts/{d['id']}/in-mailbox", headers=BOT, json={}).status_code == 403
    monkeypatch.setattr(settings, "mailbox_bot", "grok-test")
    r = client.post(f"/drafts/{d['id']}/in-mailbox", headers=BOT, json={"mailbox_draft_id": "abc"})
    assert r.status_code == 200 and r.json()["state"] == "in_mailbox" and r.json()["mailbox"] == BOX


# ---- merge and stray rows ----

def test_merge_moves_what_it_used_to_leave_behind(client):
    add_notice("N1")
    add_notice("N2")
    client.post("/opportunities/N2/blockers", headers=BOT, json={"text": "OEM letter"})
    client.post("/opportunities/N2/drafts", headers=BOT, json=GOOD)
    now = utcnow()
    with engine.begin() as c:
        c.execute(insert(action_items).values(notice_id="N2", title="Q", action_type="other", summary="s",
                                              status="pending", created_by="b", created_at=now, updated_at=now))
        c.execute(insert(watch_events).values(notice_id="N2"))
        c.execute(insert(lead_attachments).values(notice_id="N2", source_url="https://x/a.pdf", status="saved"))
        c.execute(insert(lead_attachments).values(notice_id="N1", source_url="https://x/a.pdf", status="saved"))
        c.execute(insert(opportunity_readiness).values(notice_id="N2"))
        c.execute(insert(notice_deadlines).values(notice_id="N2", kind="DUE", slot="", source="manual",
                                                  active=True, at=now))
        c.execute(insert(notice_deadlines).values(notice_id="N2", kind="QUESTIONS", slot="", source="sam",
                                                  active=True, at=now))
    with engine.begin() as c:
        merge._repoint(c, "N2", "N1")
        c.execute(delete(opportunities).where(opportunities.c.notice_id == "N2"))   # would fail on an FK left behind
    with engine.connect() as c:
        def n(t, nid):
            return c.execute(select(func.count()).select_from(t).where(t.c.notice_id == nid)).scalar()
        for t in (contract_blockers, contract_drafts, action_items, watch_events, opportunity_readiness):
            assert n(t, "N1") == 1 and n(t, "N2") == 0, t.name
        assert n(lead_attachments, "N1") == 1 and n(lead_attachments, "N2") == 0
        assert c.execute(select(notice_deadlines.c.kind).where(notice_deadlines.c.notice_id == "N1")).scalar() == "DUE"
        assert c.execute(select(notice_deadlines.c.active).where(
            notice_deadlines.c.kind == "QUESTIONS")).scalar() is False


def test_orphans_report_reads_only():
    add_notice()
    with engine.begin() as c:
        c.execute(insert(watch_events).values(notice_id="GONE"))
        c.execute(insert(watch_events).values(notice_id="N1"))
    rep = orphans.report()
    assert rep["watch_events"]["stray"] == 1 and rep["watch_events"]["sample"] == ["GONE"]
    assert rep["contract_blockers"]["checked_by_database"] is True
    with engine.connect() as c:
        assert c.execute(select(func.count()).select_from(watch_events)).scalar() == 2


# ---- bot reads across contracts (Dec 26) ----

def test_cross_contract_reads_are_logged_and_can_be_blocked(client, monkeypatch):
    from scanner.db import audit_log
    add_notice()
    assert client.get("/work-records", headers=BOT).status_code == 200            # on the list
    assert client.get("/opportunities/N1/blockers", headers=BOT).status_code == 200  # one contract: not logged
    with engine.connect() as c:
        rows = c.execute(select(audit_log.c.event, audit_log.c.error).where(audit_log.c.event.like("READ %"))).all()
    assert [(r.event, r.error) for r in rows] == [("READ /work-records", None)]
    monkeypatch.setattr(settings, "bot_cross_reads", "block")
    monkeypatch.setattr(settings, "bot_cross_read_paths", ("/needs-julio",))
    assert client.get("/work-records", headers=BOT).status_code == 403
    assert client.get("/work-records", headers=OWNER).status_code == 200            # Julio isn't limited


def test_approvals_card_gets_the_leads_own_facts(client):
    add_notice(subtier="VETERANS HEALTH ADMINISTRATION")
    r = client.post("/actions", headers=BOT, json={"notice_id": "N1", "title": "Draft a reply?", "summary": "s",
                                                   "action_type": "buyer_qa"})
    a = r.json()
    assert a["notice_solicitation_number"] == "SOL-N1" and a["notice_agency"] == "VETERANS HEALTH ADMINISTRATION"



# ---- who each draft is for (Dec 26) ----

def test_draft_is_for_julio_unless_it_names_someone_on_the_list(client, monkeypatch):
    mailbox_on(monkeypatch)
    add_notice()
    d = client.post("/opportunities/N1/drafts", headers=BOT, json=GOOD).json()
    assert d["for_person"] == "julio"
    r = client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "for_person": "paola"})
    assert r.status_code == 422 and "julio" in r.json()["detail"]
    lst = client.get("/drafts/ready", headers=BOT).json()
    assert lst["count"] == 0
    client.patch(f"/drafts/{d['id']}", headers=BOT, json={"ready": True})
    item = client.get("/drafts/ready", headers=BOT).json()["items"][0]
    assert item["for_person"] == "julio" and item["goes_to"] == BOX


def test_drop_never_puts_someone_elses_draft_in_julios_mailbox(client, monkeypatch):
    mailbox_on(monkeypatch)
    monkeypatch.setattr(settings, "draft_mailboxes", f"julio={BOX},paola=paola@pardodigital.com")
    add_notice()
    client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True})
    client.post("/opportunities/N1/drafts", headers=BOT, json={**GOOD, "ready": True, "for_person": "paola"})
    out = mailbox_drafts.drop(gmail=mailbox_drafts.Gmail(FakeGoogle().client))
    assert out["put"] == 1 and out["waiting_other_mailbox"] == 1
    with engine.connect() as c:
        left = c.execute(select(contract_drafts.c.for_person, contract_drafts.c.state)
                         .order_by(contract_drafts.c.id)).all()
    assert [tuple(r) for r in left] == [(None, "in_mailbox"), ("paola", "ready")]


def test_for_person_column_added_to_an_older_drafts_table():
    from sqlalchemy import inspect, text
    from scanner.db import ensure_schema
    with engine.begin() as c:
        c.execute(text("ALTER TABLE contract_drafts DROP COLUMN for_person"))
    ensure_schema()
    assert "for_person" in {c["name"] for c in inspect(engine).get_columns("contract_drafts")}
