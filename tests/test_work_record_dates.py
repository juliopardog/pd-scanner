"""Work record due / qa_deadline: PATCH overrides, dates read from facts, and which one wins.

The BidSculper facts in fixtures/bidsculper_due_facts.json are the 45 real ones, so their
dates are literal; nothing in the parser reads the clock. Everything else is utcnow() plus an offset.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import insert, inspect, select, text, update

from scanner import merge
from scanner.db import (
    bid_facts, contract_work_record_history, contract_work_records, document_gates, engine, ensure_schema, metadata,
    notice_deadlines, notice_watch, opportunities, utcnow,
)
from scanner.fact_dates import ET, read
from scanner.work_record import pick_effective
from test_contract_work_record import BOT, OWNER, add_notice, at_hour, client, fresh_db  # noqa: F401

SAMPLES = json.loads((Path(__file__).parent / "fixtures" / "bidsculper_due_facts.json").read_text())
URL = "/opportunities/N1/work-record"


def fact(summary, nid="N1", author="bidsculper", ago=0, **kw):
    with engine.begin() as c:
        return c.execute(insert(bid_facts).values(
            notice_id=nid, author=author, kind="requirement", summary=summary,
            created_at=utcnow() - timedelta(minutes=ago), **kw)).inserted_primary_key[0]


def ladder(kind, at, source, nid="N1"):
    with engine.begin() as c:
        c.execute(insert(notice_deadlines).values(notice_id=nid, kind=kind, slot="", at=at, source=source,
                                                  active=True, status="active", version=1))


def snapshot():
    """Every row of every table a date override must not touch."""
    with engine.connect() as c:
        return {t.name: [tuple(r) for r in c.execute(select(t))]
                for t in (opportunities, notice_watch, notice_deadlines, bid_facts, document_gates)}


def everything():
    with engine.connect() as c:
        return {t.name: [tuple(map(str, r)) for r in c.execute(select(t))] for t in metadata.sorted_tables
                if t.name not in ("api_credentials", "audit_log")}


def get(client, who=BOT):  # noqa: F811
    r = client.get(URL, headers=who)
    assert r.status_code == 200, r.text
    return r.json()


def same(shown, at):
    return datetime.fromisoformat(shown) == at


# ---- overrides ----

def test_patch_stores_overrides_with_author_and_time(client):  # noqa: F811
    add_notice(response_deadline=None)
    before, start = snapshot(), utcnow()
    due, qa = at_hour(30, 22), at_hour(12, 20)
    r = client.patch(URL, headers=BOT, json={"due": due.astimezone(ET).isoformat(),
                                             "qa_deadline": qa.strftime("%Y-%m-%dT%H:%M:%SZ")})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] == ["due", "qa_deadline"]
    g = get(client)
    for field, at in (("due", due), ("qa_deadline", qa)):
        assert same(g[f"{field}_at"], at) and same(g[f"{field}_override"], at)
        assert g[f"{field}_et"] == at.astimezone(ET).isoformat()
        assert g[f"{field}_source"] == "work_record"
        assert g[f"{field}_override_by"] == "grok-test"
        assert start <= datetime.fromisoformat(g[f"{field}_override_at"]) <= utcnow()
        assert field not in g["missing"]
    assert g["updated_by"] == "grok-test"
    assert snapshot() == before                     # notice, watcher, ladder, gate and facts as they were


def test_null_clears_and_history_keeps_iso_values(client):  # noqa: F811
    stored = at_hour(20)
    add_notice(response_deadline=stored)
    first, second = at_hour(30), at_hour(31)
    client.patch(URL, headers=BOT, json={"due": first.isoformat()})
    client.patch(URL, headers=OWNER, json={"due": second.isoformat()})
    assert get(client)["due_override_by"] == "julio"
    assert client.patch(URL, headers=BOT, json={"due": second.isoformat()}).json()["changed"] == []   # same instant
    assert get(client)["due_override_by"] == "julio"
    g = client.patch(URL, headers=BOT, json={"due": None}).json()
    assert g["changed"] == ["due"] and g["due_source"] == "sam" and same(g["due_at"], stored)
    assert g["due_override"] is g["due_override_by"] is g["due_override_at"] is None
    with engine.connect() as c:
        h = c.execute(select(contract_work_record_history).order_by(contract_work_record_history.c.id)).all()
    assert [(r.field, r.old_value, r.new_value, r.changed_by) for r in h] == [
        ("due", None, first.isoformat(), "grok-test"),
        ("due", first.isoformat(), second.isoformat(), "julio"),
        ("due", second.isoformat(), None, "grok-test")]


@pytest.mark.parametrize("field", ["due", "qa_deadline"])
@pytest.mark.parametrize("bad", ["x", "", "2027-01-08", "2027-01-08T17:00:00", "2027-13-08T17:00:00Z",
                                 "0001-01-01T00:00:00+14:00", 1800000000, True, ["2027-01-08T17:00:00Z"]])
def test_bad_datetime_is_422(client, field, bad):  # noqa: F811
    add_notice()
    r = client.patch(URL, headers=BOT, json={field: bad, "done": "y"})
    assert r.status_code == 422 and "UTC offset" in r.text
    with engine.connect() as c:
        assert c.execute(select(contract_work_records)).first() is None


def test_date_patch_needs_a_token(client):  # noqa: F811
    add_notice()
    assert client.patch(URL, json={"due": at_hour(5).isoformat()}).status_code == 401
    assert client.patch(URL, json={"qa_deadline": None}, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_columns_are_added_to_an_existing_table():
    cols = [f"{c}{s}" for c in ("due_override", "qa_deadline_override") for s in ("", "_by", "_at")]
    add_notice()
    with engine.begin() as c:
        c.execute(insert(contract_work_records).values(notice_id="N1", done="kept"))
        for name in cols:
            c.execute(text(f"ALTER TABLE contract_work_records DROP COLUMN {name}"))
    ensure_schema()
    ensure_schema()                                 # safe to run again
    assert set(cols) <= {c["name"] for c in inspect(engine).get_columns("contract_work_records")}
    with engine.connect() as c:
        row = c.execute(select(contract_work_records)).one()
    assert row.done == "kept" and row.due_override is None


# ---- which value wins ----

def test_pick_effective_order():
    m, o, f, n = (at_hour(d) for d in (1, 2, 3, 4))
    assert pick_effective(m, o, f, (n, "sam")) == (m, "manual")
    assert pick_effective(None, o, f, (n, "sam")) == (o, "work_record")
    assert pick_effective(None, None, f, (n, "sam")) == (f, "fact")
    assert pick_effective(None, None, None, (n, "sam")) == (n, "sam")
    assert pick_effective(None, None, None, (None, None)) == (None, None)


def test_due_precedence(client):  # noqa: F811
    notice, stated, override, manual = at_hour(10), at_hour(11), at_hour(12), at_hour(13)
    add_notice(response_deadline=notice)
    assert get(client)["due_source"] == "sam"
    fid = fact(f"due: {stated.isoformat()}")
    g = get(client)
    assert g["due_source"] == "fact" and same(g["due_at"], stated)
    assert (g["due_fact_id"], g["due_fact_author"]) == (fid, "bidsculper") and same(g["due_fact"], stated)
    client.patch(URL, headers=BOT, json={"due": override.isoformat()})
    g = get(client)
    assert g["due_source"] == "work_record" and same(g["due_at"], override) and g["due_fact_id"] == fid
    with engine.begin() as c:
        c.execute(insert(notice_watch).values(notice_id="N1", manual_deadline=manual, manual_by="julio"))
    g = get(client)
    assert g["due_source"] == "manual" and same(g["due_at"], manual) and same(g["due_override"], override)


def test_manual_due_row_beats_override(client):  # noqa: F811
    add_notice(response_deadline=None)
    client.patch(URL, headers=BOT, json={"due": at_hour(12).isoformat()})
    ladder("DUE", at_hour(9), "manual")
    g = get(client)
    assert g["due_source"] == "manual" and same(g["due_at"], at_hour(9))


def test_qa_precedence(client):  # noqa: F811
    notice, stated, override, manual = at_hour(3), at_hour(4), at_hour(5), at_hour(6)
    add_notice()
    ladder("QUESTIONS", notice, "gate")
    assert get(client)["qa_deadline_source"] == "gate"
    fid = fact(f"questions_due={stated.isoformat()}")
    g = get(client)
    assert g["qa_deadline_source"] == "fact" and same(g["qa_deadline_at"], stated) and g["qa_deadline_fact_id"] == fid
    client.patch(URL, headers=BOT, json={"qa_deadline": override.isoformat()})
    g = get(client)
    assert g["qa_deadline_source"] == "work_record" and same(g["qa_deadline_at"], override)
    with engine.begin() as c:
        c.execute(update(notice_deadlines).values(at=manual, source="manual"))
    g = get(client)
    assert g["qa_deadline_source"] == "manual" and same(g["qa_deadline_at"], manual)


def test_newest_live_usable_fact_wins(client):  # noqa: F811
    add_notice(response_deadline=None)
    day = {n: at_hour(n) for n in (7, 8, 9)}
    older = fact(f"due: {day[7].isoformat()}", ago=30)
    newer = fact(f"due: {day[8].isoformat()}", ago=20)
    fact(f"due: {day[9].isoformat()}", ago=10, superseded_by_id=999)
    fact("Deliver 40 laptops by Fri Jan 8, 2027, 5:00 PM ET", ago=5)
    assert get(client)["due_fact_id"] == newer
    with engine.begin() as c:
        c.execute(update(bid_facts).where(bid_facts.c.id == newer).values(superseded_by_id=999))
    assert get(client)["due_fact_id"] == older
    with engine.begin() as c:
        c.execute(update(bid_facts).values(superseded_by_id=999))
    g = get(client)
    assert g["due_at"] is None and g["due_fact_id"] is None and "due" in g["missing"]


def test_list_shows_dates_and_reading_writes_nothing(client):  # noqa: F811
    for nid in ("N1", "N2"):
        add_notice(nid, response_deadline=None)
        assert client.post(f"/opportunities/{nid}/status", headers=OWNER, json={"status": "bid"}).status_code == 201
    client.patch(URL, headers=BOT, json={"due": at_hour(9).isoformat(), "qa_deadline": at_hour(2).isoformat()})
    fact(f"due: {at_hour(4).isoformat()}\nqa_deadline: {at_hour(1).isoformat()}", nid="N2")
    client.get("/whoami", headers=BOT)
    before = everything()
    items = client.get("/work-records", headers=BOT).json()["items"]
    get(client)
    assert everything() == before
    assert [(i["notice_id"], i["due_source"], i["qa_deadline_source"]) for i in items] == [
        ("N2", "fact", "fact"), ("N1", "work_record", "work_record")]
    assert not any({"due", "qa_deadline"} & set(i["missing"]) for i in items)


def test_merge_carries_overrides(client):  # noqa: F811
    add_notice("N1")
    add_notice("N2")
    mine, theirs, qa = at_hour(9), at_hour(10), at_hour(3)
    client.patch(URL, headers=OWNER, json={"due": mine.isoformat()})
    client.patch("/opportunities/N2/work-record", headers=BOT,
                 json={"due": theirs.isoformat(), "qa_deadline": qa.isoformat()})
    with engine.begin() as c:
        merge._repoint(c, "N2", "N1")
    g = get(client)
    assert same(g["due_override"], mine) and g["due_override_by"] == "julio"
    assert same(g["qa_deadline_override"], qa) and g["qa_deadline_override_by"] == "grok-test"
    assert g["qa_deadline_override_at"]
    with engine.connect() as c:
        h = c.execute(select(contract_work_record_history).where(
            contract_work_record_history.c.changed_by == "merge")).all()
    assert {(r.field, r.old_value, r.new_value) for r in h} == {
        ("due", theirs.isoformat(), mine.isoformat()), ("qa_deadline", qa.isoformat(), qa.isoformat())}


# ---- a bot-written date can hold an unapproved email back, never let one out ----

def test_send_lane_does_not_trust_bot_dates_to_open_the_cutoff():
    from types import SimpleNamespace

    from scanner.send_lane import _co_reasons
    add_notice(contact_email="co@va.gov")
    row, now = SimpleNamespace(notice_id="N1", to_addrs=["co@va.gov"]), utcnow()

    def override(at):
        with engine.begin() as c:
            c.execute(update(contract_work_records).values(qa_deadline_override=at))

    def codes():
        with engine.connect() as c:
            return [f["code"] for f in _co_reasons(c, row, now)]
    with engine.begin() as c:
        c.execute(insert(contract_work_records).values(notice_id="N1", question_channel="email"))
    override(now + timedelta(days=5))
    assert codes() == ["cutoff_unknown"]
    ladder("QUESTIONS", now - timedelta(days=1), "gate")
    assert codes() == ["cutoff_passed"]
    with engine.begin() as c:
        c.execute(update(notice_deadlines).values(at=now + timedelta(days=5)))
    assert codes() == []
    override(now - timedelta(hours=1))
    assert codes() == ["cutoff_passed"]


# ---- reading dates from facts ----

def et(*a):
    return datetime(*a, tzinfo=ET)


CHECK = "Due-date check (BidSculper, Dec 31 2026): real due "


def test_the_45_real_facts():
    due = {f["fact_id"]: read("due", f["summary"]) for f in SAMPLES}
    qa = {f["fact_id"]: read("qa_deadline", f["summary"]) for f in SAMPLES}
    assert len(due) == 45
    # date only (3), time UNVERIFIABLE, DISPUTED
    assert {i for i, at in due.items() if at is None} == {3147, 3149, 3154, 3171, 3178}
    assert sum(at is not None for at in due.values()) == 40
    for i, want in {3138: et(2027, 1, 8, 17), 3140: et(2027, 1, 4, 17), 3143: et(2027, 1, 13, 2),
                    3145: et(2027, 1, 24, 2, 59), 3148: et(2027, 1, 20, 16), 3152: et(2027, 1, 20, 10),
                    3156: et(2027, 1, 7, 12), 3162: et(2027, 1, 12, 12), 3165: et(2027, 1, 13, 18),
                    3166: et(2027, 2, 5, 17), 3174: et(2027, 3, 6, 1), 3183: et(2027, 1, 21, 16, 30)}.items():
        assert due[i] == want, i
    # 3168 says "Questions due Mon Jan 4." with no time, so it isn't used
    assert {i: at for i, at in qa.items() if at} == {3177: et(2027, 1, 7, 15), 3184: et(2027, 1, 15, 15)}


def test_real_prose_through_the_api(client):  # noqa: F811
    add_notice(response_deadline=at_hour(3))
    f = next(f for f in SAMPLES if f["fact_id"] == 3184)
    fid = fact(f["summary"])
    g = get(client)
    assert g["due_et"] == "2027-02-17T15:00:00-05:00" and g["qa_deadline_et"] == "2027-01-15T15:00:00-05:00"
    assert g["due_source"] == g["qa_deadline_source"] == "fact"
    assert g["due_fact_id"] == g["qa_deadline_fact_id"] == fid
    assert "qa_deadline" not in g["missing"]


@pytest.mark.parametrize("said,want", [
    ("Wed Jan 20, 2027, 2:00 PM CT", (2027, 1, 20, 15)),
    ("Wed Jan 20, 2027, 2:00 PM Arizona time", (2027, 1, 20, 16)),
    ("Tue Jul 20, 2027, 2:00 PM Arizona time", (2027, 7, 20, 17)),
    ("Tue Jul 20, 2027, 2:00 PM MT", (2027, 7, 20, 16)),
    ("Wed Jan 20, 2027, 11:59 PM PST = 2:59 AM ET", (2027, 1, 21, 2, 59)),
    ("Fri Dec 31, 2027, 11:59 PM PST = Sat Jan 1, 2:59 AM ET", (2028, 1, 1, 2, 59)),
    ("Wed Jan 20, 2027, noon ET", (2027, 1, 20, 12)),
    ("Tue Jan 20, 2027, 2:00 PM ET", None),                    # it's a Wednesday
    ("Wed Jan 20, 2027, 2:00 PM CT = 4:00 PM ET", None),       # the two sides disagree
    ("Wed Jan 20, 2027, 2:00 PM", None),
    ("Wed Jan 20, 2027, 2:00 PM local time", None),
    ("Wed Jan 20, 2:00 PM ET", None),
    ("Wed Jan 20, 2027, midnight ET", None),
    ("Wed Jan 20, 2027, midnight CT", None),
    ("Wed Jan 20, 2027, 14:00 PM ET", None),
    ("Sun Feb 30, 2027, 2:00 PM ET", None),
    ("Wed Jan 20, 2027; last year's was 2:00 PM ET", None),
])
def test_prose_times(said, want):
    assert read("due", CHECK + said + ". Source: RFP.") == (et(*want) if want else None)


def test_only_due_check_prose_is_read():
    assert read("due", "real due Wed Jan 20, 2027, 2:00 PM ET") is None
    assert read("due", "Note: Due-date check (BidSculper): real due Wed Jan 20, 2027, 2:00 PM ET") is None
    assert read("qa_deadline", "Questions due Fri Jan 15, 2027, 3:00 PM ET") is None


@pytest.mark.parametrize("what,said", [
    ("due", "due: {}"), ("due", "DUE_DATE={}"), ("due", "Response_Deadline: {}."), ("due", "due_at = {}; done"),
    ("due", 'json {{"due": "{}", "x": 1}}'), ("due", "agency: VA\ndue: {}"),
    ("qa_deadline", "qa_deadline: {}"), ("qa_deadline", "questions_due={}"), ("qa_deadline", "Questions_Deadline: {}"),
    ("qa_deadline", "due: 2027-02-08T17:00:00Z, qa_deadline: {}"),
])
@pytest.mark.parametrize("value", ["2027-01-08T17:00:00-05:00", "2027-01-08T22:00:00Z", "2027-01-08 22:00+00:00"])
def test_structured_keys(what, said, value):
    want = datetime(2027, 1, 8, 22, tzinfo=timezone.utc)
    assert read(what, said.format(value)) == want
    assert read(what, "see subject", said.format(value).lower()) == want
    assert read("due" if what == "qa_deadline" else "qa_deadline", said.split(",")[-1].format(value)) is None


@pytest.mark.parametrize("said", [
    "due: 2027-01-08", "due: 2027-01-08T17:00:00", "due: 2027-01-08T17:00 ET", "due: 2027-02-30T17:00:00Z",
    "site visit due: 2027-01-08T17:00:00Z", "DISPUTED due\ndue: 2027-01-08T17:00:00Z",
    "due: 2027-01-08T17:00:00Z\ndue: 2027-01-09T17:00:00Z", "", "due: soon"])
def test_unclear_structured_values_are_skipped(said):
    assert read("due", said) is None
