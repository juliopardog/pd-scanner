"""Bid tracking part 1: Mark submitted. Julio's four bots may mark and read it, price included;
the price stays out of facts, events and briefs."""
import json
from datetime import date, timedelta

import pytest
from sqlalchemy import select, update

from scanner import submitted
from scanner.db import bid_facts, bot_events, engine, opportunities, submitted_bids
from scanner.deadlines import today_et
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


def test_a_bot_that_cant_set_other_statuses_still_sets_bid_when_it_marks(client, monkeypatch):
    from scanner.config import settings
    monkeypatch.setattr(settings, "bot_status_setters", ())        # like Bid Writer and Geoffrey
    seed(notice("n1"), notice("n2"))
    r = client.put("/opportunities/n1/submitted", headers=BOT, json=BODY)
    assert r.status_code == 200 and "status_proposed" not in r.json()
    assert client.get("/opportunities/n1/brief", headers=BOT).json()["status"]["status"] == "bid"
    assert client.post("/opportunities/n2/feedback", headers=BOT, json={"label": "no_bid"}).status_code == 403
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
    # The app judges "future" by Julio's Eastern day; between 7 PM and midnight ET
    # the UTC runner's date.today() is already tomorrow there.
    later = today_et().isoformat()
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


# ---------------------------------------- market research responses and stale bids ---

SOURCES = dict(type="Sources Sought", base_type="Sources Sought")


def _status(nid):
    from scanner.bidrecord import julio_status
    with engine.connect() as c:
        s = julio_status(c, nid)
    return s and s["status"]


def _open_facts(nid):
    with engine.connect() as c:
        return [f.summary for f in c.execute(select(bid_facts).where(
            bid_facts.c.notice_id == nid, bid_facts.c.superseded_by_id.is_(None))).all()]


def _ids(rows):
    return [r["notice_id"] for r in rows]


@pytest.mark.parametrize("args, kind", [
    (("Sources Sought", None, "Carpet", "36C24227Q0191"), "response"),
    ((" sources sought ", None, None, None), "response"),
    (("Modification", "Presolicitation", "Carpet", None), "response"),
    ((None, "Special Notice", "Carpet", None), "response"),
    # SAM keeps the original type in base_type: these are real solicitations now.
    (("Solicitation", "Presolicitation", "Carpet", None), "bid"),
    (("Combined Synopsis/Solicitation", "Sources Sought", "Carpet", None), "bid"),
    (("Award Notice", "Presolicitation", "Carpet", None), "bid"),
    (("Solicitation", "Solicitation", "RFI Digital Document Review, Clearance, and Workflow Management",
      "PE-77353-NONST-2027-000000030"), "response"),
    (("Solicitation", None, "Request for Information: network refresh", None), "response"),
    (("Solicitation", None, "Market Survey for flooring", None), "response"),
    (("Solicitation", None, "Network refresh", "RFI-27-001"), "response"),
    (("Solicitation", None, "Network refresh", "GA-27-RFI"), "response"),
    (("Solicitation", None, "Network refresh", "RFI2027"), "response"),
    (("Combined Synopsis/Solicitation", "Combined Synopsis/Solicitation", "RFQ: 12 laptops", "FA8601-27-Q-0001"), "bid"),
    (("Solicitation", None, "RFID readers and tags", "RFID-2027"), "bid"),
    (("Solicitation", None, "Request for Information Technology Support Services", None), "bid"),
    ((None, None, None, None), "bid"),
])
def test_classify(args, kind):
    assert submitted.classify(*args) == kind


def test_a_sources_sought_answer_is_a_response_not_a_bid(client):
    seed(notice("n1", **SOURCES), notice("n2", **SOURCES), notice("n3", **SOURCES))
    out = client.put("/opportunities/n1/submitted", headers=BOT, json=BODY).json()
    assert out["kind"] == "response" and _status("n1") == "research"
    assert _open_facts("n1") == [f"Julio sent a market research response on {BODY['submitted_on']} to Dana Reyes."]
    # "bid" is corrected; any other call Julio made stands.
    client.post("/opportunities/n2/feedback", headers=OWNER, json={"label": "bid"})
    client.post("/opportunities/n3/feedback", headers=OWNER, json={"label": "interested"})
    for nid in ("n2", "n3"):
        assert client.put(f"/opportunities/{nid}/submitted", headers=OWNER, json=BODY).status_code == 200
    assert _status("n2") == "research" and _status("n3") == "interested"
    assert submitted.list_all() == [] and sorted(_ids(submitted.list_responses())) == ["n1", "n2", "n3"]
    assert client.put("/opportunities/n1/submitted/stale", headers=OWNER, json={}).status_code == 409


def test_a_real_solicitation_is_still_a_bid(client):
    seed(notice("n1"))
    assert client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY).json()["kind"] == "bid"
    assert _status("n1") == "bid"
    assert _ids(submitted.list_all()) == ["n1"] and submitted.list_responses() == []


def _as_before_the_split(client, nid):
    """A market research answer the way the old code stored it: a bid, with no kind."""
    client.put(f"/opportunities/{nid}/submitted", headers=OWNER, json=BODY)
    with engine.begin() as c:
        c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == nid).values(kind=None))
        c.execute(update(opportunities).where(opportunities.c.notice_id == nid).values(**SOURCES))


def test_backfill_moves_old_responses_out_of_revenue_once(client):
    seed(notice("n1"), notice("n2"), notice("n3"))
    _as_before_the_split(client, "n1")
    _as_before_the_split(client, "n3")
    client.post("/opportunities/n3/feedback", headers=OWNER, json={"label": "lost"})
    client.put("/opportunities/n2/submitted", headers=OWNER, json=BODY)
    assert _ids(submitted.list_all()).count("n1") == 1               # NULL reads as a bid until then
    assert submitted.backfill_kinds() == {"checked": 3, "to_response": 2, "to_bid": 0, "status_reverted": 1}
    assert (_status("n1"), _status("n2"), _status("n3")) == ("research", "bid", "lost")
    assert _ids(submitted.list_all()) == ["n2"]
    assert _open_facts("n1") == [f"Julio sent a market research response on {BODY['submitted_on']} to Dana Reyes."]
    assert submitted.backfill_kinds() == {"checked": 3, "to_response": 0, "to_bid": 0, "status_reverted": 0}


def test_backfill_never_moves_a_sent_response_back_into_revenue(client):
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    with engine.begin() as c:                       # a response row whose notice later became a real solicitation
        c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == "n1").values(kind="response"))
    assert submitted.backfill_kinds()["to_bid"] == 0
    assert _ids(submitted.list_responses()) == ["n1"] and submitted.list_all() == []


def test_startup_runs_the_backfill_and_survives_it_failing(client, monkeypatch):
    from scanner.db import init_db
    seed(notice("n1"))
    _as_before_the_split(client, "n1")
    init_db()
    assert _ids(submitted.list_responses()) == ["n1"]

    def boom():
        raise RuntimeError("no")
    monkeypatch.setattr(submitted, "backfill_kinds", boom)
    init_db()


def test_backfill_command_prints_the_counts(client, capsys):
    seed(notice("n1"))
    _as_before_the_split(client, "n1")
    assert submitted.main(["backfill"]) == 0
    assert json.loads(capsys.readouterr().out)["to_response"] == 1


def test_an_older_database_gets_the_new_columns():
    from sqlalchemy import inspect, text
    from scanner.db import ensure_schema
    new = ("kind", "stale_at", "stale_by", "stale_note")
    with engine.begin() as c:
        for name in new:
            c.execute(text(f"ALTER TABLE submitted_bids DROP COLUMN {name}"))
    ensure_schema()
    assert set(new) <= {c["name"] for c in inspect(engine).get_columns("submitted_bids")}


def test_undoing_a_bot_update_after_the_backfill_keeps_the_response_wording(client):
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    client.put("/opportunities/n1/submitted", headers=BOT,
               json={"submitted_on": BODY["submitted_on"], "contracting_officer": "Sam Ortiz"})
    with engine.begin() as c:                                        # saved before the split: no kind yet
        c.execute(update(opportunities).where(opportunities.c.notice_id == "n1").values(**SOURCES))
        c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == "n1").values(kind=None))
    submitted.backfill_kinds()
    assert client.post("/opportunities/n1/submitted/undo-bot", headers=OWNER).json()["result"] == "restored"
    assert _open_facts("n1") == [f"Julio sent a market research response on {BODY['submitted_on']} to Dana Reyes."]


def test_stale_leaves_the_submitted_list_and_comes_back(client):
    seed(notice("n1"), notice("n2"))
    assert client.put("/opportunities/n1/submitted/stale", headers=OWNER, json={}).status_code == 404
    client.put("/opportunities/n1/submitted", headers=BOT, json=BODY)
    before = client.get("/opportunities/n1/submitted", headers=OWNER).json()["submitted"]
    r = client.put("/opportunities/n1/submitted/stale", headers=BOT, json={"note": "nothing on USAspending"})
    assert r.status_code == 200 and r.json()["stale_at"] and r.json()["stale_by"] == "grok-test"
    assert "before_bot" not in r.json()
    assert submitted.list_all() == [] and _ids(submitted.list_stale()) == ["n1"]
    assert submitted.list_stale()[0]["stale_note"] == "nothing on USAspending"
    assert "Marked stale: no award found (nothing on USAspending)." in _open_facts("n1")
    assert _status("n1") == "bid"
    # Marking it submitted again keeps the flag, and the flag never re-dates the mark.
    assert submitted.get("n1")["updated_at"] == before["updated_at"]
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    assert _ids(submitted.list_stale()) == ["n1"]
    r = client.delete("/opportunities/n1/submitted/stale", headers=OWNER)
    assert r.status_code == 200 and r.json()["stale_at"] is None and r.json()["stale_note"] is None
    assert _ids(submitted.list_all()) == ["n1"] and submitted.list_stale() == []
    assert not [f for f in _open_facts("n1") if f.startswith("Marked stale")]
    # The note is optional, and so is the body.
    assert client.put("/opportunities/n1/submitted/stale", headers=OWNER).status_code == 200
    assert "Marked stale: no award found." in _open_facts("n1")
    assert client.put("/opportunities/n1/submitted/stale", headers=OWNER, json={"note": "x" * 501}).status_code == 422


def test_only_julio_and_submit_markers_set_stale(client, monkeypatch):
    from scanner.config import settings
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    monkeypatch.setattr(settings, "bot_submit_markers", ())
    assert client.put("/opportunities/n1/submitted/stale", headers=BOT, json={}).status_code == 403
    assert client.delete("/opportunities/n1/submitted/stale", headers=BOT).status_code == 403


def test_submitted_bids_has_three_lists(client):
    seed(notice("n1"), notice("n2", **SOURCES), notice("n3"))
    for nid in ("n1", "n2", "n3"):
        client.put(f"/opportunities/{nid}/submitted", headers=OWNER, json=BODY)
    client.put("/opportunities/n3/submitted/stale", headers=OWNER, json={"note": "quiet"})
    out = client.get("/submitted-bids", headers=OWNER).json()
    assert {k: _ids(v) for k, v in out.items()} == {"items": ["n1"], "responses": ["n2"], "stale": ["n3"]}
    assert {"kind", "stale_at", "stale_note", "title", "award_watch"} <= set(out["items"][0])
    bots = client.get("/submitted-bids", headers=BOT).json()
    for rows in bots.values():
        assert "before_bot" not in rows[0] and "title" in rows[0]["untrusted_fields"]


def test_award_watch_skips_responses_but_keeps_stale_bids(client):
    from scanner import award_watch
    seed(notice("n1"), notice("n2", **SOURCES), notice("n3"))
    for nid in ("n1", "n2", "n3"):
        client.put(f"/opportunities/{nid}/submitted", headers=OWNER, json=BODY)
    client.put("/opportunities/n3/submitted/stale", headers=OWNER, json={})
    with engine.begin() as c:                                        # not backfilled yet: still watched
        c.execute(update(submitted_bids).where(submitted_bids.c.notice_id == "n1").values(kind=None))
    assert sorted(award_watch.due()) == ["n1", "n3"]
