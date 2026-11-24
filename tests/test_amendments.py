"""An amended solicitation keeps the opportunity we already have.

SAM.gov posts an amendment as a new notice id. The scanner must attach that
posting to the existing solicitation (same number and agency), keep the old
history, and alert as an amendment — not as a second brand-new opportunity.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import insert, select, text, update

from scanner import documents, ingest, notify, scoring
from scanner.config import load_profiles
from scanner.db import (
    document_checks, engine, feedback, jev_assessments, metadata, notice_aliases,
    notifications, opportunities, opportunity_versions, scores,
)

NOW = datetime.now(timezone.utc)
SOL = "1305M327Q0043"
ORIG = "orig-notice"
AMEND = "6bf29d637e6540638f65accf02d62d46"
ALLOWED = {"SDVOSBC", "SBA"}


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


def notice(nid=ORIG, **kw):
    row = {
        "notice_id": nid, "solicitation_number": SOL,
        "title": "Replace carpet in the NOAA building",
        "department": "COMMERCE, DEPARTMENT OF", "subtier": "NOAA", "office": "Eastern Region",
        "posted_at": NOW - timedelta(days=10), "type": "Solicitation", "base_type": "Solicitation",
        "set_aside_code": "SDVOSBC", "set_aside": "SDVOSB",
        "response_deadline": NOW + timedelta(days=20),
        "naics": "238330", "psc": "Z2DA", "pop_city": "Atlanta", "pop_state": "GA", "pop_zip": None,
        "office_state": "GA", "active": "Yes", "contact_name": None, "contact_email": None,
        "contact_phone": None, "link": f"https://sam.gov/opp/{nid}/view",
        "description": "Remove carpet and install carpet tile.", "source": "bulk_csv",
    }
    row.update(kw)
    return row


def _profiles():
    profiles = load_profiles()
    profiles["pardo-digital"]["notify"]["email"]["enabled"] = False
    return profiles


def _alert(monkeypatch):
    sent = []
    monkeypatch.setattr(notify.settings, "webhook_url", "https://bots.example.test/hook")
    monkeypatch.setattr(notify, "send_webhook", lambda body: sent.append(body) or (True, "HTTP 204"))
    return sent


def _one():
    with engine.connect() as conn:
        rows = conn.execute(select(opportunities)).all()
    assert len(rows) == 1, [r.notice_id for r in rows]
    return rows[0]


def test_new_notice_id_maps_to_existing_solicitation():
    from scanner.db import as_utc
    ingest.upsert([notice()], ALLOWED)
    before = _one().first_seen_at
    ingest.upsert([notice(
        AMEND, solicitation_number="1305M327-Q0043",
        department="DEPT OF COMMERCE",
        posted_at=NOW - timedelta(days=1),
        response_deadline=NOW + timedelta(days=40),
        description="Amendment 0001: revised carpet quantities.",
        link=f"https://sam.gov/opp/{AMEND}/view",
    )], ALLOWED)

    row = _one()
    assert row.notice_id == ORIG
    assert row.sam_notice_id == AMEND
    assert row.version == 2
    assert row.alert_version == 2
    assert "revised carpet" in row.description
    assert as_utc(row.response_deadline) > NOW + timedelta(days=30)
    assert as_utc(row.first_seen_at) == as_utc(before)
    with engine.connect() as conn:
        alias = conn.execute(select(notice_aliases.c.notice_id)
                             .where(notice_aliases.c.sam_notice_id == AMEND)).scalar()
        snap = conn.execute(select(opportunity_versions)).one()
    assert alias == ORIG
    assert snap.notice_id == ORIG and snap.version == 1
    assert snap.snapshot["description"].startswith("Remove carpet")


def test_amendment_alert_is_labeled_and_not_a_new_opportunity(monkeypatch):
    sent = _alert(monkeypatch)
    profiles = _profiles()
    ingest.upsert([notice()], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)
    assert len(sent) == 1 and sent[0]["event"] == "opportunity.match"
    assert sent[0]["alert_label"] is None

    ingest.upsert([notice(
        AMEND, posted_at=NOW - timedelta(days=1),
        response_deadline=NOW + timedelta(days=40),
        description="Amendment 0001.",
        link=f"https://sam.gov/opp/{AMEND}/view",
    )], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)

    assert len(sent) == 2
    body = sent[1]
    assert body["event"] == "opportunity.updated"
    assert body["alert_label"] == f"Amendment to {SOL}"
    assert body["notice_id"] == ORIG
    assert body["sam_notice_id"] == AMEND
    assert body["solicitation_number"] == SOL
    assert body["title"] == "Replace carpet in the NOAA building"
    with engine.connect() as conn:
        kinds = [r.kind for r in conn.execute(select(notifications.c.kind).order_by(notifications.c.id))]
    assert kinds == ["new", "updated"]


def test_description_only_edit_does_not_realert(monkeypatch):
    sent = _alert(monkeypatch)
    profiles = _profiles()
    ingest.upsert([notice()], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)

    ingest.upsert([notice(description="Remove carpet and install carpet tile. See attached Q&A.")], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)

    row = _one()
    assert row.version == 2 and row.alert_version == 1
    assert "Q&A" in row.description
    assert len(sent) == 1

    ingest.upsert([notice(
        AMEND, posted_at=NOW - timedelta(days=1),
        description="Remove carpet and install carpet tile. Question 2 answered.",
        link=f"https://sam.gov/opp/{AMEND}/view",
    )], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)
    assert _one().notice_id == ORIG
    assert _one().sam_notice_id == AMEND
    assert len(sent) == 1


def test_rescore_does_not_refire_new_alert_until_first_threshold_cross(monkeypatch):
    sent = _alert(monkeypatch)
    profiles = _profiles()
    ingest.upsert([notice()], ALLOWED)
    scoring.score_all(profiles)
    with engine.begin() as conn:
        conn.execute(update(scores).values(score=10, bucket="not_useful"))
    notify.run(profiles)
    assert sent == []

    # Same notice version: a rescore (Jev, profile, documents) pushes it over
    # the line for the first time. That one alert is allowed.
    with engine.begin() as conn:
        conn.execute(update(scores).values(score=80, bucket="interested"))
    notify.run(profiles)
    assert len(sent) == 1 and sent[0]["event"] == "opportunity.match"

    # A later rescore of an already-alerted opportunity must not send "new" again.
    with engine.begin() as conn:
        conn.execute(update(scores).values(score=91, bucket="interested"))
    scoring.score_all(profiles)
    notify.run(profiles)
    assert len(sent) == 1
    with engine.connect() as conn:
        assert conn.execute(select(notifications.c.kind)).scalar() == "new"


def test_older_posting_does_not_overwrite_a_newer_one():
    ingest.upsert([notice(
        AMEND, posted_at=NOW - timedelta(days=1),
        response_deadline=NOW + timedelta(days=40),
        description="Amendment 0001.",
    )], ALLOWED)
    ingest.upsert([notice(posted_at=NOW - timedelta(days=10))], ALLOWED)
    row = _one()
    assert row.notice_id == AMEND
    assert "Amendment 0001" in row.description
    assert row.version == 1
    with engine.connect() as conn:
        assert conn.execute(select(notice_aliases.c.notice_id)
                            .where(notice_aliases.c.sam_notice_id == ORIG)).scalar() == AMEND


def test_material_means_due_date_set_aside_or_value_not_description():
    from scanner.identity import material_changed
    base = {
        "title": "Replace carpet", "type": "Solicitation", "set_aside_code": "SDVOSBC",
        "response_deadline": NOW + timedelta(days=20), "naics": "238330", "psc": "Z2DA",
        "pop_state": "GA", "pop_city": "Atlanta", "active": "Yes", "award_amount": None,
        "description": "Install carpet tile.",
    }
    assert not material_changed(base, {**base, "description": "Install carpet tile. Q&A attached."})
    assert material_changed(base, {**base, "response_deadline": NOW + timedelta(days=40)})
    assert material_changed(base, {**base, "set_aside_code": "SBA"})
    assert material_changed(base, {**base, "award_amount": "250000"})


def test_different_agency_stays_a_separate_opportunity():
    ingest.upsert([notice()], ALLOWED)
    ingest.upsert([notice("other", department="VETERANS AFFAIRS, DEPARTMENT OF",
                          solicitation_number=SOL)], ALLOWED)
    with engine.connect() as conn:
        ids = {r.notice_id for r in conn.execute(select(opportunities.c.notice_id))}
    assert ids == {ORIG, "other"}


def test_placeholder_solicitation_number_is_not_merged():
    ingest.upsert([notice(solicitation_number="N/A")], ALLOWED)
    ingest.upsert([notice("second", solicitation_number="NONE")], ALLOWED)
    with engine.connect() as conn:
        assert len(conn.execute(select(opportunities.c.notice_id)).all()) == 2


def test_backfill_merges_existing_duplicates_without_realerting(monkeypatch):
    sent = _alert(monkeypatch)
    profiles = _profiles()
    older = notice()
    newer = notice(AMEND, posted_at=NOW - timedelta(days=1),
                   response_deadline=NOW + timedelta(days=35),
                   description="Amendment 0001.",
                   link=f"https://sam.gov/opp/{AMEND}/view")
    with engine.begin() as conn:
        for row, seen in ((older, NOW - timedelta(days=9)), (newer, NOW - timedelta(days=1))):
            conn.execute(insert(opportunities).values(
                **row, content_hash=ingest.content_hash(row), version=1, alert_version=1,
                sam_notice_id=row["notice_id"], first_seen_at=seen, updated_at=seen))
        conn.execute(insert(feedback).values(
            notice_id=ORIG, profile_id="pardo-digital", label="interested", author="julio"))
        conn.execute(insert(notifications).values(
            notice_id=AMEND, profile_id="pardo-digital", channel="webhook", kind="new",
            notice_version=1, status="sent", detail="HTTP 204", sent_at=NOW - timedelta(days=1)))
        conn.execute(insert(scores).values(
            notice_id=ORIG, profile_id="pardo-digital", score=70, bucket="not_useful",
            rejected_by="duplicate", notice_version=1, profile_hash="x", reasons=["dup"]))
        conn.execute(insert(scores).values(
            notice_id=AMEND, profile_id="pardo-digital", score=80, bucket="interested",
            notice_version=1, profile_hash="x", reasons=["ok"]))

    from scanner.merge import merge_duplicate_solicitations
    stats = merge_duplicate_solicitations()
    assert stats["removed"] == 1

    row = _one()
    assert row.notice_id == ORIG
    assert row.sam_notice_id == AMEND
    assert "Amendment 0001" in row.description
    with engine.connect() as conn:
        assert conn.execute(select(feedback.c.notice_id)).scalar() == ORIG
        assert conn.execute(select(notice_aliases.c.notice_id)
                            .where(notice_aliases.c.sam_notice_id == AMEND)).scalar() == ORIG
        notes = conn.execute(select(notifications.c.notice_id, notifications.c.status)).all()
    assert {n.notice_id for n in notes} == {ORIG}

    scoring.score_all(profiles)
    notify.run(profiles)
    assert sent == []
    with engine.connect() as conn:
        kept = conn.execute(select(scores.c.bucket, scores.c.rejected_by)).one()
    assert kept.bucket == "interested" and kept.rejected_by is None


def test_award_amount_change_is_material(monkeypatch):
    sent = _alert(monkeypatch)
    profiles = _profiles()
    first = ingest.normalize_csv_row({
        "NoticeId": ORIG, "Sol#": SOL, "Title": "Replace carpet in the NOAA building",
        "Department/Ind.Agency": "COMMERCE, DEPARTMENT OF", "PostedDate": "2026-11-01",
        "Type": "Solicitation", "BaseType": "Solicitation", "SetASideCode": "SDVOSBC",
        "SetASide": "SDVOSB", "ResponseDeadLine": "2026-12-20", "NaicsCode": "238330",
        "PopCity": "Atlanta", "PopState": "GA", "Active": "Yes",
        "Description": "Remove carpet and install carpet tile.", "Award$": "",
    })
    assert first["award_amount"] is None
    second = ingest.normalize_csv_row({
        "NoticeId": ORIG, "Sol#": SOL, "Title": "Replace carpet in the NOAA building",
        "Department/Ind.Agency": "COMMERCE, DEPARTMENT OF", "PostedDate": "2026-11-01",
        "Type": "Solicitation", "BaseType": "Solicitation", "SetASideCode": "SDVOSBC",
        "SetASide": "SDVOSB", "ResponseDeadLine": "2026-12-20", "NaicsCode": "238330",
        "PopCity": "Atlanta", "PopState": "GA", "Active": "Yes",
        "Description": "Remove carpet and install carpet tile.", "Award$": "$250,000.00",
    })
    assert second["award_amount"] == "250000"
    ingest.upsert([first], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)
    ingest.upsert([second], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)
    assert _one().award_amount == "250000"
    assert _one().alert_version == 2
    assert sent[-1]["alert_label"] == f"Amendment to {SOL}"
    assert sent[-1]["award_amount"] == "250000"


def test_documents_are_fetched_for_the_latest_sam_notice(monkeypatch):
    ingest.upsert([notice()], ALLOWED)
    ingest.upsert([notice(AMEND, posted_at=NOW - timedelta(days=1),
                          response_deadline=NOW + timedelta(days=30))], ALLOWED)
    scoring.score_all(load_profiles())
    seen = []
    monkeypatch.setattr(documents, "PAUSE_SECONDS", 0)
    monkeypatch.setattr(documents, "list_resources", lambda _c, nid: seen.append(nid) or [])
    documents.run(load_profiles())
    assert seen == [AMEND]


def test_api_resolves_amendment_notice_id():
    from fastapi.testclient import TestClient

    from scanner import api as api_mod
    ingest.upsert([notice()], ALLOWED)
    ingest.upsert([notice(AMEND, posted_at=NOW - timedelta(days=1),
                          response_deadline=NOW + timedelta(days=30),
                          description="Amendment 0001.")], ALLOWED)
    with TestClient(api_mod.app) as client:
        r = client.get(f"/opportunities/{AMEND}", headers={"Authorization": "Bearer test-bot-token-123"})
        assert r.status_code == 200
        body = r.json()["opportunity"]
        assert body["notice_id"] == ORIG and body["sam_notice_id"] == AMEND
        posted = client.post(f"/opportunities/{AMEND}/feedback",
                             json={"label": "bid"},
                             headers={"Authorization": "Bearer test-bot-token-123"})
        assert posted.status_code == 201
    with engine.connect() as conn:
        assert conn.execute(select(feedback.c.notice_id)).scalar() == ORIG


def test_schema_upgrade_adds_columns_and_merges(monkeypatch):
    sent = _alert(monkeypatch)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_opportunities_sam_notice_id"))
        conn.execute(text("ALTER TABLE opportunities DROP COLUMN sam_notice_id"))
        conn.execute(text("ALTER TABLE opportunities DROP COLUMN award_amount"))
        conn.execute(text("ALTER TABLE opportunities DROP COLUMN alert_version"))
        conn.execute(text(
            "INSERT INTO opportunities (notice_id, solicitation_number, department, title, "
            "description, set_aside_code, active, version, content_hash, posted_at, first_seen_at) "
            "VALUES (:id, :sol, :dept, 'Carpet', :desc, 'SDVOSBC', 'Yes', 1, :h, :posted, :seen)"
        ), [
            {"id": ORIG, "sol": SOL, "dept": "COMMERCE, DEPARTMENT OF",
             "desc": "Original scope", "h": "aaa", "posted": NOW - timedelta(days=10),
             "seen": NOW - timedelta(days=9)},
            {"id": AMEND, "sol": SOL, "dept": "DEPT OF COMMERCE",
             "desc": "Amendment 0001", "h": "bbb", "posted": NOW - timedelta(days=1),
             "seen": NOW - timedelta(days=1)},
        ])
        conn.execute(text(
            "INSERT INTO notifications (notice_id, profile_id, channel, kind, notice_version, status, detail, sent_at) "
            "VALUES (:id, 'pardo-digital', 'webhook', 'new', 1, 'sent', 'HTTP 204', :at)"
        ), {"id": AMEND, "at": NOW - timedelta(days=1)})

    from scanner.db import ensure_schema
    from scanner.merge import merge_duplicate_solicitations
    ensure_schema()
    merge_duplicate_solicitations()
    row = _one()
    assert row.sam_notice_id == AMEND
    assert row.alert_version is not None
    assert "Amendment 0001" in row.description
    notify.run(_profiles())
    # The amendment was already alerted before the upgrade, so nothing new goes out.
    assert sent == []


def test_equal_posted_dates_do_not_flip_or_realert_on_reingest(monkeypatch):
    sent = _alert(monkeypatch)
    profiles = _profiles()
    posted = NOW - timedelta(days=2)
    low = notice("aaa-low", posted_at=posted, response_deadline=NOW + timedelta(days=21))
    high = notice("zzz-high", posted_at=posted, response_deadline=NOW + timedelta(days=40))
    ingest.upsert([low, high], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)
    row = _one()
    assert row.sam_notice_id == "zzz-high"
    assert as_utc_deadline(row) > NOW + timedelta(days=30)
    version, alert, sent_once = row.version, row.alert_version, len(sent)

    ingest.upsert([high, low], ALLOWED)
    ingest.upsert([low, high], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)
    again = _one()
    assert again.sam_notice_id == "zzz-high"
    assert again.version == version and again.alert_version == alert
    assert len(sent) == sent_once


def as_utc_deadline(row):
    from scanner.db import as_utc
    return as_utc(row.response_deadline)


def test_first_qualifying_amendment_alerts_as_a_new_match(monkeypatch):
    sent = _alert(monkeypatch)
    profiles = _profiles()
    ingest.upsert([notice(pop_state="TX", pop_city="Austin", office_state="TX",
                          description="Install carpet tile in Austin, Texas.")], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)
    assert sent == []
    ingest.upsert([notice(
        AMEND, posted_at=NOW - timedelta(days=1),
        pop_state="GA", pop_city="Atlanta", office_state="GA",
        description="Install carpet tile in Atlanta, Georgia.",
        response_deadline=NOW + timedelta(days=30),
    )], ALLOWED)
    scoring.score_all(profiles)
    notify.run(profiles)
    assert len(sent) == 1
    assert sent[0]["event"] == "opportunity.match" and sent[0]["alert_label"] is None
    with engine.connect() as conn:
        assert conn.execute(select(notifications.c.kind)).scalar() == "new"


def test_merged_alert_counter_skips_versions_already_used(monkeypatch):
    sent = _alert(monkeypatch)
    profiles = _profiles()
    older = notice(posted_at=NOW - timedelta(days=10))
    newer = notice("mmm-amend", posted_at=NOW - timedelta(days=1),
                   response_deadline=NOW + timedelta(days=35), description="Amendment 0001.")
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            **older, content_hash=ingest.content_hash(older), version=1, alert_version=1,
            sam_notice_id=ORIG, first_seen_at=NOW - timedelta(days=9), updated_at=NOW - timedelta(days=9)))
        conn.execute(insert(opportunities).values(
            **newer, content_hash=ingest.content_hash(newer), version=5, alert_version=5,
            sam_notice_id="mmm-amend", first_seen_at=NOW - timedelta(days=1),
            updated_at=NOW - timedelta(days=1)))
        for ver in (1, 3, 5):
            conn.execute(insert(notifications).values(
                notice_id="mmm-amend", profile_id="pardo-digital", channel="webhook", kind="updated",
                notice_version=ver, status="sent", detail="HTTP 204",
                sent_at=NOW - timedelta(days=1)))
    from scanner.merge import merge_duplicate_solicitations
    merge_duplicate_solicitations()
    assert _one().alert_version >= 5

    ingest.upsert([notice(
        "zzz-later", posted_at=NOW, response_deadline=NOW + timedelta(days=50),
        description="Amendment 0002.",
    )], ALLOWED)
    row = _one()
    assert row.alert_version > 5
    scoring.score_all(profiles)
    notify.run(profiles)
    assert len(sent) == 1 and sent[0]["alert_label"] == f"Amendment to {SOL}"


def test_merge_drops_a_transferred_document_check_when_content_stays():
    kept = notice(posted_at=NOW - timedelta(days=1))
    older = notice("older-dup", posted_at=NOW - timedelta(days=8))
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            **kept, content_hash=ingest.content_hash(kept), version=1, alert_version=1,
            sam_notice_id=ORIG, first_seen_at=NOW - timedelta(days=12), updated_at=NOW - timedelta(days=1)))
        conn.execute(insert(opportunities).values(
            **older, content_hash=ingest.content_hash(older), version=1, alert_version=1,
            sam_notice_id="older-dup", first_seen_at=NOW - timedelta(days=2),
            updated_at=NOW - timedelta(days=8)))
        conn.execute(insert(document_checks).values(
            notice_id="older-dup", notice_version=1, status="ok", files=1, chars=500))
        conn.execute(insert(jev_assessments).values(
            notice_id="older-dup", profile_id="pardo-digital", notice_version=1,
            doc_chars=500, fit=80, it_remote=0.1, line="flooring"))
    from scanner.merge import merge_duplicate_solicitations
    merge_duplicate_solicitations()
    with engine.connect() as conn:
        check = conn.execute(select(document_checks)).one()
        jev = conn.execute(select(jev_assessments)).all()
    assert check.notice_id == ORIG and check.notice_version == 0
    assert jev == []


def test_alias_survives_a_corrected_solicitation_number():
    ingest.upsert([notice()], ALLOWED)
    ingest.upsert([notice(AMEND, posted_at=NOW - timedelta(days=1), description="Amendment 0001.")], ALLOWED)
    ingest.upsert([notice(
        AMEND, solicitation_number="CORRECTED-SOL-99999", posted_at=NOW - timedelta(days=1),
        description="Amendment 0001.",
    )], ALLOWED)
    row = _one()
    assert row.notice_id == ORIG
    assert row.solicitation_number == "CORRECTED-SOL-99999"
    with engine.connect() as conn:
        assert conn.execute(select(notice_aliases.c.notice_id)
                            .where(notice_aliases.c.sam_notice_id == AMEND)).scalar() == ORIG


def test_award_amount_is_kept_in_the_version_diff():
    ingest.upsert([notice(award_amount="100000")], ALLOWED)
    ingest.upsert([notice(award_amount="250000")], ALLOWED)
    with engine.connect() as conn:
        snap = conn.execute(select(opportunity_versions)).one()
        opp = dict(conn.execute(select(opportunities)).one()._mapping)
        from scanner.api import _versions
        versions = _versions(conn, opp)
    assert snap.snapshot["award_amount"] == "100000"
    assert any(c["field"] == "award_amount" and c["from"] == "100000" and c["to"] == "250000"
               for c in versions[0]["changes"])
