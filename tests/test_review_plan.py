"""Fix 3 (Dec 22): the two-step review. The brief carries the scanner's job summary
and says whether the bot needs to open the attachments."""
import pytest
from sqlalchemy import insert, update

from scanner import bidrecord, review_plan, summaries
from scanner.db import engine, feedback, metadata, notice_summaries, opportunities, scores
from test_summaries import GOOD, notice, seed_and_read

PID = "pardo-digital"


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


def summarized(monkeypatch, nid="f1", score=50, **changes):
    seed_and_read(monkeypatch, notice(nid))
    s = GOOD.model_dump()
    s.update(changes)
    with engine.begin() as c:
        c.execute(insert(notice_summaries).values(notice_id=nid, notice_version=1, summary=s, model="claude-haiku-5-5",
                                                  doc_chars=10_000_000, prompt_hash=summaries.prompt_hash()))
        c.execute(update(scores).where(scores.c.notice_id == nid).values(score=score))
    return nid


def test_a_covered_lead_needs_no_attachments(monkeypatch):
    summarized(monkeypatch)
    b = bidrecord.build_brief("f1", use_cache=False)
    assert b["job_summary"]["one_sentence"].startswith("They want old carpet")
    assert b["job_summary"]["current"] and b["job_summary"]["unknown"] == []
    assert b["documents"]["state"] == "read"
    assert b["review_plan"]["open_attachments"] is False
    text = bidrecord.brief_text(b)
    assert "JOB SUMMARY" in text and "OPEN ATTACHMENTS: no" in text
    assert "job_summary" in bidrecord.BRIEF_UNTRUSTED_FIELDS


def test_the_summary_sits_inside_the_agency_fence(monkeypatch):
    summarized(monkeypatch)
    text = bidrecord.brief_text(bidrecord.build_brief("f1", use_cache=False))
    from scanner.untrusted import END, START
    job_at, end_at = text.index("JOB SUMMARY"), text.rindex(END)
    assert text.index("OPEN ATTACHMENTS") < text.rindex(START, 0, job_at) < job_at < end_at
    assert text.rstrip().endswith(END)          # the agency-text block stays last


def test_a_likely_bid_opens_the_attachments(monkeypatch):
    summarized(monkeypatch, score=72)
    p = bidrecord.build_brief("f1", use_cache=False)["review_plan"]
    assert p["open_attachments"] and p["why"][0] == "likely bid: scores 72"


def test_a_marked_bid_opens_the_attachments(monkeypatch):
    summarized(monkeypatch, score=19)
    with engine.begin() as c:
        c.execute(insert(feedback).values(notice_id="f1", profile_id=PID, label="bid", author="julio"))
    p = bidrecord.build_brief("f1", use_cache=False)["review_plan"]
    assert p["open_attachments"] and "likely bid: marked bid" in p["why"]


def test_an_unknown_requirement_opens_the_attachments(monkeypatch):
    summarized(monkeypatch, who_can_bid="not stated")
    p = bidrecord.build_brief("f1", use_cache=False)["review_plan"]
    assert p["open_attachments"] and any("who can bid" in w for w in p["why"])


def test_product_fields_count_only_with_line_items(monkeypatch):
    summarized(monkeypatch, line_items=[{"item": "Zebra ZD421 printer", "quantity": "12"}])
    b = bidrecord.build_brief("f1", use_cache=False)
    assert set(b["job_summary"]["unknown"]) == {"brand_or_equal", "delivery"}
    assert "item: Zebra ZD421 printer x 12" in bidrecord.brief_text(b)


def test_no_summary_or_an_amended_notice_opens_the_attachments(monkeypatch):
    seed_and_read(monkeypatch, notice("f2"))
    p = bidrecord.build_brief("f2", use_cache=False)["review_plan"]
    assert p["open_attachments"] and "no job summary yet" in p["why"]
    summarized(monkeypatch, nid="f3")
    with engine.begin() as c:
        c.execute(update(opportunities).where(opportunities.c.notice_id == "f3").values(version=2))
    b = bidrecord.build_brief("f3", use_cache=False)
    assert not b["job_summary"]["current"]
    assert any("out of date" in w for w in b["review_plan"]["why"])


def test_stated_blockers_are_named():
    s = {"blockers": {"bonding_required": True, "restricted_vehicle": "NASA SEWP V"}, "where": "x", "when": "y",
         "who_can_bid": "z"}
    with engine.begin() as c:
        c.execute(insert(opportunities).values(notice_id="b1", title="t", version=1, content_hash="h"))
        c.execute(insert(notice_summaries).values(notice_id="b1", notice_version=1, summary=s))
        block = review_plan.summary_block(c, "b1", 1, 0)
    assert block["blockers"] == ["bonding", "only NASA SEWP V holders"]


def test_a_field_that_states_its_main_fact_is_not_unknown():
    from scanner.review_plan import _unknown
    assert _unknown(None)
    assert _unknown("")
    assert _unknown("Not stated.")
    assert _unknown(["not stated in the notice"])
    assert not _unknown("Fort Gordon, GA; exact building not stated")
    assert not _unknown("SDVOSB set-aside")
