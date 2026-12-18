from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner.api import app
from scanner.db import audit_log, engine, ensure_schema, init_db, metadata, opportunities, portals

URL = "/api/portals"
BASE = {"name": " Atlanta ", "category": "Local"}


@pytest.fixture
def client():
    metadata.drop_all(engine)
    init_db()
    with TestClient(app, headers={"Authorization": f"Bearer {OWNER_TOKEN}"}) as c:
        yield c


def test_lifecycle_and_lead_isolation(client):
    portals.drop(engine)
    ensure_schema()
    ensure_schema()
    with engine.begin() as conn:
        conn.execute(opportunities.insert().values(notice_id="keep", title="Keep me"))
        before = conn.execute(select(opportunities)).all()
    response = client.post(URL, json=BASE)
    assert response.status_code == 201
    row = response.json()
    assert row["name"] == "Atlanta" and row["category"] == "local" and row["status"] == "pending"
    assert datetime.fromisoformat(row["created_at"]).utcoffset() == timedelta(0)
    path = f"{URL}/{row['id']}"
    assert client.get(path).json() == row
    assert client.get(URL).json()["items"] == [row]
    edited = client.patch(path, json={"status": "APPROVED", "notes": " check ", "email_alert_status": " enabled "}).json()
    assert edited["status"] == "approved" and edited["notes"] == "check"
    assert edited["email_alert_status"] == "enabled"
    assert edited["created_at"] == row["created_at"] and edited["updated_at"] > row["updated_at"]
    replaced = client.put(path, json={"notes": None, "name": "City"}).json()
    assert replaced["name"] == "City" and replaced["notes"] is None and replaced["status"] == "approved"
    assert client.delete(path).json() == {"deleted": True, "id": row["id"]}
    for method in ("GET", "DELETE", "PATCH", "PUT"):
        assert client.request(method, path, json=BASE).status_code == 404
    assert client.get(URL).json()["summary"]["total"] == 0
    with engine.connect() as conn:
        assert conn.execute(select(opportunities)).all() == before


def test_filters(client):
    client.headers["Authorization"] = f"Bearer {BOT_TOKEN}"
    row = client.post(URL, json=dict(name="Georgia", category="state", status="action_needed",
                                     state_region="Southeast", supplier_account_id="ABC123", notes="Renew",
                                     naics_nigp_loaded="NIGP 123", portal_url="https://example.org/path")).json()
    client.post(URL, json=BASE)
    for params in [{"category": "state"}, {"state_region": "southeast"}, {"status": "ACTION_NEEDED"},
                   *[{"q": s} for s in ("GEO", "south", "abc", "renew", "nigp", "PATH")]]:
        result = client.get(URL, params=params).json()
        assert result["items"] == [row] and result["filtered_count"] == 1
        assert result["summary"] == {
            "total": 2, "by_status": {"action_needed": 1, "pending": 1, "approved": 0},
            "by_category": {"local": 1, "state": 1, "federal": 0, "oem": 0, "distributor": 0}}
    assert client.get(URL + "?category=state&status=pending").json()["filtered_count"] == 0
    for key in ("category", "status"):
        assert client.get(URL, params={key: "invalid"}).status_code == 400


def test_validation(client):
    row = client.post(URL, json=BASE).json()
    path = f"{URL}/{row['id']}"
    for data in ({}, {"name": "City"}, {"category": "local"}):
        assert client.post(URL, json=data).status_code == 400
    for method, url in (("POST", URL), ("PATCH", path), ("PUT", path)):
        for key in ("password passwd pwd secret token api_key apikey credential credentials private_key "
                    "ssn access_key auth_key passphrase pin cvv").split():
            response = client.request(method, url, json={**BASE, "extra_" + key.upper(): "redacted"})
            assert response.status_code == 400 and "Zero-secrets" in response.text
            assert "redacted" not in response.text
        for data in [{"category": "city"}, {"status": "done"}, {"name": " "}, {"name": "a" * 201},
                     {"name": 42}, {"status": None}, {"unknown": "x"}, {"notes": {"password": "x"}},
                     {"notes": "password: example"}, {"notes": "PIN 1234"},
                     {"portal_url": "https://host/?X-Amz-Signature=example"}, {"supplier_account_id": "123-45-6789"},
                     *[{"portal_url": link} for link in ("javascript:alert(1)", "data:,x", "file:///tmp",
                        "ftp://host", "https://user:pass@host", "https:///bad", "http://host:bad",
                        "https://host/?access_token=example", "https://host/?api%5Fkey=x")]]:
            assert client.request(method, url, json={**BASE, **data}).status_code == 400, data
    assert client.get(URL).json()["items"] == [row]


def test_auth(client):
    client.headers.clear()
    for method in ("GET", "POST", "PATCH", "PUT", "DELETE"):
        path = URL if method in ("GET", "POST") else URL + "/1"
        assert client.request(method, path, json=BASE).status_code in (401, 403)
    assert client.get(URL + "/1").status_code in (401, 403)


def test_dashboard():
    static = Path(__file__).resolve().parents[1] / "scanner/static"
    for file in ("js/app.js", "js/ui.js", "sw.js"):
        assert "portals" in (static / file).read_text()
    view = (static / "js/views/portals.js").read_text()
    assert "Julio’s Vault" in view and view.count("${notice}") == 2
    assert 'target="_blank" rel="noopener noreferrer"' in view
    assert "innerHTML" not in view and "confirm(" in view


def test_rejected_secrets_never_reach_audit_log(client):
    portal_id = client.post(URL, json=BASE).json()["id"]
    cases = [
        ("notes", "password: super-secret-notes-123", "super-secret-notes-123"),
        ("portal_url", "https://user:super-secret-url-pass@portal.example.gov", "super-secret-url-pass"),
        ("portal_url", "https://portal.example.gov/bids?api_key=super-secret-qparam", "super-secret-qparam"),
        ("portal_url", "https://portal.example.gov/#sig=hidden-signature", "hidden-signature"),
        ("pwd", "super-secret-pwd", "super-secret-pwd"),
        ("ssn", "123-45-6789", "123-45-6789"),
    ]
    for method, path in (("POST", URL), ("PATCH", f"{URL}/{portal_id}")):
        for field, value, secret in cases:
            response = client.request(method, path, json={**BASE, field: value})
            assert response.status_code == 400
            with engine.connect() as conn:
                row = conn.execute(select(audit_log).order_by(audit_log.c.id.desc()).limit(1)).one()
            assert (row.method, row.path, row.status) == (method, path, 400)
            assert row.request[field] == "[redacted]"
            assert row.request["name"] == BASE["name"]
            assert secret not in str((row.request, row.response, row.error))
