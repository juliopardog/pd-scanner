"""Bid tracking part 2: Award watch. SAM's award notice (from the CSV, no SAM call),
then USAspending; it suggests Won or Lost and Julio's own label settles it."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from scanner import award_watch, awards, ingest
from scanner.config import load_profiles
from scanner.db import award_watch as aw_table, engine, opportunities
from test_shared_record import BOT, NOW, OWNER, client, fresh_db, notice, seed  # noqa: F401  (fixtures too)

SUB = {"submitted_on": (date.today() - timedelta(days=40)).isoformat(), "total_price": 48250.5}
OURS = "YC7JJRGHB535"
PROFILE = next(iter(load_profiles().values()))


class FakeUsa(awards.Usa):
    """USAspending with canned search rows and award details (no network)."""

    def __init__(self, rows=(), details=None, fail=None):
        super().__init__(client=object(), spacing=0)
        self.rows, self.details, self.fail, self.calls = list(rows), dict(details or {}), fail, []

    def agency_filter(self, department, subtier):
        return {"type": "awarding", "tier": "toptier", "name": "Department of Veterans Affairs"}

    def post(self, path, body):
        self.requests += 1
        self.calls.append((path, body))
        if self.fail:
            raise self.fail
        assert path == "/search/spending_by_award/"
        return {"results": self.rows}

    def get(self, path):
        self.requests += 1
        self.calls.append((path, None))
        return self.details[path.split("/")[2]]


def usa_row(gid, who="ACME FLOORING LLC"):
    return {"Award ID": gid.split("_")[2], "Recipient Name": who, "Award Amount": 61000.0,
            "generated_internal_id": gid, "Start Date": date.today().isoformat()}


def usa_detail(gid, sol, name="ACME FLOORING LLC", uei="ACMEUEI00001", offers="5"):
    return {"generated_unique_award_id": gid, "piid": gid.split("_")[2], "total_obligation": 61000.0,
            "base_and_all_options": 64000.0, "date_signed": date.today().isoformat(),
            "period_of_performance": {"start_date": date.today().isoformat()},
            "latest_transaction_contract_data": {"solicitation_identifier": sol, "number_of_offers_received": offers},
            "recipient": {"recipient_name": name, "recipient_uei": uei}}


def submitted(client, nid="n1"):
    seed(notice(nid))
    assert client.put(f"/opportunities/{nid}/submitted", headers=OWNER, json=SUB).status_code == 200


def sam_award(nid="n1", awardee="ACME FLOORING LLC, ATLANTA, GA 30303", number="36C24727P0001"):
    """The award notice as the bulk CSV brings it: a new notice id, same solicitation."""
    row = notice(f"{nid}-award", solicitation_number=f"SOL-{nid}", type="Award Notice",
                 posted_at=NOW, award_date=NOW - timedelta(days=2), award_amount="61000.00",
                 awardee=awardee, award_number=number)
    ingest.upsert([row], {"SDVOSBC"})


def test_csv_awardee_and_uei_are_read():
    row = ingest.normalize_csv_row({"NoticeId": "x", "Awardee": "Acme Flooring LLC, UEI: acmeuei00001, Atlanta GA",
                                    "AwardNumber": "36C24727P0001"})
    assert row["awardee"].startswith("Acme Flooring") and row["awardee_uei"] == "ACMEUEI00001"
    assert row["award_number"] == "36C24727P0001"
    api = ingest.normalize_api_row({"noticeId": "y", "award": {"number": "P1", "awardee": {"name": "Z Co",
                                                                                       "ueiSAM": "ZUEI"}}})
    assert (api["awardee"], api["awardee_uei"], api["award_number"]) == ("Z Co", "ZUEI", "P1")


def test_sam_award_notice_is_found_without_any_sam_call(client):
    submitted(client)
    sam_award()
    with engine.connect() as c:
        o = c.execute(select(opportunities).where(opportunities.c.notice_id == "n1")).one()
    assert o.awardee.startswith("ACME") and o.award_number == "36C24727P0001"
    out = award_watch.run(load_profiles(), usa=FakeUsa())
    assert out["checked"] == 1 and out["found"] == 1
    w = client.get("/opportunities/n1/award-watch", headers=OWNER).json()["award_watch"]
    assert (w["state"], w["source"], w["suggestion"], w["amount"]) == ("found", "sam", "lost", 61000.0)
    assert w["award_number"] == "36C24727P0001"
    # the status is untouched until Julio confirms
    assert client.get("/opportunities/n1/brief", headers=OWNER).json()["status"]["status"] == "bid"


def test_usaspending_adds_uei_and_offers_and_suggests_won_on_our_uei(client):
    submitted(client)
    gid = "CONT_AWD_36C24727P0002_3600"
    usa = FakeUsa([usa_row(gid, "PARDO DIGITAL LLC")],
                  {gid: usa_detail(gid, "SOL-n1", name="PARDO DIGITAL LLC", uei=OURS, offers="3")})
    award_watch.run(load_profiles(), usa=usa)
    w = award_watch.get("n1")
    assert (w["state"], w["source"], w["suggestion"], w["offers"], w["winner_uei"]) == \
        ("found", "usaspending", "won", 3, OURS)
    assert w["award_url"].endswith(gid)
    flt = usa.calls[0][1]["filters"]
    assert flt["naics_codes"] == ["238330"] and flt["time_period"][0]["start_date"] <= SUB["submitted_on"]


def test_an_award_for_another_solicitation_is_ignored(client):
    submitted(client)
    gid = "CONT_AWD_36C24727P0003_3600"
    award_watch.run(load_profiles(), usa=FakeUsa([usa_row(gid)], {gid: usa_detail(gid, "SOL-other")}))
    assert award_watch.get("n1")["state"] == "watching"


def test_sam_leads_and_usaspending_fills_the_gaps_by_award_number(client):
    submitted(client)
    sam_award()
    gid = "CONT_AWD_36C24727P0001_3600"
    usa = FakeUsa([usa_row(gid)], {gid: usa_detail(gid, None, offers="7")})
    award_watch.run(load_profiles(), usa=usa)
    w = award_watch.get("n1")
    assert w["source"] == "sam+usaspending" and w["offers"] == 7 and w["winner_uei"] == "ACMEUEI00001"
    assert w["winner"].startswith("ACME FLOORING LLC, ATLANTA")        # SAM's own words lead
    assert usa.calls[0][1]["filters"]["award_ids"] == ["36C24727P0001"]


def test_daily_not_every_scan_and_a_usaspending_outage_keeps_sams_answer(client):
    submitted(client)
    sam_award()
    now = datetime.now(timezone.utc)
    out = award_watch.run(load_profiles(), usa=FakeUsa(fail=RuntimeError("503")), now=now)
    w = award_watch.get("n1")
    assert out["errors"] == 1 and w["state"] == "found" and "503" in w["error"]
    assert award_watch.run(load_profiles(), usa=FakeUsa(), now=now + timedelta(hours=3)) == {"checked": 0}
    assert award_watch.run(load_profiles(), usa=FakeUsa(), now=now + timedelta(hours=21))["checked"] == 1


def test_julios_label_settles_it_and_the_watch_stops(client):
    submitted(client)
    sam_award()
    award_watch.run(load_profiles(), usa=FakeUsa())
    assert client.post("/opportunities/n1/feedback", headers=OWNER, json={"label": "lost"}).status_code == 201
    w = client.get("/opportunities/n1/award-watch", headers=OWNER).json()["award_watch"]
    assert (w["state"], w["suggestion"]) == ("confirmed", "lost")
    assert award_watch.due(datetime.now(timezone.utc) + timedelta(days=2)) == []


def test_not_this_bid_forgets_it_and_keeps_watching(client):
    submitted(client)
    sam_award()
    award_watch.run(load_profiles(), usa=FakeUsa())
    w = client.post("/opportunities/n1/award-watch/dismiss", headers=OWNER).json()["award_watch"]
    assert w["state"] == "watching" and w["winner"] is None
    award_watch.run(load_profiles(), usa=FakeUsa())
    assert award_watch.get("n1")["state"] == "watching"                 # the same award stays dismissed
    client.post("/opportunities/n1/award-watch/stop", headers=OWNER)
    assert award_watch.due(datetime.now(timezone.utc) + timedelta(days=2)) == []


def test_name_decides_when_no_uei():
    assert award_watch.suggest("Pardo Digital, L.L.C., Marietta GA", None, PROFILE)[0] == "won"
    assert award_watch.suggest("Pardo Digital Services Inc", None, PROFILE)[0] == "lost"
    assert award_watch.suggest(None, None, PROFILE)[0] is None
    assert award_watch.suggest("Anyone", OURS.lower(), PROFILE)[0] == "won"


def test_owner_only_and_listed_with_submitted_bids(client, monkeypatch):
    submitted(client)
    sam_award()
    for path in ("/opportunities/n1/award-watch",):
        assert client.get(path, headers=BOT).status_code == 403
    assert client.post("/opportunities/n1/award-watch/check", headers=BOT).status_code == 403
    monkeypatch.setattr(awards, "client_for", lambda cfg: FakeUsa())
    w = client.post("/opportunities/n1/award-watch/check", headers=OWNER).json()["award_watch"]
    assert w["state"] == "found"
    item = client.get("/submitted-bids", headers=OWNER).json()["items"][0]
    assert item["award_watch"]["suggestion"] == "lost"
    seed(notice("n2"))
    assert client.post("/opportunities/n2/award-watch/check", headers=OWNER).status_code == 409


def test_merging_duplicates_moves_the_watch(client):
    from scanner import merge
    submitted(client)
    seed(notice("n2"))
    award_watch.run(load_profiles(), usa=FakeUsa())
    with engine.begin() as c:
        merge._repoint(c, "n1", "n2")
    with engine.connect() as c:
        assert {r.notice_id for r in c.execute(select(aw_table))} == {"n2"}


def test_a_later_check_keeps_what_usaspending_added(client):
    submitted(client)
    sam_award()
    gid = "CONT_AWD_36C24727P0001_3600"
    now = datetime.now(timezone.utc)
    award_watch.run(load_profiles(), usa=FakeUsa([usa_row(gid)], {gid: usa_detail(gid, None, offers="7")}), now=now)
    award_watch.run(load_profiles(), usa=FakeUsa(fail=RuntimeError("503")), now=now + timedelta(days=1))
    w = award_watch.get("n1")
    assert (w["offers"], w["winner_uei"], w["source"]) == (7, "ACMEUEI00001", "sam+usaspending")
    assert w["award_url"].endswith(gid)


def test_the_match_can_sit_past_the_first_few_candidates(client, monkeypatch):
    submitted(client)
    monkeypatch.setattr(award_watch, "MAX_NEW_DETAILS", 2)
    rows = [usa_row(f"CONT_AWD_36C24727P{i:04d}_3600", f"FIRM {i}") for i in range(10, 16)]
    details = {r["generated_internal_id"]: usa_detail(r["generated_internal_id"], "SOL-other") for r in rows}
    hit = rows[-1]["generated_internal_id"]
    details[hit] = usa_detail(hit, "SOL-n1", name="FIRM 15", uei="FIRMUEI00015")
    now = datetime.now(timezone.utc)
    seen = []
    for day in range(3):                       # 2 new details a day; earlier ones come from the cache
        usa = FakeUsa(rows, details)
        award_watch.run(load_profiles(), usa=usa, now=now + timedelta(days=day))
        seen.append(sum(1 for p, _ in usa.calls if p.startswith("/awards/")))
    assert seen == [2, 2, 2] and award_watch.get("n1")["winner"] == "FIRM 15"


def test_running_out_of_requests_leaves_the_rest_due(client):
    submitted(client, "n1")
    submitted(client, "n2")
    now = datetime.now(timezone.utc)
    usa = FakeUsa()
    usa.max_requests = 0

    def capped(path, body):
        raise awards.BudgetExhausted("cap")
    usa.post = capped
    out = award_watch.run(load_profiles(), usa=usa, now=now)
    assert out["checked"] == 0 and "cap" in out["stopped"]
    assert set(award_watch.due(now)) == {"n1", "n2"}


def test_an_award_folded_in_before_the_upgrade_gets_its_awardee_from_the_next_csv(client):
    submitted(client)
    sam_award(awardee=None, number=None)                 # as stored before these columns existed
    sam_award()                                          # the next CSV repeats the same posting
    with engine.connect() as c:
        o = c.execute(select(opportunities).where(opportunities.c.notice_id == "n1")).one()
    assert o.awardee.startswith("ACME") and o.award_number == "36C24727P0001"


def test_a_date_only_award_keeps_its_day():
    d = ingest.parse_dt("2026-11-28")
    assert award_watch._day(d) == "2026-11-28"
    assert award_watch._day(datetime(2026, 11, 28, 3, 30, tzinfo=timezone.utc)) == "2026-11-27"
