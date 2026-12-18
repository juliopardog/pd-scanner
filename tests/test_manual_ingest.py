"""POST /opportunities/ingest: bots push a lead into the normal scoring pipeline.

Hand entry (POST /opportunities) stays as it is. This endpoint is the one BidSculper
and Partner Finder use for a SAM notice id, a solicitation number, or a portal lead
(FedConnect, Georgia GPR, DIBBS). A repeat is idempotent and does not rewrite the row.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, text

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import documents, ingest, scoring, watcher
from scanner.config import load_profiles
from scanner.db import engine, feedback, metadata, notice_aliases, opportunities, scores
from scanner.leads import is_lead_source
from scanner.identity import solicitation_number_key
from scanner.merge import remember_alias
from scanner.profile_check import check

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
NOW = datetime.now(timezone.utc)
SOL = "1333MJ27Q0012"
ARMY = "PANMCC27P0000060009"


def setup_function():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")


def client():
    return TestClient(api_mod.app, base_url=ORIGIN)


def lead(**kw):
    """A resell notice the real profile scores as a fit (SDVOSB, GA, Dell laptops)."""
    body = {
        "source": "fedconnect",
        "solicitation_number": SOL,
        "title": "Dell laptops and Aruba switches for the NOAA video wall",
        "agency": "Department of Commerce",
        "notice_type": "Solicitation",
        "set_aside_code": "SDVOSBC",
        "naics": "423430",
        "pop_state": "GA",
        "pop_city": "Atlanta",
        "deadline": (NOW + timedelta(days=21)).isoformat(),
        "url": "https://www.fedconnect.net/FedConnect/example",
        "description": "Brand-name Dell laptops and an Aruba wireless network.",
    }
    body.update(kw)
    return body


def seed_sam(sol=SOL, notice_id="sam-existing", title="Original NOAA Video Wall"):
    ingest.upsert([{
        "notice_id": notice_id, "solicitation_number": sol, "title": title,
        "department": "COMMERCE, DEPARTMENT OF", "subtier": "NOAA", "office": "NOAA",
        "posted_at": NOW - timedelta(days=2), "type": "Solicitation", "base_type": "Solicitation",
        "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB",
        "response_deadline": NOW + timedelta(days=21),
        "naics": "423430", "psc": "7A", "pop_city": "Silver Spring", "pop_state": "MD",
        "pop_zip": None, "office_state": "MD", "active": "Yes",
        "contact_name": None, "contact_email": None, "contact_phone": None,
        "link": f"https://sam.gov/opp/{notice_id}/view",
        "description": "Video wall for the operations center.", "source": "bulk_csv",
    }], {"SDVOSBC"}, {"Solicitation"})
    scoring.score_all(load_profiles())


def brands(body):
    """Display names from the real TD SYNNEX line-card block."""
    lc = body.get("linecard") if isinstance(body, dict) and "linecard" in body else body
    vendors = (lc or {}).get("vendors") if isinstance(lc, dict) else lc
    return [v.get("display") or v.get("name") for v in (vendors or []) if isinstance(v, dict)]


# ----------------------------------------------------------------- auth ---

def test_ingest_rejects_missing_and_bad_tokens():
    with client() as c:
        missing = c.post("/opportunities/ingest", json=lead())
        bad = c.post("/opportunities/ingest", headers={"Authorization": "Bearer not-a-token"}, json=lead())
    assert missing.status_code == 401
    assert bad.status_code == 401
    assert "token" in missing.json()["detail"].lower()


def test_ingest_requires_an_identifier():
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json={"source": "dibbs", "title": "No id"})
    assert r.status_code == 422
    assert "solicitation" in r.json()["detail"].lower() or "notice" in r.json()["detail"].lower()


def test_ingest_rejects_an_unknown_portal():
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json=lead(source="craigslist"))
    assert r.status_code == 422
    assert "fedconnect" in r.json()["detail"].lower()


# ------------------------------------------------------- non-SAM ingest ---

def test_fedconnect_lead_is_scored_and_tagged():
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json=lead())
        assert r.status_code == 201, r.text
        body = r.json()
        nid = body["notice_id"]
        assert body["created"] is True and body["duplicate"] is False
        assert body["ingest_origin"] == "fedconnect"
        assert body["ingested_by"] == "grok-test"
        assert body["manual_ingest"] is True
        assert body["sam_lookup"] == "skipped"
        assert "Dell" in brands(body)
        assert any(v.get("channel_label") == "TD SYNNEX" for v in body["linecard"]["vendors"])
        listed = c.get("/opportunities", headers=BOT, params={"q": SOL}).json()
    assert listed["total"] == 1
    item = listed["items"][0]
    assert item["notice_id"] == nid
    assert "Dell" in brands(item)
    assert item["bucket"] in ("interested", "maybe")
    with engine.connect() as conn:
        opp = dict(conn.execute(select(opportunities).where(opportunities.c.notice_id == nid)).one()._mapping)
        sc = conn.execute(select(scores).where(scores.c.notice_id == nid)).one()
    expect = scoring.score_notice(opp, load_profiles()["pardo-digital"])
    assert sc.score == expect["score"]
    assert sc.bucket == expect["bucket"]
    assert sc.lane == expect["lane"] == "C"
    assert sc.track == expect["track"] == "resell_supply"
    assert sc.score == body["score"]["score"]
    assert opp["source"] == "fedconnect"
    assert opp["manual_ingest"] is True
    assert opp["ingest_origin"] == "fedconnect"
    assert opp["ingested_by"] == "grok-test"


def test_gpr_and_dibbs_portals_record_provenance():
    with client() as c:
        gpr = c.post("/opportunities/ingest", headers=BOT, json=lead(
            source="Georgia GPR", solicitation_number="GPR-EVENT-1001",
            portal="DOAS"))
        dibbs = c.post("/opportunities/ingest", headers=BOT, json=lead(
            source="dibbs", solicitation_number="SPE8E7-27-T-0001", notice_id="dibbs-1"))
    assert gpr.status_code == 201, gpr.text
    assert dibbs.status_code == 201, dibbs.text
    assert gpr.json()["ingest_origin"] == "gpr"
    assert gpr.json()["ingest_portal"] == "DOAS"
    assert gpr.json()["notice"]["source"] == "gpr"
    assert dibbs.json()["ingest_origin"] == "dibbs"
    assert dibbs.json()["notice_id"] == "dibbs-1"


def test_owner_token_can_ingest():
    with client() as c:
        r = c.post("/opportunities/ingest", headers=OWNER, json=lead(solicitation_number="OWNER-SOL-100"))
    assert r.status_code == 201
    assert r.json()["ingested_by"] == "julio"


# -------------------------------------------------------------- SAM lookup ---

def test_sam_notice_id_is_enriched_from_the_public_notice(monkeypatch):
    from scanner import manual_ingest

    seen = {}

    def lookup(notice_id, solicitation_number, *, want):
        seen["notice_id"] = notice_id
        seen["sol"] = solicitation_number
        seen["want"] = want
        return {
            "ok": True, "status": "enriched",
            "detail": "Filled from the public SAM.gov notice.",
            "row": {
                "notice_id": "a" * 32,
                "solicitation_number": SOL,
                "title": "Dell laptops for NOAA",
                "department": "COMMERCE, DEPARTMENT OF",
                "type": "Solicitation",
                "base_type": "Solicitation",
                "set_aside_code": "SDVOSBC",
                "naics": "423430",
                "pop_state": "GA",
                "pop_city": "Atlanta",
                "response_deadline": NOW + timedelta(days=21),
                "description": "Dell laptops.",
                "active": "Yes",
                "link": "https://sam.gov/opp/" + ("a" * 32) + "/view",
                "source": "api",
            },
        }

    monkeypatch.setattr(manual_ingest, "lookup_sam", lookup)
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json={
            "source": "sam",
            "notice_id": "a" * 32,
            "title": "Caller title wins",
        })
    assert r.status_code == 201, r.text
    body = r.json()
    assert seen["want"] is True
    assert body["sam_lookup"] == "enriched"
    assert body["notice_id"] == "a" * 32
    assert body["notice"]["title"] == "Caller title wins"
    assert body["notice"]["solicitation_number"] == SOL
    assert body["notice"]["source"] == "api"
    assert body["ingest_origin"] == "sam"
    assert body["manual_ingest"] is True
    with engine.connect() as conn:
        row = conn.execute(select(opportunities.c.department, opportunities.c.naics, opportunities.c.source)
                           .where(opportunities.c.notice_id == "a" * 32)).one()
    assert row.department == "COMMERCE, DEPARTMENT OF"
    assert row.naics == "423430"
    assert row.source == "api"


def test_sam_notice_id_reads_the_public_detail_page(monkeypatch):
    from scanner import manual_ingest
    notice = "e" * 32
    captured = {}
    detail = {
        "opportunityId": notice,
        "postedDate": (NOW - timedelta(days=1)).isoformat(),
        "description": [{"body": "<p>Dell laptops for the lab video wall.</p>"}],
        "data2": {
            "type": "o",
            "title": "Dell laptops",
            "solicitationNumber": "NOAA-VW-1001",
            "classificationCode": "7A",
            "naics": [{"code": ["423430"], "type": "primary"}],
            "solicitation": {
                "setAside": "SDVOSBC",
                "deadlines": {"response": (NOW + timedelta(days=21)).isoformat(),
                              "responseTz": "America/New_York"},
            },
            "placeOfPerformance": {
                "state": {"code": "GA"}, "city": {"name": "Atlanta"},
                "country": {"code": "USA"},
            },
        },
    }

    class Resp:
        status_code = 200
        headers = {}

        def json(self):
            return detail

    def fake_get(url, headers=None, timeout=None, follow_redirects=None):
        captured["url"] = url
        captured["headers"] = headers
        return Resp()

    monkeypatch.setattr(manual_ingest.httpx, "get", fake_get)
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json={"source": "sam", "notice_id": notice})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["sam_lookup"] == "enriched"
    assert body["notice_id"] == notice
    assert body["notice"]["title"] == "Dell laptops"
    assert body["notice"]["solicitation_number"] == "NOAA-VW-1001"
    assert body["notice"]["source"] == "api"
    assert "Dell" in brands(body)
    assert notice in captured["url"]
    assert "api_key" not in captured["url"]
    assert body["score"]["lane"] == "C"


def test_sam_lookup_unavailable_keeps_the_callers_fields(monkeypatch):
    import httpx
    from scanner import manual_ingest

    def raise_lookup(*_a, **_k):
        raise httpx.ConnectError("network disabled")

    monkeypatch.setattr(manual_ingest, "lookup_sam", raise_lookup)
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json=lead(source="sam", lookup=True))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["sam_lookup"] == "unavailable"
    assert body["created"] is True
    assert "Dell laptops" in body["notice"]["title"]
    assert body["notice"]["solicitation_number"] == SOL


def test_solicitation_search_uses_the_keyed_api_and_not_the_response(monkeypatch):
    """A solicitation number (not a 32-character notice id) is a keyed search.
    The API key must not come back in the response."""
    from scanner import manual_ingest
    from scanner.config import settings

    monkeypatch.setattr(settings, "sam_api_key", "super-secret-key")
    captured = {}

    class Resp:
        status_code = 200
        headers = {}

        def json(self):
            return {"opportunitiesData": [{
                "noticeId": "b" * 32,
                "solicitationNumber": ARMY,
                "title": "Army Aruba wireless",
                "fullParentPathName": "DEPT OF DEFENSE.DEPT OF THE ARMY.MICC",
                "postedDate": (NOW - timedelta(days=1)).isoformat(),
                "type": "Solicitation",
                "baseType": "Solicitation",
                "typeOfSetAside": "SDVOSBC",
                "typeOfSetAsideDescription": "SDVOSB",
                "naicsCode": "423430",
                "classificationCode": "7A",
                "active": "Yes",
                "uiLink": "https://sam.gov/opp/" + ("b" * 32) + "/view",
                "placeOfPerformance": {"city": {"name": "Augusta"}, "state": {"code": "GA"},
                                        "country": {"code": "USA"}},
                "responseDeadLine": (NOW + timedelta(days=21)).strftime("%Y-%m-%d"),
            }], "totalRecords": 1}

    class Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None, headers=None):
            captured["url"] = url
            captured["params"] = dict(params or {})
            return Resp()

    monkeypatch.setattr(manual_ingest.httpx, "Client", Client)
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json={
            "source": "sam.gov",
            "solicitation_number": ARMY,
            "description": "Aruba access points.",
        })
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["sam_lookup"] == "enriched"
    assert body["notice_id"] == "b" * 32
    assert body["notice"]["solicitation_number"] == ARMY
    assert isinstance(body.get("linecard"), dict)
    assert "super-secret-key" not in r.text
    assert captured["params"]["solnum"] == ARMY
    assert captured["params"]["api_key"] == "super-secret-key"
    assert captured["params"]["postedFrom"]
    assert captured["params"]["postedTo"]
    datetime.strptime(captured["params"]["postedFrom"], "%m/%d/%Y")
    datetime.strptime(captured["params"]["postedTo"], "%m/%d/%Y")


# --------------------------------------------------------------- dedup ---

def test_duplicate_solicitation_number_is_idempotent_and_non_destructive():
    seed_sam(sol="1333-MJ-27-Q0012", title="Original NOAA Video Wall")
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(
            notice_id="sam-existing", profile_id="pardo-digital", label="bid",
            note="Julio is bidding", author="julio", created_at=NOW))
    with engine.connect() as conn:
        before_score = conn.execute(select(scores.c.score, scores.c.bucket)
                                     .where(scores.c.notice_id == "sam-existing")).one()
        before_title = conn.execute(select(opportunities.c.title)
                                     .where(opportunities.c.notice_id == "sam-existing")).scalar()
        before_rows = conn.execute(select(func.count()).select_from(opportunities)).scalar()
        before_fb = conn.execute(select(func.count()).select_from(feedback)).scalar()
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json=lead(
            source="sam", solicitation_number="1333 mj 27 q 0012",
            title="DIFFERENT TITLE SHOULD NOT STICK", lookup=False))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["created"] is False and body["duplicate"] is True
        assert body["matched_on"] == "solicitation_number"
        assert body["notice_id"] == "sam-existing"
        assert "nothing was changed" in body["message"].lower()
        assert body["notice"]["title"] == "Original NOAA Video Wall"
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == before_rows
        assert conn.execute(select(func.count()).select_from(feedback)).scalar() == before_fb
        assert conn.execute(select(opportunities.c.title)
                            .where(opportunities.c.notice_id == "sam-existing")).scalar() == before_title
        score = conn.execute(select(scores.c.score, scores.c.bucket)
                             .where(scores.c.notice_id == "sam-existing")).one()
        assert (score.score, score.bucket) == (before_score.score, before_score.bucket)
        label = conn.execute(select(feedback.c.label).where(feedback.c.notice_id == "sam-existing")).scalar()
    assert label == "bid"


def test_duplicate_notice_id_and_alias_return_the_canonical_id():
    seed_sam(notice_id="canon-1", sol=ARMY)
    alias = "c" * 32
    with engine.begin() as conn:
        remember_alias(conn, alias, "canon-1")
    with client() as c:
        by_id = c.post("/opportunities/ingest", headers=BOT, json={
            "source": "sam", "notice_id": "canon-1", "title": "nope", "lookup": False})
        by_alias = c.post("/opportunities/ingest", headers=BOT, json={
            "source": "sam", "notice_id": alias, "title": "nope", "lookup": False})
    assert by_id.status_code == 200 and by_id.json()["matched_on"] == "notice_id"
    assert by_id.json()["notice_id"] == "canon-1"
    assert by_alias.status_code == 200
    assert by_alias.json()["notice_id"] == "canon-1"
    assert by_alias.json()["matched_on"] == "notice_id"
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == 1
        assert conn.execute(select(notice_aliases.c.notice_id)
                            .where(notice_aliases.c.sam_notice_id == alias)).scalar() == "canon-1"


def test_repeating_a_new_ingest_does_not_create_a_second_row():
    with client() as c:
        first = c.post("/opportunities/ingest", headers=BOT, json=lead())
        again = c.post("/opportunities/ingest", headers=BOT, json=lead(title="rewritten"))
    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["notice_id"] == first.json()["notice_id"]
    assert again.json()["duplicate"] is True
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == 1
        assert conn.execute(select(opportunities.c.title)).scalar().startswith("Dell laptops")


def test_normalized_solicitation_key_matches():
    assert solicitation_number_key("1333-MJ-27-Q0012") == solicitation_number_key("1333 mj 27 q 0012")


# ---------------------------------------------------- schema compatibility ---

def test_ensure_schema_adds_ingest_columns_without_dropping_rows():
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id="keep-me", title="Stay", solicitation_number="KEEP-1001",
            source="bulk_csv", active="Yes", type="Solicitation", base_type="Solicitation"))
        for col in ("ingested_by", "ingested_at", "ingest_origin", "ingest_portal", "manual_ingest"):
            conn.execute(text(f"ALTER TABLE opportunities DROP COLUMN {col}"))
    from scanner.db import ensure_schema
    ensure_schema()
    cols = {c["name"] for c in __import__("sqlalchemy").inspect(engine).get_columns("opportunities")}
    assert {"ingested_by", "ingested_at", "ingest_origin", "ingest_portal", "manual_ingest"} <= cols
    with engine.connect() as conn:
        row = conn.execute(select(opportunities.c.title, opportunities.c.manual_ingest)
                           .where(opportunities.c.notice_id == "keep-me")).one()
    assert row.title == "Stay"
    assert row.manual_ingest is None


def test_lookup_sam_reports_unavailable_when_sam_cannot_be_reached():
    from scanner.manual_ingest import lookup_sam
    out = lookup_sam("d" * 32, SOL, want=True)
    assert out["status"] == "unavailable"
    assert out["row"] is None
    assert "sam.gov" in out["detail"].lower()


def test_profile_still_checks_clean():
    errors, _warnings = check(load_profiles()["pardo-digital"])
    assert errors == []


@pytest.mark.parametrize("raw,canon", [
    ("sam", "sam"), ("SAM.gov", "sam"), ("fedconnect", "fedconnect"),
    ("Georgia GPR", "gpr"), ("DOAS", "gpr"), ("dibbs", "dibbs"), ("other", "other"),
])
def test_portal_names(raw, canon):
    from scanner.manual_ingest import canonical_origin
    assert canonical_origin(raw) == canon


# ------------------------------------------------------- review regressions ---

def test_portal_leads_are_not_sent_to_sam():
    """FedConnect, DIBBS and other portals are leads, not SAM notices."""
    made = {}
    with client() as c:
        for source, sol in (("fedconnect", "FC-PORTAL-1001"), ("dibbs", "DIBBS-PORTAL-1001"),
                            ("other", "OTHER-PORTAL-1001")):
            r = c.post("/opportunities/ingest", headers=BOT, json=lead(
                source=source, solicitation_number=sol, lookup=False))
            assert r.status_code == 201, r.text
            made[r.json()["notice"]["source"]] = r.json()["notice_id"]
    assert set(made) == {"fedconnect", "dibbs", "portal"}
    assert all(is_lead_source(src) for src in made)
    profiles = load_profiles()
    tracked = {t["notice_id"] for t in watcher.tracked(profiles)}
    assert not set(made.values()) & tracked
    assert not set(made.values()) & set(documents.candidates(profiles))

    class Boom:
        def get_json(self, *_a, **_k):
            raise AssertionError("SAM was called for a portal lead")

        def get(self, *_a, **_k):
            raise AssertionError("SAM was called for a portal lead")

    for nid in made.values():
        assert watcher.check_notice(Boom(), nid)["detail"] == "not a SAM notice; not checked"
    stats = documents.run(profiles, notice_ids=list(made.values()), client=Boom())
    assert stats["checked"] == 0
    # A later rescore must not drop the score we just wrote.
    before = {}
    with engine.connect() as conn:
        for nid in made.values():
            before[nid] = conn.execute(select(scores.c.score, scores.c.bucket)
                                       .where(scores.c.notice_id == nid)).one()
    scoring.score_all(profiles, rescore=True)
    with engine.connect() as conn:
        for nid, prev in before.items():
            assert conn.execute(select(scores.c.score, scores.c.bucket)
                                .where(scores.c.notice_id == nid)).one() == prev


def test_awarded_sam_notice_is_not_scored_as_open(monkeypatch):
    from scanner import manual_ingest
    awarded_on = NOW - timedelta(days=3)

    def lookup(notice_id, solicitation_number, *, want):
        assert want is True
        return {"ok": True, "status": "enriched", "detail": "Filled from the SAM.gov search.",
                "row": {
                    "notice_id": "f" * 32, "solicitation_number": "AWARD-SOL-1001",
                    "title": "Dell laptops already awarded", "department": "DEPT OF THE ARMY",
                    "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": "SDVOSBC",
                    "naics": "423430", "pop_state": "GA", "active": "Yes",
                    "award_date": awarded_on, "award_amount": "250000",
                    "awardee": "Acme Systems", "awardee_uei": "ACMEUEI12345", "award_number": "A-1",
                    "source": "api",
                }}

    monkeypatch.setattr(manual_ingest, "lookup_sam", lookup)
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json={
            "source": "sam", "solicitation_number": "AWARD-SOL-1001", "lookup": True})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["score"]["rejected_by"] == "awarded"
    assert body["score"]["bucket"] == "not_useful"
    with engine.connect() as conn:
        row = conn.execute(select(opportunities.c.award_date, opportunities.c.award_amount,
                                  opportunities.c.awardee, opportunities.c.awardee_uei,
                                  opportunities.c.award_number)
                           .where(opportunities.c.notice_id == "f" * 32)).one()
    assert row.awardee == "Acme Systems" and row.award_number == "A-1"
    assert row.award_amount == "250000" and row.awardee_uei == "ACMEUEI12345"
    assert row.award_date is not None


def test_unknown_posted_date_stays_empty_so_sam_can_adopt_it():
    sol = "W911XX-27-R-0001"
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json=lead(
            source="sam", solicitation_number=sol, agency="DEPT OF THE ARMY", lookup=False,
            title="Caller title"))
    assert r.status_code == 201, r.text
    nid = r.json()["notice_id"]
    with engine.connect() as conn:
        assert conn.execute(select(opportunities.c.posted_at)
                            .where(opportunities.c.notice_id == nid)).scalar() is None
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == 1
    ingest.upsert([{
        "notice_id": "real-sam-id", "solicitation_number": sol, "title": "Official SAM title",
        "department": "DEPT OF THE ARMY", "posted_at": NOW - timedelta(days=10),
        "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": "SDVOSBC",
        "response_deadline": NOW + timedelta(days=21), "naics": "423430", "pop_state": "GA",
        "active": "Yes", "description": "The SAM text.", "source": "bulk_csv",
    }], {"SDVOSBC"}, {"Solicitation"})
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == 1
        row = conn.execute(select(opportunities.c.title, opportunities.c.sam_notice_id,
                                  opportunities.c.posted_at)
                           .where(opportunities.c.notice_id == nid)).one()
    assert row.title == "Official SAM title"
    assert row.sam_notice_id == "real-sam-id"
    assert row.posted_at is not None


def test_long_solicitation_numbers_do_not_share_a_notice_id():
    from scanner.manual_ingest import _choose_notice_id
    one = "A" * 80 + "ONE"
    two = "A" * 80 + "TWO"
    id_one = _choose_notice_id("fedconnect", None, None, one)
    id_two = _choose_notice_id("fedconnect", None, None, two)
    assert len(id_one) <= 64 and len(id_two) <= 64
    assert id_one != id_two
    assert id_one == _choose_notice_id("fedconnect", None, None, one)
    with client() as c:
        first = c.post("/opportunities/ingest", headers=BOT, json=lead(
            source="fedconnect", solicitation_number=one, lookup=False))
        second = c.post("/opportunities/ingest", headers=BOT, json=lead(
            source="fedconnect", solicitation_number=two, lookup=False))
    assert first.status_code == 201 and second.status_code == 201, (first.text, second.text)
    assert first.json()["notice_id"] == id_one
    assert second.json()["notice_id"] == id_two
    assert first.json()["duplicate"] is False and second.json()["duplicate"] is False
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(opportunities)).scalar() == 2


def test_existing_lead_does_not_spend_a_sam_lookup(monkeypatch):
    from scanner import manual_ingest
    seed_sam(sol=SOL, title="Original NOAA Video Wall")

    def boom(*_a, **_k):
        raise AssertionError("SAM lookup ran for a lead we already have")

    monkeypatch.setattr(manual_ingest, "lookup_sam", boom)
    with client() as c:
        r = c.post("/opportunities/ingest", headers=BOT, json=lead(
            source="sam", solicitation_number="1333-MJ-27-Q0012", lookup=True,
            title="SHOULD NOT REPLACE"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["duplicate"] is True and body["sam_lookup"] == "skipped"
    assert "not queried" in body["sam_lookup_detail"].lower()
    assert body["notice"]["title"] == "Original NOAA Video Wall"
