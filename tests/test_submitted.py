"""Bid tracking part 1: Mark submitted. Julio's price never reaches a bot."""
import json
from datetime import date, timedelta

from sqlalchemy import select

from scanner.db import bot_events, engine, submitted_bids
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


def test_only_julio_can_mark_or_read_it(client):
    seed(notice("n1"))
    assert client.put("/opportunities/n1/submitted", headers=BOT, json=BODY).status_code == 403
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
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
