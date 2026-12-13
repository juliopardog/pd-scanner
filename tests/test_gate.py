"""Solicitation-document gate (Gap 4) and site-visit alerts.

The two recorded fixtures in tests/fixtures/gate/ are real SAM descriptions
(contacts scrubbed). Nothing here reaches the network: Jev is mocked and the
alert channels are captured.
"""
import copy
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, inspect, select, update

from conftest import BOT_TOKEN
from scanner import api as api_mod
from scanner import business_days, gate, jev, notify, profile_check
from scanner.config import load_profiles, settings
from scanner.db import (
    document_gates, engine, feedback, init_db, metadata, notice_documents, opportunities, scores,
    site_visit_alerts as sv_table,
)

FIX = Path(__file__).parent / "fixtures" / "gate"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
PID = "pardo-digital"
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)       # Wed Dec 2 2026, 10:00 ET


def fx(name):
    return json.loads((FIX / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def cfg():
    return copy.deepcopy(load_profiles()[PID]["document_gate"])


def opp_of(name, **kw):
    r = fx(name)
    return {"title": r["title"], "description": r["description"], "naics": r["naics"], "psc": r["psc"],
            "type": r["type"], "response_deadline": None, **kw}


def ev(cfg, desc="", docs="", pursuit="bid", lane="A", now=NOW, **opp):
    o = {"title": opp.pop("title", "Repair floors, Bldg 12"), "description": desc, "naics": opp.pop("naics", "238330"),
         "psc": opp.pop("psc", "Z2AA"), "type": "Solicitation", "response_deadline": opp.pop("deadline", None)}
    return gate.evaluate(o, docs, cfg, pursuit, lane, now)


# ------------------------------------------------------- recorded fixtures ---

def test_fixture_conflicting_site_visit_wording_is_conflict(cfg):
    g = gate.evaluate(opp_of("W912QR26QA012"), "", cfg, "bid", "A", NOW)
    assert g["site_visit"]["status"] == "CONFLICT"
    kinds = {h["kind"] for h in g["site_visit"]["hits"]}
    assert {"mandatory", "optional"} <= kinds
    assert "SITE_VISIT_CONFLICT" in g["reasons"]
    assert g["result"] == "REVIEW" and g["confidence"] == "MEDIUM"
    assert g["magnitude"] is None                       # "$45 Million" is not a stated magnitude


def test_fixture_mandatory_past_site_visit_is_missed_and_magnitude_is_size(cfg):
    g = gate.evaluate(opp_of("FA480326B0020"), "", cfg, "bid", "A", NOW)
    sv = g["site_visit"]
    assert sv["status"] == "SITE_VISIT_MISSED"
    assert sv["date"] == "2026-08-21" and sv["time"] == "9:00 AM"
    assert sv["dates"] == ["2026-08-21"]                # the bids-due date is not a visit date
    assert g["result"] == "FAIL" and "SITE_VISIT_MISSED" in g["reasons"]
    assert g["magnitude"]["low"] == 500_000 and g["magnitude"]["high"] == 1_000_000
    assert "SIZE" in g["reasons"] and "TOO_LARGE" not in g["reasons"]


def test_same_fixture_before_the_visit_is_mandatory_with_date(cfg):
    g = gate.evaluate(opp_of("FA480326B0020"), "", cfg, "bid", "A", datetime(2026, 8, 10, 15, tzinfo=timezone.utc))
    assert g["site_visit"]["status"] == "mandatory"
    assert "SITE_VISIT_MANDATORY" in g["reasons"] and "SITE_VISIT_MISSED" not in g["reasons"]


# ------------------------------------------------------------ site visits ---

def test_no_text_means_unknown_and_low_confidence(cfg):
    g = ev(cfg, desc="")
    assert g["site_visit"]["status"] == "unknown"
    assert g["confidence"] == "LOW" and not g["text_read"]


def test_no_site_visit_mentioned(cfg):
    assert ev(cfg, "Replace carpet in two offices.")["site_visit"]["status"] == "none"


def test_optional_wording_beats_mandatory_wording_in_one_sentence(cfg):
    g = ev(cfg, "A site visit is not mandatory but attendance is strongly encouraged on December 10, 2026.")
    assert g["site_visit"]["status"] == "optional"
    assert g["site_visit"]["date"] == "2026-12-10"
    assert g["result"] == "PASS"


def test_neutral_sentence_borrows_the_next_sentences_class(cfg):
    g = ev(cfg, "A site visit will be held on 12/08/2026 at 10:00 AM. Attendance is mandatory.")
    sv = g["site_visit"]
    assert sv["status"] == "mandatory" and sv["date"] == "2026-12-08" and sv["time"] == "10:00 AM"
    assert sv["hits"][0]["borrowed"]


def test_will_not_be_accepted_is_not_optional_wording(cfg):
    g = ev(cfg, "Offers from firms that did not attend the site visit will not be accepted. "
                "The site visit is on January 5, 2027.")
    assert g["site_visit"]["status"] == "mandatory"


def test_several_dates_for_a_mandatory_visit(cfg):
    g = ev(cfg, "A mandatory site visit is scheduled for December 8, 2026. "
                "A second mandatory site visit is scheduled for December 15, 2026.")
    assert g["site_visit"]["status"] == "multiple"
    assert "SITE_VISIT_MULTIPLE_DATES" in g["reasons"] and g["result"] == "REVIEW"


def test_bids_due_date_after_the_visit_is_not_taken_as_visit_date(cfg):
    g = ev(cfg, "Site visit attendance is mandatory. Bids are due no later than December 20, 2026.")
    assert g["site_visit"]["status"] == "mandatory" and g["site_visit"]["date"] is None


# ------------------------------------------------------- the other checks ---

def test_questions_deadline(cfg):
    g = ev(cfg, "All questions must be submitted in writing no later than December 9, 2026 2:00 PM EST.")
    assert g["questions"]["date"] == "2026-12-09" and g["questions"]["time"] == "2:00 PM"
    assert "QUESTIONS_DEADLINE" in g["reasons"]


@pytest.mark.parametrize("text,pursuit,flag,result", [
    ("The magnitude of construction is between $1,000,000 and $5,000,000.", "bid", "TOO_LARGE", "FAIL"),
    ("The magnitude of construction is between $1,000,000 and $5,000,000.", "capture", "SIZE", "REVIEW"),
    ("The estimated value is between $250,000 and $500,000.", "bid", "SIZE", "REVIEW"),
    ("Estimated magnitude: less than $25,000.", "bid", None, "PASS"),
    ("The estimated value of this order is $3,500.", "bid", "SMALL", "PASS"),
])
def test_magnitude_flags(cfg, text, pursuit, flag, result):
    g = ev(cfg, text, pursuit=pursuit)
    assert (g["magnitude"] or {}).get("flag") == flag
    assert g["result"] == result


def test_magnitude_ignores_amounts_under_1000(cfg):
    g = ev(cfg, "Estimated value: a $25 processing fee applies; the range is $20,000 - $40,000.")
    assert g["magnitude"]["low"] == 20_000 and g["magnitude"]["high"] == 40_000


def test_davis_bacon_not_applicable_wins_over_the_clause_reference(cfg):
    desc = ("FAR 52.222-6 Construction Wage Rate Requirements is listed in the clauses. "
            "The Davis-Bacon Act does not apply to this requirement.")
    g = ev(cfg, desc)
    assert g["davis_bacon"] == "NOT_APPLICABLE"
    assert "DAVIS_BACON_NOT_APPLICABLE" in g["reasons"] and "DAVIS_BACON" not in g["reasons"]


def test_davis_bacon_referenced_only(cfg):
    assert ev(cfg, "Clause 52.222-6 is incorporated by reference.")["davis_bacon"] == "REFERENCED"


def test_davis_bacon_yes_and_no_is_ambiguous(cfg):
    g = ev(cfg, "Davis-Bacon wage rates apply to this contract. The Davis-Bacon Act is not applicable.")
    assert g["davis_bacon"] == "AMBIGUOUS" and g["result"] == "REVIEW"


def test_service_contract_act(cfg):
    g = ev(cfg, "The Service Contract Act applies; wage determination 2015-4417 is attached.")
    assert g["sca"] in ("APPLIES", "REFERENCED") and "SCA" in g["reasons"]


def test_other_flags(cfg):
    desc = ("A bid bond of 20% is required, along with performance and payment bonds. "
            "Offerors shall provide past performance on three similar projects. "
            "FAR 52.219-14 Limitations on Subcontracting applies. "
            "The guaranteed minimum for this IDIQ is $5,000.")
    g = ev(cfg, desc)
    assert {"BONDING", "PAST_PERFORMANCE", "LIMITATIONS_ON_SUBCONTRACTING", "IDIQ_MINIMUM"} <= set(g["flags"])
    assert g["result"] == "REVIEW"


@pytest.mark.parametrize("clause", [
    "852.219-75", "852.219-76",            # bare clause numbers, nothing else
    "852.219–75", "852.219—76",  # en / em dash as pasted from PDFs
    "852.219 - 75", "VAAR852.219-76",
])
def test_bare_vaar_subcontracting_clause_flags_signed_cert(cfg, clause):
    g = ev(cfg, f"Clauses incorporated: 52.212-4, {clause}, 52.204-7.")
    assert "VA_SUBCONTRACTING_CERT" in g["flags"]
    assert "VA_SUBCONTRACTING_CERT" in g["reasons"]
    assert any("signed certification due with offer" in n for n in g["notes"])
    assert g["result"] == "REVIEW"


@pytest.mark.parametrize("text", ["852.219-10", "852.219-750", "52.219-75", "852.219-7"])
def test_vaar_cert_flag_ignores_other_clauses(cfg, text):
    assert "VA_SUBCONTRACTING_CERT" not in ev(cfg, f"Clauses: {text}.")["flags"]


# ------------------------------------------------------------ multi-trade ---

WHOLE_BUILDING = ("Construct a new 24,000 SF administration building including concrete foundations, "
                  "structural steel framing, roofing, HVAC, electrical and lighting, plumbing, "
                  "fire sprinkler system, sitework and paving.")


def test_multi_trade_on_a_solicitation_fails(cfg):
    g = ev(cfg, WHOLE_BUILDING, title="New Admin Building", naics="236220")
    assert g["trades"]["hit"] and g["trades"]["count"] >= 6
    assert "TOO_MANY_TRADES" in g["reasons"] and g["result"] == "FAIL"


def test_multi_trade_on_a_sources_sought_is_a_teaming_lead_never_fail(cfg):
    g = ev(cfg, WHOLE_BUILDING, title="New Admin Building", naics="236220", pursuit="capture")
    assert "TEAMING_LEAD" in g["reasons"] and "TOO_MANY_TRADES" not in g["reasons"]
    assert g["result"] == "REVIEW"
    assert any("teaming" in n for n in g["notes"])


def test_three_trades_is_a_multi_trade_review(cfg):
    g = ev(cfg, "Replace flooring, upgrade HVAC, replace lighting fixtures and plumbing fixtures in restrooms.")
    assert g["trades"]["count"] >= 3 and not g["trades"]["hit"]
    assert "MULTI_TRADE" in g["reasons"]


def test_multi_trade_only_for_construction_or_facility_notices(cfg):
    g = ev(cfg, WHOLE_BUILDING, naics="541512", psc="D399", lane="B")
    assert g["trades"] is None and "TOO_MANY_TRADES" not in g["reasons"]


def test_attachment_trades_need_several_mentions(cfg):
    g = ev(cfg, "Floor replacement.", docs="HVAC. HVAC. HVAC. plumbing.")
    assert "hvac_mechanical" in g["trades"]["counted"] and "plumbing" not in g["trades"]["counted"]


# --------------------------------------------------------------- deadline ---

def test_short_deadline_fails_a_bid_but_not_a_capture(cfg):
    g = ev(cfg, "Replace carpet.", deadline=NOW + timedelta(days=1))
    assert "DEADLINE" in g["reasons"] and g["result"] == "FAIL" and g["confidence"] == "HIGH"
    g = ev(cfg, "Replace carpet.", deadline=NOW + timedelta(days=1), pursuit="capture")
    assert "DEADLINE" not in g["reasons"] and "DEADLINE_TIGHT" in g["reasons"] and g["result"] == "REVIEW"
    g = ev(cfg, "Replace carpet.", deadline=NOW + timedelta(days=5))
    assert g["reasons"] == ["DEADLINE_TIGHT"] and g["result"] == "REVIEW"


def test_capture_is_never_fail(cfg):
    g = gate.evaluate(opp_of("FA480326B0020"), "", cfg, "capture", "A", NOW)
    assert g["result"] == "REVIEW"


# ------------------------------------------------------------------- Jev ---

def test_jev_second_opinion_is_recorded_not_overriding(cfg, monkeypatch):
    g = gate.evaluate(opp_of("W912QR26QA012"), "", cfg, "bid", "A", NOW)
    asked = []
    monkeypatch.setattr(settings, "jev_api_key", "test-jev-key")
    monkeypatch.setattr(jev, "ask", lambda state, qs, client: asked.append(sorted(qs)) or
                        {"site_visit_mandatory": {"noul": 0.82}})
    jv = gate.second_opinion(opp_of("W912QR26QA012"), g)
    assert asked == [["site_visit_mandatory"]]
    assert jv["answers"]["site_visit_mandatory"] == 0.82
    assert "MANDATORY" in jv["notes"][0]


def test_jev_not_asked_when_the_regex_is_clear(cfg, monkeypatch):
    monkeypatch.setattr(jev, "ask", lambda *a: pytest.fail("Jev should not be asked"))
    assert gate.second_opinion({}, ev(cfg, "No site visit will be held.")) is None


def test_jev_without_key_is_skipped(cfg, monkeypatch):
    monkeypatch.setattr(settings, "jev_api_key", "")
    g = gate.evaluate(opp_of("W912QR26QA012"), "", cfg, "bid", "A", NOW)
    assert gate.second_opinion({}, g) == {"skipped": "JEV_API_KEY not set"}


# ---------------------------------------------------------- business days ---

def test_business_day_window_skips_thanksgiving_and_the_day_after():
    hol = business_days.holidays()
    assert date(2026, 11, 26) in hol and date(2026, 11, 27) in hol
    assert business_days.window_end(date(2026, 11, 24), 3, hol) == date(2026, 12, 1)
    assert business_days.window_end(date(2026, 11, 25), 3, hol) == date(2026, 12, 2)
    assert business_days.in_window(date(2026, 11, 30), date(2026, 11, 25), 3, hol)
    assert not business_days.in_window(date(2026, 12, 3), date(2026, 11, 25), 3, hol)
    assert business_days.business_days_until(date(2026, 11, 30), date(2026, 11, 25), hol) == 1


# ------------------------------------------------------- DB, run, alerts ---

@pytest.fixture
def db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


def add_notice(nid="n1", desc="", deadline=NOW + timedelta(days=20), bucket="interested", pursuit="bid",
               lane="A", label=None, rejected_by=None, title="Floor replacement Bldg 4"):
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id=nid, sam_notice_id=nid, solicitation_number=f"SOL-{nid}", title=title,
            department="DEPT OF THE ARMY", type="Solicitation", base_type="Solicitation", set_aside_code="SDVOSBC",
            naics="238330", psc="Z2AA", pop_state="GA", link=f"https://sam.gov/opp/{nid}/view",
            description=desc, response_deadline=deadline, version=1, alert_version=1, content_hash="h",
            first_seen_at=NOW))
        conn.execute(insert(scores).values(
            notice_id=nid, profile_id=PID, score=60, bucket=bucket, track="flooring", resolved_state="GA",
            location_basis="pop", reasons=["+30 NAICS 238330"], rejected_by=rejected_by, notice_version=1,
            profile_hash="x", scored_at=NOW, lane=lane, pursuit=pursuit, flags=[]))
        if label:
            conn.execute(insert(feedback).values(notice_id=nid, profile_id=PID, label=label, author="julio",
                                                 created_at=NOW))


def gate_row(nid):
    with engine.connect() as conn:
        return conn.execute(select(document_gates).where(document_gates.c.notice_id == nid)).first()


def test_schema_has_gate_tables():
    init_db()
    cols = {c["name"] for c in inspect(engine).get_columns("document_gates")}
    assert {"result", "reasons", "site_visit_status", "site_visit_date", "davis_bacon", "trades"} <= cols
    assert "alert_day" in {c["name"] for c in inspect(engine).get_columns("site_visit_alerts")}


def test_run_stores_fields_skips_unchanged_and_regates_on_new_text(db):
    profiles = load_profiles()
    add_notice("n1", desc="Replace carpet. A mandatory site visit will be held on December 7, 2026.")
    add_notice("n2", desc="Not useful", bucket="not_useful")
    add_notice("n3", desc="Old", deadline=NOW - timedelta(days=5))
    add_notice("n4", desc="Rejected", rejected_by="set_aside")
    add_notice("n5", desc="Labelled", bucket="not_useful", label="bid")
    s = gate.run(profiles, now=NOW)
    assert s["candidates"] == 2 and s["evaluated"] == 2          # n1 and n5
    r = gate_row("n1")
    assert r.result == "PASS" and r.site_visit_status == "mandatory"
    assert gate.as_utc(r.site_visit_date).date() == date(2026, 12, 7)
    assert gate.run(profiles, now=NOW)["unchanged"] == 2
    # the amendment watcher re-extracts a new attachment: the input changes, the gate re-runs
    with engine.begin() as conn:
        conn.execute(insert(notice_documents).values(
            notice_id="n1", name="Amendment 0001.pdf", status="ok",
            resource_id="r1", text="The Davis-Bacon Act applies. Davis-Bacon does not apply.", fetched_at=NOW))
    s = gate.run(profiles, notice_ids=["n1"], now=NOW)
    assert s["evaluated"] == 1
    r = gate_row("n1")
    assert r.davis_bacon == "AMBIGUOUS" and r.result == "REVIEW" and r.doc_chars > 0


def test_payload_detail_and_gate_endpoint_include_the_gate(db):
    add_notice("n1", desc="Mandatory site visit on December 7, 2026. Estimated value $200,000 to $400,000.")
    gate.run(load_profiles(), now=NOW)
    with engine.connect() as conn:
        row = dict(conn.execute(select(scores, opportunities)
                                .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)).first()._mapping)
    body = notify.payload(row, PID)
    assert body["gate"]["result"] == "REVIEW" and "SIZE" in body["gate"]["reasons"]
    assert body["gate"]["site_visit"]["date"] == "2026-12-07"
    client = TestClient(api_mod.app, base_url="https://testserver")
    d = client.get("/opportunities/n1", headers=BOT).json()
    assert d["gate"]["result"] == "REVIEW" and d["gate"]["site_visit_status"] == "mandatory"
    g = client.get("/opportunities/n1/gate", headers=BOT).json()
    assert g["item"]["magnitude"]["high"] == 400_000


@pytest.fixture
def channels(monkeypatch):
    sent = {"webhook": [], "email": []}
    monkeypatch.setattr(settings, "webhook_url", "https://bots.example.test/hook")
    # these tests cover what the webhook carries: send every event type
    monkeypatch.setattr(notify, "webhook_wants", lambda cfg, ev: bool(
        settings.webhook_url and ((cfg or {}).get("webhook") or {}).get("enabled")))
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(notify, "send_webhook", lambda body: sent["webhook"].append(body) or (True, "HTTP 204"))
    monkeypatch.setattr(notify, "send_email", lambda to, subject, rows, intro="": sent["email"].append(
        (to, subject, rows, intro)) or (True, "sent"))
    return sent


def test_site_visit_alerts_daily_in_window_silent_outside(db, channels):
    profiles = load_profiles()
    now = datetime(2026, 11, 25, 14, tzinfo=timezone.utc)
    add_notice("m1", desc="A mandatory site visit is scheduled for November 30, 2026 at 10:00 AM.")
    add_notice("o1", desc="An optional site visit will be held on December 1, 2026.")
    add_notice("far", desc="A mandatory site visit is scheduled for December 3, 2026.")
    gate.run(profiles, now=now)
    s = gate.site_visit_alerts(profiles, today=date(2026, 11, 25))
    assert s["mandatory"] == 1 and s["optional"] == 1 and s["sent"] == 2
    assert len(channels["email"]) == 1
    to, subject, _, intro = channels["email"][0]
    assert "1 mandatory site visit" in subject
    assert intro.index("MANDATORY") < intro.index("Optional site visits (lower priority)")
    assert "far" not in intro and "Nov 30" in intro
    hooks = {h["notice_id"]: h for h in channels["webhook"]}
    assert set(hooks) == {"m1", "o1"}
    assert hooks["m1"]["event"] == "opportunity.site_visit" and hooks["m1"]["priority"] == "high"
    assert hooks["m1"]["site_visit"]["business_days_until"] == 1    # Thanksgiving + day after skipped
    assert hooks["o1"]["priority"] == "low"
    # same day again: nothing new
    assert gate.site_visit_alerts(profiles, today=date(2026, 11, 25))["already"] == 2
    assert len(channels["email"]) == 1
    # next business day, still inside the window: flagged again ("far" now enters the window too)
    s = gate.site_visit_alerts(profiles, today=date(2026, 11, 30))
    assert s["mandatory"] == 2 and len(channels["email"]) == 2
    # after the visit: silent
    channels["webhook"].clear()
    s = gate.site_visit_alerts(profiles, today=date(2026, 12, 4))
    assert s["in_window"] == 0 and channels["webhook"] == [] and len(channels["email"]) == 2


def test_optional_only_goes_to_the_bots_at_low_priority_no_email(db, channels):
    profiles = load_profiles()
    add_notice("o1", desc="Site visit attendance is optional; it will be held December 3, 2026.")
    gate.run(profiles, now=NOW)
    s = gate.site_visit_alerts(profiles, today=date(2026, 12, 2))
    assert s["optional"] == 1 and channels["email"] == []
    assert channels["webhook"][0]["priority"] == "low"


def test_failed_site_visit_alert_is_retried_the_same_day(db, channels, monkeypatch):
    profiles = load_profiles()
    add_notice("m1", desc="A mandatory site visit is scheduled for December 3, 2026.")
    gate.run(profiles, now=NOW)
    monkeypatch.setattr(notify, "send_webhook", lambda body: (False, "HTTP 500"))
    assert gate.site_visit_alerts(profiles, today=date(2026, 12, 2))["failed"] == 1
    monkeypatch.setattr(notify, "send_webhook", lambda body: channels["webhook"].append(body) or (True, "HTTP 204"))
    s = gate.site_visit_alerts(profiles, today=date(2026, 12, 2))
    assert s["sent"] == 1 and len(channels["webhook"]) == 1
    with engine.connect() as conn:
        assert conn.execute(select(sv_table)).all()[0].webhook_status == "sent"


def test_no_interest_label_stops_site_visit_alerts(db, channels):
    profiles = load_profiles()
    add_notice("m1", desc="A mandatory site visit is scheduled for December 3, 2026.")
    gate.run(profiles, now=NOW)
    with engine.begin() as conn:
        conn.execute(insert(feedback).values(notice_id="m1", profile_id=PID, label="not_interested",
                                             author="julio", created_at=NOW))
    assert gate.site_visit_alerts(profiles, today=date(2026, 12, 2))["in_window"] == 0


def test_system_lists_upcoming_site_visits(db, monkeypatch):
    add_notice("m1", desc="A mandatory site visit is scheduled for December 3, 2026.")
    gate.run(load_profiles(), now=NOW)
    real = gate.upcoming_site_visits
    monkeypatch.setattr(gate, "upcoming_site_visits", lambda profiles, today=None: real(profiles, date(2026, 12, 2)))
    items = api_mod._site_visits()
    assert items[0]["notice_id"] == "m1" and items[0]["tier"] == "mandatory" and items[0]["title"]


# ---------------------------------------------------------- check-profile ---

def _profile():
    import yaml
    return yaml.safe_load((Path(__file__).parents[1] / "config" / "profiles" / "pardo-digital.yaml")
                          .read_text(encoding="utf-8"))


def test_check_profile_accepts_the_shipped_gate():
    errors, _ = profile_check.check(_profile())
    assert not [e for e in errors if "document_gate" in e or "site_visit" in e or "holidays" in e]


@pytest.mark.parametrize("mutate,needle", [
    (lambda g: g["site_visit"].__setitem__("keyword", "(unclosed"), "bad regex"),
    (lambda g: g["magnitude"].__setitem__("too_large", "big"), "too_large"),
    (lambda g: g["fail"].append("NOT_A_CODE"), "unknown code"),
    (lambda g: g["magnitude"].__setitem__("size", 5), "small < size < too_large"),
    (lambda g: g["multi_trade"]["trades"].__setitem__("odd", "[x"), "bad regex"),
    (lambda g: g.__setitem__("typo_key", 1), "unknown key"),
])
def test_check_profile_rejects_bad_gate_config(mutate, needle):
    g = copy.deepcopy(_profile()["document_gate"])
    mutate(g)
    assert any(needle in e for e in profile_check._check_document_gate(g))


def test_check_profile_site_visit_alerts():
    e, _ = profile_check._check_site_visit_alerts({"enabled": True, "business_days": 3, "optional": True})
    assert e == []
    e, _ = profile_check._check_site_visit_alerts({"business_days": -1, "bogus": 1})
    assert any("business_days" in x for x in e) and any("unknown key" in x for x in e)


# ------------------------------------------ "mandatory" must be about the visit ---

CORTEZ = ("2. Key Procurement Schedule & Contacts\n\nOrganized Site Visit\n\nDecember 08, 2026 @ 9:00 AM EST\n\n"
          "Location: USCG Station Cortez, Bradenton, FL.\n\n(Prior coordination required for gate access and escort).\n\n"
          "Questions Deadline\n\nDecember 15, 2026 @ 1:00 PM EST\n\nSubmit via email to the Contracting Officer and "
          "EPO using the mandatory email subject format below.")


@pytest.mark.parametrize("sep", ["\n\n", "\n", " "])
def test_mandatory_email_subject_does_not_make_the_visit_mandatory(cfg, sep):
    sv = ev(cfg, CORTEZ.replace("\n\n", sep))["site_visit"]        # 30326PR270000001 (Cortez)
    assert sv["status"] == "mentioned", sv
    assert "2026-12-08" in sv["dates"]


@pytest.mark.parametrize("text", [
    "A site visit will be held on December 8, 2026. Past performance references are mandatory.",
    "A site visit will be held on December 8, 2026. A completed price schedule is required.",
])
def test_other_requirements_are_not_borrowed(cfg, text):
    assert ev(cfg, text)["site_visit"]["status"] == "mentioned"


@pytest.mark.parametrize("text", [
    "A site visit will be held on December 8, 2026. This is mandatory for all offerors.",
    "A site visit will be held on December 8, 2026. All offerors are required to attend.",
    "It is mandatory that all offerors take part in the site visit on December 8, 2026.",
    "Pre-bid conference: December 8, 2026 at 10:00 AM, Building 5, is required.",
])
def test_real_mandatory_wording_still_counts(cfg, text):
    assert ev(cfg, text)["site_visit"]["status"] == "mandatory"


@pytest.mark.parametrize("label,n", [("bid", 1), ("interested", 1), (None, 0), ("no_bid", 0)])
def test_unclear_visit_is_listed_only_for_notices_you_labelled(db, label, n):
    add_notice("u1", desc="Replace carpet.")
    with engine.begin() as conn:
        conn.execute(insert(document_gates).values(
            notice_id="u1", profile_id=PID, result="PASS", reasons=[], notes=[], confidence="MEDIUM", text_read=True,
            site_visit={"status": "mentioned", "date": "2026-12-10", "dates": ["2026-12-10"], "time": "10:00 AM"},
            site_visit_status="mentioned"))
        if label:
            conn.execute(insert(feedback).values(notice_id="u1", profile_id=PID, label=label, author="julio"))
    got = gate.upcoming_site_visits(load_profiles(), date(2026, 12, 8))
    assert len(got) == n and all(a["tier"] == "optional" for a in got)


def test_failed_site_visit_webhook_does_not_re_send_the_email(db, channels, monkeypatch):
    profiles = load_profiles()
    add_notice("m1", desc="A mandatory site visit is scheduled for December 3, 2026.")
    gate.run(profiles, now=NOW)
    monkeypatch.setattr(notify, "send_webhook", lambda body: (False, "HTTP 401"))
    for _ in range(4):                                       # every scan that day
        gate.site_visit_alerts(profiles, today=date(2026, 12, 2))
    assert len(channels["email"]) == 1                       # emailed once, not once per scan
    with engine.connect() as conn:
        r = conn.execute(select(sv_table)).one()
    assert (r.email_status, r.webhook_status) == ("sent", "failed") and r.webhook_attempts == 4
    monkeypatch.setattr(notify, "send_webhook", lambda body: channels["webhook"].append(body) or (True, "HTTP 204"))
    s = gate.site_visit_alerts(profiles, today=date(2026, 12, 2))
    assert len(channels["webhook"]) == 1 and len(channels["email"]) == 1 and s["sent"] == 1


def test_failed_site_visit_email_retries_only_the_email(db, channels, monkeypatch):
    profiles = load_profiles()
    add_notice("m1", desc="A mandatory site visit is scheduled for December 3, 2026.")
    gate.run(profiles, now=NOW)
    monkeypatch.setattr(notify, "send_email", lambda *a, **k: (False, "SMTP down"))
    assert gate.site_visit_alerts(profiles, today=date(2026, 12, 2))["failed"] == 1
    monkeypatch.setattr(notify, "send_email", lambda to, subject, rows, intro="": channels["email"].append(
        (to, subject, rows, intro)) or (True, "sent"))
    gate.site_visit_alerts(profiles, today=date(2026, 12, 2))
    gate.site_visit_alerts(profiles, today=date(2026, 12, 2))
    assert len(channels["email"]) == 1 and len(channels["webhook"]) == 1


def test_site_visit_failed_channel_gives_up_after_the_cap(db, channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_max_attempts", 2)
    profiles = load_profiles()
    add_notice("m1", desc="A mandatory site visit is scheduled for December 3, 2026.")
    gate.run(profiles, now=NOW)
    calls = []
    monkeypatch.setattr(notify, "send_webhook", lambda body: calls.append(1) or (False, "HTTP 500"))
    for _ in range(5):
        gate.site_visit_alerts(profiles, today=date(2026, 12, 2))
    assert len(calls) == 2 and len(channels["email"]) == 1


def test_site_visit_emails_digest_mode_webhook_still_fires(db, channels, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "site_visit:digest")
    profiles = load_profiles()
    add_notice("m1", desc="A mandatory site visit is scheduled for December 3, 2026.")
    gate.run(profiles, now=NOW)
    gate.site_visit_alerts(profiles, today=date(2026, 12, 2))
    assert channels["email"] == [] and len(channels["webhook"]) == 1
    text, _ = gate.digest_pending(profiles, PID, today=date(2026, 12, 2))
    assert "MANDATORY site visit" in text
