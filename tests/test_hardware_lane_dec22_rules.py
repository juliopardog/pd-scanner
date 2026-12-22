"""Dec 22 hardware-lane review, Pass 2 rules: guarded words and PSCs, service
negatives, lane C deadlines, restricted vehicles, deal size, keyword and NAICS
coverage, compliance flags, SF-1449 and Excel cells. Each fails before Dec 22."""
import copy
import io
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

from scanner import documents, gate, jev
from scanner.config import load_profiles
from scanner.scoring import restricted_vehicle, score_notice

NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)


@pytest.fixture
def profile():
    return copy.deepcopy(load_profiles()["pardo-digital"])


def notice(**kw):
    base = {"notice_id": "x", "solicitation_number": "W912-27-Q-0001", "title": "", "description": "",
            "type": "Combined Synopsis/Solicitation", "active": "Yes", "source": "api",
            "set_aside_code": "SDVOSBC", "naics": None, "psc": None, "pop_state": "GA",
            "response_deadline": NOW + timedelta(days=21)}
    return {**base, **kw}


def s(o, p, **kw):
    return score_notice(o, p, NOW, **kw)


def supply_rel(r):
    return [x for x in r["reasons"] if "'switch" in x or "'hp'" in x or "PSC" in x]


# ------------------------------------------------------- 13. guarded words ---

def test_guarded_words_skip_dla_part_titles(profile):
    r = s(notice(title="59--SWITCH,PRESSURE", naics="335313", psc="5930", set_aside_code="SBA"), profile)
    assert r["rejected_by"] == "not_relevant" and not supply_rel(r), r["reasons"]


def test_guarded_words_count_with_an_it_signal(profile):
    r = s(notice(title="Cisco Catalyst 9300 switches", naics="334210"), profile)
    assert "+10 'switches' in title" in r["reasons"] and r["track"] == "resell_supply", r["reasons"]


def test_horsepower_is_not_hp(profile):
    r = s(notice(title="5 HP motor", naics="333996", psc="6105"), profile)
    assert not any("'hp'" in x for x in r["reasons"])


def test_guarded_psc_needs_an_it_word(profile):
    radio = s(notice(title="Radio set", psc="5820"), profile)
    assert not any("PSC 5820" in x for x in radio["reasons"])
    ap = s(notice(title="Wireless access points", psc="5895"), profile)
    assert any("PSC 5895 (with an IT product word)" in x for x in ap["reasons"]), ap["reasons"]


@pytest.mark.parametrize("title,naics", [("Pro AV system", "334310"), ("Docking stations", "334118"),
                                         ("Network switches", "334210"), ("Chromebooks", None)])
def test_new_hardware_coverage(profile, title, naics):
    r = s(notice(title=title, naics=naics, set_aside_code=None,
                 description="Deliver the items listed."), profile)
    assert r["rejected_by"] is None and r["track"] == "resell_supply", r["reasons"]


# -------------------------------------------------- 9. service negatives ---

def test_support_words_do_not_cost_a_product_buy(profile):
    r = s(notice(title="Dell laptops", naics="334111",
                 description="Purchase of 40 new Dell laptops. Technical support per the warranty."), profile)
    assert not any(x.startswith("-10 'technical support'") for x in r["reasons"])
    assert any("'technical support' not counted" in x for x in r["reasons"]), r["reasons"]


def test_maintenance_services_are_not_a_strong_resale_match(profile):
    """Review 3.4: 'Hardware Maintenance Support; HP & Dell Server Platforms' was emailed at 67."""
    kw = dict(title="Hardware Maintenance Support; HP & Dell Server Platforms", type="Sources Sought",
              naics="811210", description="Provide maintenance support for HP and Dell servers.")
    r = s(notice(**kw), profile)
    assert r["bucket"] != "interested", (r["score"], r["reasons"])


# ----------------------------------------------------- 9. lane C deadlines ---

@pytest.mark.parametrize("days,penalty", [(4, False), (6.5, False), (1.5, True)])
def test_lane_c_tight_deadline_only_under_two_days(profile, days, penalty):
    r = s(notice(title="Dell laptops", naics="334111", response_deadline=NOW + timedelta(days=days)), profile)
    assert r["lane"] == "C"
    assert any("tight deadline" in x for x in r["reasons"]) == penalty


def test_other_lanes_keep_the_seven_day_penalty(profile):
    r = s(notice(title="Cloud migration services", naics="541512",
                 response_deadline=NOW + timedelta(days=5)), profile)
    assert r["lane"] == "B" and any("tight deadline" in x for x in r["reasons"])


# ------------------------------------------------- 10. restricted vehicles ---

@pytest.mark.parametrize("text", [
    "Only NASA SEWP V contract holders may submit a quote.",
    "This RFQ is issued under GSA MAS via eBuy.",
    "Limited to CIO-CS contract holders.",
])
def test_holders_only_vehicle_rejects_a_bid(profile, text):
    r = s(notice(title="Dell laptops", naics="334111", description=text), profile)
    assert r["rejected_by"] == "restricted_vehicle", r["reasons"]


@pytest.mark.parametrize("text", [
    "This RFQ is open to all small businesses, GSA schedule holders and non-holders alike.",
    "Eligible vendors need not be GSA schedule holders.",
])
def test_vehicle_said_not_to_limit_is_not_a_reject(profile, text):
    r = s(notice(title="Dell laptops", naics="334111", description=text), profile)
    assert r["rejected_by"] is None and "RESTRICTED_VEHICLE" in r["flags"], r["reasons"]


def test_vehicle_mention_is_a_flag(profile):
    r = s(notice(title="Dell laptops", naics="334111", description="Prices must not exceed the GSA schedule."),
          profile)
    assert r["rejected_by"] is None and "RESTRICTED_VEHICLE" in r["flags"]


def test_vehicle_on_capture_and_held(profile):
    cap = s(notice(title="Dell laptops", naics="334111", type="Sources Sought",
                   description="Only SEWP V contract holders may respond."), profile)
    assert cap["rejected_by"] is None and "RESTRICTED_VEHICLE" in cap["flags"]
    profile["intake"]["restricted_vehicles"]["held"] = ["sewp"]
    assert restricted_vehicle("x", "only sewp v contract holders may respond.", profile) is None


# ----------------------------------------------------- 12. winnability ---

def test_deal_size_sweet_spot_and_big_deals(profile):
    base = dict(title="Dell laptops", naics="334111", description="Deliver laptops.")
    mid = s(notice(**base, estimated_value=12000), profile)
    assert any("deal size $12,000 fits" in x for x in mid["reasons"]), mid["reasons"]
    big = s(notice(**base, estimated_value=400000), profile)
    assert "BIG_DEAL" in big["flags"] and big["bucket"] != "not_useful"


def test_quantity_and_delivery_window(profile):
    r = s(notice(title="Dell laptops", naics="334111",
                 description="Quantity: 24. Delivery within 45 days ARO."), profile)
    assert any("small quantity (24)" in x for x in r["reasons"])
    assert any("delivery window 45 days" in x for x in r["reasons"])
    fast = s(notice(title="Dell laptops", naics="334111", description="Deliver 5 days after receipt of order."),
             profile)
    assert "FAST_DELIVERY" in fast["flags"]
    each = s(notice(title="Dell laptops", naics="334111", description="Provide 3 each annual inspections."), profile)
    assert not any("small quantity" in x for x in each["reasons"])


# ---------------------------------------------- 14. compliance flags (gate) ---

def test_hardware_compliance_flags(profile):
    cfg = profile["document_gate"]
    text = ("FAR 52.225-5 Trade Agreements applies. 52.204-25 Section 889 applies. Brand name or equal; "
            "salient characteristics below. New, factory sealed only; no refurbished or gray market items.")
    g = gate.evaluate({"title": "Laptops", "description": text, "naics": "334111", "psc": "7021",
                       "type": "Solicitation", "response_deadline": None}, "", cfg, "bid", "C", NOW)
    assert {"TAA", "SECTION_889", "BRAND_NAME_OR_EQUAL", "NEW_ONLY"} <= set(g["flags"]), g["flags"]


# --------------------------------------------- 16. SF-1449 and Excel cells ---

def test_sf1449_is_read():
    assert not documents.SKIP_NAME.search("SF1449 Solicitation 36C24727Q0150.pdf")
    assert documents.SKIP_NAME.search("Wage Determination 2015-4281.pdf")


def _xlsx(rows):
    strings = sorted({c for r in rows for c in r if isinstance(c, str)})
    sst = "".join(f"<si><t>{x}</t></si>" for x in strings)
    def cell(c):
        if isinstance(c, str):
            return f'<c t="s"><v>{strings.index(c)}</v></c>'
        return f"<c><v>{c}</v></c>"
    sheet = "".join(f"<row>{''.join(cell(c) for c in r)}</row>" for r in rows)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/sharedStrings.xml", f"<sst>{sst}</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet><sheetData>{sheet}</sheetData></worksheet>")
    return buf.getvalue()


def test_excel_cells_keep_numbers_and_rows():
    text = documents.extract_text(_xlsx([["CLIN", "Item", "Qty"], ["0001", "Dell Latitude 5550", 40],
                                         ["0002", "Docking station WD22TB4", 40]]), "xlsx")
    assert "Dell Latitude 5550 | 40" in text and "Docking station WD22TB4 | 40" in text, text


def test_line_item_schedule_is_read_before_the_sow():
    names = ["Statement of Work.pdf", "Attachment 2 Price Schedule.xlsx", "Amendment 0001.pdf", "Instructions.pdf"]
    ranked = sorted(names, key=jev._excerpt_rank)
    assert ranked[:3] == ["Amendment 0001.pdf", "Attachment 2 Price Schedule.xlsx", "Statement of Work.pdf"]


# ------------------------------------------------------------- GPR words ---

def test_gpr_words_cover_paging_and_chromebooks(profile):
    kws = profile["gpr"]["fit"]["keywords"]
    assert {"intercom", "paging", "chromebook", "barcode"} <= set(kws)


def test_long_price_sheet_leaves_room_for_the_sow():
    assert jev.SCHEDULE_CHARS < jev.DOC_CHARS_TOTAL // 2
