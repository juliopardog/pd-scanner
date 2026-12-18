"""Outreach & Quotes: contacts per bid, the email trail, the kill gate, the
"Waiting on / kill gate" summary, the brief, events, and that none of it ever
touches a lead or its status."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select, text

from conftest import BOT_TOKEN, OWNER_TOKEN, TEST_PASSWORD
from scanner import api as api_mod
from scanner import bidrecord, credentials, ingest, outreach, scoring, subscriptions
from scanner.config import load_profiles
from scanner.db import (
    bot_deliveries, bot_events, engine, ensure_schema, feedback, init_db, metadata, opportunities,
    outreach_contacts, outreach_gates, outreach_messages, rejections, scores, status_proposals,
)

ORIGIN = "https://testserver"
BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}          # "grok-test", role bot
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}      # "julio", role owner
NOW = datetime.now(timezone.utc)
ET = "America/New_York"
T0 = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)     # Fri Dec 11 10:00 AM ET


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    api_mod.limiter.reset("testclient")
    yield


@pytest.fixture
def client():
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        yield c


def notice(nid, **kw):
    row = {
        "notice_id": nid, "solicitation_number": f"SOL-{nid}", "title": "Replace Flooring in Building 10",
        "department": "VA", "subtier": None, "office": "Atlanta VAMC",
        "posted_at": NOW - timedelta(days=1), "type": "Solicitation", "base_type": "Solicitation",
        "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB", "response_deadline": NOW + timedelta(days=20),
        "naics": "238330", "psc": "Z2DA", "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None,
        "office_state": "GA", "active": "Yes", "contact_name": None, "contact_email": None,
        "contact_phone": None, "link": f"https://sam.gov/opp/{nid}/view",
        "description": "Remove VCT and install luxury vinyl tile.", "source": "bulk_csv",
    }
    row.update(kw)
    return row


def seed(*rows):
    ingest.upsert([dict(r) for r in rows], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())


DELL = {"company": "Dell Federal", "contact_name": "Pat Lee", "email": "pat.lee@dell.example", "role": "Supplier",
        "ask": "3x Multi-user AutoCAD", "status": "Blocked", "flags": ["Not onboarded"]}
SCOTT = {"company": "Clearwater Floors", "contact_name": "Scott", "role": "installer",
         "ask": "Clearwater labor + tile rec", "status": "waiting", "waiting_on": "Scott's formal quote",
         "follow_up": "2026-12-15"}


def add(client, nid="n1", headers=BOT, **body):
    r = client.post(f"/opportunities/{nid}/outreach", headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------- CRUD ---

def test_create_list_patch_and_actor(client):
    seed(notice("n1"))
    c = add(client, **SCOTT)
    assert (c["role"], c["status"], c["created_by"], c["updated_by"]) == ("Installer", "Waiting", "grok-test", "grok-test")
    assert c["follow_up"] == "2026-12-15" and c["follow_up_all_day"] and c["follow_up_display"] == "Tue Dec 15"
    assert c["messages"] == [] and c["flags"] == []
    d = add(client, headers=OWNER, **DELL, quote_price="$1,200.50", net_terms="Net 30")
    assert d["created_by"] == "julio" and d["quote_price"] == 1200.5 and d["quote_display"] == "$1,200.50"

    r = client.patch(f"/opportunities/n1/outreach/{c['id']}", headers=OWNER,
                     json={"status": "QUOTED", "quote_price": 12500, "net_terms": "Net 15",
                           "flags": "Competitor risk, competitor RISK", "waiting_on": None})
    assert r.status_code == 200, r.text
    p = r.json()
    assert (p["status"], p["quote_display"], p["net_terms"], p["flags"]) == ("Quoted", "$12,500", "Net 15", ["Competitor risk"])
    assert p["waiting_on"] is None and p["ask"] == SCOTT["ask"] and p["follow_up"] == "2026-12-15"   # untouched
    assert (p["created_by"], p["updated_by"]) == ("grok-test", "julio")

    r = client.patch(f"/opportunities/n1/outreach/{c['id']}", headers=BOT,
                     json={"quote_price": None, "flags": [], "follow_up_date": None})
    p = r.json()
    assert p["quote_price"] is None and p["flags"] == [] and p["follow_up"] is None and p["status"] == "Quoted"

    listed = client.get("/opportunities/n1/outreach", headers=BOT).json()
    assert [x["company"] for x in listed["contacts"]] == ["Clearwater Floors", "Dell Federal"]
    assert listed["gate"] is None and listed["summary"]["total"] == 2
    one = client.get(f"/opportunities/n1/outreach/{d['id']}", headers=BOT).json()
    assert one["company"] == "Dell Federal" and one["messages"] == []


def test_amendment_id_reaches_the_same_bid(client):
    seed(notice("n1"))
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO notice_aliases (sam_notice_id, notice_id) VALUES ('n1-amend', 'n1')"))
    c = add(client, nid="n1-amend", **DELL)
    assert c["notice_id"] == "n1"
    assert client.get("/opportunities/n1/outreach", headers=BOT).json()["contacts"][0]["id"] == c["id"]


@pytest.mark.parametrize("body,needle", [
    ({**DELL, "role": "Plumber"}, "role must be one of"),
    ({**DELL, "status": "Maybe"}, "status must be one of"),
    ({**DELL, "email": "not-an-email"}, "email"),
    ({**DELL, "quote_price": -1}, "0 or more"),
    ({**DELL, "quote_price": "lots"}, "must be a number"),
    ({**DELL, "quote_price": True}, "must be a number"),
    ({**DELL, "ask": "x" * 301}, "cap is 300"),
    ({**DELL, "flags": ["x" * 41]}, "cap is 40"),
    ({**DELL, "flags": [f"f{i}" for i in range(11)]}, "at most 10"),
    ({**DELL, "follow_up": "next tuesday"}, "follow_up"),
    ({**DELL, "follow_up": "2026-02-30"}, "not a real date"),
    ({k: v for k, v in DELL.items() if k != "company"}, "required: company"),
    ({**DELL, "company": "   "}, "company is required"),
])
def test_bad_contacts_are_422(client, body, needle):
    seed(notice("n1"))
    r = client.post("/opportunities/n1/outreach", headers=BOT, json=body)
    assert r.status_code == 422 and needle in str(r.json()["detail"]), r.text


def test_bad_patches_messages_and_gates_are_422(client):
    seed(notice("n1"))
    c = add(client, **DELL)
    base = f"/opportunities/n1/outreach/{c['id']}"
    for body in ({}, {"company": None}, {"status": None}, {"role": None}, {"statuz": "Sent"}, {"email": "a@b"}):
        assert client.patch(base, headers=BOT, json=body).status_code == 422, body
    for body in ({"direction": "sideways", "summary": "x"}, {"direction": "outbound"},
                 {"direction": "outbound", "summary": " "}, {"direction": "inbound", "summary": "x" * 501},
                 {"direction": "inbound", "summary": "ok", "sent_at": "2026-12-01"},
                 {"direction": "inbound", "summary": "ok", "outlook_thread_id": "x" * 513},
                 {"direction": "inbound", "summary": "ok", "extra": 1}):
        assert client.post(f"{base}/messages", headers=BOT, json=body).status_code == 422, body
    assert client.put("/opportunities/n1/outreach/gate", headers=BOT, json={"kill_gate_at": "soon"}).status_code == 422
    assert client.put("/opportunities/n1/outreach/gate", headers=BOT,
                      json={"kill_gate_at": None, "note": "x" * 301}).status_code == 422
    with engine.connect() as conn:            # nothing half-written
        assert conn.execute(select(func.count()).select_from(outreach_messages)).scalar() == 0
        assert conn.execute(select(func.count()).select_from(outreach_gates)).scalar() == 0
        assert conn.execute(select(outreach_contacts.c.status)).scalar() == "Blocked"


def test_enums_accept_any_case_and_store_canonical():
    assert [outreach.norm_status(s) for s in ("no bid", "NO_BID", "No-Bid", "nobid", "SELECTED")] == \
        ["No-bid", "No-bid", "No-bid", "No-bid", "Selected"]
    assert [outreach.norm_role(r) for r in ("teaming", "BUYER", " Installer ")] == ["Teaming", "Buyer", "Installer"]
    assert [outreach.norm_direction(d) for d in ("Inbound", "OUT", "outbound")] == ["inbound", "outbound", "outbound"]
    assert outreach.price_to_cents("12,500.005") == 1250001 and outreach.price_to_cents(0) == 0
    assert outreach.price_to_cents(19.99) == 1999 and outreach.price_to_cents("") is None


# ---------------------------------------------------------------- auth ---

def test_auth_bot_owner_and_dashboard_session(client):
    seed(notice("n1"))
    assert client.get("/opportunities/n1/outreach").status_code == 401
    assert client.post("/opportunities/n1/outreach", json=DELL).status_code == 401
    assert client.get("/opportunities/n1/outreach/summary").status_code == 401
    assert client.put("/opportunities/n1/outreach/gate", json={"kill_gate_at": None}).status_code == 401
    assert client.get("/opportunities/n1/outreach", headers={"Authorization": "Bearer wrong"}).status_code == 401
    pf = {"Authorization": f"Bearer {credentials.create('partner-finder')}"}
    c = add(client, headers=pf, **DELL)
    assert c["created_by"] == "partner-finder"
    assert client.patch(f"/opportunities/n1/outreach/{c['id']}", json={"status": "Sent"}).status_code == 401
    assert client.post(f"/opportunities/n1/outreach/{c['id']}/messages",
                       json={"direction": "outbound", "summary": "x"}).status_code == 401
    assert client.post("/auth/login", json={"password": TEST_PASSWORD}, headers={"Origin": ORIGIN}).status_code == 200
    assert client.patch(f"/opportunities/n1/outreach/{c['id']}", json={"status": "Sent"}).status_code == 403   # no Origin
    r = client.patch(f"/opportunities/n1/outreach/{c['id']}", json={"status": "Replied"}, headers={"Origin": ORIGIN})
    assert r.status_code == 200 and r.json()["updated_by"] == "julio"


def test_unknown_notice_contact_or_wrong_bid_is_404(client):
    seed(notice("n1"), notice("n2"))
    assert client.get("/opportunities/nope/outreach", headers=BOT).status_code == 404
    assert client.post("/opportunities/nope/outreach", headers=BOT, json=DELL).status_code == 404
    assert client.get("/opportunities/nope/outreach/summary", headers=BOT).status_code == 404
    assert client.put("/opportunities/nope/outreach/gate", headers=BOT, json={"kill_gate_at": None}).status_code == 404
    c = add(client, nid="n2", **DELL)
    for nid, cid in (("n1", c["id"]), ("n1", 999), ("n2", 999)):
        base = f"/opportunities/{nid}/outreach/{cid}"
        assert client.get(base, headers=BOT).status_code == 404
        assert client.patch(base, headers=BOT, json={"status": "Sent"}).status_code == 404
        assert client.get(f"{base}/messages", headers=BOT).status_code == 404
        assert client.post(f"{base}/messages", headers=BOT,
                           json={"direction": "outbound", "summary": "Asked for a quote."}).status_code == 404
    with engine.connect() as conn:
        assert conn.execute(select(outreach_contacts.c.status)).scalar() == "Blocked"
        assert conn.execute(select(func.count()).select_from(outreach_messages)).scalar() == 0


def test_no_delete_endpoint(client):
    seed(notice("n1"))
    c = add(client, **DELL)
    for h in (BOT, OWNER):
        assert client.delete(f"/opportunities/n1/outreach/{c['id']}", headers=h).status_code in (403, 405)
    assert len(client.get("/opportunities/n1/outreach", headers=BOT).json()["contacts"]) == 1


# ------------------------------------------------------------ timeline ---

def test_timeline_is_chronological_with_stable_ties(client):
    seed(notice("n1"))
    c = add(client, **DELL)
    base = f"/opportunities/n1/outreach/{c['id']}/messages"
    posts = [("2026-12-10T14:00:00Z", "inbound", "Dell: need onboarding first."),
             ("2026-12-09T14:00:00-05:00", "outbound", "Asked Dell for 3 seats."),
             ("2026-12-10T14:00:00+00:00", "outbound", "Sent the onboarding form."),
             (None, "inbound", "Dell sent a portal link.")]
    for at, d, s in posts:
        body = {"direction": d, "summary": s, "outlook_thread_id": "AAQkAGI2-thread=="}
        if at:
            body["sent_at"] = at
        r = client.post(base, headers=BOT, json=body)
        assert r.status_code == 201 and r.json()["created_by"] == "grok-test"
    items = client.get(base, headers=BOT).json()["items"]
    assert [m["summary"] for m in items] == ["Asked Dell for 3 seats.", "Dell: need onboarding first.",
                                              "Sent the onboarding form.", "Dell sent a portal link."]
    assert items[0]["sent_at"] == "2026-12-09T19:00:00+00:00" and items[0]["outlook_thread_id"] == "AAQkAGI2-thread=="
    full = client.get("/opportunities/n1/outreach", headers=BOT).json()["contacts"][0]
    assert [m["id"] for m in full["messages"]] == [m["id"] for m in items]
    assert full["message_count"] == 4 and full["last_message"]["summary"] == "Dell sent a portal link."


# ------------------------------------------------------------- summary ---

def C(cid, company, role, status, **kw):
    return {"id": cid, "company": company, "role": role, "status": status, "flags": kw.pop("flags", []),
            "contact_name": None, "quote_display": kw.pop("quote_display", None), **kw}


def test_summary_with_nothing_logged():
    s = outreach.summarize([], None, T0, ET)
    assert s["empty"] and s["line"] == "No outreach logged yet." and s["next_deadline"] is None
    assert s["quotes"] == {"in": 0, "asked": 0, "no_bid": 0, "text": None, "by_role": {}}


def test_summary_mixed_statuses_blocked_and_waiting():
    cs = [C(1, "Dell Federal", "Supplier", "Blocked", flags=["Not onboarded"]),
          C(2, "CDW-G", "Supplier", "Quoted", quote_display="$4,100"),
          C(3, "NOVEDGE", "Supplier", "Replied", flags=["Competitor risk"], waiting_on="Waiting on: NOVEDGE pricing"),
          C(4, "SHI", "Supplier", "No-bid"),
          C(5, "VA Contracting", "Buyer", "Sent", waiting_on="CO answer on brand-name"),
          C(6, "Moe's Flooring", "Installer", "Selected", quote_display="$12,500")]
    s = outreach.summarize(cs, None, T0, ET)
    assert s["counts"] == {"Sent": 1, "Waiting": 0, "Replied": 1, "Quoted": 1, "Blocked": 1, "No-bid": 1, "Selected": 1}
    # No-bid is out of the denominator and reported apart; the buyer never counts as a quote.
    assert (s["quotes"]["in"], s["quotes"]["asked"], s["quotes"]["no_bid"]) == (2, 4, 1)
    assert s["quotes"]["by_role"] == {"Installer": {"in": 1, "asked": 1}, "Supplier": {"in": 1, "asked": 3}}
    assert s["blocked"] == [{"contact_id": 1, "company": "Dell Federal", "contact_name": None,
                             "why": "Not onboarded", "flags": ["Not onboarded"]}]
    assert [w["company"] for w in s["waiting_on"]] == ["NOVEDGE", "VA Contracting"]
    assert s["line"] == ("2/4 quotes in (installer 1/1, supplier 1/3) · 1 no-bid · Selected: Moe's Flooring ($12,500)"
                         " · Blocked: Dell Federal (Not onboarded) · Waiting on NOVEDGE pricing (+1 more)")
    assert s["next_deadline"] is None and s["kill_gate"] is None


def test_summary_single_role_reads_naturally():
    cs = [C(i, f"Dell {i}", "Supplier", "Sent") for i in (1, 2, 3)]
    assert outreach.summarize(cs, None, T0, ET)["line"] == "0/3 supplier quotes in"


def test_summary_flags_overdue_follow_up_and_kill_gate():
    gate = {"kill_gate_at": "2026-12-15T20:00:00+00:00", "all_day": False, "note": "3 Dell quotes or no-bid"}
    cs = [C(1, "Dell Federal", "Supplier", "Blocked", flags=["Not onboarded"],
            follow_up_at="2026-12-10T14:00:00+00:00", next_step="Re-send onboarding form"),
          C(2, "Clearwater Floors", "Installer", "Waiting", waiting_on="Scott's formal quote",
            follow_up_at=outreach.parse_when("2026-12-14", "f", ET)[0], follow_up_all_day=True),
          C(3, "SHI", "Supplier", "No-bid", follow_up_at="2026-12-01T14:00:00+00:00")]   # out: never overdue
    s = outreach.summarize(cs, gate, T0, ET)
    nd = s["next_deadline"]
    assert nd["kind"] == "follow_up" and nd["overdue"] and nd["company"] == "Dell Federal"
    assert [d["contact_id"] for d in s["overdue"]] == [1]
    assert [d["kind"] for d in s["deadlines"]] == ["follow_up", "follow_up", "kill_gate"]
    assert s["kill_gate"]["display"] == "Tue Dec 15 3:00 PM" and not s["kill_gate"]["passed"]
    assert s["line"] == ("0/2 quotes in (installer 0/1, supplier 0/1) · 1 no-bid · Blocked: Dell Federal (Not onboarded)"
                         " · Waiting on Scott's formal quote · OVERDUE follow-up Thu Dec 10 9:00 AM (Dell Federal)"
                         " · kill gate Tue Dec 15 3:00 PM")
    assert s["waiting_on"][0]["follow_up_display"] == "Mon Dec 14" and not s["waiting_on"][0]["overdue"]
    # The whole day counts: Dec 14 ET is not overdue until it has ended.
    late_dec14 = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)       # Dec 14 11:00 PM ET
    assert not outreach.summarize(cs[1:2], None, late_dec14, ET)["next_deadline"]["overdue"]
    assert outreach.summarize(cs[1:2], None, late_dec14 + timedelta(hours=1), ET)["next_deadline"]["overdue"]


def test_summary_kill_gate_earlier_or_later_than_follow_ups():
    cs = [C(1, "Clearwater Floors", "Installer", "Waiting", follow_up_at="2026-12-14T15:00:00+00:00")]
    early = outreach.summarize(cs, {"kill_gate_at": "2026-12-12T22:00:00+00:00", "all_day": False}, T0, ET)
    assert early["next_deadline"]["kind"] == "kill_gate"
    assert early["line"] == "0/1 installer quote in · kill gate Sat Dec 12 5:00 PM"
    late = outreach.summarize(cs, {"kill_gate_at": "2026-12-18T22:00:00+00:00", "all_day": False}, T0, ET)
    assert late["next_deadline"]["kind"] == "follow_up" and not late["next_deadline"]["overdue"]
    assert late["line"] == ("0/1 installer quote in · next follow-up Mon Dec 14 10:00 AM (Clearwater Floors)"
                            " · kill gate Fri Dec 18 5:00 PM")
    tie = outreach.summarize(cs, {"kill_gate_at": "2026-12-14T15:00:00+00:00", "all_day": False}, T0, ET)
    assert tie["next_deadline"]["kind"] == "kill_gate"
    passed = outreach.summarize([], {"kill_gate_at": "2026-12-10T22:00:00+00:00", "all_day": False}, T0, ET)
    assert passed["kill_gate"]["passed"] and passed["line"] == "kill gate PASSED Thu Dec 10 5:00 PM"
    assert passed["next_deadline"]["overdue"] and not passed["empty"]


def test_summary_is_deterministic_and_order_independent():
    cs = [C(2, "B", "Supplier", "Blocked", waiting_on="their credit check"),
          C(1, "A", "Supplier", "Waiting", waiting_on="A's quote", follow_up_at="2026-12-12T15:00:00+00:00")]
    a = outreach.summarize(cs, None, T0, ET)
    assert a == outreach.summarize(list(reversed(cs)), None, T0, ET)
    assert a["blocked"][0]["why"] == "their credit check"           # no flags: falls back to waiting_on
    assert a["line"] == "0/2 supplier quotes in · Blocked: B (their credit check) · Waiting on A's quote · next follow-up Sat Dec 12 10:00 AM (A)"


# ------------------------------------------------------- brief + detail ---

def test_brief_unchanged_without_outreach_then_carries_it(client, monkeypatch):
    monkeypatch.setattr(bidrecord, "utcnow", lambda: datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))
    seed(notice("n1"))
    r = client.get("/opportunities/n1/brief", headers=BOT)
    b = r.json()
    assert b["outreach"] is None
    with engine.connect() as conn:
        assert b["brief_version"] == bidrecord._fingerprint(conn, "n1")     # same fingerprint as before outreach existed
    plain = client.get("/opportunities/n1/brief", headers=BOT, params={"format": "text"}).text
    assert "OUTREACH" not in plain

    etag = r.headers["ETag"]
    # Dates are offsets from now. A fixed December 2026 date is already overdue
    # once the clock passes it, so the brief would not change when time moves on.
    follow = (NOW + timedelta(days=12)).date().isoformat()
    sent = (NOW - timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    gate = (NOW + timedelta(days=6)).replace(minute=0, second=0, microsecond=0)
    c = add(client, **{**SCOTT, "follow_up": follow})
    d = add(client, **DELL)
    client.post(f"/opportunities/n1/outreach/{d['id']}/messages", headers=BOT,
                json={"direction": "outbound", "summary": "Asked Dell for 3 seats.", "outlook_thread_id": "T-1",
                      "sent_at": sent.isoformat()})
    client.put("/opportunities/n1/outreach/gate", headers=OWNER,
               json={"kill_gate_at": gate.isoformat(), "note": "No-bid unless Dell onboards"})
    r2 = client.get("/opportunities/n1/brief", headers={**BOT, "If-None-Match": etag})
    assert r2.status_code == 200
    o = r2.json()["outreach"]
    assert o["summary"]["line"].startswith("0/2 quotes in") and "Blocked: Dell Federal (Not onboarded)" in o["summary"]["line"]
    assert o["summary"]["kill_gate"]["display"] == outreach.fmt_when(gate)
    dell = next(x for x in o["contacts"] if x["company"] == "Dell Federal")
    assert dell["messages"] == 1 and dell["last_message"]["outlook_thread_id"] == "T-1"
    assert dell["email"] == "pat.lee@dell.example" and dell["flags"] == ["Not onboarded"]
    t = client.get("/opportunities/n1/brief", headers=BOT, params={"format": "text"}).text
    assert f"OUTREACH / WAITING ON / KILL GATE: {o['summary']['line']}" in t
    assert "gate note: No-bid unless Dell onboards" in t
    assert f"#{c['id']} Clearwater Floors (Installer; Scott) [Waiting]" in t and "waiting on: Scott's formal quote" in t
    assert f"1 email, last outbound {outreach.fmt_when(sent)}: Asked Dell for 3 seats." in t
    etag2 = r2.headers["ETag"]
    assert client.get("/opportunities/n1/brief", headers={**BOT, "If-None-Match": etag2}).status_code == 304
    # A follow-up going overdue changes the brief by itself (the ETag stops matching).
    monkeypatch.setattr(bidrecord, "utcnow", lambda: NOW + timedelta(days=20))
    r3 = client.get("/opportunities/n1/brief", headers={**BOT, "If-None-Match": etag2})
    assert r3.status_code == 200 and "OVERDUE" in r3.json()["outreach"]["summary"]["line"]
    assert "kill gate PASSED" in r3.json()["outreach"]["summary"]["line"]


def test_lead_page_payload_and_summary_endpoint(client):
    seed(notice("n1"))
    d = client.get("/opportunities/n1", headers=BOT).json()
    assert d["outreach"] == {"contacts": [], "gate": None}
    assert d["outreach_summary"]["line"] == "No outreach logged yet."
    c = add(client, **DELL)
    client.post(f"/opportunities/n1/outreach/{c['id']}/messages", headers=BOT,
                json={"direction": "inbound", "summary": "Dell needs onboarding.", "sent_at": "2026-12-10T15:00:00Z"})
    client.put("/opportunities/n1/outreach/gate", headers=BOT, json={"kill_gate": "2026-12-15", "note": "cut-off"})
    d = client.get("/opportunities/n1", headers=BOT).json()
    assert d["outreach"]["contacts"][0]["messages"][0]["summary"] == "Dell needs onboarding."
    assert d["outreach"]["gate"]["all_day"] and d["outreach"]["gate"]["display"] == "Tue Dec 15"
    s = client.get("/opportunities/n1/outreach/summary", headers=BOT).json()
    assert s["notice_id"] == "n1" and s["line"] == d["outreach_summary"]["line"]
    assert s["kill_gate"]["display"] == "Tue Dec 15"
    r = client.put("/opportunities/n1/outreach/gate", headers=BOT, json={"kill_gate_at": None})
    assert r.status_code == 200 and r.json()["gate"] is None and r.json()["summary"]["kill_gate"] is None


# -------------------------------------------------------------- events ---

def _hook(monkeypatch):
    sent = []
    monkeypatch.setattr(subscriptions, "_post", lambda url, body, headers: (sent.append((url, body, headers)) or (True, "HTTP 204")))
    return sent


def test_outreach_updated_event_wakes_subscribers_but_not_the_actor(client, monkeypatch):
    import json
    sent = _hook(monkeypatch)
    seed(notice("n1"))
    bk = {"Authorization": f"Bearer {credentials.create('board-keeper')}"}
    assert client.get("/subscriptions", headers=bk).json()["events"][-1] == "outreach.updated"
    assert client.post("/subscriptions", headers=bk, json={"url": "https://bk.example/hook",
                                                           "events": ["outreach.updated"]}).status_code == 201
    assert client.post("/subscriptions", headers=bk, json={"url": "https://bk.example/facts",
                                                           "events": ["fact.added"], "kinds": ["price"]}).status_code == 201
    assert client.post("/subscriptions", headers=bk, json={"url": "https://bk.example/x",
                                                           "events": ["outreach.nope"]}).status_code == 422
    c = add(client, **DELL)
    client.patch(f"/opportunities/n1/outreach/{c['id']}", headers=BOT, json={"status": "Waiting"})
    client.post(f"/opportunities/n1/outreach/{c['id']}/messages", headers=BOT,
                json={"direction": "outbound", "summary": "Sent onboarding form."})
    client.put("/opportunities/n1/outreach/gate", headers=BOT, json={"kill_gate_at": "2026-12-15T20:00:00Z"})
    add(client, headers=bk, **SCOTT)                                  # its own change: not delivered to itself
    client.post("/opportunities/n1/facts", headers=BOT, json={"kind": "price", "summary": "Bid ~$46K."})
    with engine.connect() as conn:
        evs = conn.execute(select(bot_events.c.event, bot_events.c.payload).order_by(bot_events.c.id)).all()
    assert [e for e, _ in evs] == ["outreach.updated"] * 5 + ["fact.added"]
    assert [p["action"] for e, p in evs if e == "outreach.updated"] == \
        ["contact.created", "contact.updated", "message.logged", "gate.set", "contact.created"]
    upd = evs[1][1]
    assert upd["changed"] == ["status"] and upd["status_from"] == "Blocked" and upd["contact"]["status"] == "Waiting"
    assert "summary_line" in upd
    by_url = {}
    for url, body, h in sent:
        by_url.setdefault(url, []).append(json.loads(body))
        assert h["X-Scanner-Signature"].startswith("t=") and h["X-Hub-Signature-256"].startswith("sha256=")
    assert [b["payload"]["action"] for b in by_url["https://bk.example/hook"]] == \
        ["contact.created", "contact.updated", "message.logged", "gate.set"]
    assert all(b["event"] == "outreach.updated" and b["notice_id"] == "n1" for b in by_url["https://bk.example/hook"])
    assert [b["event"] for b in by_url["https://bk.example/facts"]] == ["fact.added"]   # existing events unaffected
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(bot_deliveries)).scalar() == 5


# ------------------------------------------------------ schema + leads ---

def test_ensure_schema_adds_the_tables_to_an_existing_database():
    seed(notice("n1"), notice("n2"))
    with engine.connect() as conn:
        before = [tuple(r) for r in conn.execute(select(opportunities).order_by(opportunities.c.notice_id))]
    with engine.begin() as conn:
        for t in ("outreach_messages", "outreach_contacts", "outreach_gates"):
            conn.execute(text(f"DROP TABLE {t}"))
    ensure_schema()
    with engine.connect() as conn:
        assert {"outreach_contacts", "outreach_messages", "outreach_gates"} <= set(inspect(conn).get_table_names())
        assert [tuple(r) for r in conn.execute(select(opportunities).order_by(opportunities.c.notice_id))] == before
    init_db()                                                   # and again on the next start: a no-op
    ensure_schema()
    with engine.connect() as conn:
        assert [tuple(r) for r in conn.execute(select(opportunities).order_by(opportunities.c.notice_id))] == before
    with TestClient(api_mod.app, base_url=ORIGIN) as c:
        assert c.post("/opportunities/n1/outreach", headers=BOT, json=DELL).status_code == 201


def _lead_state():
    with engine.connect() as conn:
        out = {t.name: [tuple(r) for r in conn.execute(select(t).order_by(*t.primary_key.columns))]
               for t in (opportunities, scores, feedback, rejections, status_proposals)}
        out["status_events"] = [tuple(r) for r in conn.execute(
            select(bot_events.c.id, bot_events.c.event).where(bot_events.c.event.like("status.%")))]
        return out


def test_full_outreach_workflow_never_touches_the_lead(client):
    seed(notice("n1"), notice("n2"))
    client.post("/opportunities/n1/status", headers=OWNER, json={"status": "bid"})
    before = _lead_state()
    c = add(client, **SCOTT)
    d = add(client, headers=OWNER, **DELL)
    for cid in (c["id"], d["id"]):
        for s in ("Replied", "Quoted", "No-bid", "Selected", "Blocked"):
            assert client.patch(f"/opportunities/n1/outreach/{cid}", headers=BOT, json={"status": s}).status_code == 200
        client.post(f"/opportunities/n1/outreach/{cid}/messages", headers=BOT,
                    json={"direction": "inbound", "summary": "We pass on this one."})
    client.put("/opportunities/n1/outreach/gate", headers=BOT, json={"kill_gate_at": "2026-12-01T12:00:00Z"})
    client.put("/opportunities/n1/outreach/gate", headers=BOT, json={"kill_gate_at": None})
    client.get("/opportunities/n1/brief", headers=BOT)
    client.get("/opportunities/n1", headers=BOT)
    after = _lead_state()
    assert after == before
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(outreach_contacts)).scalar() == 2
        assert conn.execute(select(func.count()).select_from(outreach_messages)).scalar() == 2
    assert client.get("/opportunities/n1/brief", headers=BOT).json()["status"]["status"] == "bid"


# --------------------------------------------- duplicate-solicitation merge ---
# Two SAM notices for the same solicitation + agency are folded into one
# (scanner/merge.py). Outreach on the duplicate must follow it, never be lost,
# and never block the merge (outreach_contacts has a foreign key to the lead).

MERGE_SOL = "1305M327Q0043"


def _insert_duplicates():
    """'orig' (older, kept) and 'amend' (newer duplicate, folded into orig)."""
    with engine.begin() as conn:
        for nid, seen in (("orig", NOW - timedelta(days=9)), ("amend", NOW - timedelta(days=1))):
            row = notice(nid, solicitation_number=MERGE_SOL, posted_at=seen)
            conn.execute(opportunities.insert().values(
                **row, content_hash=ingest.content_hash(row), version=1, alert_version=1,
                sam_notice_id=nid, first_seen_at=seen, updated_at=seen))


def _gate(nid, at, note=None):
    with engine.begin() as conn:
        conn.execute(outreach_gates.insert().values(notice_id=nid, kill_gate_at=at, kill_gate_all_day=False,
                                                    note=note, updated_by="grok-test", updated_at=NOW))


def _outreach_rows():
    with engine.connect() as conn:
        contacts = [tuple(r) for r in conn.execute(
            select(outreach_contacts.c.id, outreach_contacts.c.notice_id, outreach_contacts.c.company,
                   outreach_contacts.c.status, outreach_contacts.c.quote_cents).order_by(outreach_contacts.c.id))]
        messages = [tuple(r) for r in conn.execute(
            select(outreach_messages.c.id, outreach_messages.c.contact_id, outreach_messages.c.notice_id,
                   outreach_messages.c.summary).order_by(outreach_messages.c.id))]
        gates = [tuple(r) for r in conn.execute(
            select(outreach_gates.c.notice_id, outreach_gates.c.kill_gate_at, outreach_gates.c.note))]
    return contacts, messages, gates


def test_merge_moves_outreach_from_the_duplicate_and_loses_nothing(client):
    from scanner.db import bid_facts, notice_aliases
    from scanner.merge import merge_duplicate_solicitations
    _insert_duplicates()
    kept = add(client, nid="orig", **SCOTT)
    dell = add(client, nid="amend", **DELL, quote_price=1200)
    shi = add(client, nid="amend", company="SHI", role="Supplier", status="Sent", ask="Same 3 seats")
    for cid, d, s in ((dell["id"], "outbound", "Asked Dell for 3 seats."),
                      (dell["id"], "inbound", "Dell needs onboarding first."),
                      (shi["id"], "outbound", "Asked SHI for 3 seats.")):
        assert client.post(f"/opportunities/amend/outreach/{cid}/messages", headers=BOT,
                           json={"direction": d, "summary": s, "outlook_thread_id": "T-9"}).status_code == 201
    _gate("amend", datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), "No-bid unless Dell onboards")
    # Older shared-record rows with a foreign key to the lead must move too.
    assert client.post("/opportunities/amend/facts", headers=BOT,
                       json={"kind": "partner", "summary": "Dell is the OEM."}).status_code == 201
    assert client.post("/opportunities/amend/status-proposals", headers=BOT,
                       json={"status": "research", "reason": "Waiting on Dell onboarding."}).status_code == 201
    contacts_before, messages_before, _ = _outreach_rows()

    assert merge_duplicate_solicitations()["removed"] == 1
    with engine.connect() as conn:
        assert conn.execute(select(opportunities.c.notice_id)).scalars().all() == ["orig"]
        assert conn.execute(select(notice_aliases.c.notice_id)
                            .where(notice_aliases.c.sam_notice_id == "amend")).scalar() == "orig"
        assert set(conn.execute(select(bid_facts.c.notice_id)).scalars()) == {"orig"}
        assert set(conn.execute(select(status_proposals.c.notice_id)).scalars()) == {"orig"}
    contacts, messages, gates = _outreach_rows()
    # Same rows, same ids, same content: only notice_id changed.
    assert [(c[0], c[2], c[3], c[4]) for c in contacts] == [(c[0], c[2], c[3], c[4]) for c in contacts_before]
    assert {c[1] for c in contacts} == {"orig"}
    assert [(m[0], m[1], m[3]) for m in messages] == [(m[0], m[1], m[3]) for m in messages_before]
    assert {m[2] for m in messages} == {"orig"}
    assert [(g[0], g[2]) for g in gates] == [("orig", "No-bid unless Dell onboards")]

    # The canonical lead (and the old id, now an alias) shows all of it.
    for nid in ("orig", "amend"):
        o = client.get(f"/opportunities/{nid}/outreach", headers=BOT).json()
        assert o["notice_id"] == "orig"
        assert [c["company"] for c in o["contacts"]] == ["Clearwater Floors", "Dell Federal", "SHI"]
        assert [len(c["messages"]) for c in o["contacts"]] == [0, 2, 1]
        assert o["gate"]["display"] == "Tue Dec 15 3:00 PM"
    s = client.get("/opportunities/orig/outreach/summary", headers=BOT).json()
    assert s["total"] == 3 and s["line"].startswith("0/3 quotes in (installer 0/1, supplier 0/2)")
    assert "Blocked: Dell Federal (Not onboarded)" in s["line"] and "kill gate" in s["line"]
    b = client.get("/opportunities/orig/brief", headers=BOT).json()
    assert b["outreach"]["summary"]["line"] == s["line"] and len(b["outreach"]["contacts"]) == 3
    t = client.get("/opportunities/orig/brief", headers=BOT, params={"format": "text"}).text
    assert f"#{dell['id']} Dell Federal" in t and "gate note: No-bid unless Dell onboards" in t
    assert client.get("/opportunities/orig", headers=BOT).json()["outreach_summary"]["total"] == 3
    # Contacts keep working through either id after the merge.
    r = client.patch(f"/opportunities/amend/outreach/{kept['id']}", headers=BOT, json={"status": "Quoted"})
    assert r.status_code == 200 and r.json()["notice_id"] == "orig"
    # And the next start (init_db runs the merge again) is a clean no-op.
    init_db()
    assert _outreach_rows()[0][1:] == contacts[1:]


@pytest.mark.parametrize("orig_gate,dup_gate,want", [
    # both set: the earlier kill gate wins; the canonical note is kept
    ((datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc), "orig note"),
     (datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), "dup note"),
     (datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), "orig note")),
    ((datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc), None),
     (datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), "dup note"),
     (datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc), "dup note")),          # missing note filled
    ((None, "orig note"),
     (datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), None),
     (datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), "orig note")),         # missing gate filled
    ((datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), "orig note"),
     (None, None),
     (datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc), "orig note")),         # nothing to take
], ids=["dup-earlier", "orig-earlier-fill-note", "fill-gate", "dup-empty"])
def test_merge_reconciles_two_kill_gates(client, orig_gate, dup_gate, want):
    from scanner.merge import merge_duplicate_solicitations
    _insert_duplicates()
    _gate("orig", *orig_gate)
    _gate("amend", *dup_gate)
    assert merge_duplicate_solicitations()["removed"] == 1
    _, _, gates = _outreach_rows()
    assert len(gates) == 1 and gates[0][0] == "orig"
    at = gates[0][1]
    assert (at.replace(tzinfo=timezone.utc) if at is not None and at.tzinfo is None else at) == want[0]
    assert gates[0][2] == want[1]
    g = client.get("/opportunities/orig/outreach", headers=BOT).json()["gate"]
    assert g["note"] == want[1] and g["kill_gate_at"] == want[0].isoformat()
