"""USAspending subawards in the award-intel pipeline: per-award subawards of the
likely incumbents, primes that subcontract (NAICS + agency, 3 FYs) grouped by
prime, honest statuses, state/local skip, caching, failure isolation, API and
brief. USAspending is faked (tests/usa_fakes.py)."""
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import award_intel, awards, bidrecord, leads
from scanner.db import engine, feedback, metadata
from usa_fakes import INCUMBENT, NOW, SCOPE_SUBS, TODAY, VA, Router, detail, notice, preset_agencies, seed, sub_row

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
CFG = award_intel.config({})
GID = INCUMBENT["generated_internal_id"]
AG = {"agency_filter": {"type": "awarding", "tier": "toptier", "name": VA}}


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    preset_agencies()
    yield
    awards.Usa._toptier = None


def base_with_incumbent():
    return {**AG, "office": {"awards": [awards._award(INCUMBENT)]}}


def build(usa, opp=None, now=NOW):
    return award_intel.build(opp or notice(), base_with_incumbent(), usa, CFG, ["238330"], today=TODAY, now=now)


# ------------------------------------------------------------------ parsing

def test_per_award_subawards_parsing_missing_uei_is_null():
    usa = Router()
    sc = build(usa)["subcontracting"]
    inc = sc["incumbents"][0]
    assert inc["status"] == "found" and inc["prime_name"] == "PEACH FLOORS LLC" and inc["confidence"] == "HIGH"
    first = inc["items"][0]
    assert first == {"sub_award_id": "SUB-1", "name": "ATLANTA CARPET SUPPLY", "uei": None, "amount": 30000.0,
                     "action_date": "2024-02-01", "description": "Carpet tiles supply"}
    body = usa.paths("/subawards/")[0][2]
    assert body["award_id"] == GID and body["sort"] == "amount" and body["order"] == "desc" and body["limit"] == 10
    assert sc["note"].startswith("Subaward data is self-reported")


def test_zero_subaward_count_needs_no_call():
    usa = Router()
    usa.details[GID] = detail(GID, subaward_count=0)
    inc = build(usa)["subcontracting"]["incumbents"][0]
    assert inc["status"] == "none found" and inc["items"] == [] and not usa.paths("/subawards/")


def test_naics_agency_search_grouped_by_prime():
    usa = Router()
    scope = build(usa)["subcontracting"]["scope"]
    assert scope["status"] == "found" and scope["naics"] == "238330" and scope["agency"] == VA
    names = [p["prime_name"] for p in scope["primes"]]
    assert names == ["ARMY PRIME CORP", "PEACH FLOORS LLC"]                  # by subcontracted total
    peach = scope["primes"][1]
    assert peach["url"] == "https://www.usaspending.gov/award/CONT_AWD_36C24723C0011_3600"
    assert peach["sub_count"] == 2 and peach["sub_total"] == 60000.0
    assert [(s["name"], s["uei"]) for s in peach["subs"]] == [("TILE PARTNER LLC", "TILEUEI"), ("NO UEI SUB INC", None)]
    assert peach["subs"][0]["action_date"] == "2025-01-15"
    call = [c for c in usa.paths("spending_by_award") if c[2].get("spending_level") == "subawards"][0][2]
    f = call["filters"]
    assert f["naics_codes"] == ["238330"] and f["agencies"][0]["name"] == VA
    assert f["award_type_codes"] == ["A", "B", "C", "D"] and f["time_period"][0]["start_date"].endswith("-10-01")
    assert "Sub-Recipient UEI" in call["fields"] and "prime_award_generated_internal_id" in call["fields"]


def test_group_by_prime_skips_rows_without_names_and_caps():
    rows = [sub_row(f"S{i}", f"SUB {i}", float(i), "P1", "PRIME ONE") for i in range(12)]
    rows += [{"Sub-Award ID": "junk"}, {"Prime Award ID": "P2"}]          # no sub name / no prime: skipped
    out = award_intel.group_by_prime(rows, max_primes=5, max_subs=3)
    assert len(out) == 1 and out[0]["sub_count"] == 12 and len(out[0]["subs"]) == 3
    assert out[0]["subs"][0]["name"] == "SUB 11"


def test_none_found_is_honest():
    usa = Router()
    usa.subawards = {}
    usa.scope_subs = []
    sc = build(usa)["subcontracting"]
    assert sc["status"] == "none found"
    assert sc["incumbents"][0]["status"] == "none found" and sc["scope"]["status"] == "none found"
    assert sc["scope"]["primes"] == []
    lines = award_intel.brief_lines(award_intel.brief_block(build(Router()) | {"subcontracting": sc}))
    assert any("subcontracting (none found): none found" in x and "FSRS" in x for x in lines)


def test_legacy_subawards_flag_fallback():
    usa = Router()
    req = httpx.Request("POST", "https://api.usaspending.gov/api/v2/search/spending_by_award/")
    orig = usa.post

    def post(path, body):
        if body.get("spending_level") == "subawards":
            usa.calls.append(("POST", path, body))
            raise httpx.HTTPStatusError("400", request=req, response=httpx.Response(400, request=req))
        return orig(path, body)
    usa.post = post
    out = award_intel.subaward_search(usa, {"naics_codes": ["238330"]}, 10)
    assert len(out["results"]) == len(SCOPE_SUBS)
    assert usa.calls[-1][2].get("subawards") is True and "spending_level" not in usa.calls[-1][2]


# ------------------------------------------------------------------ state / local

def test_state_local_leads_make_no_subaward_calls():
    leads.upsert_lead("gpr-9", title="County carpet", source="gpr", department="Cobb County")
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="gpr-9", label="bid", author="julio"))
    usa = Router()
    assert awards.refresh("gpr-9", usa)["status"] == "not applicable"
    assert usa.calls == []
    view = award_intel.notice_view("gpr-9")
    assert view["status"] == "not applicable" and "subcontracting" not in view


# ------------------------------------------------------------------ caching

def test_subawards_cached_within_ttl_then_refreshed():
    usa = Router()
    build(usa)
    n_award, n_scope = len(usa.paths("/subawards/")), len([c for c in usa.paths("spending_by_award")
                                                           if c[2].get("spending_level")])
    sc = build(usa)["subcontracting"]                                     # same day: all from the DB
    assert len(usa.paths("/subawards/")) == n_award == 1
    assert len([c for c in usa.paths("spending_by_award") if c[2].get("spending_level")]) == n_scope == 1
    assert sc["incumbents"][0]["cached"] and sc["scope"]["cached"]
    build(usa, now=NOW + timedelta(days=8))                               # after cache_days
    assert len(usa.paths("/subawards/")) == 2


# ------------------------------------------------------------------ failure isolation

def test_subaward_failures_are_recorded_not_raised():
    seed(notice("a1"))
    usa = Router(**{"/subawards/": RuntimeError("subawards 500"), "spending_level": RuntimeError("search 503")})
    row = awards.refresh("a1", usa)
    assert row["error"] is None and row["result"]["office"]["code"] == "36C247"
    intel = row["result"]["intel"]
    assert intel["incumbent"]["candidates"][0]["confidence"] == "HIGH"          # other parts intact
    assert intel["top_recipients"]["status"] == "found"
    sc = intel["subcontracting"]
    assert sc["status"] == "error" and "subawards 500" in sc["incumbents"][0]["error"]
    assert sc["incumbents"][0]["items"] == [] and "search 503" in sc["scope"]["error"]
    assert intel["status"] == "error"                       # retried later (awards.RETRY_ERROR_HOURS)


def test_subawards_can_be_switched_off():
    cfg = award_intel.config({"award_intel": {"subawards": {"enabled": False}}})
    usa = Router()
    intel = award_intel.build(notice(), base_with_incumbent(), usa, cfg, ["238330"], today=TODAY, now=NOW)
    assert intel["subcontracting"] is None and not usa.paths("/subawards/")


# ------------------------------------------------------------------ API + brief

def test_api_and_brief_show_subcontracting(monkeypatch):
    seed(notice("a1"))
    usa = Router()
    monkeypatch.setattr(awards, "client_for", lambda cfg: usa)
    c = TestClient(api_mod.app)
    assert c.post("/opportunities/a1/awards", headers=BOT).status_code == 200
    sc = c.get("/opportunities/a1/awards", headers=BOT).json()["intel"]["subcontracting"]
    assert sc["status"] == "found" and sc["scope"]["primes"][0]["subs"]
    assert sc["incumbents"][0]["items"][0]["name"] == "ATLANTA CARPET SUPPLY"
    b = c.get("/opportunities/a1/brief", headers=BOT).json()
    block = b["awards"]["intel"]["subcontracting"]
    assert block["top_primes"][0]["prime"] == "ARMY PRIME CORP"
    assert block["incumbent_subs"][0]["subs"] == ["ATLANTA CARPET SUPPLY", "GA INSTALLERS LLC"]
    assert "self-reported" in block["note"]
    text = bidrecord.brief_text(b)
    assert "subcontracting (found):" in text and "PEACH FLOORS LLC -> TILE PARTNER LLC" in text
    assert "FSRS" in text
