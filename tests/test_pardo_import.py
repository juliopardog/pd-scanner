"""pardo.db importer: dry run by default, idempotent, never deletes, never sets
Julio's status. The fixture is built from pardo.db's real schema."""
import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import func, select

from scanner import ingest, pardo_import, scoring
from scanner.config import load_profiles
from scanner.db import (
    bid_facts, engine, feedback, import_log, market_awards, metadata, opportunities, status_proposals,
)

SCHEMA = Path(__file__).parent / "fixtures" / "pardo_schema.sql"
NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


def sam_notice(nid, sol):
    return {
        "notice_id": nid, "solicitation_number": sol, "title": "Carpet Replacement at USCG Air Station",
        "department": "DHS", "subtier": "USCG", "office": "Base Miami Beach",
        "posted_at": NOW - timedelta(days=3), "type": "Solicitation", "base_type": "Solicitation",
        "set_aside_code": "SBA", "set_aside": "Total Small Business", "response_deadline": NOW + timedelta(days=8),
        "naics": "238330", "psc": "Z2DA", "pop_city": "Clearwater", "pop_state": "FL", "pop_zip": None,
        "office_state": "FL", "active": "Yes", "contact_name": None, "contact_email": None, "contact_phone": None,
        "link": f"https://sam.gov/opp/{nid}/view", "description": "Remove carpet, install carpet tile.",
        "source": "bulk_csv",
    }


def make_pardo(path: Path) -> Path:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA.read_text(encoding="utf-8"))
    db.executemany(
        "INSERT INTO opportunities (id, solicitation_number, title, agency, official_url, opp_type, naics, lane, "
        "status, gate_result, gate_notes, major_risks, est_revenue, est_cost, est_margin, required_docs, "
        "next_action, owner, due_datetime, contract_structure, est_value) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            # Same solicitation as our SAM notice, written differently (case, dashes, spaces).
            (1, "20150pr270000020", "Carpet Replacement Clearwater", "USCG", "https://sam.gov/opp/sam1/view",
             "Solicitation", "238330", "A", "BID_APPROVED", "PASS", "flooring dominates",
             "Weekend-only work; 45-day window", 52000, 38000, 0.27, "SF1449, price schedule",
             "Get Moe's crew dates", "bid_desk", "2026-12-18T14:00:00-05:00", "FFP", 45000),
            # IT lead we do not have; pardo.db says no-bid, but nobody checked awards.
            (2, "W911S2-27-Q-0099", "Cloud phone licenses", "Army", "https://sam.gov/opp/x2/view",
             "Solicitation", "541519", "B", "NO_BID", "FAIL", "assumed large-vendor only",
             None, None, None, None, None, None, "opportunity_desk", "2027-01-14T14:00:00-05:00", None, None),
            # Resell lead with award history in pardo.db: its no-bid proposal is allowed.
            (3, "36C24927Q0059", "Air curtains brand name", "VA", "https://sam.gov/opp/x3/view",
             "Solicitation", "423740", "C", "NO_BID", "FAIL", "OEM sells direct",
             None, None, None, None, None, None, "capture", "2026-12-18T16:00:00-05:00", None, None),
        ])
    db.executemany("INSERT INTO opportunity_history (id, opp_id, field, old_value, new_value, changed_by, reason, ts) "
                   "VALUES (?,?,?,?,?,?,?,?)",
                   [(1, 1, "status", "QUALIFIED", "BID_APPROVED", "julio", "approved at $53K", "2026-12-09T22:09:00Z"),
                    (2, 1, "due_datetime", "2026-12-10", "2026-12-14", "command", "amendment 0002", "2026-12-09T22:33:00Z")])
    db.execute("INSERT INTO rejections (id, opp_id, reason_code, note, rejected_by) VALUES "
               "(1, 2, 'BRAND_NAME_NO_ACCESS', 'no reseller agreement', 'opportunity_desk')")
    db.executemany(
        "INSERT INTO awards (id, award_key, piid, agency, naics, winner_name, amount, award_date, set_aside, "
        "number_of_offers, opp_id, notice_id, source_url) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(1, "CONT_AWD_A1", "A1", "VA", "423740", "Small Supply LLC", 18000, "2025-09-01", "SBA", 3, 3, None,
          "https://usaspending.gov/award/A1"),
         (2, "CONT_AWD_A2", "A2", "VA", "423740", "Tiny Vets Inc", 22000, "2024-08-15", "SDVOSBC", 2, 3, None, None),
         (3, "CONT_AWD_X9", "X9", "DOD", "541519", "Other Co", 90000, "2025-01-01", None, None, None, None, None)])
    db.commit()
    db.close()
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def count(table) -> int:
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(table)).scalar()


def test_dry_run_reports_and_writes_nothing(tmp_path):
    ingest.upsert([sam_notice("sam1", "20150PR270000020")], {"SBA"})
    scoring.score_all(load_profiles())
    src = make_pardo(tmp_path / "pardo.db")
    before = digest(src)
    r = pardo_import.run(src)
    assert r["mode"] == "dry-run" and "nothing was written" in r["note"]
    assert (r["opportunities"], r["matched"], r["new_leads"], r["awards_added"]) == (3, 1, 2, 3)
    assert r["facts_added"] > 0 and r["history_facts"] == 2
    for t in (bid_facts, market_awards, status_proposals, import_log):
        assert count(t) == 0
    assert count(opportunities) == 1
    assert digest(src) == before                       # pardo.db is opened read-only


def test_apply_merges_attributes_and_respects_the_status_lock(tmp_path):
    ingest.upsert([sam_notice("sam1", "20150PR270000020")], {"SBA"})
    scoring.score_all(load_profiles())
    src = make_pardo(tmp_path / "pardo.db")
    r = pardo_import.run(src, apply=True)
    assert r["matched"] == 1 and r["new_leads"] == 2
    with engine.connect() as conn:
        facts = conn.execute(select(bid_facts.c.notice_id, bid_facts.c.author, bid_facts.c.kind,
                                    bid_facts.c.summary)).all()
        leads = dict(conn.execute(select(opportunities.c.solicitation_number, opportunities.c.notice_id)
                                  .where(opportunities.c.source == "pardo")).all())
        props = {(p.notice_id, p.status) for p in conn.execute(select(status_proposals))}
        assert conn.execute(select(feedback)).all() == []          # never Julio's status
        linked = conn.execute(select(market_awards.c.notice_id, func.count()).group_by(market_awards.c.notice_id)).all()
    it, resell = leads["W911S2-27-Q-0099"], leads["36C24927Q0059"]
    risk = [f for f in facts if f.notice_id == "sam1" and f.kind == "risk"][0]
    assert risk.author == "pardo.db/bid_desk" and "Weekend-only" in risk.summary
    assert any(f.kind == "price" and "margin 27%" in f.summary for f in facts)
    hist = [f for f in facts if f.kind == "history"]
    assert {f.author for f in hist} == {"pardo.db/julio", "pardo.db/command"}
    assert any(f.notice_id == it and "BRAND_NAME_NO_ACCESS" in f.summary for f in facts)
    award = [f for f in facts if f.kind == "award_history"]
    assert len(award) == 1 and award[0].notice_id == resell and "Small Supply LLC" in award[0].summary
    assert dict(linked) == {resell: 2, None: 1}
    # Proposals for Julio: bid on sam1, no-bid on the resell lead (award history exists);
    # the IT no-bid is refused because nobody checked who won before.
    assert props == {("sam1", "bid"), (resell, "no_bid")}
    assert [x["notice_id"] for x in r["proposals_refused"]] == [it]
    assert "award_history" in r["proposals_refused"][0]["why"]


def test_second_run_adds_nothing_and_a_change_supersedes(tmp_path):
    src = make_pardo(tmp_path / "pardo.db")
    pardo_import.run(src, apply=True)
    n_facts = count(bid_facts)
    again = pardo_import.run(src, apply=True)
    assert (again["facts_added"], again["history_facts"], again["awards_added"], again["new_leads"],
            again["proposals_added"]) == (0, 0, 0, 0, 0)
    assert count(bid_facts) == n_facts
    db = sqlite3.connect(src)
    db.execute("UPDATE opportunities SET major_risks = 'Weekend-only work; bond now required' WHERE id = 1")
    db.commit()
    db.close()
    third = pardo_import.run(src, apply=True)
    assert third["facts_added"] == 1 and third["facts_superseded"] == 1
    with engine.connect() as conn:
        risks = conn.execute(select(bid_facts.c.summary, bid_facts.c.superseded_by_id)
                             .where(bid_facts.c.kind == "risk").order_by(bid_facts.c.id)).all()
    assert risks[0].superseded_by_id is not None and risks[1].summary.endswith("bond now required")
    assert count(bid_facts) == n_facts + 1               # nothing deleted


def test_not_a_pardo_db_is_refused(tmp_path):
    p = tmp_path / "other.db"
    sqlite3.connect(p).execute("CREATE TABLE x (id INTEGER)").connection.close()
    with pytest.raises(SystemExit):
        pardo_import.run(p)
