"""Jev second opinion (shadow mode): candidates, calls, storage, report, API.
Jev itself is faked with httpx.MockTransport; nothing leaves the machine."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import cycle, documents, ingest, jev, notify, scoring
from scanner.config import load_profiles, settings
from scanner.db import document_checks, engine, feedback, jev_assessments, metadata, scores

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
NOW = datetime.now(timezone.utc)
SOW = "Remove existing carpet and install luxury vinyl plank flooring throughout Building 4. " * 10


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    monkeypatch.setattr(settings, "jev_api_key", "test-jev-key")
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


def seed(*rows):
    ingest.upsert([dict(r) for r in rows], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())


def read_docs(monkeypatch, files):
    def list_resources(_c, nid):
        return [{"resourceId": f"{nid}-r0", "name": "SOW.txt", "type": "file", "size": 10,
                 "postedDate": "2026-11-20T10:00:00Z", "accessLevel": "public"}] if nid in files else []
    monkeypatch.setattr(documents, "list_resources", list_resources)
    monkeypatch.setattr(documents, "_download", lambda _c, rid: files[rid.rsplit("-", 1)[0]].encode())
    documents.run(load_profiles())


JEV_ANSWER = {
    "model": "jev-1.14.0",
    "answers": {
        "fit": {"type": "score", "score": 2.7, "confidence": 0.8, "legend": {"0": "a", "1": "b", "2": "c", "3": "d"},
                "probabilities": {"0": 0, "1": 0.05, "2": 0.2, "3": 0.75}},
        "flooring_main": {"type": "noul", "noul": 0.96},
        "it_remote": {"type": "noul", "noul": 0.02},
        "line": {"type": "choice", "choice": "flooring", "confidence": 0.9,
                 "probabilities": {"flooring": 0.93, "cloud_it": 0.02, "other": 0.05}},
    },
    "usage": {"input_tokens": 1200, "output_tokens": 80},
}


def fake_jev(seen, status=200, answer=JEV_ANSWER):
    def handler(request: httpx.Request):
        body = json.loads(request.content)
        seen.append({"auth": request.headers.get("authorization"), **body})
        return httpx.Response(status, json=answer if status == 200 else {"error": "nope"})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_skipped_without_key(monkeypatch):
    monkeypatch.setattr(settings, "jev_api_key", "")
    assert jev.run(load_profiles()) == {"skipped": "no JEV_API_KEY"}


def test_waits_for_documents_then_assesses_with_them(monkeypatch):
    seed(notice("f1"))
    assert jev.candidates(load_profiles()) == [("f1", "pardo-digital")]   # rated on the description first
    read_docs(monkeypatch, {"f1": SOW})
    assert jev.candidates(load_profiles()) == [("f1", "pardo-digital")]
    seen = []
    stats = jev.run(load_profiles(), client=fake_jev(seen))
    assert stats["assessed"] == 1 and stats["input_tokens"] == 1200 and stats["est_cost_usd"] > 0
    call = seen[0]
    assert call["auth"] == "Bearer test-jev-key" and call["model"] == settings.jev_model
    assert set(call["questions"]) == {"fit", "flooring_main", "it_remote", "cots_it", "line", "lane"}   # lane: menu (shadow)
    assert "luxury vinyl plank" in call["state"] and "TITLE: Replace Flooring" in call["state"]
    with engine.connect() as conn:
        r = conn.execute(select(jev_assessments)).one()
    assert r.fit == 90.0 and r.flooring_main == 0.96 and r.line == "flooring" and r.error is None
    assert r.doc_chars > 0 and r.model == "jev-1.14.0"
    assert jev.candidates(load_profiles()) == []         # same text: not asked again


def test_shadow_mode_does_not_change_scores(monkeypatch):
    seed(notice("f1"))
    read_docs(monkeypatch, {"f1": SOW})
    scoring.score_all(load_profiles())
    with engine.connect() as conn:
        before = conn.execute(select(scores.c.score, scores.c.bucket)).one()
    jev.run(load_profiles(), client=fake_jev([]))
    scoring.score_all(load_profiles(), rescore=True)
    with engine.connect() as conn:
        assert conn.execute(select(scores.c.score, scores.c.bucket)).one() == before


def test_amendment_triggers_reassessment(monkeypatch):
    seed(notice("f1"))
    read_docs(monkeypatch, {"f1": SOW})
    jev.run(load_profiles(), client=fake_jev([]))
    ingest.upsert([notice("f1", response_deadline=NOW + timedelta(days=40))], {"SDVOSBC"})
    scoring.score_all(load_profiles())
    read_docs(monkeypatch, {"f1": SOW})                  # documents re-checked for v2
    assert jev.candidates(load_profiles()) == [("f1", "pardo-digital")]


def test_errors_are_stored_and_retried(monkeypatch):
    seed(notice("f1"))
    read_docs(monkeypatch, {"f1": SOW})
    stats = jev.run(load_profiles(), client=fake_jev([], status=401))
    assert stats["errors"] == 1
    with engine.connect() as conn:
        assert "401" in conn.execute(select(jev_assessments.c.error)).scalar()
    assert jev.candidates(load_profiles()) == [("f1", "pardo-digital")]   # retried next cycle


def test_report_rescues_doubts_and_labels(monkeypatch):
    seed(notice("good"), notice("rej", naics="236220", psc="Z2AA", title="Building 5 Renovation"))
    read_docs(monkeypatch, {"good": SOW, "rej": SOW})
    low = json.loads(json.dumps(JEV_ANSWER))
    low["answers"]["fit"]["score"] = 0.3
    jev.run(load_profiles(), client=fake_jev([], answer=low), notice_ids=["good"])
    jev.run(load_profiles(), client=fake_jev([]), notice_ids=["rej"])
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="good", profile_id="pardo-digital",
                                             label="interested", author=settings.dashboard_user))
    rep = jev.report("pardo-digital")
    assert [r["notice_id"] for r in rep["rescues"]] == ["rej"]     # rules rejected, Jev 90
    assert [r["notice_id"] for r in rep["doubts"]] == ["good"]     # rules match, Jev 10
    assert rep["labels"] == {"count": 1, "avg_fit_when_interested": 10.0, "avg_fit_when_not": None}
    assert rep["input_tokens_30d"] == 2400


def test_cycle_runs_jev_and_survives_failure(monkeypatch):
    monkeypatch.setattr(ingest, "ingest_bulk", lambda: {"skipped": "x"})
    monkeypatch.setattr(ingest, "ingest_api", lambda: {})
    monkeypatch.setattr(notify, "run", lambda p, digest, dry_run: {"ok": True})

    def boom(_p):
        raise RuntimeError("jev down")
    monkeypatch.setattr(jev, "run", boom)
    out = cycle.run_cycle(trigger="test")
    assert out["jev"].startswith("error: RuntimeError") and out["notify"] == {"ok": True}


IT_SOW = "Provide cloud software as a service platform, hosting, help desk and data migration. " * 10


def it_answer(it_remote):
    a = json.loads(json.dumps(JEV_ANSWER))
    a["answers"]["it_remote"]["noul"] = it_remote
    a["answers"]["flooring_main"]["noul"] = 0.01
    a["answers"]["line"]["choice"] = "cloud_it"
    return a


def it_notice(nid, state="KS"):
    # no remote/cloud/software words: lane B's remote rule alone would pass those
    return notice(nid, title="IT Help Desk and Desktop Support Services", naics="541511",
                  psc="DA01", set_aside_code="SBA", pop_state=state, pop_city="Topeka", office_state=state,
                  description="Help desk and desktop support for agency staff at the Topeka office. " * 5)


def bucket_of(nid):
    with engine.connect() as conn:
        return conn.execute(select(scores.c.bucket, scores.c.rejected_by, scores.c.reasons)
                            .where(scores.c.notice_id == nid)).one()


def test_remote_it_out_of_state_passes_when_jev_says_remote(monkeypatch):
    seed(it_notice("it1"))
    assert bucket_of("it1").rejected_by == "geography"
    read_docs(monkeypatch, {"it1": IT_SOW})              # geography rejects on IT are read now
    assert jev.candidates(load_profiles()) == [("it1", "pardo-digital")]
    stats = jev.run(load_profiles(), client=fake_jev([], answer=it_answer(0.85)))
    assert stats["rescore"] == 1
    scoring.score_all(load_profiles())
    b = bucket_of("it1")
    assert b.rejected_by is None and b.bucket != "not_useful"
    assert any("Jev rates it remote-capable IT (85%)" in r for r in b.reasons)


def test_remote_it_stays_rejected_when_jev_says_on_site(monkeypatch):
    seed(it_notice("it2"))
    read_docs(monkeypatch, {"it2": IT_SOW})
    jev.run(load_profiles(), client=fake_jev([], answer=it_answer(0.2)))
    scoring.score_all(load_profiles())
    b = bucket_of("it2")
    assert b.rejected_by == "geography" and "Jev: remote-capable IT 20%" in " ".join(b.reasons)


def test_flooring_out_of_state_never_rescued(monkeypatch):
    seed(notice("fl", pop_state="ND", pop_city="Minot", office_state="ND"))
    assert bucket_of("fl").rejected_by == "geography"
    assert documents.candidates(load_profiles()) == []   # on-site track: not even read
    jev.run(load_profiles(), client=fake_jev([], answer=it_answer(0.99)), notice_ids=["fl"])
    scoring.score_all(load_profiles(), rescore=True)
    assert bucket_of("fl").rejected_by == "geography"


def test_list_sorts_and_shows_jev(monkeypatch):
    seed(notice("a"), notice("b"))
    read_docs(monkeypatch, {"a": SOW, "b": SOW})
    low = json.loads(json.dumps(JEV_ANSWER)); low["answers"]["fit"]["score"] = 0.3
    jev.run(load_profiles(), client=fake_jev([], answer=low), notice_ids=["a"])
    jev.run(load_profiles(), client=fake_jev([]), notice_ids=["b"])
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        items = c.get("/opportunities", params={"sort": "jev"}, headers=BOT).json()["items"]
    assert [i["notice_id"] for i in items] == ["b", "a"]


def test_api_exposes_jev(monkeypatch):
    seed(notice("f1"))
    read_docs(monkeypatch, {"f1": SOW})
    jev.run(load_profiles(), client=fake_jev([]))
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        d = c.get("/opportunities/f1", headers=BOT).json()
        assert d["jev"]["fit"] == 90.0 and d["jev"]["line"] == "flooring"
        items = c.get("/opportunities", headers=BOT).json()["items"]
        assert items[0]["jev_fit"] == 90.0 and items[0]["jev_flooring_main"] == 0.96
        rep = c.get("/jev", headers=BOT).json()
        assert rep["assessed"] == 1 and rep["mode"] == "active" and rep["enabled"] is True
        assert c.get("/jev").status_code == 401


def fit_answer(score):
    a = json.loads(json.dumps(JEV_ANSWER))
    a["answers"]["fit"]["score"] = score          # fit = 100 * score / 3
    return a


def test_active_mode_drops_match_jev_rates_low(monkeypatch):
    seed(notice("m1", set_aside_code="SBA"))
    assert bucket_of("m1").bucket != "not_useful"
    stats = jev.run(load_profiles(), client=fake_jev([], answer=fit_answer(0.3)), notice_ids=["m1"])
    assert stats["rescore"] == 1
    scoring.score_all(load_profiles())
    b = bucket_of("m1")
    assert b.bucket == "not_useful" and b.rejected_by == "jev"
    assert any("Jev rates it not Pardo's work (fit 10" in r for r in b.reasons)


def test_active_mode_promotes_keyword_miss(monkeypatch):
    # in-state, SDVOSB, but nothing the keywords recognise
    seed(notice("p1", title="Annual Support Agreement", naics="999999", psc="R999",
                description="Vendor shall provide support as described."))
    assert bucket_of("p1").rejected_by == "not_relevant"
    assert ("p1", "pardo-digital") in jev.candidates(load_profiles())   # rated even without documents
    jev.run(load_profiles(), client=fake_jev([], answer=fit_answer(2.7)), notice_ids=["p1"])
    scoring.score_all(load_profiles())
    with engine.connect() as conn:
        r = conn.execute(select(scores).where(scores.c.notice_id == "p1")).one()
    assert r.bucket == "interested" and r.score == 90.0 and r.rejected_by is None
    assert any("Jev rates it a strong fit" in x for x in r.reasons)


def test_promotion_never_overrides_hard_rules(monkeypatch):
    seed(notice("h1", response_deadline=NOW + timedelta(days=1)), notice("h2", pop_state="ND", pop_city="Minot", office_state="ND"))
    jev.run(load_profiles(), client=fake_jev([]), notice_ids=["h1", "h2"])   # fit 90, flooring
    scoring.score_all(load_profiles(), rescore=True)
    assert bucket_of("h1").rejected_by == "deadline_too_close"
    assert bucket_of("h2").rejected_by == "geography"


def test_shadow_mode_ignores_fit(monkeypatch):
    profiles = load_profiles()
    prof = json.loads(json.dumps(profiles["pardo-digital"], default=str))
    prof["jev"]["mode"] = "shadow"
    opp = notice("s1", set_aside_code="SBA")
    opp["version"] = 1
    assert scoring.score_notice(opp, prof, jev={"fit": 5})["bucket"] != "not_useful"
    prof["jev"]["mode"] = "active"
    assert scoring.score_notice(opp, prof, jev={"fit": 5})["rejected_by"] == "jev"


def test_list_can_hide_notices_i_passed_on():
    seed(notice("keep"), notice("nobid"), notice("later"))
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="nobid", profile_id="pardo-digital",
                                             label="no_bid", author=settings.dashboard_user))
        conn.execute(insert(feedback).values(notice_id="later", profile_id="pardo-digital",
                                             label="no_bid", author=settings.dashboard_user))
        conn.execute(insert(feedback).values(notice_id="later", profile_id="pardo-digital",
                                             label="bid", author=settings.dashboard_user))   # changed mind
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        ids = lambda **p: sorted(i["notice_id"] for i in c.get("/opportunities", params=p, headers=BOT).json()["items"])
        assert ids() == ["keep", "later", "nobid"]
        assert ids(exclude_labels=["no_bid", "not_interested", "lost"]) == ["keep", "later"]


def test_labelling_a_rejected_notice_brings_it_back_on_the_next_scan():
    seed(notice("late", response_deadline=NOW + timedelta(days=2)))
    assert bucket_of("late")[0] == "not_useful"
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="late", profile_id="pardo-digital", label="bid", author="julio"))
    scoring.score_all(load_profiles())                  # unchanged notice, unchanged profile
    assert bucket_of("late")[0] != "not_useful"


def test_excerpts_put_amendments_and_qa_before_the_original_scope():
    from scanner.db import engine, notice_documents
    from scanner.jev import _doc_excerpts
    now = datetime.now(timezone.utc)
    # The NOAA carpet RFQ's six files, oldest first (sizes from the stored package).
    files = [("1305M327Q0043 Solicitation.pdf", 79_526, 30), ("Statement of Work.pdf", 7_029, 30),
             ("DBA FL1.pdf", 13_000, 30), ("DBA FL2.pdf", 13_000, 30),
             ("1305M327Q0043 Amendment 0001.pdf", 3_594, 20),
             ("1305M327Q0043 Amendment 0002 Questions and Answers.pdf", 23_818, 10)]
    with engine.begin() as conn:
        for i, (name, size, days) in enumerate(files):
            conn.execute(notice_documents.insert().values(
                notice_id="noaa", resource_id=f"r{i}", name=name, kind="file", file_type="pdf",
                status="ok", text=(name[:20] + " ") * (size // 21), chars=size,
                posted_at=now - timedelta(days=days)))
        order = [line[4:-4] for line in _doc_excerpts(conn, "noaa").splitlines() if line.startswith("=== ")]
        small = _doc_excerpts(conn, "noaa", total=30_000, per_file=12_000)
    assert order[:4] == ["1305M327Q0043 Amendment 0002 Questions and Answers.pdf",
                         "1305M327Q0043 Amendment 0001.pdf",
                         "Statement of Work.pdf", "1305M327Q0043 Solicitation.pdf"]
    # Jev's smaller budget still gets the whole statement of work after both amendments
    assert "Amendment 0002" in small and "Amendment 0001" in small
    assert small.count("Statement of Work.pd") >= 7_029 // 21


def test_brief_change_reasks_open_leads(monkeypatch):
    """Dec 22: answers given under an older brief (the pre-hardware company text)
    are asked again, so fixing the brief re-rates every open lead."""
    import copy
    seed(notice("f1"))
    read_docs(monkeypatch, {"f1": SOW})
    jev.run(load_profiles(), client=fake_jev([]))
    assert jev.candidates(load_profiles()) == []                 # same brief: nothing to ask
    with engine.connect() as conn:
        stored = conn.execute(select(jev_assessments.c.brief_hash)).scalar()
    assert stored == jev.brief_hash(load_profiles()["pardo-digital"])
    changed = copy.deepcopy(load_profiles())
    changed["pardo-digital"].setdefault("jev", {})["company"] = "Pardo Digital LLC resells IT hardware."
    assert jev.candidates(changed) == [("f1", "pardo-digital")]
    with engine.begin() as conn:                                  # rows from before the column: re-asked
        conn.execute(jev_assessments.update().values(brief_hash=None))
    assert jev.candidates(load_profiles()) == [("f1", "pardo-digital")]
