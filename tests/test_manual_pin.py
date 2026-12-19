"""POST /opportunities/manual and pinned labels: a lead tracked by hand is stored
once, its label and note survive scans, and a lead labelled bid or research stays
in the default lists even when the scorer rated it not useful or SAM's date passed."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import ingest, scoring
from scanner.config import load_profiles
from scanner.db import annotations, engine, feedback, metadata, opportunities, scores

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}          # "grok-test", a status-setter bot
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
NOW = datetime.now(timezone.utc)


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


NAVSUP = {"notice_id": "1301433178", "solicitation_number": "1301433178", "source": "sam_rfi",
          "notice_type": "rfi", "title": "NAVSUP KVM switches Sources Sought", "agency": "NAVSUP",
          "due_date": (NOW + timedelta(days=20)).isoformat(), "label": "research",
          "bot_note": "Real response date is in the RFI attachment."}


def sam_row(nid, **kw):
    row = {
        "notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": f"Lead {nid}",
        "department": "VA", "subtier": None, "office": "NCA",
        "posted_at": NOW - timedelta(days=3), "type": "Sources Sought", "base_type": "Sources Sought",
        "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB", "response_deadline": NOW - timedelta(days=1),
        "naics": "541512", "psc": "D399", "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None,
        "office_state": "GA", "active": "Yes", "contact_name": None, "contact_email": None,
        "contact_phone": None, "link": f"https://sam.gov/opp/{nid}/view",
        "description": "Desktop as a service.", "source": "bulk_csv",
    }
    row.update(kw)
    return row


def pin(client, headers=BOT, expect=(200, 201), **body):
    r = client.post("/opportunities/manual", headers=headers, json=body or NAVSUP)
    assert r.status_code in (expect if isinstance(expect, tuple) else (expect,)), r.text
    return r.json()


def force_not_useful(nid):
    with engine.begin() as c:
        c.execute(update(scores).where(scores.c.notice_id == nid).values(bucket="not_useful", score=10))


def listed(client, **params):
    params.setdefault("keep_pinned", "true")      # what the dashboard's lists send
    r = client.get("/opportunities", headers=OWNER, params={"limit": 500, **params})
    assert r.status_code == 200, r.text
    return {i["notice_id"] for i in r.json()["items"]}


def test_new_lead_is_stored_labelled_and_noted(client):
    out = pin(client, expect=201)
    assert out["created"] and out["notice_id"] == "1301433178"
    assert out["label_result"] == {"set": True, "status": "research"} and out["note_result"]["added"]
    with engine.connect() as c:
        o = c.execute(select(opportunities).where(opportunities.c.notice_id == "1301433178")).first()
        fb = c.execute(select(feedback.c.label, feedback.c.author, feedback.c.on_behalf_of)).all()
    assert o.manual_ingest and o.ingested_by == "grok-test" and o.type == "Sources Sought"
    assert [tuple(f) for f in fb] == [("research", "grok-test", "julio")]


def test_repeat_is_idempotent(client):
    pin(client, expect=201)
    again = pin(client, expect=200)
    assert again["duplicate"] and not again["label_result"]["set"]
    assert again["label_result"]["reason"] == "already the lead's status" and not again["note_result"]["added"]
    with engine.connect() as c:
        assert c.execute(select(func.count()).select_from(opportunities)).scalar() == 1
        assert c.execute(select(func.count()).select_from(feedback)).scalar() == 1
        assert c.execute(select(func.count()).select_from(annotations)).scalar() == 1


def test_existing_sam_notice_found_by_solicitation_number_is_not_rewritten(client):
    ingest.upsert([sam_row("abc123", solicitation_number="36C10B27Q0168", title="VA NCA DaaS")], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    out = pin(client, expect=200, notice_id="36C10B27Q0168", solicitation_number="36C10B27Q0168",
              source="sam_rfi", title="something else", label="market_research", bot_note="tracking it")
    assert out["notice_id"] == "abc123" and out["label_result"]["status"] == "research"
    with engine.connect() as c:
        assert c.execute(select(opportunities.c.title).where(opportunities.c.notice_id == "abc123")).scalar() \
            == "VA NCA DaaS"


def test_label_and_note_survive_a_scan_and_a_rescore(client):
    ingest.upsert([sam_row("abc123")], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    pin(client, notice_id="abc123", source="sam_rfi", label="bid", bot_note="pinned")
    ingest.upsert([sam_row("abc123", description="Amended text.", response_deadline=NOW + timedelta(days=2))],
                  {"SDVOSBC"})
    scoring.score_all(load_profiles())
    detail = client.get("/opportunities/abc123", headers=OWNER).json()
    assert detail["status_now"]["status"] == "bid"
    assert any(a["body"] == "pinned" for a in detail["annotations"])


def test_bot_outside_the_lane_stores_the_lead_but_not_the_label(client, monkeypatch):
    from scanner.config import settings
    monkeypatch.setattr(settings, "bot_status_setters", ("someone-else",))
    out = pin(client, expect=201)
    assert not out["label_result"]["set"] and out["label_result"]["http_status"] == 403
    assert out["notice_id"] == "1301433178"


def test_bad_values_are_refused(client):
    pin(client, expect=422, **{**NAVSUP, "source": "carrier_pigeon"})
    pin(client, expect=422, **{**NAVSUP, "label": "won"})
    pin(client, expect=422, **{**NAVSUP, "notice_type": "memo"})
    pin(client, expect=422, source="email", title="no ids")


# ------------------------------------------------- the default view (BidSculper's note) ---

@pytest.mark.parametrize("label", ["bid", "research"])
def test_bid_or_research_shows_by_default_despite_not_useful_and_a_past_sam_date(client, label):
    ingest.upsert([sam_row("pinned1"), sam_row("plain1")], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    force_not_useful("pinned1")
    force_not_useful("plain1")
    pin(client, notice_id="pinned1", source="sam_rfi", label=label)
    # The Opportunities page's Market Research tab (a Sources Sought is capture) and the
    # plain list both show it; the unlabelled one with the same score and date stays hidden.
    for params in ({"pursuit": "capture"}, {}):
        got = listed(client, **params)
        assert "pinned1" in got and "plain1" not in got


def test_default_list_without_pursuit_shows_the_pinned_lead(client):
    ingest.upsert([sam_row("pinned1")], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    force_not_useful("pinned1")
    assert "pinned1" not in listed(client)
    pin(client, notice_id="pinned1", source="sam_rfi", label="research")
    assert "pinned1" not in listed(client, keep_pinned="false")      # bots ask for it
    assert "pinned1" in listed(client)
    # Other labels don't pin, and the rejected list is unchanged.
    client.post("/opportunities/pinned1/feedback", headers=OWNER, json={"label": "not_interested"})
    assert "pinned1" not in listed(client)


def test_explicit_label_filters_still_apply(client):
    ingest.upsert([sam_row("pinned1")], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    pin(client, notice_id="pinned1", source="sam_rfi", label="research")
    assert "pinned1" not in listed(client, labels="bid")
    assert "pinned1" not in listed(client, exclude_labels="research")


def test_dashboard_lists_ask_for_pinned_leads_and_exact_bucket_calls_stay_exact(client):
    ingest.upsert([sam_row("pinned1")], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    force_not_useful("pinned1")
    pin(client, notice_id="pinned1", source="sam_rfi", label="research")
    dashboard = {"bucket": ["interested", "maybe"], "pursuit": "capture", "open_only": "true",
                 "exclude_labels": ["no_bid", "not_interested", "lost", "not_useful", "cancelled"]}
    assert "pinned1" in listed(client, **dashboard)
    # A caller that doesn't ask gets exactly the buckets and dates it named.
    assert "pinned1" not in listed(client, **dashboard, keep_pinned="false")
