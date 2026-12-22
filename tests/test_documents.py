"""Attachment reading: text extraction, candidate selection, document-aware
scoring, the cycle step and the API."""
import io
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import cycle, documents, ingest, notify, scoring
from scanner.config import load_profiles
from scanner.db import document_checks, engine, metadata, notice_documents, scores

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
NOW = datetime.now(timezone.utc)
SOW = ("STATEMENT OF WORK. The contractor shall remove existing carpet and install luxury vinyl "
       "plank flooring in Building 4. Flooring work includes floor preparation, new carpet tile in "
       "offices and rubber base. All flooring shall meet the specification. Carpet removal and "
       "disposal is included. ") * 3


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


@pytest.fixture(scope="module")
def profile():
    return load_profiles()["pardo-digital"]


def notice(nid="g1", **kw):
    # general construction code + building PSC, title says nothing about floors:
    # 8 + 6 = 14 points, just under min_relevance 15 -> "not relevant" today
    row = {
        "notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": "B422 Breakroom Interior Work",
        "department": "DOD", "subtier": None, "office": "Robins AFB", "posted_at": NOW - timedelta(days=1),
        "type": "Combined Synopsis/Solicitation", "base_type": "Combined Synopsis/Solicitation",
        "set_aside_code": "SBA", "set_aside": "Total Small Business", "response_deadline": NOW + timedelta(days=20),
        "naics": "236220", "psc": "Z2AA", "pop_city": "Warner Robins", "pop_state": "GA", "pop_zip": None,
        "office_state": "GA", "active": "Yes", "contact_name": None, "contact_email": None,
        "contact_phone": None, "link": f"https://sam.gov/opp/{nid}/view", "description": "See attached.",
        "source": "bulk_csv",
    }
    row.update(kw)
    return row


def seed(*rows):
    ingest.upsert([dict(r) for r in rows], {"SDVOSBC", "SBA"})
    return scoring.score_all(load_profiles())


def fake_sam(monkeypatch, files):
    """files: notice_id -> [(name, content)]"""
    blobs = {}

    def list_resources(_client, notice_id):
        out = []
        for i, (name, data) in enumerate(files.get(notice_id, [])):
            rid = f"{notice_id}-r{i}"
            blobs[rid] = data
            out.append({"resourceId": rid, "name": name, "type": "file", "size": len(data),
                        "postedDate": "2026-11-20T10:00:00Z", "accessLevel": "public", "deletedFlag": "0"})
        return out
    monkeypatch.setattr(documents, "list_resources", list_resources)
    monkeypatch.setattr(documents, "_download", lambda _c, rid: blobs[rid])


def score_of(nid="g1"):
    with engine.connect() as conn:
        return conn.execute(select(scores).where(scores.c.notice_id == nid)).one()


# ------------------------------------------------------------ extraction ---

def test_docx_text():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:body><w:p><w:r><w:t>Install carpet &amp; "
                                        "VCT</w:t></w:r></w:p><w:p><w:r><w:t>Second line</w:t></w:r></w:p></w:body></w:document>")
    text = documents.extract_text(buf.getvalue(), "docx")
    assert "Install carpet & VCT" in text and "Second line" in text


def test_old_word_doc_text():
    data = (b"\xd0\xcf\x11\xe0" + b"\x00" * 50
            + "Remove and replace carpet tile in room 12".encode("utf-16-le") + b"\x01\x02")
    assert "Remove and replace carpet tile" in documents.extract_text(data, "doc")


def test_pdf_text():
    pypdf = pytest.importorskip("pypdf")
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    w = pypdf.PdfWriter()
    page = w.add_blank_page(612, 792)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): w._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 72 700 Td (Install luxury vinyl plank flooring) Tj ET")
    page[NameObject("/Contents")] = w._add_object(stream)
    out = io.BytesIO()
    w.write(out)
    assert "luxury vinyl plank flooring" in documents.extract_text(out.getvalue(), "pdf")


def test_file_type():
    assert documents.file_type("A04 SOW 12445127B0004.pdf", None) == "pdf"
    assert documents.file_type("Questions.doc", ".doc") == "doc"
    assert documents.file_type(None, ".docx") == "docx"


# ---------------------------------------------------------------- scoring ---

def test_document_text_can_make_a_notice_relevant(profile):
    opp = notice()
    assert scoring.score_notice(opp, profile)["rejected_by"] == "not_relevant"
    after = scoring.score_notice(opp, profile, doc_text=SOW)
    assert after["bucket"] in ("maybe", "interested"), after["reasons"]
    assert any("in documents (" in r for r in after["reasons"])


def test_boilerplate_mentions_do_not_count(profile):
    # "website" twice (SAM website, agency website) is below min_mentions 3
    opp = notice(naics="541512", psc="DA01", title="Support Services", pop_state=None, pop_city=None)
    s = scoring.score_notice(opp, profile, doc_text="Register at the SAM website. See the agency website.")
    assert not any("in documents" in r for r in s["reasons"])


def test_document_points_are_capped(profile):
    words = " ".join(["flooring carpet vinyl lvt vct laminate hardwood"] * 5)
    s = scoring.score_notice(notice(), profile, doc_text=words)
    doc_pts = sum(float(r.split()[0]) for r in s["reasons"] if "in documents" in r and r.startswith("+"))
    assert 0 < doc_pts <= profile["documents"]["max_points"]


def test_negative_words_in_documents_flag_but_do_not_subtract(profile):
    opp = notice(naics="541512", psc="DA01", title="Cloud Hosting Services", pop_state=None, pop_city=None)
    plain = scoring.score_notice(opp, profile)
    s = scoring.score_notice(opp, profile, doc_text="top secret clearance. " * 5)
    assert s["score"] == plain["score"]
    assert any(r.startswith("⚑ 'top secret' mentioned in documents (5x)") for r in s["reasons"])
    strict = {**profile, "documents": {**profile["documents"], "negative_weight": 1}}
    assert scoring.score_notice(opp, strict, doc_text="top secret clearance. " * 5)["score"] < plain["score"]


def test_old_document_text_is_purged(monkeypatch):
    seed(notice("g1"))
    fake_sam(monkeypatch, {"g1": [("SOW.txt", SOW.encode())]})
    documents.run(load_profiles())
    assert documents.purge_old(NOW + timedelta(days=60)) == 1
    with engine.connect() as conn:
        r = conn.execute(select(notice_documents)).one()
    assert r.text is None and r.name == "SOW.txt"


def test_documents_ignored_when_disabled(profile):
    off = {**profile, "documents": {"enabled": False}}
    assert scoring.score_notice(notice(), off, doc_text=SOW)["rejected_by"] == "not_relevant"


# ---------------------------------------------------- candidates + run ---

def test_candidates_pick_code_hits_and_skip_hopeless():
    seed(notice("g1"),
         notice("tx", pop_state="TX", pop_city="Austin", office_state="TX"),       # flooring outside states
         notice("nocode", naics="999999", psc="X1", title="Lease of office space"),  # no code hit
         notice("old", response_deadline=NOW - timedelta(days=1)))
    assert documents.candidates(load_profiles()) == ["g1"]


def test_run_reads_files_rescores_and_does_not_repeat(monkeypatch):
    seed(notice("g1"))
    assert score_of().rejected_by == "not_relevant"
    fake_sam(monkeypatch, {"g1": [("A04 SOW.txt", SOW.encode()), ("Wage Determination.pdf", b"x"),
                                  ("drawing.dwg", b"x")]})
    stats = documents.run(load_profiles())
    assert stats["checked"] == 1 and stats["files_read"] == 1
    with engine.connect() as conn:
        rows = {r.name: r for r in conn.execute(select(notice_documents))}
        check = conn.execute(select(document_checks)).one()
    assert rows["A04 SOW.txt"].status == "ok" and rows["A04 SOW.txt"].chars > 200
    assert rows["Wage Determination.pdf"].status == "skipped"
    assert rows["drawing.dwg"].status == "skipped"
    assert check.status == "ok" and check.files == 1 and check.notice_version == 1
    assert score_of().profile_hash == "stale"
    scoring.score_all(load_profiles())
    s = score_of()
    assert s.bucket in ("maybe", "interested") and any("in documents" in r for r in s.reasons)
    assert documents.candidates(load_profiles()) == []      # same version: not again


def test_amendment_rechecks_and_keeps_already_read_files(monkeypatch):
    seed(notice("g1"))
    fake_sam(monkeypatch, {"g1": [("SOW.txt", SOW.encode())]})
    documents.run(load_profiles())
    calls = []
    orig = documents._download
    monkeypatch.setattr(documents, "_download", lambda c, rid: calls.append(rid) or orig(c, rid))
    ingest.upsert([notice("g1", response_deadline=NOW + timedelta(days=30))], {"SBA"})
    scoring.score_all(load_profiles())
    assert documents.candidates(load_profiles()) == ["g1"]
    documents.run(load_profiles())
    assert calls == []       # the unchanged SOW was not downloaded again
    with engine.connect() as conn:
        assert len(conn.execute(select(notice_documents)).all()) == 1


def test_sam_outage_is_recorded_not_raised():
    seed(notice("g1"))
    stats = documents.run(load_profiles())     # conftest blocks the network
    assert stats["errors"] == 1
    with engine.connect() as conn:
        assert conn.execute(select(document_checks)).one().status == "error"


def test_cycle_survives_document_step_failure(monkeypatch):
    monkeypatch.setattr(ingest, "ingest_bulk", lambda: {"skipped": "x"})
    monkeypatch.setattr(ingest, "ingest_api", lambda: {})
    monkeypatch.setattr(notify, "run", lambda p, digest, dry_run: {"ok": True})

    def boom(_p):
        raise RuntimeError("sam.gov down")
    monkeypatch.setattr(documents, "run", boom)
    out = cycle.run_cycle(trigger="test")
    assert out["documents"].startswith("error: RuntimeError") and out["notify"] == {"ok": True}


# -------------------------------------------------------------------- API ---

def test_api_lists_documents_and_serves_text_to_bots(monkeypatch):
    seed(notice("g1"))
    fake_sam(monkeypatch, {"g1": [("SOW.txt", SOW.encode())]})
    documents.run(load_profiles())
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        d = c.get("/opportunities/g1", headers=BOT).json()
        assert d["document_check"]["files"] == 1
        assert d["documents"][0]["name"] == "SOW.txt" and "text" not in d["documents"][0]
        assert d["documents"][0]["url"].startswith(
            "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/")
        t = c.get("/opportunities/g1/documents", headers=BOT).json()
        assert "luxury vinyl plank" in t["documents"][0]["text"]
        # Agency text is fenced and labeled untrusted by default (scanner/untrusted.py).
        assert t["documents"][0]["text"].startswith("<<<AGENCY TEXT") and "documents[].text" in t["untrusted_fields"]
        t = c.get("/opportunities/g1/documents?max_chars=50&fenced=false", headers=BOT).json()
        assert len(t["documents"][0]["text"]) == 50 and t["documents"][0]["text_truncated"]
        assert c.get("/opportunities/g1/documents").status_code == 401
        assert c.get("/opportunities/nope/documents", headers=BOT).status_code == 404


def test_sf30_amendment_forms_are_read(monkeypatch):
    seed(notice("g1"))
    amd = ("AMENDMENT OF SOLICITATION. Block 14: the due date is extended to December 14. "
           "Question 13: the minimum wage floor is now EO 13658. ") * 4
    fake_sam(monkeypatch, {"g1": [("SF30 Amendment 0002.pdf", amd.encode()), ("SF 1449.pdf", b"x"),
                                  ("A04 SOW.txt", SOW.encode())]})
    monkeypatch.setattr(documents, "extract_text", lambda data, ftype: data.decode())
    documents.run(load_profiles())
    with engine.connect() as conn:
        rows = {r.name: r for r in conn.execute(select(notice_documents))}
    assert rows["SF30 Amendment 0002.pdf"].status == "ok"
    # Dec 22: the SF-1449 is read too (for commercial buys it holds the line items)
    assert rows["SF 1449.pdf"].status != "skipped"


def test_sf30_skipped_under_the_old_rule_is_read_on_the_next_check(monkeypatch):
    seed(notice("g1"))
    amd = ("Block 14: questions and answers are attached; the price range is $46,000 to $63,000. ") * 4
    fake_sam(monkeypatch, {"g1": [("SF-30 0001.pdf", amd.encode())]})
    monkeypatch.setattr(documents, "extract_text", lambda data, ftype: data.decode())
    with engine.begin() as conn:   # what the old rule left behind
        conn.execute(notice_documents.insert().values(
            notice_id="g1", resource_id="g1-r0", name="SF-30 0001.pdf", kind="file", file_type="pdf",
            status="skipped", detail="boilerplate (wage determination / forms)", chars=0))
    documents.run(load_profiles())
    with engine.connect() as conn:
        row = conn.execute(select(notice_documents)).one()
    assert row.status == "ok" and "$46,000" in row.text
