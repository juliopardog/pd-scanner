"""Dec 23: Approvals clean-up and group decisions. The scanner no longer drafts
quote requests for dead leads, withdraws the ones it drafted, never reopens what
Julio decided, and Approve these / Clear the no-bid ones work as single taps
would, with their checks. Nothing is sent to anyone."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import actions, approvals_bulk, sourcing
from scanner import api as api_mod
from scanner.config import load_profiles
from scanner.db import action_events, action_items, engine, feedback, metadata, notice_summaries, scores
from test_sourcing_dec22 import TD_REP, _hardware_lead, _lc, _rep

OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
NOW = datetime.now(timezone.utc)
PID = "pardo-digital"


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    monkeypatch.setattr(actions, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(sourcing, "for_notices", lambda ids, lcs=None: {
        i: sourcing.verdict(_lc(["Dell"])) for i in ids})
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        yield c


def label(nid, lab, author="julio"):
    with engine.begin() as c:
        c.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=lab, author=author))


def items():
    with engine.connect() as c:
        return {r.notice_id: r for r in c.execute(select(action_items))}


def stage_bot_item(nid, **kw):
    data = {"notice_id": nid, "title": f"RFQ for {nid}", "summary": "Send it?", "action_type": "supplier_rfq",
            "recipients": ["sales@sup.example"], "qa_status": "pass",
            "deadline_at": (NOW + timedelta(days=3)).isoformat()}
    data.update(kw)
    _, out = actions.stage(data, "bidsculper", "bot", resolve=lambda n: n)
    return out["id"]


def test_no_quote_request_for_a_no_bid_lead():
    _rep()
    _hardware_lead("live")
    _hardware_lead("dead")
    label("dead", "no_bid")
    out = sourcing.stage_quote_requests(load_profiles())
    assert out["staged"] == 1 and out["dead_lead"] == 1
    assert set(items()) == {"live"}


def test_no_quote_request_without_a_rep_email():
    _hardware_lead("h1")
    out = sourcing.stage_quote_requests(load_profiles())
    assert out["staged"] == 0 and out["no_rep_email"] == 1 and out["add_rep_email_for"] == ["TD SYNNEX"]
    assert items() == {}


def test_a_rewrite_never_reopens_what_julio_approved():
    _rep()
    _hardware_lead("h1")
    sourcing.stage_quote_requests(load_profiles())
    aid = items()["h1"].id
    actions.change(aid, {"status": "approved"}, "julio", "owner", True, lambda n: n)
    with engine.begin() as c:     # the summary is rewritten: the draft text would change
        s = c.execute(select(notice_summaries.c.summary).where(notice_summaries.c.notice_id == "h1")).scalar()
        s = dict(s, delivery="60 days after order")
        c.execute(update(notice_summaries).where(notice_summaries.c.notice_id == "h1").values(summary=s))
    out = sourcing.stage_quote_requests(load_profiles())
    assert out["decided_kept"] == 1
    row = items()["h1"]
    assert row.status == "approved" and "30 days after order" in row.summary


def test_no_second_request_to_a_distributor_already_asked():
    _rep()
    _hardware_lead("h1")
    aid = stage_bot_item("h1", title="Quote request to TD SYNNEX (Kori)", recipients=[TD_REP])
    actions.change(aid, {"status": "approved"}, "julio", "owner", True, lambda n: n)
    out = sourcing.stage_quote_requests(load_profiles())
    assert out["already_asked"] == 1 and out["staged"] == 0


def test_the_scan_withdraws_its_own_drafts_on_dead_leads_and_they_come_back():
    _rep()
    _hardware_lead("h1")
    _hardware_lead("h2")
    sourcing.stage_quote_requests(load_profiles())
    bot_id = stage_bot_item("h1", external_key="bot-h1")
    label("h1", "no_bid")
    out = approvals_bulk.archive_dead_drafts()
    assert out["archived"] == 1
    with engine.connect() as c:
        rows = {r.id: r for r in c.execute(select(action_items))}
        notes = [e.note for e in c.execute(select(action_events).where(action_events.c.event == "archived"))]
    assert rows[bot_id].archived_at is None            # a bot's own item is the bot's to withdraw
    scanner_h1 = next(r for r in rows.values() if r.notice_id == "h1" and r.created_by == "scanner")
    assert scanner_h1.archived_at is not None and scanner_h1.status == "pending"
    assert notes == ["Cleared without sending: lead marked no-bid."]
    label("h1", "interested")                          # Julio changes his mind: the draft comes back
    sourcing.stage_quote_requests(load_profiles())
    with engine.connect() as c:
        assert c.execute(select(action_items.c.archived_at).where(action_items.c.id == scanner_h1.id)).scalar() is None


def test_the_scan_withdraws_its_drafts_with_no_email():
    _hardware_lead("h1")
    with engine.begin() as c:       # an old draft from before Dec 23, with a name and no address
        c.execute(insert(action_items).values(
            external_key="scanner:quote:h1:v1:td-synnex", notice_id="h1", title="Quote request to TD SYNNEX",
            action_type="supplier_rfq", owner_bot="bidsculper", summary="x", status="pending", content_version=1,
            recipients=["TD SYNNEX (no rep email on the Distributors page yet)"], qa_status="unverified",
            created_by="scanner", updated_by="scanner", created_at=NOW, updated_at=NOW))
    assert approvals_bulk.archive_dead_drafts()["no_email"] == 1
    _rep()                                              # the rep's email is added: it comes back
    sourcing.stage_quote_requests(load_profiles())
    row = items()["h1"]
    assert row.archived_at is None and row.recipients == [TD_REP]


def test_rejected_or_past_due_leads_are_dead_but_marked_ones_are_not():
    _hardware_lead("rej")
    _hardware_lead("kept")
    _hardware_lead("old", deadline_days=-1)
    with engine.begin() as c:
        c.execute(update(scores).where(scores.c.notice_id.in_(["rej", "kept"]))
                  .values(rejected_by="out_of_capability", bucket="not_useful"))
    label("kept", "bid")
    with engine.connect() as c:
        dead = approvals_bulk.dead_leads(c, ["rej", "kept", "old"])
    assert set(dead) == {"rej", "old"} and "rejected" in dead["rej"] and dead["old"] == "deadline passed"


def test_approve_these_takes_only_items_that_pass_every_check(client):
    _hardware_lead("a")
    _hardware_lead("b")
    _hardware_lead("c")
    _hardware_lead("d")
    good = stage_bot_item("a")
    no_email = stage_bot_item("b", recipients=["TD SYNNEX"])
    unchecked = stage_bot_item("c", qa_status="unverified")
    dead = stage_bot_item("d")
    label("d", "no_bid")
    r = client.get("/actions/bulk", headers=OWNER)
    assert r.status_code == 200
    b = r.json()
    assert b["approvable_ids"] == [good] and b["dead_ids"] == [dead]
    assert {x["reason"]: x["count"] for x in b["left_for_you"]} == {
        "no recipient email": 1, "QA not checked": 1, "lead marked no-bid": 1}
    assert client.post("/actions/approve-many", headers=BOT, json={"ids": [good]}).status_code == 403
    r = client.post("/actions/approve-many", headers=OWNER,
                    json={"ids": [good, no_email, unchecked, dead], "note": "go"})
    assert r.status_code == 200
    out = r.json()
    assert out["counts"] == {"decided": 1, "skipped": 3}
    with engine.connect() as c:
        st = dict(c.execute(select(action_items.c.id, action_items.c.status)).all())
        ev = c.execute(select(action_events).where(action_events.c.action_id == good,
                                                   action_events.c.event == "status")).first()
    assert st == {good: "approved", no_email: "pending", unchecked: "pending", dead: "pending"}
    assert ev.actor == "julio" and ev.to_status == "approved" and ev.note == "go"


def test_clear_the_no_bid_ones(client):
    _hardware_lead("a")
    _hardware_lead("d")
    keep = stage_bot_item("a")
    dead = stage_bot_item("d")
    label("d", "not_interested")
    assert client.post("/actions/clear-dead", headers=BOT).status_code == 403
    out = client.post("/actions/clear-dead", headers=OWNER).json()
    assert out["counts"] == {"cleared": 1, "skipped": 0}
    with engine.connect() as c:
        arch = dict(c.execute(select(action_items.c.id, action_items.c.archived_at)).all())
    assert arch[keep] is None and arch[dead] is not None
