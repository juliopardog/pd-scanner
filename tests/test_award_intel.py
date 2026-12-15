"""Award intelligence (scanner/award_intel.py) on top of the award history:
incumbent matching with confidence, award details, top recipients with flags,
recompete watch, state/local skip, caching, rate limiting, failure isolation,
API, brief, and the never-touch-a-lead invariant. USAspending is faked."""
from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import award_intel, awards, bidrecord, cycle, ingest, leads, notify
from scanner.config import load_profiles
from scanner.db import (
    api_call_counts, award_details, award_lookups, engine, feedback, metadata, opportunities, scores,
    usaspending_cache,
)
import usa_fakes
from usa_fakes import (
    INCUMBENT, NOW, SOON, TODAY, VA, Router, detail, notice, preset_agencies, raw, seed,
)

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
ORIG_POST, ORIG_GET = awards.Usa.post, awards.Usa.get     # before conftest blocks them
CFG = award_intel.config({})
PARDO = ["238330", "423430", "541511", "541512"]
GID = INCUMBENT["generated_internal_id"]


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    preset_agencies()
    yield
    awards.Usa._toptier = None


def a(pid, desc, end=SOON, sub=VA, naics="238330", psc="Z2DA", who="X LLC"):
    return awards._award(raw(pid, who, 1000.0, end, desc, sub=sub, naics=naics, psc=psc))


def opp(**kw):
    return notice(**kw)


# ------------------------------------------------------------------ incumbent matching

def test_confidence_levels_and_reasons():
    base = {
        "office": {"awards": [a("36C24723C0011", "Flooring replacement Building 10 Atlanta VAMC carpet")]},
        "similar": {"awards": [
            a("36C25024C0099", "flooring Atlanta lobby", who="MED LLC"),                      # VA, NAICS, PSC, 2 words
            a("W91224C0001", "flooring work", sub="Department of the Army", who="LOW LLC"),   # NAICS + 1 word
            a("W91224C0002", "landscaping grounds", who="NONE LLC"),                          # no shared words
            a("36C24719C0001", "Flooring replacement Atlanta VAMC", end="2020-01-01", who="OLD LLC"),  # long ended
        ]},
    }
    got = award_intel.match_incumbents(opp(), base, TODAY)
    by = {c["recipient"]: c for c in got}
    assert set(by) == {"X LLC", "MED LLC", "LOW LLC"}                       # never invented, never the unrelated
    hi = by["X LLC"]
    assert hi["confidence"] == "HIGH" and "same buying office 36C247" in hi["reason"]
    assert "same NAICS 238330" in hi["reason"] and "atlanta" in hi["reason"]
    assert by["MED LLC"]["confidence"] == "MEDIUM" and "same agency (Department of Veterans Affairs)" in by["MED LLC"]["reason"]
    assert "same PSC Z2DA" in by["MED LLC"]["reason"]
    assert by["LOW LLC"]["confidence"] == "LOW"
    assert [c["confidence"] for c in got] == ["HIGH", "MEDIUM", "LOW"]      # ranked
    assert hi["url"].startswith("https://www.usaspending.gov/award/CONT_AWD_36C24723C0011")
    assert hi["generated_id"] == "CONT_AWD_36C24723C0011_3600"


def test_cited_predecessor_is_high_even_if_ended():
    pre = a("36C24719C0005", "something else entirely", end="2020-01-01", who="CITED LLC")
    base = {"predecessors": {"cited": ["36C24719C0005"], "awards": [pre]}}
    got = award_intel.match_incumbents(opp(), base, TODAY)
    assert got[0]["confidence"] == "HIGH" and got[0]["recipient"] == "CITED LLC"
    assert "cites contract 36C24719C0005" in got[0]["reason"]


def test_solicitation_number_on_the_award_upgrades_to_high():
    c = {"confidence": "LOW", "reason": "description shares flooring"}
    award_intel.upgrade_by_solicitation(c, {"solicitation_identifier": "36C247-26-Q-0123"}, "36C24726Q0123")
    assert c["confidence"] == "HIGH" and "solicitation 36C24726Q0123" in c["reason"]
    c2 = {"confidence": "LOW", "reason": "x"}
    award_intel.upgrade_by_solicitation(c2, {"solicitation_identifier": None}, "36C24726Q0123")
    assert c2["confidence"] == "LOW"


def test_no_match_says_no_incumbent_found_never_a_guess():
    base = {"similar": {"awards": [a("W91224C0002", "landscaping grounds", who="NONE LLC")]}}
    usa = Router()
    intel = award_intel.build(opp(), base, usa, CFG, PARDO, today=TODAY, now=NOW)
    assert intel["incumbent"] == {"status": "none", "message": "no incumbent found", "candidates": []}
    assert not usa.paths("/awards/")                                    # nothing to fetch details for
    block = award_intel.brief_block(intel)
    assert block["incumbent"] == "no incumbent found"
    assert "no incumbent found" in "\n".join(award_intel.brief_lines(block))


# ------------------------------------------------------------------ award detail extraction

def test_parse_detail_real_shape():
    d = award_intel.parse_detail(detail(GID, potential_end="2027-09-30"))
    assert d["recipient_name"] == "PEACH FLOORS LLC" and d["recipient_uei"] == "PEACHUEI0001"
    assert d["obligated"] == 180000.0 and d["potential_total_value"] == 240000.0
    assert d["start_date"] == "2023-01-10" and d["end_date"] == SOON
    assert d["potential_end_date"] == "2027-09-30"                      # "2027-09-30 00:00:00" trimmed
    assert d["extent_competed"].startswith("FULL AND OPEN") and d["set_aside"].startswith("SERVICE DISABLED")
    assert d["number_of_offers"] == 4 and d["naics"] == "238330" and d["subaward_count"] == 2
    assert d["url"] == f"https://www.usaspending.gov/award/{GID}"
    assert d["flags"] == {"sdvosb": True, "vosb": True, "small": True}


def test_parse_detail_missing_fields_are_none():
    d = award_intel.parse_detail({"generated_unique_award_id": "CONT_AWD_X_1", "recipient": None,
                                  "latest_transaction_contract_data": None, "period_of_performance": {}})
    for k in ("recipient_name", "recipient_uei", "obligated", "potential_total_value", "start_date", "end_date",
              "potential_end_date", "extent_competed", "set_aside", "number_of_offers", "naics"):
        assert d[k] is None, k
    assert d["flags"] == {"sdvosb": None, "vosb": None, "small": None}
    assert award_intel.parse_detail(None)["recipient_name"] is None
    # older field name for the potential value; garbage numbers -> None
    d2 = award_intel.parse_detail({"base_and_all_options_value": "5000", "total_obligation": "n/a",
                                   "latest_transaction_contract_data": {"number_of_offers_received": "lots"}})
    assert d2["potential_total_value"] == 5000.0 and d2["obligated"] is None and d2["number_of_offers"] is None
    assert award_intel.category_flags(["Not Designated a Small Business"]) == {"sdvosb": None, "vosb": None,
                                                                               "small": False}


# ------------------------------------------------------------------ top recipients

def test_top_recipients_flags_true_false_and_unknown():
    usa = Router()
    out = award_intel.top_recipients(usa, {"naics_codes": ["238330"]}, 10)
    by = {i["name"]: i for i in out["items"]}
    peach, big, large, myst = by["PEACH FLOORS LLC"], by["BIG FLOORS INC"], by["LARGE CO"], by["MYSTERY LLC"]
    assert (peach["sdvosb"], peach["vosb"], peach["small"]) == (True, True, True)
    assert big["sdvosb"] is False                 # SDVOSB list was complete and BIG is not in it
    assert big["vosb"] is None                    # VOSB list incomplete: unknown, not "no"
    assert big["small"] is None and "mixed" in big["flag_basis"]["small"]
    assert large["small"] is False and myst["small"] is None
    assert peach["url"] == "https://www.usaspending.gov/recipient/peach-C/latest"
    sent = [c[2]["filters"].get("recipient_type_names") for c in usa.paths("spending_by_category")]
    assert sent == [None, ["service_disabled_veteran_owned_business"], ["veteran_owned_business"],
                    ["small_business"], ["other_than_small_business"]]


def test_top_recipients_full_page_with_hasnext_false_is_incomplete():
    """Live USAspending returned exactly limit=100 rows with hasNext=False, so a
    full page must not count as the complete list: absent stays unknown, not False."""
    filler = [usa_fakes.recip(f"SB {i}", f"sb-{i}-C", f"SBUEI{i}") for i in range(award_intel.FLAG_LIST_LIMIT - 1)]

    class FullPage(Router):
        def post(self, path, body):
            out = super().post(path, body)
            t = (body.get("filters") or {}).get("recipient_type_names")
            if t == ["service_disabled_veteran_owned_business"]:
                out = {"results": [usa_fakes.TOP[0], *filler], "page_metadata": {"hasNext": False}}
            return out

    usa = FullPage()
    out = award_intel.top_recipients(usa, {"naics_codes": ["238330"]}, 10)
    by = {i["name"]: i for i in out["items"]}
    assert by["PEACH FLOORS LLC"]["sdvosb"] is True
    assert by["BIG FLOORS INC"]["sdvosb"] is None                     # not False: list may be truncated
    assert by["BIG FLOORS INC"]["flag_basis"]["sdvosb"].startswith("unknown")
    assert out["flag_lists"]["sdvosb"]["complete"] is False
    sent = [c[2]["limit"] for c in usa.paths("spending_by_category")[1:]]
    assert sent == [award_intel.FLAG_LIST_LIMIT] * 4
    # a short page with hasNext=False is still trusted as complete
    assert out["flag_lists"]["small"]["complete"] is True


def test_top_recipients_scope_is_naics_agency_and_three_fiscal_years():
    usa = Router()
    intel = award_intel.build(opp(), {"agency_filter": {"type": "awarding", "tier": "toptier", "name": VA}},
                              usa, CFG, PARDO, today=date(2026, 12, 13), now=NOW)
    tr = intel["top_recipients"]
    assert tr["naics"] == "238330" and tr["agency"] == VA and tr["fiscal_years"].startswith("FY2025–FY2027")
    f = usa.paths("spending_by_category")[0][2]["filters"]
    assert f["naics_codes"] == ["238330"] and f["agencies"][0]["name"] == VA
    assert f["time_period"] == [{"start_date": "2024-10-01", "end_date": "2026-12-13"}]
    assert award_intel.fiscal_years(date(2026, 9, 30), 3)["start_date"] == "2023-10-01"


# ------------------------------------------------------------------ recompete watch

@pytest.mark.parametrize("pe,in_window", [
    ("2027-06-12", False),     # just under 6 months
    ("2027-06-13", True),      # exactly 6 months
    ("2027-09-01", True),      # inside
    ("2028-06-13", True),      # exactly 18 months
    ("2028-06-14", False),     # just over 18 months
])
def test_recompete_window_boundaries(pe, in_window):
    st = award_intel.recompete_status(pe, "238330", date(2026, 12, 13), CFG, PARDO)
    assert st["in_window"] is in_window and st["flag"] is in_window


def test_recompete_missing_potential_end_or_other_naics_is_not_flagged():
    st = award_intel.recompete_status(None, "238330", date(2026, 12, 13), CFG, PARDO)
    assert st["in_window"] is None and st["flag"] is False and "unknown" in st["why"]
    st = award_intel.recompete_status("2027-09-01", "999999", date(2026, 12, 13), CFG, PARDO)
    assert st["in_window"] is True and st["flag"] is False and "not one of Pardo's" in st["why"]
    cfg = award_intel.config({"award_intel": {"recompete_watch": {"min_months": 1, "max_months": 3}}})
    assert award_intel.window(date(2026, 12, 13), cfg) == {"min_months": 1, "max_months": 3,
                                                           "start": "2027-01-13", "end": "2027-03-13"}
    assert award_intel.add_months(date(2027, 8, 31), 6) == date(2028, 2, 29)


def test_pardo_naics_are_read_from_the_profile():
    prof, cfg = award_intel.profile_config(load_profiles())
    codes = award_intel.pardo_naics(prof, cfg)
    assert {"541511", "541512", "423430", "238330"} <= set(codes)
    assert not set(codes) & set(prof["intake"]["excluded_naics"])
    assert (cfg["recompete_watch"]["min_months"], cfg["recompete_watch"]["max_months"]) == (6, 18)
    explicit = {"award_intel": {"recompete_watch": {"naics": ["541512"]}}}
    assert award_intel.pardo_naics(explicit) == ["541512"]
    assert award_intel.pardo_naics({"tracks": {"t": {"naics": {"423430": 5, "5415": 2}}}}) == ["423430"]


def test_notice_panel_flags_recompete_and_watch_list(monkeypatch):
    seed(notice("a1"))
    usa = Router()
    pe = (TODAY + timedelta(days=300)).isoformat()            # ~10 months out
    usa.details[GID] = detail(GID, potential_end=pe)
    row = awards.refresh("a1", usa)
    intel = row["result"]["intel"]
    c = intel["incumbent"]["candidates"][0]
    assert c["recompete"]["flag"] and intel["recompete_watch"] is True
    w = award_intel.watch_list(*award_intel.profile_config(load_profiles()))
    assert [i["award_id"] for i in w["items"]] == ["36C24723C0011"]
    assert w["items"][0]["notices"][0]["notice_id"] == "a1" and w["items"][0]["notices"][0]["confidence"] == "HIGH"
    # outside the window: not listed
    usa.details[GID] = detail(GID, potential_end=(TODAY + timedelta(days=900)).isoformat())
    with engine.begin() as conn:
        conn.execute(award_details.delete())
    awards.refresh("a1", usa)
    assert award_intel.watch_list(*award_intel.profile_config(load_profiles()))["items"] == []


def test_sweep_fetches_details_only_for_awards_ending_before_window_end():
    usa = Router()
    gid_in, gid_far = "CONT_AWD_SWEEP1_3600", "CONT_AWD_SWEEP2_3600"
    usa.sweep_rows = [
        {"Award ID": "SWEEP2", "End Date": (TODAY + timedelta(days=900)).isoformat(), "generated_internal_id": gid_far},
        {"Award ID": "SWEEP1", "End Date": (TODAY + timedelta(days=100)).isoformat(), "generated_internal_id": gid_in},
        {"Award ID": "OLD", "End Date": "2020-01-01", "generated_internal_id": "CONT_AWD_OLD"},
    ]
    usa.details[gid_in] = detail(gid_in, potential_end=(TODAY + timedelta(days=250)).isoformat(), naics="541512")
    prof = {"award_intel": {"recompete_watch": {"naics": ["541512"]}}}
    cfg = award_intel.config(prof)
    st = award_intel.sweep(usa, prof, cfg, today=TODAY, now=NOW)
    assert st["candidates"] == 1 and st["details"] == 1
    assert [c[1] for c in usa.paths("/awards/")] == [f"/awards/{gid_in}/"]
    w = award_intel.watch_list(prof, cfg, today=TODAY)
    assert w["items"][0]["award_id"] == "SWEEP1" and w["items"][0]["origin"] == "sweep"
    n = len(usa.calls)
    st2 = award_intel.sweep(usa, prof, cfg, today=TODAY, now=NOW)       # cached: no request
    assert len(usa.calls) == n and st2["cached"] == 1


# ------------------------------------------------------------------ state / local skip

def test_state_and_local_leads_are_not_applicable_with_zero_calls():
    leads.upsert_lead("gpr-1", title="Flooring at county jail", source="gpr", department="Cobb County")
    leads.upsert_lead("man-1", title="Cobb County carpet", source="manual", department="COBB COUNTY, GA",
                      solicitation_number="36C24726Q0999")
    leads.upsert_lead("man-2", title="City bid", source="manual", solicitation_number="CITY-26-001")
    leads.upsert_lead("man-3", title="Federal flooring", source="manual", department="VETERANS AFFAIRS",
                      solicitation_number="36C24726Q0777")
    with engine.begin() as conn:
        for nid in ("gpr-1", "man-1", "man-2", "man-3"):
            conn.execute(insert(feedback).values(notice_id=nid, label="interested", author="julio"))
    usa = Router()
    for nid in ("gpr-1", "man-1", "man-2"):
        row = awards.refresh(nid, usa)
        assert row["status"] == "not applicable" and row["requests"] == 0
        assert award_intel.notice_view(nid)["status"] == "not applicable"
    assert usa.calls == []
    cands = awards.candidates(load_profiles())
    assert "gpr-1" not in cands and "man-1" not in cands and "man-2" not in cands
    assert "man-3" in cands                                    # a hand-entered federal contract number
    assert award_intel.applicability({"source": "gpr"})[0] is False
    assert award_intel.applicability({"source": "bulk_csv"})[0] is True
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(award_lookups)).scalar() == 0
    c = TestClient(api_mod.app)
    r = c.get("/opportunities/gpr-1/awards", headers=BOT).json()
    assert r["intel"]["status"] == "not applicable" and "federal" in r["intel"]["reason"]
    r = c.post("/opportunities/gpr-1/awards", headers=BOT)
    assert r.status_code == 200 and r.json()["intel"]["status"] == "not applicable"
    b = c.get("/opportunities/gpr-1/brief", headers=BOT).json()
    assert b["awards"]["status"] == "not applicable"
    assert "not applicable" in bidrecord.brief_text(b)


# ------------------------------------------------------------------ cache / TTL

def test_cache_hit_within_ttl_and_refresh_after():
    usa = Router()
    d1 = award_intel.detail(usa, GID, CFG, NOW)
    d2 = award_intel.detail(usa, GID, CFG, NOW + timedelta(days=6))
    assert not d1["cached"] and d2["cached"] and len(usa.paths("/awards/")) == 1
    award_intel.detail(usa, GID, CFG, NOW + timedelta(days=8))           # past cache_days (7)
    assert len(usa.paths("/awards/")) == 2
    # scope answers: a second notice with the same NAICS + agency costs no recipient requests
    base = {"agency_filter": {"type": "awarding", "tier": "toptier", "name": VA}}
    award_intel.build(opp(), base, usa, CFG, PARDO, today=TODAY, now=NOW)
    n = len(usa.paths("spending_by_category"))
    intel = award_intel.build(opp(notice_id="a2"), base, usa, CFG, PARDO, today=TODAY, now=NOW)
    assert len(usa.paths("spending_by_category")) == n and intel["top_recipients"]["cached"] is True
    award_intel.build(opp(), base, usa, CFG, PARDO, today=TODAY, now=NOW + timedelta(days=8))
    assert len(usa.paths("spending_by_category")) == 2 * n


def test_lookup_is_cached_per_notice_then_refreshed_after_ttl():
    seed(notice("a1"))
    usa = Router()
    st = awards.run(load_profiles(), usa)
    assert st["looked_up"] == 1 and st["errors"] == 0
    assert awards.get("a1")["result"]["intel"]["status"] == "ok"
    assert awards.candidates(load_profiles()) == []                        # within TTL: nothing to do
    assert awards.candidates(load_profiles(), now=NOW + timedelta(days=8)) == ["a1"]


def test_cache_days_from_profile_is_used():
    cfg = award_intel.config({"award_intel": {"cache_days": 2}})
    usa = Router()
    award_intel.detail(usa, GID, cfg, NOW)
    award_intel.detail(usa, GID, cfg, NOW + timedelta(days=3))
    assert len(usa.paths("/awards/")) == 2


# ------------------------------------------------------------------ rate limiting (real client, fake transport)

class Clock:
    def __init__(self):
        self.t, self.slept = 100.0, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(round(s, 3))
        self.t += s


def real_usa(monkeypatch, handler, **kw):
    monkeypatch.setattr(awards.Usa, "post", ORIG_POST)
    monkeypatch.setattr(awards.Usa, "get", ORIG_GET)
    clock = Clock()
    usa = awards.Usa(client=httpx.Client(transport=httpx.MockTransport(handler)),
                     sleep=clock.sleep, clock=clock, **kw)
    return usa, clock


def test_spacing_between_requests(monkeypatch):
    urls = []

    def h(req):
        urls.append(str(req.url))
        return httpx.Response(200, json={"results": []})
    usa, clock = real_usa(monkeypatch, h, spacing=0.5)
    usa.post("/search/spending_by_award/", {})
    usa.post("/search/spending_by_award/", {})
    clock.t += 2
    usa.get("/awards/X/")
    assert clock.slept == [0.5]                                  # only the back-to-back pair waited
    assert all(u.startswith("https://api.usaspending.gov/api/v2/") for u in urls)   # never SAM.gov


def test_429_then_ok_backs_off_and_honours_retry_after(monkeypatch):
    seq = [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(503),
           httpx.Response(200, json={"ok": 1})]
    usa, clock = real_usa(monkeypatch, lambda req: seq.pop(0), spacing=0)
    assert usa.post("/x/", {}) == {"ok": 1}
    assert clock.slept == [7.0, 4.0] and usa.requests == 3 and usa.retried == 2


def test_5xx_retries_are_bounded(monkeypatch):
    hits = []

    def h(req):
        hits.append(1)
        return httpx.Response(502)
    usa, clock = real_usa(monkeypatch, h, spacing=0, retries=3)
    with pytest.raises(httpx.HTTPStatusError):
        usa.get("/awards/X/")
    assert len(hits) == 4 and clock.slept == [2.0, 4.0, 8.0]


def test_network_errors_are_retried_then_raised(monkeypatch):
    def h(req):
        raise httpx.ConnectError("boom", request=req)
    usa, clock = real_usa(monkeypatch, h, spacing=0, retries=2)
    with pytest.raises(httpx.ConnectError):
        usa.post("/x/", {})
    assert usa.requests == 3 and clock.slept == [2.0, 4.0]


def test_per_cycle_cap(monkeypatch):
    usa, _ = real_usa(monkeypatch, lambda req: httpx.Response(200, json={}), spacing=0, max_requests=2)
    usa.post("/x/", {})
    usa.post("/x/", {})
    with pytest.raises(awards.BudgetExhausted):
        usa.post("/x/", {})
    assert usa.requests == 2


def test_run_stops_at_the_cap_and_marks_partial():
    seed(notice("a1"), notice("a2", solicitation_number="36C24726Q0124"))
    usa = Router()
    usa.max_requests = awards.EST_REQUESTS_PER_NOTICE           # room for one notice only
    st = awards.run(load_profiles(), usa)
    assert st["looked_up"] == 1 and "cap" in st["stopped"] and st["requests"] <= usa.max_requests
    usa2 = Router()
    usa2.max_requests = 10                                       # cap hit inside the intel part
    seed(notice("b1", solicitation_number="36C24726Q0125"))
    with engine.begin() as conn:            # cold caches, so the intel part needs requests
        for t in (award_lookups, award_details, usaspending_cache):
            conn.execute(t.delete())
    row = awards.refresh("b1", usa2)
    assert row["error"] is None and row["result"]["intel"]["status"] == "partial"
    assert award_intel.needs_retry(row["result"])


def test_cycle_config_reaches_the_client():
    usa = awards.client_for(award_intel.config({"award_intel": {"max_requests_per_cycle": 50,
                                                                "request_spacing_seconds": 1.5,
                                                                "max_retries": 1}}))
    assert (usa.max_requests, usa.spacing, usa.retries) == (50, 1.5, 1)


# ------------------------------------------------------------------ failure isolation

def test_intel_failures_do_not_break_the_lookup():
    seed(notice("a1"))
    usa = Router(**{"/awards/": RuntimeError("detail 500"), "other_than_small_business": RuntimeError("422")})
    row = awards.refresh("a1", usa)
    assert row["error"] is None and row["result"]["office"]["code"] == "36C247"      # history still stored
    intel = row["result"]["intel"]
    c = intel["incumbent"]["candidates"][0]
    assert c["confidence"] == "HIGH" and "detail 500" in c["detail_error"] and c["detail"] is None
    assert intel["top_recipients"]["status"] == "error" and intel["status"] == "error"


def test_intel_crash_is_recorded_not_raised(monkeypatch):
    seed(notice("a1"))

    def boom(*a, **k):
        raise ValueError("bug")
    monkeypatch.setattr(award_intel, "build", boom)
    row = awards.refresh("a1", Router())
    assert row["error"] is None and row["result"]["intel"]["status"] == "error"


def test_cycle_survives_award_intel_failure(monkeypatch):
    monkeypatch.setattr(ingest, "ingest_bulk", lambda: {"skipped": "x"})
    monkeypatch.setattr(ingest, "ingest_api", lambda: {})
    monkeypatch.setattr(notify, "run", lambda p, digest, dry_run: {"ok": True})
    seed(notice("a1"))

    def boom(*a, **k):
        raise RuntimeError("usaspending exploded")
    monkeypatch.setattr(award_intel, "sweep", boom)
    monkeypatch.setattr(award_intel, "build", boom)
    out = cycle.run_cycle(trigger="test")                       # real awards.run with the blocked client
    assert out["notify"] == {"ok": True} and out["score"]
    assert isinstance(out["awards"], dict) and "error" in str(out["awards"].get("recompete_sweep"))
    monkeypatch.setattr(awards, "run", boom)
    out = cycle.run_cycle(trigger="test")
    assert out["awards"].startswith("error: RuntimeError") and out["notify"] == {"ok": True}


# ------------------------------------------------------------------ API + brief

def test_api_endpoints(monkeypatch):
    seed(notice("a1"))
    usa = Router()
    usa.details[GID] = detail(GID, potential_end=(TODAY + timedelta(days=300)).isoformat())
    monkeypatch.setattr(awards, "client_for", lambda cfg: usa)
    c = TestClient(api_mod.app)
    assert c.get("/opportunities/a1/awards", headers=BOT).json()["intel"]["status"] == "not looked up"
    r = c.post("/opportunities/a1/awards", headers=BOT)
    assert r.status_code == 200, r.text
    intel = r.json()["intel"]
    cand = intel["incumbent"]["candidates"][0]
    assert cand["confidence"] == "HIGH" and cand["reason"] and cand["recipient_uei"] == "PEACHUEI0001"
    det = cand["detail"]
    for k in ("recipient_name", "recipient_uei", "obligated", "potential_total_value", "start_date", "end_date",
              "potential_end_date", "extent_competed", "set_aside", "number_of_offers", "url"):
        assert k in det
    assert c.get("/opportunities/a1", headers=BOT).json()["award_intel"]["incumbent"]["status"] == "found"
    assert c.get("/opportunities/a1/awards", headers=BOT).json()["item"]["result"]["intel"]["recompete_watch"]
    w = c.get("/recompete-watch", headers=BOT).json()
    assert w["total"] == 1 and w["items"][0]["recipient_name"] == "PEACH FLOORS LLC"
    assert w["window"]["min_months"] == 6 and w["window"]["max_months"] == 18
    assert c.get("/recompete-watch", headers=BOT, params={"naics": "541512"}).json()["total"] == 0
    assert c.get("/recompete-watch", headers=BOT, params={"naics": "54x"}).status_code == 422
    assert c.get("/recompete-watch").status_code == 401


def test_api_refresh_over_cap_is_503(monkeypatch):
    seed(notice("a1"))
    usa = Router()
    usa.max_requests = 0
    monkeypatch.setattr(awards, "client_for", lambda cfg: usa)
    assert TestClient(api_mod.app).post("/opportunities/a1/awards", headers=BOT).status_code == 503


def test_brief_includes_incumbent_with_confidence_and_reason():
    seed(notice("a1"))
    awards.refresh("a1", Router())
    b = bidrecord.build_brief("a1", use_cache=False)
    inc = b["awards"]["intel"]["incumbent"]
    assert inc[0]["name"] == "PEACH FLOORS LLC" and inc[0]["confidence"] == "HIGH" and inc[0]["reason"]
    assert inc[0]["uei"] == "PEACHUEI0001" and inc[0]["potential_total_value"] == 240000.0
    assert "[HIGH:" in b["awards"]["likely_incumbent"]
    text = bidrecord.brief_text(b)
    assert "incumbent? PEACH FLOORS LLC [HIGH]" in text and "same buying office 36C247" in text
    assert "top recipients" in text and "SDVOSB yes" in text


def test_brief_for_old_lookups_says_confidence_not_rated():
    seed(notice("a1"))
    with engine.begin() as conn:
        conn.execute(insert(award_lookups).values(
            notice_id="a1", notice_version=1, fetched_at=NOW,
            result={"schema": 2, "similar": {"count": 3}, "likely_current": {"recipient": "OLD LLC", "amount": 5}}))
    b = bidrecord.build_brief("a1", use_cache=False)
    assert "confidence not rated" in b["awards"]["likely_incumbent"]


# ------------------------------------------------------------------ invariant: leads untouched

def _leads_snapshot():
    with engine.connect() as conn:
        return (sorted(tuple(r) for r in conn.execute(select(
                    opportunities.c.notice_id, opportunities.c.version, opportunities.c.active,
                    opportunities.c.response_deadline, opportunities.c.updated_at, opportunities.c.amendment_status))),
                sorted(tuple(r) for r in conn.execute(select(
                    scores.c.notice_id, scores.c.score, scores.c.bucket, scores.c.rejected_by, scores.c.pursuit))),
                sorted(tuple(r) for r in conn.execute(select(feedback.c.notice_id, feedback.c.label, feedback.c.id))))


def test_award_intel_never_changes_leads(monkeypatch):
    seed(notice("a1"), notice("a2", solicitation_number="36C24726Q0124"))
    leads.upsert_lead("gpr-1", title="County flooring", source="gpr", department="Cobb County")
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="a2", label="bid", author="julio"))
        conn.execute(insert(feedback).values(notice_id="gpr-1", label="interested", author="julio"))
    before = _leads_snapshot()
    usa = Router()
    usa.sweep_rows = [{"Award ID": "S", "End Date": (TODAY + timedelta(days=60)).isoformat(),
                       "generated_internal_id": GID}]
    awards.run(load_profiles(), usa)
    monkeypatch.setattr(awards, "client_for", lambda cfg: Router())
    c = TestClient(api_mod.app)
    for nid in ("a1", "gpr-1"):
        assert c.post(f"/opportunities/{nid}/awards", headers=BOT).status_code == 200
        c.get(f"/opportunities/{nid}/awards", headers=BOT)
        c.get(f"/opportunities/{nid}/brief", headers=BOT)
    c.get("/recompete-watch", headers=BOT)
    assert _leads_snapshot() == before
    with engine.connect() as conn:          # and no SAM.gov call / quota was used
        assert conn.execute(select(func.count()).select_from(api_call_counts)).scalar() == 0
        assert conn.execute(select(func.count()).select_from(usaspending_cache)).scalar() > 0


# ------------------------------------------------------------------ profile check

def test_profile_check_validates_award_intel():
    from scanner.profile_check import _check_award_intel
    assert _check_award_intel(load_profiles()["pardo-digital"]["award_intel"]) == []
    errs = _check_award_intel({"cache_dayz": 7, "cache_days": 0, "request_spacing_seconds": -1,
                               "recompete_watch": {"min_months": 18, "max_months": 6, "naics": [541512]},
                               "subawards": {"search_limit": 500, "x": 1}})
    text = "\n".join(errs)
    for frag in ("unknown key 'cache_dayz'", "cache_days must be a whole number", "request_spacing_seconds",
                 "min_months (18) must be below max_months (6)", "quoted 6-digit NAICS",
                 "subawards.search_limit", "subawards: unknown key 'x'"):
        assert frag in text, frag
    assert _check_award_intel("yes") and _check_award_intel({"recompete_watch": {"max_months": "18"}})


# ------------------------------------------------------------------ review follow-ups

def test_small_flag_is_unknown_when_the_other_size_list_is_cut_short():
    """PEACH is on the small list. If the other-than-small list is a full page,
    PEACH might be on it too, so 'small' must be unknown, not True."""
    filler = [usa_fakes.recip(f"OTS {i}", f"ots-{i}-C", f"OTSUEI{i}") for i in range(award_intel.FLAG_LIST_LIMIT)]

    class FullOts(Router):
        def post(self, path, body):
            out = super().post(path, body)
            if (body.get("filters") or {}).get("recipient_type_names") == ["other_than_small_business"]:
                out = {"results": filler, "page_metadata": {"hasNext": False}}
            return out

    out = award_intel.top_recipients(FullOts(), {"naics_codes": ["238330"]}, 10)
    peach = {i["name"]: i for i in out["items"]}["PEACH FLOORS LLC"]
    assert peach["small"] is None and peach["flag_basis"]["small"].startswith("unknown")


def test_a_failed_incumbent_detail_marks_the_lookup_partial_so_it_is_retried():
    seed(notice("a1"))
    row = awards.refresh("a1", Router(**{"/awards/": RuntimeError("detail 500")}))
    intel = row["result"]["intel"]
    assert intel["top_recipients"]["status"] == "found"
    assert "detail 500" in intel["incumbent"]["candidates"][0]["detail_error"]
    assert intel["status"] == "partial" and award_intel.needs_retry(row["result"])


def test_zero_detail_budget_means_no_detail_requests():
    usa = Router()
    gid = "CONT_AWD_ZERO_3600"
    usa.sweep_rows = [{"Award ID": "ZERO", "End Date": (TODAY + timedelta(days=100)).isoformat(),
                       "generated_internal_id": gid}]
    usa.details[gid] = detail(gid, potential_end=(TODAY + timedelta(days=250)).isoformat(), naics="541512")
    prof = {"award_intel": {"recompete_watch": {"naics": ["541512"], "max_details_per_cycle": 0}}}
    st = award_intel.sweep(usa, prof, award_intel.config(prof), today=TODAY, now=NOW)
    assert st["candidates"] == 1 and st["details"] == 0 and not usa.paths("/awards/")


def test_award_intel_and_recompete_watch_are_marked_as_outside_text(monkeypatch):
    seed(notice("a1"))
    usa = Router()
    usa.details[GID] = detail(GID, potential_end=(TODAY + timedelta(days=300)).isoformat())
    monkeypatch.setattr(awards, "client_for", lambda cfg: usa)
    c = TestClient(api_mod.app)
    c.post("/opportunities/a1/awards", headers=BOT)
    assert "award_intel" in c.get("/opportunities/a1", headers=BOT).json()["untrusted_fields"]
    w = c.get("/recompete-watch", headers=BOT).json()
    assert "items" in w["untrusted_fields"] and w["untrusted_notice"]
