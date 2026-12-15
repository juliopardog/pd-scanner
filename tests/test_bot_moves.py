"""A bot's no-bid is held a day in "Bot decided"; Julio sees every bot move and can undo it."""
from datetime import timedelta

from sqlalchemy import select, update

from scanner import credentials
from scanner.config import settings
from scanner.db import bot_events, engine, feedback, utcnow
from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)


def _new(client):
    r = client.get("/opportunities", headers=OWNER, params={"mine": "true", "unanswered": "true"}).json()
    return {o["notice_id"] for o in r["items"]}


def _rejected(client):
    r = client.get("/opportunities", headers=OWNER, params={"mine": "true", "rejected": "true"}).json()
    return {o["notice_id"] for o in r["items"]}


def _age(notice_id, hours):
    with engine.begin() as c:
        c.execute(update(feedback).where(feedback.c.notice_id == notice_id)
                  .values(created_at=utcnow() - timedelta(hours=hours)))


def test_bot_no_bid_is_held_for_a_day(client):
    seed(notice("n1"))
    assert client.post("/opportunities/n1/status", headers=BOT,
                       json={"status": "no_bid", "note": "Too far."}).status_code == 201
    assert "n1" in _new(client) and "n1" not in _rejected(client)
    assert client.get("/opportunities/n1/brief", headers=OWNER).json()["status"] is None
    moves = client.get("/bot-moves", headers=OWNER).json()
    item = next(i for i in moves["items"] if i["notice_id"] == "n1")
    assert item["held"] and item["status"] == "no_bid" and item["by"] == "grok-test" and item["counts_at"]
    assert moves["counts"]["held"] == 1
    # After the hold it counts as his answer.
    _age("n1", 25)
    assert "n1" not in _new(client) and "n1" in _rejected(client)
    assert client.get("/opportunities/n1/brief", headers=OWNER).json()["status"]["status"] == "no_bid"
    item = next(i for i in client.get("/bot-moves", headers=OWNER, params={"hours": 48}).json()["items"])
    assert not item["held"]


def test_other_bot_labels_and_julios_own_count_at_once(client):
    seed(notice("n1"), notice("n2"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"})
    client.post("/opportunities/n2/feedback", headers=OWNER, json={"label": "no_bid"})
    assert not _new(client) & {"n1", "n2"}
    assert "n2" in _rejected(client)
    held = [i for i in client.get("/bot-moves", headers=OWNER).json()["items"] if i["held"]]
    assert held == []


def test_keep_now_by_answering_yourself(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "not_interested"})
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "not_interested"})
    assert "n1" in _rejected(client)


def test_undo_puts_the_bid_back(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "interested"})
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"})
    assert client.get("/opportunities/n1/brief", headers=OWNER).json()["status"]["status"] == "bid"
    fid = client.get("/bot-moves", headers=OWNER).json()["items"][0]["id"]
    r = client.post(f"/bot-moves/{fid}/undo", headers=OWNER)
    assert r.status_code == 200 and r.json()["status_now"]["status"] == "interested"
    assert client.get("/opportunities/n1/brief", headers=OWNER).json()["status"]["status"] == "interested"
    assert client.post(f"/bot-moves/{fid}/undo", headers=OWNER).status_code == 200      # twice is harmless
    item = client.get("/bot-moves", headers=OWNER).json()["items"][0]
    assert item["undone_at"] and item["undone_by"] == "julio"
    with engine.connect() as c:
        ev = c.execute(select(bot_events.c.event, bot_events.c.payload)
                       .where(bot_events.c.notice_id == "n1").order_by(bot_events.c.id.desc())).first()
    assert ev.event == "status.changed" and ev.payload["undone_feedback_id"] == fid


def test_undo_of_held_no_bid_never_counts(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    fid = client.get("/bot-moves", headers=OWNER).json()["items"][0]["id"]
    client.post(f"/bot-moves/{fid}/undo", headers=OWNER)
    _age("n1", 30)
    assert "n1" in _new(client) and "n1" not in _rejected(client)


def test_only_julio_sees_and_undoes(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"})
    assert client.get("/bot-moves", headers=BOT).status_code == 403
    fid = client.get("/bot-moves", headers=OWNER).json()["items"][0]["id"]
    assert client.post(f"/bot-moves/{fid}/undo", headers=BOT).status_code == 403
    bs = {"Authorization": f"Bearer {credentials.create('bidsculper')}"}
    assert client.post(f"/bot-moves/{fid}/undo", headers=bs).status_code == 403
    assert client.post("/bot-moves/99999/undo", headers=OWNER).status_code == 404


def test_julios_own_change_is_not_undoable_here(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "bid"})
    with engine.connect() as c:
        fid = c.execute(select(feedback.c.id)).scalar()
    assert client.post(f"/bot-moves/{fid}/undo", headers=OWNER).status_code == 400


def test_hold_can_be_turned_off(client, monkeypatch):
    seed(notice("n1"))
    monkeypatch.setattr(settings, "bot_hold_hours", 0)
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    assert "n1" in _rejected(client)


def test_brief_has_the_recap_and_the_hold_list():
    from pathlib import Path
    brief = (Path(__file__).resolve().parent.parent / "scanner/static/js/views/brief.js").read_text(encoding="utf-8")
    assert '"Bot decided"' in brief and '"/bot-moves"' in brief and "/undo`" in brief


def test_keep_resolves_the_held_move_and_undo_is_refused_after(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    item = next(i for i in client.get("/bot-moves", headers=OWNER).json()["items"] if i["notice_id"] == "n1")
    assert item["held"] and not item["replaced"]
    # Keep = Julio sets the same status himself.
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "no_bid"})
    moves = client.get("/bot-moves", headers=OWNER).json()
    item = next(i for i in moves["items"] if i["id"] == item["id"])
    assert item["replaced"] and not item["held"] and moves["counts"]["held"] == 0
    r = client.post(f"/bot-moves/{item['id']}/undo", headers=OWNER)
    assert r.status_code == 409
    assert "n1" in _rejected(client)


def test_notice_page_shows_the_status_that_counts(client):
    seed(notice("n1"), notice("n2"))
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "interested"})
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    d = client.get("/opportunities/n1", headers=OWNER).json()
    assert d["status_now"]["status"] == "interested"            # the bot's no-bid is on hold
    assert [f["held"] for f in d["feedback"]] == [False, True]
    client.post("/opportunities/n2/feedback", headers=BOT, json={"label": "bid"})
    fid = next(i["id"] for i in client.get("/bot-moves", headers=OWNER).json()["items"] if i["notice_id"] == "n2")
    client.post(f"/bot-moves/{fid}/undo", headers=OWNER)
    assert client.get("/opportunities/n2", headers=OWNER).json()["status_now"] is None


def test_a_held_rejection_does_not_block_undo_of_the_status_that_counts(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"})
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})     # on hold
    items = [i for i in client.get("/bot-moves", headers=OWNER).json()["items"] if i["notice_id"] == "n1"]
    bid = next(i for i in items if i["status"] == "bid")
    assert not bid["replaced"]
    assert client.get("/opportunities/n1", headers=OWNER).json()["status_now"]["status"] == "bid"
    assert client.post(f"/bot-moves/{bid['id']}/undo", headers=OWNER).status_code == 200


def test_a_rejection_replaces_the_earlier_status_once_its_hold_ends(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"})
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    _age("n1", 25)
    items = [i for i in client.get("/bot-moves", headers=OWNER, params={"hours": 48}).json()["items"]
             if i["notice_id"] == "n1"]
    bid = next(i for i in items if i["status"] == "bid")
    assert bid["replaced"] and client.post(f"/bot-moves/{bid['id']}/undo", headers=OWNER).status_code == 409
