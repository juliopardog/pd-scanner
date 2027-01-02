"""POST /opportunities/erate-470: Form 470s added by number. Recorded USAC rows, no live network.

The fixtures are real FY2027 rows, trimmed, with made-up contacts. Their dates are fixed, so
every test passes (or patches in) its own clock.
"""
import copy
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import api as api_mod
from scanner import db, profiles
from scanner.erate import filters, intake, runner
from scanner.erate.client import BASIC_URL, SERVICES_URL, UsacClient

FIXTURES = Path(__file__).parent / "fixtures" / "erate"
NOW = datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc)
ORIGINAL, AMENDED = "270008789", "270006090"        # never amended; Original and Current rows
NID = f"erate-470-{ORIGINAL}"
ORIGIN = "https://testserver"
SAME = {"Origin": ORIGIN}
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
PATH = "/opportunities/erate-470"


@pytest.fixture
def usac(monkeypatch):
    db.metadata.drop_all(db.engine)
    db.metadata.create_all(db.engine)
    db.ensure_schema()
    api_mod.limiter.reset("testclient")
    feed = {"basic": json.loads((FIXTURES / "usac_basic.json").read_text()),
            "services": json.loads((FIXTURES / "usac_services.json").read_text()),
            "fail": None, "wheres": [], "during": None}

    def handler(request):
        if isinstance(feed["fail"], Exception):
            raise feed["fail"]
        if feed["fail"]:
            return httpx.Response(feed["fail"], request=request)
        where = parse_qs(urlsplit(str(request.url)).query)["$where"][0]
        feed["wheres"].append(where)
        numbers = set(re.findall(r"'(\d+)'", where.split("application_number in")[1]))
        rows = {BASIC_URL: feed["basic"], SERVICES_URL: feed["services"]}[str(request.url).split("?")[0]]
        if feed["during"]:
            feed["during"]()
        return httpx.Response(200, request=request,
                              json=[r for r in rows if r["application_number"] in numbers])

    monkeypatch.setattr(intake, "UsacClient", lambda: UsacClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)), app_token=""))
    monkeypatch.setattr(intake, "utcnow", lambda: NOW)
    return feed


def rows(table):
    with db.engine.connect() as conn:
        return conn.execute(select(table)).all()


def one(number, **kw):
    result, = intake.intake([number], "bidsculper", now=NOW, **kw)
    return result


def edit(feed, number, **changes):
    for row in feed["basic"]:
        if row["application_number"] == number:
            row.update(changes)


def http():
    return TestClient(api_mod.app, base_url=ORIGIN)


# ---- version selection and the lead text ------------------------------------

def test_latest_rows():
    old, new, blank = {"form_version": "Original"}, {"form_version": "Current"}, {"form_version": None}
    assert filters.latest_rows([old, new, old]) == [new]
    assert filters.latest_rows([old, old]) == [old, old]
    assert filters.latest_rows([old, blank]) == [blank]
    assert filters.latest_rows([{"form_version": "Draft"}]) == [] == filters.latest_rows([])


def test_title_reads_sensibly_without_a_function_tag(usac):
    for row in usac["services"]:
        row["function"] = "Miscellaneous"
    assert one(ORIGINAL)["title"] == "E-Rate FY2027 Form 470 (Atlanta Public Schools, GA)"


def test_category_1_only_form_uses_all_its_rows(usac):
    for row in usac["services"]:
        row.update(service_category="Category 1", function="Internet Access")
    assert one(ORIGINAL)["outcome"] == "created"
    lead, = rows(db.opportunities)
    assert lead.title == "E-Rate FY2027 Form 470 (Atlanta Public Schools, GA)"
    assert "Requested services:" in lead.description and "Internet Access" in lead.description
    assert "FY2027 Category 2" not in lead.description


def test_category_2_rows_win_over_category_1(usac):
    extra = next(dict(r) for r in usac["services"] if r["application_number"] == ORIGINAL)
    usac["services"].append(dict(extra, service_category="Category 1", function="Internet Access"))
    one(ORIGINAL)
    assert "Internet Access" not in rows(db.opportunities)[0].description


# ---- intake -----------------------------------------------------------------

def test_never_amended_form_is_created(usac):
    result = one(ORIGINAL)
    assert result["outcome"] == "created" and result["notice_id"] == NID
    assert result["department"] == "Atlanta Public Schools" and result["pop_state"] == "GA"
    assert result["due_at"] == "2027-01-13T00:00:00-05:00" and result["due_time_verified"] is False
    assert result["title"] == "E-Rate FY2027 Category 2: Wireless access points (Atlanta Public Schools, GA)"
    assert not any("funding_year" in w for w in usac["wheres"])          # the caller need not know the year

    lead, = rows(db.opportunities)
    assert lead.notice_id == NID and lead.source == lead.ingest_portal == "erate"
    assert lead.department == "Atlanta Public Schools" and lead.pop_state == "GA"
    assert db.as_utc(lead.response_deadline) == datetime(2027, 1, 13, 5, 0, tzinfo=timezone.utc)
    assert lead.content_hash
    raw = json.loads(lead.raw_json)
    assert raw["due_time_verified"] is False and "allowable contract date" in raw["due_time_note"]
    assert (raw["added_by"], raw["added_via"], raw["added_at"]) == ("bidsculper", "intake", NOW.isoformat())
    assert raw["funding_year"] == "2027" and raw["basic"]["form_version"] == "Original"

    score, = rows(db.scores)
    assert score.notice_id == NID and score.rejected_by is None
    assert not rows(db.feedback)                                          # status stays New
    run, = rows(db.runs)
    assert run.job == "erate-intake" and run.status == "ok" and run.stats["who"] == "bidsculper"
    assert run.stats["results"] == [{"number": ORIGINAL, "notice_id": NID, "outcome": "created"}]


def test_amended_form_uses_current_rows(usac):
    assert one(AMENDED)["outcome"] == "created"
    raw = json.loads(rows(db.opportunities)[0].raw_json)
    assert raw["basic"]["form_version"] == "Current"
    expected = [r for r in usac["services"]
                if r["application_number"] == AMENDED and r["form_version"] == "Current"]
    assert raw["services"] == expected and expected


def equipment_lines(description):
    section = description.split("Requested Category 2 equipment:\n")[1].split("\n\n")[0]
    return section.splitlines()


def test_a_row_repeated_per_document_is_counted_once(usac):
    recorded = [r for r in usac["services"] if r["application_number"] == ORIGINAL]
    assert len(recorded) == 4 and {r["quantity"] for r in recorded} == {"6120"}
    assert one(ORIGINAL)["outcome"] == "created"
    lead, = rows(db.opportunities)
    raw = json.loads(lead.raw_json)
    assert raw["erate_bom"]["total_units"] == 6120 and len(raw["erate_bom"]["items"]) == 1
    line, = equipment_lines(lead.description)
    assert "Wireless Access Points" in line and "qty 6120 Each" in line
    assert raw["services"] == recorded                                    # the stored rows stay as USAC sent them
    assert raw["rfp_urls"] == [r["rfp_documents"]["url"] for r in recorded]     # no document link is lost
    assert all(url in lead.description for url in raw["rfp_urls"])


def test_amended_form_counts_each_line_once(usac):
    one(AMENDED)                            # 4 different lines, each listed for 2 documents
    lines = equipment_lines(rows(db.opportunities)[0].description)
    assert len(lines) == len(set(lines)) == 4


@pytest.mark.parametrize("field,value", [
    ("function", "Switches"), ("unit", "Feet"), ("manufacturer", "Aruba"), ("quantity", "12"),
    ("installation_initial_configuration", "Yes"), ("service_type", "Basic Maintenance Of Internal Connections")])
def test_different_line_items_stay_separate(usac, field, value):
    first = next(r for r in usac["services"] if r["application_number"] == ORIGINAL)
    other = dict(first, **{field: value})
    copy_ = dict(first, rfp_documents={"url": "https://example.usac.test/b.pdf"},
                 rfp_upload="b.pdf", rfp_upload_date="2026-12-01T00:00:00.000")
    assert filters.line_items([other, first, copy_, dict(other)]) == [other, first]    # first-seen order
    form = next(r for r in usac["basic"] if r["application_number"] == ORIGINAL)
    lead = filters.build_lead(form, [other, first, copy_], "2027")
    assert len(equipment_lines(lead["fields"]["description"])) == 2
    services = [i for i in lead["erate_bom"]["items"] if i["source"] == "service"]
    assert len(services) == 2
    if field in ("function", "manufacturer"):
        assert lead["erate_bom"]["total_units"] == 12240                  # same quantity, both counted


def test_existing_lead_is_returned_unchanged(usac):
    with db.engine.begin() as conn:
        conn.execute(db.opportunities.insert().values(
            notice_id=NID, source="manual", title="Julio's own title", pop_state="GA", version=5,
            response_deadline=NOW + timedelta(days=3), raw_json='{"prior":true}'))
        conn.execute(db.scores.insert().values(
            notice_id=NID, profile_id="pardo-digital", score=77, bucket="interested", reasons=[], flags=[],
            scored_at=NOW, profile_hash="locked", notice_version=5))
    tables = (db.opportunities, db.scores, db.score_history, db.notice_linecard_tags)
    before = [rows(t) for t in tables]
    result = one(ORIGINAL)
    assert result["outcome"] == "exists" and result["title"] == "Julio's own title"
    assert result["due_time_verified"] is None
    assert [rows(t) for t in tables] == before
    assert not usac["wheres"]                                             # USAC was not even asked


def test_repeat_call_is_idempotent(usac):
    one(ORIGINAL)
    before = rows(db.opportunities), rows(db.scores)
    again = one(ORIGINAL)
    assert again["outcome"] == "exists" and again["due_time_verified"] is False
    assert again["due_at"] == "2027-01-13T00:00:00-05:00"
    assert (rows(db.opportunities), rows(db.scores)) == before


def test_a_concurrent_insert_wins(usac):
    def other_writer():
        usac["during"] = None
        with db.engine.begin() as conn:
            conn.execute(db.opportunities.insert().values(notice_id=NID, source="erate", title="First in"))
    usac["during"] = other_writer
    result = one(ORIGINAL)
    assert result["outcome"] == "exists" and result["title"] == "First in"
    assert [r.title for r in rows(db.opportunities)] == ["First in"] and not rows(db.scores)


@pytest.mark.parametrize("changes, outcome", [
    ({"allowable_contract_date": "2026-12-30T00:00:00.000"}, "closed"),
    ({"allowable_contract_date": "2026-12-31T00:00:00.000"}, "created"),  # today (Eastern) is still open
    ({"allowable_contract_date": None}, "error"),
    ({"f470_status": "Draft"}, "not_certified"),
])
def test_forms_that_are_not_open(usac, changes, outcome):
    edit(usac, ORIGINAL, **changes)
    assert one(ORIGINAL)["outcome"] == outcome
    assert len(rows(db.opportunities)) == (outcome == "created")


def test_mixed_numbers_dedupe_and_keep_order(usac):
    results = intake.intake([ORIGINAL, "abc", "270099999", f" {ORIGINAL} ", 12345], "bidsculper", now=NOW)
    assert [(r["number"], r["outcome"]) for r in results] == [
        (ORIGINAL, "created"), ("abc", "invalid"), ("270099999", "not_found"), ("12345", "invalid")]
    with pytest.raises(ValueError):
        intake.intake([], "bidsculper")
    with pytest.raises(ValueError):
        intake.intake(range(270000000, 270000051), "bidsculper")


@pytest.mark.parametrize("failure", [503, 429, httpx.ConnectError("down")])
def test_usac_failure_inserts_nothing(usac, failure):
    usac["fail"] = failure
    result = one(ORIGINAL)
    assert result["outcome"] == "error" and "USAC Open Data" in result["message"]
    assert not rows(db.opportunities) and not rows(db.scores)
    run, = rows(db.runs)
    assert run.status == "failed" and run.stats["error"]


def test_one_bad_form_does_not_stop_the_rest(usac, monkeypatch):
    real = filters.build_lead

    def build(basic, services, year):
        if basic["application_number"] == ORIGINAL:
            raise KeyError("broken")
        return real(basic, services, year)
    monkeypatch.setattr(intake, "build_lead", build)
    results = intake.intake([ORIGINAL, AMENDED], "bidsculper", now=NOW)
    assert [r["outcome"] for r in results] == ["error", "created"]
    assert rows(db.runs)[0].status == "partial"


# ---- daily sync on the same recorded rows ------------------------------------

def sync(feed, **kw):
    """The daily sync, reading the recorded rows the way USAC answers it: Category 2 rows only."""
    client = intake.UsacClient()
    client.services = lambda year: [copy.deepcopy(r) for r in feed["services"]
                                    if r["funding_year"] == year and r["service_category"] == "Category 2"]
    return runner.sync(**{"now": NOW, "funding_year": "2027", "client": client, **kw})


def test_daily_sync_adds_never_amended_forms(usac):
    result = sync(usac)
    assert (result["status"], result["inserted"], result["errors"]) == ("ok", 2, 0)
    board = {r.notice_id: r for r in rows(db.opportunities)}
    assert set(board) == {NID, f"erate-470-{AMENDED}"}                    # one lead per form
    raw = json.loads(board[NID].raw_json)
    assert raw["basic"]["form_version"] == "Original"
    assert raw["services"] and {r["form_version"] for r in raw["services"]} == {"Original"}
    again = sync(usac)
    assert (again["inserted"], again["updated"], again["unchanged"]) == (0, 0, 2)


@pytest.mark.parametrize("flip", [False, True])
def test_daily_sync_uses_current_rows_in_any_order(usac, flip):
    versions = [r["form_version"] for r in usac["basic"] if r["application_number"] == AMENDED]
    assert versions == ["Original", "Current"]                            # as recorded
    if flip:
        usac["basic"].reverse()
    sync(usac)
    lead, = [r for r in rows(db.opportunities) if r.notice_id == f"erate-470-{AMENDED}"]
    raw = json.loads(lead.raw_json)
    assert raw["basic"]["form_version"] == "Current" and "23106643" in lead.link
    expected = [r for r in usac["services"]
                if r["application_number"] == AMENDED and r["form_version"] == "Current"]
    assert raw["services"] == expected and expected


def test_daily_sync_ignores_superseded_service_rows(usac):
    """The amendment dropped Category 2: only the old Original rows still list it."""
    for row in usac["services"]:
        if row["application_number"] == AMENDED and row["form_version"] == "Current":
            row.update(service_category="Category 1", function="Internet Access")
    sync(usac)
    assert {r.notice_id for r in rows(db.opportunities)} == {NID}


def test_daily_sync_leaves_intake_leads_alone(usac):
    intake.intake([ORIGINAL, AMENDED], "bidsculper", now=NOW)
    with db.engine.begin() as conn:
        conn.execute(db.opportunities.update().where(db.opportunities.c.notice_id == NID)
                     .values(title="Julio's own title"))
    tables = (db.opportunities, db.scores, db.score_history, db.notice_linecard_tags)
    before = [rows(t) for t in tables]
    edit(usac, ORIGINAL, billed_entity_name="New Name From USAC", contact_email="changed@district.test")
    result = sync(usac, now=NOW + timedelta(hours=1))
    assert (result["inserted"], result["updated"], result["unchanged"]) == (0, 0, 2)
    assert [rows(t) for t in tables] == before


def test_daily_sync_still_filters_never_amended_forms(usac):
    assert sync(usac, state="NC")["inserted"] == 0
    assert sync(usac, funding_year="2026")["inserted"] == 0
    assert sync(usac, cutoff=datetime(2027, 1, 19).date())["inserted"] == 0
    edit(usac, ORIGINAL, f470_status="Canceled")
    edit(usac, AMENDED, allowable_contract_date="2026-12-30T00:00:00.000")
    assert sync(usac)["inserted"] == 0
    edit(usac, ORIGINAL, f470_status="Certified")
    for row in usac["services"]:
        row["function"] = "Miscellaneous"
    assert sync(usac)["inserted"] == 0
    assert not rows(db.opportunities)


# ---- API --------------------------------------------------------------------

def test_bot_adds_forms_through_the_api(usac):
    with http() as c:
        r = c.post(PATH, headers=BOT, json={"numbers": [ORIGINAL, "270099999"]})
        again = c.post(PATH, headers=OWNER, json={"number": int(ORIGINAL)})
        page = c.get(f"/opportunities/{NID}", headers=BOT)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["created"], body["exists"], body["failed"]) == (1, 0, 1)
    assert set(body["results"][0]) == {"number", "notice_id", "outcome", "title", "department", "pop_state",
                                       "due_at", "due_time_verified", "link", "message"}
    assert "results[].title" in body["untrusted_fields"] and body["untrusted_notice"]
    assert again.status_code == 200 and again.json()["exists"] == 1
    assert page.status_code == 200
    assert json.loads(rows(db.opportunities)[0].raw_json)["added_by"] == "grok-test"
    added, = [a for a in rows(db.audit_log) if a.notice_id == NID and a.method == "POST"]
    assert added.actor == "grok-test" and added.event == f"POST {PATH} (lead added)"
    assert sum(a.event == f"POST {PATH}" for a in rows(db.audit_log)) == 2    # the calls themselves


@pytest.mark.parametrize("body", [
    {}, {"numbers": []}, {"numbers": "270008789"}, {"numbers": [None]}, {"numbers": ["270008789"], "label": "bid"},
    {"numbers": [str(270000000 + i) for i in range(51)]},
    {"numbers": [str(270000000 + i) for i in range(50)], "number": "270008789"},
])
def test_bad_bodies_are_422(usac, body):
    with http() as c:
        assert c.post(PATH, headers=BOT, json=body).status_code == 422
    assert not rows(db.opportunities) and not rows(db.runs)


def test_who_may_add(usac):
    password = "a long enough password"
    profiles.create({"username": "sam", "display_name": "Sam Test", "email": "sam@pardodigital.com",
                     "role": "viewer"}, "julio")
    profiles.set_password("sam", password, "julio")
    c = http()
    assert c.post(PATH, json={"numbers": [ORIGINAL]}).status_code == 401
    assert c.post("/auth/login", json={"username": "sam", "password": password}, headers=SAME).status_code == 200
    viewer = c.post(PATH, json={"numbers": [ORIGINAL]}, headers=SAME)
    assert viewer.status_code == 403 and "read only" in viewer.json()["detail"]
    profiles.change("sam", {"role": "member"}, "julio")
    assert c.post(PATH, json={"numbers": [ORIGINAL]}, headers=SAME).status_code == 403
    assert not rows(db.opportunities)
    profiles.change("sam", {"role": "admin"}, "julio")
    assert c.post(PATH, json={"numbers": [ORIGINAL]}, headers=SAME).json()["created"] == 1
