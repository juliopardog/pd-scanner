"""Only bots whose lane needs it can set a bid's real status; the rest propose."""
from scanner import credentials
from scanner.config import settings
from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)


def _bot(name):
    return {"Authorization": f"Bearer {credentials.create(name)}"}


def test_partner_finder_cannot_set_status(client):
    seed(notice("n1"))
    pf = _bot("partner-finder")
    for path, body in (("/opportunities/n1/feedback", {"label": "no_bid", "note": "x"}),
                       ("/opportunities/n1/status", {"status": "no_bid", "note": "x"})):
        r = client.post(path, headers=pf, json=body)
        assert r.status_code == 403
        assert "status-proposals" in r.json()["detail"]
    # Nothing was recorded, and proposing still works.
    assert client.get("/opportunities/n1/brief", headers=OWNER).json().get("status") is None
    r = client.post("/opportunities/n1/status-proposals", headers=pf,
                    json={"status": "no_bid", "reason": "Incumbent has it locked."})
    assert r.status_code == 201


def test_bid_writer_cannot_set_status(client):
    seed(notice("n1"))
    r = client.post("/opportunities/n1/feedback", headers=_bot("bid-writer"), json={"label": "won"})
    assert r.status_code == 403


def test_lane_bots_still_can(client):
    seed(notice("n1"))
    r = client.post("/opportunities/n1/feedback", headers=_bot("bidsculper"),
                    json={"label": "research", "note": "Need the drawings."})
    assert r.status_code == 201
    r = client.post("/opportunities/n1/status", headers=_bot("board-keeper"), json={"status": "bid"})
    assert r.status_code == 201


def test_owner_is_never_limited(client, monkeypatch):
    seed(notice("n1"))
    monkeypatch.setattr(settings, "bot_status_setters", ())
    assert client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "bid"}).status_code == 201
    assert client.post("/opportunities/n1/feedback", headers=BOT, json={"label": "bid"}).status_code == 403
