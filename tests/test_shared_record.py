"""The shared bid record: per-bot credentials, facts, the brief, the status
lock, the award-history guard on no-bids, Needs Julio and targeted webhooks."""
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, inspect, select, text

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import credentials, ingest, scoring, subscriptions
from scanner.config import load_profiles
from scanner.db import (
    api_credentials, award_lookups, bid_briefs, bid_facts, engine, feedback, init_db, metadata, status_proposals,
)

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}          # env token "grok-test", role bot
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}      # env token "julio", role owner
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
        "notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": "Replace Flooring in Building 10",
        "department": "VA", "subtier": None, "office": "Atlanta VAMC",
        "posted_at": NOW - timedelta(days=1), "type": "Solicitation", "base_type": "Solicitation",
        "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB", "response_deadline": NOW + timedelta(days=20),
        "naics": "238330", "psc": "Z2DA", "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None,
        "office_state": "GA", "active": "Yes", "contact_name": None, "contact_email": None,
        "contact_phone": None, "link": f"https://sam.gov/opp/{nid}/view",
        "description": "Remove VCT and install luxury vinyl tile.", "source": "bulk_csv",
    }
    row.update(kw)
    return row


def seed(*rows):
    ingest.upsert([dict(r) for r in rows], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())


IT = dict(title="Cloud software licenses renewal", naics="541519", psc="7A21",
          description="Renew software subscriptions and support, delivered remotely.")
RESELL = dict(title="Brand name workstations", naics="423430", psc="7021",
              description="Deliver 12 workstations, brand name or equal.")


def bot(name):
    return {"Authorization": f"Bearer {credentials.create(name)}"}


# ------------------------------------------------------------ credentials ---

def test_credentials_have_roles_and_are_stored_hashed(client):
    token = credentials.create("bidsculper")
    owner_token = credentials.create("julio-phone", role="owner")
    h = {"Authorization": f"Bearer {token}"}
    assert client.get("/whoami", headers=h).json() == {"name": "bidsculper", "role": "bot"}
    assert client.get("/whoami", headers={"Authorization": f"Bearer {owner_token}"}).json()["role"] == "owner"
    with engine.connect() as conn:
        stored = conn.execute(select(api_credentials.c.token_hash)).scalars().all()
    assert token not in stored and hashlib.sha256(token.encode()).hexdigest() in stored
    with pytest.raises(ValueError):
        credentials.create("bidsculper")                  # no silent replacement
    seed(notice("n1"))
    r = client.post("/opportunities/n1/facts", headers=h, json={"kind": "scope", "summary": "Two floors of LVT."})
    assert r.status_code == 201 and r.json()["author"] == "bidsculper"
    assert credentials.revoke("bidsculper")
    assert client.get("/whoami", headers=h).status_code == 401


# ------------------------------------------------------------ status lock ---

def test_bots_cannot_set_status_or_delete(client):
    seed(notice("n1"))
    r = client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    assert r.status_code == 403 and "status-proposals" in r.json()["detail"]
    assert client.post("/opportunities/n1/status", headers=BOT, json={"status": "bid"}).status_code == 403
    r = client.delete("/opportunities/n1/deadlines/DUE", headers=BOT)
    assert r.status_code == 403 and "cannot delete" in r.json()["detail"]
    with engine.connect() as conn:
        assert conn.execute(select(feedback)).all() == []
    assert client.post("/opportunities/n1/status", headers=OWNER, json={"status": "research"}).status_code == 201
    with engine.connect() as conn:
        assert conn.execute(select(feedback.c.label, feedback.c.author)).one() == ("research", "julio")


def test_proposal_waits_for_julio_then_becomes_the_status(client):
    seed(notice("n1"))
    p = client.post("/opportunities/n1/status-proposals", headers=BOT,
                    json={"status": "bid", "reason": "Core flooring, 12 days to bid, our crew is free."})
    assert p.status_code == 201 and p.json()["state"] == "pending"
    with engine.connect() as conn:
        assert conn.execute(select(feedback)).all() == []           # still not a status
    needs = client.get("/needs-julio", headers=BOT).json()
    assert needs["counts"]["proposals"] == 1 and needs["items"][0]["notice_id"] == "n1"
    pid = p.json()["id"]
    assert client.patch(f"/status-proposals/{pid}", headers=BOT, json={"decision": "accept"}).status_code == 403
    r = client.patch(f"/status-proposals/{pid}", headers=OWNER, json={"decision": "accept", "note": "go"})
    assert r.status_code == 200 and r.json()["state"] == "accepted" and r.json()["decided_by"] == "julio"
    with engine.connect() as conn:
        label, author, note = conn.execute(select(feedback.c.label, feedback.c.author, feedback.c.note)).one()
    assert (label, author) == ("bid", "julio") and "grok-test" in note
    assert client.get("/needs-julio", headers=BOT).json()["counts"]["proposals"] == 0
    assert client.patch(f"/status-proposals/{pid}", headers=OWNER, json={"decision": "reject"}).status_code == 409


def test_rejected_proposal_sets_nothing(client):
    seed(notice("n1"))
    pid = client.post("/opportunities/n1/status-proposals", headers=BOT,
                      json={"status": "research", "reason": "Need the wage determination first."}).json()["id"]
    client.post("/opportunities/n1/status-proposals", headers=BOT,
                json={"status": "bid", "reason": "Wage determination is fine after all."})
    with engine.connect() as conn:
        states = dict(conn.execute(select(status_proposals.c.status, status_proposals.c.state)).all())
    assert states == {"research": "superseded", "bid": "pending"}     # a bot's newer proposal replaces its own
    assert client.patch(f"/status-proposals/{pid}", headers=OWNER, json={"decision": "reject"}).status_code == 409


# ---------------------------------------------------- award-history guard ---

@pytest.mark.parametrize("kw", [IT, RESELL], ids=["it", "resell"])
def test_no_bid_on_it_or_resell_needs_award_history(client, kw):
    seed(notice("g1", **kw))
    body = {"status": "no_bid", "reason": "Rule says brand-name resell needs a reseller agreement."}
    r = client.post("/opportunities/g1/status-proposals", headers=BOT, json=body)
    assert r.status_code == 422
    msg = r.json()["detail"]
    assert "award_history" in msg and "Missing" in msg and "/opportunities/g1/facts" in msg
    brief = client.get("/opportunities/g1/brief", headers=BOT).json()
    assert brief["no_bid_guard"]["applies"] and brief["no_bid_guard"]["award_evidence"] is None
    client.post("/opportunities/g1/facts", headers=BOT, json={
        "kind": "award_history", "summary": "3 prior awards, all to small resellers, $18K-$40K."})
    assert client.post("/opportunities/g1/status-proposals", headers=BOT, json=body).status_code == 201


def test_recorded_awards_lookup_also_satisfies_the_guard(client):
    seed(notice("g2", **RESELL))
    with engine.begin() as conn:
        conn.execute(insert(award_lookups).values(notice_id="g2", notice_version=1, result={"similar": {"count": 4}},
                                                  fetched_at=NOW))
    r = client.post("/opportunities/g2/status-proposals", headers=BOT,
                    json={"status": "no_bid", "reason": "Prior awards went to the OEM directly."})
    assert r.status_code == 201


def test_guard_does_not_touch_flooring_or_julio(client):
    seed(notice("f1"), notice("g3", **IT))
    assert client.post("/opportunities/f1/status-proposals", headers=BOT,
                       json={"status": "no_bid", "reason": "Mandatory site visit already passed."}).status_code == 201
    assert client.post("/opportunities/g3/status", headers=OWNER, json={"status": "no_bid"}).status_code == 201


# ------------------------------------------------------------------ facts ---

def test_facts_are_capped_and_superseded_never_overwritten(client):
    seed(notice("n1"))
    assert client.post("/opportunities/n1/facts", headers=BOT,
                       json={"kind": "risk", "summary": "x" * 601}).status_code == 422
    assert client.post("/opportunities/n1/facts", headers=BOT,
                       json={"kind": "gossip", "summary": "nope"}).status_code == 422
    a = client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "price", "summary": "Bid ~$46K."}).json()
    b = client.post("/opportunities/n1/facts", headers=bot("bid-writer"),
                    json={"kind": "price", "summary": "Bid $49.5K after supplier quote.", "supersedes": a["id"]})
    assert b.status_code == 201
    live = client.get("/opportunities/n1/facts", headers=BOT).json()["items"]
    assert [f["summary"] for f in live] == ["Bid $49.5K after supplier quote."]
    every = client.get("/opportunities/n1/facts", headers=BOT, params={"include_superseded": True}).json()["items"]
    old = next(f for f in every if f["id"] == a["id"])
    assert old["summary"] == "Bid ~$46K." and old["state"] == "superseded" and old["superseded_by_id"] == b.json()["id"]
    r = client.post("/opportunities/n1/facts", headers=BOT,
                    json={"kind": "price", "summary": "Bid $40K.", "supersedes": a["id"]})
    assert r.status_code == 409


def test_question_for_julio_is_answered_by_julio_only(client):
    seed(notice("n1"))
    q = client.post("/opportunities/n1/facts", headers=BOT, json={
        "kind": "question_for_julio", "summary": "Can Moe's crew do weekend work on Dec 20?"}).json()
    assert client.get("/needs-julio", headers=BOT).json()["counts"]["questions"] == 1
    assert client.post(f"/facts/{q['id']}/answer", headers=BOT, json={"answer": "yes"}).status_code == 403
    r = client.post(f"/facts/{q['id']}/answer", headers=OWNER, json={"answer": "Yes, both days."})
    assert r.status_code == 200 and r.json()["state"] == "answered"
    assert client.get("/needs-julio", headers=BOT).json()["counts"]["questions"] == 0
    b = client.get("/opportunities/n1/brief", headers=BOT).json()
    assert b["open_questions"] == [] and b["answered_questions"][0]["answer"] == "Yes, both days."


# ------------------------------------------------------------------ brief ---

def test_brief_is_small_cached_and_current(client):
    seed(notice("n1"))
    for kind, s in (("scope", "2,887 SF LVP, 2nd floor."), ("risk", "Weekend-only work."),
                    ("price", "Bid ~$46K."), ("partner", "Moe's crew installs.")):
        client.post("/opportunities/n1/facts", headers=BOT, json={"kind": kind, "summary": s})
    old = client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "risk", "summary": "Tight schedule."}).json()
    client.post("/opportunities/n1/facts", headers=BOT,
                json={"kind": "question_for_julio", "summary": "Bond needed?"})
    client.post("/opportunities/n1/status", headers=OWNER, json={"status": "bid"})
    r = client.get("/opportunities/n1/brief", headers=BOT)
    b = r.json()
    assert b["status"]["status"] == "bid" and b["status"]["by"] == "julio"
    assert b["facts"]["risk"]["summary"] == "Tight schedule." and b["facts"]["risk"]["id"] == old["id"]
    assert set(b["facts"]) == {"scope", "risk", "price", "partner"}
    assert [q["q"] for q in b["open_questions"]] == ["Bond needed?"]
    assert b["notice"]["solicitation_number"] == "SOL-n1"
    assert len(json.dumps(b)) < 4000                       # about a page, not the history
    etag = r.headers["ETag"]
    assert client.get("/opportunities/n1/brief", headers={**BOT, "If-None-Match": etag}).status_code == 304
    with engine.connect() as conn:
        assert conn.execute(select(bid_briefs.c.fingerprint)).scalar() == b["brief_version"]
    client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "competitor", "summary": "Incumbent: Acme."})
    r2 = client.get("/opportunities/n1/brief", headers={**BOT, "If-None-Match": etag})
    assert r2.status_code == 200 and r2.json()["brief_version"] != b["brief_version"]
    assert r2.json()["facts"]["competitor"]["summary"] == "Incumbent: Acme."
    t = client.get("/opportunities/n1/brief", headers=BOT, params={"format": "text"})
    assert t.headers["content-type"].startswith("text/plain")
    assert "STATUS (Julio): bid" in t.text and "OPEN QUESTION" in t.text


# ---------------------------------------------------------- subscriptions ---

def test_subscriptions_wake_only_the_bots_that_care(client, monkeypatch):
    sent = []
    monkeypatch.setattr(subscriptions, "_post", lambda url, body, headers: (sent.append((url, body, headers)) or (True, "HTTP 204")))
    seed(notice("n1"))
    partner, writer = bot("partner-finder"), bot("bid-writer")
    assert client.post("/subscriptions", headers=partner, json={
        "url": "http://example.com/hook", "events": ["fact.added"]}).status_code == 422     # https only
    sub = client.post("/subscriptions", headers=partner, json={
        "url": "https://partner.example/hook", "events": ["fact.added"], "kinds": ["award_history"]}).json()
    client.post("/subscriptions", headers=writer, json={
        "url": "https://writer.example/hook", "events": ["status.decided", "status.changed"]})
    client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "risk", "summary": "Bonding required."})
    assert sent == []                                     # nobody asked for risk facts
    client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "award_history", "summary": "2 awards."})
    assert [u for u, _, _ in sent] == ["https://partner.example/hook"]
    url, body, headers = sent[0]
    assert headers["X-Scanner-Signature"] == "sha256=" + hmac.new(sub["secret"].encode(), body, hashlib.sha256).hexdigest()
    payload = json.loads(body)
    assert payload["event"] == "fact.added" and payload["kind"] == "award_history" and payload["notice_id"] == "n1"
    assert payload["brief_url"].endswith("/opportunities/n1/brief")
    sent.clear()
    client.post("/opportunities/n1/facts", headers=partner, json={"kind": "award_history", "summary": "3 awards."})
    assert sent == []                                     # its own change does not wake it
    pid = client.post("/opportunities/n1/status-proposals", headers=BOT,
                      json={"status": "bid", "reason": "Good fit, crew available."}).json()["id"]
    client.patch(f"/status-proposals/{pid}", headers=OWNER, json={"decision": "accept"})
    assert sorted(json.loads(b)["event"] for u, b, _ in sent if u == "https://writer.example/hook") == \
        ["status.changed", "status.decided"]


def test_failed_delivery_is_retried_by_the_worker(client, monkeypatch):
    monkeypatch.setattr(subscriptions, "_post", lambda *a: (False, "HTTP 500"))
    seed(notice("n1"))
    client.post("/subscriptions", headers=bot("board-keeper"),
                json={"url": "https://bk.example/hook", "events": ["fact.added"]})
    client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "scope", "summary": "LVP."})
    monkeypatch.setattr(subscriptions, "_post", lambda *a: (True, "HTTP 200"))
    assert subscriptions.deliver_pending() == {"sent": 1, "failed": 0}
    assert subscriptions.deliver_pending() == {"sent": 0, "failed": 0}


# -------------------------------------------------------------- migration ---

def test_init_db_adds_the_new_tables_to_an_existing_database():
    new = ("api_credentials", "bid_facts", "status_proposals", "bid_briefs", "bot_subscriptions",
           "bot_events", "bot_deliveries", "market_awards", "import_log")
    with engine.begin() as conn:
        for t in new:
            conn.execute(text(f"DROP TABLE {t}"))
    init_db()
    with engine.connect() as conn:
        assert set(new) <= set(inspect(conn).get_table_names())


# ------------------------------------------------- bots on Julio's say-so ---

def test_bot_sets_status_only_when_julio_told_it(client):
    seed(notice("n1"), notice("n2"))
    for blank in ({}, {"julio_said": ""}, {"julio_said": "  "}):
        r = client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid", **blank})
        assert r.status_code == 403 and "julio_said" in r.json()["detail"]
    r = client.post("/opportunities/n1/feedback", headers=BOT,
                    json={"label": "bid", "julio_said": "mark the Atlanta flooring one bid"})
    assert r.status_code == 201
    r = client.post("/opportunities/n2/status", headers=BOT,
                    json={"status": "no_bid", "julio_said": "no-bid n2, too far", "note": "300 mi"})
    assert r.status_code == 201
    with engine.connect() as conn:
        rows = conn.execute(select(feedback.c.notice_id, feedback.c.label, feedback.c.author,
                                   feedback.c.on_behalf_of, feedback.c.note).order_by(feedback.c.id)).all()
    assert [(r.notice_id, r.label, r.author, r.on_behalf_of) for r in rows] == \
        [("n1", "bid", "grok-test", "julio"), ("n2", "no_bid", "grok-test", "julio")]
    assert rows[1].note == 'Julio said: "no-bid n2, too far" | 300 mi'
    # It counts as Julio's answer: off the New inbox, onto Pursuing, and the brief's status.
    new = client.get("/opportunities", headers=OWNER, params={"mine": "true", "unanswered": "true"}).json()
    assert not {o["notice_id"] for o in new["items"]} & {"n1", "n2"}
    pursuing = client.get("/opportunities", headers=OWNER,
                          params={"mine": "true", "labels": ["bid"], "open_only": "false"}).json()
    assert {o["notice_id"] for o in pursuing["items"]} == {"n1"}
    st = client.get("/opportunities/n1/brief", headers=BOT).json()["status"]
    assert st["status"] == "bid" and st["by"] == "grok-test" and "Atlanta" in st["note"]


def test_told_no_bid_on_it_still_needs_award_history(client):
    seed(notice("g1", **IT))
    body = {"label": "no_bid", "julio_said": "no-bid the cloud licenses"}
    r = client.post("/opportunities/g1/feedback", headers=BOT, json=body)
    assert r.status_code == 422 and "award_history" in r.json()["detail"]
    client.post("/opportunities/g1/facts", headers=BOT,
                json={"kind": "award_history", "summary": "Last 3 awards went to the OEM's partners."})
    assert client.post("/opportunities/g1/feedback", headers=BOT, json=body).status_code == 201
    assert client.post("/opportunities/g1/feedback", headers=BOT,
                       json={"label": "bid", "julio_said": "actually bid it"}).status_code == 201
