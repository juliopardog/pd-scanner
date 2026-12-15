"""Decision log: one row per Jev call and per bot status or proposal, with what
settled it and how the bid ended. A record only; nothing reads it to act."""
from datetime import timedelta

from sqlalchemy import select, update

from scanner import decisions, jev
from scanner.config import load_profiles, settings
from scanner.db import decisions as decisions_t
from scanner.db import engine, feedback, utcnow
from test_jev import JEV_ANSWER, SOW, fake_jev, read_docs
from test_jev import notice as jev_notice
from test_jev import seed as jev_seed
from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)


def _rows(kind=None):
    q = select(decisions_t).order_by(decisions_t.c.id)
    if kind:
        q = q.where(decisions_t.c.kind == kind)
    with engine.connect() as c:
        return c.execute(q).all()


def _age(notice_id, hours):
    with engine.begin() as c:
        c.execute(update(feedback).where(feedback.c.notice_id == notice_id)
                  .values(created_at=utcnow() - timedelta(hours=hours)))


def test_bot_no_bid_is_held_then_accepted_by_the_hold(client):
    seed(notice("n1"))
    assert client.post("/opportunities/n1/feedback", headers=BOT,
                       json={"label": "no_bid", "note": "Too far."}).status_code == 201
    (d,) = _rows("bot_status")
    assert (d.actor, d.pick, d.state, d.notice_version) == ("grok-test", "no_bid", "held", 1)
    assert "no_bid" in d.options and d.feedback_id and d.hold_until is not None
    assert decisions.settle_holds() == 0                 # still inside the hold
    _age("n1", 25)
    assert decisions.settle_holds() == 1
    (d,) = _rows("bot_status")
    assert (d.state, d.settled_by) == ("accepted", "hold")


def test_undo_rejects_the_bot_decision(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    fid = _rows("bot_status")[0].feedback_id
    assert client.post(f"/bot-moves/{fid}/undo", headers=OWNER).status_code == 200
    (d,) = _rows("bot_status")
    assert (d.state, d.settled_by) == ("rejected", "undo:julio")
    _age("n1", 25)
    assert decisions.settle_holds() == 0                 # an undone one never turns accepted


def test_bot_bid_counts_at_once_and_a_newer_status_supersedes_it(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"})
    assert _rows("bot_status")[0].state == "accepted"
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "not_interested"})
    rows = _rows()
    assert len(rows) == 1                                # Julio's own status is not a bot decision
    assert (rows[0].state, rows[0].settled_by) == ("superseded", "newer_status:julio")


def test_proposals_are_logged_and_settled(client):
    seed(notice("n1"))
    p1 = client.post("/opportunities/n1/status-proposals", headers=BOT,
                     json={"status": "research", "reason": "Need the wage determination first."}).json()["id"]
    p2 = client.post("/opportunities/n1/status-proposals", headers=BOT,
                     json={"status": "bid", "reason": "Core flooring, 12 days to bid, crew free."}).json()["id"]
    a, b = _rows("proposal")
    assert (a.proposal_id, a.state, a.settled_by) == (p1, "superseded", "newer_proposal:grok-test")
    assert (b.proposal_id, b.pick, b.state) == (p2, "bid", "pending")
    assert client.patch(f"/status-proposals/{p2}", headers=OWNER, json={"decision": "accept"}).status_code == 200
    b = _rows("proposal")[1]
    assert (b.state, b.settled_by) == ("accepted", "julio")


def test_rejected_proposal_is_logged_as_rejected(client):
    seed(notice("n1"))
    pid = client.post("/opportunities/n1/status-proposals", headers=BOT,
                      json={"status": "no_bid", "reason": "Incumbent has it locked."}).json()["id"]
    client.patch(f"/status-proposals/{pid}", headers=OWNER, json={"decision": "reject"})
    (d,) = _rows("proposal")
    assert (d.state, d.settled_by) == ("rejected", "julio")


def test_outcome_reaches_every_decision_on_the_bid(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"})
    client.post("/opportunities/n1/status-proposals", headers=BOT,
                json={"status": "bid", "reason": "Core flooring, 12 days to bid."})
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "lost"})
    assert {r.outcome for r in _rows()} == {"lost"}
    with engine.begin() as c:
        assert decisions.set_outcome(c, "n1", "no_award") == 2


def test_tuning_and_notice_views(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    t = client.get("/tuning/pardo-digital", headers=OWNER).json()
    assert t["decisions"]["bot_status"]["grok-test"]["states"] == {"held": 1}
    items = client.get("/opportunities/n1/decisions", headers=OWNER).json()["items"]
    assert len(items) == 1 and items[0]["pick"] == "no_bid" and items[0]["hold_until"]
    assert client.get("/opportunities/n1/decisions", headers=BOT).status_code == 403


def test_jev_calls_are_logged_with_the_move_they_would_make(monkeypatch):
    monkeypatch.setattr(settings, "jev_api_key", "test-jev-key")
    jev_seed(jev_notice("f1"))
    read_docs(monkeypatch, {"f1": SOW})
    jev.run(load_profiles(), client=fake_jev([]))
    (d,) = _rows("jev")
    assert d.actor == JEV_ANSWER["model"] and d.detail["fit"] == 90.0 and d.detail["line"] == "flooring"
    assert d.state in ("shadow", "applied") and d.fallback is None and d.notice_version == 1
    assert d.options["move"] == ["promote", "keep", "drop"]


def test_jev_error_is_logged_with_its_fallback(monkeypatch):
    monkeypatch.setattr(settings, "jev_api_key", "test-jev-key")
    jev_seed(jev_notice("f1"))
    read_docs(monkeypatch, {"f1": SOW})
    jev.run(load_profiles(), client=fake_jev([], status=500))
    (d,) = _rows("jev")
    assert (d.state, d.fallback, d.pick) == ("error", "rules only", None)


def test_jev_move():
    p = {"jev": {"promote_at": 75, "drop_below": 25}}
    assert [decisions.jev_move(f, p) for f in (90, 50, 10, None)] == ["promote", "keep", "drop", None]
    assert decisions.jev_move(90, {}) == "keep"


def test_a_held_rejection_does_not_supersede_until_it_counts(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"})
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    bid, no_bid = _rows("bot_status")
    assert (bid.state, no_bid.state) == ("accepted", "held")         # the bid still counts
    assert client.post(f"/bot-moves/{no_bid.feedback_id}/undo", headers=OWNER).status_code == 200
    bid, no_bid = _rows("bot_status")
    assert (bid.state, no_bid.state) == ("accepted", "rejected")
    # When a held one does run out its hold, it supersedes the bid.
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "not_interested"})
    _age("n1", 25)
    decisions.settle_holds()
    bid, _, ni = _rows("bot_status")
    assert (bid.state, bid.settled_by, ni.state, ni.settled_by) == (
        "superseded", "newer_status:grok-test", "accepted", "hold")


def test_a_hold_accepted_status_can_still_be_superseded(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "no_bid"})
    _age("n1", 25)
    decisions.settle_holds()
    assert _rows("bot_status")[0].state == "accepted"
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "bid"})
    (d,) = _rows("bot_status")
    assert (d.state, d.settled_by) == ("superseded", "newer_status:julio")


def test_outcome_follows_what_counts(client):
    seed(notice("n1"))
    client.post("/opportunities/n1/status-proposals", headers=BOT,
                json={"status": "bid", "reason": "Core flooring, 12 days to bid."})
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "lost"})   # held: not yet
    assert {r.outcome for r in _rows()} == {None}
    fid = _rows("bot_status")[0].feedback_id
    _age("n1", 25)
    decisions.settle_holds()
    assert {r.outcome for r in _rows()} == {"lost"}
    client.post(f"/bot-moves/{fid}/undo", headers=OWNER)
    assert {r.outcome for r in _rows()} == {None}                     # undone: no outcome
    client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "won"})     # counts at once
    assert {r.outcome for r in _rows()} == {"won"}


def test_merged_duplicates_keep_their_decisions(client):
    from scanner.merge import _repoint
    seed(notice("n1"), notice("n2"))
    client.post("/opportunities/n2/feedback", headers=BOT, json={"label": "research"})
    with engine.begin() as c:
        _repoint(c, "n2", "n1")
    assert {r.notice_id for r in _rows()} == {"n1"}
