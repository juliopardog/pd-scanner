"""GPR events and hand-entered leads can join the bid pipeline."""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import gpr_run, gpr_scraper, scoring
from scanner.config import load_profiles
from scanner.db import engine, feedback, gpr_events, metadata, opportunities, scores

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
NOW = datetime.now(timezone.utc)
EVENT = "PE-63310-NONST-2027-000000265"


def setup_function():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")


def client():
    return TestClient(api_mod.app, base_url=ORIGIN)


def gpr_event(es=EVENT, title="Replace flooring at the courthouse", closing=None):
    with engine.begin() as conn:
        conn.execute(insert(gpr_events).values(
            esource_number=es, source_id="gpr20", title=title, agency_name="Fulton County",
            government_type="county", event_type="RFQ", status="Open",
            closing_at=closing or NOW + timedelta(days=12),
            closing_str="due later", url=f"https://gpr.example.test/{es}",
            first_seen=NOW, last_seen=NOW, updated_at=NOW, fit=1, fit_points=40,
        ))


def bids(c):
    return c.get("/opportunities", params={"labels": "bid", "bucket": ["interested", "maybe", "not_useful"]},
                 headers=BOT).json()


def test_promote_is_idempotent_and_bid_label_lists_the_event():
    gpr_event()
    with client() as c:
        first = c.post(f"/gpr/events/{EVENT}/promote", headers=BOT)
        assert first.status_code == 200
        body = first.json()
        nid = body["notice_id"]
        assert nid == gpr_scraper.notice_id_for(EVENT) and body["created"] is True and body["source"] == "gpr"
        again = c.post(f"/gpr/events/{EVENT}/promote", headers=BOT)
        assert again.status_code == 200 and again.json()["created"] is False and again.json()["notice_id"] == nid
        assert c.post(f"/opportunities/{nid}/feedback", headers=OWNER, json={"label": "bid"}).status_code == 201
        assert c.post(f"/opportunities/{nid}/feedback", headers=OWNER, json={"label": "bid"}).status_code == 201
        found = bids(c)
    assert [i["notice_id"] for i in found["items"]] == [nid]
    assert found["items"][0]["source"] == "gpr"
    assert found["items"][0]["title"] == "Replace flooring at the courthouse"
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == 1
        assert conn.execute(select(func.count()).select_from(feedback)).scalar() == 2
        assert conn.execute(select(scores.c.bucket, scores.c.pursuit).where(scores.c.notice_id == nid)).one() == ("interested", "bid")


def test_rescan_and_rescore_do_not_drop_a_gpr_bid():
    gpr_event()
    with client() as c:
        promoted = c.post(f"/gpr/events/{EVENT}/promote", headers=BOT)
        assert promoted.status_code == 200
        nid = promoted.json()["notice_id"]
        assert c.post(f"/opportunities/{nid}/feedback", headers=OWNER, json={"label": "bid"}).status_code == 201
    with engine.begin() as conn:
        gpr_run.sync_listing(conn, [{
            "esourceNumber": EVENT, "title": "Renamed by the registry", "agencyName": "Fulton County",
            "status": "Open", "governmentType": "county", "sourceId": "gpr20",
            "closingDate": (NOW + timedelta(days=12)).date().isoformat(),
        }], {"complete": True}, NOW)
    scoring.score_all(load_profiles(), rescore=True)
    with client() as c:
        found = bids(c)
    assert [i["notice_id"] for i in found["items"]] == [nid]
    assert found["items"][0]["label"] == "bid"
    with engine.connect() as conn:
        row = conn.execute(select(scores.c.bucket, scores.c.rejected_by).where(scores.c.notice_id == nid)).one()
    assert row.bucket == "interested" and row.rejected_by is None


def test_manual_lead_can_be_labeled_bid():
    with client() as c:
        made = c.post("/opportunities", headers=BOT, json={
            "title": "City hall carpet", "agency": "City of Atlanta", "notice_type": "IFB",
            "url": "https://bids.example.test/city-hall", "deadline": (NOW + timedelta(days=9)).isoformat(),
        })
        assert made.status_code == 201
        nid = made.json()["notice_id"]
        assert made.json()["source"] == "manual" and made.json()["created"] is True
        assert c.post(f"/opportunities/{nid}/feedback", headers=OWNER, json={"label": "bid"}).status_code == 201
        found = bids(c)
    assert [i["notice_id"] for i in found["items"]] == [nid]
    assert found["items"][0]["source"] == "manual"
    assert found["items"][0]["department"] == "City of Atlanta"


def test_promoted_gpr_bid_is_not_sent_to_sam():
    from scanner import documents, watcher
    gpr_event()
    with client() as c:
        promoted = c.post(f"/gpr/events/{EVENT}/promote", headers=BOT)
        assert promoted.status_code == 200
        nid = promoted.json()["notice_id"]
        assert c.post(f"/opportunities/{nid}/feedback", headers=OWNER, json={"label": "bid"}).status_code == 201
    profiles = load_profiles()
    assert nid not in {t["notice_id"] for t in watcher.tracked(profiles)}
    assert nid not in documents.candidates(profiles)
    assert nid not in {item for item, *_rest in documents.eligible(profiles)}

    class Boom:
        def get_json(self, *_a, **_k):
            raise AssertionError("SAM was called for a GPR lead")

    out = watcher.check_notice(Boom(), nid)
    assert out["status"] != "UNKNOWN"
    with engine.connect() as conn:
        status = conn.execute(select(opportunities.c.amendment_status)
                              .where(opportunities.c.notice_id == nid)).scalar()
    assert status is None


def test_feedback_on_an_unknown_gpr_id_is_still_404():
    with client() as c:
        assert c.post(f"/opportunities/{EVENT}/feedback", headers=OWNER, json={"label": "bid"}).status_code == 404
        assert c.post(f"/gpr/events/{EVENT}/promote", headers=BOT).status_code == 404
