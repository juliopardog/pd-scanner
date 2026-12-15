"""Bid tracking part 1: Mark submitted. Julio's four bots may mark and read it, price included;
the price stays out of facts, events and briefs."""
import json
from datetime import date, timedelta

from sqlalchemy import select

from scanner.db import bid_facts, bot_events, engine, submitted_bids
from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

BODY = {"submitted_on": (date.today() - timedelta(days=1)).isoformat(), "total_price": 48250.5,
        "proposal_file": "NOAA carpet proposal v3.pdf", "contracting_officer": "Dana Reyes"}


def test_mark_submitted_sets_bid_and_tells_bots_without_the_price(client):
    seed(notice("n1"))
    r = client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    assert r.status_code == 200 and r.json()["total_price"] == 48250.5 and r.json()["fact_id"]
    brief = client.get("/opportunities/n1/brief", headers=BOT).json()
    assert brief["status"]["status"] == "bid"
    text = json.dumps(brief)
    assert "Dana Reyes" in text and "48250" not in text and "48,250" not in text
    with engine.connect() as c:
        events = json.dumps([e.payload for e in c.execute(select(bot_events)).all()])
    assert "48250" not in events


def test_julio_and_his_bots_can_read_it_price_included(client, monkeypatch):
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    assert client.get("/opportunities/n1/submitted", headers=BOT).json()["submitted"]["total_price"] == 48250.5
    assert client.get("/submitted-bids", headers=BOT).json()["items"][0]["total_price"] == 48250.5
    from scanner.config import settings
    monkeypatch.setattr(settings, "bot_submit_markers", ())        # a bot not on the list
    for path in ("/opportunities/n1/submitted", "/submitted-bids"):
        assert client.get(path, headers=BOT).status_code == 403
    items = client.get("/submitted-bids", headers=OWNER).json()["items"]
    assert [i["notice_id"] for i in items] == ["n1"] and items[0]["title"]


def test_correcting_it_supersedes_the_old_fact_and_keeps_one_row(client):
    seed(notice("n1"))
    first = client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY).json()
    same = client.put("/opportunities/n1/submitted", headers=OWNER, json={**BODY, "total_price": 47000}).json()
    assert same["fact_id"] == first["fact_id"]                       # price-only change: bots see nothing new
    moved = client.put("/opportunities/n1/submitted", headers=OWNER,
                       json={**BODY, "contracting_officer": "Sam Ortiz"}).json()
    assert moved["fact_id"] != first["fact_id"]
    facts = client.get("/opportunities/n1/brief", headers=BOT).json()["facts"]
    assert "Sam Ortiz" in json.dumps(facts) and "Dana Reyes" not in json.dumps(facts)
    with engine.connect() as c:
        assert len(c.execute(select(submitted_bids)).all()) == 1


def test_checks_and_undo(client):
    seed(notice("n1"))
    future = {**BODY, "submitted_on": (date.today() + timedelta(days=2)).isoformat()}
    assert client.put("/opportunities/n1/submitted", headers=OWNER, json=future).status_code == 422
    assert client.put("/opportunities/n1/submitted", headers=OWNER,
                      json={**BODY, "total_price": -1}).status_code == 422
    assert client.put("/opportunities/nope/submitted", headers=OWNER, json=BODY).status_code == 404
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    assert client.delete("/opportunities/n1/submitted", headers=OWNER).json() == {"ok": True}
    assert client.get("/opportunities/n1/submitted", headers=OWNER).json() == {"submitted": None}
    assert client.get("/opportunities/n1/brief", headers=OWNER).json()["status"]["status"] == "bid"


def test_undo_replaces_the_bots_fact_with_a_correction(client):
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    assert client.delete("/opportunities/n1/submitted", headers=OWNER).json() == {"ok": True}
    facts = json.dumps(client.get("/opportunities/n1/brief", headers=BOT).json()["facts"])
    assert "entered by mistake" in facts and "Julio submitted the bid on" not in facts
    again = client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY).json()
    facts = client.get("/opportunities/n1/brief", headers=BOT).json()["facts"]
    assert again["fact_id"] and "Julio submitted the bid on" in json.dumps(facts)
    assert client.delete("/opportunities/nope/submitted", headers=OWNER).status_code == 404


def test_today_is_julios_eastern_day():
    from datetime import datetime
    from scanner.deadlines import ET, today_et
    assert today_et() == datetime.now(ET).date()


def test_a_bot_can_mark_it_and_read_the_price_but_it_stays_out_of_briefs(client):
    seed(notice("n1"))
    r = client.put("/opportunities/n1/submitted", headers=BOT, json=BODY)
    assert r.status_code == 200
    out = r.json()
    assert out["total_price"] == 48250.5 and out["price_saved"] is True and out["marked_by"] == "grok-test"
    assert client.get("/opportunities/n1/submitted", headers=OWNER).json()["submitted"]["total_price"] == 48250.5
    brief = client.get("/opportunities/n1/brief", headers=BOT).json()
    assert brief["status"]["status"] == "bid" and "48250" not in json.dumps(brief)
    with engine.connect() as c:
        events = json.dumps([e.payload for e in c.execute(select(bot_events)).all()])
    assert "48250" not in events
    # Only Julio takes it back.
    assert client.delete("/opportunities/n1/submitted", headers=BOT).status_code == 403


def test_a_bot_mark_keeps_what_julio_entered(client):
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    r = client.put("/opportunities/n1/submitted", headers=BOT, json={"submitted_on": BODY["submitted_on"]})
    assert r.status_code == 200 and r.json()["price_saved"] is True
    row = client.get("/opportunities/n1/submitted", headers=OWNER).json()["submitted"]
    assert row["total_price"] == 48250.5 and row["contracting_officer"] == "Dana Reyes"
    assert row["proposal_file"] == "NOAA carpet proposal v3.pdf"


def test_a_bot_that_cant_set_statuses_marks_it_and_proposes_the_status(client, monkeypatch):
    from scanner.config import settings
    monkeypatch.setattr(settings, "bot_status_setters", ())        # like Bid Writer and Geoffrey
    seed(notice("n1"), notice("n2"))
    r = client.put("/opportunities/n1/submitted", headers=BOT, json=BODY)
    assert r.status_code == 200 and r.json()["status_proposed"] is True
    assert client.get("/opportunities/n1/submitted", headers=OWNER).json()["submitted"]["total_price"] == 48250.5
    brief = client.get("/opportunities/n1/brief", headers=BOT).json()
    assert not brief["status"] or brief["status"]["status"] != "bid"         # the status waits for Julio
    props = client.get("/status-proposals", headers=OWNER, params={"notice_id": "n1"}).json()
    props = props.get("items", props) if isinstance(props, dict) else props
    assert [(p["status"], p["author"]) for p in props] == [("bid", "grok-test")]
    monkeypatch.setattr(settings, "bot_submit_markers", ())        # a bot not on the list
    r = client.put("/opportunities/n2/submitted", headers=BOT, json=BODY)
    assert r.status_code == 403 and "can't mark or read submitted bids" in r.json()["detail"]
    assert client.get("/opportunities/n2/submitted", headers=OWNER).json() == {"submitted": None}


def test_bots_see_agency_text_labelled(client):
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    item = client.get("/submitted-bids", headers=BOT).json()["items"][0]
    assert "title" in item["untrusted_fields"] and item["untrusted_notice"]
    assert "untrusted_fields" not in client.get("/submitted-bids", headers=OWNER).json()["items"][0]


def test_bot_mark_shows_in_bots_changed_until_julio_undoes_or_remarks_it(client):
    seed(notice("n1"), notice("n2"))
    client.put("/opportunities/n1/submitted", headers=BOT, json=BODY)
    client.put("/opportunities/n2/submitted", headers=OWNER, json=BODY)
    items = [i for i in client.get("/bot-moves", headers=OWNER).json()["items"] if i["kind"] == "submitted"]
    assert [i["notice_id"] for i in items] == ["n1"]
    assert items[0]["by"] == "grok-test"
    assert client.delete("/opportunities/n1/submitted", headers=OWNER).json() == {"ok": True}
    assert not [i for i in client.get("/bot-moves", headers=OWNER).json()["items"] if i["kind"] == "submitted"]
    client.put("/opportunities/n1/submitted", headers=BOT, json=BODY)
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)        # Julio's own mark: his now
    assert not [i for i in client.get("/bot-moves", headers=OWNER).json()["items"] if i["kind"] == "submitted"]


def test_a_bot_can_add_a_bid_from_outside_sam_and_mark_it(client):
    r = client.post("/opportunities", headers=BOT, json={"title": "Website support RFP", "notice_id": "arc-rfp804",
                                                        "solicitation_number": "RFP804"})
    assert r.status_code == 201
    assert client.put("/opportunities/arc-rfp804/submitted", headers=BOT,
                      json={"submitted_on": BODY["submitted_on"]}).status_code == 200
    items = client.get("/submitted-bids", headers=OWNER).json()["items"]
    assert [i["notice_id"] for i in items] == ["arc-rfp804"]


def test_undoing_a_bot_update_puts_julios_record_back(client):
    seed(notice("n1"))
    mine = client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY).json()
    later = date.today().isoformat()
    r = client.put("/opportunities/n1/submitted", headers=BOT, json={"submitted_on": later,
                                                                     "contracting_officer": "Sam Ortiz"})
    assert r.status_code == 200 and "before_bot" not in r.json()
    client.put("/opportunities/n1/submitted", headers=BOT, json={"submitted_on": later})   # a second bot mark
    items = [i for i in client.get("/bot-moves", headers=OWNER).json()["items"] if i["kind"] == "submitted"]
    assert items[0]["restores"] and items[0]["note"].startswith("Updated your submitted record")
    r = client.post("/opportunities/n1/submitted/undo-bot", headers=OWNER)
    assert r.json()["ok"] and r.json()["result"] == "restored"
    back = client.get("/opportunities/n1/submitted", headers=OWNER).json()["submitted"]
    for k in ("submitted_on", "total_price", "proposal_file", "contracting_officer"):
        assert back[k] == mine[k]
    assert back["before_bot"] is None
    with engine.connect() as c:
        open_facts = [f.summary for f in c.execute(select(bid_facts).where(
            bid_facts.c.notice_id == "n1", bid_facts.c.superseded_by_id.is_(None))).all()]
    assert [f for f in open_facts if "submitted" in f] == [f"Julio submitted the bid on {BODY['submitted_on']} to Dana Reyes."]
    assert not [i for i in client.get("/bot-moves", headers=OWNER).json()["items"] if i["kind"] == "submitted"]
    assert client.post("/opportunities/n1/submitted/undo-bot", headers=OWNER).status_code == 409   # nothing left


def test_undoing_a_bot_made_record_removes_it_and_only_julio_can(client):
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=BOT, json=BODY)
    assert client.post("/opportunities/n1/submitted/undo-bot", headers=BOT).status_code == 403
    assert client.post("/opportunities/n1/submitted/undo-bot", headers=OWNER).json()["result"] == "removed"
    assert client.get("/opportunities/n1/submitted", headers=OWNER).json()["submitted"] is None
