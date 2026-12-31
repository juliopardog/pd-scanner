"""SAM.gov deadlines typed with the wrong year (scanner/effective_deadline.py).

Clock-safe: the real notices' dates are only used where "now" is passed in or does
not matter. Everything that filters on the real clock uses offsets from utcnow().
"""
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, update

from conftest import BOT_TOKEN
from scanner import (
    api as api_mod, autoclose, backlog, bidrecord, deadlines, documents, effective_deadline as ed, gate, ingest,
    notify, readiness, scoring, send_approve, watcher, work_record,
)
from scanner.config import load_profiles
from scanner.db import (
    engine, feedback, metadata, notice_deadlines, notice_documents, notice_watch, opportunities, score_history,
    scores, utcnow,
)

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
PID = "pardo-digital"
PMS = "6a05d733a30842efa7fa316bc28c9e40"


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


POSTED, RAW, REAL = utc(2026, 12, 28, 15), utc(2026, 1, 8, 22), utc(2027, 1, 8, 22)


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        yield c


def typo(days=10):
    """(raw, real): a deadline `days` from now, and what SAM shows with last year typed."""
    real = (utcnow() + timedelta(days=days)).replace(microsecond=0)
    if (real.month, real.day) == (2, 29):
        real -= timedelta(days=1)
    return real.replace(year=real.year - 1), real


def add(nid, raw, posted, *, bucket="interested", rejected_by=None, label=None, **kw):
    now = utcnow()
    row = {"notice_id": nid, "sam_notice_id": nid, "solicitation_number": f"SOL-{nid[:20]}",
           "title": "Laptop computers", "department": "DEPT OF DEFENSE", "type": "Solicitation",
           "base_type": "Solicitation", "set_aside_code": "SDVOSBC", "naics": "334111", "pop_state": "GA",
           "active": "Yes", "source": "bulk_csv", "posted_at": posted, "response_deadline": raw, "version": 1,
           "alert_version": 1, "first_seen_at": now, "updated_at": now, **kw}
    with engine.begin() as c:
        c.execute(insert(opportunities).values(**row))
        c.execute(insert(scores).values(
            notice_id=nid, profile_id=PID, score=70, bucket=bucket, track="resell_supply", resolved_state="GA",
            location_basis="pop", reasons=["+30 NAICS"], rejected_by=rejected_by, notice_version=1,
            profile_hash=scoring.profile_hash(scoring.with_distributor_brands(load_profiles())[PID]),
            scored_at=now, lane="A", pursuit="bid", flags=[]))
        if label:
            c.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author="julio",
                                              created_at=now))
    return row


# ---------------------------------------------------------------- the rule

CASES = [
    # posted, raw, effective (None: not corrected)
    (POSTED, RAW, REAL),                                                       # the PMS notice
    (utc(2026, 12, 30), utc(2026, 1, 11, 20), utc(2027, 1, 11, 20)),           # SP4706-27-Q-0008
    (utc(2026, 12, 20), utc(2026, 6, 1), None),                                # award notice: +1y is 163 days out
    (utc(2026, 12, 20), utc(2025, 11, 1), None),                               # +1y is still before posting
    (utc(2026, 12, 20), utc(2025, 12, 20), None),                              # +1y is the posting instant itself
    (utc(2026, 12, 20), utc(2027, 1, 5), None),                                # an ordinary deadline
    (utc(2026, 12, 20), utc(2026, 12, 20), None),                              # due the instant it was posted
    (utc(2026, 10, 1, 12), utc(2026, 1, 29, 12), utc(2027, 1, 29, 12)),        # exactly 120 days
    (utc(2026, 10, 1, 12), utc(2026, 1, 29, 12, 1), None),                     # 120 days and 1 minute
    (utc(2026, 10, 1, 12, 0, 0, 5), utc(2026, 1, 29, 12, 0, 0, 5), utc(2027, 1, 29, 12, 0, 0, 5)),
    (utc(2026, 10, 1, 12, 0, 0, 5), utc(2026, 1, 29, 12, 0, 0, 6), None),
    (utc(2029, 1, 2), utc(2028, 2, 29, 17), utc(2029, 2, 28, 17)),             # Feb 29 has no match next year
    (utc(2027, 1, 10), RAW, None),                                             # award posted after the real deadline
    (None, RAW, None),
    (POSTED, None, None),
]


@pytest.mark.parametrize("posted,raw,want", CASES)
def test_the_rule(posted, raw, want):
    assert ed.effective(raw, posted) == ((want, True) if want else (raw, False))


def test_naive_values_and_a_second_pass():
    naive = ed.effective(RAW.replace(tzinfo=None), POSTED.replace(tzinfo=None))
    assert naive == (REAL, True)
    once = ed.apply({"response_deadline": RAW, "posted_at": POSTED})
    assert ed.apply(once) == once and once["raw_response_deadline"] == RAW
    assert ed.effective(REAL, POSTED) == (REAL, False)


def test_sql_matches_python():
    with engine.begin() as c:
        for i, (posted, raw, _) in enumerate(CASES):
            c.execute(insert(opportunities).values(notice_id=f"C{i}", posted_at=posted, response_deadline=raw,
                                                   title="t", version=1))
        got = {r.notice_id: r for r in c.execute(select(opportunities.c.notice_id, *ed.API_COLUMNS))}
        for i, (posted, raw, want) in enumerate(CASES):
            r = got[f"C{i}"]
            assert ed.as_utc(r.response_deadline) == (want or raw), i
            assert ed.as_utc(r.raw_response_deadline) == raw and r.deadline_year_corrected is bool(want), i
            if want:       # the filter compares instants exactly
                def hit(cond):
                    return c.execute(select(func.count()).select_from(opportunities).where(
                        opportunities.c.notice_id == f"C{i}", cond)).scalar()
                assert hit(ed.DUE >= want) == 1 and hit(ed.DUE > want) == 0


# ------------------------------------------------------- scoring and rescore

def test_score_notice_is_not_deadline_passed():
    opp = add(PMS, RAW, POSTED)
    p = load_profiles()[PID]
    s = scoring.score_notice(opp, p, now=utc(2026, 12, 31))
    assert s["rejected_by"] != "deadline_passed"
    assert any("deadline read as 2027-01-08" in r for r in s["reasons"])
    assert scoring.score_notice(opp, p, now=utc(2027, 1, 9))["rejected_by"] == "deadline_passed"
    award = {**opp, "posted_at": utc(2026, 12, 20), "response_deadline": utc(2026, 6, 1)}
    assert scoring.score_notice(award, p, now=utc(2026, 12, 31))["rejected_by"] == "deadline_passed"


def test_only_wrongly_expired_rows_are_rescored():
    raw, _ = typo()
    posted = utcnow() - timedelta(days=2)
    add("FIX", raw, posted, bucket="not_useful", rejected_by="deadline_passed", label="interested")
    with engine.begin() as c:
        c.execute(update(feedback).values(label="not_interested"))      # a label that does not force a rescore
        c.execute(insert(score_history).values(notice_id="FIX", profile_id=PID, notice_version=1, score=0,
                                               bucket="not_useful", scored_at=posted))
    add("OLD", utcnow() - timedelta(days=30), utcnow() - timedelta(days=60), bucket="not_useful",
        rejected_by="deadline_passed")
    raw_gone, _ = typo(-1)          # corrected, but the real deadline has passed too
    add("GONE", raw_gone, utcnow() - timedelta(days=20), bucket="not_useful", rejected_by="deadline_passed")
    add("OTHER", raw, posted, bucket="not_useful", rejected_by="notice_type")
    stats = scoring.score_all(load_profiles())[PID]
    assert stats["skipped"] == 3
    with engine.connect() as c:
        by = dict(c.execute(select(scores.c.notice_id, scores.c.rejected_by)).all())
        assert by["FIX"] != "deadline_passed" and by["OLD"] == by["GONE"] == "deadline_passed"
        assert c.execute(select(func.count()).select_from(feedback)).scalar() == 1
        assert c.execute(select(func.min(score_history.c.id))).scalar() == 1       # the old row is still there
        stored = c.execute(select(opportunities.c.response_deadline).where(opportunities.c.notice_id == "FIX"))
        assert ed.as_utc(stored.scalar()) == raw


def test_a_later_sam_sync_sees_no_change():
    raw, real = typo()
    posted = (utcnow() - timedelta(days=2)).replace(microsecond=0)
    row = {"notice_id": "S1", "title": "Laptops", "solicitation_number": "SYNC-0001", "department": "NAVY",
           "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": "SDVOSBC", "source": "bulk_csv",
           "posted_at": posted, "response_deadline": raw, "active": "Yes"}
    assert ingest.upsert([dict(row)], {"SDVOSBC"})["new"] == 1
    again = ingest.upsert([dict(row)], {"SDVOSBC"})
    assert (again["unchanged"], again["updated"]) == (1, 0)
    fixed = ingest.upsert([{**row, "response_deadline": real}], {"SDVOSBC"})     # SAM corrects it: an amendment
    assert fixed["updated"] == 1
    with engine.connect() as c:
        r = c.execute(select(*ed.API_COLUMNS)).one()
    assert ed.as_utc(r.response_deadline) == real and r.deadline_year_corrected is False


# --------------------------------------------------------------------- API

def test_pms_notice_on_the_api(client):
    add(PMS, RAW, POSTED, label="bid", solicitation_number="7571MN27R0001")
    body = client.get(f"/opportunities/{PMS}", headers=BOT).json()
    o = body["opportunity"]
    assert o["response_deadline"].startswith("2027-01-08T22:00:00")
    assert o["raw_response_deadline"].startswith("2026-01-08T22:00:00")
    assert o["deadline_year_corrected"] is True
    due = next(d for d in body["deadlines"]["active"] if d["kind"] == "DUE")
    assert due["at"].startswith("2027-01-08") and "SAM.gov says 2026-01-08" in due["note"]
    w = client.get(f"/opportunities/{PMS}/work-record", headers=BOT).json()
    w = w.get("item") or w.get("record") or w
    assert w["due_at"].startswith("2027-01-08T22:00") and w["due_et"].startswith("2027-01-08T17:00")
    assert w["deadline_year_corrected"] is True and w["raw_response_deadline"].startswith("2026-01-08")
    n = bidrecord.build_brief(PMS)["notice"]
    assert n["due"].startswith("2027-01-08") and n["deadline_year_corrected"] is True


def test_open_lists_keep_the_corrected_notice(client):
    raw, real = typo(5)
    add("T1", raw, utcnow() - timedelta(days=2), label="interested")
    add("AWARD", utcnow() - timedelta(days=200), utcnow() - timedelta(days=5))
    add("PLAIN", utcnow() + timedelta(days=3), utcnow() - timedelta(days=5))
    r = client.get("/opportunities", params={"open_only": True, "sort": "deadline"}, headers=BOT).json()
    assert [i["notice_id"] for i in r["items"]] == ["PLAIN", "T1"]
    plain, fixed = r["items"]
    assert fixed["deadline_year_corrected"] is True and plain["deadline_year_corrected"] is False
    assert datetime.fromisoformat(fixed["response_deadline"]) == real
    assert datetime.fromisoformat(fixed["raw_response_deadline"]) == raw
    assert plain["raw_response_deadline"] == plain["response_deadline"]
    soon = client.get("/opportunities", params={"due_within_days": 7}, headers=BOT).json()
    assert {i["notice_id"] for i in soon["items"]} == {"PLAIN", "T1"}


def test_the_rest_of_the_scanner_uses_the_effective_deadline():
    raw, real = typo(5)
    add("T1", raw, utcnow() - timedelta(days=2), label="bid")
    profiles = load_profiles()
    assert "T1" in {r["notice_id"] for r in backlog.unscoped(PID)}
    assert "T1" in deadlines.candidates(profiles) and "T1" in dict(gate.candidates(profiles))
    assert "T1" in {t["notice_id"] for t in watcher.tracked(profiles)}
    assert "T1" in {e[0] for e in documents.eligible(profiles)}
    assert autoclose.plan(PID)["close"] == []
    item = readiness.get_item("T1", PID)
    assert datetime.fromisoformat(item["response_deadline"]) == real and item["deadline_year_corrected"] is True
    with engine.connect() as c:
        row = notify._pending(c, PID, "email", ("interested",))[0]
    assert f"due {real:%Y-%m-%d} ({ed.NOTE})" in notify._line(row)
    sent = notify.payload(row, PID)
    assert datetime.fromisoformat(sent["response_deadline"]) == real and sent["deadline_year_corrected"] is True
    deadlines.sync(profiles, ["T1"])
    assert [a["threshold"] for a in deadlines.due_alerts(profiles) if a["deadline"]["kind"] == "DUE"] == ["7d"]
    with engine.connect() as c:
        class Draft:
            notice_id, ready_at, updated_at = "T1", utcnow(), utcnow()
        assert send_approve.notice_problem(c, Draft, utcnow()) != "the response deadline has passed"
    with engine.begin() as c:       # attachment text is not purged as if the bid closed a year ago
        c.execute(insert(notice_documents).values(notice_id="T1", resource_id="r", name="a.pdf", text="hello"))
    assert documents.purge_old() == 0


# ------------------------------------------------- manual date and watcher

def test_a_manual_deadline_wins():
    add(PMS, RAW, POSTED, label="bid")
    mine = utc(2027, 1, 6, 17)
    with engine.begin() as c:
        c.execute(insert(notice_watch).values(notice_id=PMS, manual_deadline=mine, manual_by="julio"))
    w = work_record.get(PMS)
    assert w["due_at"].startswith("2027-01-06") and w["due_source"] == "manual"
    assert w["deadline_year_corrected"] is False
    item = readiness.get_item(PMS, PID)
    assert item["response_deadline"].startswith("2027-01-06") and item["deadline_year_corrected"] is False
    deadlines.sync(load_profiles(), [PMS])
    with engine.connect() as c:
        act = c.execute(select(notice_deadlines).where(notice_deadlines.c.kind == "DUE",
                                                       notice_deadlines.c.active.is_(True))).one()
    assert ed.as_utc(act.at) == mine and act.source == "manual"


@pytest.mark.parametrize("seen,posted,want,corrected", [
    (RAW, POSTED, "2027-01-08", True),
    (utc(2026, 1, 15, 22), utc(2027, 1, 4), "2027-01-15", True),       # amended, still the wrong year
    (utc(2027, 1, 15, 22), utc(2027, 1, 4), "2027-01-15", False),      # amended and put right
])
def test_the_watchers_snapshot_is_corrected_too(seen, posted, want, corrected):
    add(PMS, RAW, POSTED)
    with engine.begin() as c:
        c.execute(insert(notice_watch).values(
            notice_id=PMS, last_ok_at=utcnow() + timedelta(minutes=1), deadline_confidence="HIGH",
            snapshot={"response_deadline": seen.isoformat(), "latest_posted": posted.isoformat()}))
    w = work_record.get(PMS)
    assert w["due_at"].startswith(want) and w["due_source"] == "watch"
    assert w["deadline_year_corrected"] is corrected
    assert datetime.fromisoformat(w["raw_response_deadline"]) == seen


# --------------------------------------------------------------- dashboard

@pytest.mark.skipif(not shutil.which("node"), reason="Node unavailable")
def test_due_shows_the_note():
    ui = (Path(__file__).parent.parent / "scanner/static/js/ui.js").as_uri()
    js = f"""
        globalThis.document ??= {{ addEventListener() {{}}, querySelector() {{}} }};
        globalThis.window ??= globalThis;
        const {{ due }} = await import({json.dumps(ui)});
        const at = new Date(Date.now() + 5 * 864e5).toISOString();
        console.log(JSON.stringify([true, false].map((v) => String(due(at, {{ of: {{ deadline_year_corrected: v }} }})))));
    """
    out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
    yes, no = json.loads(out.stdout)
    assert "year corrected from SAM" in yes and "year corrected" not in no


def test_work_record_precedence_over_the_corrected_notice_date():
    """Julio's date > work-record override > fact > the notice (year corrected).
    deadline_year_corrected is true only while the corrected notice date is shown."""
    from scanner.db import bid_facts
    add(PMS, RAW, POSTED, label="bid")
    w = work_record.get(PMS)
    assert w["due_at"].startswith("2027-01-08") and w["due_source"] == "sam"
    assert w["deadline_year_corrected"] is True and w["raw_response_deadline"].startswith("2026-01-08")

    with engine.begin() as c:
        c.execute(insert(bid_facts).values(notice_id=PMS, author="bidsculper", kind="requirement",
                                           summary="due: 2027-01-07T17:00:00-05:00", created_at=utcnow()))
    w = work_record.get(PMS)
    assert w["due_source"] == "fact" and w["due_at"].startswith("2027-01-07")
    assert w["deadline_year_corrected"] is False

    w = work_record.patch(PMS, {"due": utc(2027, 1, 9, 22)}, "bidsculper")
    assert w["due_source"] == "work_record" and w["due_at"].startswith("2027-01-09")
    assert w["deadline_year_corrected"] is False

    with engine.begin() as c:
        c.execute(insert(notice_watch).values(notice_id=PMS, manual_deadline=utc(2027, 1, 6, 22), manual_by="julio"))
    w = work_record.get(PMS)
    assert w["due_source"] == "manual" and w["due_at"].startswith("2027-01-06")
    assert w["deadline_year_corrected"] is False
    # the raw SAM value is still reported, and never rewritten
    assert w["raw_response_deadline"].startswith("2026-01-08")
    with engine.connect() as c:
        assert ed.as_utc(c.execute(select(opportunities.c.response_deadline)).scalar_one()) == RAW
