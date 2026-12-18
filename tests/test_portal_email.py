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


def test_shared_solicitation(client):
    def send(agency, extra="", portal="bonfire"):
        body = f"Reference #: RFP-2027-001\nIssuing Agency: {agency}\n{extra}"
        return client.post(PATH, headers=BOT, json=dict(
            subject=agency, portal_hint=portal, text_body=body)).json()

    a = send("Agency A")
    b = send("Agency B", "NAICS: 423430")
    assert a["status"] == b["status"] == "created"
    assert a["notice_id"] != b["notice_id"]
    assert send("Agency A")["notice_id"] == a["notice_id"]
    assert send("Agency B", "State: GA")["notice_id"] == b["notice_id"]
    with engine.connect() as conn:
        rows = {r.department: r for r in conn.execute(select(opportunities))}
        assert len(rows) == 2
        assert not rows["Agency A"].naics and not rows["Agency A"].pop_state
        assert rows["Agency B"].naics == "423430" and rows["Agency B"].pop_state == "GA"
    assert send("Agency A", portal="opengov")["status"] == "created"


def test_gpr_refresh_after_email(client):
    from scanner import gpr_scraper
    from scanner.db import as_utc

    email = dict(subject="Laptops", portal_hint="gpr", text_body="eSource: ABC-123")
    result = client.post(PATH, headers=BOT, json=email).json()
    now = utcnow()
    event = dict(esource_number="ABC-123", title="Dell laptops", description="New laptop specs",
                 agency_name="Fulton County Schools", closing_at=now + timedelta(days=20))
    assert gpr_scraper.apply([event], now=now)["updated"] == 1
    with engine.connect() as conn:
        row = conn.execute(select(opportunities)).one()
        assert row.notice_id == result["notice_id"]
        assert as_utc(row.response_deadline) == event["closing_at"]
        assert event["description"] in row.description


def test_receipt_after_merge(client):
    from scanner.db import portal_email_receipts as receipts
    from scanner.merge import merge_duplicate_solicitations

    now = utcnow()

    def seed(nid, seen):
        with engine.begin() as conn:
            conn.execute(opportunities.insert().values(
                notice_id=nid, source="sam", department="Agency A", title="Equipment",
                solicitation_number="IT-4321", first_seen_at=seen, posted_at=seen))

    def send():
        return client.post(PATH, headers=BOT, json={"text_body": "Solicitation ID: IT-4321"}).json()

    seed("later", now)
    assert send()["notice_id"] == "later"
    seed("older", now - timedelta(days=1))
    merge_duplicate_solicitations()
    with engine.begin() as conn:
        assert conn.scalars(select(receipts.c.notice_id)).one() == "older"
    for target in ("older", "later", "missing"):
        with engine.begin() as conn:
            conn.execute(receipts.update().values(notice_id=target))
            # Force the alias lookup to succeed independently of number matching.
            sol = None if target == "later" else "IT-4321"
            conn.execute(opportunities.update().values(solicitation_number=sol))
        result = send()
        assert result["notice_id"] == "older" and result["status"] in ("duplicate", "updated")


def test_selects_compatible_existing_issuer(client):
    with engine.begin() as conn:
        for agency in ("North", "South"):
            conn.execute(opportunities.insert().values(
                notice_id=agency, department=agency, title="Equipment",
                source="manual", solicitation_number="IT_4321"))

    def send(agency):
        body = f"Solicitation ID: IT-4321\nAgency: {agency}"
        return client.post(PATH, headers=BOT, json={"text_body": body}).json()["notice_id"]

    assert send("SOUTH") == "South"
    assert send("North") == "North"
    assert send("") not in ("North", "South")
