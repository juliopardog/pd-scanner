"""Deadlines calendar feed (.ics) for Google Calendar."""
from datetime import timedelta

from scanner import deadlines
from scanner.config import settings
from scanner.db import utcnow
from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

TOKEN = "cal-test-token-abcdefghijklmnopqrstuvwxyz0123"


def test_feed_is_off_until_a_token_is_set(client, monkeypatch):
    monkeypatch.setattr(settings, "calendar_token", "")
    assert client.get(f"/calendar/{TOKEN}.ics").status_code == 404
    assert client.get("/calendar/link", headers=OWNER).json()["url"] is None


def test_wrong_token_is_404(client, monkeypatch):
    monkeypatch.setattr(settings, "calendar_token", TOKEN)
    assert client.get("/calendar/wrong-token.ics").status_code == 404


def test_feed_lists_deadlines_on_bid_and_interested_only(client, monkeypatch):
    monkeypatch.setattr(settings, "calendar_token", TOKEN)
    seed(notice("n1", title="Replace Flooring, Building 10; Cobb"), notice("n2", title="Not chosen"),
         notice("n3", title="Rejected one"))
    client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "bid"})
    client.post("/opportunities/n3/feedback", headers=OWNER, json={"label": "no_bid"})
    q_at = (utcnow() + timedelta(days=1)).replace(microsecond=0)
    for nid in ("n1", "n2", "n3"):
        deadlines.set_manual(nid, "QUESTIONS", q_at, author="julio")
    r = client.get(f"/calendar/{TOKEN}.ics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    body = r.text
    assert body.startswith("BEGIN:VCALENDAR\r\n") and body.endswith("END:VCALENDAR\r\n")
    assert body.count("BEGIN:VEVENT") == 1
    unfolded = body.replace("\r\n ", "")
    assert "SUMMARY:Questions due: Replace Flooring\\, Building 10\; Cobb" in unfolded
    assert "UID:n1-QUESTIONS-main@pd-scanner" in unfolded
    assert f"DTSTART:{q_at.strftime('%Y%m%dT%H%M%SZ')}" in unfolded
    assert all(len(line.encode()) <= 75 for line in body.split("\r\n"))
    # Interested counts too; the link is for Julio only.
    client.post("/opportunities/n2/feedback", headers=OWNER, json={"label": "interested"})
    assert client.get(f"/calendar/{TOKEN}.ics").text.count("BEGIN:VEVENT") == 2
    assert client.get("/calendar/link", headers=OWNER).json()["url"].endswith(f"/calendar/{TOKEN}.ics")
    assert client.get("/calendar/link", headers=BOT).status_code == 403
