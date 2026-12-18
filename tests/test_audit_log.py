"""The audit log (like AWS CloudTrail): every change request, bots and Julio, allowed or refused."""
from datetime import date, timedelta

from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

BODY = {"submitted_on": (date.today() - timedelta(days=1)).isoformat(), "total_price": 48250.5,
        "contracting_officer": "Dana Reyes"}


def log(client, **params):
    r = client.get("/audit-log", headers=OWNER, params=params)
    assert r.status_code == 200
    return r.json()["items"]


def test_a_bot_mark_is_logged_with_who_what_when_and_before(client):
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=OWNER, json=BODY)
    client.put("/opportunities/n1/submitted", headers=BOT, json={**BODY, "contracting_officer": "Sam Ortiz"})
    rows = log(client, notice_id="n1")
    assert [r["actor"] for r in rows] == ["grok-test", "julio"]
    bot = rows[0]
    assert bot["actor_kind"] == "bot" and bot["status"] == 200 and bot["at"]
    assert bot["event"] == "PUT /opportunities/{notice_id}/submitted" and bot["method"] == "PUT"
    assert bot["request"]["contracting_officer"] == "Sam Ortiz"
    assert bot["before"]["submitted"]["contracting_officer"] == "Dana Reyes"
    assert bot["response"]["contracting_officer"] == "Sam Ortiz"
    assert rows[1]["before"] == {"submitted": None}


def test_refused_requests_and_every_kind_of_write_are_logged(client, monkeypatch):
    from scanner.config import settings
    seed(notice("n1"))
    client.delete("/opportunities/n1/submitted", headers=BOT)                 # bots can't delete
    monkeypatch.setattr(settings, "bot_submit_markers", ())
    client.put("/opportunities/n1/submitted", headers=BOT, json=BODY)        # not on the list
    client.post("/opportunities/n1/annotations", headers=BOT, json={"kind": "note", "body": "hi"})
    client.post("/opportunities/n1/annotations", headers={"Authorization": "Bearer nope"}, json={})
    rows = log(client)
    assert [(r["method"], r["actor"], r["status"] >= 400) for r in rows][-2:] == [
        ("PUT", "grok-test", True), ("DELETE", "grok-test", True)]
    assert any(r["actor"] == "anonymous" and r["status"] == 401 for r in rows)
    assert any(r["event"].startswith("POST /opportunities/{notice_id}/annotations") and r["actor"] == "grok-test"
               for r in rows)
    failed = log(client, failed=True)
    assert failed and all(r["status"] >= 400 and r["error"] for r in failed)
    assert all(r["actor"] == "grok-test" for r in log(client, actor="grok-test"))


def test_reads_are_not_logged_and_secrets_are_redacted(client):
    seed(notice("n1"))
    client.get("/opportunities/n1/brief", headers=BOT)
    assert log(client) == []
    client.post("/auth/login", json={"password": "hunter2-long-password"})
    rows = log(client)
    assert rows and "hunter2" not in str(rows) and rows[0]["request"]["password"] == "[redacted]"


def test_only_julio_reads_it_and_bots_show_by_name(client, monkeypatch):
    from scanner.config import settings
    assert client.get("/audit-log", headers=BOT).status_code == 403
    assert client.delete("/audit-log", headers=OWNER).status_code in (404, 405)   # no way to erase it
    monkeypatch.setattr(settings, "bot_display_names", (("grok-test", "Penny"),))
    seed(notice("n1"))
    client.put("/opportunities/n1/submitted", headers=BOT, json=BODY)
    assert log(client)[0]["actor_name"] == "Penny"


def test_display_names_default_to_julios_names():
    from scanner.config import Settings
    s = Settings()
    assert [s.display_name(n) for n in ("bidsculper", "board-keeper", "partner-finder", "bid-writer", "julio")] == [
        "BidSculper", "Penny", "Geoffrey", "Bid Writer", "julio"]


def test_a_password_echoed_in_a_validation_error_is_not_stored(client):
    secret = "x" * 1100 + "hunter2"
    r = client.post("/auth/login", json={"password": secret})
    assert r.status_code == 422
    rows = log(client)
    assert rows and "hunter2" not in str(rows)


def test_sign_in_and_out_are_julios(client, monkeypatch):
    from scanner import auth as authlib
    from scanner.config import settings
    monkeypatch.setattr(settings, "dashboard_password_hash", authlib.hash_password("right-horse-battery"))
    client.post("/auth/login", json={"password": "wrong-one-here"})
    client.post("/auth/login", json={"password": "right-horse-battery"})
    client.post("/auth/logout")
    rows = log(client)
    assert [(r["event"], r["actor"], r["status"]) for r in rows] == [
        ("POST /auth/logout", "julio", 200), ("POST /auth/login", "julio", 200),
        ("POST /auth/login", "anonymous", 401)]


def test_audit_redacts_nested_values_and_plain_text():
    from scanner.audit import _body, redact

    safe = {"shipping": 1234, "notes": "Order 123456", "url": "https://example.gov/bids?page=2#updates"}
    assert redact(safe) == safe
    for key in ("pwd", "ssn", "cvv", "pin", "access_key", "auth_key", "api-key", "private-key"):
        assert redact({key: "hidden"}) == {key: "[redacted]"}
    for value in ("Bearer hidden", "https://user:hidden@example.gov",
                  "https://example.gov/#X-Amz-Signature=hidden", "https://example.gov/?%73ig=hidden",
                  "https://example.gov/?signature=hidden", "password%3Ahidden"):
        assert redact({"detail": [value]}) == {"detail": ["[redacted]"]}
        assert "hidden" not in str(_body(value.encode(), "text/plain", False))
