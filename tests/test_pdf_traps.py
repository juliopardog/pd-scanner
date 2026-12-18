"""PDF text extraction, trap badges and TD SYNNEX Direct/Shared tiers (scanner/pdf_traps.py).

Pure functions: no database, no network. `now` is always passed explicitly and
dates are built relative to it (clock-safe tests).
"""
from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from pdf_fixtures import make_pdf
from scanner import pdf_traps as P

NOW = datetime.now(timezone.utc).replace(hour=17, minute=0, second=0, microsecond=0)   # noon-ish ET


def _d(days: int) -> str:
    """'December 1, 2026'-style date `days` from NOW (Eastern)."""
    d = (NOW + timedelta(days=days)).astimezone(P.ET)
    return f"{d:%B} {d.day}, {d.year}"


def _num(days: int) -> str:
    d = (NOW + timedelta(days=days)).astimezone(P.ET)
    return f"{d.month:02d}/{d.day:02d}/{d.year}"


def codes(text_or_pages, now=NOW) -> list[str]:
    pages = [text_or_pages] if isinstance(text_or_pages, str) else text_or_pages
    return [f["code"] for f in P.detect_traps(pages, "rfp.pdf", now=now)]


# ------------------------------------------------------------- extraction ---

def test_pypdf_extracts_pages_with_text():
    pdf = make_pdf([["Page one says hello."], ["Page two: Cisco switches."]])
    r = P.extract_pdf_text(pdf)
    assert r["extractor_used"] == "pypdf"
    assert r["page_count"] == 2 and r["pages_extracted"] == 2
    assert "hello" in r["pages"][0] and "Cisco" in r["pages"][1]
    assert "--- Page 2 ---" in r["text"]
    assert r["truncated"] is False and r["error"] is None
    assert r["extracted_chars"] == sum(len(p) for p in r["pages"])


def test_extract_from_path(tmp_path):
    f = tmp_path / "x.pdf"
    f.write_bytes(make_pdf([["From a file on disk."]]))
    assert "file on disk" in P.extract_pdf_text(f)["text"]


def test_max_pages_truncates_and_records_page_count():
    pdf = make_pdf([[f"Page {i} text."] for i in range(1, 6)])
    r = P.extract_pdf_text(pdf, max_pages=2)
    assert r["truncated"] is True
    assert r["page_count"] == 5 and r["pages_extracted"] == 2
    assert "Page 3" not in r["text"]


def test_max_chars_truncates():
    pdf = make_pdf([["A" * 80], ["B" * 80]])
    r = P.extract_pdf_text(pdf, max_chars=100)
    assert r["truncated"] is True
    assert r["extracted_chars"] == 100


@pytest.mark.skipif(not shutil.which("pdftotext"), reason="poppler-utils not installed")
def test_pdftotext_fallback_when_pypdf_raises(monkeypatch):
    def boom(*_a, **_k):
        raise ValueError("pypdf exploded")
    monkeypatch.setattr(P, "_pypdf_pages", boom)
    r = P.extract_pdf_text(make_pdf([["Fallback page one."], ["Fallback page two."]]))
    assert r["extractor_used"] == "pdftotext"
    assert r["pages"][1].startswith("Fallback page two")


@pytest.mark.skipif(not shutil.which("pdftotext"), reason="poppler-utils not installed")
def test_pdftotext_fallback_when_pypdf_returns_empty(monkeypatch):
    monkeypatch.setattr(P, "_pypdf_pages", lambda data, mp: (["", ""], 2))
    r = P.extract_pdf_text(make_pdf([["Real text pypdf missed."], ["More."]]))
    assert r["extractor_used"] == "pdftotext"
    assert "pypdf missed" in r["text"]
    assert r["page_count"] == 2


def test_pdftotext_command_and_form_feed_pages(monkeypatch):
    """Works without poppler installed: subprocess is faked; page breaks are \\f."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return subprocess.CompletedProcess(cmd, 0, stdout=b"one\fA mandatory pre-bid meeting is required.\f", stderr=b"")
    monkeypatch.setattr(P, "_pypdf_pages", lambda *_a: (_ for _ in ()).throw(RuntimeError("no pypdf")))
    monkeypatch.setattr(P.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "pdftotext" else None)
    monkeypatch.setattr(P.subprocess, "run", fake_run)
    r = P.extract_pdf_text(b"%PDF-1.4 not really", max_pages=7)
    assert seen["cmd"][:5] == ["/usr/bin/pdftotext", "-f", "1", "-l", "7"] and seen["cmd"][-1] == "-"
    assert seen["kw"]["shell"] is False and seen["kw"]["timeout"] and seen["kw"]["capture_output"]
    assert r["extractor_used"] == "pdftotext" and r["pages"] == ["one", "A mandatory pre-bid meeting is required."]
    f = P.detect_traps(r["pages"], "faked.pdf", now=NOW)
    assert f[0]["code"] == "mandatory_prebid_upcoming" and f[0]["page_hint"] == 2


def test_unreadable_pdf_never_raises(monkeypatch):
    monkeypatch.setattr(P.shutil, "which", lambda name: None)
    r = P.extract_pdf_text(b"%PDF-1.4\ngarbage that is not a pdf")
    assert r["extractor_used"] == "none" and r["text"] == "" and r["error"]


def test_pdftotext_timeout_is_reported(monkeypatch):
    monkeypatch.setattr(P, "_pypdf_pages", lambda *_a: ([""], 1))
    monkeypatch.setattr(P.shutil, "which", lambda name: "/usr/bin/" + name)

    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(P.subprocess, "run", slow)
    r = P.extract_pdf_text(b"%PDF-1.4", timeout=1)
    assert r["extractor_used"] == "none" and "timed out" in r["error"]


# ------------------------------------------------------------------ traps ---

def test_mandatory_prebid_passed_with_page_hint_and_evidence():
    pages = ["Cover page. Request for Proposal.",
             f"A mandatory pre-bid conference was held on {_d(-10)} at 10:00 AM in Room 4."]
    f = P.detect_traps(pages, "RFP-2027-01.pdf", now=NOW)
    assert len(f) == 1
    t = f[0]
    assert t["code"] == "mandatory_prebid_passed"
    assert t["label"] and t["severity"] == "critical"
    assert t["page_hint"] == 2 and t["source_filename"] == "RFP-2027-01.pdf"
    assert "mandatory pre-bid conference" in t["evidence_snippet"]


def test_mandatory_site_visit_numeric_date_passed():
    assert codes(f"Mandatory site visit: {_num(-3)} 9:00 AM at the Central Office.") == ["mandatory_prebid_passed"]


def test_mandatory_prebid_upcoming_future_and_undated():
    assert codes(f"Attendance at the pre-proposal conference on {_d(9)} is mandatory.") == ["mandatory_prebid_upcoming"]
    assert codes("A mandatory walk-through of the facility will be scheduled.") == ["mandatory_prebid_upcoming"]


def test_mandatory_prebid_today_with_time():
    today = NOW.astimezone(P.ET)
    later = (today + timedelta(hours=2))
    earlier = (today - timedelta(hours=2))
    fmt = lambda t: f"{t:%B} {t.day}, {t.year} at {t:%I}:00 {t:%p}"  # noqa: E731
    if later.date() == today.date():
        assert codes(f"A mandatory site visit is set for {fmt(later)}.") == ["mandatory_prebid_upcoming"]
    if earlier.date() == today.date():
        assert codes(f"A mandatory site visit is set for {fmt(earlier)}.") == ["mandatory_prebid_passed"]
    # a date alone, today: not passed until the day is over
    assert codes(f"A mandatory site visit is set for {_d(0)}.") == ["mandatory_prebid_upcoming"]


def test_prebid_negations_do_not_fire():
    assert codes(f"A non-mandatory pre-bid conference will be held on {_d(-5)}.") == []
    assert codes(f"An optional site visit is offered on {_d(-5)}; attendance is required for questions.") == []
    assert codes(f"The pre-bid conference on {_d(-5)} is not mandatory.") == []
    assert codes("No site visit is required for this solicitation.") == []
    assert codes(f"A voluntary walk-through was held {_d(-2)}.") == []


def test_prebid_date_in_different_sentence_does_not_make_it_passed():
    text = f"A mandatory pre-bid conference will be held at the district office. Questions were due {_d(-20)}."
    assert codes(text) == ["mandatory_prebid_upcoming"]


def test_prebid_upcoming_turns_passed_when_refreshed_later():
    f = P.detect_traps([f"Mandatory pre-bid meeting on {_d(2)}."], "a.pdf", now=NOW)
    assert f[0]["code"] == "mandatory_prebid_upcoming"
    later = P.refresh_prebid(f, NOW + timedelta(days=4))
    assert later[0]["code"] == "mandatory_prebid_passed" and later[0]["severity"] == "critical"


def test_multi_state_coop():
    f = P.detect_traps(["This is a 31-state cooperative contract open to any NASPO member."], "c.pdf", now=NOW)
    assert [x["code"] for x in f] == ["multi_state_coop"]
    assert f[0]["severity"] == "critical" and f[0]["states"] == 31
    for s in ("Award may be used by other agencies through Sourcewell.",
              "Cooperative purchasing is allowed under this agreement.",
              "Vendors on OMNIA Partners contracts may respond.",
              "Pricing must be available through TIPS and BuyBoard.",
              "The E&I contract number must be shown."):
        assert codes(s) == ["multi_state_coop"], s
    assert codes("This is not a cooperative contract.") == []
    assert codes("tips for vendors: read carefully") == []


def test_onsite_install():
    for s in ("The contractor shall provide onsite installation of all access points.",
              "Scope includes structured cabling and rack and stack in the MDF.",
              "Field technicians must be available within four hours.",
              "Turnkey installation at each school is required."):
        assert codes(s) == ["onsite_install"], s


def test_onsite_install_negations():
    assert codes("No onsite installation required.") == []
    assert codes("Drop-ship only, installation not required.") == []
    assert codes("Installation will be by others; deliver to the dock.") == []
    assert codes("Provide 1U rack mount servers with dual power supplies.") == []


def test_performance_bond():
    f = P.detect_traps(["A performance bond equal to 100% of the contract amount is required."], "b.pdf", now=NOW)
    assert [x["code"] for x in f] == ["performance_bond"] and f[0]["severity"] == "high"
    assert codes("Bidders shall submit a 5% bid bond with the proposal.") == ["performance_bond"]
    assert codes("Payment and performance bonds will be required of the successful bidder.") == ["performance_bond"]


def test_bond_negations():
    assert codes("The performance bond is waived for this procurement.") == []
    assert codes("No bid bond required.") == []
    assert codes("Bonds: N/A.") == []
    assert codes("Bonds are not required for this purchase.") == []
    assert codes("Performance Bond: Not applicable.") == []


def test_erate_spin():
    assert codes("The vendor must provide its SPIN and will file FCC Form 471 with USAC.") == ["erate_spin"]
    assert codes("This project is funded through E-Rate (Category 2).") == ["erate_spin"]


def test_erate_negations():
    assert codes("This is not an E-Rate solicitation.") == []
    assert codes("E-Rate: N/A") == []
    assert codes("The district will not seek E-Rate funding for this purchase.") == []
    assert codes("Rotate and spin the dial.") == []           # lowercase "spin" is not SPIN


def test_findings_sorted_by_severity_and_deduped():
    pages = [f"Mandatory pre-bid held {_d(-4)}. A performance bond is required. A performance bond is required.",
             "Onsite installation is required. This is a 50-state cooperative contract."]
    f = P.detect_traps(pages, "all.pdf", now=NOW)
    got = [x["code"] for x in f]
    assert got[0] in ("mandatory_prebid_passed", "multi_state_coop")
    assert got.count("performance_bond") == 1
    assert set(got) == {"mandatory_prebid_passed", "performance_bond", "onsite_install", "multi_state_coop"}
    assert {x["page_hint"] for x in f if x["code"] == "onsite_install"} == {2}


def test_sentence_splitter_keeps_dates_and_abbreviations():
    s = P.sentences("Site visit on Dec. 5, 2026 at 10 a.m. sharp. No. 3 is next. Acme Inc. The end.")
    assert s == ["Site visit on Dec. 5, 2026 at 10 a.m. sharp.", "No. 3 is next.", "Acme Inc.", "The end."]


def test_long_sentence_snippet_is_trimmed():
    s = "Filler words. " + ("lorem ipsum " * 60) + "a performance bond is required " + ("dolor sit " * 60) + "."
    f = P.detect_traps([s.replace(". ", " ")], "x.pdf", now=NOW)
    assert f and len(f[0]["evidence_snippet"]) <= P.SNIPPET_CHARS + 2
    assert "performance bond" in f[0]["evidence_snippet"]


# ---------------------------------------------------------------- brands ---

def test_brand_tiers_direct():
    b = P.match_brands("Provide 40 Dell Latitude laptops, Cisco Catalyst 9300 switches and Verkada cameras.")
    assert b["td_synnex_tier"] == "direct"
    assert {"Dell", "Verkada"} <= set(b["direct_brands"])
    assert "Cisco" in b["shared_brands"]        # line card: CISCO is shared
    assert set(b["matched_brands"]) == set(b["direct_brands"]) | set(b["shared_brands"])


def test_brand_tiers_shared_only():
    b = P.match_brands("Licenses for Splunk Enterprise and Okta Workforce Identity.")
    assert b["td_synnex_tier"] == "shared"
    assert b["direct_brands"] == [] and {"Splunk", "Okta"} <= set(b["shared_brands"])


def test_brand_tiers_none_and_non_linecard():
    b = P.match_brands("Furnish Zebra ZT411 label printers and Bogen paging amplifiers.")
    assert b["td_synnex_tier"] == "none"
    assert b["matched_brands"] == []
    assert any("Zebra" in n for n in b["non_linecard_brands"])
    assert P.match_brands("")["td_synnex_tier"] == "none"


def test_brand_matching_is_conservative():
    b = P.match_brands("The bridge in San Francisco needs a deluxe paint job; 10 HP motor; drop-ship to the APC.")
    assert b["matched_brands"] == []


def test_linecard_channel_drives_tier():
    # Panduit: line card td_synnex (direct). Extreme Networks: line card shared.
    b = P.match_brands("Panduit patch panels and Extreme Networks switches.")
    assert "Panduit" in b["direct_brands"] and "Extreme Networks" in b["shared_brands"]


def _linecard_tier(text):
    from scanner import linecard
    vs = linecard.tag_text({"documents": text}, linecard.matcher())["vendors"]
    assert vs, text
    return linecard.vendor_tier(vs[0])


def test_cisco_and_hpe_keep_the_line_card_shared_tier():
    # Regression: the hard-coded map used to override the line card and report Direct.
    for text, brand in (("Cisco Catalyst 9300 switches", "Cisco"), ("HPE ProLiant DL380 servers", "HPE"),
                        ("Hewlett Packard Enterprise ProLiant servers", "HPE")):
        b = P.match_brands(text)
        assert _linecard_tier(text) == "shared"
        assert b["td_synnex_tier"] == "shared", (text, b)
        assert brand in b["shared_brands"] and brand not in b["direct_brands"]


def test_direct_vendors_report_direct():
    for text, brand in (("Dell Latitude 5450 laptops", "Dell"), ("Fortinet FortiGate 100F firewalls", "Fortinet")):
        b = P.match_brands(text)
        assert _linecard_tier(text) == "direct"
        assert b["td_synnex_tier"] == "direct" and brand in b["direct_brands"]


def test_pdf_naming_cisco_and_hpe_reports_shared():
    pdf = make_pdf([["Request for Quote."], ["Provide Cisco Catalyst 9300 switches and HPE ProLiant servers."]])
    out = P.analyze(P.extract_pdf_text(pdf), "RFQ.pdf", now=NOW)
    assert out["brands"]["td_synnex_tier"] == "shared"
    assert {"Cisco", "HPE"} <= set(out["brands"]["shared_brands"]) and out["brands"]["direct_brands"] == []


def test_line_card_vendor_tier_is_authoritative(monkeypatch):
    from scanner import linecard
    monkeypatch.setattr(linecard, "vendor_tier", lambda v: "shared")
    b = P.match_brands("Dell Latitude laptops.")
    assert b["td_synnex_tier"] == "shared" and "Dell" in b["shared_brands"]


def test_fallback_map_agrees_with_line_card():
    assert P.linecard_tier_for_name("Cisco") == "shared" and P.linecard_tier_for_name("HPE") == "shared"
    assert P.linecard_tier_for_name("Dell") == "direct"
    drift = [(b, t, P.linecard_tier_for_name(b))
             for t, group in (("direct", P.DIRECT_BRANDS), ("shared", P.SHARED_BRANDS)) for b in group
             if P.linecard_tier_for_name(b) not in (None, t)]
    assert drift == [], drift


def test_merge_brands():
    m = P.merge_brands([{"direct_brands": ["Dell"], "shared_brands": ["Okta"], "non_linecard_brands": ["Zebra"]},
                        {"direct_brands": [], "shared_brands": ["Dell", "Zscaler"], "non_linecard_brands": []}])
    assert m["direct_brands"] == ["Dell"] and m["shared_brands"] == ["Okta", "Zscaler"]
    assert m["td_synnex_tier"] == "direct" and m["non_linecard_brands"] == ["Zebra"]


def test_analyze_end_to_end_on_generated_pdf():
    pdf = make_pdf([["Request for Quote 2027-14."],
                    ["The vendor shall provide onsite installation of HP LaserJet printers.",
                     "A bid bond of 5% is required."]])
    ext = P.extract_pdf_text(pdf)
    out = P.analyze(ext, "RFQ.pdf", now=NOW)
    assert {t["code"] for t in out["traps"]} == {"onsite_install", "performance_bond"}
    assert all(t["page_hint"] == 2 and t["source_filename"] == "RFQ.pdf" for t in out["traps"])
    assert out["brands"]["td_synnex_tier"] == "direct" and "HP" in out["brands"]["direct_brands"]


def test_pre_bid_questions_are_not_a_site_visit():
    assert codes(f"Pre-bid questions are required to be submitted by {_d(-3)}.") == []
