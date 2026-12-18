from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import BOT_TOKEN, TEST_PASSWORD
from scanner import api
from scanner.db import engine, metadata, opportunities, scores, utcnow
from scanner.leads import is_lead_source
from scanner.portal_email import parse_email

PATH = "/opportunities/ingest/email"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}


@pytest.mark.parametrize("domain,slug,key,agency,state", [
    ("bonfirehub.com", "bonfire", "Reference #", "Fulton County", "GA"),
    ("procurement.opengov.com", "opengov", "Project ID", "City of Tampa", "FL"),
    ("demandstar.com", "demandstar", "Bid No.", "Miami Schools", "FL"),
    ("beaconbid.com", "beaconbid", "Opportunity Number", "DeKalb County", "GA"),
    ("procurement.sc.gov", "scpro", "Solicitation", "State Purchasing", "SC"),
    ("alabamabuys.gov", "alabama_buys", "RFX ID", "Finance Department", "AL"),
    ("oraclecloud.com", "atlanta_oracle", "Negotiation Number", "City of Atlanta", "GA"),
    ("ionwave.net", "ionwave", "Bid Invitation #", "Dallas Schools", "TX"),
    ("evp.nc.gov", "nc_evp", "Bid Number", "State University", "NC"),
    ("edison.tn.gov", "tn_edison", "Event ID", "Central Procurement", "TN"),
    ("vendor.myfloridamarketplace.com", "fl_mfmp", "Advertisement Number", "Transportation", "FL"),
    ("ssl.doas.state.ga.us", "gpr", "eSource Number", "Board of Regents", "GA"),
])
def test_alert(domain, slug, key, agency, state):
    url = f"https://{domain}/projects/4321"
    location = f"State: {state}" if slug in ("bonfire", "opengov", "demandstar", "beaconbid", "ionwave") else ""
    body = f"""New opportunity posted
{key}: IT-4321
Project Title: Classroom laptops
Issuing Agency: {agency}
{location}
Response Deadline: July 15, 2032 at 2:30 PM ET
NAICS Codes: 423430, 541512
NIGP: 204-54, 20460
View bid: {url}"""
    p = parse_email(sender=f"Alerts <alerts@{domain}>", date="2032-05-01", text_body=body)
    assert p["portal_name"] == slug and p["portal_label"]
    assert p["solicitation_id"] == "IT-4321"
    assert (p["title"], p["agency"], p["state"]) == ("Classroom laptops", agency, state)
    assert p["response_deadline"] == datetime(2032, 7, 15, 18, 30, tzinfo=timezone.utc)
    assert p["naics_codes"] == ["423430", "541512"]
    assert p["nigp_codes"] == ["204-54", "20460"]
    assert p["portal_url"] == url


def test_fallback():
    assert parse_email()["portal_name"] == "unknown_sled"
    assert parse_email({"sender": [], "text_body": {}, "html_body": "<!["})["portal_url"] is None
    p = parse_email(from_address="new@vendor.example", subject="RFQ 4488", text_body="State: Alabama")
    assert (p["portal_name"], p["title"], p["solicitation_id"], p["state"]) == (
        "vendor_example", "RFQ 4488", "4488", "AL")


@pytest.mark.parametrize("plain", ["", "See /bids/2", "https://evp.nc.gov"])
def test_html(plain):
    p = parse_email(text_body=plain, html_body="""
        <style>bad</style><script>bad</script><noscript>bad</noscript>
        <p>Title: A &amp; B</p><b>Bid ID:</b> NC-123
        <a href="https://evp.nc.gov/bids/2?a=1&amp;b=2">View</a>""")
    assert p["title"] == "A & B" and "bad" not in p["description"]
    assert p["portal_url"] == "https://evp.nc.gov/bids/2?a=1&b=2"
    assert p["solicitation_id"] == "NC-123"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/html,foo", "file:///tmp/a",
                                 "mailto:a@example.com", "/relative", "https:///x", "http://[", "https://:80"])
def test_unsafe(url):
    assert parse_email(text_body=url, html_body=f'<a href="{url}">click</a>')["portal_url"] is None


@pytest.fixture
def client():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api.limiter.reset("testclient")
    return TestClient(api.app, base_url="https://testserver")


@pytest.mark.parametrize("path", [PATH, "/api" + PATH])
def test_ingest(client, path):
    email = dict(subject="Dell laptops", from_address="alerts@bonfirehub.com",
                 text_body="Solicitation ID: IT-1234\nState: GA\nNAICS: 423430\nBid bond required.")
    assert client.post(path, json=email).status_code == 401

    def send():
        response = client.post(path, headers=BOT, json=email)
        assert response.status_code == 200
        return response.json()

    result = send()
    assert result["status"] == "created" and result["source"] == "portal_email"
    assert result["portal_name"] == "bonfire" and result["portal_label"]
    assert result["score"]["profile"] and result["score"]["bucket"]
    assert result["linecard"]["vendors"]
    assert result["traps"][0]["code"] == "performance_bond"
    assert result["untrusted_notice"] and "extracted.title" in result["untrusted_fields"]
    assert send()["status"] == "duplicate"
    email["subject"] = "Changed"
    email["text_body"] += "\nDue: " + (utcnow() + timedelta(days=20)).isoformat()
    assert send()["status"] == "updated"
    assert send()["status"] == "duplicate"
    with engine.connect() as conn:
        row = conn.execute(select(opportunities)).one()
        assert row.title == "Dell laptops" and row.response_deadline
        assert row.source == "portal_email" and is_lead_source(row.source)
        assert row.ingest_portal == "bonfire"
        assert conn.execute(select(scores)).one().score == result["score"]["total"]


def test_existing_gpr_session(client):
    with engine.begin() as conn:
        conn.execute(opportunities.insert().values(notice_id="gpr-ABC123", title="Edited", source="gpr"))
    assert client.post("/auth/login", json={"password": TEST_PASSWORD}).status_code == 200
    email = dict(subject="Replace me", portal_hint="gpr", text_body="eSource: ABC-123")
    result = client.post(PATH, json=email, headers={"Origin": "https://testserver"}).json()
    assert result["notice_id"] == "gpr-ABC123"
    with engine.connect() as conn:
        row = conn.execute(select(opportunities)).one()
        assert row.title == "Edited" and row.source == "gpr"


def test_fallback_identities(client):
    def send(**kw):
        return client.post(PATH, headers=BOT, json=kw).json()["notice_id"]

    nid = send(subject="Hardware", message_id="m1")
    assert send(subject="Hardware") == nid
    assert send(subject="Update", message_id="m1", text_body="https://example.org/bid/123") == nid
    assert send(subject="Another", text_body="https://example.org/bid/123") == nid


@pytest.mark.parametrize("zone,hour", [
    ("UTC", 12), ("ET", 16), ("EST", 17), ("EDT", 16), ("CT", 17),
    ("CDT", 17), ("CST", 18), ("MT", 18), ("PT", 19),
])
def test_deadline(zone, hour):
    parsed = parse_email(text_body=f"Closing Date/Time: 07/15/2032 12:30 PM ({zone})")
    assert parsed["response_deadline"] == datetime(2032, 7, 15, hour, 30, tzinfo=timezone.utc)


def test_normalized_match_and_code_update(client):
    with engine.begin() as conn:
        conn.execute(opportunities.insert().values(notice_id="manual", solicitation_number="abc_123",
                                                   title="Edited", description="Keep", source="manual"))
    payload = {"text_body": "RFQ ABC-123\nNIGP: 20454"}
    for status in ("updated", "duplicate"):
        result = client.post(PATH, headers=BOT, json=payload).json()
        assert result["status"] == status and result["notice_id"] == "manual"
    with engine.connect() as conn:
        assert conn.scalar(select(opportunities.c.description)) == "Keep"
