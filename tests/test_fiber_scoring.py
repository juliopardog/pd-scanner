"""Dec 24: fiber and cabling supply scores, the GPR scan keeps it, and the
registry fills in the due date of a lead someone added by hand.

The Augusta fiber bid (GPR PE-72155-NONST-2027-000000226, NAICS 423610) scored
relevance 0: no track knew 423610, fiber optic, patch panels, hand holes or
Quazite. BidSculper added it by hand with no due date, and the registry scan
skipped it because fiber was not in its lane words. Addendum #001 moved the
due date to Tue Jan 5, 2027 at 11:00 AM Eastern.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import insert, select

from scanner import gpr_scraper
from scanner.config import load_profiles
from scanner.db import as_utc, engine, metadata, opportunities
from scanner.scoring import score_notice

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
ESOURCE = "PE-72155-NONST-2027-000000226"
DUE = datetime(2027, 1, 5, 16, 0, tzinfo=timezone.utc)      # 11:00 AM Eastern


@pytest.fixture(scope="module")
def profile():
    return load_profiles()["pardo-digital"]


def augusta(**kw):
    row = {
        "notice_id": "gpr-PE72155NONST2027000000226", "source": "gpr",
        "title": "26-178 Fiber Optic Materials",
        "description": ("City of Augusta Utilities. Drop-ship goods ITB for 12 fiber optic material lines: "
                        "Teldor and Corning fiber, 45 Quazite/Hubbell hand holes, patch cables, AFL patch panels."),
        "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": None, "naics": "423610", "psc": None,
        "pop_state": "GA", "office_state": None, "active": "Yes",
        "response_deadline": DUE,
    }
    row.update(kw)
    return row


# ----------------------------------------------------------------- scoring ---

def test_augusta_scores_on_its_own_without_a_label(profile):
    r = score_notice(augusta(), profile, NOW)
    assert r["rejected_by"] is None, r["reasons"]
    assert r["track"] == "resell_supply"
    assert r["bucket"] in ("maybe", "interested"), (r["score"], r["reasons"])


def test_fiber_words_score_without_the_naics(profile):
    r = score_notice(augusta(naics=None), profile, NOW)
    assert r["rejected_by"] is None and r["track"] == "resell_supply", r["reasons"]


def test_423610_alone_is_not_enough(profile):
    # The code also covers breakers and light fixtures: a fiber or cabling word has to agree.
    r = score_notice(augusta(title="26-180 Circuit Breakers",
                             description="Drop-ship goods ITB for 40 circuit breakers and panelboards."),
                     profile, NOW)
    assert r["rejected_by"] == "not_relevant"


# ---------------------------------------------------------------- GPR lanes ---

def _event(title, *, description="", nigp=None, closing=DUE, esource=ESOURCE):
    return {
        "esource_number": esource, "source_id": "gpr20", "title": title,
        "agency_name": "Augusta, GA", "government_type": "city", "category_type": "Goods",
        "status": "Open", "posting_at": NOW - timedelta(days=10), "closing_at": closing,
        "url": None, "description": description, "nigp": nigp or [],
        "buyer": {"name": "Pat Buyer", "email": "buyer@agency.example.gov", "phone": "706-555-0100"},
    }


def test_the_scan_keeps_fiber_and_cabling(profile):
    assert gpr_scraper.lanes_for(_event("26-178 Fiber Optic Materials"), profile) == ["it_hardware"]
    assert gpr_scraper.lanes_for(_event("Structured cabling supplies"), profile) == ["it_hardware"]
    assert gpr_scraper.lanes_for(_event("AFL patch panels"), profile) == ["it_hardware"]
    fiber_code = _event("26-178 Materials", nigp=[{"code": "28029", "description": "Communication Cable"}])
    assert gpr_scraper.lanes_for(fiber_code, profile) == ["it_hardware"]
    assert gpr_scraper.lanes_for(_event("26-178 Materials", nigp=[{"code": "83829"}]), profile) == ["it_hardware"]


def test_the_scan_still_drops_power_wire(profile):
    power = _event("Building wire, copper THHN", nigp=[{"code": "28077", "description": "Wire, Building"}])
    assert gpr_scraper.lanes_for(power, profile) == []


# ----------------------------------------------- hand-added leads get dates ---

@pytest.fixture
def fresh():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


def _hand_added(**kw):
    row = dict(notice_id="manual-augusta", sam_notice_id="manual-augusta", source="gpr",
               title="26-178 Fiber Optic Materials", description="BidSculper's notes on the Augusta fiber bid.",
               solicitation_number=ESOURCE, active="Yes", version=1, alert_version=1,
               manual_ingest=True, ingest_origin="gpr", ingested_by="bidsculper",
               first_seen_at=NOW - timedelta(days=3), updated_at=NOW - timedelta(days=3))
    row.update(kw)
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(**row))


def _rows():
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(select(opportunities))]


def test_registry_fills_a_hand_added_due_date_and_keeps_the_text(fresh):
    _hand_added()
    stats = gpr_scraper.apply([_event("26-178 Fiber Optic Materials", description="Registry text")], now=NOW)
    assert stats["hand_added"] == 1 and stats["hand_added_dates"] == 1
    assert stats["created"] == 0
    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert as_utc(row["response_deadline"]) == DUE
    assert row["description"] == "BidSculper's notes on the Augusta fiber bid."
    assert row["version"] == 1                               # a first date is not an amendment


def test_registry_fills_dates_even_out_of_the_scanner_lanes(fresh):
    _hand_added(title="26-178 Widget Materials", solicitation_number="pe 72155 nonst 2027 000000226")
    stats = gpr_scraper.apply([_event("26-178 Widget Materials")], now=NOW)
    assert stats["hand_added_dates"] == 1
    assert as_utc(_rows()[0]["response_deadline"]) == DUE


def test_a_moved_due_date_is_an_addendum(fresh):
    _hand_added(response_deadline=DUE - timedelta(days=7))
    gpr_scraper.apply([_event("26-178 Fiber Optic Materials")], now=NOW)
    row = _rows()[0]
    assert as_utc(row["response_deadline"]) == DUE
    assert row["version"] == 2 and as_utc(row["amended_at"]) == NOW
    again = gpr_scraper.apply([_event("26-178 Fiber Optic Materials")], now=NOW + timedelta(hours=1))
    assert again["hand_added_dates"] == 0 and _rows()[0]["version"] == 2


def test_dry_run_does_not_touch_a_hand_added_lead(fresh):
    _hand_added()
    stats = gpr_scraper.apply([_event("26-178 Fiber Optic Materials")], now=NOW, dry_run=True)
    assert stats["hand_added"] == 1 and _rows()[0]["response_deadline"] is None
