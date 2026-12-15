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
    assert "UID:n1-QUESTIONS@pd-scanner" in unfolded
    assert f"DTSTART:{q_at.strftime('%Y%m%dT%H%M%SZ')}" in unfolded
    assert all(len(line.encode()) <= 75 for line in body.split("\r\n"))
    # Interested counts too; the link is for Julio only.
    client.post("/opportunities/n2/feedback", headers=OWNER, json={"label": "interested"})
    assert client.get(f"/calendar/{TOKEN}.ics").text.count("BEGIN:VEVENT") == 2
    assert client.get("/calendar/link", headers=OWNER).json()["url"].endswith(f"/calendar/{TOKEN}.ics")
    assert client.get("/calendar/link", headers=BOT).status_code == 403


def test_blank_label_setting_means_the_default_labels():
    from scanner.config import calendar_label_list
    assert calendar_label_list("") == ("bid", "interested")
    assert calendar_label_list(" ") == ("bid", "interested")
    assert calendar_label_list("Bid, maybe") == ("bid", "maybe")


def test_empty_slot_and_a_slot_named_main_get_different_uids():
    from scanner.calendar_feed import uid
    assert uid("n1", "SITE_VISIT", "") == "n1-SITE_VISIT@pd-scanner"
    assert uid("n1", "SITE_VISIT", None) == "n1-SITE_VISIT@pd-scanner"
    assert uid("n1", "SITE_VISIT", "main") != uid("n1", "SITE_VISIT", "")
    assert uid("n1", "SITE_VISIT", "a b@c") == "n1-SITE_VISIT-slot-a%20b%40c@pd-scanner"
