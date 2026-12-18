"""Attachment downloader + PDF trap pre-parser (scanner/attachments.py, scanner/attachments_api.py).

Runs on SQLite and on Postgres 16 (CI sets SCANNER_TEST_DATABASE_URL). No real
network: HTTP goes through httpx.MockTransport and DNS through a fake resolver.
Dates are relative to now (clock-safe).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, text

from conftest import BOT_TOKEN
from pdf_fixtures import make_pdf
from scanner import attachments as A
from scanner import pdf_traps
from scanner.db import (
    attachment_sync_runs, engine, feedback, gpr_events, init_db, lead_attachments, metadata, notice_documents,
    opportunities, scores, utcnow,
)
from scanner.gpr_scraper import normalize_solicitation, notice_id_for

REAL_RESOLVE = A.resolve_host
REAL_HANDLE_REQUEST = httpx.HTTPTransport.handle_request    # conftest stubs it per test; saved at import
PUBLIC_IP = "93.184.216.34"
HDR = {"Authorization": f"Bearer {BOT_TOKEN}"}
ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ fixtures ---

@pytest.fixture
def fresh_db():
    metadata.drop_all(engine)
    init_db()
    yield


@pytest.fixture(autouse=True)
def _fast_and_offline(monkeypatch):
    def fake_resolve(host: str) -> list[str]:
        if host.endswith("evil.test"):
            return ["10.0.0.7"]
        if host.endswith("meta.test"):
            return ["169.254.169.254"]
        return [PUBLIC_IP]
    monkeypatch.setattr(A, "resolve_host", fake_resolve)
    monkeypatch.setattr(A, "RETRY_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(A, "PAUSE_SECONDS", 0)


class Web:
    """URL -> response factory; records every request."""

    def __init__(self):
        self.routes: dict[str, object] = {}
        self.calls: list[str] = []

    def add(self, url: str, factory) -> None:
        self.routes[url] = factory

    def pdf(self, url: str, data: bytes, **headers) -> None:
        self.add(url, lambda req: httpx.Response(200, content=data,
                                                 headers={"content-type": "application/pdf", **headers}))

    def handler(self, request: httpx.Request) -> httpx.Response:
        full = str(request.url)
        self.calls.append(full)
        f = self.routes.get(full) or self.routes.get(full.split("?")[0])
        if f is None:
            return httpx.Response(404, text="not found")
        return f(request)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=False)

    def hits(self, url: str) -> int:
        return sum(1 for c in self.calls if c.split("?")[0] == url)


def _date(days: int) -> str:
    d = (utcnow() + timedelta(days=days)).astimezone(pdf_traps.ET)
    return f"{d:%B} {d.day}, {d.year}"


TRAP_PDF_PAGES = [
    ["Request for Proposal 2027-ITB-14", "County of Example"],
    [f"A mandatory pre-bid conference was held on {_date(-10)} at 10:00 AM.",
     "A performance bond equal to 100% of the contract value is required.",
     "Provide 40 Dell Latitude laptops and Cisco Catalyst switches."],
]


def dl(rid: str) -> str:
    return A.DOWNLOAD_URL.format(resource_id=rid)


def seed_sam(notice_id: str, *, score: float = 80.0, bucket: str = "interested", docs=(), deadline_days: int = 14,
             label: str | None = None, **extra) -> None:
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=notice_id, sam_notice_id=notice_id, title=f"Laptops for {notice_id}",
            description="Original description", department="DEPT OF EXAMPLE", solicitation_number=f"SOL-{notice_id}",
            source="bulk_csv", active="Yes", response_deadline=now + timedelta(days=deadline_days),
            posted_at=now - timedelta(days=2), content_hash=f"h-{notice_id}", version=3, alert_version=2,
            updated_at=now - timedelta(days=1), **extra))
        conn.execute(insert(scores).values(notice_id=notice_id, profile_id="pardo-digital", score=score,
                                           bucket=bucket, track="cloud_it", reasons=["+30 IT"], scored_at=now))
        for rid, name, size in docs:
            conn.execute(insert(notice_documents).values(notice_id=notice_id, resource_id=rid, name=name,
                                                         kind="file", file_type="pdf", size=size, status="ok"))
        if label:
            conn.execute(insert(feedback).values(notice_id=notice_id, profile_id="pardo-digital", label=label,
                                                 author="julio", created_at=now))


def seed_gpr(esource: str, atts: list[dict], score: float = 70.0) -> str:
    nid = notice_id_for(esource)
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(insert(gpr_events).values(esource_number=esource, source_id="gpr20", title="Chromebooks",
                                               attachments=atts, links=[], closing_at=now + timedelta(days=10)))
        conn.execute(insert(opportunities).values(
            notice_id=nid, sam_notice_id=nid, title="Chromebooks for schools", source="gpr", active="Yes",
            solicitation_number=normalize_solicitation(esource), response_deadline=now + timedelta(days=10),
            posted_at=now, content_hash="g", version=1))
        conn.execute(insert(scores).values(notice_id=nid, profile_id="pardo-digital", score=score,
                                           bucket="interested", track="cloud_it", reasons=[], scored_at=now))
    return nid


def rows(notice_id: str | None = None) -> list[dict]:
    with engine.connect() as conn:
        q = select(lead_attachments).order_by(lead_attachments.c.id)
        if notice_id:
            q = q.where(lead_attachments.c.notice_id == notice_id)
        return [dict(r._mapping) for r in conn.execute(q)]


def opp(notice_id: str) -> dict:
    with engine.connect() as conn:
        return dict(conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).one()._mapping)


def run(web: Web, tmp_path: Path, **kw) -> dict:
    kw.setdefault("attachments_dir", tmp_path / "att")
    return A.run(client=web.client(), **kw)


# --------------------------------------------------------------- discovery ---

def test_sam_links_from_raw_payload_shapes():
    raw = {
        "resourceLinks": ["https://sam.gov/api/prod/opps/v3/opportunities/resources/files/r1/download?api_key=SECRET&token="],
        "attachments": [
            {"name": "SOW.pdf", "url": "https://cdn.example.test/sow.pdf", "size": "1234"},
            {"resourceId": "r2", "name": "Q&A.pdf", "type": "file"},
            {"resourceId": "r3", "name": "gone.pdf", "deletedFlag": "1"},
            {"type": "link", "uri": "https://piee.eb.mil/some/page"},
        ],
        "_embedded": {"opportunityAttachmentList": [{"attachments": [
            {"resourceId": "r4", "name": "Drawings.pdf", "type": "file", "accessLevel": "public"},
            {"resourceId": "r5", "name": "Secret.pdf", "type": "file", "accessLevel": "private"}]}]},
        "links": [{"rel": "self", "href": "https://api.sam.gov/opportunities/v2/search?noticeid=X"},
                  {"rel": "attachment", "href": "https://cdn.example.test/specs.pdf"}],
    }
    got = A.sam_links_from_raw(json.dumps(raw))
    urls = [c.url for c in got]
    assert "api_key" not in urls[0] and "SECRET" not in urls[0] and urls[0].startswith("https://sam.gov/")
    assert "https://cdn.example.test/sow.pdf" in urls and dl("r2") in urls and dl("r4") in urls
    assert dl("r3") not in urls and dl("r5") not in urls
    assert not any("piee" in u or "search" in u for u in urls)
    assert "https://cdn.example.test/specs.pdf" in urls
    sow = next(c for c in got if c.url.endswith("sow.pdf"))
    assert sow.filename == "SOW.pdf" and sow.size_hint == 1234 and sow.source == "sam"
    assert A.sam_links_from_raw("not json") == [] and A.sam_links_from_raw(None) == []


def test_gpr_links_from_event():
    ev = {"attachments": [{"id": "77", "name": "Bid Package.pdf", "url": "downloadAttachment?attachmentId=77"}],
          "links": [{"url": "https://www.bonfirehub.com/opportunities/123", "text": "Bonfire"},
                    {"url": "https://cdn.example.test/addendum.pdf", "text": "Addendum 1"}]}
    got = A.gpr_links_from_event(ev)
    assert [c.url for c in got] == ["https://ssl.doas.state.ga.us/gpr/downloadAttachment?attachmentId=77",
                                    "https://cdn.example.test/addendum.pdf"]
    assert got[0].filename == "Bid Package.pdf" and all(c.source == "gpr" for c in got)
    assert A.gpr_links_from_event(None) == []


def test_discover_uses_stored_sam_documents_and_gpr_events(fresh_db):
    seed_sam("SAM-D1", docs=[("rA", "SOW.pdf", 100), ("rB", "Pricing.pdf", 200)])
    nid = seed_gpr("PE-111-NONST-2027-1", [{"id": "9", "name": "ITB.pdf",
                                            "url": "https://ssl.doas.state.ga.us/gpr/downloadAttachment?attachmentId=9"}])
    with engine.connect() as conn:
        sam = A.discover(conn, {"notice_id": "SAM-D1", "source": "bulk_csv"}, client=None)
        gpr = A.discover(conn, A.select_notices(conn, notice_id=nid)[0], client=None)
    assert {c.url for c in sam} == {dl("rA"), dl("rB")}
    assert [c.url for c in gpr] == ["https://ssl.doas.state.ga.us/gpr/downloadAttachment?attachmentId=9"]


def test_remote_sam_resources_used_when_nothing_stored(fresh_db, tmp_path):
    seed_sam("SAM-R1")
    web = Web()
    web.add(A.RESOURCES_URL.format(notice_id="SAM-R1"), lambda req: httpx.Response(200, json={
        "_embedded": {"opportunityAttachmentList": [{"attachments": [
            {"resourceId": "rem1", "name": "RFP.pdf", "type": "file", "accessLevel": "public", "size": 900}]}]}}))
    web.pdf(dl("rem1"), make_pdf(TRAP_PDF_PAGES))
    res = run(web, tmp_path, notice_id="SAM-R1")
    assert res["attachments_found"] == 1 and res["attachments_parsed"] == 1
    assert rows("SAM-R1")[0]["status"] == "parsed"
    # --no-remote: stored lists only, no SAM.gov call
    seed_sam("SAM-R2")
    web2 = Web()
    res2 = run(web2, tmp_path, notice_id="SAM-R2", discover_remote=False)
    assert res2["attachments_found"] == 0 and web2.calls == []


# ------------------------------------------------- end-to-end + persistence ---

def test_run_parses_traps_and_aggregates_without_touching_the_lead(fresh_db, tmp_path):
    seed_sam("SAM-E2E", docs=[("r1", "RFP Part 1.pdf", 2000), ("r2", "notes.txt", 50)], label="bid")
    before = opp("SAM-E2E")
    with engine.connect() as conn:
        score_before = [dict(r._mapping) for r in conn.execute(select(scores))]
        n_before = conn.execute(select(func.count()).select_from(opportunities)).scalar()
    web = Web()
    web.pdf(dl("r1"), make_pdf(TRAP_PDF_PAGES), **{"content-disposition": 'attachment; filename="RFP Part 1.pdf"'})
    web.add(dl("r2"), lambda req: httpx.Response(200, text="Onsite installation is required at each school.",
                                                 headers={"content-type": "text/plain"}))
    res = run(web, tmp_path, notice_id="SAM-E2E")
    assert res["ok"] and res["status"] == "completed"
    assert res["attachments_found"] == 2 and res["attachments_downloaded"] == 2 and res["attachments_parsed"] == 2
    assert res["traps_detected"] >= 3 and res["attachments_failed"] == 0

    got = {r["filename"]: r for r in rows("SAM-E2E")}
    pdf_row = got["RFP Part 1.pdf"]
    assert pdf_row["status"] == "parsed" and pdf_row["extractor_used"] == "pypdf"
    assert pdf_row["page_count"] == 2 and pdf_row["truncated"] is False and pdf_row["extracted_chars"] > 50
    assert pdf_row["sha256"] and len(pdf_row["sha256"]) == 64 and pdf_row["content_type"] == "application/pdf"
    local = Path(pdf_row["local_path"])
    assert local.is_file() and local.resolve().is_relative_to((tmp_path / "att").resolve())
    traps = json.loads(pdf_row["trap_badges_json"])
    passed = next(t for t in traps if t["code"] == "mandatory_prebid_passed")
    assert passed["page_hint"] == 2 and passed["source_filename"] == "RFP Part 1.pdf"
    assert json.loads(pdf_row["brand_matches_json"])["td_synnex_tier"] == "direct"
    assert got["notes.txt"]["extractor_used"] == "text"

    after = opp("SAM-E2E")
    agg_codes = {t["code"] for t in json.loads(after["pdf_traps_json"])}
    assert agg_codes == {"mandatory_prebid_passed", "performance_bond", "onsite_install"}
    assert after["pdf_td_synnex_tier"] == "direct" and after["pdf_attachments_parsed"] == 2
    brands = json.loads(after["pdf_brands_json"])
    assert "Dell" in brands["direct_brands"] and "Cisco" in brands["shared_brands"]   # line-card tiers
    assert after["pdf_parsed_at"] is not None
    # the lead itself is untouched: no status/score/title/description/version rewrite, nothing deleted
    for k in ("title", "description", "department", "version", "alert_version", "content_hash", "active",
              "response_deadline", "updated_at", "source"):
        assert after[k] == before[k], k
    with engine.connect() as conn:
        assert [dict(r._mapping) for r in conn.execute(select(scores))] == score_before
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == n_before
        assert conn.execute(select(feedback.c.label).where(feedback.c.notice_id == "SAM-E2E")).scalar() == "bid"
        run_row = conn.execute(select(attachment_sync_runs).where(attachment_sync_runs.c.id == res["run_id"])).one()
    assert run_row.status == "completed" and run_row.attachments_parsed == 2 and run_row.finished_at is not None


def test_second_run_skips_parsed_and_force_reparses(fresh_db, tmp_path):
    seed_sam("SAM-IDEM", docs=[("ri", "RFP.pdf", 1000)])
    web = Web()
    web.pdf(dl("ri"), make_pdf(TRAP_PDF_PAGES))
    first = run(web, tmp_path, notice_id="SAM-IDEM")
    assert first["attachments_parsed"] == 1 and web.hits(dl("ri")) == 1
    parsed_at = rows("SAM-IDEM")[0]["parsed_at"]

    second = run(web, tmp_path, notice_id="SAM-IDEM")
    assert second["attachments_parsed"] == 0 and second["unchanged"] == 1 and second["attachments_skipped"] == 1
    assert web.hits(dl("ri")) == 1                         # no download at all
    assert len(rows("SAM-IDEM")) == 1 and rows("SAM-IDEM")[0]["parsed_at"] == parsed_at

    forced = run(web, tmp_path, notice_id="SAM-IDEM", force=True)
    assert forced["attachments_parsed"] == 1 and forced["reused"] == 0 and web.hits(dl("ri")) == 2
    assert len(rows("SAM-IDEM")) == 1                     # upsert on (notice_id, source_url), no duplicate


def test_same_content_sha256_reuses_parse(fresh_db, tmp_path, monkeypatch):
    data = make_pdf(TRAP_PDF_PAGES)
    seed_sam("SAM-S1", score=90, docs=[("s1", "RFP.pdf", 10)])
    seed_sam("SAM-S2", score=80, docs=[("s2", "RFP copy.pdf", 10)])
    web = Web()
    web.pdf(dl("s1"), data)
    web.pdf(dl("s2"), data)
    calls = []
    real = pdf_traps.extract_pdf_text
    monkeypatch.setattr(pdf_traps, "extract_pdf_text", lambda *a, **k: calls.append(1) or real(*a, **k))
    res = run(web, tmp_path, source="sam", limit=5)
    assert res["attachments_parsed"] == 2 and res["reused"] == 1 and len(calls) == 1
    r1, r2 = rows("SAM-S1")[0], rows("SAM-S2")[0]
    assert r1["sha256"] == r2["sha256"] and r2["status"] == "parsed"
    assert {t["source_filename"] for t in json.loads(r2["trap_badges_json"])} == {"RFP copy.pdf"}
    assert opp("SAM-S2")["pdf_td_synnex_tier"] == "direct"


def test_truncated_parse_is_not_reused_when_more_pages_are_allowed(fresh_db, tmp_path):
    # Page 2 holds a mandatory pre-bid conference. Lead A reads 1 page, lead B may read 60.
    data = make_pdf([["Request for Quote 2027-77."],
                     [f"A mandatory pre-bid conference will be held on {_date(10)} at 10:00 AM."]])
    seed_sam("SAM-TRA", score=90, docs=[("ta", "RFQ.pdf", 10)])
    seed_sam("SAM-TRB", score=80, docs=[("tb", "RFQ copy.pdf", 10)])
    web = Web()
    web.pdf(dl("ta"), data)
    web.pdf(dl("tb"), data)
    run(web, tmp_path, notice_id="SAM-TRA", max_pages=1)
    a = rows("SAM-TRA")[0]
    assert a["truncated"] is True and json.loads(a["trap_badges_json"]) == []
    assert a["max_pages_used"] == 1

    res = run(web, tmp_path, notice_id="SAM-TRB", max_pages=60)
    b = rows("SAM-TRB")[0]
    assert res["reused"] == 0 and res["attachments_parsed"] == 1       # extracted again, not copied
    assert b["sha256"] == a["sha256"] and b["truncated"] is False and b["max_pages_used"] == 60
    assert "mandatory_prebid_upcoming" in {t["code"] for t in json.loads(b["trap_badges_json"])}

    # a complete parse is reused, by any later run, whatever its limits
    seed_sam("SAM-TRC", score=70, docs=[("tc", "RFQ third.pdf", 10)])
    web.pdf(dl("tc"), data)
    res = run(web, tmp_path, notice_id="SAM-TRC", max_pages=60)
    assert res["reused"] == 1


def test_truncated_row_is_reparsed_for_the_same_lead_when_limits_grow(fresh_db, tmp_path):
    data = make_pdf([["Request for Quote 2027-78."],
                     [f"A mandatory pre-bid conference will be held on {_date(10)} at 10:00 AM."]])
    seed_sam("SAM-GROW", docs=[("gr", "RFQ.pdf", 10)])
    web = Web()
    web.pdf(dl("gr"), data)
    run(web, tmp_path, notice_id="SAM-GROW", max_pages=1)
    same = run(web, tmp_path, notice_id="SAM-GROW", max_pages=1)
    assert same["unchanged"] == 1 and web.hits(dl("gr")) == 1          # same limits: still skipped
    grown = run(web, tmp_path, notice_id="SAM-GROW", max_pages=60)
    assert grown["unchanged"] == 0 and grown["reused"] == 0 and web.hits(dl("gr")) == 2
    r = rows("SAM-GROW")
    assert len(r) == 1 and r[0]["truncated"] is False
    assert "mandatory_prebid_upcoming" in {t["code"] for t in json.loads(r[0]["trap_badges_json"])}
    assert "mandatory_prebid_upcoming" in {t["code"] for t in json.loads(opp("SAM-GROW")["pdf_traps_json"])}
    again = run(web, tmp_path, notice_id="SAM-GROW", max_pages=60)
    assert again["unchanged"] == 1 and web.hits(dl("gr")) == 2


def test_successive_batches_advance_past_processed_leads(fresh_db, tmp_path):
    web = Web()
    ids = [f"SAM-B{i}" for i in range(1, 6)]
    for i, nid in enumerate(ids):
        seed_sam(nid, score=90 - i, docs=[(f"b{i}", f"RFP{i}.pdf", 10)])
        web.pdf(dl(f"b{i}"), make_pdf([[f"Request for Quote {nid}. A bid bond of 5% is required."]]))
    seed_sam("SAM-B0-EMPTY", score=99)                       # top score, no attachments at all
    parsed_by_run = []
    for _ in range(3):
        res = run(web, tmp_path, source="sam", limit=2)
        parsed_by_run.append(sorted(n["notice_id"] for n in res["notices"] if n["parsed"]))
    # run 1: the empty top lead + B1; run 2: B2, B3; run 3: B4, B5. No notice_id needed.
    assert parsed_by_run == [["SAM-B1"], ["SAM-B2", "SAM-B3"], ["SAM-B4", "SAM-B5"]]
    assert all(opp(n)["pdf_parsed_at"] is not None for n in ids)
    assert all(web.hits(dl(f"b{i}")) == 1 for i in range(5))
    assert opp("SAM-B0-EMPTY")["pdf_checked_at"] is not None and opp("SAM-B0-EMPTY")["pdf_parsed_at"] is None
    # everything checked: the next run goes back to the leads checked longest ago, skipping parsed files
    res = run(web, tmp_path, source="sam", limit=2)
    assert [n["notice_id"] for n in res["notices"]] == ["SAM-B0-EMPTY", "SAM-B1"]
    assert res["unchanged"] == 1 and res["attachments_parsed"] == 0


def test_force_keeps_best_score_order(fresh_db, tmp_path):
    for i in range(3):
        seed_sam(f"SAM-F{i}", score=90 - i)
    run(Web(), tmp_path, source="sam", limit=1)
    res = run(Web(), tmp_path, source="sam", limit=1, force=True)
    assert [n["notice_id"] for n in res["notices"]] == ["SAM-F0"]


def test_gpr_end_to_end_seeds_session_and_parses(fresh_db, tmp_path):
    url = "https://ssl.doas.state.ga.us/gpr/downloadAttachment?attachmentId=5"
    nid = seed_gpr("PE-222-NONST-2027-9", [{"id": "5", "name": "ITB 2027-9.pdf", "url": url}])
    web = Web()
    web.add("https://ssl.doas.state.ga.us/gpr/", lambda req: httpx.Response(200, text="home",
                                                                           headers={"set-cookie": "JSESSIONID=abc"}))
    web.add(url, lambda req: httpx.Response(200, content=make_pdf(
        [["This contract may be used as a 31-state cooperative contract through NASPO ValuePoint."]]),
        headers={"content-type": "application/octet-stream"}))
    res = run(web, tmp_path, source="gpr")
    assert res["notices_scanned"] == 1 and res["attachments_parsed"] == 1
    assert web.calls[0] == "https://ssl.doas.state.ga.us/gpr/"
    o = opp(nid)
    assert [t["code"] for t in json.loads(o["pdf_traps_json"])] == ["multi_state_coop"]
    assert o["pdf_td_synnex_tier"] == "none"
    assert rows(nid)[0]["source"] == "gpr"
    # the webhook-style id gpr:<eSource> resolves to the same lead
    res2 = run(web, tmp_path, notice_id="gpr:PE-222-NONST-2027-9")
    assert res2["notices"][0]["notice_id"] == nid and res2["unchanged"] == 1


# ------------------------------------------------------------- safety ---

@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/x.pdf", "gopher://example.com/", "javascript:alert(1)",
    "http://127.0.0.1/x.pdf", "http://127.1.2.3:8080/x", "http://localhost/x.pdf", "http://LOCALHOST./x",
    "http://169.254.169.254/latest/meta-data/", "http://10.0.0.1/x", "http://172.16.5.4/x", "http://192.168.1.1/x",
    "http://[::1]/x", "http://[fe80::1]/x", "http://[fc00::5]/x", "http://[::ffff:127.0.0.1]/x", "http://0.0.0.0/x",
    "http://100.64.1.1/x", "http://224.0.0.1/x", "http://user:pw@example.com/x.pdf", "http://metadata.google.internal/",
    "http://printer.local/x", "https://", "http://internal.evil.test/x.pdf", "http://aws.meta.test/latest",
    "http://exa mple.com/x", "", "https://cdn.example.test/" + "a" * 3000,
])
def test_ssrf_urls_are_blocked(url):
    with pytest.raises(A.UnsafeURL):
        A.validate_url(url)


@pytest.mark.parametrize("url", ["http://2130706433/x", "http://0x7f000001/x", "http://017700000001/x"])
def test_ssrf_numeric_ip_forms_blocked_with_real_resolver(url):
    with pytest.raises(A.UnsafeURL):
        A.validate_url(url, resolver=REAL_RESOLVE)


def test_public_urls_are_allowed():
    assert A.validate_url("https://sam.gov/api/prod/x") == "https://sam.gov/api/prod/x"
    assert A.validate_url("http://93.184.216.34/file.pdf")
    assert A.is_public_ip("8.8.8.8") and not A.is_public_ip("not-an-ip")


def test_blocked_url_and_redirect_to_private_ip_recorded_as_failed(fresh_db, tmp_path):
    seed_sam("SAM-SSRF")
    web = Web()
    web.add("https://cdn.example.test/a.pdf", lambda req: httpx.Response(
        302, headers={"location": "http://10.0.0.1/internal.pdf"}))
    web.add("https://cdn.example.test/b.pdf", lambda req: httpx.Response(
        301, headers={"location": "https://internal.evil.test/x.pdf"}))
    web.add("https://cdn.example.test/c.pdf", lambda req: httpx.Response(
        307, headers={"location": "/files/c-final.pdf"}))
    web.pdf("https://cdn.example.test/files/c-final.pdf", make_pdf([["A bid bond of 5% is required."]]))
    web.add("https://cdn.example.test/loop", lambda req: httpx.Response(302, headers={"location": "/loop"}))
    cands = [A.Candidate("sam", "https://cdn.example.test/a.pdf"), A.Candidate("sam", "https://cdn.example.test/b.pdf"),
             A.Candidate("sam", "http://169.254.169.254/latest/meta-data/"),
             A.Candidate("sam", "https://cdn.example.test/c.pdf"), A.Candidate("sam", "https://cdn.example.test/loop")]
    opts = A.Options(tmp_path / "att", 1 << 20, 10, 10_000, False, utcnow())
    client = web.client()
    out = [A.process_candidate(client, "SAM-SSRF", c, opts) for c in cands]
    assert [o["status"] for o in out] == ["failed", "failed", "failed", "parsed", "failed"]
    by_url = {r["source_url"]: r for r in rows("SAM-SSRF")}
    assert "blocked" in by_url["https://cdn.example.test/a.pdf"]["error_message"]
    assert "10.0.0.1" in by_url["https://cdn.example.test/a.pdf"]["error_message"]
    assert "non-public" in by_url["https://cdn.example.test/b.pdf"]["error_message"]
    assert "redirects" in by_url["https://cdn.example.test/loop"]["error_message"]
    assert not any("10.0.0.1" in c or "169.254" in c or "evil" in c for c in web.calls)   # never requested


# ---- DNS rebinding: the real client connects only to addresses validated at connect time ---

class _FakeStream:
    """Stands in for a socket: records what is written, answers one canned HTTP response."""

    def __init__(self, ip: str, record: dict, body: bytes = b"%PDF-1.4 hello"):
        self.ip, self.record = ip, record
        self.response = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        record.setdefault("sent", b"")

    def write(self, buffer, timeout=None):
        self.record["sent"] += buffer

    def read(self, max_bytes, timeout=None):
        out, self.response = self.response[:max_bytes], self.response[max_bytes:]
        return out

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.record["server_hostname"] = server_hostname
        return self

    def close(self):
        pass

    def get_extra_info(self, info):
        return None


@pytest.fixture
def rebinding(monkeypatch):
    """resolve_host answers public on the first lookup, loopback/private afterwards; sockets are faked."""
    import httpcore
    state = {"lookups": 0, "answers": [[PUBLIC_IP], ["127.0.0.1"]], "connects": []}

    def resolve(host):
        state["lookups"] += 1
        answers = state["answers"]
        return answers[min(state["lookups"], len(answers)) - 1]

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        state["connects"].append((host, port))
        return _FakeStream(host, state)

    monkeypatch.setattr(A, "resolve_host", resolve)
    # Sockets are fake (connect_tcp above), so the real request path can run without any network.
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    monkeypatch.setattr(A.PinnedTransport, "handle_request", REAL_HANDLE_REQUEST)
    return state


def test_dns_rebinding_to_loopback_is_blocked_at_connect_time(rebinding):
    client = A._client()
    try:
        got = A.fetch(client, "http://rebind.example.com/rfp.pdf", 1 << 20)
    finally:
        client.close()
    assert rebinding["lookups"] == 2                         # validate_url, then the connect-time check
    assert got.status == "failed" and "blocked" in got.error and "127.0.0.1" in got.error
    assert rebinding["connects"] == []                       # no socket was ever opened, not even to the name


@pytest.mark.parametrize("private", ["10.0.0.7", "169.254.169.254", "::1", "192.168.1.5"])
def test_pinned_backend_refuses_any_private_answer(rebinding, private):
    rebinding["answers"] = [[private]]
    with pytest.raises(A.UnsafeURL):
        A.PinnedBackend().connect_tcp("rebind.example.com", 443)
    rebinding["answers"] = [[PUBLIC_IP, private]]            # one bad address among good ones: refused too
    with pytest.raises(A.UnsafeURL):
        A.PinnedBackend().connect_tcp("rebind.example.com", 443)
    assert rebinding["connects"] == []


def test_connection_is_pinned_to_the_validated_ip_keeping_host_and_sni(rebinding):
    rebinding["answers"] = [[PUBLIC_IP]]
    client = A._client()
    try:
        plain = A.fetch(client, "http://files.example.com/a.txt", 1 << 20)
        tls = A.fetch(client, "https://secure.example.com/b.txt", 1 << 20)
    finally:
        client.close()
    assert plain.status == "ok" and tls.status == "ok", (plain.error, tls.error)
    # sockets went to the validated IP literal, never to a host name httpcore would resolve itself
    assert rebinding["connects"] == [(PUBLIC_IP, 80), (PUBLIC_IP, 443)]
    # ... while the Host header and TLS SNI / certificate name stay the original host
    assert b"Host: files.example.com\r\n" in rebinding["sent"]
    assert b"Host: secure.example.com\r\n" in rebinding["sent"]
    assert rebinding["server_hostname"] == "secure.example.com"


def test_real_client_is_pinned_and_ignores_env_proxies(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:3128")
    client = A._client()
    try:
        assert isinstance(client._transport, A.PinnedTransport)
        assert isinstance(client._transport._pool._network_backend, A.PinnedBackend)
        assert not client._mounts                             # no proxy transport bypassing the pin
    finally:
        client.close()


@pytest.mark.parametrize("name", ["../../etc/passwd", "..\\..\\windows\\system32", "a/b/c.pdf", "evil\x00.pdf",
                                  "/abs/path.pdf", "..", ".", "", "....//....//x", "C:\\boot.ini", "\u202emalicious.pdf"])
def test_safe_filename_and_path_stay_inside(tmp_path, name):
    s = A.safe_filename(name)
    assert s and "/" not in s and "\\" not in s and "\x00" not in s and s not in (".", "..")
    p = A.safe_join(tmp_path, name, name)
    assert p.resolve().is_relative_to(tmp_path.resolve()) and p != tmp_path.resolve()


def test_safe_filename_keeps_extension_when_long():
    s = A.safe_filename("x" * 300 + ".pdf")
    assert len(s) <= 120 and s.endswith(".pdf")


def test_traversal_filename_from_server_is_contained(fresh_db, tmp_path):
    seed_sam("../../SAM-PATH", docs=[("rp", "../../../etc/passwd", 10)])
    web = Web()
    web.pdf(dl("rp"), make_pdf([["Plain page."]]), **{"content-disposition": 'attachment; filename="../../../../tmp/pwn.pdf"'})
    res = run(web, tmp_path, notice_id="../../SAM-PATH")
    assert res["attachments_parsed"] == 1
    r = rows("../../SAM-PATH")[0]
    assert Path(r["local_path"]).resolve().is_relative_to((tmp_path / "att").resolve())
    assert ".." not in Path(r["local_path"]).relative_to((tmp_path / "att").resolve()).as_posix()
    assert not (tmp_path / "tmp" / "pwn.pdf").exists()


def test_oversized_by_content_length_by_stream_and_by_listing(fresh_db, tmp_path):
    seed_sam("SAM-BIG", docs=[("cl", "big.pdf", 10), ("st", "stream.pdf", 10), ("ls", "listed.pdf", 50 * 1024 * 1024)])
    web = Web()
    reads = []

    def huge_body():
        for _ in range(64):
            reads.append(1)
            yield b"x" * 65536
    web.add(dl("cl"), lambda req: httpx.Response(200, headers={"content-type": "application/pdf",
                                                               "content-length": str(30 * 1024 * 1024)},
                                                 content=b"%PDF-1.4 tiny"))
    web.add(dl("st"), lambda req: httpx.Response(200, headers={"content-type": "application/pdf"}, content=huge_body()))
    res = run(web, tmp_path, notice_id="SAM-BIG", max_size_mb=1)
    got = {r["filename"]: r for r in rows("SAM-BIG")}
    assert got["big.pdf"]["status"] == "skipped_too_large" and "Content-Length" in got["big.pdf"]["error_message"]
    assert got["stream.pdf"]["status"] == "skipped_too_large" and "aborted" in got["stream.pdf"]["error_message"]
    assert len(reads) < 64                                  # stopped reading early
    assert got["listed.pdf"]["status"] == "skipped_too_large" and web.hits(dl("ls")) == 0
    assert res["attachments_skipped"] == 3 and res["attachments_failed"] == 0
    assert not any(Path(r["local_path"] or "").is_file() for r in got.values())


def test_unsupported_types_are_skipped(fresh_db, tmp_path):
    seed_sam("SAM-TYPE", docs=[("img", "photo.png", 10), ("html", "download", 10), ("zip", "pkg.zip", 10)])
    web = Web()
    web.add(dl("img"), lambda req: httpx.Response(200, content=b"\x89PNG....", headers={"content-type": "image/png"}))
    web.add(dl("html"), lambda req: httpx.Response(200, text="<!DOCTYPE html><html>login</html>",
                                                   headers={"content-type": "application/octet-stream"}))
    web.add(dl("zip"), lambda req: httpx.Response(200, content=b"PK\x03\x04zip", headers={"content-type": "application/zip"}))
    res = run(web, tmp_path, notice_id="SAM-TYPE")
    assert {r["status"] for r in rows("SAM-TYPE")} == {"skipped_unsupported"}
    assert res["attachments_skipped"] == 3
    # not re-fetched on the next run
    before = len(web.calls)
    run(web, tmp_path, notice_id="SAM-TYPE")
    assert len(web.calls) == before


def test_http_500_and_errors_fail_without_stopping_the_batch(fresh_db, tmp_path):
    seed_sam("SAM-ERR", docs=[("e500", "broken.pdf", 10), ("e404", "missing.pdf", 10), ("bad", "corrupt.pdf", 10),
                              ("ok", "good.pdf", 10)])
    web = Web()
    web.add(dl("e500"), lambda req: httpx.Response(500, text="boom"))
    web.add(dl("bad"), lambda req: httpx.Response(200, content=b"%PDF-1.7\n\x00\x01garbage",
                                                  headers={"content-type": "application/pdf"}))
    web.pdf(dl("ok"), make_pdf([["Rack and stack of all equipment is required."]]))
    res = run(web, tmp_path, notice_id="SAM-ERR")
    got = {r["filename"]: r for r in rows("SAM-ERR")}
    assert got["broken.pdf"]["status"] == "failed" and "HTTP 500" in got["broken.pdf"]["error_message"]
    assert web.hits(dl("e500")) == A.RETRIES + 1                    # bounded retries
    assert got["missing.pdf"]["status"] == "failed" and web.hits(dl("e404")) == 1   # 404: no retry
    assert got["corrupt.pdf"]["status"] in ("downloaded", "failed") and got["corrupt.pdf"]["error_message"]
    assert got["good.pdf"]["status"] == "parsed"
    assert res["ok"] and res["attachments_parsed"] == 1 and res["attachments_failed"] == 2
    assert [t["code"] for t in json.loads(opp("SAM-ERR")["pdf_traps_json"])] == ["onsite_install"]
    # failed files are retried on the next run; parsed ones are not
    run(web, tmp_path, notice_id="SAM-ERR")
    assert web.hits(dl("e500")) == 2 * (A.RETRIES + 1) and web.hits(dl("ok")) == 1


def test_timeouts_retry_then_fail(fresh_db, tmp_path):
    seed_sam("SAM-TO", docs=[("to", "slow.pdf", 10)])
    web = Web()

    def slow(req):
        raise httpx.ReadTimeout("too slow", request=req)
    web.add(dl("to"), slow)
    run(web, tmp_path, notice_id="SAM-TO")
    r = rows("SAM-TO")[0]
    assert r["status"] == "failed" and "ReadTimeout" in r["error_message"] and web.hits(dl("to")) == A.RETRIES + 1


def test_max_pages_truncation_recorded(fresh_db, tmp_path):
    seed_sam("SAM-PAGES", docs=[("pg", "long.pdf", 10)])
    web = Web()
    web.pdf(dl("pg"), make_pdf([[f"Page {i}."] for i in range(1, 6)] + [["A performance bond is required."]]))
    run(web, tmp_path, notice_id="SAM-PAGES", max_pages=2)
    r = rows("SAM-PAGES")[0]
    assert r["status"] == "parsed" and r["truncated"] is True and r["page_count"] == 6
    assert "Page 3" not in r["extracted_text"] and json.loads(r["trap_badges_json"]) == []


def test_scanned_pdf_without_text_is_downloaded_not_parsed(fresh_db, tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_traps.shutil, "which", lambda name: None)    # no pdftotext either
    seed_sam("SAM-SCAN", docs=[("sc", "scan.pdf", 10)])
    web = Web()
    web.pdf(dl("sc"), make_pdf([[], []]))
    res = run(web, tmp_path, notice_id="SAM-SCAN")
    r = rows("SAM-SCAN")[0]
    assert r["status"] == "downloaded" and r["error_message"] and r["local_path"]
    assert res["no_text"] == 1 and opp("SAM-SCAN")["pdf_attachments_parsed"] is None
    run(web, tmp_path, notice_id="SAM-SCAN")
    assert web.hits(dl("sc")) == 1                         # not downloaded again without --force


def test_sam_api_key_sent_only_to_api_sam_gov_and_never_stored(fresh_db, tmp_path, monkeypatch):
    from scanner.config import settings
    monkeypatch.setattr(settings, "sam_api_key", "SUPERSECRETKEY")
    seed_sam("SAM-KEY")
    web = Web()
    seen = []

    def api(req):
        seen.append(str(req.url))
        return httpx.Response(503)
    web.add("https://api.sam.gov/prod/opportunities/v1/noticedesc/file.pdf", api)
    web.pdf("https://cdn.example.test/k.pdf", make_pdf([["x"]]))
    opts = A.Options(tmp_path / "att", 1 << 20, 5, 10_000, False, utcnow())
    client = web.client()
    A.process_candidate(client, "SAM-KEY", A.Candidate("sam", "https://api.sam.gov/prod/opportunities/v1/noticedesc/file.pdf"), opts)
    A.process_candidate(client, "SAM-KEY", A.Candidate("sam", "https://cdn.example.test/k.pdf"), opts)
    assert seen and all("api_key=SUPERSECRETKEY" in u for u in seen)
    assert not any("SUPERSECRETKEY" in c for c in web.calls if "cdn.example.test" in c)
    for r in rows("SAM-KEY"):
        assert "SUPERSECRETKEY" not in json.dumps(r, default=str)


# ------------------------------------------------------------ selection ---

def test_selection_filters_score_status_active_and_source(fresh_db):
    seed_sam("HI-BID", score=95, label="bid")
    seed_sam("MID-NEW", score=60)
    seed_sam("LOW-REV", score=20, label="research")
    seed_sam("EXPIRED", score=99, deadline_days=-3)
    seed_sam("CANCELLED", score=98, sam_cancelled_at=utcnow())
    gid = seed_gpr("PE-333-NONST-2027-2", [], score=50)
    with engine.connect() as conn:
        ids = lambda **kw: [r["notice_id"] for r in A.select_notices(conn, **kw)]  # noqa: E731
        assert ids(limit=50)[:2] == ["EXPIRED", "CANCELLED"]
        assert ids(active_only=True) == ["HI-BID", "MID-NEW", gid, "LOW-REV"]
        assert ids(min_score=55, active_only=True) == ["HI-BID", "MID-NEW"]
        assert ids(statuses="bid") == ["HI-BID"]
        assert set(ids(statuses=["review", "new"], active_only=True)) == {"MID-NEW", "LOW-REV", gid}
        assert ids(source="gpr") == [gid]
        assert gid not in ids(source="sam")
        assert ids(limit=2) == ["EXPIRED", "CANCELLED"]
        assert ids(notice_id="MID-NEW") == ["MID-NEW"] and ids(notice_id="nope") == []
    # selection is read-only: everything is still there, nothing hidden
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == 6


def test_unknown_notice_and_bad_options(fresh_db, tmp_path):
    res = run(Web(), tmp_path, notice_id="DOES-NOT-EXIST")
    assert res["notices_scanned"] == 0 and "not found" in res["errors"][0]
    with pytest.raises(ValueError):
        A.run(source="ftp")
    with pytest.raises(ValueError):
        A.run(max_size_mb=0)


# -------------------------------------------------------- schema upgrade ---

def test_ensure_schema_adds_tables_and_columns_keeping_rows(fresh_db):
    seed_sam("OLD-1")
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE lead_attachments"))
        conn.execute(text("DROP TABLE attachment_sync_runs"))
        for col in ("pdf_traps_json", "pdf_brands_json", "pdf_td_synnex_tier", "pdf_attachments_parsed",
                    "pdf_parsed_at", "pdf_checked_at"):
            conn.execute(text(f"ALTER TABLE opportunities DROP COLUMN {col}"))
    from sqlalchemy import inspect
    from scanner.db import ensure_schema
    ensure_schema()
    ensure_schema()                                      # idempotent
    with engine.connect() as conn:
        insp = inspect(conn)
        assert {"lead_attachments", "attachment_sync_runs"} <= set(insp.get_table_names())
        cols = {c["name"] for c in insp.get_columns("opportunities")}
        assert {"pdf_traps_json", "pdf_brands_json", "pdf_td_synnex_tier", "pdf_attachments_parsed",
                "pdf_parsed_at", "pdf_checked_at"} <= cols
        row = conn.execute(select(opportunities).where(opportunities.c.notice_id == "OLD-1")).one()
    assert row.title == "Laptops for OLD-1" and row.pdf_traps_json is None


# ------------------------------------------------------------------- API ---

def test_api_requires_auth(fresh_db):
    c = TestClient(app_())
    assert c.get("/api/attachments/status").status_code == 401
    assert c.get("/api/opportunities/X/attachments").status_code == 401
    assert c.post("/api/attachments/fetch", json={}).status_code == 401
    assert c.post("/api/attachments/fetch", json={}, headers={"Authorization": "Bearer wrong"}).status_code == 401


def app_():
    from scanner.api import app
    return app


def test_api_attachments_status_and_fetch(fresh_db, tmp_path, monkeypatch):
    from scanner.config import settings
    monkeypatch.setattr(settings, "attachments_dir", tmp_path / "api-att")
    seed_sam("SAM-API", docs=[("ra", "RFP.pdf", 100)])
    web = Web()
    web.pdf(dl("ra"), make_pdf(TRAP_PDF_PAGES))
    monkeypatch.setattr(A, "_client", web.client)
    c = TestClient(app_())

    assert c.get("/api/opportunities/NOPE/attachments", headers=HDR).status_code == 404
    empty = c.get("/api/opportunities/SAM-API/attachments", headers=HDR).json()
    assert empty["attachments"] == [] and empty["pdf_traps"] == [] and empty["pdf_td_synnex_tier"] is None

    r = c.post("/api/attachments/fetch", json={"notice_id": "SAM-API"}, headers=HDR)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["attachments_parsed"] == 1 and body["status"] == "completed" and body["run_id"]
    assert (tmp_path / "api-att").is_dir()

    d = c.get("/api/opportunities/SAM-API/attachments", headers=HDR).json()
    assert d["pdf_td_synnex_tier"] == "direct" and d["pdf_attachments_parsed"] == 1
    assert "mandatory_prebid_passed" in d["pdf_trap_codes"]
    assert d["attachments"][0]["status"] == "parsed" and d["attachments"][0]["trap_badges"]
    assert "extracted_text" not in d["attachments"][0]
    assert {"title", "department", "pdf_traps[].evidence_snippet", "attachments[].filename"} <= set(d["untrusted_fields"])
    assert d["untrusted_notice"]
    full = c.get("/api/opportunities/SAM-API/attachments", params={"include_text": "true"}, headers=HDR).json()
    assert full["attachments"][0]["extracted_text"].startswith("<<<AGENCY TEXT")
    assert "attachments[].extracted_text" in full["untrusted_fields"]

    s = c.get("/api/attachments/status", headers=HDR).json()
    assert s["attachments_total"] == 1 and s["attachments_by_status"]["parsed"] == 1
    assert s["leads_with_parsed_pdfs"] == 1 and s["trap_counts"]["mandatory_prebid_passed"] == 1
    assert s["leads_by_td_synnex_tier"] == {"direct": 1}
    assert s["recent_runs"][0]["id"] == body["run_id"] and s["recent_runs"][0]["status"] == "completed"

    # idempotent second call, bad body, unknown notice
    again = c.post("/api/attachments/fetch", json={"notice_id": "SAM-API"}, headers=HDR).json()
    assert again["unchanged"] == 1 and again["attachments_parsed"] == 0
    assert c.post("/api/attachments/fetch", json={"limit": 0}, headers=HDR).status_code == 422
    assert c.post("/api/attachments/fetch", json={"source": "ftp"}, headers=HDR).status_code == 422
    assert c.post("/api/attachments/fetch", json={"bogus": 1}, headers=HDR).status_code == 422
    assert c.post("/api/attachments/fetch", json={"notice_id": "NOPE"}, headers=HDR).status_code == 404

    # the lead page also labels the new pdf_* columns as agency text
    lead = c.get("/opportunities/SAM-API", headers=HDR).json()
    assert "opportunity.pdf_traps_json" in lead["untrusted_fields"]
    assert lead["opportunity"]["pdf_td_synnex_tier"] == "direct"


def test_api_fetch_with_no_body_uses_defaults(fresh_db, tmp_path, monkeypatch):
    from scanner.config import settings
    monkeypatch.setattr(settings, "attachments_dir", tmp_path / "x")
    monkeypatch.setattr(A, "_client", Web().client)
    r = TestClient(app_()).post("/api/attachments/fetch", headers=HDR)
    assert r.status_code == 200 and r.json()["notices_scanned"] == 0


# ------------------------------------------------------------------- CLI ---

def test_cli_help():
    out = subprocess.run([sys.executable, "-m", "scanner", "fetch-attachments", "--help"], cwd=ROOT,
                         capture_output=True, text=True, timeout=60, env={**os.environ})
    assert out.returncode == 0, out.stderr
    for flag in ("--min-score", "--status", "--active-only", "--notice-id", "--source", "--limit",
                 "--attachments-dir", "--max-size-mb", "--max-pages", "--force"):
        assert flag in out.stdout


def test_cli_end_to_end(fresh_db, tmp_path, monkeypatch, capsys):
    seed_sam("SAM-CLI", score=88, docs=[("rc", "RFP.pdf", 100)], label="bid")
    web = Web()
    web.pdf(dl("rc"), make_pdf(TRAP_PDF_PAGES))
    monkeypatch.setattr(A, "_client", web.client)
    from scanner.cli import main
    main(["fetch-attachments", "--status", "bid,review", "--active-only", "--min-score", "50", "--source", "sam",
          "--limit", "5", "--attachments-dir", str(tmp_path / "cli"), "--max-size-mb", "5", "--max-pages", "10",
          "--json"])
    res = json.loads(capsys.readouterr().out)
    assert res["notices_scanned"] == 1 and res["attachments_parsed"] == 1 and res["limits"]["max_pages"] == 10
    assert any((tmp_path / "cli").rglob("*.pdf"))
    main(["fetch-attachments", "--notice-id", "SAM-CLI", "--attachments-dir", str(tmp_path / "cli")])
    text_out = capsys.readouterr().out
    assert "1 already parsed" in text_out
    main(["fetch-attachments", "--notice-id", "SAM-CLI", "--attachments-dir", str(tmp_path / "cli"), "--force"])
    assert "1 parsed" in capsys.readouterr().out and web.hits(dl("rc")) == 2
