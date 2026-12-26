"""Dec 26 speed fix 2: trap and line card results are reused while a lead's inputs are
the same, so lead lists and the lead page stop re-reading every attachment and
re-running the matchers on every request. Any change to the lead or its documents
(or a new day, for traps) computes them again."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import insert, update

from scanner import linecard, traps
from scanner.db import engine, init_db, metadata, notice_documents, opportunities, scores, utcnow


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    init_db()
    yield


def _seed(nid="N1", description="Cisco switches, performance bond required."):
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=nid, title="Network switches", description=description,
            solicitation_number=f"SOL-{nid}", type="Solicitation", base_type="Solicitation",
            naics="541519", set_aside_code="SDVOSBC", set_aside="SDVOSBC",
            response_deadline=now + timedelta(days=21), posted_at=now - timedelta(days=2),
            updated_at=now, content_hash=f"hash-{nid}", version=1))
        conn.execute(insert(scores).values(
            notice_id=nid, profile_id="pardo-digital", score=80, bucket="interested", track="cloud_it",
            lane="B", pursuit="bid", reasons=[], flags=[], scored_at=now))
        conn.execute(insert(notice_documents).values(
            notice_id=nid, name="sow.txt", status="ok", text="A bid bond of 5% is required.",
            resource_id=f"res-{nid}-1"))


def _counting(monkeypatch, module, name):
    calls = []
    real = getattr(module, name)
    monkeypatch.setattr(module, name, lambda *a, **k: calls.append(1) or real(*a, **k))
    return calls


def test_traps_are_reused_until_the_lead_or_its_documents_change(monkeypatch):
    _seed()
    runs = _counting(monkeypatch, traps, "_bundle")
    first = traps.for_ids(["N1"])
    assert len(runs) == 1
    again = traps.for_ids(["N1"])
    assert len(runs) == 1 and again == first             # nothing re-read
    again["N1"].append({"kind": "scribbled"})             # a caller's copy is its own
    assert traps.for_ids(["N1"]) == first
    with engine.begin() as conn:                           # a new attachment
        conn.execute(insert(notice_documents).values(
            notice_id="N1", name="amendment.txt", status="ok", text="Mandatory site visit.",
            resource_id="res-N1-2"))
    traps.for_ids(["N1"])
    assert len(runs) == 2
    with engine.begin() as conn:                           # an amended description
        conn.execute(update(opportunities).where(opportunities.c.notice_id == "N1")
                     .values(description="Cisco switches."))
    traps.for_ids(["N1"])
    assert len(runs) == 3
    traps.for_ids(["N1"], today=(utcnow() + timedelta(days=1)).date())   # a new day
    assert len(runs) == 4


def test_lead_page_line_card_is_not_rematched_when_nothing_changed(monkeypatch):
    _seed()
    if linecard.config_from(None) is None:
        pytest.skip("line card turned off in this profile")
    runs = _counting(monkeypatch, linecard, "tag_text")
    first = linecard.refresh("N1")
    assert len(runs) == 1
    second = linecard.refresh("N1")
    assert len(runs) == 1
    assert {k: second[k] for k in ("linecard_match", "has_gap", "gaps")} == \
           {k: first[k] for k in ("linecard_match", "has_gap", "gaps")}
    with engine.begin() as conn:
        conn.execute(update(opportunities).where(opportunities.c.notice_id == "N1")
                     .values(description="Aruba access points."))
    linecard.refresh("N1")
    assert len(runs) == 2
    assert linecard.refresh("N1", force=True) is not None and len(runs) == 3


def test_lists_reuse_unsaved_line_card_rows_without_writing(monkeypatch):
    _seed()
    if linecard.config_from(None) is None:
        pytest.skip("line card turned off in this profile")
    runs = _counting(monkeypatch, linecard, "tag_text")
    first = linecard.for_notices(["N1"])
    assert len(runs) == 1
    assert linecard.for_notices(["N1"]) == first and len(runs) == 1
    with engine.connect() as conn:                         # still read-only: nothing stored
        assert conn.execute(linecard.notice_linecard_tags.select()).first() is None
