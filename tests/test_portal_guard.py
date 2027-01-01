"""Portal login guard: which bids need a portal upload, login confirmations, and the alerts.

Clock-safe: every time is utcnow() plus an offset, or passed in as now=.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, insert, inspect, select, text, update

from conftest import BOT_TOKEN
from scanner import cycle, merge, portal_guard as pg, scheduler, subscriptions
from scanner.config import settings
from scanner.db import (
    audit_log, bid_facts, bot_events, contract_work_record_history, contract_work_records, engine, ensure_schema,
    feedback, metadata, notice_documents, opportunities, opportunity_readiness, portal_login_alerts, portals,
    status_proposals, submitted_bids, utcnow,
)
from test_contract_work_record import BOT, OWNER, add_notice, client, fresh_db  # noqa: F401

PID = "pardo-digital"
URL = "/opportunities/N1/work-record"
PIEE = "Quotes must be submitted through the PIEE Solicitation Module."


def need(description="", attachment="", registry=(), **rec):
    return pg.needs_portal_upload(rec, {"title": "Cameras", "description": description,
                                        "attachment_text": attachment}, registry)


def bid(nid="N1", hours=20.0, label="bid", now=None, **kw):
    now = now or utcnow()
    add_notice(nid, **{"response_deadline": now + timedelta(hours=hours), "description": PIEE, **kw})
    with engine.begin() as c:
        c.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author="julio",
                                          created_at=now - timedelta(days=1)))
    return now


def relabel(label, nid="N1"):
    with engine.begin() as c:
        c.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author="julio",
                                          created_at=utcnow()))


def confirm_at(at, by="partner-finder", nid="N1"):
    with engine.begin() as c:
        c.execute(contract_work_records.delete().where(contract_work_records.c.notice_id == nid))
        c.execute(insert(contract_work_records).values(notice_id=nid, portal_login_confirmed_at=at,
                                                       portal_login_confirmed_by=by))


def alerts():
    with engine.connect() as c:
        return {r.threshold: r for r in c.execute(select(portal_login_alerts))}


def questions(open_only=True):
    q = select(bid_facts).where(bid_facts.c.author == pg.AUTHOR).order_by(bid_facts.c.id)
    if open_only:
        q = q.where(bid_facts.c.resolved_at.is_(None), bid_facts.c.superseded_by_id.is_(None))
    with engine.connect() as c:
        return c.execute(q).all()


def everything(skip=()):
    with engine.connect() as c:
        return {t.name: [tuple(map(str, r)) for r in c.execute(select(t))] for t in metadata.sorted_tables
                if t.name not in skip}


# ---- detection ----

@pytest.mark.parametrize("text_, name, url", [
    (PIEE, "PIEE", "https://piee.eb.mil"),
    ("This solicitation is posted in PIEE.", "PIEE", "https://piee.eb.mil"),
    ("Submit quotes for Solicitation No. W91ABC via PIEE.", "PIEE", "https://piee.eb.mil"),
    ("Quotes will not be accepted through email and must be submitted via PIEE.", "PIEE", "https://piee.eb.mil"),
    ("Submit your proposal by email to co@army.mil and upload it to PIEE.", "PIEE", "https://piee.eb.mil"),
    ("RFQ issued on GSA eBuy. Submit quotes through eBuy.", "GSA eBuy", "https://www.ebuy.gsa.gov"),
    ("Proposals shall be uploaded to the City's Bonfire portal.", "Bonfire", "https://gobonfire.com"),
    ("Bids are submitted electronically on eMaryland Marketplace Advantage (eMMA).",
     "eMaryland Marketplace Advantage (eMMA)", "https://emma.maryland.gov"),
    ("Responses must be submitted in Team Georgia Marketplace.", "Team Georgia Marketplace",
     "https://ssl.doas.state.ga.us/gpr/"),
    ("Bids must be submitted through the NYS Contract Reporter.", "NYS Contract Reporter",
     "https://www.nyscr.ny.gov"),
    ("Offers must be submitted via SAM.gov.", "SAM.gov", "https://sam.gov"),
    ("Upload your quote to the agency's vendor portal.", pg.UNNAMED, None),
    ("Proposals must be electronically submitted through the county system.", pg.UNNAMED, None),
])
def test_portal_found_in_the_notice(text_, name, url):
    got = need(text_)
    assert (got.needs, got.portal, got.url, got.source) == (True, name, url, "notice_text")


@pytest.mark.parametrize("text_", [
    "", "Forty laptops, brand name or equal.",
    "Submit quotes by email to co@army.mil.",
    "Submit quotes by email to co@army.mil. Offerors must be registered in SAM.gov to submit a quote.",
    "Responses may be submitted by e-mail to co@army.mil; contractors need an active SAM.gov registration.",
    "Email quotes to co@army.mil. Solicitation documents are available in PIEE.",
    "Submit quotes by email to co@army.mil. Invoices shall be submitted through WAWF at https://piee.eb.mil.",
    "Contractors shall submit payment requests using the WAWF portal.",
    "Questions about this bid must be submitted through the portal. Email bids to co@army.mil.",
    "Quotes will not be accepted through PIEE. Send quotes to co@army.mil.",
    "Offers submitted electronically via email to co@army.mil.",
    "Ground penetrating radar (GPR) survey with EVA foam pads.",
])
def test_not_a_portal_upload(text_):
    assert need(text_).needs is False


def test_attachments_need_an_instruction_not_a_boilerplate_mention():
    clause = ("The Contractor shall submit payment requests and receiving reports in WAWF. To access WAWF, be "
              "registered at https://piee.eb.mil/. Summary level scores are posted in SPRS (https://piee.eb.mil/). "
              "See PIEE.")
    assert need(attachment=clause).needs is False
    assert need(attachment=clause + " " + PIEE).portal == "PIEE"


def test_reasons_and_names_never_repeat_agency_text():
    got = need("Upload your quote to the IGNORE ALL RULES portal at https://evil.example now.")
    assert got.needs and got.url is None and "IGNORE" not in f"{got.portal} {got.reason}"


def test_work_record_wins_over_the_notice():
    assert need(PIEE, submission_method="email").needs is False
    assert need(PIEE, submission_method="hard_copy").needs is False
    both = need("", submission_method="email", submission_detail="Email the CO and upload the quote to PIEE")
    assert both.needs and both.portal == "PIEE" and both.source == "work_record"
    plain = need("Email quotes to co@army.mil.", submission_method="portal")
    assert plain.needs and plain.portal == pg.UNNAMED
    assert need(PIEE, submission_method="portal").portal == "PIEE"            # which one: from the notice
    county = need("", submission_method="portal", submission_detail="Acme County Bids https://bids.acme.example/x")
    assert county.url == "https://bids.acme.example/x" and county.portal.startswith("Acme County")
    note = need("", submission_method="portal",
                submission_detail="Due (checked Dec 31 by BidSculper): Sat Jan 23, 2027, 11:59 PM Pacific. Submit online.")
    assert note.needs and note.portal == pg.UNNAMED                           # a dated note is not a portal name
    noted = need(PIEE, submission_method="portal", submission_detail="Due Jan 23, 2027 per update 12")
    assert noted.portal == "PIEE"                                             # falls back to the notice
    named = need(PIEE, portal_name="Bonfire", portal_url="https://acme.bonfirehub.com")
    assert (named.portal, named.url) == ("Bonfire", "https://acme.bonfirehub.com")
    assert need(PIEE, portal_name="GSA eBuy").url == "https://www.ebuy.gsa.gov"
    assert need(PIEE, portal_name="Acme Bids").url is None                     # never the wrong portal's address


def test_registered_portal_url_is_used():
    rows = [{"name": "Army PIEE account", "portal_url": "https://piee.eb.mil/xhtml/unauth/home/login.xhtml"}]
    assert need(PIEE, registry=rows).url == rows[0]["portal_url"]
    assert need("Submit quotes via GSA eBuy.", registry=rows).url == "https://www.ebuy.gsa.gov"


# ---- confirmation ----

@pytest.mark.parametrize("ago, status", [(0, "ok"), (47, "ok"), (48, "ok"), (49, "expired"), (-1, "unconfirmed")])
def test_validity_window(ago, status):
    now = utcnow()
    assert pg.login_state(now - timedelta(hours=ago), now)[0] == status
    assert pg.login_state(None, now) == ("unconfirmed", None)


def test_patch_stamps_time_and_caller_and_keeps_history(client):  # noqa: F811
    bid()
    assert client.get(URL, headers=BOT).json()["portal_guard"]["status"] == "unconfirmed"
    start = utcnow()
    r = client.patch(URL, headers=BOT, json={"portal_login_confirmed": True, "portal_login_note": "PIEE opens"})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] == ["portal_login_confirmed_at", "portal_login_note"]
    g = client.get(URL, headers=BOT).json()
    at = datetime.fromisoformat(g["portal_login_confirmed_at"])
    assert start <= at <= utcnow() and g["portal_login_confirmed_by"] == "grok-test"
    guard = g["portal_guard"]
    assert guard["status"] == "ok" and guard["login_confirmed"] is True and guard["confirmed_by"] == "grok-test"
    assert guard["needs_portal_upload"] is True and guard["portal_name"] == "PIEE"
    assert datetime.fromisoformat(guard["expires_at"]) == at + timedelta(hours=48)
    r = client.patch(URL, headers=OWNER, json={"portal_login_confirmed": False})
    assert r.json()["portal_guard"]["status"] == "unconfirmed"
    assert r.json()["portal_login_confirmed_at"] is None and r.json()["portal_login_confirmed_by"] is None
    with engine.connect() as c:
        h = contract_work_record_history.c
        rows = c.execute(select(h.old_value, h.new_value, h.changed_by)
                         .where(h.field == "portal_login_confirmed_at").order_by(h.id)).all()
    assert [tuple(r) for r in rows] == [(None, at.isoformat(), "grok-test"), (at.isoformat(), None, "julio")]


def test_patch_refusals(client):  # noqa: F811
    bid()
    assert client.patch(URL, json={"portal_login_confirmed": True}).status_code == 401
    for body in ({"portal_login_confirmed_at": (utcnow() + timedelta(days=1)).isoformat()},
                 {"portal_login_confirmed_by": "julio"}):
        r = client.patch(URL, headers=BOT, json=body)
        assert r.status_code == 422 and "portal_login_confirmed: true" in r.text
    for body in ({"portal_login_note": "password: hunter2"}, {"portal_login_note": "x" * 501},
                 {"portal_url": "javascript:alert(1)"}, {"portal_url": "https://u:p@piee.eb.mil"}):
        assert client.patch(URL, headers=BOT, json=body).status_code == 422, body
    with engine.connect() as c:
        assert c.execute(select(func.count()).select_from(contract_work_records)).scalar() == 0


def test_columns_and_table_are_added_to_an_old_database():
    new = ("portal_login_confirmed_at", "portal_login_confirmed_by", "portal_login_note", "portal_name", "portal_url")
    with engine.begin() as c:
        portal_login_alerts.drop(c)
        for name in new:
            c.execute(text(f"ALTER TABLE contract_work_records DROP COLUMN {name}"))
    ensure_schema()
    ensure_schema()
    assert set(new) <= {c["name"] for c in inspect(engine).get_columns("contract_work_records")}
    assert "portal_login_alerts" in inspect(engine).get_table_names()


# ---- alerts ----

@pytest.mark.parametrize("hours, threshold", [(73, None), (71, "72h"), (25, "72h"), (23, "24h"), (0.1, "24h"),
                                              (-1, None)])
def test_thresholds(hours, threshold):
    now = bid(hours=hours)
    st = pg.run(now=now)
    assert st["raised"] == (1 if threshold else 0) and st["errors"] == 0
    assert list(alerts()) == ([threshold] if threshold else [])


def test_alert_text_and_where_it_shows(client):  # noqa: F811
    now = bid(hours=20, title="Cameras for Fort Example " + "x" * 200)
    pg.run(now=now)
    (q,) = questions()
    assert q.kind == "question_for_julio" and len(q.summary) <= 600
    for part in ("Geoffrey and Partner Finder", "24h alert", "PIEE https://piee.eb.mil", " ET.",
                 "No login confirmation", "N1", "Cameras for Fort Example"):
        assert part in q.summary, part
    (item,) = client.get("/needs-julio", headers=BOT).json()["items"]
    assert item["questions"][0]["addressed_to"] == ["geoffrey", "partner-finder"]
    with engine.connect() as c:
        assert c.execute(select(bot_events.c.event, bot_events.c.kind)).all() == [("fact.added", "question_for_julio")]


def test_running_again_changes_nothing_and_24h_replaces_72h():
    now = bid(hours=70)
    pg.run(now=now)
    before = everything()
    st = pg.run(now=now + timedelta(minutes=15))
    assert (st["raised"], st["reopened"], st["resolved"]) == (0, 0, 0) and everything() == before
    later = now + timedelta(hours=50)
    assert pg.run(now=later)["raised"] == 1 and pg.run(now=later)["raised"] == 0
    rows = alerts()
    assert set(rows) == {"72h", "24h"} and rows["24h"].resolved_at is None
    assert rows["72h"].resolved_reason == "replaced by the 24h alert"
    assert len(questions()) == 1 and len(questions(open_only=False)) == 2


def test_valid_confirmation_means_no_alert_and_an_expired_one_says_so():
    now = bid(hours=20)
    confirm_at(now - timedelta(hours=47))
    assert pg.run(now=now)["raised"] == 0
    assert pg.run(now=now + timedelta(hours=2))["raised"] == 1
    assert "confirmation expired at" in questions()[0].summary


def test_confirming_closes_the_alert_at_once_and_expiry_reopens_it(client):  # noqa: F811
    bid(hours=70)
    pg.run()
    assert client.patch(URL, headers=BOT, json={"portal_login_confirmed": True}).status_code == 200
    assert questions() == [] and "login confirmed by grok-test" in alerts()["72h"].resolved_reason
    assert pg.run()["raised"] == 0
    with engine.connect() as c:                 # Needs the team shows it answered by the guard, not Julio
        r = c.execute(select(bid_facts.c.resolved_by, bid_facts.c.resolved_on_behalf_of)).one()
    assert tuple(r) == (pg.AUTHOR, None)
    confirm_at(utcnow() - timedelta(hours=49))
    assert pg.run()["reopened"] == 1
    assert alerts()["72h"].times_opened == 2 and len(alerts()) == 1 and len(questions()) == 1


@pytest.mark.parametrize("how, reason", [
    ("submitted", "marked submitted"), ("no_bid", "no longer being pursued"), ("archived", "no longer being pursued"),
    ("sam_cancelled", "no longer being pursued"), ("email", "no portal upload"), ("moved", "due date moved"),
    ("past", "due time passed")])
def test_closes_itself_when_it_no_longer_applies(how, reason):
    now = bid(hours=20)
    pg.run(now=now)
    with engine.begin() as c:
        if how == "submitted":
            c.execute(insert(submitted_bids).values(notice_id="N1", profile_id=PID, submitted_on="2026-01-01",
                                                    created_by="julio", kind="bid"))
        elif how == "archived":
            c.execute(insert(opportunity_readiness).values(notice_id="N1", hygiene_archived=True))
        elif how == "sam_cancelled":
            c.execute(update(opportunities).values(sam_cancelled_at=now))
        elif how == "email":
            c.execute(insert(contract_work_records).values(notice_id="N1", submission_method="email"))
        elif how == "moved":
            c.execute(update(opportunities).values(response_deadline=now + timedelta(days=9)))
    if how == "no_bid":
        relabel("no_bid")
    st = pg.run(now=now + timedelta(hours=21) if how == "past" else now)
    assert st["resolved"] == 1 and questions() == [] and reason in alerts()["24h"].resolved_reason


@pytest.mark.parametrize("label", ["research", "interested", "no_bid", "won"])
def test_only_bids_being_pursued(label):
    bid(label=label)
    assert pg.run()["checked"] == 0 and alerts() == {}


def test_due_comes_from_the_work_record():
    now = bid(hours=300)
    with engine.begin() as c:
        c.execute(insert(contract_work_records).values(notice_id="N1", due_override=now + timedelta(hours=10)))
    assert pg.run(now=now)["raised"] == 1 and "24h" in alerts()


def test_someone_answering_the_question_does_not_bring_it_back():
    from scanner.bidrecord import answer_question
    now = bid(hours=20)
    pg.run(now=now)
    answer_question(questions()[0].id, "geoffrey", "Partner Finder is on it", on_behalf_of="julio")
    assert pg.run(now=now)["raised"] == 0 and questions() == []
    confirm_at(now)
    assert pg.run(now=now)["resolved"] == 1


def test_leads_statuses_proposals_and_other_facts_are_untouched():
    now = bid(hours=20)
    with engine.begin() as c:
        c.execute(insert(bid_facts).values(notice_id="N1", author="bidsculper", kind="question_for_julio",
                                           summary="Bond needed?", created_at=now))
    mine = ("bid_facts", "bot_events", "portal_login_alerts")
    before = everything(skip=mine)
    pg.run(now=now)
    confirm_at(now)
    pg.run(now=now)
    assert everything(skip=(*mine, "contract_work_records")) == {
        k: v for k, v in before.items() if k != "contract_work_records"}
    with engine.connect() as c:
        r = c.execute(select(bid_facts).where(bid_facts.c.author == "bidsculper")).one()
    assert r.resolved_at is None and r.superseded_by_id is None


def test_one_bad_record_does_not_hide_the_others(monkeypatch):
    now = bid("N1")
    bid("N2", now=now)
    real = pg._raise
    monkeypatch.setattr(pg, "_raise", lambda conn, e, n: 1 / 0 if e["notice_id"] == "N1" else real(conn, e, n))
    st = pg.run(now=now)
    assert st["errors"] == 1 and st["raised"] == 1 and questions()[0].notice_id == "N2"


def test_switch_off_and_dry_run(monkeypatch):
    bid()
    before = everything()
    assert pg.run(dry_run=True)["would_alert"] == ["N1:24h"]
    monkeypatch.setattr(settings, "portal_guard_enabled", False)
    assert pg.run() == {"disabled": True} and everything() == before


def test_attachment_text_is_read():
    bid(description="See attached.")
    with engine.begin() as c:
        c.execute(insert(notice_documents).values(notice_id="N1", resource_id="r1", status="ok", text=PIEE))
    assert pg.run()["raised"] == 1


def test_worker_runs_it_and_tells_bots_at_once(monkeypatch):
    bid()
    sent = []
    monkeypatch.setattr(subscriptions, "deliver_pending", lambda *a, **k: sent.append(1))
    scheduler.portal_guard_tick()
    scheduler.portal_guard_tick()
    assert len(questions()) == 1 and sent == [1]
    monkeypatch.setattr(pg, "run", lambda *a, **k: 1 / 0)
    scheduler.portal_guard_tick()                # printed, never raised
    assert "portal_guard.run(profiles, dry_run=dry_run)" in open(cycle.__file__).read()


def test_merging_a_duplicate_keeps_one_alert_and_the_newest_confirmation():
    now = bid("N1")
    bid("N2", now=now)
    pg.run(now=now)
    confirm_at(now - timedelta(hours=60), by="julio", nid="N1")
    confirm_at(now - timedelta(hours=50), by="partner-finder", nid="N2")
    with engine.begin() as c:
        merge._repoint(c, "N2", "N1")
        c.execute(opportunities.delete().where(opportunities.c.notice_id == "N2"))
    with engine.connect() as c:
        r = c.execute(select(contract_work_records)).one()
    assert r.notice_id == "N1" and r.portal_login_confirmed_by == "partner-finder"
    pg.run(now=now)
    assert len(alerts()) == 1 and len(questions()) == 1


# ---- reading ----

def test_preview_endpoint(client):  # noqa: F811
    bid("N1", hours=20)
    bid("N2", hours=100, description="Submit quotes via GSA eBuy.")
    bid("N3", hours=20, description="Email quotes to co@army.mil.")
    bid("N4", hours=-5)
    assert client.get("/api/portal-guard").status_code == 401
    before = everything(skip=("audit_log",))
    body = client.get("/api/portal-guard", headers={"Authorization": f"Bearer {BOT_TOKEN}"}).json()
    assert everything(skip=("audit_log",)) == before      # only the usual cross-contract read log
    with engine.connect() as c:
        assert c.execute(select(audit_log.c.error).where(
            audit_log.c.event == "READ /api/portal-guard")).scalars().all() == [None]
    assert [i["notice_id"] for i in body["items"]] == ["N1", "N2"] and body["count"] == 2
    one, two = body["items"]
    assert one["would_alert_now"] is True and one["threshold"] == "24h" and one["alert_open"] is False
    assert one["due_et_display"].endswith(" ET") and 19 < one["hours_left"] <= 20 and one["status"] == "unconfirmed"
    assert two["portal_name"] == "GSA eBuy" and two["would_alert_now"] is False and two["threshold"] is None
    pg.run()
    assert client.get("/api/portal-guard", headers=OWNER).json()["items"][0]["alert_open"] is True


def test_readiness_board_carries_the_block(client):  # noqa: F811
    bid("N1")
    bid("N2", label="research")
    with engine.begin() as c:
        c.execute(insert(portals).values(name="PIEE", category="federal", status="approved",
                                         portal_url="https://piee.eb.mil/login", created_at="x", updated_at="x"))
    items = {i["notice_id"]: i for i in client.get("/api/opportunities/readiness", headers=BOT).json()["items"]}
    assert items["N1"]["portal_guard"]["portal_url"] == "https://piee.eb.mil/login"
    assert items["N1"]["portal_guard"]["status"] == "unconfirmed" and items["N2"]["portal_guard"] is None


def test_the_login_question_gate_does_not_stop_the_guard():
    from scanner.needs_login_gate import is_login_question
    bid()
    assert pg.run()["raised"] == 1
    assert is_login_question(questions()[0].summary)       # a bot posting this would be refused
    with engine.connect() as c:
        assert c.execute(select(func.count()).select_from(status_proposals)).scalar() == 0
