"""Bid readiness countdown and hygiene archive (scanner/readiness.py).

Clock-safe: every time is built from a fixed `now` passed in, or from utcnow()
plus an offset. Runs on SQLite and on Postgres 16 (CI sets SCANNER_TEST_DATABASE_URL).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, inspect, select

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import readiness as rd
from scanner.api import app
from scanner import deadlines
from scanner.db import (
    distributor_lines, distributor_quotes, engine, ensure_schema, feedback, init_db, metadata, notice_deadlines,
    notice_watch, opportunities, opportunity_hygiene_audit, opportunity_readiness, scores, submitted_bids, utcnow,
)

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
PID = "pardo-digital"


@pytest.fixture
def fresh_db():
    metadata.drop_all(engine)
    init_db()
    yield


@pytest.fixture
def client(fresh_db):
    with TestClient(app) as c:
        yield c


def add_lead(nid, *, label=None, deadline=None, hours=None, title=None, author="julio", now=None,
             earlier_label=None):
    """A scored lead. `hours` sets the deadline relative to `now` (default utcnow())."""
    now = now or utcnow()
    if hours is not None:
        deadline = now + timedelta(hours=hours)
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=nid, sam_notice_id=nid, solicitation_number=f"SOL-{nid.upper()}",
            title=title or f"Lead {nid}", department="DEPT OF DEFENSE", subtier="AIR FORCE",
            type="Solicitation", base_type="Solicitation", set_aside_code="SDVOSBC", naics="541519",
            pop_state="GA", response_deadline=deadline, version=1, alert_version=1, content_hash=f"h-{nid}",
            first_seen_at=now - timedelta(days=5), updated_at=now - timedelta(days=1)))
        conn.execute(insert(scores).values(
            notice_id=nid, profile_id=PID, score=70, bucket="interested", track="cloud_it", resolved_state="GA",
            location_basis="pop", reasons=["+30 NAICS"], rejected_by=None, notice_version=1, profile_hash="x",
            scored_at=now, lane="A", pursuit="bid", flags=[]))
        if earlier_label:
            conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=earlier_label, author=author,
                                                 created_at=now - timedelta(days=3)))
        if label:
            conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author=author,
                                                 created_at=now - timedelta(days=1)))
    return nid


def add_quote(nid, status):
    now = utcnow()
    with engine.begin() as conn:
        did = conn.execute(select(distributor_lines.c.id).where(distributor_lines.c.slug == "td-synnex")).scalar()
        conn.execute(insert(distributor_quotes).values(
            notice_id=nid, distributor_id=did, status=status, created_by="julio", created_at=now, updated_at=now))


def snapshot(nid):
    with engine.connect() as conn:
        opp = tuple(conn.execute(select(opportunities).where(opportunities.c.notice_id == nid)).one())
        fb = [tuple(r) for r in conn.execute(select(feedback).where(feedback.c.notice_id == nid)
                                              .order_by(feedback.c.id))]
        sc = [tuple(r) for r in conn.execute(select(scores).where(scores.c.notice_id == nid))]
    return opp, fb, sc


# ------------------------------------------------------------ clock math ---

def test_hours_and_buckets_at_exact_boundaries():
    now = datetime(2031, 3, 4, 15, 0, tzinfo=timezone.utc)
    cases = [(None, None, "no_deadline"), (-0.1, -0.1, "expired"), (0, 0.0, "critical_<24h"),
             (23.9, 23.9, "critical_<24h"), (24, 24.0, "urgent_<72h"), (71.9, 71.9, "urgent_<72h"),
             (72, 72.0, "upcoming_<7d"), (167.9, 167.9, "upcoming_<7d"), (168, 168.0, "later"),
             (-50, -50.0, "expired")]
    for offset, hours, bucket in cases:
        deadline = None if offset is None else now + timedelta(hours=offset)
        assert rd.hours_to_deadline(deadline, now) == hours
        assert rd.urgency_bucket(rd.hours_to_deadline(deadline, now)) == bucket
    # A few seconds past the deadline is expired, never "-0.0" hours.
    just_past = now - timedelta(seconds=30)
    assert rd.hours_to_deadline(just_past, now) == 0.0
    item_bucket = rd.urgency_bucket(rd._exact_hours(just_past, now))
    assert item_bucket == "expired"


def test_et_formatting_switches_between_est_and_edt():
    winter = datetime(2031, 1, 14, 19, 0, tzinfo=timezone.utc)      # 2:00 PM EST
    summer = datetime(2031, 7, 15, 18, 30, tzinfo=timezone.utc)     # 2:30 PM EDT
    assert rd.format_et(winter) == "Jan 14, 2031 2:00 PM EST"
    assert rd.format_et(summer) == "Jul 15, 2031 2:30 PM EDT"
    assert rd.format_et(datetime(2031, 1, 14, 5, 5, tzinfo=timezone.utc)) == "Jan 14, 2031 12:05 AM EST"
    assert rd.format_et(datetime(2031, 1, 14, 17, 0)) == "Jan 14, 2031 12:00 PM EST"   # naive = UTC
    assert rd.format_et(None) is None


def test_hours_across_the_spring_forward_change_are_real_hours():
    # 2031-03-09 is the second Sunday in March: 2 AM EST jumps to 3 AM EDT.
    before = datetime(2031, 3, 9, 6, 0, tzinfo=timezone.utc)        # 1:00 AM EST
    after = datetime(2031, 3, 9, 8, 0, tzinfo=timezone.utc)         # 4:00 AM EDT
    assert rd.hours_to_deadline(after, before) == 2.0
    assert rd.format_et(before).endswith("1:00 AM EST")
    assert rd.format_et(after).endswith("4:00 AM EDT")


def test_countdown_label():
    now = datetime(2031, 5, 1, 12, 0, tzinfo=timezone.utc)
    assert rd.countdown_label(None, now) == "No deadline set"
    assert rd.countdown_label(now + timedelta(hours=14, minutes=30), now) == "14.5h left (ET)"
    assert rd.countdown_label(now + timedelta(hours=200), now) == "200.0h left (ET)"
    assert rd.countdown_label(now - timedelta(hours=6, minutes=12), now) == "Expired 6.2h ago (ET)"
    assert rd.countdown_label(now - timedelta(seconds=10), now) == "Expired 0.1h ago (ET)"


def test_status_normalization_covers_workflow_words():
    assert rd.normalize_status("BID_APPROVED") == "bid"
    assert rd.normalize_status("Bid") == "bid"
    assert rd.normalize_status("READY_TO_SUBMIT") == "bid"
    assert rd.normalize_status("review") == "research"
    assert rd.normalize_status("REVIEW") == "research"
    assert rd.normalize_status("NO_BID") == "no_bid"
    assert rd.normalize_status("pass") == "no_bid"
    assert rd.normalize_status("ANALYZING") == "research"
    assert rd.normalize_status(None) is None


# ---------------------------------------------------------- the board ---

def test_board_ranks_active_bids_and_matches_statuses_case_insensitively(fresh_db):
    now = utcnow()
    add_lead("later", label="bid", hours=200, title="A later", now=now)
    add_lead("soon", label="review", hours=10, title="Soon", now=now)
    add_lead("expired", label="BID_APPROVED", hours=-5, title="Tinker OPTIC", now=now)
    add_lead("nodl", label="interested", deadline=None, title="No date", now=now)
    add_lead("tie-b", label="Bid", hours=50, title="A tie b", now=now)
    add_lead("tie-a", label="bid", hours=50, title="Z tie a", now=now)
    add_lead("res", label="research", hours=100, now=now)
    add_lead("won", label="won", hours=10, now=now)
    add_lead("never", label=None, hours=10, now=now)
    b = rd.board(PID, now=now)
    # Ties break on notice id, not title.
    assert [i["notice_id"] for i in b["items"]] == ["expired", "soon", "tie-a", "tie-b", "res", "later", "nodl"]
    first = b["items"][0]
    assert first["status"] == "BID_APPROVED" and first["status_normalized"] == "bid"
    assert first["urgency_bucket"] == "expired" and first["hours_to_deadline"] == -5.0 and first["is_expired"]
    assert first["countdown_label"] == "Expired 5.0h ago (ET)"
    assert first["deadline_et"].split()[-1] in ("EST", "EDT")
    badge = first["hygiene_badges"][0]
    assert badge == {"code": "past_deadline_active", "label": "Expired / Past-Deadline", "severity": "critical",
                     "detail": badge["detail"]}
    assert b["items"][1]["status"] == "review" and b["items"][1]["urgency_bucket"] == "critical_<24h"
    assert [i["urgency_bucket"] for i in b["items"]][2:] == [
        "urgent_<72h", "urgent_<72h", "upcoming_<7d", "later", "no_deadline"]
    assert b["items"][-1]["countdown_label"] == "No deadline set"
    s = b["summary"]
    assert (s["active_count"], s["past_deadline_count"], s["due_under_24h_count"], s["due_under_72h_count"]) == (
        7, 1, 1, 3)
    assert s["fully_ready_count"] == 0 and s["hygiene_archived_count"] == 0
    assert "items[].title" in b["untrusted_fields"]
    assert b["generated_at_et"] == rd.format_et(now)
    assert all("_exact_hours" not in i for i in b["items"])
    only = rd.board(PID, now=now, urgency="urgent_<72h")
    assert [i["notice_id"] for i in only["items"]] == ["tie-a", "tie-b"] and only["summary"]["active_count"] == 7
    with pytest.raises(rd.ReadinessError):
        rd.board(PID, now=now, urgency="soonish")


def test_stale_status_badges_and_stale_items(fresh_db):
    now = utcnow()
    add_lead("tinker", label="BID_APPROVED", hours=-26, now=now)                  # past deadline, not sent
    add_lead("clearwater", label="bid", hours=-48, now=now)                       # still Bid two days later
    add_lead("cortez", label="bid", hours=-30, now=now)
    with engine.begin() as conn:
        conn.execute(insert(submitted_bids).values(notice_id="cortez", profile_id=PID,
                                                   submitted_on=(now - timedelta(days=2)).date().isoformat(),
                                                   created_by="julio"))
    add_lead("columbus", label="NO_BID", earlier_label="bid", hours=-72, now=now)  # was a bid, now no-bid
    add_lead("plain-nobid", label="no_bid", hours=-72, now=now)                    # never a bid: left alone
    add_lead("passed", label="pass", earlier_label="review", hours=-10, now=now)
    add_lead("quoted-nobid", label="no_bid", hours=100, now=now)
    add_quote("quoted-nobid", "quoted")
    b = rd.board(PID, now=now)
    by_id = {i["notice_id"]: i for i in b["items"]}
    assert set(by_id) == {"tinker", "clearwater", "cortez"}
    assert [x["code"] for x in by_id["tinker"]["hygiene_badges"]] == ["past_deadline_active", "stale_status"]
    codes = [x["code"] for x in by_id["clearwater"]["hygiene_badges"]]
    assert codes == ["past_deadline_active", "stale_status"]
    assert "Still Bid 2 days after the deadline" in by_id["clearwater"]["hygiene_badges"][1]["detail"]
    # Submitted and waiting on the award: past deadline is expected, not stale.
    assert [x["code"] for x in by_id["cortez"]["hygiene_badges"]] == ["past_deadline_active"]
    assert by_id["cortez"]["hygiene_badges"][0]["severity"] == "info"
    stale = {i["notice_id"]: i for i in b["stale_items"]}
    assert set(stale) == {"columbus", "passed", "quoted-nobid"}
    assert stale["columbus"]["status"] == "NO_BID" and stale["columbus"]["status_normalized"] == "no_bid"
    assert "quote still open" in stale["quoted-nobid"]["hygiene_badges"][0]["label"]
    assert b["summary"]["stale_status_active_count"] == 2 and b["summary"]["stale_candidate_count"] == 3
    assert rd.board(PID, now=now, include_stale=False)["stale_items"] == []
    assert rd.board(PID, now=now, include_stale=False)["summary"]["stale_candidate_count"] == 3


def test_sam_cancelled_active_bid_gets_a_stale_badge(fresh_db):
    now = utcnow()
    add_lead("gone", label="bid", hours=40, now=now)
    with engine.begin() as conn:
        conn.execute(opportunities.update().where(opportunities.c.notice_id == "gone")
                     .values(sam_cancelled_at=now - timedelta(hours=3)))
    item = rd.get_item("gone", PID, now=now)
    assert [x["label"] for x in item["hygiene_badges"]] == ["Cancelled on SAM.gov, still Bid"]


# ------------------------------------------------------------ checklist ---

def test_distributor_quote_auto_detection_and_manual_override(fresh_db):
    add_lead("q1", label="bid", hours=100)
    c = rd.get_item("q1", PID)
    assert c["has_distributor_quote"] is False and c["distributor_quote_auto_detected"] is False
    assert c["distributor_quote_override"] is None and c["distributor_quote_count"] == 0
    add_quote("q1", "canceled")
    add_quote("q1", "declined")
    add_quote("q1", "expired")
    c = rd.get_item("q1", PID)
    assert c["has_distributor_quote"] is False and c["distributor_quote_statuses"] == []
    add_quote("q1", "quoted")
    add_quote("q1", "requested")
    c = rd.get_item("q1", PID)
    assert c["has_distributor_quote"] is True and c["distributor_quote_auto_detected"] is True
    assert c["distributor_quote_count"] == 2 and c["distributor_quote_statuses"] == ["quoted", "requested"]
    assert c["readiness_score"] == "1/4"
    out = rd.update_checklist("q1", {"has_distributor_quote": False}, "julio", "owner")
    assert out["has_distributor_quote"] is False and out["distributor_quote_override"] is False
    assert out["distributor_quote_auto_detected"] is True and out["distributor_quote_source"] == "manual"
    out = rd.update_checklist("q1", {"has_distributor_quote": None}, "julio", "owner")
    assert out["has_distributor_quote"] is True and out["distributor_quote_override"] is None
    assert out["distributor_quote_source"] == "auto"
    add_lead("q2", label="bid", hours=100)
    out = rd.update_checklist("q2", {"has_distributor_quote": True}, "julio", "owner")
    assert out["has_distributor_quote"] is True and out["distributor_quote_override"] is True
    assert out["distributor_quote_auto_detected"] is False
    with pytest.raises(rd.ReadinessError):
        rd.update_checklist("q2", {"has_distributor_quote": "yes"}, "julio", "owner")


def test_checklist_persists_via_patch_and_is_audited(client):
    add_lead("c1", label="bid", hours=30)
    before = snapshot("c1")
    r = client.patch("/api/opportunities/c1/readiness", headers=OWNER,
                     json={"has_folder": True, "has_compliance_matrix": True, "has_pricing_workbook": True,
                           "has_distributor_quote": True, "notes": "Pricing from TD SYNNEX"})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["readiness_completed"] == 4 and c["readiness_total"] == 4 and c["is_fully_ready"] is True
    assert c["readiness_score"] == "4/4" and c["notes"] == "Pricing from TD SYNNEX"
    assert client.get("/api/opportunities/c1/readiness", headers=OWNER).json()["readiness_score"] == "4/4"
    assert client.get("/api/opportunities/readiness", headers=OWNER).json()["summary"]["fully_ready_count"] == 1
    r = client.patch("/api/opportunities/c1/readiness", headers=OWNER, json={"has_folder": False})
    assert r.json()["readiness_score"] == "3/4" and r.json()["has_compliance_matrix"] is True
    # Same value again: nothing changes, no new audit row.
    r = client.patch("/api/opportunities/c1/readiness", headers=OWNER, json={"has_folder": False})
    assert r.json()["changed"] is False
    ev = client.get("/api/opportunities/c1/hygiene-audit", headers=OWNER).json()["events"]
    assert [e["action"] for e in ev] == ["checklist", "checklist"]
    assert ev[0]["detail"] == {"has_folder": [True, False]} and ev[0]["actor"] == "julio"
    assert ev[0]["previous_status"] == "bid"
    assert snapshot("c1") == before
    assert client.patch("/api/opportunities/c1/readiness", headers=OWNER, json={"bogus": True}).status_code == 422
    assert client.patch("/api/opportunities/missing/readiness", headers=OWNER,
                        json={"has_folder": True}).status_code == 404


# ------------------------------------------------------ archive / restore ---

def test_archive_and_restore_are_non_destructive_audited_and_idempotent(client):
    add_lead("tinker", label="BID_APPROVED", hours=-26, title="Tinker OPTIC")
    add_lead("other", label="bid", hours=60)
    before = snapshot("tinker")

    def listed():
        r = client.get("/opportunities", headers=OWNER)
        assert r.status_code == 200, r.text
        return {o["notice_id"] for o in r.json()["items"]}

    def listed_all():
        return {o["notice_id"] for o in client.get("/opportunities", headers=OWNER,
                                                   params={"open_only": False}).json()["items"]}

    default_listed, all_listed = listed(), listed_all()
    assert "tinker" in all_listed

    r = client.post("/api/opportunities/tinker/hygiene-archive", headers=OWNER,
                    json={"reason": "Deadline passed, not sent"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["changed"] is True and j["is_hygiene_archived"] is True
    assert j["archived_previous_status"] == "BID_APPROVED" and j["archived_by"] == "julio"
    assert j["archive_reason"] == "Deadline passed, not sent"
    # Again: succeeds, changes nothing, writes no second audit row.
    r2 = client.post("/api/opportunities/tinker/hygiene-archive", headers=BOT)
    assert r2.status_code == 200 and r2.json()["changed"] is False
    assert r2.json()["archived_by"] == "julio" and r2.json()["archive_reason"] == "Deadline passed, not sent"

    b = client.get("/api/opportunities/readiness", headers=OWNER).json()
    assert [i["notice_id"] for i in b["items"]] == ["other"]
    assert [i["notice_id"] for i in b["archived_items"]] == ["tinker"]
    assert b["archived_items"][0]["archived_at"] and b["archived_items"][0]["archived_by"] == "julio"
    assert b["summary"]["hygiene_archived_count"] == 1 and b["summary"]["active_count"] == 1
    assert client.get("/api/opportunities/readiness", headers=OWNER,
                      params={"include_archived": "false"}).json()["archived_items"] == []
    # The lead, its status and its scores are byte-for-byte the same, and Opportunities still lists it.
    assert snapshot("tinker") == before
    assert listed() == default_listed and listed_all() == all_listed
    assert client.get("/opportunities/tinker", headers=OWNER).status_code == 200

    r = client.post("/api/opportunities/tinker/hygiene-restore", headers=BOT, json={"reason": "Checking with the CO"})
    assert r.status_code == 200 and r.json()["changed"] is True and r.json()["is_hygiene_archived"] is False
    assert client.post("/api/opportunities/tinker/hygiene-restore", headers=BOT).json()["changed"] is False
    b = client.get("/api/opportunities/readiness", headers=OWNER).json()
    assert [i["notice_id"] for i in b["items"]] == ["tinker", "other"] and b["archived_items"] == []
    assert snapshot("tinker") == before
    assert listed() == default_listed and listed_all() == all_listed

    with engine.connect() as conn:
        ev = list(conn.execute(select(opportunity_hygiene_audit).order_by(opportunity_hygiene_audit.c.id)))
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == 2
    assert [(e.action, e.actor, e.actor_kind, e.previous_status, e.reason) for e in ev] == [
        ("archive", "julio", "owner", "BID_APPROVED", "Deadline passed, not sent"),
        ("restore", "grok-test", "bot", "BID_APPROVED", "Checking with the CO"),
    ]
    assert all(e.created_at is not None for e in ev)
    audit = client.get("/api/opportunities/readiness/audit", headers=OWNER,
                       params={"notice_id": "tinker"}).json()["events"]
    assert [e["action"] for e in audit] == ["restore", "archive"]
    assert audit[0]["created_at_et"].split()[-1] in ("EST", "EDT")
    assert [e["action"] for e in b["recent_audit"]] == ["restore", "archive"]
    per = client.get("/api/opportunities/tinker/hygiene-audit", headers=OWNER).json()
    assert per["notice_id"] == "tinker" and [e["action"] for e in per["events"]] == ["restore", "archive"]

    # An open (not yet due) lead archived from Readiness stays in the default Opportunities list.
    assert "other" in default_listed
    assert client.post("/api/opportunities/other/hygiene-archive", headers=OWNER).status_code == 200
    assert "other" in listed() and listed() == default_listed


def test_archive_unknown_notice_is_404_and_delete_is_refused(client):
    assert client.post("/api/opportunities/nope/hygiene-archive", headers=OWNER).status_code == 404
    assert client.post("/api/opportunities/nope/hygiene-restore", headers=OWNER).status_code == 404
    assert client.get("/api/opportunities/nope/hygiene-audit", headers=OWNER).status_code == 404
    add_lead("d1", label="bid", hours=5)
    r = client.delete("/api/opportunities/d1/readiness", headers=OWNER)
    assert r.status_code == 405 and "hygiene-archive" in r.json()["detail"]


def test_archived_closed_lead_leaves_stale_items(fresh_db):
    now = utcnow()
    add_lead("columbus", label="no_bid", earlier_label="bid", hours=-72, now=now)
    assert [i["notice_id"] for i in rd.board(PID, now=now)["stale_items"]] == ["columbus"]
    rd.archive("columbus", "julio", "owner", reason="Stale no-bid", now=now)
    b = rd.board(PID, now=now)
    assert b["stale_items"] == [] and b["archived_items"][0]["archived_previous_status"] == "no_bid"
    assert b["archived_items"][0]["archived_at_et"] == rd.format_et(now)


# ------------------------------------------------ Codex review fixes ---

def test_manual_due_date_pulled_earlier_drives_countdown_ranking_and_badges(fresh_db):
    now = utcnow()
    add_lead("pulled", label="bid", hours=200, now=now)     # posted: 200 h out
    add_lead("mid", label="bid", hours=50, now=now)
    add_lead("today", label="bid", hours=150, now=now)
    # Julio's own due date: 30 h ago (past the deadline, stale) and 5 h from now.
    deadlines.set_manual("pulled", "DUE", now - timedelta(hours=30), author="julio", now=now)
    deadlines.set_manual("today", "DUE", now + timedelta(hours=5), author="julio", now=now)
    b = rd.board(PID, now=now)
    assert [i["notice_id"] for i in b["items"]] == ["pulled", "today", "mid"]
    by_id = {i["notice_id"]: i for i in b["items"]}
    p = by_id["pulled"]
    assert p["hours_to_deadline"] == -30.0 and p["urgency_bucket"] == "expired" and p["is_expired"]
    assert p["countdown_label"] == "Expired 30.0h ago (ET)"
    assert p["deadline_et"] == rd.format_et(now - timedelta(hours=30))
    assert p["deadline_source"] == "manual" and p["is_manual_deadline"] is True
    assert p["posted_response_deadline"] == (now + timedelta(hours=200)).isoformat()
    assert [x["code"] for x in p["hygiene_badges"]] == ["past_deadline_active", "stale_status"]
    t = by_id["today"]
    assert t["urgency_bucket"] == "critical_<24h" and t["countdown_label"] == "5.0h left (ET)"
    assert by_id["mid"]["deadline_source"] == "sam" and by_id["mid"]["is_manual_deadline"] is False
    s = b["summary"]
    assert (s["past_deadline_count"], s["due_under_24h_count"], s["stale_status_active_count"]) == (1, 1, 1)
    assert rd.get_item("pulled", PID, now=now)["urgency_bucket"] == "expired"


def test_manual_due_date_extending_a_past_deadline_clears_the_hygiene_badges(fresh_db):
    now = utcnow()
    add_lead("extended", label="bid", hours=-48, now=now)       # posted deadline passed 2 days ago
    add_lead("closed", label="no_bid", earlier_label="bid", hours=-48, now=now)
    before = rd.get_item("extended", PID, now=now)
    assert [x["code"] for x in before["hygiene_badges"]] == ["past_deadline_active", "stale_status"]
    assert [i["notice_id"] for i in rd.board(PID, now=now)["stale_items"]] == ["closed"]
    # Extended by amendment: Julio enters the new due date on the watcher form (notice_watch only).
    for nid in ("extended", "closed"):
        with engine.begin() as conn:
            conn.execute(insert(notice_watch).values(notice_id=nid, manual_deadline=now + timedelta(hours=60),
                                                     manual_by="julio", manual_at=now))
    b = rd.board(PID, now=now)
    item = b["items"][0]
    assert item["notice_id"] == "extended" and item["deadline_source"] == "manual"
    assert item["hours_to_deadline"] == 60.0 and item["urgency_bucket"] == "urgent_<72h"
    assert item["countdown_label"] == "60.0h left (ET)" and item["is_expired"] is False
    assert item["hygiene_badges"] == []
    assert b["summary"]["past_deadline_count"] == 0 and b["summary"]["due_under_72h_count"] == 1
    assert b["stale_items"] == []        # the closed one's deadline has not passed any more
    # Clearing it (clear_manual) goes back to the posted deadline.
    deadlines.set_manual("extended", "DUE", now + timedelta(hours=60), now=now)
    deadlines.clear_manual("extended", "DUE", now=now)
    assert rd.get_item("extended", PID, now=now)["urgency_bucket"] == "expired"


def test_active_manual_due_row_counts_without_a_watch_row(fresh_db):
    now = utcnow()
    add_lead("legacy", label="bid", hours=100, now=now)
    with engine.begin() as conn:
        conn.execute(insert(notice_deadlines).values(
            notice_id="legacy", kind="DUE", slot="", version=1, at=now + timedelta(hours=10),
            source="manual", active=True, status="active", created_at=now))
        # An inactive or non-DUE manual row never counts.
        conn.execute(insert(notice_deadlines).values(
            notice_id="legacy", kind="QUESTIONS", slot="", version=1, at=now - timedelta(hours=10),
            source="manual", active=True, status="active", created_at=now))
    item = rd.get_item("legacy", PID, now=now)
    assert item["hours_to_deadline"] == 10.0 and item["deadline_source"] == "manual"


def test_not_useful_counts_as_closed_for_hygiene(fresh_db):
    now = utcnow()
    add_lead("was-bid", label="not_useful", earlier_label="bid", hours=-40, now=now)
    add_lead("quoted", label="not_useful", hours=100, now=now)
    add_quote("quoted", "requested")
    add_lead("plain", label="not_useful", hours=-40, now=now)       # never a bid, no quote: left alone
    b = rd.board(PID, now=now)
    assert b["items"] == []
    stale = {i["notice_id"]: i for i in b["stale_items"]}
    assert set(stale) == {"was-bid", "quoted"}
    assert stale["was-bid"]["status_label"] == "Not useful"
    assert [x["label"] for x in stale["was-bid"]["hygiene_badges"]] == ["Stale status: Not useful"]
    assert [x["label"] for x in stale["quoted"]["hygiene_badges"]] == ["Not useful, quote still open"]
    assert b["summary"]["stale_candidate_count"] == 2


def test_first_time_row_creation_survives_a_lost_race(fresh_db):
    now = utcnow()
    add_lead("race", label="bid", hours=30, now=now)
    # Another request created the row between our "is it there?" check and our insert.
    with engine.begin() as conn:
        rd._insert_state_if_missing(conn, "race", now, "bidsculper")
        rd._insert_state_if_missing(conn, "race", now, "julio")       # duplicate: a no-op, no error
        conn.execute(opportunity_readiness.update().where(opportunity_readiness.c.notice_id == "race")
                     .values(has_folder=True))
    real_select = rd.select
    calls = {"n": 0}

    def racing_select(*a, **kw):
        # The first lookup of the readiness row sees nothing, as if the other request had not committed.
        q = real_select(*a, **kw)
        if a and a[0] is opportunity_readiness and calls["n"] == 0:
            calls["n"] += 1
            return q.where(opportunity_readiness.c.notice_id == "__nobody__")
        return q

    rd.select = racing_select
    try:
        out = rd.update_checklist("race", {"has_compliance_matrix": True}, "julio", "owner", now=now)
    finally:
        rd.select = real_select
    assert calls["n"] == 1
    assert out["has_folder"] is True and out["has_compliance_matrix"] is True
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(opportunity_readiness)).scalar() == 1


def test_concurrent_first_time_patches_both_succeed_and_keep_both_flags(client):
    import threading
    add_lead("fresh", label="bid", hours=30)
    fields = ["has_folder", "has_compliance_matrix", "has_pricing_workbook"]
    results, start = {}, threading.Barrier(len(fields))

    def patch(field):
        start.wait()
        try:
            results[field] = rd.update_checklist("fresh", {field: True}, "julio", "owner")
        except Exception as err:        # noqa: BLE001 - the test reports any failure below
            results[field] = err

    threads = [threading.Thread(target=patch, args=(f,)) for f in fields]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert all(isinstance(r, dict) for r in results.values()), results
    item = rd.get_item("fresh", PID)
    assert all(item[f] for f in fields) and item["readiness_score"] == "3/4"
    r = client.post("/api/opportunities/fresh/hygiene-archive", headers=OWNER, json={})
    assert r.status_code == 200 and r.json()["has_folder"] is True


def test_readiness_view_refreshes_in_the_background_and_tears_down():
    from pathlib import Path
    view = (Path(__file__).resolve().parent.parent / "scanner" / "static" / "js" / "views" / "readiness.js"
            ).read_text(encoding="utf-8")
    assert 'not_useful: "Not useful"' in view
    assert "setInterval(refresh, REFRESH_MS)" in view and "REFRESH_MS = 60_000" in view
    assert 'document.addEventListener("visibilitychange", onVisible)' in view
    assert 'document.removeEventListener("visibilitychange", onVisible)' in view and "clearInterval(timer)" in view
    assert "body.isConnected" in view and "isCurrent()" in view
    assert "if (inflight) return inflight" in view          # no overlapping fetches


# --------------------------------------------------------- auth & schema ---

def test_new_endpoints_fail_closed(client):
    add_lead("a1", label="bid", hours=5)
    calls = [("get", "/api/opportunities/readiness"), ("get", "/api/opportunities/readiness/audit"),
             ("get", "/api/opportunities/a1/readiness"), ("get", "/api/opportunities/a1/hygiene-audit"),
             ("patch", "/api/opportunities/a1/readiness"), ("post", "/api/opportunities/a1/hygiene-archive"),
             ("post", "/api/opportunities/a1/hygiene-restore"), ("delete", "/api/opportunities/a1/readiness")]
    bad = {"Authorization": "Bearer not-a-real-token"}
    for method, path in calls:
        kw = {"json": {"has_folder": True}} if method == "patch" else {}
        assert getattr(client, method)(path, **kw).status_code == 401, path
        assert getattr(client, method)(path, headers=bad, **kw).status_code == 401, path
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(opportunity_readiness)).scalar() == 0
        assert conn.execute(select(func.count()).select_from(opportunity_hygiene_audit)).scalar() == 0


def test_ensure_schema_adds_the_tables_to_an_older_database(fresh_db):
    opportunity_hygiene_audit.drop(engine)
    opportunity_readiness.drop(engine)
    assert "opportunity_readiness" not in inspect(engine).get_table_names()
    ensure_schema()
    ensure_schema()   # safe to run twice
    names = set(inspect(engine).get_table_names())
    assert {"opportunity_readiness", "opportunity_hygiene_audit"} <= names
    cols = {c["name"]: c for c in inspect(engine).get_columns("opportunity_readiness")}
    assert all(cols[k]["nullable"] for k in ("has_folder", "has_compliance_matrix", "has_pricing_workbook",
                                             "distributor_quote_override", "hygiene_archived", "notes"))
    audit_cols = {c["name"] for c in inspect(engine).get_columns("opportunity_hygiene_audit")}
    assert {"actor", "created_at", "previous_status", "reason", "action"} <= audit_cols


# ------------------------------------------------------------ dashboard ---

def test_dashboard_has_a_readiness_view_in_plain_english():
    from pathlib import Path
    js = Path(__file__).resolve().parent.parent / "scanner" / "static" / "js"
    app_js = (js / "app.js").read_text(encoding="utf-8")
    assert '["readiness", "Readiness"' in app_js and 'readiness: "./views/readiness.js"' in app_js
    view = (js / "views" / "readiness.js").read_text(encoding="utf-8")
    assert "export async function render" in view
    assert "/api/opportunities/readiness" in view and "/hygiene-archive" in view and "/hygiene-restore" in view
    assert "stays in Opportunities" in view and "never deletes a lead" in view
    assert not any(ord(ch) > 0x2FFF for ch in view), "no emoji in the UI"
    sw = (js.parent / "sw.js").read_text(encoding="utf-8")
    assert "./js/views/readiness.js" in sw


def test_blocked_bids_sort_first_and_show_their_blockers(client):
    """Dec 26: a bid with an open blocker goes to the top of Readiness, ahead of
    sooner deadlines, and lists what blocks it."""
    from scanner.db import contract_blockers
    add_lead("b1", label="bid", hours=30)
    add_lead("b2", label="bid", hours=300)
    with engine.begin() as conn:
        conn.execute(insert(contract_blockers).values(notice_id="b2", text="No USAC SPIN", owner="Julio",
                                                      raised_by="t", raised_at=utcnow()))
    items = client.get("/api/opportunities/readiness", headers=OWNER).json()["items"]
    ids = [i["notice_id"] for i in items]
    assert ids.index("b2") < ids.index("b1")
    assert next(i for i in items if i["notice_id"] == "b2")["open_blockers"] == ["No USAC SPIN"]
    assert next(i for i in items if i["notice_id"] == "b1")["open_blockers"] == []
