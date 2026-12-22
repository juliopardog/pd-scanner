"""Dec 22 (PR 4): buying offices from USAspending, sources sought reply
reminders, weight proposals from labels. Nothing leaves the machine."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import actions, buyers, ingest, proposals, sourcing
from scanner import api as api_mod
from scanner.config import load_profiles
from scanner.db import action_items, engine, metadata, scores
from test_summaries import notice

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


# --------------------------------------------------------- buying offices ---

def _row(aid, amount, who, date, desc="Laptops"):
    return {"Award ID": aid, "Recipient Name": who, "Award Amount": amount, "Start Date": date,
            "Base Obligation Date": date, "Awarding Sub Agency": "Veterans Affairs", "Description": desc,
            "NAICS": {"code": "334111"}, "generated_internal_id": f"CONT_{aid}"}


class FakeUsa:
    def __init__(self, pages):
        self.pages, self.bodies, self.requests = pages, [], 0

    def post(self, path, body):
        assert path == "/search/spending_by_award/"
        self.bodies.append(body)
        self.requests += 1
        rows = self.pages[body["page"] - 1] if body["page"] <= len(self.pages) else []
        return {"results": rows, "page_metadata": {"hasNext": body["page"] < len(self.pages)}}


def test_offices_are_grouped_by_office_code_and_ranked():
    usa = FakeUsa([[_row("36C24725P0001", 12000, "Vet IT LLC", "2026-10-01"),
                    _row("36C24725P0002", 8000, "Other Vet Inc", "2026-11-01"),
                    _row("W912HN25P0003", 30000, "Vet IT LLC", "2026-09-01"),
                    _row("NOTACODE", 5000, "X", "2026-01-01")]])
    out = buyers.refresh(usa=usa, now=NOW)
    assert out["offices"] == 2 and out["awards"] == 4
    f = usa.bodies[0]["filters"]
    assert f["recipient_type_names"] == buyers.VET_TYPES and f["award_amounts"][0]["upper_bound"] == 250_000
    lst = buyers.listing()
    assert [o["office_code"] for o in lst["items"]] == ["36C247", "W912HN"]
    va = lst["items"][0]
    assert va["awards"] == 2 and va["total_amount"] == 20000 and va["vendors"] == 2
    assert va["recent"][0]["date"] == "2026-11-01" and "items[].agency" in lst["untrusted_fields"]
    assert not buyers.due(NOW) and buyers.due(NOW + timedelta(days=8))


def test_a_cut_short_list_says_how_far_back_it_reaches(monkeypatch):
    monkeypatch.setattr(buyers, "PAGES", 1)
    page = [_row(f"36C24725P{i:04d}", 100, "A", f"2026-{1 + i % 12:02d}-01") for i in range(100)]
    usa = FakeUsa([page, page])
    out = buyers.refresh(usa=usa, now=NOW)
    assert out["complete"] is False and out["window_start"] == "2026-01-01"
    assert buyers.listing()["window_start"] == "2026-01-01"


def test_outage_keeps_the_last_list():
    buyers.refresh(usa=FakeUsa([[_row("36C24725P0001", 1, "A", "2026-10-01")]]), now=NOW)

    class Down:
        requests = 0

        def post(self, *a):
            raise RuntimeError("USAspending down")
    assert buyers.refresh(usa=Down(), now=NOW)["kept"] is True
    assert len(buyers.listing()["items"]) == 1


def test_buyers_api():
    buyers.refresh(usa=FakeUsa([[_row("36C24725P0001", 1, "A", "2026-10-01")]]), now=NOW)
    api = TestClient(api_mod.app)
    assert api.get("/buyers", headers=BOT).json()["items"][0]["office_code"] == "36C247"
    assert api.post("/buyers/refresh", headers=BOT).status_code == 403


# ------------------------------------------------- sources sought reminders ---

def _capture(nid, label=None, track="resell_supply", days=10):
    ingest.upsert([notice(nid, type="Sources Sought", base_type="Sources Sought",
                          response_deadline=NOW + timedelta(days=days))], {"SDVOSBC", "SBA"})
    with engine.begin() as c:
        c.execute(insert(scores).values(notice_id=nid, profile_id="pardo-digital", score=60, bucket="maybe",
                                        track=track, pursuit="capture", notice_version=1, profile_hash="x",
                                        scored_at=NOW))
    if label:
        api = TestClient(api_mod.app)
        r = api.post(f"/opportunities/{nid}/feedback", headers=OWNER, json={"label": label})
        assert r.status_code in (200, 201), r.text


def test_sources_sought_get_a_reply_reminder_once(monkeypatch):
    monkeypatch.setattr(actions, "_emit", lambda *a, **k: None)
    _capture("ss1")
    _capture("ss2", track="flooring")
    out = sourcing.stage_sources_sought(load_profiles())
    assert out["staged"] == 1
    with engine.connect() as c:
        a = c.execute(select(action_items)).one()
    assert a.action_type == "rfi_response" and a.owner_bot == "bid-writer" and a.notice_id == "ss1"
    assert "sends nothing" in a.summary and a.status == "pending"
    assert sourcing.stage_sources_sought(load_profiles())["staged"] == 0


def test_only_new_reminders_count_against_the_limit(monkeypatch):
    monkeypatch.setattr(actions, "_emit", lambda *a, **k: None)
    for i in range(3):
        _capture(f"ss{i}", days=5 + i)
    assert sourcing.stage_sources_sought(load_profiles(), limit=2)["staged"] == 2
    assert sourcing.stage_sources_sought(load_profiles(), limit=2)["staged"] == 1


def test_no_reminder_once_julio_passed(monkeypatch):
    monkeypatch.setattr(actions, "_emit", lambda *a, **k: None)
    _capture("ss1", label="not_interested")
    assert sourcing.stage_sources_sought(load_profiles())["staged"] == 0


# ------------------------------------------------------- weight proposals ---

def _fp(nid, words, track="resell_supply", lane="C"):
    return {"notice_id": nid, "title": f"t{nid}", "track": track, "lane": lane,
            "rules_reasons": [f"+10 '{w}' in title" for w in words], "labelled_at": NOW.isoformat()}


def test_lower_a_keyword_that_lifts_leads_he_passes_on():
    profile = load_profiles()["pardo-digital"]
    fps = [_fp(str(i), ["switch"]) for i in range(4)]
    hits = [{"track": "resell_supply", "rules_reasons": ["+10 'laptop' in title"]}]
    props = proposals.build(fps, hits, [], profile, now=NOW)
    p = next(p for p in props if p["item"] == "switch")
    assert p["kind"] == "lower_keyword" and p["cases"] == 4 and p["new_this_week"] == 4
    w = proposals._weight(profile, "resell_supply", "keyword", "switch")
    assert p["current"] == w and p["proposed"] == max(1.0, round(w / 2))
    # a keyword that also drives the leads he wants is left alone
    hits = [{"track": "resell_supply", "rules_reasons": ["+10 'switch' in title"]}] * 2
    assert not [p for p in proposals.build(fps, hits, [], profile) if p["item"] == "switch"]
    assert proposals.build(fps[:2], [], [], profile) == []          # too few cases
    # a weight already at 1 has nothing to lower
    low = {"tracks": {"resell_supply": {"keywords": {"switch": 1}}}}
    assert proposals.build(fps, [], [], low) == []


def test_review_a_rule_that_rejects_leads_he_wants():
    misses = [{"notice_id": str(i), "title": "x", "track": "resell_supply", "lane": "C",
               "rules_rejected_by": "out_of_capability"} for i in range(3)]
    props = proposals.build([], [], misses, {}, now=NOW)
    assert props[0]["kind"] == "review_rule" and props[0]["item"] == "out_of_capability"


def test_decisions_and_dismissed_proposals_stay_hidden_until_more_leads_back_them():
    p = {"key": "k1", "cases": 3, "text": "t"}
    assert proposals.with_decisions("pardo-digital", [dict(p)])[0]["decision"] is None
    proposals.decide("pardo-digital", "k1", "dismissed", "julio", 3)
    assert proposals.with_decisions("pardo-digital", [dict(p)]) == []
    assert proposals.with_decisions("pardo-digital", [{**p, "cases": 4}])[0]["decision"] is None
    proposals.decide("pardo-digital", "k1", "accepted", "julio", 4)
    assert proposals.with_decisions("pardo-digital", [{**p, "cases": 4}])[0]["decision"] == "accepted"
    with pytest.raises(ValueError):
        proposals.decide("pardo-digital", "k1", "applied", "julio", 4)


def test_tuning_returns_proposals_and_only_julio_decides():
    api = TestClient(api_mod.app)
    r = api.get("/tuning/pardo-digital", headers=BOT)
    assert r.status_code == 200 and r.json()["proposals"] == []
    assert api.post("/tuning/pardo-digital/proposals/nope", headers=BOT,
                    json={"decision": "accepted"}).status_code == 403
    assert api.post("/tuning/pardo-digital/proposals/nope", headers=OWNER,
                    json={"decision": "accepted"}).status_code == 404
