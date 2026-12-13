"""Scan health and SAM API key hygiene (Gap 6).

Covers the call counters (keyed + keyless), the key's state after 429/401/403,
the per-run and per-day keyed budget, the "SCAN INCOMPLETE" warning, what
/system shows, the SAM file info, awarded notices that keep their old type,
and the screened-out tallies. No test reaches SAM.gov or uses a real key.
"""
import csv
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, text

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import documents, health, ingest, samcalls, scoring
from scanner.config import load_profiles, settings
from scanner.db import (
    api_call_counts, api_key_state, engine, init_db, metadata, opportunities, runs, scores,
)

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
FAKE_KEY = "test-not-a-real-key"
NOON = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(settings, "sam_api_key", FAKE_KEY)
    monkeypatch.setattr(settings, "sam_api_daily_calls", 10)
    monkeypatch.setattr(ingest.time, "sleep", lambda s: None)


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}

    def json(self):
        return self._body


class FakeClient:
    """Stands in for httpx.Client; answers from a list and records the params."""

    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, *a, **k):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None):
        self.calls.append(dict(params or {}))
        return self.answers.pop(0)


def page(n, total):
    return Resp(200, {"totalRecords": total, "opportunitiesData": [
        {"noticeId": f"api-{i}", "title": "Something", "type": "Solicitation",
         "typeOfSetAside": "SDVOSBC", "postedDate": "2026-12-02"} for i in range(n)]})


# ------------------------------------------------------------- counters ---

def test_counter_persists_calls_and_failures_per_day():
    c = samcalls.CallCounter(samcalls.KEYLESS)
    c.record("resources", now=NOON)
    c.record("resources", ok=False, now=NOON)
    c.record("download", now=NOON)
    with pytest.raises(ValueError):
        with c.call("detail", now=NOON):
            raise ValueError("boom")
    assert c.stats() == {"calls": {"resources": 2, "download": 1, "detail": 1},
                         "failures": {"resources": 1, "detail": 1}, "total": 4, "failed": 2}
    # a second counter (another run) adds to the same day's totals
    samcalls.CallCounter(samcalls.KEYLESS).record("resources", now=NOON)
    u = samcalls.usage("2026-12-02")[samcalls.KEYLESS]
    assert u["resources"] == {"calls": 3, "failures": 1}
    assert u["detail"] == {"calls": 1, "failures": 1}
    assert samcalls.calls_today(samcalls.KEYLESS, NOON) == 5
    # the next UTC day starts from zero
    assert samcalls.calls_today(samcalls.KEYLESS, NOON + timedelta(days=1)) == 0


def test_documents_count_keyless_calls(monkeypatch):
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id="n1", title="Carpet", version=1, content_hash="h", first_seen_at=NOON))
    monkeypatch.setattr(documents, "list_resources", lambda client, nid: [
        {"resourceId": "r1", "name": "sow.txt", "type": "file", "size": 10, "mimeType": "text/plain"},
        {"resourceId": "r2", "name": "drawings.txt", "type": "file", "size": 10, "mimeType": "text/plain"}])
    calls = []

    def download(client, rid):
        calls.append(rid)
        if rid == "r2":
            raise RuntimeError("HTTP 500")
        return b"Remove carpet and install carpet tile. " * 10
    monkeypatch.setattr(documents, "_download", download)
    stats = documents.run(load_profiles(), client=object(), notice_ids=["n1"])
    assert stats["keyless"]["calls"] == {"resources": 1, "download": 2}
    assert stats["keyless"]["failures"] == {"download": 1}
    today = samcalls.usage()[samcalls.KEYLESS]
    assert today["download"] == {"calls": 2, "failures": 1}


# ------------------------------------------------------------ key state ---

def test_429_blocks_until_retry_after_or_midnight(keyed):
    samcalls.record_key_response(429, {"Retry-After": "3600"}, now=NOON)
    st = samcalls.key_state()
    assert st["status"] == "throttled" and st["blocked_until"] == NOON + timedelta(hours=1)
    assert samcalls.key_block(NOON + timedelta(minutes=30))[0] == "throttled"
    assert samcalls.key_block(NOON + timedelta(minutes=61)) is None
    # retry does not lift a 429
    assert samcalls.key_block(NOON, retry=True)[0] == "throttled"
    samcalls.record_key_response(429, {}, now=NOON)
    assert samcalls.key_state()["blocked_until"] == datetime(2026, 12, 3, tzinfo=timezone.utc)


def test_401_halts_for_the_utc_day_unless_retried(keyed):
    samcalls.record_key_response(401, now=NOON)
    kind, why = samcalls.key_block(NOON + timedelta(hours=11))
    assert kind == "invalid" and "HTTP 401" in why and "2026-12-03 00:00 UTC" in why
    assert samcalls.key_block(NOON, retry=True) is None
    assert samcalls.key_block(datetime(2026, 12, 3, 0, 1, tzinfo=timezone.utc)) is None
    samcalls.record_key_response(200, now=NOON)
    assert samcalls.key_state()["status"] == "ok" and samcalls.key_block(NOON) is None


def test_other_errors_leave_the_key_state_alone(keyed):
    samcalls.record_key_response(200, now=NOON)
    samcalls.record_key_response(500, now=NOON)
    samcalls.record_key_response(400, now=NOON)
    assert samcalls.key_state()["status"] == "ok"


def test_ingest_api_skips_while_key_invalid_and_retry_flag_overrides(keyed, monkeypatch):
    samcalls.record_key_response(403)
    out = ingest.ingest_api()
    assert out["skip_kind"] == "invalid" and "HTTP 403" in out["skipped"]
    fake = FakeClient([page(3, 3)])
    monkeypatch.setattr(ingest.httpx, "Client", fake)
    out = ingest.ingest_api(retry_key=True)
    assert out["requests"] == 1 and out["outcome"] == "ok"
    assert samcalls.key_state()["status"] == "ok"


# --------------------------------------------------------- keyed budget ---

def test_ingest_api_uses_spec_params_and_at_most_two_calls(keyed, monkeypatch):
    fake = FakeClient([page(1000, 3500), page(1000, 3500), page(1000, 3500)])
    monkeypatch.setattr(ingest.httpx, "Client", fake)
    out = ingest.ingest_api()
    assert out["requests"] == 2 and len(fake.calls) == 2
    p = fake.calls[0]
    assert p["ptype"] == "o,k,p,r" and p["limit"] == 1000
    assert p["postedFrom"] == p["postedTo"]          # today only
    assert "ncode" not in p and "naics" not in p      # broad: filtered locally
    assert [c["offset"] for c in fake.calls] == [0, 1]
    assert samcalls.calls_today(samcalls.KEYED) == 2
    assert out["calls"]["calls"] == {"search": 2}
    assert FAKE_KEY not in str(out)


def test_budget_counts_local_calls_and_respects_key_cap(keyed, monkeypatch):
    monkeypatch.setattr(settings, "sam_api_daily_calls", 50)
    monkeypatch.setattr(settings, "sam_api_key_daily_cap", 10)
    for _ in range(9):
        samcalls.CallCounter(samcalls.KEYED).record("search")
    b = ingest.api_budget()
    assert b["limit"] == 10 and b["used"] == 9 and b["left"] == 1
    fake = FakeClient([page(1000, 5000), page(1000, 5000)])
    monkeypatch.setattr(ingest.httpx, "Client", fake)
    monkeypatch.setattr(ingest, "api_budget", lambda: {**b, "last_call": None})
    assert ingest.ingest_api()["requests"] == 1        # only what's left today
    samcalls.CallCounter(samcalls.KEYED).record("description")
    monkeypatch.undo()
    monkeypatch.setattr(settings, "sam_api_key", FAKE_KEY)
    monkeypatch.setattr(settings, "sam_api_daily_calls", 50)
    out = ingest.ingest_api()
    assert out["skip_kind"] == "allowance" and "allowance used (11/10)" in out["skipped"]


def test_ingest_api_stops_on_429_without_raising(keyed, monkeypatch):
    fake = FakeClient([Resp(429, headers={"Retry-After": "120"})])
    monkeypatch.setattr(ingest.httpx, "Client", fake)
    out = ingest.ingest_api()
    assert out["outcome"] == "rate_limited" and out["requests"] == 1
    assert samcalls.key_state()["status"] == "throttled"
    assert ingest.ingest_api()["skip_kind"] == "throttled"
    with engine.connect() as conn:
        assert conn.execute(select(runs.c.status).where(runs.c.job == "ingest_api")).scalar() == "rate_limited"


def test_ingest_api_stops_on_401(keyed, monkeypatch):
    fake = FakeClient([Resp(401), page(10, 10)])
    monkeypatch.setattr(ingest.httpx, "Client", fake)
    out = ingest.ingest_api()
    assert out["outcome"] == "key_invalid" and len(fake.calls) == 1
    assert samcalls.key_status()["status"] == "invalid"


def test_fetch_description_is_counted_and_respects_block(keyed, monkeypatch):
    got = []
    monkeypatch.setattr(ingest.httpx, "get", lambda url, params, timeout: got.append(1) or Resp(
        200, {"description": "Scope"}))
    assert ingest.fetch_description("n", "https://api.sam.gov/desc") == "Scope"
    assert samcalls.usage()[samcalls.KEYED]["description"]["calls"] == 1
    samcalls.record_key_response(401)
    assert ingest.fetch_description("n", "https://api.sam.gov/desc") is None
    assert len(got) == 1


# -------------------------------------------------------------- warning ---

def test_scan_incomplete_warning_texts(keyed, monkeypatch):
    def warn():
        return samcalls.key_status()["warning"]
    assert warn() is None
    samcalls.record_key_response(401)
    assert warn().startswith("SCAN INCOMPLETE: same-day keyed search skipped — key invalid (HTTP 401)")
    assert warn().endswith("; postings arrive with next CSV")
    samcalls.record_key_response(429, {"Retry-After": "60"})
    assert "key throttled until" in warn()
    samcalls.record_key_response(200)
    monkeypatch.setattr(settings, "sam_api_daily_calls", 0)
    assert "keyed search turned off" in warn()
    monkeypatch.setattr(settings, "sam_api_daily_calls", 2)
    for _ in range(2):
        samcalls.CallCounter(samcalls.KEYED).record("search")
    assert "today's allowance used (2/2)" in warn()
    monkeypatch.setattr(settings, "sam_api_key", "")
    assert "key not set" in warn()


# ------------------------------------------------------- CSV and awards ---

CSV_COLS = ["NoticeId", "Title", "Sol#", "Department/Ind.Agency", "PostedDate", "Type", "BaseType",
            "SetASideCode", "ResponseDeadLine", "NaicsCode", "PopState", "Active", "AwardDate", "Description"]


def _csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_COLS)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in CSV_COLS})


def _row(nid, posted, **kw):
    base = {"NoticeId": nid, "Title": "Replace Flooring in Building 10", "Sol#": "36C24726Q0001",
            "Department/Ind.Agency": "VETERANS AFFAIRS, DEPARTMENT OF", "PostedDate": posted,
            "Type": "Solicitation", "BaseType": "Solicitation", "SetASideCode": "SDVOSBC",
            "ResponseDeadLine": (datetime.now(timezone.utc) + timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "NaicsCode": "238330", "PopState": "GA", "Active": "Yes"}
    base.update(kw)
    return base


def test_bulk_records_csv_info_and_folds_versions_in_any_order(tmp_path):
    # amendment listed BEFORE the original: still one record, the newest posting wins
    p = tmp_path / "ContractOpportunitiesFullCSV.csv"
    _csv(p, [_row("amend-2", "2026-11-30 10:00:00-05", Description="Amendment 0001"),
             _row("orig-1", "2026-11-20 10:00:00-05", Description="Original")])
    stats = ingest.ingest_bulk(local_file=p)
    info = stats["csv"]
    assert info["rows"] == 2 and info["size_bytes"] == p.stat().st_size
    assert info["newest_posted_at"].startswith("2026-11-30")
    assert info["date"]                                   # file time for a local file
    assert stats["versions_folded"] == 1
    with engine.connect() as conn:
        rows = conn.execute(select(opportunities)).all()
    assert len(rows) == 1 and rows[0].sam_notice_id == "amend-2"
    s = health.scan_health()
    assert s["csv"]["rows"] == 2


def test_award_date_is_stored_quietly_and_rejects_the_notice(tmp_path):
    p = tmp_path / "a.csv"
    # One deadline for both ingests: it is hashed, so a second boundary between two
    # _row() calls (slow CI runner) would bump the version and fail the check below.
    due = (datetime.now(timezone.utc) + timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    _csv(p, [_row("n1", "2026-11-20 10:00:00-05", ResponseDeadLine=due)])
    ingest.ingest_bulk(local_file=p)
    with engine.connect() as conn:
        v1 = conn.execute(select(opportunities.c.version, opportunities.c.award_date)).first()
    assert v1.award_date is None
    _csv(p, [_row("n1", "2026-11-20 10:00:00-05", ResponseDeadLine=due, AwardDate="2026-11-28")])
    ingest.ingest_bulk(local_file=p, force=True)
    with engine.connect() as conn:
        v2 = conn.execute(select(opportunities.c.version, opportunities.c.award_date)).first()
    assert v2.award_date is not None and v2.version == v1.version   # no new version / alert
    scoring.score_all(load_profiles())
    with engine.connect() as conn:
        s = conn.execute(select(scores.c.rejected_by, scores.c.reasons)).first()
    assert s.rejected_by == "awarded"
    assert any("already awarded" in r for r in s.reasons)


# -------------------------------------------------------------- tallies ---

def _score(nid, rejected_by=None, lane=None, pursuit="bid", deadline=True):
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=nid, title=nid, version=1, content_hash="h", first_seen_at=NOON,
            response_deadline=NOON + timedelta(days=9) if deadline else None))
        conn.execute(insert(scores).values(
            notice_id=nid, profile_id="pardo-digital", score=10, bucket="maybe", rejected_by=rejected_by,
            lane=lane, pursuit=pursuit, reasons=[], profile_hash="x", scored_at=NOON))


def test_tallies_by_lane_and_screen_reason():
    _score("a", lane="A")
    _score("b", lane="A", deadline=False)
    _score("c", lane="B", pursuit="capture", deadline=False)
    for i, r in enumerate(["deadline_passed", "deadline_passed", "notice_type", "awarded", "inactive",
                           "deadline_too_close", "not_flooring", "geography", "overseas"]):
        _score(f"r{i}", rejected_by=r)
    t = health.tallies("pardo-digital")
    assert t["kept_by_lane"] == {"A": 2, "B": 1} and t["kept"] == 3
    assert t["screened_out"] == {"EXPIRED": 2, "TYPE": 3, "OLD_OR_SHORT": 1, "NOT_FLOORING": 1,
                                 "GEOGRAPHY": 1, "OVERSEAS": 1}
    assert t["screened_total"] == 9
    assert t["no_deadline"] == 1           # bid notices only; capture "c" isn't counted


# ------------------------------------------------------------- /system ---

def test_system_shows_scan_health_without_the_key(keyed):
    samcalls.CallCounter(samcalls.KEYED).record("search")
    samcalls.CallCounter(samcalls.KEYLESS).record("download")
    samcalls.record_key_response(429, {"Retry-After": "600"})
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(notice_id="u", title="u", version=1, content_hash="h",
                                                  first_seen_at=NOON, amendment_status="UNKNOWN"))
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        r = c.get("/system", headers=BOT)
        st = c.get("/settings", headers=BOT).json()
    s = r.json()
    assert FAKE_KEY not in r.text
    k = s["sam_key"]
    assert k["key_set"] is True and k["status"] == "throttled" and k["calls_used_today"] == 1
    assert k["cap"] == 10 and k["blocked_until"]
    assert s["keyed_calls"]["search"]["calls"] == 1
    assert s["keyless_calls"]["today"]["download"]["calls"] == 1
    assert s["amendment_unknown"] == 1
    assert s["scan_warnings"] and s["scan_warnings"][0].startswith("SCAN INCOMPLETE")
    assert "tallies" in s and "csv" in s
    sam = st["system"]["sam_api"]
    assert sam["status"] == "throttled" and sam["key_daily_cap"] == 10 and FAKE_KEY not in str(st)


def test_invalid_key_is_a_health_problem(keyed):
    samcalls.record_key_response(403)
    problems = health.evaluate()
    assert "sam_key" in problems and "HTTP 403" in problems["sam_key"]
    assert FAKE_KEY not in problems["sam_key"]
    assert health.title("sam_key") == "SAM.gov API key rejected"


# ------------------------------------------------------- schema upgrade ---

def test_schema_upgrade_adds_columns_and_tables():
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_opportunities_amendment_status"))
        conn.execute(text("ALTER TABLE opportunities DROP COLUMN amendment_status"))
        conn.execute(text("ALTER TABLE opportunities DROP COLUMN award_date"))
    api_call_counts.drop(engine)
    api_key_state.drop(engine)
    init_db()                     # what api/worker run at startup: create_all + ensure_schema
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(notice_id="x", title="x", version=1, content_hash="h",
                                                  first_seen_at=NOON, award_date=NOON,
                                                  amendment_status="UNKNOWN"))
    samcalls.CallCounter(samcalls.KEYED).record("search")
    samcalls.record_key_response(200)
    assert samcalls.key_state()["status"] == "ok"
