"""Dec 22 scanner fixes (PR 1): summaries redone for new instructions, ordered by
deadline, failure backoff; GPR / hand-added leads' own files reach Jev and the
summaries; Excel and CSV lead attachments; line-card boilerplate filter and
summary line items; SAM.gov allowance from the key's cap; new-rule rejects.
Nothing leaves the machine."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import attachments, config, ingest, jev, linecard, rejects, scoring, summaries
from scanner.config import load_profiles, settings
from scanner.db import (
    engine, jev_assessments, lead_attachments, metadata, notice_summaries, opportunities, scores,
)
from test_summaries import GOOD, FakeClaude, notice, seed_and_read

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    monkeypatch.setattr(settings, "anthropic_api_key", "test-anthropic-key")
    yield


# ------------------------------------------------------------- summaries ---

def test_summary_from_older_instructions_is_redone(monkeypatch):
    seed_and_read(monkeypatch, notice("f1"))
    summaries.run(load_profiles(), client=FakeClaude())
    assert summaries.get("f1")["prompt_hash"] == summaries.prompt_hash()
    assert summaries.candidates(load_profiles()) == []
    with engine.begin() as c:       # a summary written before Dec 22 has no prompt hash
        c.execute(update(notice_summaries).values(prompt_hash=None))
    assert summaries.candidates(load_profiles()) == ["f1"]


def test_prompt_hash_follows_the_instructions(monkeypatch):
    before = summaries.prompt_hash()
    monkeypatch.setattr(summaries, "SYSTEM", summaries.SYSTEM + " More.")
    assert summaries.prompt_hash() != before


def test_failed_rewrite_keeps_the_last_good_summary(monkeypatch):
    seed_and_read(monkeypatch, notice("f1"))
    summaries.run(load_profiles(), client=FakeClaude())
    summaries.summarize("f1", FakeClaude(fail=True))
    row = summaries.get("f1")
    assert "overloaded" in row["error"] and row["fail_count"] == 1
    assert row["summary"]["one_sentence"] == GOOD.one_sentence


def test_two_failures_in_a_row_wait_before_the_next_try(monkeypatch):
    seed_and_read(monkeypatch, notice("f1"))
    summaries.summarize("f1", FakeClaude(fail=True))
    assert summaries.candidates(load_profiles()) == ["f1"]          # one failure: tried again
    summaries.summarize("f1", FakeClaude(fail=True))
    assert summaries.get("f1")["fail_count"] == 2
    assert summaries.candidates(load_profiles()) == []              # two: waits 3 h
    assert summaries.candidates(load_profiles(), now=NOW + timedelta(hours=4)) == ["f1"]
    assert summaries.retry_wait(3) == timedelta(hours=6)
    assert summaries.retry_wait(20) == timedelta(hours=24)
    summaries.summarize("f1", FakeClaude())
    assert summaries.get("f1")["fail_count"] == 0


def test_soonest_deadline_first_interested_before_maybe(monkeypatch):
    seed_and_read(monkeypatch, notice("late", response_deadline=NOW + timedelta(days=40)),
                  notice("soon", response_deadline=NOW + timedelta(days=12)))
    order = summaries.candidates(load_profiles())
    assert order.index("soon") < order.index("late")
    with engine.begin() as c:
        c.execute(update(scores).where(scores.c.notice_id == "soon").values(bucket="maybe"))
    order = summaries.candidates(load_profiles())
    assert order.index("late") < order.index("soon")


# ------------------------------------------ GPR / hand-added leads' files ---

def _lead(nid="gpr-1", **kw):
    return notice(nid, source="gpr", title="Cobb County paging and intercom system",
                  description="Valcom paging system per attached bill of materials.", **kw)


def _lead_file(nid, text, name="BOM.xlsx", chars=None):
    with engine.begin() as c:
        c.execute(insert(lead_attachments).values(
            notice_id=nid, source="gpr", source_url=f"https://example.test/{nid}/{name}", filename=name,
            status="parsed", extracted_text=text, extracted_chars=chars if chars is not None else len(text)))


def _scored_lead(nid="gpr-1"):
    ingest.upsert([_lead(nid)], {"SDVOSBC", "SBA"})
    with engine.begin() as c:       # a GPR lead on the board as a current match
        c.execute(insert(scores).values(notice_id=nid, profile_id="pardo-digital", score=70, bucket="interested",
                                        notice_version=1, profile_hash="x", scored_at=NOW))


def test_lead_is_summarized_without_waiting_for_sam_documents():
    _scored_lead()
    assert summaries.candidates(load_profiles()) == ["gpr-1"]       # no document check needed


def test_lead_files_reach_the_summary_and_a_new_file_means_a_rewrite():
    _scored_lead()
    _lead_file("gpr-1", "Valcom V-2003A amplifier qty 4. Bogen horn speakers qty 12.")
    fake = FakeClaude()
    summaries.run(load_profiles(), client=fake)
    content = fake.calls[0]["messages"][0]["content"]
    assert "=== BOM.xlsx ===" in content and "Valcom V-2003A amplifier" in content
    assert summaries.get("f1") is None and summaries.get("gpr-1")["doc_chars"] > 0
    assert summaries.candidates(load_profiles()) == []
    _lead_file("gpr-1", "Price sheet: 12 speakers", name="Prices.csv")
    assert summaries.candidates(load_profiles()) == ["gpr-1"]


def test_jev_reads_lead_files_and_asks_again_when_more_are_read():
    _scored_lead()
    _lead_file("gpr-1", "Valcom paging amplifier qty 4")
    with engine.connect() as c:
        assert "Valcom paging amplifier" in jev._doc_excerpts(c, "gpr-1")
        assert jev.doc_chars_for(c, "gpr-1") == len("Valcom paging amplifier qty 4")
    with engine.begin() as c:
        c.execute(insert(jev_assessments).values(
            notice_id="gpr-1", profile_id=next(iter(load_profiles())), notice_version=1, doc_chars=29,
            assessed_at=NOW, brief_hash=jev.brief_hash(next(iter(load_profiles().values())))))
        c.execute(update(opportunities).where(opportunities.c.notice_id == "gpr-1").values(version=1))
    asked = [n for n, _p in jev.candidates(load_profiles())]
    assert "gpr-1" not in asked
    _lead_file("gpr-1", "Bogen horn speakers qty 12", name="Spec.pdf")
    asked = [n for n, _p in jev.candidates(load_profiles())]
    assert "gpr-1" in asked


# ------------------------------------------------- Excel / CSV downloads ---

def _xlsx() -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("xl/sharedStrings.xml",
                   '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   "<si><t>Valcom V-2003A amplifier</t></si></sst>")
        z.writestr("xl/worksheets/sheet1.xml",
                   '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                   '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>4</v></c></row></sheetData></worksheet>')
    return buf.getvalue()


def test_spreadsheets_and_csv_are_classified_and_read():
    x = _xlsx()
    assert attachments.classify(x, None, "BOM.xlsx") == "xlsx"
    assert attachments.classify(x, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "f") == "xlsx"
    assert attachments.classify(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600, None, "old.xls") == "xls"
    assert attachments.classify(b"item,qty\nspeaker,12\n", "text/csv", "prices") == "csv"
    assert attachments.classify(b"item\x00qty", "text/csv", "prices.csv") is None
    assert attachments.classify(x, None, "slides.pptx") is None
    opts = attachments.Options(attachments_dir=None, max_bytes=10**7, max_pages=50, max_chars=100_000,
                               force=False, now=NOW)
    res = attachments._extract("xlsx", x, opts)
    assert "Valcom V-2003A amplifier" in res["text"] and "4" in res["text"] and res["extractor_used"] == "xlsx"
    assert attachments._extract("csv", b"item,qty\nspeaker,12\n", opts)["extractor_used"] == "csv"


def test_spreadsheet_types_are_no_longer_refused_and_old_skips_are_retried():
    assert ".xlsx" in attachments._SUPPORTED_EXT and ".csv" in attachments._SUPPORTED_EXT
    assert not any(t in attachments._UNSUPPORTED_TYPES for t in (
        "application/vnd.ms-excel", "text/csv", "application/vnd.openxmlformats-officedocument.spreadsheetml"))
    before = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert attachments._newly_supported({"filename": "BOM.XLSX", "content_type": None, "fetched_at": before})
    assert attachments._newly_supported({"filename": "x", "content_type": "application/vnd.ms-excel",
                                         "fetched_at": before})
    assert not attachments._newly_supported({"filename": "photo.jpg", "content_type": "image/jpeg",
                                             "fetched_at": before})
    # skipped again since Dec 22 (a login page named .xlsx): not downloaded every run
    assert not attachments._newly_supported({"filename": "BOM.xlsx", "content_type": "text/html",
                                             "fetched_at": attachments.SPREADSHEETS_SINCE})


# ----------------------------------------------------------- line card ---

def test_submission_boilerplate_is_not_a_brand():
    m = linecard.matcher()
    text = ("Submit quotes in Microsoft Word or Adobe PDF format, pricing in Microsoft Excel. "
            "Questions by Microsoft Teams. Use Google Chrome.")
    assert linecard.tag_text({"documents": text}, m)["vendors"] == []
    names = lambda t: [v["display"] for v in linecard.tag_text({"documents": t}, m)["vendors"]]  # noqa: E731
    assert "Microsoft" in names("Microsoft Office 365 E3 licenses, renewal")
    assert "Adobe" in names("Adobe Acrobat Pro licenses qty 20")
    assert names("Dell Latitude laptops. Submit in Microsoft Word.") == ["Dell"]


def test_summary_line_items_feed_the_line_card(monkeypatch):
    seed_and_read(monkeypatch, notice("f1", title="Laptops", description="See attached."))
    s = GOOD.model_dump()
    s["line_items"] = [{"item": "Dell Latitude 5450 laptop", "quantity": "20"}]
    s["brand_or_equal"] = "brand name or equal"
    with engine.begin() as c:
        c.execute(insert(notice_summaries).values(notice_id="f1", notice_version=1, summary=s,
                                                  prompt_hash=summaries.prompt_hash()))
    with engine.connect() as c:
        assert "Dell Latitude 5450 laptop" in linecard.summary_items(c, "f1", 1)
        assert linecard.summary_items(c, "f1", 2) == ""             # an older version's summary
    row = linecard.compute("f1", linecard.config(next(iter(load_profiles().values()))))
    assert any(v["display"] == "Dell" and "line_items" in v["sources"] for v in row["matched_vendors"])


def test_titles_and_line_items_keep_their_brand():
    m = linecard.matcher()
    tags = linecard.tag_text({"title": "Microsoft Teams Rooms kits", "line_items": "Adobe Acrobat Pro DC"}, m)
    assert {v["display"] for v in tags["vendors"]} == {"Microsoft", "Adobe"}


def test_line_card_reads_lead_files():
    _scored_lead()
    _lead_file("gpr-1", "Dell Latitude 5450 laptops qty 20", name="BOM.xlsx")
    row = linecard.compute("gpr-1", linecard.config(load_profiles()["pardo-digital"]))
    assert any(v["display"] == "Dell" and "documents" in v["sources"] for v in row["matched_vendors"])


def test_a_sam_notice_with_an_empty_document_check_keeps_its_count():
    from scanner.db import document_checks
    ingest.upsert([notice("s0")], {"SDVOSBC", "SBA"})
    with engine.begin() as c:
        c.execute(insert(document_checks).values(notice_id="s0", notice_version=1, chars=0, checked_at=NOW))
    _lead_file("s0", "scanned text from a picture-only PDF")
    with engine.connect() as c:
        assert jev.doc_chars_for(c, "s0") == 0     # same as the check: not re-asked every cycle


def test_finalist_still_reads_a_summary_whose_rewrite_failed(monkeypatch):
    seed_and_read(monkeypatch, notice("f1"))
    s = GOOD.model_dump()
    s["blockers"]["clearance_required"] = True
    s["blockers"]["clearance_quote"] = "Personnel must hold a SECRET clearance"
    with engine.begin() as c:
        c.execute(insert(notice_summaries).values(notice_id="f1", notice_version=1, summary=s,
                                                  error="RuntimeError: overloaded", fail_count=1))
    scoring.score_all(load_profiles(), rescore=True)
    with engine.connect() as c:
        assert c.execute(select(scores.c.rejected_by).where(scores.c.notice_id == "f1")).scalar() == "finalist"


def test_profile_reads_attachment_text():
    cfg = linecard.config(load_profiles()["pardo-digital"])
    assert cfg["include_attachment_text"] is True


# ------------------------------------------------------------- SAM.gov ---

def test_daily_allowance_follows_the_key_cap():
    assert config.default_daily_calls(10) == 4
    assert config.default_daily_calls(1000) == 200


# ------------------------------------------------------- new-rule rejects ---

def _reject(nid, rejected_by, reason, deadline=NOW + timedelta(days=5)):
    ingest.upsert([notice(nid, response_deadline=deadline)], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())
    with engine.begin() as c:
        c.execute(update(scores).where(scores.c.notice_id == nid).values(
            bucket="not_useful", rejected_by=rejected_by, reasons=[f"REJECTED ({rejected_by}): {reason}"]))


def test_new_rule_rejects_are_counted_and_listed():
    _reject("c1", "out_of_capability", "the description says the work needs a clearance ('secret clearance'), x")
    _reject("o1", "out_of_capability", "out of capability: elevator repair")
    _reject("v1", "restricted_vehicle", "only holders of a contract vehicle Pardo Digital does not hold")
    _reject("f1", "finalist", "a security clearance is required")
    _reject("old", "finalist", "x", deadline=NOW - timedelta(days=1))
    out = rejects.recent("pardo-digital")
    assert out["counts"] == {"clearance": 1, "restricted_vehicle": 1, "finalist": 1} and out["total"] == 3
    assert {i["notice_id"] for i in out["items"]} == {"c1", "v1", "f1"}
    assert "items[].title" in out["untrusted_fields"]
    api = TestClient(api_mod.app)
    r = api.get("/rejects/new-rules", headers=BOT)
    assert r.status_code == 200 and r.json()["total"] == 3
