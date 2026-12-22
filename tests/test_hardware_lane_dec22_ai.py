"""Dec 22 hardware-lane review, Pass 2 AI and dashboard items: the finalist
check (7), GPR and hand-added leads rescored (8), decided leads hidden (11) and
/tuning against a rules-only score (17)."""
import copy
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import insert, select, update

from scanner import leads, scoring
from scanner.config import load_profiles
from scanner.db import engine, feedback, lead_attachments, opportunities, scores
from scanner.scoring import score_notice
from test_shared_record import BOT, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
LAPTOPS = dict(notice_id="x", title="Dell Latitude laptops", naics="334111", psc="7021", pop_state="GA",
               type="Combined Synopsis/Solicitation", active="Yes", source="api", set_aside_code="SDVOSBC",
               description="Deliver 40 laptops.", response_deadline=NOW + timedelta(days=20))
NONE = dict(clearance_required=False, clearance_quote="", restricted_vehicle="", locked_channel=False,
            locked_channel_quote="", bonding_required=False, taa_required=False, section_889=False)


@pytest.fixture
def profile():
    return copy.deepcopy(load_profiles()["pardo-digital"])


def s(p, finalist, **kw):
    return score_notice({**LAPTOPS, **kw}, p, NOW, finalist=finalist, label=kw.pop("label", None))


# ------------------------------------------------------- 7. finalist check ---

def test_finalist_clearance_and_vehicle_reject_a_bid(profile):
    r = score_notice(LAPTOPS, profile, NOW, finalist={**NONE, "clearance_required": True,
                                                       "clearance_quote": "SECRET FCL required"})
    assert r["rejected_by"] == "finalist" and r["bucket"] == "not_useful", r["reasons"]
    r = score_notice(LAPTOPS, profile, NOW, finalist={**NONE, "restricted_vehicle": "NASA SEWP V"})
    assert r["rejected_by"] == "finalist"


def test_finalist_never_rejects_a_labelled_or_capture_lead(profile):
    hit = {**NONE, "clearance_required": True}
    kept = score_notice(LAPTOPS, profile, NOW, finalist=hit, label="bid")
    assert kept["rejected_by"] is None and "FINALIST_BLOCKER" in kept["flags"]
    assert kept["bucket"] == "interested"                     # flagged only, not capped either
    locked = score_notice(LAPTOPS, profile, NOW, label="interested",
                          finalist={**NONE, "locked_channel": True, "locked_channel_quote": "Dell partners only"})
    assert locked["bucket"] == "interested" and "FINALIST_REVIEW" in locked["flags"]
    cap = score_notice({**LAPTOPS, "type": "Sources Sought"}, profile, NOW, finalist=hit)
    assert cap["rejected_by"] is None and "FINALIST_BLOCKER" in cap["flags"]


def test_finalist_locked_channel_caps_at_maybe_unless_partner(profile):
    base = score_notice(LAPTOPS, profile, NOW)
    assert base["bucket"] == "interested"
    locked = score_notice(LAPTOPS, profile, NOW, finalist={**NONE, "locked_channel": True,
                                                            "locked_channel_quote": "Only Dell Titanium partners."})
    assert locked["bucket"] == "maybe" and "FINALIST_REVIEW" in locked["flags"]
    partner = score_notice(LAPTOPS, profile, NOW, finalist={**NONE, "locked_channel": True,
                                                             "locked_channel_quote": "Only authorized HP partners."})
    assert partner["bucket"] == "interested" and "FINALIST_REVIEW" not in partner["flags"]
    mixed = score_notice(LAPTOPS, profile, NOW, finalist={**NONE, "locked_channel": True,
                                                           "locked_channel_quote": "Only Dell or HP authorized partners."})
    assert mixed["bucket"] == "maybe" and "FINALIST_REVIEW" in mixed["flags"]   # Dell is not a partner


def test_finalist_held_vehicle_shadow_mode_and_notes(profile):
    profile["intake"]["restricted_vehicles"]["held"] = ["sewp"]
    assert score_notice(LAPTOPS, profile, NOW, finalist={**NONE, "restricted_vehicle": "NASA SEWP V"})[
        "rejected_by"] is None
    profile["finalist"]["mode"] = "shadow"
    r = score_notice(LAPTOPS, profile, NOW, finalist={**NONE, "clearance_required": True, "taa_required": True})
    assert r["rejected_by"] is None and r["bucket"] == "interested"
    assert {"FINALIST_BLOCKER", "FINALIST_NOTE"} <= set(r["flags"])


# --------------------------------------------- 8. GPR / hand-added rescored ---

def _stale():
    with engine.begin() as conn:
        conn.execute(update(scores).values(profile_hash="old-rules"))


def test_gpr_lead_is_rescored_with_its_attachments():
    leads.upsert_lead("gpr-1", title="Valcom intercom and paging system", source="gpr",
                      notice_type="Solicitation", description="Replace the school intercom.",
                      deadline=datetime.now(timezone.utc) + timedelta(days=20), score_value=19)
    with engine.begin() as conn:
        conn.execute(update(scores).values(bucket="not_useful", score=19))
        conn.execute(insert(lead_attachments).values(
            notice_id="gpr-1", source="gpr", source_url="https://example.test/a.pdf", status="parsed",
            extracted_chars=60, extracted_text="Valcom paging speakers and intercom master station. " * 3))
    _stale()
    scoring.score_all(load_profiles())
    with engine.connect() as conn:
        row = conn.execute(select(scores.c.score, scores.c.reasons, scores.c.profile_hash)).one()
    assert row.profile_hash != "old-rules" and row.score != 19
    assert any("intercom" in r for r in row.reasons), row.reasons


def test_rescore_never_drops_a_shown_lead():
    leads.upsert_lead("m-1", title="Something a bot found", source="manual", score_value=50,
                      deadline=datetime.now(timezone.utc) + timedelta(days=20))   # type "Lead": rules reject it
    _stale()
    scoring.score_all(load_profiles())
    with engine.connect() as conn:
        row = conn.execute(select(scores.c.bucket, scores.c.score)).one()
    assert row.bucket == "interested" and row.score == 50


# ------------------------------------------------- 11. hide decided leads ---

def test_hide_decided_leaves_out_a_bot_no_bid_after_its_hold(client):
    seed(notice("a"), notice("b"))
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="b", profile_id="pardo-digital", label="no_bid",
                                             author="grok-test",
                                             created_at=datetime.now(timezone.utc) - timedelta(days=3)))
    ids = lambda **p: sorted(i["notice_id"] for i in client.get("/opportunities", params=p, headers=OWNER)
                             .json()["items"])
    assert ids(mine=True, unanswered=True) == ["a", "b"]           # a bot's label is not Julio's answer
    assert ids(mine=True, unanswered=True, hide_decided=True) == ["a"]
    assert sorted(i["notice_id"] for i in client.get("/opportunities", headers=BOT).json()["items"]) == ["a", "b"]


def test_dashboard_sends_hide_decided():
    from pathlib import Path
    js = Path("scanner/static/js/views")
    assert "hide_decided" in (js / "opportunities.js").read_text() and "hide_decided" in (js / "brief.js").read_text()


# ---------------------------------------------- 17. /tuning, rules only ---

def test_tuning_shows_a_miss_the_label_kept_on_the_board(client):
    seed(notice("far", pop_state="CA", pop_city="Los Angeles", office_state="CA", office="Long Beach VAMC"),
         notice("r1"))
    for nid, label in (("far", "bid"), ("r1", "research")):
        client.post(f"/opportunities/{nid}/feedback", headers=OWNER, json={"label": label})
    scoring.score_all(load_profiles(), rescore=True)
    with engine.connect() as conn:
        stored = conn.execute(select(scores.c.bucket).where(scores.c.notice_id == "far")).scalar()
    assert stored != "not_useful"                               # the Bid label keeps it in view ...
    t = client.get("/tuning/pardo-digital", headers=OWNER).json()
    miss = {d["notice_id"]: d for d in t["missed_good_opportunities"]}
    assert "far" in miss and miss["far"]["rules_bucket"] == "not_useful"     # ... the rules alone miss it
    assert [d["notice_id"] for d in t["research"]] == ["r1"]
    assert "r1" not in {d["notice_id"] for d in t["false_positives"]}
