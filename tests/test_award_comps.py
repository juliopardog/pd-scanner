"""Pricing comps on notice cards (awards.comps): built from the stored USAspending
lookup, deduplicated, most specific basis first; on GET /opportunities (one
batched query per page), GET /opportunities/{id}, GET /opportunities/{id}/awards
and the bot brief. USAspending is faked; nothing leaves the machine."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, insert, select

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import awards, bidrecord
from scanner.db import award_details, award_lookups, engine, feedback, metadata, opportunities, scores
from usa_fakes import INCUMBENT, NOW, Router, notice, preset_agencies, seed

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
GID = INCUMBENT["generated_internal_id"]


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    preset_agencies()
    yield
    awards.Usa._toptier = None


def aw(pid, who="X LLC", amount=1000.0, start="2023-01-10", award_date=None, **kw):
    return {"award_id": pid, "recipient": who, "amount": amount, "start": start, "award_date": award_date,
            "url": f"https://www.usaspending.gov/award/CONT_AWD_{pid}", "generated_id": f"CONT_AWD_{pid}", **kw}


# ------------------------------------------------------------------ the builder (pure)

def test_comps_basis_priority_dedupe_and_recency():
    result = {
        "schema": awards.SCHEMA,
        "predecessors": {"cited": ["36C24719C0001"], "awards": [aw("36C24719C0001", "OLD PRIME", 900000.0,
                                                                    award_date="2019-05-01")]},
        "likely_current": aw("36C24723C0011", "PEACH", 180000.0, award_date="2023-01-05"),
        "office": {"awards": [aw("36C24723C0011", "PEACH", 180000.0, award_date="2023-01-05"),   # dup of likely_current
                              aw("36C24722P0412", "TILE", 42000.0, award_date="2022-03-01"),
                              aw("36C24724P0100", "NEWER", 50000.0, award_date="2024-07-01")]},
        "similar": {"awards": [aw("36C24724P0100", "NEWER", 50000.0, award_date="2024-07-01"),   # dup of office
                               aw("W91200000001", "ARMY FIRM", 10000.0, award_date="2025-02-01"),
                               aw("W91200000002", "NO DATE", None, start=None)]},
    }
    c = awards.comps(result, limit=10)
    assert c["status"] == "ok" and c["count"] == 6 and c["more"] == 0
    assert [(i["award_id"], i["basis"]) for i in c["items"]] == [
        ("36C24719C0001", "predecessor"),
        ("36C24723C0011", "likely_current"),      # beats its own office row
        ("36C24724P0100", "office"),              # newer office award first; beats its similar row
        ("36C24722P0412", "office"),
        ("W91200000001", "similar"),
        ("W91200000002", "similar"),              # unknown date last
    ]
    first = c["items"][0]
    assert first["date"] == "2019-05-01" and first["date_kind"] == "awarded" and first["recipient"] == "OLD PRIME"
    assert first["basis_label"] and first["url"].endswith("36C24719C0001")
    last = c["items"][-1]
    assert last["amount"] is None and last["date"] is None and last["date_kind"] is None and last["set_aside"] is None
    assert c["median_amount"] == 50000.0             # over the 5 known amounts: 900K, 180K, 50K, 42K, 10K
    short = awards.comps(result, limit=3)
    assert len(short["items"]) == 3 and short["more"] == 3 and short["count"] == 6


def test_comps_from_older_stored_rows_render_what_exists():
    """Schema 1/2 lookups: no award_date, no predecessors / intel, likely_current with older keys."""
    old = {"schema": 2, "office": {"awards": [{"award_id": "36C24722P0412", "recipient": "TILE", "amount": 42000.0,
                                               "start": "2022-03-01", "url": None}]},
           "likely_current": {"award_id": "36C24721C0001", "recipient_name": "OLD LLC", "total": 5.0}}
    c = awards.comps(old)
    assert c["status"] == "ok" and c["count"] == 2
    cur, off = c["items"]
    assert cur["recipient"] == "OLD LLC" and cur["amount"] == 5.0 and cur["date"] is None and cur["url"] is None
    assert off["date"] == "2022-03-01" and off["date_kind"] == "start" and off["set_aside"] is None
    assert awards.comps({})["status"] == "none" and awards.comps(None)["items"] == []
    assert awards.comps({"office": None, "similar": {"awards": [{"recipient": "no id"}]}})["count"] == 0


@pytest.mark.parametrize("text,short", [
    ("SERVICE DISABLED VETERAN OWNED SMALL BUSINESS SET-ASIDE", "SDVOSB"),
    ("SDVOSB SOLE SOURCE", "SDVOSB sole source"),
    ("SMALL BUSINESS SET ASIDE - TOTAL", "Small business"),
    ("NO SET ASIDE USED.", "No set-aside"),
    ("8A COMPETED", "8(a)"),
    ("8(A) SOLE SOURCE", "8(a) sole source"),
    ("HUBZONE SET-ASIDE", "HUBZone"),
    ("WOMEN OWNED SMALL BUSINESS", "WOSB"),
    ("ECONOMICALLY DISADVANTAGED WOMEN OWNED SMALL BUSINESS", "EDWOSB"),
    ("VETERAN SET ASIDE", "VOSB"),
    (None, None), ("", None),
])
def test_set_aside_labels(text, short):
    assert awards.set_aside_label(text) == short


# ------------------------------------------------------------------ captured from the (fake) USAspending rows

def test_lookup_captures_award_date_and_set_aside_from_cached_detail():
    assert "Base Obligation Date" in awards.FIELDS
    seed(notice("a1"))
    usa = Router()
    awards.refresh("a1", usa)
    body = next(b for m, p, b in usa.calls if p == "/search/spending_by_award/" and b.get("fields") == awards.FIELDS)
    assert "Base Obligation Date" in body["fields"]
    stored = awards.get("a1")["result"]
    assert stored["schema"] == awards.SCHEMA == 4
    assert stored["office"]["awards"][0]["award_date"] == "2023-01-05"          # fake: 5 days before the start
    c = awards.comps_one("a1")
    top = c["items"][0]
    assert top["award_id"] == "36C24723C0011" and top["recipient"] == "PEACH FLOORS LLC"
    assert top["amount"] == 180000.0 and top["date"] == "2023-01-05" and top["date_kind"] == "awarded"
    assert top["set_aside"] == "SDVOSB"                                          # from the incumbent's detail page
    assert top["set_aside_text"].startswith("SERVICE DISABLED")
    assert all(i["set_aside"] is None for i in c["items"][1:])                    # no detail page: unknown, not guessed


def test_set_aside_from_award_details_cache_for_non_incumbents():
    seed(notice("a1"))
    awards.refresh("a1", Router())
    gid = "CONT_AWD_36C24722P0412_3600"     # office award, not an incumbent candidate
    with engine.begin() as conn:
        conn.execute(insert(award_details).values(generated_id=gid, detail={"set_aside": "8A COMPETED"},
                                                  fetched_at=NOW, origin="sweep"))
    item = next(i for i in awards.comps_one("a1")["items"] if i["generated_id"] == gid)
    assert item["set_aside"] == "8(a)"


# ------------------------------------------------------------------ API

def _count_queries(table: str):
    seen = []

    def listen(conn, cursor, statement, params, context, executemany):
        if f"FROM {table}" in statement:
            seen.append(statement)
    event.listen(engine, "before_cursor_execute", listen)
    return seen, lambda: event.remove(engine, "before_cursor_execute", listen)


def test_list_has_comps_with_one_batched_query_and_states():
    seed(notice("a1"), notice("a2", solicitation_number="36C24726Q0124"), notice("a3", solicitation_number="36C24726Q0125"))
    awards.refresh("a1", Router())
    with engine.begin() as conn:      # a3: the last lookup failed (nothing stored)
        conn.execute(insert(award_lookups).values(notice_id="a3", notice_version=1, result=None,
                                                  error="RuntimeError: 503", fetched_at=NOW))
    c = TestClient(api_mod.app)
    seen, stop = _count_queries("award_lookups")
    try:
        r = c.get("/opportunities", headers=BOT, params={"limit": 50})
    finally:
        stop()
    assert r.status_code == 200, r.text
    # Comps read award_lookups once for the whole page (one batched IN query, no N+1).
    # Since PR #51 the TD SYNNEX line-card tags also read award_lookups once per notice
    # (single-notice lookups, SELECT award_lookups.result ... notice_id = ?); those are not comps.
    batched = [q for q in seen if "notice_id IN" in q]
    per_notice = [q for q in seen if "notice_id IN" not in q]
    assert len(batched) == 1, seen
    # (Postgres writes the placeholder as %(notice_id_1)s, SQLite as ?.)
    assert all("award_lookups.result" in q and " IN " not in q for q in per_notice), per_notice
    body = r.json()
    by = {i["notice_id"]: i["comps"] for i in body["items"]}
    assert set(by) == {"a1", "a2", "a3"}
    assert by["a1"]["status"] == "ok" and len(by["a1"]["items"]) == awards.COMPS_LIST
    assert by["a1"]["more"] == by["a1"]["count"] - awards.COMPS_LIST
    assert by["a1"]["items"][0]["recipient"] == "PEACH FLOORS LLC" and by["a1"]["as_of"]
    assert by["a2"]["status"] == "pending" and by["a2"]["items"] == []
    assert by["a3"]["status"] == "error" and "503" in by["a3"]["error"]
    assert "items[].comps" in body["untrusted_fields"]


def test_list_comps_none_and_not_applicable():
    seed(notice("a1"))
    with engine.begin() as conn:
        conn.execute(insert(award_lookups).values(notice_id="a1", notice_version=1, fetched_at=NOW,
                                                  result={"schema": awards.SCHEMA, "office": {"awards": []},
                                                          "similar": {"awards": []}}))
    item = TestClient(api_mod.app).get("/opportunities", headers=BOT).json()["items"][0]
    assert item["comps"]["status"] == "none" and item["comps"]["count"] == 0
    with engine.connect() as conn:
        out = awards.comps_for(conn, [{"notice_id": "g1", "source": "gpr", "department": "Cobb County"}])
    assert out["g1"]["status"] == "not applicable" and out["g1"]["reason"]


def test_list_survives_a_comps_failure(monkeypatch):
    seed(notice("a1"))

    def boom(*a, **k):
        raise RuntimeError("bad row")
    monkeypatch.setattr(awards, "comps_for", boom)
    r = TestClient(api_mod.app).get("/opportunities", headers=BOT)
    assert r.status_code == 200 and r.json()["items"][0]["comps"]["status"] == "error"


def test_awards_and_detail_endpoints_expose_comps(monkeypatch):
    seed(notice("a1"))
    monkeypatch.setattr(awards, "client_for", lambda cfg: Router())
    c = TestClient(api_mod.app)
    g = c.get("/opportunities/a1/awards", headers=BOT).json()
    assert g["comps"]["status"] == "pending" and "comps" in g["untrusted_fields"] and g["untrusted_notice"]
    p = c.post("/opportunities/a1/awards", headers=BOT).json()
    assert p["comps"]["status"] == "ok" and len(p["comps"]["items"]) == awards.COMPS_DETAIL
    g = c.get("/opportunities/a1/awards", headers=BOT).json()
    assert g["comps"] == p["comps"] and g["item"]["result"]["intel"]      # existing fields kept
    for k in ("award_id", "recipient", "amount", "date", "date_kind", "set_aside", "set_aside_text", "basis",
              "basis_label", "url"):
        assert k in g["comps"]["items"][0]
    d = c.get("/opportunities/a1", headers=BOT).json()
    assert d["comps"]["items"][0]["recipient"] == "PEACH FLOORS LLC" and "comps" in d["untrusted_fields"]
    assert d["awards"] and d["award_intel"]                                # existing fields kept


def test_brief_carries_comps_fenced():
    seed(notice("a1"))
    awards.refresh("a1", Router())
    b = bidrecord.build_brief("a1", use_cache=False)
    cp = b["awards"]["comps"]
    assert cp["status"] == "ok" and cp["items"][0]["recipient"] == "PEACH FLOORS LLC"
    assert "awards" in bidrecord.BRIEF_UNTRUSTED_FIELDS
    text = bidrecord.brief_text(b)
    from scanner.untrusted import END, START
    line = "comp: PEACH FLOORS LLC $180,000 · awarded 2023-01-05 · set-aside SDVOSB [likely_current] 36C24723C0011"
    assert line in text
    assert text.index(START) < text.index(line) < text.rindex(END)       # inside the outside-text fence


# ------------------------------------------------------------------ auto-fetch priority (no new limits)

def test_candidates_put_never_looked_up_and_bids_first():
    seed(notice("a1"), notice("a2", solicitation_number="36C24726Q0124"),
         notice("a3", solicitation_number="36C24726Q0125"), notice("a4", solicitation_number="36C24726Q0126"))
    from scanner.config import load_profiles
    profiles = load_profiles()
    with engine.begin() as conn:
        # a1: looked up under the previous schema (no award_date) -> refreshed, but after new ones
        conn.execute(insert(award_lookups).values(notice_id="a1", notice_version=1, fetched_at=NOW,
                                                  result={"schema": awards.SCHEMA - 1}))
        conn.execute(insert(feedback).values(notice_id="a4", label="research", author="julio"))
        conn.execute(insert(feedback).values(notice_id="a3", label="bid", author="julio"))
    todo = awards.candidates(profiles)
    assert todo[:2] == ["a3", "a4"]          # bid, then research
    assert set(todo[2:]) == {"a1", "a2"} and todo[-1] == "a1"
    assert awards.MAX_PER_CYCLE == 20 and awards.MAX_REQUESTS_PER_CYCLE == 400     # limits unchanged


# ------------------------------------------------------------------ invariant: no lead hidden or changed

def _snapshot():
    with engine.connect() as conn:
        return (sorted(tuple(r) for r in conn.execute(select(
                    opportunities.c.notice_id, opportunities.c.version, opportunities.c.active,
                    opportunities.c.response_deadline, opportunities.c.updated_at))),
                sorted(tuple(r) for r in conn.execute(select(
                    scores.c.notice_id, scores.c.score, scores.c.bucket, scores.c.rejected_by, scores.c.pursuit))),
                sorted(tuple(r) for r in conn.execute(select(feedback.c.notice_id, feedback.c.label, feedback.c.id))))


def test_comps_never_hide_or_change_a_lead():
    seed(notice("a1"), notice("a2", solicitation_number="36C24726Q0124"))
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="a2", label="bid", author="julio"))
    c = TestClient(api_mod.app)
    params = {"bucket": ["interested", "maybe", "not_useful"], "limit": 50}
    before_list = c.get("/opportunities", headers=BOT, params=params).json()
    before = _snapshot()
    awards.refresh("a1", Router())
    with engine.begin() as conn:     # a lookup with no comps at all must not hide a2 either
        conn.execute(insert(award_lookups).values(notice_id="a2", notice_version=1, fetched_at=NOW,
                                                  result={"schema": awards.SCHEMA}))
    after_list = c.get("/opportunities", headers=BOT, params=params).json()
    for nid in ("a1", "a2"):
        c.get(f"/opportunities/{nid}", headers=BOT)
        c.get(f"/opportunities/{nid}/awards", headers=BOT)
        c.get(f"/opportunities/{nid}/brief", headers=BOT)
    assert _snapshot() == before
    assert after_list["total"] == before_list["total"]
    assert [i["notice_id"] for i in after_list["items"]] == [i["notice_id"] for i in before_list["items"]]
    # comps is what this test is about; linecard (PR #51) legitimately changes when a
    # stored award lookup changes, because its credit fit reads award history.
    strip = lambda items: [{k: v for k, v in i.items() if k not in ("comps", "linecard")} for i in items]   # noqa: E731
    assert strip(after_list["items"]) == strip(before_list["items"])
