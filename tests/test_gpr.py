"""Georgia Procurement Registry source: client (cookie session, paging, retries),
detail parsing, fit, business days, pre-bid alerts, change detection, API.

Fixtures in tests/fixtures/gpr are real GPR pages recorded 2026-12-02, trimmed,
with the buyer contact replaced by a placeholder. No test touches the network:
the site is replaced by an httpx.MockTransport.
"""
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import BOT_TOKEN
from scanner import business_days, gpr, gpr_fit, gpr_run, jev, notify
from scanner.config import load_profiles, settings
from scanner.db import engine, gpr_alerts, gpr_events, metadata, runs

FIX = Path(__file__).parent / "fixtures" / "gpr"
FIELD_HOUSE = "PE-64452-NONST-2027-000000038"     # mandatory pre-bid Nov 17; flooring/painting -> fit
CASHIER = "84300-eRFQ-002123-2027"                # state (jag), mandatory Nov 9, comments, GA@Works link
BITWARDEN = "PE-77023-NONST-2027-000000843"       # Information Technology, no conference -> fit
MILK = "PE-63110-NONST-2027-000000089"            # optional (Zoom) conference Oct 21 -> not a fit
HYDROVAC = "PE-64452-NONST-2027-000000039"        # mandatory Nov 10, but on the exclusion list
ALL = [FIELD_HOUSE, CASHIER, BITWARDEN, MILK, HYDROVAC]

# Thu 2026-11-05 7:40 AM ET. Window: Thu 5, Fri 6, Mon 9, Tue 10.
NOW = datetime(2026, 11, 5, 12, 40, tzinfo=timezone.utc)


def at(y, m, d, h=12, mi=40):
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


def listing_rows() -> list[dict]:
    import json
    rows = []
    for name in ("listing_page1.json", "listing_page2.json"):
        rows += json.loads((FIX / name).read_text(encoding="utf-8"))["data"]
    return rows


def detail_html(es: str) -> str:
    return (FIX / f"detail_{es}.html").read_text(encoding="utf-8")


class FakeSite:
    """The GPR site: needs the JSESSIONID cookie from the home page."""

    def __init__(self, rows=None, details=None, attachments=None):
        self.rows = rows if rows is not None else listing_rows()
        self.details = details or {}
        self.attachments = attachments or {}
        self.calls: list[str] = []
        self.fail_detail_once: set[str] = set()
        self.drop_cookie_once = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        has_cookie = "JSESSIONID=abc" in request.headers.get("cookie", "")
        self.calls.append(f"{request.method} {path}")
        if request.method == "GET" and path == "/gpr/":
            return httpx.Response(200, text="<html>GPR</html>", headers={"set-cookie": "JSESSIONID=abc; Path=/gpr"})
        if path == "/gpr/eventSearch":
            form = parse_qs(request.content.decode())
            assert request.headers["x-requested-with"] == "XMLHttpRequest"
            assert form["eventStatus"] == ["OPEN"] and form["columns[1][data]"] == ["esourceNumber"]
            assert form["columns[6][orderable]"] == ["false"]
            if not has_cookie:
                return httpx.Response(200, json={"draw": 1, "recordsTotal": 0, "recordsFiltered": 0, "data": []})
            start, length = int(form["start"][0]), int(form["length"][0])
            assert form["refreshSearchData"] == (["true"] if start == 0 else ["false"])
            page = self.rows[start:start + length]
            return httpx.Response(200, json={"draw": 1, "recordsTotal": len(self.rows),
                                             "recordsFiltered": len(self.rows), "data": page})
        if path == "/gpr/eventDetails":
            es = request.url.params["eSourceNumber"]
            if not has_cookie or es in self.fail_detail_once:
                self.fail_detail_once.discard(es)
                return httpx.Response(200, text="<html><body>Session expired</body></html>")
            html = self.details.get(es) or detail_html(es)
            return httpx.Response(200, text=html)
        if path == "/gpr/downloadAttachment":
            aid = request.url.params["attachmentId"]
            if aid in self.attachments:
                return httpx.Response(200, content=self.attachments[aid])
            return httpx.Response(404)
        return httpx.Response(404)

    def client(self) -> gpr.GprClient:
        http = httpx.Client(transport=httpx.MockTransport(self.handler))
        return gpr.GprClient(client=http, pause=0, sleep=lambda _s: None)


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    monkeypatch.setattr(gpr, "PAGE_SIZE", 3)          # 5 fixture events -> 2 pages
    yield


@pytest.fixture
def outbox(monkeypatch):
    sent = {"email": [], "webhook": []}
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "webhook_url", "https://hooks.example.test/gpr")

    def fake_email(to, subject, text, html_body=""):
        sent["email"].append({"to": to, "subject": subject, "text": text, "html": html_body})
        return True, "sent"

    def fake_hook(body):
        sent["webhook"].append(body)
        return True, "HTTP 200"
    monkeypatch.setattr(notify, "send_message", fake_email)
    monkeypatch.setattr(notify, "send_webhook", fake_hook)
    return sent


def events() -> dict[str, dict]:
    with engine.connect() as conn:
        return {r.esource_number: dict(r._mapping) for r in conn.execute(select(gpr_events))}


# ------------------------------------------------------------ business days ---

def test_holiday_table_seeded_and_valid():
    hol = business_days.holidays()
    assert date(2026, 11, 27) in hol and date(2027, 11, 26) in hol
    assert date(2026, 11, 26) in hol and date(2026, 12, 25) in hol and date(2027, 1, 1) in hol
    errors, _ = business_days.check_file()
    assert errors == []


def test_business_day_window_skips_weekends_and_holidays():
    hol = business_days.holidays()
    # Fri Nov 6, 2026: Mon 9, Tue 10, (Wed 11 Veterans Day), Thu 12
    assert business_days.window_end(date(2026, 11, 6), 3, hol) == date(2026, 11, 12)
    # Wed Nov 25, 2026: Thanksgiving + day after skipped -> Mon 30, Tue Dec 1, Wed Dec 2
    assert business_days.window_end(date(2026, 11, 25), 3, hol) == date(2026, 12, 2)
    assert business_days.window_end(date(2027, 11, 24), 3, hol) == date(2027, 12, 1)
    assert business_days.in_window(date(2026, 11, 6), date(2026, 11, 6), 3, hol)       # today counts
    assert not business_days.in_window(date(2026, 11, 13), date(2026, 11, 6), 3, hol)
    assert not business_days.in_window(date(2026, 11, 5), date(2026, 11, 6), 3, hol)  # past
    assert business_days.business_days_until(date(2026, 11, 12), date(2026, 11, 6), hol) == 3
    assert business_days.window_end(date(2026, 11, 6), 3, []) == date(2026, 11, 11)   # no holidays


def test_holiday_file_check_catches_bad_dates(tmp_path):
    p = tmp_path / "h.yaml"
    p.write_text("georgia_state:\n  - {date: 2026-13-01, name: Bad}\n  - {date: 2026-11-28, name: Saturday}\n"
                 "federal: []\n", encoding="utf-8")
    errors, warnings = business_days.check_file(p)
    assert any("bad date" in e for e in errors), errors
    p.write_text("georgia_state:\n  - {date: 2026-11-28, name: Saturday}\nfederal: []\n", encoding="utf-8")
    errors, warnings = business_days.check_file(p)
    assert not errors and any("weekend" in w for w in warnings)


# ------------------------------------------------------------ client + parsing ---

def test_listing_pages_with_cookie_session():
    site = FakeSite()
    rows, info = site.client().list_open()
    assert [r["esourceNumber"] for r in rows] == ALL
    assert info == {"records_total": 5, "rows": 5, "unique": 5, "pages": 2, "complete": True}
    assert site.calls[0] == "GET /gpr/"          # session seeded before the search


def test_listing_reseeds_when_session_is_lost():
    site = FakeSite()
    gc = site.client()
    gc.seed()
    gc.client.cookies.clear()                    # session expired between calls
    # first search comes back empty (no cookie) -> seed again -> full list
    gc.seeded = True
    rows, info = gc.list_open()
    assert len(rows) == 5 and gc.calls["seed"] == 2


def test_detail_empty_page_retries_with_new_session():
    site = FakeSite()
    site.fail_detail_once.add(CASHIER)
    gc = site.client()
    html = gc.detail(CASHIER, "jag")
    assert gpr.looks_like_detail(html) and gc.calls["seed"] == 2


def test_retries_then_raises_on_server_errors():
    n = {"calls": 0}

    def handler(request):
        n["calls"] += 1
        return httpx.Response(503)
    gc = gpr.GprClient(client=httpx.Client(transport=httpx.MockTransport(handler)), pause=0,
                       sleep=lambda _s: None)
    with pytest.raises(gpr.GprError):
        gc.seed()
    assert n["calls"] == gpr.RETRIES


def test_parse_listing_row_times_are_eastern():
    row = next(r for r in listing_rows() if r["esourceNumber"] == FIELD_HOUSE)
    p = gpr.parse_listing_row(row)
    assert p["closing_at"] == datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)    # 11:00 AM EST
    assert p["source_id"] == "gpr20" and p["government_type"] == "city"
    assert p["url"] == ("https://ssl.doas.state.ga.us/gpr/eventDetails?eSourceNumber="
                        f"{FIELD_HOUSE}&sourceSystemType=gpr20")
    assert gpr.parse_et("Jun 01, 2026 @ 08:00 AM") == datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)  # EDT


def test_parse_detail_mandatory_conference_state_event():
    d = gpr.parse_detail(detail_html(CASHIER))
    assert d["category_type"] == "Construction / Public Works"
    assert d["event_type"] == "RFQ" and d["purchase_type"] == "Agency Contract" and d["government_type"] == "state"
    assert d["agency"] == "SOUTHEASTERN TECHNICAL COLLEGE"
    c = d["conference"]
    assert c["mandatory"] and c["attendance"] == "Mandatory" and c["raw"] == "Nov 09, 2026 @ 10:00 AM"
    assert c["at"] == "2026-11-09T15:00:00+00:00"
    assert c["address"] == "3001 E. First Street, Vidalia, GA 30474"
    assert c["comments"] == "Building A - Room 171"
    assert d["nigp"] == [{"code": "90927", "description": "Building Construction, Educational"}]
    assert "MANDATORY PREBID CONFERENCE" in d["description"]
    assert d["portal"] == "ga@works" and "bids.sciquest.com" in d["external_url"]
    assert d["buyer"] == {"name": "Pat Buyer", "email": "buyer@agency.example.gov", "phone": "404-555-0100"}
    assert d["attachments"] == []


def test_parse_detail_local_event_with_attachments_and_agency_site():
    d = gpr.parse_detail(detail_html(FIELD_HOUSE))
    assert len(d["attachments"]) == 2
    assert d["attachments"][0]["url"].startswith("https://ssl.doas.state.ga.us/gpr/downloadAttachment?attachmentId=")
    assert d["agency_site"] == "https://www.doravillega.us/bid_detail_T7_R121.php"
    assert d["external_url"] == d["agency_site"] and d["portal"] is None
    assert d["conference"]["location"] == "Forest Fleming Arena"
    assert "flooring repairs or replacement" in d["description"]
    hydro = gpr.parse_detail(detail_html(HYDROVAC))
    assert hydro["conference"]["comments"].startswith("Mandatory Pre-Bid Conference\nTuesday, November 10, 2026")
    milk = gpr.parse_detail(detail_html(MILK))
    assert milk["conference"]["attendance"] == "Optional" and not milk["conference"]["mandatory"]
    assert gpr.parse_detail(detail_html(BITWARDEN))["conference"] is None


def test_diff_details_reports_conference_and_attachment_changes():
    old = gpr.parse_detail(detail_html(FIELD_HOUSE))
    new_html = detail_html(FIELD_HOUSE).replace("Nov 17, 2026 @ 10:00 AM", "Nov 18, 2026 @ 02:00 PM").replace(
        "</div>\n</div></body>",
        "<a href='./downloadAttachment?attachmentId=999&amp;sourceSystemType=gpr20'>Addendum 2.pdf</a></div>\n</div></body>")
    new = gpr.parse_detail(new_html)
    changes = gpr.diff_details(old, new)
    assert "Conference date/time: Nov 17, 2026 @ 10:00 AM -> Nov 18, 2026 @ 02:00 PM" in changes
    assert "New attachment: Addendum 2.pdf" in changes
    assert gpr.diff_details(old, gpr.parse_detail(detail_html(FIELD_HOUSE))) == []


# ------------------------------------------------------------ fit ---

def cfg():
    return gpr_fit.settings_of(load_profiles()["pardo-digital"])


def full_event(es):
    row = next(r for r in listing_rows() if r["esourceNumber"] == es)
    return {**gpr.parse_listing_row(row), **gpr.parse_detail(detail_html(es))}


def test_fit_filter():
    f = cfg()["fit"]
    assert gpr_fit.evaluate(full_event(FIELD_HOUSE), f)["fit"]                    # flooring + painting keywords
    bw = gpr_fit.evaluate(full_event(BITWARDEN), f)
    assert bw["fit"] and any("category Information Technology" in r for r in bw["reasons"])
    hv = gpr_fit.evaluate(full_event(HYDROVAC), f)
    assert not hv["fit"] and hv["excluded_by"]
    assert not gpr_fit.evaluate(full_event(MILK), f)["fit"]
    assert not gpr_fit.evaluate(full_event(CASHIER), f)["fit"]                    # "hosting an onsite" != hosting
    land = {"title": "Land Clearing for New Software Park", "description": "software", "nigp": []}
    assert gpr_fit.evaluate(land, f)["excluded_by"] == "land clearing"


def test_check_config_flags_bad_values():
    errors, _ = gpr_fit.check_config({"enabled": "yes", "schedule": {"time": "7:40am"},
                                      "prebid_alert": {"business_days": -1, "scope": "everything"},
                                      "fit": {"nigp": {"9157": 5}, "exclude": ["(unclosed"], "min_points": "x"},
                                      "typo": 1})
    text = " | ".join(errors)
    for bit in ("gpr.enabled", "gpr.schedule.time", "business_days", "scope", "9157", "(unclosed",
                "min_points", "gpr.typo"):
        assert bit in text, bit
    assert gpr_fit.check_config(load_profiles()["pardo-digital"]["gpr"]) [0] == []


def test_profile_check_accepts_gpr_block():
    from scanner.profile_check import check
    profile = dict(load_profiles()["pardo-digital"])
    errors, _ = check(profile)
    assert errors == []
    profile["gpr"] = {**profile["gpr"], "schedule": {"time": "25:00"}}
    errors, _ = check(profile)
    assert any("gpr.schedule.time" in e for e in errors)


def test_pdf_close_time_discrepancy():
    closing = datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc)                    # 8:00 AM EST on GPR
    text = ("INVITATION TO BID. Sealed bids will be received until 1:00 p.m. local time on "
            "Wednesday, December 2, 2026 at City Hall. Questions are due November 20, 2026 by 5:00 PM.")
    hit = gpr_fit.find_pdf_close_time(text, closing)
    assert hit["time"] == "1:00 PM"
    msg = gpr_fit.discrepancy(closing, {**hit, "file": "ITB.pdf"})
    assert "GPR says 8:00 AM ET" in msg and "1:00 PM (ITB.pdf)" in msg
    same = gpr_fit.find_pdf_close_time("Bids due 12/02/2026 at 8:00 AM.", closing)
    assert same["time"] == "8:00 AM" and gpr_fit.discrepancy(closing, same) is None
    assert gpr_fit.find_pdf_close_time("No dates here at 9 AM.", closing) is None


# ------------------------------------------------------------ the daily run ---

def run(site, now, webhook="per_event", **kw):
    """One GPR run. Most tests check the per-item webhooks, so they opt in to
    gpr.webhook: per_event with every gpr.* event (the profile default is one
    gpr.daily summary per run)."""
    profiles = load_profiles()
    for p in profiles.values():
        p.setdefault("gpr", {})["webhook"] = webhook
        p.setdefault("notify", {}).setdefault("webhook", {})["events"] = sorted(notify.WEBHOOK_EVENTS)
    return gpr_run.run(profiles, gc=site.client(), now=now, **kw)


def test_first_run_flags_mandatory_prebid_and_new_matches(outbox):
    site = FakeSite()
    res = run(site, NOW)
    assert res["listing"]["unique"] == 5 and res["new"] == 5 and res["dropped"] == 0
    assert res["details"]["fetched"] == 5 and res["details"]["failed"] == 0
    ev = events()
    assert {k for k, e in ev.items() if e["fit"]} == {FIELD_HOUSE, BITWARDEN}
    assert ev[CASHIER]["conference_mandatory"] == 1 and ev[CASHIER]["portal"] == "ga@works"
    assert Path(ev[CASHIER]["raw_html_path"]).read_text(encoding="utf-8").startswith("<!DOCTYPE html>")

    rep = res["report"]
    assert rep["mandatory_prebids_in_window"] == 1          # Cashier (Nov 9); Hydrovac is excluded
    assert rep["new"] == 2 and rep["sent"] == "ok"
    assert len(outbox["email"]) == 1
    mail = outbox["email"][0]
    assert mail["to"] == ["julio@pardodigital.com"]
    assert "1 mandatory pre-bid" in mail["subject"] and "2 new matches" in mail["subject"]
    text = mail["text"]
    assert "[MANDATORY PRE-BID] 84300 -Cashier Window Renovation" in text
    assert "Thu Nov 9, 2026" not in text and "Mon Nov 9, 2026 10:00 AM ET (in 2 business days)" in text
    assert "Comments (verbatim): Building A - Room 171" in text
    assert "Where: 3001 E. First Street, Vidalia, GA 30474" in text
    assert "Due: Wed Dec 2, 2026 2:00 PM ET" in text
    assert "(view only)" in text and "bids.sciquest.com" in text
    assert "Hydrovac" not in text                            # excluded event stays out
    assert "through 2026-11-10" in text

    hooks = outbox["webhook"]
    assert {h["event"] for h in hooks} == {"gpr.prebid", "gpr.match"}
    pre = next(h for h in hooks if h["event"] == "gpr.prebid")
    assert pre["notice_id"] == f"gpr:{CASHIER}" and pre["tier"] == "mandatory"
    assert pre["alert_label"].startswith("Mandatory pre-bid Mon Nov 9, 2026 10:00 AM ET")
    assert pre["conference"]["comments"] == "Building A - Room 171"
    assert pre["conference"]["business_days_until"] == 2
    ev = events()
    assert ev[FIELD_HOUSE]["surfaced_at"] is not None and ev[BITWARDEN]["surfaced_at"] is not None
    assert ev[MILK]["surfaced_at"] is None

    with engine.connect() as conn:
        r = conn.execute(select(runs).where(runs.c.job == "gpr")).one()
    assert r.status == "ok" and r.stats["open_events"] == 5

    # Same day again: nothing new, the pre-bid was already sent today -> silent.
    res2 = run(site, at(2026, 11, 5, 15, 0))
    assert res2["report"]["sent"].startswith("silent") and len(outbox["email"]) == 1
    assert res2["details"]["fetched"] == 3     # tracked: 2 surfaced + the cashier (upcoming conference)


def test_prebid_reflagged_daily_and_change_detection(outbox):
    site = FakeSite()
    run(site, NOW)
    # Next day: the field house adds an addendum and moves its conference.
    site.details[FIELD_HOUSE] = detail_html(FIELD_HOUSE).replace(
        "Nov 17, 2026 @ 10:00 AM", "Nov 18, 2026 @ 02:00 PM").replace(
        "</div>\n</div></body>",
        "<a href='./downloadAttachment?attachmentId=999&amp;sourceSystemType=gpr20'>Addendum 2.pdf</a></div>\n</div></body>")
    res = run(site, at(2026, 11, 6))
    assert res["report"]["mandatory_prebids_in_window"] == 1     # cashier, re-flagged
    assert res["report"]["new"] == 0 and res["report"]["changed"] == 1
    mail = outbox["email"][-1]["text"]
    assert "Cashier Window Renovation" in mail and "next business day" in mail
    assert "Conference date/time: Nov 17, 2026 @ 10:00 AM -> Nov 18, 2026 @ 02:00 PM" in mail
    assert "New attachment: Addendum 2.pdf" in mail
    assert events()[FIELD_HOUSE]["changes_reported_at"] is not None
    # Day after: nothing changed, conference now past its window? (Nov 9 is still in Mon's window)
    res = run(site, at(2026, 11, 9))
    assert res["report"]["mandatory_prebids_in_window"] == 1 and res["report"]["changed"] == 0
    assert "TODAY" in outbox["email"][-1]["text"]


def test_silent_when_nothing_new_and_no_mandatory_prebid(outbox):
    site = FakeSite()
    run(site, NOW)
    n = len(outbox["email"])
    res = run(site, at(2026, 11, 19))     # field house conference (Nov 17) has passed
    assert res["report"]["sent"].startswith("silent")
    assert len(outbox["email"]) == n


def test_new_match_with_missed_mandatory_prebid_says_so(outbox):
    rows = [r for r in listing_rows() if r["esourceNumber"] == FIELD_HOUSE]
    run(FakeSite(rows=rows), at(2026, 11, 18))         # conference was Nov 17
    text = outbox["email"][0]["text"]
    assert "!! MANDATORY pre-bid was already held Tue Nov 17, 2026 10:00 AM ET" in text
    assert outbox["webhook"][0]["conference"]["passed"] is True


def test_optional_conference_is_lower_tier_and_never_alone(outbox):
    rows = [r for r in listing_rows() if r["esourceNumber"] == MILK]
    site = FakeSite(rows=rows)
    # Oct 20 (Tue): Milk's optional Zoom conference is Oct 21, inside the window
    res = run(site, at(2026, 10, 20))
    assert res["report"]["optional_prebids_in_window"] == 1
    assert res["report"]["sent"].startswith("silent") and outbox["email"] == []


def test_dropped_and_due_date_change_reported_for_surfaced(outbox):
    site = FakeSite()
    run(site, NOW)
    rows = [dict(r) for r in listing_rows() if r["esourceNumber"] != BITWARDEN]
    for r in rows:
        if r["esourceNumber"] == FIELD_HOUSE:
            r["closingDateStr"] = "Dec 09, 2026 @ 11:00 AM"
    site.rows = rows
    res = run(site, at(2026, 11, 12))
    assert res["dropped"] == 1 and res["due_date_changes"] == 1
    assert res["report"]["closed"] == 1 and res["report"]["changed"] == 1
    text = outbox["email"][-1]["text"]
    assert "Closed / removed" in text and "Bitwarden" in text
    assert "Due date changed: Wed Dec 2, 2026 11:00 AM ET -> Wed Dec 9, 2026 11:00 AM ET" in text
    assert events()[BITWARDEN]["dropped_at"] is not None
    hooks = [h for h in outbox["webhook"] if h["event"] == "gpr.closed"]
    assert hooks and hooks[0]["notice_id"] == f"gpr:{BITWARDEN}"


def test_short_listing_does_not_drop_everything(outbox):
    site = FakeSite()
    run(site, NOW)
    site.rows = listing_rows()[:2]
    res = run(site, at(2026, 11, 6))
    assert res["dropped"] == 0 and res["drop_check"].startswith("skipped")


def test_close_time_checked_against_solicitation_file(outbox, monkeypatch):
    from scanner import documents
    att = gpr.parse_detail(detail_html(FIELD_HOUSE))["attachments"]
    files = {a["id"]: b"ITB: Sealed bids will be received until 2:00 PM on December 2, 2026." for a in att}
    site = FakeSite(attachments=files)
    monkeypatch.setattr(documents, "extract_text", lambda data, ftype: data.decode())
    res = run(site, NOW)
    assert res["close_time_check"]["discrepancies"] == 1
    e = events()[FIELD_HOUSE]
    assert "GPR says 11:00 AM ET" in e["close_discrepancy"] and "2:00 PM" in e["close_discrepancy"]
    assert "!! Close time differs" in outbox["email"][0]["text"]
    # Not re-downloaded while the attachment list is unchanged.
    res = run(site, at(2026, 11, 6))
    assert res["close_time_check"]["checked"] == 0


def test_jev_promotes_borderline_event(outbox, monkeypatch):
    monkeypatch.setattr(settings, "jev_api_key", "test-key")
    asked = []

    def fake_ask(state, qs, client):
        asked.append(state.splitlines()[0])
        return {"answers": {"fit": {"score": 3 if "Cashier" in state else 0}}}
    monkeypatch.setattr(jev, "ask", fake_ask)
    res = run(FakeSite(), NOW)
    assert res["fit"]["jev"]["asked"] >= 1
    ev = events()
    assert ev[CASHIER]["fit"] == 1 and ev[CASHIER]["jev_fit"] == 100
    assert any("promoted" in r for r in ev[CASHIER]["fit_reasons"])


def test_dry_run_sends_nothing_and_logs_nothing(outbox):
    res = run(FakeSite(), NOW, dry_run=True)
    assert res["report"]["sent"] == "dry run" and "MANDATORY PRE-BID" in res["report"]["preview"]
    assert outbox["email"] == [] and outbox["webhook"] == []
    with engine.connect() as conn:
        assert conn.execute(select(runs).where(runs.c.job == "gpr")).first() is None
        assert conn.execute(select(gpr_alerts)).first() is None
    assert events()[FIELD_HOUSE]["surfaced_at"] is None


def test_failed_listing_is_logged(outbox):
    site = FakeSite(rows=[])
    with pytest.raises(gpr.GprError):
        run(site, NOW)
    with engine.connect() as conn:
        r = conn.execute(select(runs).where(runs.c.job == "gpr")).one()
    assert r.status == "failed" and "no events" in r.stats["error"]
    st = gpr_run.system_status(NOW)
    assert st["problem"].startswith("The last GPR check failed")


def test_no_channel_configured_marks_surfaced(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "webhook_url", "")
    res = run(FakeSite(), NOW)
    assert res["report"]["sent"] == "ok" and res["report"]["email"].startswith("not configured")
    assert events()[BITWARDEN]["surfaced_at"] is not None


# ------------------------------------------------------------ schedule ---

def test_due_weekdays_after_740_once_per_day():
    p = load_profiles()
    assert not gpr_run.due(at(2026, 11, 5, 12, 30), p)        # 7:30 ET
    assert gpr_run.due(at(2026, 11, 5, 12, 41), p)            # 7:41 ET Thu
    assert not gpr_run.due(at(2026, 11, 7, 14, 0), p)         # Saturday
    with engine.begin() as conn:
        conn.execute(runs.insert().values(job="gpr", started_at=at(2026, 11, 5, 12, 41), status="ok", stats={}))
    assert not gpr_run.due(at(2026, 11, 5, 18, 0), p)
    assert gpr_run.due(at(2026, 11, 6, 13, 0), p)
    off = {"x": {**p["pardo-digital"], "gpr": {**p["pardo-digital"]["gpr"], "enabled": False}}}
    assert not gpr_run.due(at(2026, 11, 6, 13, 0), off)


def test_next_run_skips_weekend():
    c = cfg()
    # Friday after the run -> Monday 7:40 ET
    assert gpr_run.next_run_at(at(2026, 11, 6, 14, 0), c, ran_today=True) == at(2026, 11, 9, 12, 40)
    assert gpr_run.next_run_at(at(2026, 11, 6, 11, 0), c) == at(2026, 11, 6, 12, 40)


def test_disabled_profile_skips():
    p = load_profiles()
    off = {"pardo-digital": {**p["pardo-digital"], "gpr": {"enabled": False}}}
    assert "skipped" in gpr_run.run(off, gc=FakeSite().client(), now=NOW)


# ------------------------------------------------------------ API ---

def test_api_lists_events_prebids_and_system(outbox, monkeypatch):
    from scanner import api as api_mod
    run(FakeSite(), NOW)
    monkeypatch.setattr(gpr_run, "utcnow", lambda: NOW)
    h = {"Authorization": f"Bearer {BOT_TOKEN}"}
    with TestClient(api_mod.app, base_url="https://testserver") as c:
        assert c.get("/gpr/events").status_code == 401
        r = c.get("/gpr/events", headers=h).json()
        assert r["total"] == 5 and r["items"][0]["fit"] is True
        r = c.get("/gpr/events?fit=true", headers=h).json()
        assert {i["esource_number"] for i in r["items"]} == {FIELD_HOUSE, BITWARDEN}
        r = c.get("/gpr/events?prebid=mandatory", headers=h).json()
        assert [i["esource_number"] for i in r["items"]] == [CASHIER] and r["items"][0]["business_days_until"] == 2
        one = c.get(f"/gpr/events/{CASHIER}", headers=h).json()
        assert one["conference"]["comments"] == "Building A - Room 171" and one["nigp"][0]["code"] == "90927"
        assert c.get("/gpr/events/nope", headers=h).status_code == 404
        assert c.get("/gpr/prebids", headers=h).json()["total"] == 1
        sysd = c.get("/system", headers=h).json()
        assert sysd["gpr"]["enabled"] is True and sysd["gpr"]["last_run"]["status"] == "ok"
        assert sysd["gpr"]["open_events"] == 5


def test_digest_line_mentions_mandatory_prebids(outbox):
    run(FakeSite(), NOW)
    line = gpr_run.digest_line(NOW)
    assert line.startswith("GPR: 1 MANDATORY pre-bid conference in the next 3 business days")
    assert "2 open events fit of 5" in line


# ------------------------------------------- webhook: one summary per run ---

def test_default_profile_sends_one_gpr_daily_webhook(outbox):
    profiles = load_profiles()                       # the real profile: gpr.webhook summary
    assert profiles["pardo-digital"]["gpr"]["webhook"] == "summary"
    st = gpr_run.run(profiles, gc=FakeSite().client(), now=NOW)
    hooks = outbox["webhook"]
    assert len(hooks) == 1 and hooks[0]["event"] == "gpr.daily", [h["event"] for h in hooks]
    body = hooks[0]
    c = body["counts"]
    assert c["mandatory_prebids"] == len(body["mandatory_prebids"]) and c["new"] == len(body["new"])
    assert c["mandatory_prebids"] + c["new"] >= 1
    assert body["dashboard_link"].endswith("/app/#/gpr")
    assert st["report"]["webhook"] == {"mode": "summary", "sent": 1, "failed": 0}
    # a second run the same day sends nothing more
    gpr_run.run(load_profiles(), gc=FakeSite().client(), now=NOW)
    assert len(outbox["webhook"]) == 1


def test_gpr_webhook_off_sends_no_webhooks_but_still_emails(outbox):
    st = run(FakeSite(), NOW, webhook="off")
    assert outbox["webhook"] == [] and len(outbox["email"]) == 1
    assert st["report"]["webhook"] == "off"


def test_check_config_rejects_bad_webhook_mode():
    errors, _ = gpr_fit.check_config({"webhook": "every"})
    assert any("gpr.webhook" in e for e in errors)
