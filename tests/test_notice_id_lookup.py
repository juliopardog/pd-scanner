"""A notice-id lookup returns exactly that notice, or nothing. Never another lead.

Reported Dec 31, 2026: GET /opportunities/erate-470-270000029 (and /brief) without
?profile=pardo-digital was said to return Berryville (erate-470-270002523), and
/opportunities/erate-470-270010034 was said to return records for 270005384 and
270009000. GET /opportunities?notice_id=... ignored notice_id and returned the
normal list of unrelated leads.
"""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner.db import bid_briefs, engine, metadata, notice_aliases, opportunities, scores, utcnow

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}

ERATE = {
    "erate-470-270000029": "Creve Coeur School District 76, IL",
    "erate-470-270002523": "Berryville Public School Dist, AR",
    "erate-470-270010034": "Lake Station Comm School Corp, IN",
    "erate-470-270005384": "Bricolage Academy, LA",
    "erate-470-270009000": "Genesee Valley, NY",
}


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        yield c


def add_notice(nid, title, *, bucket="interested", deadline_days=9, source="erate"):
    now = utcnow()
    with engine.begin() as c:
        c.execute(insert(opportunities).values(
            notice_id=nid, sam_notice_id=nid, title=title,
            solicitation_number=nid.rsplit("-", 1)[-1],
            posted_at=now, response_deadline=now + timedelta(days=deadline_days),
            first_seen_at=now, updated_at=now, version=1, active="Yes", source=source))
        c.execute(insert(scores).values(
            notice_id=nid, profile_id="pardo-digital", score=50, bucket=bucket,
            profile_hash="test", scored_at=now))


def seed_erate():
    for nid, title in ERATE.items():
        add_notice(nid, f"E-Rate FY2027 Category 2 ({title})")


PROFILES = ["", "?profile=pardo-digital"]


def test_erate_detail_and_brief_return_the_requested_notice(client):
    seed_erate()
    for nid, title in ERATE.items():
        for prof in PROFILES:
            r = client.get(f"/opportunities/{nid}{prof}", headers=BOT)
            assert r.status_code == 200, r.text
            opp = r.json()["opportunity"]
            assert opp["notice_id"] == nid
            assert title in opp["title"]
            b = client.get(f"/opportunities/{nid}/brief{prof}", headers=BOT)
            assert b.status_code == 200, b.text
            assert b.json()["notice_id"] == nid
            assert title in b.json()["notice"]["title"]


def test_shared_lookups_return_the_requested_erate_notice(client):
    seed_erate()
    for nid in ERATE:
        for path in ("work-record", "facts", "status-proposals"):
            for prof in PROFILES:
                r = client.get(f"/opportunities/{nid}/{path}{prof}", headers=BOT)
                assert r.status_code == 200, (path, r.text)
                assert r.json()["notice_id"] == nid


def test_unknown_erate_id_is_404_not_another_lead(client):
    seed_erate()
    for path in ("", "/brief", "/work-record", "/facts", "/status-proposals"):
        for prof in PROFILES:
            r = client.get(f"/opportunities/erate-470-270099999{path}{prof}", headers=BOT)
            assert r.status_code == 404, (path, prof, r.status_code, r.text[:200])


def test_alias_never_overrides_an_existing_notice(client):
    seed_erate()
    with engine.begin() as c:
        c.execute(insert(notice_aliases).values(
            sam_notice_id="erate-470-270000029", notice_id="erate-470-270002523"))
    for prof in PROFILES:
        r = client.get(f"/opportunities/erate-470-270000029{prof}", headers=BOT)
        assert r.status_code == 200
        assert r.json()["opportunity"]["notice_id"] == "erate-470-270000029"
        b = client.get(f"/opportunities/erate-470-270000029/brief{prof}", headers=BOT)
        assert b.json()["notice_id"] == "erate-470-270000029"
        w = client.get(f"/opportunities/erate-470-270000029/work-record{prof}", headers=BOT)
        assert w.json()["notice_id"] == "erate-470-270000029"


def test_amendment_alias_still_resolves_to_the_canonical_notice(client):
    add_notice("ORIG", "Original posting", source="bulk_csv")
    with engine.begin() as c:
        c.execute(insert(notice_aliases).values(sam_notice_id="AMEND-2", notice_id="ORIG"))
    r = client.get("/opportunities/AMEND-2", headers=BOT)
    assert r.status_code == 200
    assert r.json()["opportunity"]["notice_id"] == "ORIG"
    assert client.get("/opportunities/AMEND-2/brief", headers=BOT).json()["notice_id"] == "ORIG"


def test_list_notice_id_query_returns_only_that_notice(client):
    seed_erate()
    for nid in ERATE:
        for prof in ("", "&profile=pardo-digital"):
            r = client.get(f"/opportunities?notice_id={nid}&limit=50{prof}", headers=BOT)
            assert r.status_code == 200, r.text
            ids = [i["notice_id"] for i in r.json()["items"]]
            assert ids == [nid], ids
            assert r.json()["total"] == 1


def test_list_unknown_notice_id_is_empty(client):
    seed_erate()
    r = client.get("/opportunities?notice_id=erate-470-270099999", headers=BOT)
    assert r.status_code == 200
    assert r.json()["items"] == []
    assert r.json()["total"] == 0


def test_list_notice_id_finds_a_lead_outside_default_buckets(client):
    seed_erate()
    add_notice("erate-470-270077777", "Hidden bucket school", bucket="not_useful", deadline_days=-3)
    r = client.get("/opportunities?notice_id=erate-470-270077777", headers=BOT)
    assert r.status_code == 200
    assert [i["notice_id"] for i in r.json()["items"]] == ["erate-470-270077777"]


def test_cached_brief_for_another_notice_is_not_served(client):
    seed_erate()
    want = "erate-470-270000029"
    other = "erate-470-270002523"
    first = client.get(f"/opportunities/{want}/brief", headers=BOT).json()
    wrong = client.get(f"/opportunities/{other}/brief", headers=BOT).json()
    with engine.begin() as c:
        row = c.execute(select(bid_briefs).where(bid_briefs.c.notice_id == want)).one()
        c.execute(bid_briefs.update().where(bid_briefs.c.notice_id == want).values(body=wrong))
        assert row.fingerprint
    again = client.get(f"/opportunities/{want}/brief", headers=BOT).json()
    assert again["notice_id"] == want
    assert "Creve Coeur" in again["notice"]["title"]
    assert first["notice_id"] == want
