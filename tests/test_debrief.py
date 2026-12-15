"""Bid tracking part 5: the debrief reminder. A deadline on the calendar and in
the alerts (even after a lost label), a drafted request with no price, owner only."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import insert, select

from scanner import calendar_feed, deadlines, debrief
from scanner.db import debrief_requests, engine, feedback, notice_deadlines
from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

PID = "pardo-digital"
GOT = date.today() - timedelta(days=1)
SUB = {"submitted_on": (date.today() - timedelta(days=20)).isoformat(), "total_price": 48250.5,
       "contracting_officer": "Dana Reyes"}


def _lost(nid="n1"):
    with engine.begin() as c:
        c.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label="lost", author="julio"))


def _active_debrief_rows(nid="n1"):
    with engine.connect() as c:
        return c.execute(select(notice_deadlines).where(notice_deadlines.c.notice_id == nid,
                                                        notice_deadlines.c.slot == "debrief",
                                                        notice_deadlines.c.active.is_(True))).all()


def test_deadline_is_three_days_after_the_notice_unless_it_states_one(client):
    seed(notice("n1"))
    r = client.put("/opportunities/n1/debrief", headers=OWNER, json={"received_on": GOT.isoformat()})
    assert r.status_code == 200
    d = r.json()["debrief"]
    assert d["due_on"] == (GOT + timedelta(days=3)).isoformat() and d["kind"] == "award"
    rows = _active_debrief_rows()
    assert len(rows) == 1 and rows[0].label == "Debrief request due"
    at = rows[0].at if rows[0].at.tzinfo else rows[0].at.replace(tzinfo=timezone.utc)
    assert at.astimezone(deadlines.ET).date() == GOT + timedelta(days=3)
    stated = GOT + timedelta(days=5)
    d = client.put("/opportunities/n1/debrief", headers=OWNER,
                   json={"received_on": GOT.isoformat(), "kind": "exclusion",
                         "stated_deadline": stated.isoformat()}).json()["debrief"]
    assert d["due_on"] == stated.isoformat() and len(_active_debrief_rows()) == 1


def test_it_shows_and_alerts_even_after_a_lost_label(client):
    seed(notice("n1"))
    _lost()
    client.put("/opportunities/n1/debrief", headers=OWNER, json={"received_on": GOT.isoformat()})
    now = datetime.now(timezone.utc)
    assert calendar_feed.uid("n1", "OTHER", "debrief") in {e["uid"] for e in calendar_feed.events(now)}
    due_at = datetime.combine(GOT + timedelta(days=3), datetime.min.time(), deadlines.ET)
    alerts = deadlines.due_alerts({PID: {}}, due_at - timedelta(hours=12))
    assert [a["deadline"]["slot"] for a in alerts if a["deadline"]["notice_id"] == "n1"] == ["debrief"]


def test_marking_it_sent_ends_the_alerts(client):
    seed(notice("n1"))
    _lost()
    client.put("/opportunities/n1/debrief", headers=OWNER, json={"received_on": GOT.isoformat()})
    d = client.post("/opportunities/n1/debrief/sent", headers=OWNER, json={}).json()["debrief"]
    assert d["requested_on"] == deadlines.today_et().isoformat()
    assert _active_debrief_rows() == []
    with engine.connect() as c:
        assert debrief.active_notice_ids(c) == set()
    due_at = datetime.combine(GOT + timedelta(days=3), datetime.min.time(), deadlines.ET)
    assert [a for a in deadlines.due_alerts({PID: {}}, due_at - timedelta(hours=12))
            if a["deadline"]["notice_id"] == "n1"] == []


def test_draft_names_the_solicitation_and_never_the_price(client):
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=OWNER, json=SUB)
    d = client.put("/opportunities/n1/debrief", headers=OWNER,
                   json={"received_on": GOT.isoformat()}).json()["debrief"]
    body = d["draft"]["body"]
    assert "15.506" in body and "Dana Reyes" in body and GOT.isoformat() in body
    assert "48250" not in body and "48,250" not in body
    ex = client.put("/opportunities/n1/debrief", headers=OWNER,
                    json={"received_on": GOT.isoformat(), "kind": "exclusion"}).json()["debrief"]
    assert "15.505" in ex["draft"]["body"]


def test_owner_only_and_checks(client):
    seed(notice("n1"))
    body = {"received_on": GOT.isoformat()}
    assert client.put("/opportunities/n1/debrief", headers=BOT, json=body).status_code == 403
    assert client.get("/opportunities/n1/debrief", headers=BOT).status_code == 403
    future = {"received_on": (date.today() + timedelta(days=1)).isoformat()}
    assert client.put("/opportunities/n1/debrief", headers=OWNER, json=future).status_code == 422
    early = {**body, "stated_deadline": (GOT - timedelta(days=1)).isoformat()}
    assert client.put("/opportunities/n1/debrief", headers=OWNER, json=early).status_code == 422
    assert client.put("/opportunities/n1/debrief", headers=OWNER,
                      json={**body, "kind": "other"}).status_code == 422
    assert client.put("/opportunities/nope/debrief", headers=OWNER, json=body).status_code == 404
    assert client.post("/opportunities/n1/debrief/sent", headers=OWNER, json={}).status_code == 404
    client.put("/opportunities/n1/debrief", headers=OWNER, json=body)
    assert client.delete("/opportunities/n1/debrief", headers=OWNER).json() == {"ok": True}
    assert client.get("/opportunities/n1/debrief", headers=OWNER).json() == {"debrief": None}
    assert _active_debrief_rows() == []


def test_merging_duplicates_moves_it_with_its_deadline(client):
    from scanner import merge
    seed(notice("n1"), notice("n2"))
    _lost("n1")
    client.put("/opportunities/n1/debrief", headers=OWNER, json={"received_on": GOT.isoformat()})
    with engine.begin() as c:
        merge._repoint(c, "n1", "n2")
    with engine.connect() as c:
        ids = {r.notice_id for r in c.execute(select(debrief_requests))}
    assert ids == {"n2"} and len(_active_debrief_rows("n2")) == 1 and _active_debrief_rows("n1") == []
    assert calendar_feed.uid("n2", "OTHER", "debrief") in {e["uid"] for e in calendar_feed.events()}


def test_merging_when_both_have_one_keeps_the_canonical_one(client):
    from scanner import merge
    seed(notice("n1"), notice("n2"))
    client.put("/opportunities/n1/debrief", headers=OWNER, json={"received_on": GOT.isoformat()})
    client.put("/opportunities/n2/debrief", headers=OWNER,
               json={"received_on": (GOT - timedelta(days=1)).isoformat()})
    with engine.begin() as c:
        merge._repoint(c, "n1", "n2")
    rows = _active_debrief_rows("n2")
    assert len(rows) == 1 and _active_debrief_rows("n1") == []
    assert debrief.get("n2")["received_on"] == (GOT - timedelta(days=1)).isoformat()


def test_a_held_debrief_email_is_not_cancelled_for_a_lost_bid(client):
    from scanner.db import deadline_alerts
    seed(notice("n1"))
    _lost()
    client.put("/opportunities/n1/debrief", headers=OWNER, json={"received_on": GOT.isoformat()})
    row = _active_debrief_rows()[0]
    with engine.begin() as c:
        c.execute(insert(deadline_alerts).values(deadline_id=row.id, notice_id="n1", profile_id=PID, kind="OTHER",
                                                 slot="debrief", threshold="72h", deadline_at=row.at,
                                                 email_status="digest"))
    with engine.connect() as c:
        live, covered, expired, cancelled = deadlines._resolve_held(c, PID, datetime.now(timezone.utc) - timedelta(days=5))
    assert [h.notice_id for h in live] == ["n1"] and cancelled == []
