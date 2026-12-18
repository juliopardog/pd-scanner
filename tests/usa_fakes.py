"""A routed fake of USAspending.gov for the award-intel tests (no network).

Response shapes follow the real API (checked against api.usaspending.gov):
spending_by_award rows, GET /awards/<generated id>/ detail, spending_by_category
recipient rows with page_metadata.hasNext, POST /subawards/ rows (no UEI), and
spending_by_award at spending_level=subawards rows.
"""
from datetime import date, datetime, timedelta, timezone

from scanner import awards, ingest, scoring
from scanner.config import load_profiles

NOW = datetime.now(timezone.utc)
TODAY = NOW.date()
SOON = (TODAY + timedelta(days=60)).isoformat()
VA = "Department of Veterans Affairs"


def raw(pid, who, amount, end, desc, sub=VA, naics="238330", psc="Z2DA", uei=None, start="2023-01-10", signed=None):
    """One spending_by_award row. "Base Obligation Date" = the date the base award
    was signed (defaults to a few days before the start)."""
    signed = signed or (date.fromisoformat(start) - timedelta(days=5)).isoformat()
    return {"Award ID": pid, "Recipient Name": who, "Award Amount": amount, "Start Date": start, "End Date": end,
            "Base Obligation Date": signed,
            "Awarding Agency": sub, "Awarding Sub Agency": sub, "Description": desc,
            "NAICS": {"code": naics, "description": "X"}, "PSC": {"code": psc}, "Place of Performance State Code": "GA",
            "recipient_id": f"{who[:4]}-id", "Recipient UEI": uei, "generated_internal_id": f"CONT_AWD_{pid}_3600"}


INCUMBENT = raw("36C24723C0011", "PEACH FLOORS LLC", 180000.0, SOON,
                "Flooring replacement Building 10 Atlanta VAMC carpet vinyl", uei="PEACHUEI0001")
OFFICE_ROWS = [INCUMBENT, raw("36C24722P0412", "GEORGIA TILE INC", 42000.0, "2022-09-01", "VCT strip and wax",
                              start="2022-03-01")]
SIMILAR_ROWS = [raw(f"W912{i:02d}23C00{i:02d}", f"FIRM {i}", 10000.0 * (i + 1), "2024-06-01", "carpet install",
                    sub="Department of the Army") for i in range(4)]


def detail(gid, *, name="PEACH FLOORS LLC", uei="PEACHUEI0001", potential_end=None, naics="238330",
           solicitation=None, subaward_count=2, cats=("Small Business", "Service Disabled Veteran Owned Business",
                                                      "Veteran Owned Business")):
    pe = potential_end or (TODAY + timedelta(days=300)).isoformat()
    return {
        "id": 1, "generated_unique_award_id": gid, "piid": gid.split("_")[2], "category": "contract",
        "type": "D", "description": "FLOORING REPLACEMENT BUILDING 10", "total_obligation": 180000.0,
        "base_exercised_options": 180000.0, "base_and_all_options": 240000.0, "subaward_count": subaward_count,
        "total_subaward_amount": 50000.0, "date_signed": "2023-01-10",
        "latest_transaction_contract_data": {
            "solicitation_identifier": solicitation, "number_of_offers_received": "4",
            "extent_competed_description": "FULL AND OPEN COMPETITION AFTER EXCLUSION OF SOURCES",
            "type_set_aside_description": "SERVICE DISABLED VETERAN OWNED SMALL BUSINESS SET-ASIDE",
            "naics": naics, "product_or_service_code": "Z2DA"},
        "awarding_agency": {"toptier_agency": {"name": VA}, "subtier_agency": {"name": VA},
                            "office_agency_name": "NETWORK CONTRACT OFFICE 7 (36C247)"},
        "period_of_performance": {"start_date": "2023-01-10", "end_date": SOON,
                                  "potential_end_date": f"{pe} 00:00:00"},
        "recipient": {"recipient_name": name, "recipient_uei": uei, "business_categories": list(cats)},
    }


def recip(name, rid, uei=None, amount=1000.0):
    return {"name": name, "recipient_id": rid, "uei": uei, "amount": amount, "code": None}


TOP = [recip("PEACH FLOORS LLC", "peach-C", "PEACHUEI0001", 900000.0), recip("BIG FLOORS INC", "big-C", "BIGUEI", 500000.0),
       recip("LARGE CO", "large-C", None, 300000.0), recip("MYSTERY LLC", "myst-C", None, 100000.0)]
TYPE_LISTS = {   # recipient_type_names -> (results, hasNext)
    "service_disabled_veteran_owned_business": ([TOP[0]], False),    # complete: BIG is not SDVOSB here
    "veteran_owned_business": ([TOP[0]], True),                      # incomplete: absent = unknown
    "small_business": ([TOP[0], TOP[1]], False),
    "other_than_small_business": ([TOP[1], TOP[2]], False),          # BIG in both -> mixed -> unknown
}
SUBS = [{"id": 1, "subaward_number": "SUB-1", "description": "Carpet tiles supply", "action_date": "2024-02-01",
         "amount": 30000.0, "recipient_name": "ATLANTA CARPET SUPPLY"},
        {"id": 2, "subaward_number": "SUB-2", "description": "Install labor", "action_date": "2024-03-01",
         "amount": 20000.0, "recipient_name": "GA INSTALLERS LLC"}]


def sub_row(sub_id, sub, amt, prime_pid, prime, sub_uei=None, day="2025-01-15"):
    return {"internal_id": sub_id, "Sub-Award ID": sub_id, "Sub-Awardee Name": sub, "Sub-Award Amount": amt,
            "Sub-Award Date": day, "Sub-Award Description": "flooring", "Prime Award ID": prime_pid,
            "Prime Recipient Name": prime, "prime_award_generated_internal_id": f"CONT_AWD_{prime_pid}_3600",
            "Sub-Recipient UEI": sub_uei, "Prime Award Recipient UEI": "PRIMEUEI"}


SCOPE_SUBS = [sub_row("S1", "TILE PARTNER LLC", 50000.0, "36C24723C0011", "PEACH FLOORS LLC", "TILEUEI"),
              sub_row("S2", "NO UEI SUB INC", 10000.0, "36C24723C0011", "PEACH FLOORS LLC", None),
              sub_row("S3", "OTHER SUB", 90000.0, "W91299C0001", "ARMY PRIME CORP", "OTHUEI")]


class Router(awards.Usa):
    """Fake USAspending. `calls` = every (method, path, body); handlers can be
    replaced per test (set to an Exception instance to raise it)."""

    def __init__(self, **over):
        super().__init__(client=object(), spacing=0)
        self.calls = []
        self.details = {INCUMBENT["generated_internal_id"]: detail(INCUMBENT["generated_internal_id"])}
        self.subawards = {INCUMBENT["generated_internal_id"]: SUBS}
        self.scope_subs = SCOPE_SUBS
        self.sweep_rows = []
        self.fail = dict(over)          # path fragment -> Exception

    def _cap(self):
        if self.max_requests is not None and self.requests >= self.max_requests:
            raise awards.BudgetExhausted("cap")    # the real client's check (awards.Usa._send)

    def _maybe_fail(self, path, body=None):
        for frag, exc in self.fail.items():
            if frag in path or (body is not None and frag in str(body)):
                raise exc

    def post(self, path, body):
        self._cap()
        self.requests += 1
        self.calls.append(("POST", path, body))
        self._maybe_fail(path, body)
        f = body.get("filters", {})
        if path == "/search/spending_by_award/":
            if body.get("spending_level") == "subawards" or body.get("subawards"):
                return {"results": self.scope_subs, "page_metadata": {"hasNext": False}}
            if body.get("sort") == "End Date":
                return {"results": self.sweep_rows, "page_metadata": {"hasNext": False}}
            return {"results": OFFICE_ROWS if f.get("keywords") else SIMILAR_ROWS}
        if path == "/search/spending_by_award_count/":
            return {"results": {"contracts": 2 if f.get("recipient_type_names") else 4}}
        if path == "/search/spending_by_category/recipient/":
            t = f.get("recipient_type_names")
            if t:
                rows, more = TYPE_LISTS[t[0]]
                return {"results": rows, "page_metadata": {"hasNext": more}}
            return {"results": TOP, "page_metadata": {"hasNext": False}}
        if path == "/subawards/":
            return {"results": self.subawards.get(body["award_id"], []), "page_metadata": {"hasNext": False}}
        raise AssertionError(f"unexpected POST {path}")

    def get(self, path):
        self._cap()
        self.requests += 1
        self.calls.append(("GET", path, None))
        self._maybe_fail(path)
        if path.startswith("/awards/"):
            gid = path.split("/")[2]
            if gid in self.details:
                return self.details[gid]
            raise RuntimeError(f"404 {gid}")
        raise AssertionError(f"unexpected GET {path}")

    def paths(self, frag=""):
        return [c for c in self.calls if frag in c[1]]


def preset_agencies():
    awards.Usa._toptier = {"department of veterans affairs": VA, "department of defense": "Department of Defense"}


def notice(nid="a1", **kw):
    row = {
        "notice_id": nid, "solicitation_number": "36C24726Q0123", "title": "Flooring Replacement Building 10 Atlanta VAMC",
        "department": "VETERANS AFFAIRS, DEPARTMENT OF", "subtier": "VETERANS AFFAIRS, DEPARTMENT OF",
        "office": "247-NETWORK CONTRACT OFFICE 7", "posted_at": NOW - timedelta(days=1),
        "type": "Solicitation", "base_type": "Solicitation", "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB",
        "response_deadline": NOW + timedelta(days=20), "naics": "238330", "psc": "Z2DA",
        "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None, "office_state": "GA", "active": "Yes",
        "contact_name": None, "contact_email": None, "contact_phone": None,
        "link": f"https://sam.gov/opp/{nid}/view", "description": "Replace carpet with LVT. See attached.",
        "source": "bulk_csv",
    }
    row.update(kw)
    return row


def seed(*rows):
    ingest.upsert([dict(r) for r in rows], {"SDVOSBC", "SBA"})
    scoring.score_all(load_profiles())


def today_fixed() -> date:
    return date(2026, 12, 13)
