"""Dec 22 sourcing (PR 2): verdict, distributor brand lists in scoring,
staged supplier quote requests, hardware readiness steps and the same-day
quote lane. Nothing leaves the machine; approving sends nothing."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import actions, distributors, ingest, readiness, scoring, sourcing, summaries
from scanner.config import load_profiles
from scanner.db import action_items, distributor_lines, engine, metadata, notice_summaries, scores
from test_summaries import GOOD, notice

OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


def _lc(on=(), gaps=()):
    return {"vendors": [{"display": b, "name": b, "tier": "direct"} for b in on],
            "gaps": [{"name": g, "key": g.lower()} for g in gaps]}


# ---------------------------------------------------------------- verdict ---

def test_verdicts():
    assert sourcing.verdict(_lc(["Dell"]))["status"] == "all_sourceable"
    v = sourcing.verdict(_lc(["Dell"], ["Zebra Technologies"]))
    assert v["status"] == "needs_second_distributor" and v["missing"] == ["Zebra Technologies"]
    v = sourcing.verdict(_lc([], ["Zebra Technologies"]), carried={"Zebra": "BlueStar"})
    assert v["status"] == "all_sourceable" and v["covered"] == {"Zebra Technologies": "BlueStar"}
    assert "Zebra Technologies via BlueStar" in v["note"]
    assert sourcing.verdict(_lc())["status"] == "unknown"
    v = sourcing.verdict(_lc(["Cisco"]), blockers={"locked_channel": True, "locked_channel_quote": "Cisco Gold only"},
                         partners=["HP", "Synology"])
    assert v["status"] == "locked_channel" and "Cisco Gold only" in v["note"]
    assert sourcing.verdict(_lc(["HP"]), blockers={"locked_channel": True}, partners=["HP"])["status"] \
        == "all_sourceable"
    pdf = {"direct_brands": [], "shared_brands": [], "non_linecard_brands": ["Bogen"]}
    assert sourcing.verdict(_lc(["Dell"]), pdf_brands=pdf)["missing"] == ["Bogen"]


def test_covered_by_matches_whole_words():
    assert sourcing.covered_by("Bogen Communications", {"Bogen": "Graybar"}) == "Graybar"
    assert sourcing.covered_by("APC", {"APC by Schneider": "Ingram Micro"}) == "Ingram Micro"
    assert sourcing.covered_by("Polycom", {"Poly": "X"}) is None


# ------------------------------------------------------ distributor brands ---

def _line(name, status="active", brands=None):
    slug = name.lower().replace(" ", "-")
    with engine.begin() as c:
        got = c.execute(select(distributor_lines.c.id).where(distributor_lines.c.slug == slug)).scalar()
        if got:       # the seeded accounts (BlueStar ...) exist already
            c.execute(update(distributor_lines).where(distributor_lines.c.id == got)
                      .values(status=status, brands=brands))
            return got
        return c.execute(insert(distributor_lines).values(
            slug=slug, name=name, credit_limit=0, terms="Net-30", status=status,
            brands=brands, created_at=NOW, updated_at=NOW)).inserted_primary_key[0]


def test_brand_lists_are_cleaned_and_only_active_accounts_count():
    assert distributors.clean_brands("Zebra, Bogen\nzebra;  APC ") == "Zebra\nBogen\nAPC"
    assert distributors.clean_brands("") is None
    with pytest.raises(distributors.DistributorError):
        distributors.clean_brands(["x" * 81])
    _line("BlueStar", "active", "Zebra\nHoneywell")
    _line("Graybar", "pending", "Bogen")
    assert distributors.active_brands() == {"Zebra": "BlueStar", "Honeywell": "BlueStar"}


def test_brands_through_the_api():
    did = _line("BlueStar", "pending")
    api = TestClient(api_mod.app)
    r = api.patch(f"/api/distributors/{did}", headers=OWNER, json={"brands": "Zebra, Honeywell", "status": "active"})
    assert r.status_code == 200, r.text
    assert r.json()["brands"] == ["Zebra", "Honeywell"]


def test_carried_brands_count_when_a_lead_is_scored_on_its_own():
    """GPR, hand-added and tuning scores use the raw profile: they read the
    accounts themselves, so they agree with score_all."""
    p = load_profiles()["pardo-digital"]
    opp = notice("z2", title="Zebra ZD421 thermal label printers and barcode scanners", naics="334118",
                 psc="7025", description="Brand name: Zebra Technologies ZD421 label printers, qty 10.")
    _line("BlueStar", "active", "Zebra")
    s = scoring.score_notice(dict(opp), p)
    assert "SECOND_DISTRIBUTOR" not in s["flags"] and any("via BlueStar" in r for r in s["reasons"])


def test_only_new_quote_requests_count_against_the_limit(monkeypatch):
    monkeypatch.setattr(actions, "_emit", lambda *a, **k: None)
    _rep()
    for i in range(3):
        _hardware_lead(f"h{i}", deadline_days=3 + i)
    monkeypatch.setattr(sourcing, "for_notices", lambda ids, lcs=None: {
        i: sourcing.verdict(_lc(["Dell"])) for i in ids})
    assert sourcing.stage_quote_requests(load_profiles(), limit=2)["staged"] == 2
    assert sourcing.stage_quote_requests(load_profiles(), limit=2)["staged"] == 1    # the third one now


def test_active_distributor_brand_counts_in_scoring():
    p = load_profiles()["pardo-digital"]
    opp = notice("z1", title="Zebra ZD421 thermal label printers and barcode scanners", naics="334118",
                 psc="7025", description="Brand name: Zebra Technologies ZD421 label printers, qty 10.")
    p0 = scoring.with_distributor_brands({"pardo-digital": p})["pardo-digital"]    # no active brands yet
    before = scoring.score_notice(dict(opp), p0)
    _line("BlueStar", "active", "Zebra")
    p2 = scoring.with_distributor_brands({"pardo-digital": p})["pardo-digital"]
    assert scoring.profile_hash(p2) != scoring.profile_hash(p0)
    after = scoring.score_notice(dict(opp), p2)
    assert before["track"] == "resell_supply"
    if True:
        assert "SECOND_DISTRIBUTOR" in before["flags"] and "SECOND_DISTRIBUTOR" not in after["flags"]
        assert any("via BlueStar" in r for r in after["reasons"])


# ---------------------------------------------------- staged quote requests ---

TD_REP = "rep@tdsynnex.example"


def _rep(name="TD SYNNEX", email=TD_REP):
    _line(name, "active")
    with engine.begin() as c:
        c.execute(update(distributor_lines).where(distributor_lines.c.name == name).values(rep_email=email))

def _hardware_lead(nid="h1", items=(("Dell Latitude 5450 laptop", "20"),), deadline_days=5):
    ingest.upsert([notice(nid, title="Dell laptops", response_deadline=NOW + timedelta(days=deadline_days))],
                  {"SDVOSBC", "SBA"})
    with engine.begin() as c:
        c.execute(insert(scores).values(notice_id=nid, profile_id="pardo-digital", score=80, bucket="interested",
                                        track="resell_supply", notice_version=1, profile_hash="x", scored_at=NOW,
                                        flags=["TAA"]))
        s = GOOD.model_dump()
        s["line_items"] = [{"item": i, "quantity": q} for i, q in items]
        s["brand_or_equal"] = "brand name or equal"
        s["delivery"] = "30 days after order"
        c.execute(insert(notice_summaries).values(notice_id=nid, notice_version=1, summary=s,
                                                  prompt_hash=summaries.prompt_hash()))


def test_quote_request_is_staged_once_and_sends_nothing(monkeypatch):
    sent = []
    monkeypatch.setattr(actions, "_emit", lambda *a, **k: sent.append(a[1]))
    _rep()
    _hardware_lead()
    monkeypatch.setattr(sourcing, "for_notices", lambda ids, lcs=None: {
        i: sourcing.verdict(_lc(["Dell"])) for i in ids})
    out = sourcing.stage_quote_requests(load_profiles())
    assert out["staged"] == 1
    with engine.connect() as c:
        rows = c.execute(select(action_items)).all()
    assert len(rows) == 1
    a = rows[0]
    assert a.action_type == "supplier_rfq" and a.owner_bot == "bidsculper" and a.status == "pending"
    assert "Dell Latitude 5450 laptop: qty 20" in a.summary and "government bid pricing" in a.summary
    assert a.recipients == [TD_REP]
    assert sent == ["action.staged"]            # bots are told; nothing goes to a supplier
    assert sourcing.stage_quote_requests(load_profiles())["staged"] == 0   # idempotent


def test_quote_request_per_distributor_and_none_for_locked_channel(monkeypatch):
    monkeypatch.setattr(actions, "_emit", lambda *a, **k: None)
    _rep()
    _hardware_lead("h1")
    _hardware_lead("h2")
    _line("BlueStar", "active", "Zebra")
    with engine.begin() as c:
        c.execute(update(distributor_lines).where(distributor_lines.c.name == "BlueStar")
                  .values(rep_email="rep@bluestar.example"))
    monkeypatch.setattr(sourcing, "for_notices", lambda ids, lcs=None: {
        "h1": sourcing.verdict(_lc(["Dell"], ["Zebra Technologies"]), carried={"Zebra": "BlueStar"}),
        "h2": sourcing.verdict(_lc(["Cisco"]), blockers={"locked_channel": True})})
    out = sourcing.stage_quote_requests(load_profiles())
    assert out["staged"] == 2 and out["skipped"] == 1
    with engine.connect() as c:
        rows = {r.title: r for r in c.execute(select(action_items))}
    blue = next(r for t, r in rows.items() if t.startswith("Quote request to BlueStar"))
    assert blue.recipients == ["rep@bluestar.example"]
    assert any(t.startswith("Quote request to TD SYNNEX") for t in rows)


def test_no_request_without_line_items(monkeypatch):
    monkeypatch.setattr(actions, "_emit", lambda *a, **k: None)
    _hardware_lead(items=())
    assert sourcing.stage_quote_requests(load_profiles())["candidates"] == 0


# ------------------------------------------------ readiness and quick quotes ---

def test_hardware_bid_gets_two_more_steps_and_a_same_day_lane(monkeypatch):
    monkeypatch.setattr(actions, "_emit", lambda *a, **k: None)
    _hardware_lead(deadline_days=2)
    item = readiness.get_item("h1")
    assert item["hardware_steps"] is True and item["readiness_total"] == 6
    q = item["quick_quote"]
    assert q is not None and q["compliance_flags"] == ["TAA"] and q["sourcing"] is not None
    out = readiness.update_checklist("h1", {"has_bid_pricing": True, "has_gsa_check": True}, "julio")
    assert out["has_bid_pricing"] and out["readiness_completed"] >= 2
    with pytest.raises(readiness.ReadinessError):
        readiness.update_checklist("h1", {"has_gsa_check": "yes"}, "julio")


def test_other_bids_keep_four_steps():
    ingest.upsert([notice("f9")], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())
    item = readiness.get_item("f9")
    assert item["hardware_steps"] is False and item["readiness_total"] == 4 and item["quick_quote"] is None


def test_list_items_carry_a_sourcing_verdict():
    _hardware_lead()
    api = TestClient(api_mod.app)
    r = api.get("/opportunities", headers=BOT, params={"bucket": "interested"})
    assert r.status_code == 200
    it = next(i for i in r.json()["items"] if i["notice_id"] == "h1")
    assert it["sourcing"]["status"] in sourcing.STATUSES
    d = api.get("/opportunities/h1", headers=BOT).json()
    assert d["linecard"]["sourcing"]["status"] in sourcing.STATUSES
