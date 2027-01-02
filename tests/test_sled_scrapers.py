"""Offline public listing fixtures and board integration."""
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from scanner import db
from scanner.cli import main
from scanner.sled.listings import SCRAPERS
from scanner.sled.runner import sync

NOW = datetime(2026, 10, 1, tzinfo=timezone.utc)
FIXTURES = Path(__file__).parent / "fixtures" / "sled"
PAGES = {
    "NC": """<table><tr><th>Solicitation #</th><th>Solicitation Name</th><th>Department</th>
    <th>Bid Opening Date</th></tr><tr><td><a href="/bid/1">NC-100</a></td><td>Dell laptops E-rate</td>
    <td>Wake Schools</td><td>11/12/2026 2:00 PM</td></tr>
    <tr><td>NC-200</td><td>Milk</td><td>Wake Schools</td><td></td></tr></table>""",
    "FL": json.dumps({"advertisements": [
        dict(advertisementId="FL-123", advertisementTitle="Cloud hosting", agencyName="City of Miami",
             endDate="2026-12-03T12:00:00Z", url="javascript:alert(1)", nigpCodes=["20811"]),
        dict(advertisementId="fl /123", advertisementTitle="Software", agencyName="City of Miami")]}),
    "PA": """<table><tr><td>Solicitation #</td><td>Types</td><td>Solicitation Title</td>
    <td>Agency</td><td>Solicitation Due Date</td></tr><tr><td>6100067115</td><td>IFB</td>
    <td>Carpet replacement</td><td>Corrections</td><td>12/01/2026</td></tr></table>""",
    "VA": """<table><tr><th>Solicitation</th><th>Title</th><th>Agency</th><th>Closing Date &amp; Time</th>
    </tr><tr><td>IFB-1001</td><td>Audio visual equipment</td><td>Richmond</td>
    <td>12/02/2026 10:00 AM ET</td></tr></table>""",
}


@pytest.fixture
def offline(monkeypatch):
    db.metadata.drop_all(db.engine)
    db.metadata.create_all(db.engine)
    db.sled_sync_runs.drop(db.engine)
    db.ensure_schema()
    pages = PAGES.copy()

    def get(url, **options):
        assert options["timeout"] and options["headers"]["User-Agent"] and options["headers"]["Accept"]
        page = next(pages[s] for s, scraper in SCRAPERS.items() if url == scraper.url)
        if isinstance(page, Exception):
            raise page
        return httpx.Response(page if isinstance(page, int) else 200, text=str(page),
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    # Never start a real browser, even if this machine has one. Tests that render replace this.
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("A test tried to run a browser"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("A test tried to run a browser"))
    return pages


def rows(table):
    with db.engine.connect() as conn:
        return conn.execute(select(table)).all()


@pytest.mark.parametrize("state", PAGES)
def test_parse(state):
    event = SCRAPERS[state].parse_listing(PAGES[state])[0]
    assert event["response_deadline"].tzinfo
    assert event["department"] and event["title"] and event["solicitation_number"]
    if state == "NC":
        assert event["link"] == "https://evp.nc.gov/bid/1"
        assert event["response_deadline"].hour == 19
    if state == "FL":
        assert not event["link"]


def test_pa_layout_tables_are_not_failed_listings(offline):
    layout = "<table><tr><td>Search</td></tr><tr><td>Help</td></tr></table>"
    offline["PA"] = layout + PAGES["PA"] + layout
    result = sync("pa", now=NOW)
    assert result["status"] == "ok"
    assert result["fetched"] == result["inserted"] == 1
    offline["PA"] = layout
    assert sync("pa", now=NOW)["status"] == "failed"


NC_SHELL = '<script src="/xrm-adx/js/radcaptcha.js" type="text/javascript"></script>'
NC_RESULTS = """<table><tr>
    <th>Solicitation Number<span>. sort descending</span></th>
    <th>Project Title. sort descending</th><th>Description. sort descending</th>
    <th>Opening Date. sort descending</th><th>Posted Date . sort descending</th>
    <th>Status. sort descending</th><th>Department. sort descending</th></tr>
    <tr><td>NC-123</td><td>Dell laptops</td><td>New computers</td>
    <td>1/21/2027 2:00 PM</td><td>12/23/2026</td><td>Open</td><td>Test City</td></tr></table>"""


def test_nc_rendered_headers_and_no_browser(offline, monkeypatch):
    from types import SimpleNamespace
    from scanner.sled import listings

    offline["NC"] = NC_SHELL
    monkeypatch.setattr(listings.shutil, "which", lambda name: None)
    run, = sync("nc", now=NOW)["states"]
    assert run["status"] == "failed" and "no browser" in run["error"]
    monkeypatch.setattr(listings.shutil, "which", lambda name: "/browser")
    monkeypatch.setattr(listings.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=NC_SHELL + NC_RESULTS))
    event, = SCRAPERS["NC"].fetch_listings()
    assert event["solicitation_number"] == "NC-123" and event["title"] == "Dell laptops"
    assert event["department"] == "Test City"
    assert event["response_deadline"] == datetime(2027, 1, 21, 19, tzinfo=timezone.utc)
    assert event["posted_at"].date().isoformat() == "2026-12-23"


def fake_pager(monkeypatch, later):
    """Stand in for the DevTools browser. `later` holds pages 2, 3, ...; an exception is raised."""
    from contextlib import contextmanager
    from scanner.sled import listings

    asked = []

    class Pager:
        def go_to(self, number):
            asked.append(number)
            page = later[number - 2] if number - 2 < len(later) else None
            if isinstance(page, BaseException):
                raise page
            return page

    @contextmanager
    def open_pager(browser, url, agent, deadline):
        assert browser == "/usr/bin/chromium-headless-shell" and url == SCRAPERS["NC"].url
        yield Pager()

    monkeypatch.setattr(listings, "open_pager", open_pager)
    return asked


@pytest.fixture
def nc_pages(offline, monkeypatch):
    """NC's recorded page 1 comes from the first render. Returns pages 1 and 2."""
    from types import SimpleNamespace
    from scanner.sled import listings

    first, second = ((FIXTURES / name).read_text(encoding="utf-8")
                     for name in ("nc_evp_rendered.html", "nc_evp_rendered_page2.html"))
    offline["NC"] = (FIXTURES / "nc_evp_shell.html").read_text(encoding="utf-8")
    monkeypatch.setattr(listings.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(listings.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=first))
    return first, second


def nc_numbers():
    return [e["solicitation_number"] for e in SCRAPERS["NC"].fetch_listings()]


def page_numbers(body):
    return [e["solicitation_number"] for e in SCRAPERS["NC"].parse_listing(body)]


def nc_page(number):
    return NC_RESULTS.replace("NC-123", f"NC-{number}")


def test_nc_merges_pages_in_order(nc_pages, monkeypatch):
    first, second = nc_pages
    # Page 3 repeats one listing from page 2, as happens when a bid is posted mid-scan.
    repeated = page_numbers(second)[-1]
    asked = fake_pager(monkeypatch, [second, nc_page("9").replace("NC-9", repeated), nc_page("10")])
    numbers = nc_numbers()
    assert numbers == page_numbers(first) + page_numbers(second) + ["NC-10"]
    assert len(numbers) == len(set(numbers)) == 21
    assert asked == [2, 3, 4, 5]  # page 5 does not exist


def test_nc_stops_when_a_page_repeats(nc_pages, monkeypatch):
    first, second = nc_pages
    asked = fake_pager(monkeypatch, [second, second, nc_page("never")])
    assert nc_numbers() == page_numbers(first) + page_numbers(second)
    assert asked == [2, 3]


def test_nc_page_cap(nc_pages, monkeypatch):
    from scanner.sled import listings

    asked = fake_pager(monkeypatch, [nc_page(n) for n in range(2, 100)])
    monkeypatch.setattr(listings, "MAX_PAGES", 4)
    assert nc_numbers() == page_numbers(nc_pages[0]) + ["NC-2", "NC-3", "NC-4"]
    assert asked == [2, 3, 4]


@pytest.mark.parametrize("failure", [ConnectionError("gone"), OSError("no browser"), "<p>no table</p>",
                                     "<div>Access denied</div>" + NC_RESULTS])
def test_nc_paging_failure_returns_page_one(nc_pages, monkeypatch, failure):
    first, second = nc_pages
    fake_pager(monkeypatch, [second, failure])
    assert nc_numbers() == page_numbers(first)
    assert sync("nc", now=NOW)["status"] == "ok"


def test_nc_browser_that_will_not_start_returns_page_one(nc_pages, monkeypatch):
    def popen(*args, **kwargs):
        raise OSError("cannot start")

    monkeypatch.setattr(subprocess, "Popen", popen)
    assert nc_numbers() == page_numbers(nc_pages[0])


def test_nc_out_of_time_keeps_complete_pages(nc_pages, monkeypatch):
    first, second = nc_pages
    fake_pager(monkeypatch, [second, TimeoutError()])
    assert nc_numbers() == page_numbers(first) + page_numbers(second)


@pytest.mark.parametrize("state", ["FL", "PA", "VA"])
def test_other_states_do_not_page(offline, monkeypatch, state):
    from types import SimpleNamespace
    from scanner.sled import listings

    pager = '<div class="view-pagination"><li><a class="entity-pager-next-link" data-page="2">2</a></li></div>'
    offline[state] = "<script src='app.js'></script>"
    monkeypatch.setattr(listings.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(listings.subprocess, "run",
                        lambda *a, **kw: SimpleNamespace(stdout=PAGES["PA"] + pager))
    monkeypatch.setattr(listings, "open_pager", lambda *a, **kw: pytest.fail("Only NC pages"))
    assert [e["solicitation_number"] for e in SCRAPERS[state].fetch_listings()] == ["6100067115"]


def test_open_pager_always_stops_the_browser(monkeypatch):
    from scanner.sled import browser

    commands, stopped = [], []
    process = object()

    def popen(command, **kwargs):
        commands.append(command)
        assert kwargs["start_new_session"]  # so its helpers can be stopped with it
        return process

    def no_port(*args):
        raise TimeoutError

    monkeypatch.setattr(browser.subprocess, "Popen", popen)
    monkeypatch.setattr(browser, "_devtools_url", no_port)
    monkeypatch.setattr(browser, "_stop", stopped.append)
    with pytest.raises(TimeoutError):
        with browser.open_pager("/browser", "https://example.test/", "agent", 0):
            pass
    command, = commands
    assert "--remote-debugging-port=0" in command and "--disable-dev-shm-usage" in command
    assert not [arg for arg in command if "sandbox" in arg]
    assert stopped == [process]


def test_devtools_reads_split_and_large_messages(monkeypatch):
    import socket
    import struct
    import time
    from scanner.sled import browser

    ours, theirs = socket.socketpair()
    monkeypatch.setattr(browser.socket, "create_connection", lambda *a, **kw: ours)
    value = "x" * 70_000
    event = b'{"method":"Ignored"}'
    reply = json.dumps({"id": 1, "result": {"result": {"value": value}}}).encode()
    frames = (bytes([0x81, len(event)]) + event + bytes([0x89, 2]) + b"hi"
              + bytes([0x01, 126]) + struct.pack("!H", 300) + reply[:300]
              + bytes([0x80, 127]) + struct.pack("!Q", len(reply) - 300) + reply[300:])

    import threading
    answer = threading.Thread(target=theirs.sendall, daemon=True,
                              args=(b"HTTP/1.1 101 Switching Protocols\r\n\r\n" + frames,))
    answer.start()
    devtools = browser.DevTools("ws://127.0.0.1:1/devtools/page/1", time.monotonic() + 10)
    assert devtools.evaluate("1") == value
    answer.join(5)
    devtools.close()
    theirs.close()


def test_devtools_stops_at_the_deadline():
    from scanner.sled import browser

    with pytest.raises(TimeoutError):
        browser.DevTools("ws://127.0.0.1:1/x", 0)


def test_nc_recorded_page_uses_headless_shell(offline, monkeypatch):
    from types import SimpleNamespace
    from scanner.sled import listings

    offline["NC"] = (FIXTURES / "nc_evp_shell.html").read_text(encoding="utf-8")
    rendered = (FIXTURES / "nc_evp_rendered.html").read_text(encoding="utf-8")
    commands = []

    def render(command, **kwargs):
        commands.append(command)
        assert kwargs["timeout"] and kwargs["check"]
        return SimpleNamespace(stdout=rendered)

    monkeypatch.setattr(listings.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(listings.subprocess, "run", render)
    fake_pager(monkeypatch, [])
    events = SCRAPERS["NC"].fetch_listings()
    command, = commands
    assert command[0] == "/usr/bin/chromium-headless-shell"
    assert command[-2:] == ["--dump-dom", SCRAPERS["NC"].url]
    assert any(arg.startswith("--user-data-dir=") for arg in command)
    assert not [arg for arg in command if "sandbox" in arg]
    assert [(e["solicitation_number"], e["title"]) for e in events] == [
        ("Doc2510945454", "12-001303 Aircraft and Firefighting Rescue Preventative Maintenance"),
        ("602BC-2026-2", "INVITATION TO REBID Bertie County 911 Communications New Facility"),
        ("299-297-49", "RFQ: Highway 87 Water Transmission Main U.S. Army Corps of Engineers "
                       "Grant Project ID No. 502650"),
        ("SCO-SCO-26-31363-01A", "North Carolina Department of Transportation"),
        ("68-26808-PQB", "UNC Charlotte"),
        ("68-26453-CB", "UNC Pembroke"),
        ("487-VCW DER Phase II Rebid", "Valerie C. Woodard Center Deep Energy Retrofit Phase II"),
        ("Doc2514813718", "12-001305 Firefighter Turnout Gear"),
        ("1010001", "PTRWA Regional Wastewater and Biosolids Evaluation"),
        ("274-ES-FO-FY27-BuffaloeRoadAquaticCenterHVAC", "Buffaloe Road Aquatic Center HVAC Renovation"),
    ]
    assert all(e["response_deadline"] and e["department"] for e in events)


@pytest.mark.parametrize("source,installed,expected", [
    ("nc_evp", {"chromium-headless-shell", "chromium", "google-chrome"}, "chromium-headless-shell"),
    ("nc_evp", {"chromium", "google-chrome"}, "chromium"),
    ("nc_evp", {"google-chrome"}, "google-chrome"),
    ("nc_evp", set(), None),
    # The worker image's browser is for NC; other states keep their old lookup.
    ("fl_vip", {"chromium-headless-shell"}, None),
    ("va_eva", {"chromium-headless-shell"}, None),
    ("va_eva", {"chromium-headless-shell", "chromium", "google-chrome"}, "chromium"),
])
def test_browser_preference(monkeypatch, source, installed, expected):
    from scanner.sled import listings

    monkeypatch.setattr(listings.shutil, "which", lambda name: name if name in installed else None)
    assert listings._browser(source) == expected


@pytest.mark.parametrize("block", ["<div>Access denied</div>",'<input name="captcha">', "Not a robot"])
def test_nc_library_does_not_hide_challenge(offline, monkeypatch, block):
    from scanner.sled import listings

    offline["NC"] = NC_SHELL + block
    monkeypatch.setattr(listings.shutil, "which", lambda name: "/browser")
    monkeypatch.setattr(listings.subprocess, "run", lambda *a, **kw: pytest.fail("Blocked page"))
    assert sync("nc", now=NOW)["status"] == "failed"


def test_nc_block_after_render_does_not_import_rows(offline, monkeypatch):
    from types import SimpleNamespace
    from scanner.sled import listings

    offline["NC"] = NC_SHELL
    monkeypatch.setattr(listings.shutil, "which", lambda name: "/browser")
    blocked = SimpleNamespace(stdout=NC_SHELL + "<div>Access denied</div>" + NC_RESULTS)
    monkeypatch.setattr(listings.subprocess, "run", lambda *a, **kw: blocked)
    assert sync("nc", now=NOW)["status"] == "failed"
    assert not rows(db.opportunities)


def test_fl_service_redirect_is_not_a_listing(offline, monkeypatch):
    url = "https://www.dms.myflorida.com/notice/mfmp_service_updates_agency_customers?private=1"
    response = httpx.Response(200, text=PAGES["FL"], request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: response)
    run, = sync("fl", now=NOW)["states"]
    assert run["status"] == "failed" and "service updates" in run["error"]
    assert "private" not in run["error"] and not rows(db.opportunities)


def test_board(offline):
    result = sync(now=NOW)
    assert result["status"] == "ok", result["states"]
    assert (result["inserted"], result["unchanged"], result["skipped"]) == (4, 1, 1)
    assert sync(now=NOW)["unchanged"] == 5
    leads = {r.pop_state: r for r in rows(db.opportunities)}
    assert len(rows(db.opportunities)) == len(rows(db.scores)) == 4
    assert rows(db.score_history)
    assert len(rows(db.notice_linecard_tags)) == 4
    for state, scraper in SCRAPERS.items():
        assert leads[state].source == scraper.source
        raw = json.loads(leads[state].raw_json)
        assert raw["lanes"] and "title" in raw["untrusted_fields"]
    assert leads["FL"].naics == "541511"
    raw = json.loads(leads["NC"].raw_json)
    assert raw["traps"] and raw["linecard"]["vendors"]


@pytest.mark.parametrize("decision", ["bid", "no_bid"])
def test_email_fill(offline, decision):
    with db.engine.begin() as conn:
        conn.execute(db.opportunities.insert().values(
            notice_id="keep", source="portal_email", ingest_portal="fl_mfmp",
            solicitation_number="fl_123", department="City of Miami", title="Original", version=4))
        conn.execute(db.feedback.insert().values(notice_id="keep", profile_id="pardo-digital",
                     label=decision, author="julio", created_at=NOW))
        conn.execute(db.scores.insert().values(notice_id="keep", profile_id="pardo-digital",
                     score=13, bucket="maybe", reasons=[], flags=[], scored_at=NOW,
                     profile_hash="locked", notice_version=4))
    assert sync("fl", now=NOW)["updated"] == 1
    lead, = rows(db.opportunities)
    assert lead.title == "Original" and lead.response_deadline and lead.version == 4
    assert lead.source == "portal_email" and lead.notice_id == "keep"
    assert rows(db.feedback)[0].label == decision
    assert rows(db.scores)[0].score == 13
    assert not rows(db.score_history)


@pytest.mark.parametrize("failure", [403, 503, httpx.ReadTimeout("timeout"), httpx.ConnectError("down"),
                                     "<html>Access denied</html>"])
def test_failure(offline, failure):
    offline["NC"] = failure
    result = sync(now=NOW)
    assert result["status"] == "partial" and result["inserted"] == 3
    runs = rows(db.sled_sync_runs)
    assert len(runs) == 4
    failed, = [r for r in runs if r.status == "failed"]
    assert failed.state == "NC" and failed.error and failed.finished_at


@pytest.mark.parametrize("args", [["scan-sled"], ["scan-sled", "--state", "nc"],
                                  ["scan-nc-evp"], ["scan-fl-vip"], ["scan-pa-emarketplace"], ["scan-va-eva"]])
def test_command(offline, args, capsys):
    main(args)
    result = json.loads(capsys.readouterr().out)
    assert len(result["states"]) == (4 if args == ["scan-sled"] else 1)


def test_scrape_then_email_and_distinct_issuers(offline):
    from scanner.portal_email import parse_email
    from scanner.portal_email_api import _save

    data = json.loads(offline["FL"])
    data["advertisements"][1]["agencyName"] = "Orlando"
    offline["FL"] = json.dumps(data)
    assert sync("fl", now=NOW)["inserted"] == 2
    mail = parse_email(portal_hint="fl_mfmp", text_body="Advertisement # FL-123\nAgency: City of Miami")
    with db.engine.begin() as conn:
        result = _save(conn, mail, "tester")
    assert result["notice_id"] == next(r.notice_id for r in rows(db.opportunities)
                                        if r.department == "City of Miami")
    assert len(rows(db.opportunities)) == 2


def test_partial_and_disappearing_listing(offline):
    data = json.loads(offline["FL"])
    data["advertisements"].append({"advertisementTitle": "Missing number"})
    offline["FL"] = json.dumps(data)
    result = sync("fl", now=NOW)
    assert result["status"] == "partial" and result["inserted"] == 1
    before = rows(db.opportunities)
    offline["FL"] = '{"advertisements":[]}'
    assert sync("fl", now=NOW)["status"] == "failed"
    assert rows(db.opportunities) == before


def test_nigp_and_profile_exclusion(offline):
    offline["FL"] = json.dumps([
        dict(number="10001", title="District equipment", nigp=["20600"]),
        dict(number="10002", title="Hydrovac truck", nigp=["20600"]),
    ])
    assert sync("fl", now=NOW)["inserted"] == 1
    assert rows(db.opportunities)[0].naics == "334111"


def test_dynamic_listing_and_block(offline, monkeypatch):
    from types import SimpleNamespace
    from scanner.sled import listings

    calls = []

    def render(command, **kwargs):
        calls.append(command[-1])
        assert kwargs["timeout"] and "--headless" in command
        return SimpleNamespace(stdout=PAGES["NC"])

    monkeypatch.setattr(listings.shutil, "which", lambda name: "/browser")
    monkeypatch.setattr(listings.subprocess, "run", render)
    offline["NC"] = "<script src='app.js'></script>"
    assert sync("nc", now=NOW)["inserted"] == 1
    offline["NC"] = "<script></script>Verify you're not a robot"
    assert sync("nc", now=NOW)["status"] == "failed"
    assert calls == [SCRAPERS["NC"].url]


def test_missing_score_on_existing_version(offline):
    with db.engine.begin() as conn:
        conn.execute(db.opportunities.insert().values(
            notice_id="prior", source="nc_evp", solicitation_number="NC_100",
            department="Wake Schools", version=7, response_deadline=NOW, type="Solicitation",
            base_type="Solicitation", active="Yes", raw_json='{"prior":true}'))
    assert sync("nc", now=NOW)["updated"] == 1
    assert rows(db.opportunities)[0].raw_json == '{"prior":true}'
    assert rows(db.scores)[0].notice_version == 7
