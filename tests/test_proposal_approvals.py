"""Dec 24: a bot's proposal to mark a lead bid, research or interested also lands
in Approvals, and one decision settles both places. No-bid stays in Needs the team."""
from sqlalchemy import select

from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

from scanner.db import action_items, engine, feedback, status_proposals

WHY = "Core IT hardware, SDVOSB set-aside, the distributor has stock."


def propose(client, nid, status, reason=WHY):
    r = client.post(f"/opportunities/{nid}/status-proposals", headers=BOT, json={"status": status, "reason": reason})
    assert r.status_code == 201, r.text
    return r.json()


def items():
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(select(action_items).order_by(action_items.c.id))]


def proposal(pid):
    with engine.connect() as conn:
        return conn.execute(select(status_proposals).where(status_proposals.c.id == pid)).one()


def labels(nid):
    with engine.connect() as conn:
        return conn.execute(select(feedback.c.label).where(feedback.c.notice_id == nid)).scalars().all()


def test_bid_research_and_interested_are_staged_no_bid_is_not(client):
    seed(notice("n1"), notice("n2"), notice("n3"), notice("n4"))
    for nid, status in (("n1", "bid"), ("n2", "research"), ("n3", "interested"), ("n4", "no_bid")):
        propose(client, nid, status)
    got = items()
    assert [(i["notice_id"], i["action_type"], i["status"]) for i in got] == [
        ("n1", "status_proposal", "pending"), ("n2", "status_proposal", "pending"),
        ("n3", "status_proposal", "pending")]
    assert "proposes bid" in got[0]["title"] and WHY in got[0]["summary"]
    assert not got[0]["recipients"]                       # nothing to send to anyone
    listed = client.get("/actions", headers=OWNER).json()
    assert listed["pending_count"] == 3


def test_approve_in_approvals_accepts_the_proposal(client):
    seed(notice("n1"))
    p = propose(client, "n1", "bid")
    aid = p["action_id"]
    r = client.patch(f"/actions/{aid}", headers=OWNER, json={"status": "approved", "content_version": 1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["proposal"] == {"proposal_id": p["id"], "state": "accepted"}
    assert body["status"] == "completed"
    assert proposal(p["id"]).state == "accepted"
    assert labels("n1") == ["bid"]


def test_skip_in_approvals_turns_the_proposal_down(client):
    seed(notice("n1"))
    p = propose(client, "n1", "research")
    r = client.patch(f"/actions/{p['action_id']}", headers=OWNER, json={"status": "skipped"})
    assert r.status_code == 200 and r.json()["proposal"]["state"] == "rejected"
    assert proposal(p["id"]).state == "rejected" and labels("n1") == []


def test_deciding_the_proposal_closes_its_approvals_item(client):
    seed(notice("n1"), notice("n2"))
    a = propose(client, "n1", "bid")
    b = propose(client, "n2", "interested")
    assert client.patch(f"/status-proposals/{a['id']}", headers=OWNER, json={"decision": "accept"}).status_code == 200
    assert client.patch(f"/status-proposals/{b['id']}", headers=OWNER, json={"decision": "reject"}).status_code == 200
    by_id = {i["id"]: i for i in items()}
    assert by_id[a["action_id"]]["status"] == "completed"
    assert by_id[b["action_id"]]["status"] == "skipped"
    assert labels("n1") == ["bid"] and labels("n2") == []
    assert client.get("/actions", headers=OWNER).json()["pending_count"] == 0


def test_a_newer_proposal_replaces_the_older_item(client):
    seed(notice("n1"))
    first = propose(client, "n1", "research")
    second = propose(client, "n1", "bid")
    by_id = {i["id"]: i for i in items()}
    assert by_id[first["action_id"]]["archived_at"] is not None
    assert by_id[second["action_id"]]["archived_at"] is None and by_id[second["action_id"]]["status"] == "pending"
    assert proposal(first["id"]).state == "superseded"


def test_switching_to_no_bid_withdraws_the_open_item(client):
    seed(notice("n1"))
    first = propose(client, "n1", "bid")
    propose(client, "n1", "no_bid", "Out of our trade after reading the scope of work.")
    assert {i["id"]: i for i in items()}[first["action_id"]]["archived_at"] is not None


def test_bots_cannot_fake_or_rewrite_a_proposal_item(client):
    seed(notice("n1"))
    r = client.post("/actions", headers=BOT, json={"notice_id": "n1", "action_type": "status_proposal",
                                                   "title": "Mark it bid", "summary": "Please approve."})
    assert r.status_code == 422
    p = propose(client, "n1", "bid")
    r = client.patch(f"/actions/{p['action_id']}", headers=BOT, json={"summary": "Something else"})
    assert r.status_code == 409
    r = client.patch(f"/actions/{p['action_id']}", headers=BOT, json={"status": "approved"})
    assert r.status_code == 403                           # only Julio decides
    assert proposal(p["id"]).state == "pending"


def test_approve_these_takes_proposal_items(client):
    seed(notice("n1"), notice("n2"))
    a = propose(client, "n1", "bid")
    b = propose(client, "n2", "interested")
    r = client.post("/actions/approve-many", headers=OWNER, json={"ids": [a["action_id"], b["action_id"]]})
    assert r.status_code == 200, r.text
    assert r.json()["counts"]["decided"] == 2
    assert labels("n1") == ["bid"] and labels("n2") == ["interested"]
