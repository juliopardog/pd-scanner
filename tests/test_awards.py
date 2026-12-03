"""Award history from USAspending.gov: matching helpers, the lookup, storage,
refresh rules and the API. USAspending is faked; nothing leaves the machine."""
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import awards, ingest, scoring
from scanner.config import load_profiles
from scanner.db import engine, metadata

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
NOW = datetime.now(timezone.utc)
TODAY = NOW.date()


def raw(pid, who, amount, start, end, desc, sub="Department of Veterans Affairs", state="GA"):
    return {"Award ID": pid, "Recipient Name": who, "Award Amount": amount, "Start Date": start,
            "End Date": end, "Awarding Agency": "Department of Veterans Affairs", "Awarding Sub Agency": sub,
            "Description": desc, "NAICS": {"code": "238330", "description": "FLOORING CONTRACTORS"},
            "PSC": {"code": "Z2DA"}, "Place of Performance State Code": state,
            "recipient_id": f"{who[:3]}-id", "generated_internal_id": f"CONT_AWD_{pid}"}


SOON = (TODAY + timedelta(days=60)).isoformat()
OFFICE_ROWS = [
    raw("36C24723C0011", "PEACH FLOORS LLC", 180000.0, "2023-01-10", SOON,
        "Flooring replacement Building 10 Atlanta VAMC carpet vinyl"),
    raw("36C24722P0412", "GEORGIA TILE INC", 42000.0, "2022-03-01", "2022-09-01", "VCT strip and wax"),
    raw("47QSWA20D0001", "NOT THIS OFFICE", 9e6, "2021-01-01", SOON, "matched the keyword elsewhere"),
]
STATE_ROWS = [raw(f"W912{i:02d}23C00{i:02d}", f"FIRM {i}", 10000.0 * (i + 1), "2024-01-01", "2024-06-01",
                  "carpet install") for i in range(8)]


class FakeUsa(awards.Usa):
    def __init__(self, fail=False):
        super().__init__(client=object())
        self.bodies, self.fail = [], fail

    def post(self, path, body):
        self.requests += 1
        self.bodies.append((path, body))
        if self.fail:
            raise RuntimeError("503 from USAspending")
        f = body.get("filters", {})
        if path == "/search/spending_by_award/":
            return {"results": OFFICE_ROWS if f.get("keywords") else STATE_ROWS}
        if path == "/search/spending_by_award_count/":
            return {"results": {"contracts": 3 if f.get("recipient_type_names") else 8}}
        if path == "/search/spending_by_category/recipient/":
            return {"results": [{"name": "FIRM 7", "amount": 80000.0, "recipient_id": "f7", "uei": "U7"}]}
        if path == "/autocomplete/awarding_agency/":
            return {"results": [{"subtier_agency": {"name": "Department of the Air Force"},
                                 "toptier_agency": {"name": "Department of Defense"}}]}
        raise AssertionError(path)

    def agency_filter(self, department, subtier):
        awards.Usa._toptier = {"department of defense": "Department of Defense",
                               "department of veterans affairs": "Department of Veterans Affairs"}
        return super().agency_filter(department, subtier)


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield
    awards.Usa._toptier = None


def notice(nid="a1", **kw):
    row = {
        "notice_id": nid, "solicitation_number": "36C24726Q0123", "title": "Flooring Replacement Building 10 Atlanta VAMC",
        "department": "VETERANS AFFAIRS, DEPARTMENT OF", "subtier": "VETERANS AFFAIRS, DEPARTMENT OF",
        "office": "247-NETWORK CONTRACT OFFICE 7", "posted_at": NOW - timedelta(days=1),
        "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB",
        "response_deadline": NOW + timedelta(days=20), "naics": "238330", "psc": "Z2DA",
        "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None, "office_state": "GA", "active": "Yes",
        "contact_name": None, "contact_email": None, "contact_phone": None,
        "link": f"https://sam.gov/opp/{nid}/view", "description": "Replace carpet with LVT. See attached.",
        "source": "bulk_csv",
    }
    row.update(kw)
    return row


def seed(*rows):
    ingest.upsert([dict(r) for r in rows], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())


# ------------------------------------------------------------------ helpers

@pytest.mark.parametrize("sol,code", [
    ("36C24726Q0123", "36C247"), ("FA3002-27-R-DSS4", "FA3002"), ("12445127B0004", "124451"),
    ("80NSSC27", None), ("SOL-123", None), (None, None), ("", None),
])
def test_office_code(sol, code):
    assert awards.office_code(sol) == code


@pytest.mark.parametrize("sam,usa", [
    ("AGRICULTURE, DEPARTMENT OF", "Department of Agriculture"),
    ("INTERIOR, DEPARTMENT OF THE", "Department of the Interior"),
    ("DEPT OF DEFENSE", "Department of Defense"),
    ("DEPT OF THE AIR FORCE", "Department of the Air Force"),
    ("FOREST SERVICE", "Forest Service"),
    ("HEALTH AND HUMAN SERVICES, DEPARTMENT OF", "Department of Health and Human Services"),
])
def test_agency_name(sam, usa):
    assert awards.agency_name(sam) == usa


def test_amount_stats():
    st = awards.amount_stats([{"amount": v} for v in (100, 200, 300, 400, 500, None, -5)])
    assert st["n"] == 5 and st["median"] == 300 and st["min"] == 100 and st["max"] == 500
    assert st["p25"] <= 300 <= st["p75"]
    assert awards.amount_stats([{"amount": None}]) is None


def test_likely_current_needs_ending_soon_and_shared_words():
    a = {"description": "flooring replacement building atlanta", "end": SOON}
    old = {"description": "flooring replacement building atlanta", "end": "2019-01-01"}
    other = {"description": "landscaping grounds", "end": SOON}
    hit = awards.likely_current("Flooring Replacement Atlanta VAMC", [old, other, a], TODAY)
    assert hit and hit["end"] == SOON and "flooring" in hit["shared_words"]
    assert awards.likely_current("Flooring Replacement Atlanta VAMC", [old, other], TODAY) is None


# ------------------------------------------------------------------ lookup

def test_lookup_office_state_incumbent():
    usa = FakeUsa()
    out = awards.lookup(notice(), {"resolved_state": "GA", "location_basis": "pop"}, usa, TODAY)
    off = out["office"]
    assert off["code"] == "36C247" and off["count"] == 2          # the 47QSWA award is another office
    assert [a["recipient"] for a in off["awards"]] == ["PEACH FLOORS LLC", "GEORGIA TILE INC"]
    assert off["awards"][0]["url"] == "https://www.usaspending.gov/award/CONT_AWD_36C24723C0011"
    sim = out["similar"]
    assert sim["filters"] == {"place_of_performance_locations": [{"country": "USA", "state": "GA"}]}
    assert sim["count"] == 8 and sim["sdvosb_count"] == 3 and sim["amounts"]["n"] == 8
    assert sim["top_winners"][0]["url"] == "https://www.usaspending.gov/recipient/f7/latest"
    assert out["likely_current"]["recipient"] == "PEACH FLOORS LLC"
    # every query is contracts only, NAICS-limited, for the last five years
    # (the value-ladder pools filter on PSC instead: see test_value.py)
    for path, body in usa.bodies:
        f = body.get("filters", {})
        if path.startswith("/search/") and "psc_codes" not in f:
            assert f["award_type_codes"] == ["A", "B", "C", "D"] and f["naics_codes"] == ["238330"]


def test_lookup_remote_work_uses_agency():
    usa = FakeUsa()
    opp = notice(solicitation_number="SOL-9", department="DEPT OF DEFENSE", subtier="DEPT OF THE AIR FORCE")
    out = awards.lookup(opp, {"resolved_state": "MS", "location_basis": "office"}, usa, TODAY)
    assert out["office"] is None
    assert out["similar"]["filters"] == {"agencies": [{"type": "awarding", "tier": "subtier",
                                                       "name": "Department of the Air Force",
                                                       "toptier_name": "Department of Defense"}]}
    assert "Department of the Air Force" in out["similar"]["label"]


def test_lookup_without_naics_is_an_error():
    with pytest.raises(ValueError):
        awards.lookup(notice(naics=None), None, FakeUsa(), TODAY)


# ------------------------------------------------------------------ storage and refresh rules

def test_run_stores_and_skips_fresh_lookups():
    seed(notice("a1"))
    usa = FakeUsa()
    st = awards.run(load_profiles(), usa)
    assert st["looked_up"] == 1 and st["errors"] == 0 and st["requests"] >= 4
    got = awards.get("a1")
    assert got["error"] is None and got["result"]["office"]["code"] == "36C247" and got["fetched_at"]
    assert awards.candidates(load_profiles()) == []                 # fresh: not looked up again
    # an amendment makes it stale
    seed(notice("a1", response_deadline=NOW + timedelta(days=25)))
    assert awards.candidates(load_profiles()) == ["a1"]


def test_errors_are_stored_and_retried_later():
    seed(notice("a1"))
    st = awards.run(load_profiles(), FakeUsa(fail=True))
    assert st["errors"] == 1 and "503" in awards.get("a1")["error"]
    assert awards.candidates(load_profiles()) == []                 # not hammered every cycle
    later = NOW + timedelta(hours=awards.RETRY_ERROR_HOURS + 1)
    assert awards.candidates(load_profiles(), now=later) == ["a1"]


def test_usaspending_down_is_recorded_not_raised():
    seed(notice("a1"), notice("a2", solicitation_number="36C24726Q0124"))
    st = awards.run(load_profiles())          # conftest blocks the real client
    assert st["looked_up"] == 0 and st["errors"] == 2
    assert "network disabled" in awards.get("a1")["error"]


# ------------------------------------------------------------------ API

def test_api_get_and_refresh(monkeypatch):
    seed(notice("a1"))
    c = TestClient(api_mod.app)
    r = c.get("/opportunities/a1/awards", headers=BOT)
    assert r.status_code == 200 and r.json()["item"] is None
    monkeypatch.setattr(awards, "Usa", FakeUsa)
    r = c.post("/opportunities/a1/awards", headers=BOT)
    assert r.status_code == 200, r.text
    assert r.json()["item"]["result"]["likely_current"]["recipient"] == "PEACH FLOORS LLC"
    d = c.get("/opportunities/a1", headers=BOT).json()
    assert d["awards"]["result"]["similar"]["count"] == 8
    assert c.get("/opportunities/nope/awards", headers=BOT).status_code == 404


def test_api_refresh_failure_is_502(monkeypatch):
    seed(notice("a1"))
    monkeypatch.setattr(awards, "Usa", lambda: FakeUsa(fail=True))
    r = TestClient(api_mod.app).post("/opportunities/a1/awards", headers=BOT)
    assert r.status_code == 502 and "503" in r.json()["detail"]
