"""Contract value scoping ladder (Gap 5): each rung, the wide-spread rule,
rounding, resells, storage, webhook + API, profile validation, and the new
award pools in awards.py. Nothing reaches the network (USAspending is faked)."""
import copy
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import awards, notify, profile_check, value
from scanner.config import load_profiles
from scanner.db import award_lookups, engine, metadata, opportunities, scores, utcnow, value_estimates
from test_awards import NOW, TODAY, FakeUsa, notice, raw, seed

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
CFG = value.config({})                    # the built-in defaults


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield
    awards.Usa._toptier = None


def aw(amounts, rung="office_psc", **extra):
    """An award-lookup result whose `rung` pool holds awards with these amounts."""
    rows = [{"award_id": f"36C24723C{i:04d}", "amount": a, "recipient": f"FIRM {i}"} for i, a in enumerate(amounts)]
    pool = {"count": len(rows), "amounts": awards.amount_stats(rows), "awards": rows}
    if rung == "office_psc":
        pool.update(code="36C247", psc="Z2DA")
    elif rung == "agency_psc":
        pool.update(psc="Z2DA", agency="Veterans Health Administration", tier="subtier")
    out = {"schema": 2, "years": 5, rung: pool}
    out.update(extra)
    return out


# ------------------------------------------------------------------ rounding

@pytest.mark.parametrize("v,rounded,shown", [
    (1_234_567, 1_200_000, "$1.2M"), (1_000_000, 1_000_000, "$1M"), (4_500_000, 4_500_000, "$4.5M"),
    (1_250_000, 1_300_000, "$1.3M"),                 # half up, to $100K
    (999_950, 1_000_000, "$1M"),                     # >= $100K: to $10K, which carries into $1M
    (156_789, 160_000, "$160K"), (100_000, 100_000, "$100K"),
    (12_345, 12_000, "$12K"), (10_000, 10_000, "$10K"), (99_500, 100_000, "$100K"),
    (1_234, 1_200, "$1,200"), (152, 200, "$200"), (9_960, 10_000, "$10K"),
])
def test_rounding(v, rounded, shown):
    assert value.round_value(v) == rounded
    assert value.fmt(v) == shown


def test_range_display():
    assert value.fmt_range(25_000, 100_000) == "$25K–$100K"
    assert value.fmt_range(180_000, 180_000) == "$180K"
    assert value.fmt_range(None, None) == "unknown"


# ------------------------------------------------------------------ each rung

def test_rung1_stated_magnitude_is_high_and_beats_history():
    mag = {"low": 25_000, "high": 100_000, "snippet": "estimated magnitude $25,000 to $100,000"}
    e = value.ladder(mag, aw([40_000] * 10), "bid", False, CFG)
    assert (e["rung"], e["est_value_confidence"]) == ("stated", "HIGH")
    assert (e["est_value_low"], e["est_value_high"]) == (25_000, 100_000)
    assert "stated magnitude" in e["est_value_basis"] and e["needed"] is None


def test_rung2_cited_predecessor_min_max_medium():
    pre = {"cited": ["36C24721C0042"], "awards": [
        {"award_id": "36C24721C0042", "amount": 182_345.0}, {"award_id": "36C24721C0042-B", "amount": 240_000.0}]}
    e = value.ladder(None, aw([40_000] * 10, predecessors=pre), "bid", False, CFG)
    assert (e["rung"], e["est_value_confidence"]) == ("predecessor", "MEDIUM")
    assert (e["est_value_low"], e["est_value_high"]) == (180_000, 240_000)          # min..max, rounded
    assert "36C24721C0042" in e["est_value_basis"]


def test_rung2_likely_current_contract_counts_as_predecessor():
    cur = {"award_id": "36C24723C0011", "amount": 180_000.0, "why": "ends 2027-01 and shares flooring"}
    e = value.ladder(None, aw([1, 2], likely_current=cur), "bid", False, CFG)
    assert e["rung"] == "predecessor" and e["est_value_low"] == e["est_value_high"] == 180_000
    off = value.ladder(None, aw([1, 2], likely_current=cur), "bid", False,
                       {**CFG, "predecessor_from_likely_current": False})
    assert off["rung"] == "unknown"


@pytest.mark.parametrize("n,conf", [(3, "LOW"), (7, "LOW"), (8, "MEDIUM"), (12, "MEDIUM")])
def test_rung3_same_office_psc_p25_p75(n, conf):
    amounts = [40_000 + 5_000 * i for i in range(n)]
    st = awards.amount_stats([{"amount": a} for a in amounts])
    e = value.ladder(None, aw(amounts), "bid", False, CFG)
    assert (e["rung"], e["est_value_confidence"]) == ("office_psc", conf)
    assert e["est_value_low"] == value.round_value(st["p25"]) and e["est_value_high"] == value.round_value(st["p75"])
    assert "same office 36C247 + PSC Z2DA" in e["est_value_basis"]


def test_rung3_needs_three_office_awards_then_falls_to_rung4():
    a = aw([50_000, 60_000])                                         # only 2 at this office
    a["agency_psc"] = aw([30_000, 40_000, 50_000, 60_000, 70_000], "agency_psc")["agency_psc"]
    e = value.ladder(None, a, "bid", False, CFG)
    assert (e["rung"], e["est_value_confidence"]) == ("agency_psc", "LOW")
    assert e["est_value_basis"].startswith("agency-wide proxy, not this office")
    assert (e["est_value_low"], e["est_value_high"]) == (35_000, 65_000)


def test_rung4_needs_five_agency_awards():
    e = value.ladder(None, aw([30_000, 40_000, 50_000, 60_000], "agency_psc"), "bid", False, CFG)
    assert e["rung"] == "unknown"


@pytest.mark.parametrize("pursuit,needed", [
    ("capture", "IGCE/magnitude from CO or attachments"), ("bid", "quantities/line items or vendor quote")])
def test_rung5_unknown_says_what_is_needed(pursuit, needed):
    e = value.ladder(None, None, pursuit, False, CFG)
    assert e["rung"] == "unknown" and e["est_value_confidence"] == "UNKNOWN"
    assert e["est_value_low"] is None and e["est_value_high"] is None
    assert e["est_value_basis"] == "unknown" and e["needed"] == needed
    assert value.describe(e) == f"Value unknown: need {needed}"


# ------------------------------------------------------------------ never invent a range

def test_wildly_spread_history_is_history_not_an_estimate():
    a = aw([152, 900, 15_000, 300_000, 4_500_000])                 # $152 .. $4.5M at this office
    a["agency_psc"] = aw([50_000] * 9, "agency_psc")["agency_psc"]  # a tight proxy must NOT be used instead
    e = value.ladder(None, a, "bid", False, CFG)
    assert e["rung"] == "unknown" and e["est_value_low"] is None and e["est_value_high"] is None
    h = e["history"]
    assert h["label"] == "history, not an estimate" and h["rung"] == "office_psc" and h["n"] == 5
    assert "too wide" in h["why"]
    assert e["needed"] == "quantities/line items or vendor quote"
    assert "history, not an estimate" in value.describe(e)


def test_wild_predecessor_min_max_is_also_history():
    pre = {"cited": ["X"], "awards": [{"award_id": "A", "amount": 152.0}, {"award_id": "B", "amount": 4_500_000.0}]}
    e = value.ladder(None, {"predecessors": pre}, "capture", False, CFG)
    assert e["rung"] == "unknown" and e["history"]["range"] == "$200–$4.5M"
    assert e["needed"] == "IGCE/magnitude from CO or attachments"


def test_spread_threshold_comes_from_config():
    a = aw([10_000, 20_000, 30_000, 250_000])                        # p25..p75 spread ~ 15x
    assert value.ladder(None, a, "bid", False, CFG)["rung"] == "office_psc"
    assert value.ladder(None, a, "bid", False, {**CFG, "max_spread_ratio": 5})["rung"] == "unknown"


# ------------------------------------------------------------------ resells

def test_resell_never_guesses_from_history():
    e = value.ladder(None, aw([40_000] * 10), "bid", True, CFG)
    assert e["rung"] == "unknown" and e["est_value_low"] is None
    assert e["note"] == "Cash to front: unknown until distributor pricing"
    assert e["needed"] == "distributor quote for the line items"
    assert e["history"]["label"] == "history, not an estimate"


def test_resell_with_stated_magnitude_keeps_the_cash_note():
    e = value.ladder({"low": 60_000, "high": 60_000}, None, "bid", True, CFG)
    assert e["rung"] == "stated" and e["note"].startswith("Cash to front")


# ------------------------------------------------------------------ storage, cycle inputs, webhook, API

def store_lookup(nid, result):
    with engine.begin() as conn:
        conn.execute(insert(award_lookups).values(notice_id=nid, notice_version=1, result=result,
                                                  requests=0, fetched_at=utcnow()))


def test_run_stores_and_skips_unchanged_and_reacts_to_new_history():
    seed(notice("a1"))
    profiles = load_profiles()
    st = value.run(profiles)
    assert st["candidates"] == 1 and st["updated"] == 1 and st["UNKNOWN"] == 1
    v = value.get("a1")
    assert v["rung"] == "unknown" and v["needed"] == "quantities/line items or vendor quote"
    assert v["display"] == "unknown" and "input_hash" not in v
    assert value.run(profiles)["unchanged"] == 1
    store_lookup("a1", aw([40_000 + 5_000 * i for i in range(9)]))
    assert value.run(profiles)["updated"] == 1
    v = value.get("a1")
    assert (v["rung"], v["est_value_confidence"]) == ("office_psc", "MEDIUM") and v["display"] == "$48K–$73K"


def test_stated_magnitude_read_from_description_when_gate_not_run():
    seed(notice("a1", description="The estimated magnitude of this project is between $25,000 and $100,000."))
    v = value.refresh("a1", load_profiles())
    assert v["rung"] == "stated" and v["est_value_confidence"] == "HIGH" and v["display"] == "$25K–$100K"
    assert "magnitude" in v["evidence"]["snippet"]


def test_resell_lane_from_scores_gets_the_cash_note():
    seed(notice("a1"))
    with engine.begin() as conn:
        conn.execute(scores.update().where(scores.c.notice_id == "a1").values(lane="C", track="resell_supply"))
    store_lookup("a1", aw([40_000] * 10))
    v = value.refresh("a1", load_profiles())
    assert v["rung"] == "unknown" and v["note"] == "Cash to front: unknown until distributor pricing"


def test_webhook_payload_and_api_carry_the_value():
    seed(notice("a1"))
    store_lookup("a1", aw([30_000, 40_000, 50_000]))
    with engine.connect() as conn:
        row = dict(conn.execute(select(scores, opportunities)
                                .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)).first()._mapping)
    body = notify.payload(row, "pardo-digital")                  # computed + stored on first use
    assert body["value"]["rung"] == "office_psc" and body["value"]["est_value_confidence"] == "LOW"
    assert body["value"]["est_value_low"] == 30_000 and body["value"]["est_value_high"] == 50_000
    assert body["notice_id"] == "a1" and "alert_label" in body      # existing fields untouched
    c = TestClient(api_mod.app)
    d = c.get("/opportunities/a1", headers=BOT).json()
    assert d["value"]["display"] == "$30K–$50K" and d["value"]["summary"].startswith("Est. value $30K–$50K (LOW")
    r = c.get("/opportunities/a1/value", headers=BOT)
    assert r.status_code == 200 and r.json()["item"]["est_value_basis"].startswith("same office")
    assert c.get("/opportunities/nope/value", headers=BOT).status_code == 404


def test_awards_refresh_endpoint_recomputes_the_value(monkeypatch):
    seed(notice("a1"))
    value.run(load_profiles())
    assert value.get("a1")["rung"] == "unknown"
    monkeypatch.setattr(awards, "Usa", FakeUsa)
    r = TestClient(api_mod.app).post("/opportunities/a1/awards", headers=BOT)
    assert r.status_code == 200, r.text
    assert value.get("a1")["rung"] == "predecessor"           # FakeUsa's PEACH FLOORS is "possibly current"


def test_disabled_in_profile():
    p = copy.deepcopy(load_profiles())
    for prof in p.values():
        prof["value_ladder"] = {"enabled": False}
    assert value.run(p).get("disabled") is True


# ------------------------------------------------------------------ awards.py pools

def test_cited_contracts():
    t = ("This is a follow-on to the incumbent contract 36C247-21-C-0042 awarded in 2021. "
         "Solicitation 36C24726Q0123. Building W912QR is not a contract.")
    assert awards.cited_contracts(t, "36C24726Q0123") == ["36C24721C0042"]
    assert awards.cited_contracts("The current contract 36C24721C0042 was great.", None) == ["36C24721C0042"]
    assert awards.cited_contracts("The current contract 36C24721C0042 was great.", "36C24721C0042") == []
    assert awards.cited_contracts("Part no 36C24721C0042 shipped.", None) == []     # no context word


class PoolUsa(FakeUsa):
    def post(self, path, body):
        f = body.get("filters", {})
        if path == "/search/spending_by_award/" and f.get("keywords") == ["36C24721C0042"]:
            self.requests += 1
            self.bodies.append((path, body))
            return {"results": [raw("36C24721C0042", "OLD FLOORS", 210000.0, "2021-02-01", "2022-02-01", "floors"),
                                raw("36C24721C00429", "NOT IT", 1.0, "2021-02-01", "2022-02-01", "x")]}
        return super().post(path, body)


def test_lookup_collects_value_pools():
    usa = PoolUsa()
    opp = notice(description="Recompete of current contract 36C24721C0042. Replace carpet.")
    out = awards.lookup(opp, {"resolved_state": "GA", "location_basis": "pop"}, usa, TODAY)
    assert out["schema"] == awards.SCHEMA and out["psc"] == "Z2DA"
    op = out["office_psc"]
    assert op["code"] == "36C247" and op["psc"] == "Z2DA" and op["count"] == 2     # 47QSWA is another office
    ag = out["agency_psc"]
    assert ag["agency"] == "Department of Veterans Affairs" and ag["count"] == 8
    assert out["predecessors"] == {"cited": ["36C24721C0042"], "awards": [
        {**awards._award(raw("36C24721C0042", "OLD FLOORS", 210000.0, "2021-02-01", "2022-02-01", "floors"))}]}
    psc_bodies = [b["filters"] for p, b in usa.bodies if "psc_codes" in b.get("filters", {})]
    assert len(psc_bodies) == 2 and all(f["psc_codes"] == ["Z2DA"] and "naics_codes" not in f for f in psc_bodies)
    e = value.ladder(None, out, "bid", False, CFG)
    assert e["rung"] == "predecessor" and e["est_value_low"] == 210_000


def test_old_lookups_without_pools_are_refreshed():
    seed(notice("a1"))
    store_lookup("a1", {"naics": "238330", "office": None})        # schema 1, fresh
    assert awards.candidates(load_profiles()) == ["a1"]
    with engine.begin() as conn:
        conn.execute(award_lookups.delete())
    store_lookup("a1", {"schema": awards.SCHEMA})
    assert awards.candidates(load_profiles()) == []


# ------------------------------------------------------------------ check-profile

def _errors(block):
    p = copy.deepcopy(load_profiles()["pardo-digital"])
    p["value_ladder"] = block
    return profile_check.check(p)[0]


def test_profile_value_ladder_is_valid_and_validated():
    assert _errors(load_profiles()["pardo-digital"]["value_ladder"]) == []
    assert any("max_spread_ratio" in e for e in _errors({"max_spread_ratio": 1}))
    assert any("office_min_awards must be <=" in e for e in _errors({"office_min_awards": 9, "office_medium_awards": 8}))
    assert any("resell_lanes: unknown" in e for e in _errors({"resell_lanes": ["Z"]}))
    assert any("unknown key 'spread'" in e for e in _errors({"spread": 3}))
    assert any("needed.bid" in e for e in _errors({"needed": {"bid": ""}}))
    assert any("'value_ladder' must be a mapping" in e for e in _errors([1]))


def test_history_shows_the_full_span_too():
    e = value.ladder(None, aw([152, 900, 15_000, 300_000, 4_500_000]), "bid", False, CFG)
    assert e["history"]["span"] == "$200–$4.5M"          # $152 rounds to $200 for display
    assert e["history"]["low"] < e["history"]["high"]
