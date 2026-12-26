"""Bot status proposals and Approvals.

Dec 24 (PR 95): bid, research and interested proposals were also copied into
Approvals. Dec 25 (Julio): Approvals is only for a bot asking a team member
something; every bid decision happens in Needs the team. New proposals are no
longer copied. Copies made before that still settle with their proposal."""
from sqlalchemy import select

from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

from scanner import proposal_approvals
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


def old_copy(p) -> int:
    """An Approvals copy made the way PR 95 did, before Dec 25."""
    with engine.begin() as conn:
        return proposal_approvals.stage(conn, p)


def test_new_proposals_are_not_copied_onto_approvals(client):
    seed(notice("n1"), notice("n2"), notice("n3"), notice("n4"))
    for nid, status in (("n1", "bid"), ("n2", "research"), ("n3", "interested"), ("n4", "no_bid")):
        p = propose(client, nid, status)
        assert "action_id" not in p
    assert items() == []
    assert client.get("/actions", headers=OWNER).json()["pending_count"] == 0
    listed = client.get("/needs-julio", headers=OWNER).json()
    assert {i["notice_id"] for i in listed["items"]} == {"n1", "n2", "n3", "n4"}


def test_an_old_copy_approved_in_approvals_still_accepts_its_proposal(client):
    seed(notice("n1"))
    p = propose(client, "n1", "bid")
    aid = old_copy(p)
    r = client.patch(f"/actions/{aid}", headers=OWNER, json={"status": "approved", "content_version": 1})
    assert r.status_code == 200, r.text
    assert r.json()["proposal"] == {"proposal_id": p["id"], "state": "accepted"}
    assert r.json()["status"] == "completed"
    assert proposal(p["id"]).state == "accepted" and labels("n1") == ["bid"]


def test_an_old_copy_skipped_turns_the_proposal_down(client):
    seed(notice("n1"))
    p = propose(client, "n1", "research")
    aid = old_copy(p)
    r = client.patch(f"/actions/{aid}", headers=OWNER, json={"status": "skipped"})
    assert r.status_code == 200 and r.json()["proposal"]["state"] == "rejected"
    assert proposal(p["id"]).state == "rejected" and labels("n1") == []


def test_deciding_in_needs_the_team_closes_an_old_copy(client):
    seed(notice("n1"), notice("n2"))
    a, b = propose(client, "n1", "bid"), propose(client, "n2", "interested")
    ai, bi = old_copy(a), old_copy(b)
    assert client.patch(f"/status-proposals/{a['id']}", headers=OWNER, json={"decision": "accept"}).status_code == 200
    assert client.patch(f"/status-proposals/{b['id']}", headers=OWNER, json={"decision": "reject"}).status_code == 200
    by_id = {i["id"]: i for i in items()}
    assert by_id[ai]["status"] == "completed" and by_id[bi]["status"] == "skipped"
    assert labels("n1") == ["bid"] and labels("n2") == []
    assert client.get("/actions", headers=OWNER).json()["pending_count"] == 0


def test_a_newer_proposal_archives_an_old_copy_and_makes_no_new_one(client):
    seed(notice("n1"))
    first = propose(client, "n1", "research")
    aid = old_copy(first)
    second = propose(client, "n1", "bid")
    got = items()
    assert len(got) == 1 and got[0]["id"] == aid and got[0]["archived_at"] is not None
    assert proposal(first["id"]).state == "superseded" and proposal(second["id"]).state == "pending"


def test_bots_cannot_stage_or_rewrite_a_proposal_item(client):
    seed(notice("n1"))
    r = client.post("/actions", headers=BOT, json={"notice_id": "n1", "action_type": "status_proposal",
                                                   "title": "Mark it bid", "summary": "Please approve."})
    assert r.status_code == 422
    p = propose(client, "n1", "bid")
    aid = old_copy(p)
    assert client.patch(f"/actions/{aid}", headers=BOT, json={"summary": "Something else"}).status_code == 409
    assert client.patch(f"/actions/{aid}", headers=BOT, json={"status": "approved"}).status_code == 403
    assert proposal(p["id"]).state == "pending"
