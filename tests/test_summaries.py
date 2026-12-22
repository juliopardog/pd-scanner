"""Plain-English summaries: candidates, storage, refresh on amendment, API.
Claude is faked; nothing leaves the machine."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import cycle, documents, ingest, notify, scoring, summaries
from scanner.config import load_profiles, settings
from scanner.db import engine, metadata, notice_summaries

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
NOW = datetime.now(timezone.utc)
SOW = "Remove existing carpet and install luxury vinyl plank flooring in 4,200 square feet of Building 4. " * 10

GOOD = summaries.Summary(
    one_sentence="They want old carpet ripped out and vinyl plank floors put in at a VA building in Atlanta.",
    the_job=["Remove about 4,200 sq ft of carpet", "Install luxury vinyl plank"],
    where="Atlanta VA Medical Center, Building 4", when="Bids due in 20 days", how_big="About 4,200 square feet",
    who_can_bid="Service-disabled veteran-owned small businesses only", what_to_send=["Price", "Past jobs"],
    watch_out=["Site visit required"], fit_for_pardo="Yes: this is a straight flooring job in Georgia.",
    jargon=[summaries.Term(term="LVP", meaning="Luxury vinyl plank, vinyl flooring that looks like wood.")],
    line_items=[], brand_or_equal="not stated", sourcing_clauses=[], delivery="not stated", warranty="not stated",
    blockers=summaries.Blockers(clearance_required=False, clearance_quote="", restricted_vehicle="",
                                locked_channel=False, locked_channel_quote="", bonding_required=False,
                                taa_required=False, section_889=False),
)


class FakeClaude:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail
        self.messages = SimpleNamespace(parse=self.parse)

    def parse(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise RuntimeError("overloaded")
        return SimpleNamespace(parsed_output=GOOD, stop_reason="end_turn", model=kw["model"],
                               usage=SimpleNamespace(input_tokens=12000, output_tokens=600))


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    monkeypatch.setattr(settings, "anthropic_api_key", "test-anthropic-key")
    yield


def notice(nid="f1", **kw):
    row = {
        "notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": "Replace Flooring in Building 10",
        "department": "VA", "subtier": None, "office": "Atlanta VAMC", "posted_at": NOW - timedelta(days=1),
        "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB",
        "response_deadline": NOW + timedelta(days=20), "naics": "238330", "psc": "Z2DA",
        "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None, "office_state": "GA", "active": "Yes",
        "contact_name": None, "contact_email": None, "contact_phone": None,
        "link": f"https://sam.gov/opp/{nid}/view", "description": "See attached.", "source": "bulk_csv",
    }
    row.update(kw)
    return row


def seed_and_read(monkeypatch, *rows, text=SOW):
    ingest.upsert([dict(r) for r in rows], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())
    monkeypatch.setattr(documents, "list_resources", lambda _c, nid: [
        {"resourceId": f"{nid}-r0", "name": "SOW.txt", "type": "file", "size": 10,
         "postedDate": "2026-11-20T10:00:00Z", "accessLevel": "public"}])
    monkeypatch.setattr(documents, "_download", lambda _c, rid: text.encode())
    documents.run(load_profiles())


def test_skipped_without_key(monkeypatch):
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    assert summaries.run(load_profiles()) == {"skipped": "no ANTHROPIC_API_KEY"}


def test_writes_summary_for_matches_with_documents(monkeypatch):
    seed_and_read(monkeypatch, notice("f1"))
    fake = FakeClaude()
    stats = summaries.run(load_profiles(), client=fake)
    assert stats["written"] == 1 and stats["errors"] == 0 and stats["cost_usd"] > 0
    call = fake.calls[0]
    assert call["model"] == settings.summary_model and call["output_format"] is summaries.Summary
    content = call["messages"][0]["content"]
    assert "4,200 square feet" in content and "TITLE: Replace Flooring" in content
    s = summaries.get("f1")
    assert s["summary"]["one_sentence"].startswith("They want old carpet") and s["error"] is None
    assert summaries.candidates(load_profiles()) == []          # up to date: not redone


def test_redone_after_amendment(monkeypatch):
    seed_and_read(monkeypatch, notice("f1"))
    summaries.run(load_profiles(), client=FakeClaude())
    ingest.upsert([notice("f1", response_deadline=NOW + timedelta(days=40))], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    assert summaries.candidates(load_profiles()) == []          # waits for v2 documents
    documents.run(load_profiles())
    assert summaries.candidates(load_profiles()) == ["f1"]


def test_rejects_are_not_summarized_automatically(monkeypatch):
    seed_and_read(monkeypatch, notice("x", set_aside_code="SBA", naics="111111", psc="R999",
                                      title="Janitorial services", description="Cleaning."))
    assert summaries.candidates(load_profiles()) == []


def test_errors_stored_and_retried(monkeypatch):
    seed_and_read(monkeypatch, notice("f1"))
    stats = summaries.run(load_profiles(), client=FakeClaude(fail=True))
    assert stats["errors"] == 1 and "overloaded" in summaries.get("f1")["error"]
    assert summaries.candidates(load_profiles()) == ["f1"]


def test_cycle_survives_summary_failure(monkeypatch):
    monkeypatch.setattr(ingest, "ingest_bulk", lambda: {"skipped": "x"})
    monkeypatch.setattr(ingest, "ingest_api", lambda: {})
    monkeypatch.setattr(notify, "run", lambda p, digest, dry_run: {"ok": True})

    def boom(_p):
        raise RuntimeError("claude down")
    monkeypatch.setattr(summaries, "run", boom)
    out = cycle.run_cycle(trigger="test")
    assert out["summaries"].startswith("error: RuntimeError") and out["notify"] == {"ok": True}


def test_api_detail_and_on_demand(monkeypatch):
    seed_and_read(monkeypatch, notice("f1"))
    fake = FakeClaude()
    monkeypatch.setattr(summaries, "_client", lambda: fake)
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        d = c.get("/opportunities/f1", headers=BOT).json()
        assert d["summary"] == {"enabled": True, "item": None}
        r = c.post("/opportunities/f1/summary", headers=BOT)
        assert r.status_code == 200 and r.json()["item"]["summary"]["where"].startswith("Atlanta")
        assert c.get("/opportunities/f1/summary", headers=BOT).json()["item"]["model"] == settings.summary_model
        assert c.post("/opportunities/nope/summary", headers=BOT).status_code == 404
        assert c.post("/opportunities/f1/summary").status_code == 401
        monkeypatch.setattr(settings, "anthropic_api_key", "")
        assert c.post("/opportunities/f1/summary", headers=BOT).status_code == 503


def test_prompt_asks_for_exact_key_personnel_requirements():
    assert "key personnel" in summaries.SYSTEM and "years of experience" in summaries.SYSTEM
    desc = summaries.Summary.model_json_schema()["properties"]["who_can_bid"]["description"]
    assert "key personnel" in desc and "certifications" in desc


def test_finalist_blocker_from_the_summary_rejects_on_the_next_rescore(monkeypatch):
    """Dec 22 finalist check: Claude reads the files of a top match; a stated
    clearance rejects the bid on the next scoring pass of the same cycle."""
    blocked = GOOD.model_copy(update={"blockers": summaries.Blockers(
        clearance_required=True, clearance_quote="Contractor must hold a SECRET facility clearance.",
        restricted_vehicle="", locked_channel=False, locked_channel_quote="", bonding_required=False,
        taa_required=True, section_889=False)})
    seed_and_read(monkeypatch, notice("f1"))
    fake = FakeClaude()
    fake.parse = lambda **kw: SimpleNamespace(parsed_output=blocked, stop_reason="end_turn", model=kw["model"],
                                              usage=SimpleNamespace(input_tokens=100, output_tokens=50))
    fake.messages = SimpleNamespace(parse=fake.parse)
    assert summaries.run(load_profiles(), client=fake)["written"] == 1
    from scanner.db import scores
    with engine.connect() as conn:
        assert conn.execute(select(scores.c.profile_hash)).scalar() == "stale"
    scoring.score_all(load_profiles())
    with engine.connect() as conn:
        row = conn.execute(select(scores.c.bucket, scores.c.rejected_by, scores.c.flags)).one()
    assert row.rejected_by == "finalist" and row.bucket == "not_useful"
    assert "FINALIST_BLOCKER" in row.flags and "FINALIST_NOTE" in row.flags


def test_summary_prompt_knows_the_hardware_line():
    assert "hardware and" in summaries.SYSTEM and "TD SYNNEX" in summaries.SYSTEM
    assert {"line_items", "brand_or_equal", "sourcing_clauses", "delivery", "warranty", "blockers"} \
        <= set(summaries.Summary.model_fields)
