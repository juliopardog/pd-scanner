"""Recheck before acting: an amendment makes a bot's held no-bid or pending
proposal stale, and a bot that read an old version is asked to look again."""
from datetime import timedelta

from sqlalchemy import select

from scanner import ingest, recheck, scoring
from scanner.config import load_profiles
from scanner.db import bot_events, decisions, engine, feedback, status_proposals
from test_shared_record import BOT, NOW, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)


def amend(nid="n1"):
    """SAM changes the notice (new deadline): its version goes up."""
    ingest.upsert([notice(nid, response_deadline=NOW + timedelta(days=45))], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())


def _version(client, nid="n1"):
    return client.get(f"/opportunities/{nid}/brief", headers=BOT).json()["notice"]["version"]


def test_brief_shows_version_and_statuses_record_it(client):
    seed(notice("n1"))
    assert _version(client) == 1
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "research"})
    with engine.connect() as c:
        assert c.execute(select(feedback.c.notice_version)).scalar() == 1


def test_held_bot_no_bid_goes_stale_on_amendment(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid", "note": "Too far."})
    amend()
    assert _version(client) == 2
    with engine.connect() as c:
        fb = c.execute(select(feedback.c.undone_at, feedback.c.undone_by)).one()
        d = c.execute(select(decisions.c.state, decisions.c.settled_by)).one()
        ev = c.execute(select(bot_events).where(bot_events.c.event == "decision.stale")).one()
    assert fb.undone_at is not None and fb.undone_by == "amendment"
    assert (d.state, d.settled_by) == ("stale", "amendment:v2")
    assert ev.payload["bot"] == "grok-test" and ev.payload["was_version"] == 1 and ev.payload["now_version"] == 2
    # It never counts, even after the hold would have ended.
    assert client.get("/opportunities/n1/brief", headers=OWNER).json()["status"] is None
    moves = client.get("/bot-moves", headers=OWNER).json()
    assert moves["counts"]["held"] == 0 and moves["items"][0]["undone_by"] == "amendment"
    with engine.begin() as c:
        assert recheck.sweep(c) == {"statuses": 0, "proposals": 0}     # idempotent


def test_counted_bot_status_and_julios_own_are_left_alone(client):
    seed(notice("n1"), notice("n2"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"})
    client.post("/opportunities/n2/feedback", headers=OWNER, json={"label": "no_bid"})
    amend("n1")
    amend("n2")
    with engine.connect() as c:
        assert c.execute(select(feedback.c.undone_at)).scalars().all() == [None, None]
    assert client.get("/opportunities/n1/brief", headers=OWNER).json()["status"]["status"] == "bid"


def test_pending_proposal_goes_stale_and_cannot_be_accepted(client):
    seed(notice("n1"))
    pid = client.post("/opportunities/n1/status-proposals", headers=BOT,
                      json={"status": "bid", "reason": "Core flooring, 12 days to bid."}).json()["id"]
    amend()
    with engine.connect() as c:
        assert c.execute(select(status_proposals.c.state)).scalar() == "stale"
    r = client.patch(f"/status-proposals/{pid}", headers=OWNER, json={"decision": "accept"})
    assert r.status_code == 409 and "look again" in r.json()["detail"]
    with engine.connect() as c:
        assert c.execute(select(feedback)).all() == []


def test_bot_that_read_an_old_version_is_refused(client):
    seed(notice("n1"))
    amend()
    for path, body in (("/opportunities/n1/feedback", {"label": "no_bid", "notice_version": 1}),
                       ("/opportunities/n1/status", {"status": "no_bid", "notice_version": 1}),
                       ("/opportunities/n1/status-proposals",
                        {"status": "no_bid", "reason": "Incumbent has it.", "notice_version": 1})):
        r = client.post(path, headers=BOT, json=body)
        assert r.status_code == 409 and "version 2" in r.json()["detail"], path
    r = client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid", "notice_version": 2})
    assert r.status_code == 201


def test_rows_from_before_the_column_are_not_touched(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    with engine.begin() as c:
        c.execute(feedback.update().values(notice_version=None))
    amend()
    with engine.connect() as c:
        assert c.execute(select(feedback.c.undone_at)).scalar() is None


def test_an_existing_database_gains_the_version_columns():
    from sqlalchemy import inspect, text

    from scanner.db import ensure_schema, metadata
    metadata.drop_all(engine)
    metadata.create_all(engine)
    with engine.begin() as c:
        for t in ("feedback", "status_proposals"):
            c.execute(text(f"ALTER TABLE {t} DROP COLUMN notice_version"))
    ensure_schema()
    ensure_schema()
    with engine.connect() as c:
        for t in ("feedback", "status_proposals"):
            assert "notice_version" in {col["name"] for col in inspect(c).get_columns(t)}


def test_a_replaced_no_bid_keeps_its_reason_through_an_amendment(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "bid"})
    amend()
    with engine.connect() as c:
        d = c.execute(select(decisions.c.state, decisions.c.settled_by)).one()
        undone = c.execute(select(feedback.c.undone_at).order_by(feedback.c.id)).scalars().all()
    assert (d.state, d.settled_by) == ("superseded", "newer_status:julio")
    assert undone == [None, None]


def test_the_version_checked_is_the_version_recorded(client, monkeypatch):
    from scanner import bidrecord
    seed(notice("n1"))
    seen = {}
    real = bidrecord.set_status

    def spy(*a, **k):
        seen["version"] = k.get("notice_version")
        return real(*a, **k)
    monkeypatch.setattr(bidrecord, "set_status", spy)
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid", "notice_version": 1})
    assert seen["version"] == 1
