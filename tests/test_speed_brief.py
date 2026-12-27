"""Dec 26 speed fix 3: the Brief loads only the open tab's lead lists in full (plus
Pursuing, which the strip on top always shows); the other tabs load as counts
(limit 0) and fill in when opened."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from conftest import BOT_TOKEN
from scanner.api import app
from scanner.db import engine, feedback, init_db, metadata, opportunities, scores, utcnow

JS = Path(__file__).resolve().parents[1] / "scanner" / "static" / "js"
HDR = {"Authorization": f"Bearer {BOT_TOKEN}"}


@pytest.fixture
def fresh_db():
    metadata.drop_all(engine)
    init_db()
    yield


def test_a_count_only_list_returns_the_total_and_no_items(fresh_db):
    now = utcnow()
    with engine.begin() as conn:
        for i in range(3):
            nid = f"N{i}"
            conn.execute(insert(opportunities).values(
                notice_id=nid, title=f"Switches {i}", solicitation_number=f"SOL-{i}", type="Solicitation",
                base_type="Solicitation", naics="541519", set_aside_code="SDVOSBC", set_aside="SDVOSBC",
                response_deadline=now + timedelta(days=21), posted_at=now, updated_at=now,
                content_hash=f"h{i}", version=1))
            conn.execute(insert(scores).values(
                notice_id=nid, profile_id="pardo-digital", score=80, bucket="interested", track="cloud_it",
                lane="B", pursuit="bid", reasons=[], flags=[], scored_at=now))
    c = TestClient(app)
    full = c.get("/opportunities", params={"limit": 50}, headers=HDR).json()
    counted = c.get("/opportunities", params={"limit": 0}, headers=HDR).json()
    assert full["total"] == 3 and len(full["items"]) == 3
    assert counted["total"] == 3 and counted["items"] == []


def test_brief_loads_the_open_tab_and_counts_the_rest():
    brief = (JS / "views" / "brief.js").read_text(encoding="utf-8")
    assert "const TAB_LISTS = {" in brief and 'const ALWAYS_LISTS = ["pursuing"]' in brief
    assert "{ ...LISTS[key], limit: 0 }" in brief and "partial: true" in brief
    assert "load(listsFor(tab))" in brief and "loadTab(name);" in brief
    # A count-only list shows a placeholder, never its empty message.
    for key in ("picks", "maybes", "interested", "research", "tracking"):
        assert f"wait({key}, () =>" in brief
    assert "rejected.partial ? skeleton(2)" in brief
    # The SAM.gov cancelled warning still counts lists that are not loaded yet.
    assert "sam_cancelled: true, limit: 0" in brief


def test_brief_moves_only_bid_labelled_capture_solicitations(fresh_db):
    now = utcnow()
    rows = [
        ("rfq", "Solicitation", None, "bid", "capture"),
        ("amended", "Modification", "Combined Synopsis/Solicitation", "bid", "capture"),
        ("sources", "Sources Sought", None, "bid", "capture"),
        ("pre", "Solicitation", "Presolicitation", "bid", "capture"),
        ("special", "Special Notice", "Solicitation", "bid", "capture"),
        ("watch", "Solicitation", None, "interested", "capture"),
        ("won", "Solicitation", None, "won", "capture"),
        ("normal", "Solicitation", None, "bid", "bid"),
        ("early", "Solicitation", None, "won", None),
    ]
    with engine.begin() as conn:
        for nid, kind, base, label, pursuit in rows:
            conn.execute(insert(opportunities).values(
                notice_id=nid, title=nid, type=kind, base_type=base, content_hash=nid,
                version=1, posted_at=now, updated_at=now, response_deadline=now + timedelta(days=7)))
            key = dict(notice_id=nid, profile_id="pardo-digital")
            conn.execute(insert(scores).values(
                **key, score=80, bucket="interested", pursuit=pursuit, reasons=[], flags=[], scored_at=now))
            conn.execute(insert(feedback).values(**key, label=label, author="julio", created_at=now))

    client = TestClient(app)

    def check(side, expected, **options):
        labels = ["bid", "won"] if side == "bid" else ["research", "interested", "bid", "won"]
        params = dict(mine=True, labels=labels, pursuit=side, **options)
        full = client.get("/opportunities", params=params, headers=HDR).json()
        count = client.get("/opportunities", params=dict(params, limit=0), headers=HDR).json()
        assert {item["notice_id"] for item in full["items"]} == expected
        assert full["total"] == count["total"] == len(expected)

    bids = {"normal", "early"}
    tracked = {"sources", "pre", "special", "watch"}
    moved = {"rfq", "amended", "won"}
    check("bid", bids | moved, brief_pursuit=True)
    check("capture", tracked, brief_pursuit=True)
    check("bid", bids)
    check("capture", tracked | moved)
