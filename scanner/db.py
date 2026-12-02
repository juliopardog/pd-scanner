"""Database schema (SQLAlchemy Core). SQLite locally, Postgres in production —
only SCANNER_DATABASE_URL changes."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON, Column, DateTime, Float, ForeignKey, Integer, MetaData, String, Table,
    Text, UniqueConstraint, create_engine, event,
)

from .config import settings

metadata = MetaData()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# One row per solicitation we are tracking (latest content). The primary key is
# the first SAM notice id we stored, so feedback and alerts stay attached when
# SAM publishes an amendment under a new notice id. That later id is
# `sam_notice_id` (and a row in notice_aliases). `version` increments on any
# content change. `alert_version` increments only for a material change
# (due date, set-aside, award value, place of performance, ...); a
# description-only edit does not.
opportunities = Table(
    "opportunities", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("sam_notice_id", String(64), index=True),
    Column("solicitation_number", String(128), index=True),
    Column("title", Text),
    Column("department", String(255)),
    Column("subtier", String(255)),
    Column("office", String(255)),
    Column("posted_at", DateTime(timezone=True), index=True),
    Column("type", String(64)),
    Column("base_type", String(64)),
    Column("set_aside_code", String(16), index=True),
    Column("set_aside", String(128)),
    Column("response_deadline", DateTime(timezone=True), index=True),
    Column("naics", String(8), index=True),
    Column("psc", String(8)),
    Column("pop_city", String(128)),
    Column("pop_state", String(8), index=True),
    Column("pop_zip", String(16)),
    Column("office_state", String(8)),
    Column("active", String(8)),
    Column("contact_name", String(255)),
    Column("contact_email", String(255)),
    Column("contact_phone", String(64)),
    Column("link", Text),
    Column("description", Text),
    Column("source", String(16)),           # bulk_csv | api
    Column("content_hash", String(64)),
    Column("award_amount", String(32)),    # SAM Award$; empty until an award is posted
    Column("version", Integer, default=1),
    Column("alert_version", Integer, default=1),
    Column("first_seen_at", DateTime(timezone=True), default=utcnow),
    Column("updated_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Other SAM notice ids that are the same solicitation (amendments, reposts).
notice_aliases = Table(
    "notice_aliases", metadata,
    Column("sam_notice_id", String(64), primary_key=True),
    Column("notice_id", String(64), nullable=False, index=True),
)

# Score of one notice for one profile. Recomputed whenever the notice or the
# profile changes, so tuning the YAML re-sorts history too.
scores = Table(
    "scores", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), index=True),
    Column("profile_id", String(64), index=True),
    Column("score", Float, index=True),
    Column("bucket", String(16), index=True),       # interested | maybe | not_useful
    Column("track", String(32)),
    Column("resolved_state", String(8)),
    Column("location_basis", String(32)),           # pop | text | office | remote | unknown
    Column("reasons", JSON),                        # ["+20 set-aside SDVOSBC", ...]
    Column("rejected_by", String(64)),              # hard filter name, or null
    Column("notice_version", Integer),
    Column("profile_hash", String(64)),
    Column("scored_at", DateTime(timezone=True), default=utcnow),
    UniqueConstraint("notice_id", "profile_id", name="uq_score"),
)

# Human or bot judgement. This is the training signal for tuning the profile.
feedback = Table(
    "feedback", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), index=True),
    Column("profile_id", String(64), index=True),
    Column("label", String(32)),        # interested|not_interested|bid|no_bid|won|lost
    Column("note", Text),
    Column("author", String(64)),       # token name, e.g. "grok-analyst" or "julio"
    Column("created_at", DateTime(timezone=True), default=utcnow),
)

# Free-form analysis a bot attaches to a notice (summary, risks, fit, next steps).
annotations = Table(
    "annotations", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), index=True),
    Column("profile_id", String(64), index=True),
    Column("author", String(64)),
    Column("kind", String(32)),         # summary | fit_assessment | risk | action_items | other
    Column("fit_score", Float, nullable=True),
    Column("body", Text),
    Column("data", JSON, nullable=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
)

# Profile changes suggested by bots; a human reviews and edits the YAML.
proposals = Table(
    "proposals", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("profile_id", String(64), index=True),
    Column("author", String(64)),
    Column("summary", Text),
    Column("change", JSON),             # e.g. {"tracks.cloud_it.negative_keywords.dental": 30}
    Column("evidence", JSON, nullable=True),   # notice ids that motivated it
    Column("status", String(16), default="pending"),  # pending|accepted|rejected
    Column("created_at", DateTime(timezone=True), default=utcnow),
)

notifications = Table(
    "notifications", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("profile_id", String(64), index=True),
    Column("channel", String(16)),      # email | webhook | digest
    Column("kind", String(16)),         # new | updated | digest
    Column("notice_version", Integer),
    Column("status", String(16)),       # sent | failed | skipped
    Column("detail", Text),
    Column("sent_at", DateTime(timezone=True), default=utcnow),
    UniqueConstraint("notice_id", "profile_id", "channel", "notice_version", name="uq_notification"),
)

runs = Table(
    "runs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("job", String(32), index=True),  # cycle | ingest_bulk | ingest_api | digest
    Column("started_at", DateTime(timezone=True), default=utcnow),
    Column("finished_at", DateTime(timezone=True)),
    Column("status", String(16)),
    Column("stats", JSON),
    Column("source_etag", String(128)),
)

# Content of a notice BEFORE an amendment overwrote it. `version` is the version
# this snapshot was (the row in `opportunities` now holds version + 1 or later).
opportunity_versions = Table(
    "opportunity_versions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("version", Integer),
    Column("captured_at", DateTime(timezone=True), default=utcnow, index=True),
    Column("snapshot", JSON),           # the hashed fields, as they were
)

# Appended whenever a notice's score or bucket changes for a profile.
score_history = Table(
    "score_history", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("profile_id", String(64), index=True),
    Column("notice_version", Integer),
    Column("score", Float),
    Column("bucket", String(16)),
    Column("prev_score", Float, nullable=True),
    Column("prev_bucket", String(16), nullable=True),
    Column("rejected_by", String(64), nullable=True),
    Column("scored_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Alert sends that failed. Kept apart from `notifications` so the failed send is
# still retried on the next cycle (a row in `notifications` means "done").
notification_failures = Table(
    "notification_failures", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("profile_id", String(64), index=True),
    Column("channel", String(16)),
    Column("notice_version", Integer),
    Column("detail", Text),
    Column("failed_at", DateTime(timezone=True), default=utcnow, index=True),
)

# A human decision on a bot proposal (proposals.status is updated too).
proposal_reviews = Table(
    "proposal_reviews", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("proposal_id", Integer, index=True),
    Column("status", String(16)),       # accepted | rejected
    Column("note", Text, nullable=True),
    Column("reviewer", String(64)),
    Column("decided_at", DateTime(timezone=True), default=utcnow),
)

# Attachments of a notice (statement of work, drawings, Q&A ...). Many notices
# have a one-line description and put the real scope in these files, so the
# scanner downloads them and scores their text too (scanner.documents).
notice_documents = Table(
    "notice_documents", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("resource_id", String(64)),
    Column("name", Text),
    Column("kind", String(16)),         # file | link
    Column("file_type", String(16)),    # pdf | docx | doc | xlsx | txt | ...
    Column("size", Integer),
    Column("posted_at", DateTime(timezone=True)),
    Column("uri", Text),                # for links (e.g. PIEE); files use the SAM download URL
    Column("status", String(16)),       # ok | no_text | skipped | error | link
    Column("detail", Text),
    Column("text", Text),
    Column("chars", Integer, default=0),
    Column("fetched_at", DateTime(timezone=True), default=utcnow),
    UniqueConstraint("notice_id", "resource_id", name="uq_notice_document"),
)

# One row per notice whose attachment list was checked, and for which version.
document_checks = Table(
    "document_checks", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("notice_version", Integer),
    Column("status", String(16)),       # ok | none | error
    Column("files", Integer, default=0),
    Column("chars", Integer, default=0),
    Column("detail", Text),
    Column("checked_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Jev's typed answers about a notice (scanner.jev). One row per notice, replaced
# when the notice is amended or its documents change. Shadow mode: shown and
# compared with labels, not (yet) used in the score.
jev_assessments = Table(
    "jev_assessments", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("profile_id", String(64)),
    Column("notice_version", Integer),
    Column("doc_chars", Integer, default=0),      # attachment text the answers were based on
    Column("model", String(32)),
    Column("fit", Float),                         # 0-100 (Score question, probability-weighted)
    Column("flooring_main", Float),               # 0-1: commercial flooring is the main work
    Column("it_remote", Float),                   # 0-1: IT work a small firm can do remotely
    Column("line", String(16)),                   # Choice: flooring | cloud_it | other
    Column("answers", JSON),                      # Jev's full answers (probabilities, confidence)
    Column("input_tokens", Integer),
    Column("latency_ms", Integer),
    Column("error", Text),
    Column("assessed_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Plain-English "What this job is" summaries written by Claude.
notice_summaries = Table(
    "notice_summaries", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("notice_version", Integer),
    Column("doc_chars", Integer, default=0),      # attachment text it was based on
    Column("model", String(40)),
    Column("summary", JSON),                      # one_sentence, the_job, where, when, ...
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("cost_usd", Float),
    Column("latency_ms", Integer),
    Column("error", Text),
    Column("created_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Past awards for similar work ("Who won this before"), from USAspending.gov
# (scanner.awards). One row per notice, refreshed on amendment or after a week.
award_lookups = Table(
    "award_lookups", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("notice_version", Integer),
    Column("result", JSON),                       # office, similar, likely_current, ...
    Column("requests", Integer, default=0),
    Column("latency_ms", Integer),
    Column("error", Text),
    Column("fetched_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Dashboard visits, for "since your last visit".
user_visits = Table(
    "user_visits", metadata,
    Column("user", String(64), primary_key=True),
    Column("last_seen_at", DateTime(timezone=True)),
    Column("prev_seen_at", DateTime(timezone=True), nullable=True),
)

# Problems the worker noticed while scans still "succeed" (alerts failing,
# SAM file stale, backups stale, disk filling ...). One row per occurrence:
# opened when a check starts failing, resolved when it passes again. You are
# emailed once on each change, never every scan (scanner.health).
health_events = Table(
    "health_events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("check", String(48), index=True),
    Column("detail", Text),
    Column("opened_at", DateTime(timezone=True), default=utcnow),
    Column("resolved_at", DateTime(timezone=True), nullable=True, index=True),
    Column("notified_open_at", DateTime(timezone=True), nullable=True),
    Column("notified_resolved_at", DateTime(timezone=True), nullable=True),
)


# ---- Georgia Procurement Registry (GPR) source: scanner/gpr*.py -------------
# One row per GPR event ever seen open, keyed by its esourceNumber. The daily
# run updates last_seen / last_payload_hash for every open event, so "new" =
# first_seen today and "dropped" = open at the previous run but gone now.
# `surfaced_at` = first time it was shown to Julio (each fit event is shown
# once); surfaced events still open are re-read daily for changes.
gpr_events = Table(
    "gpr_events", metadata,
    Column("esource_number", String(80), primary_key=True),
    Column("source_id", String(16)),                 # gpr20 (local) | jag (state, GA@Works)
    Column("title", Text),
    Column("agency_code", String(32)),
    Column("agency_name", String(255)),
    Column("government_type", String(32), index=True),   # state | county | city | K-12 | other
    Column("bid_process_type", String(64)),
    Column("category_type", String(128)),
    Column("event_type", String(64)),
    Column("status", String(32)),
    Column("posting_at", DateTime(timezone=True)),
    Column("closing_at", DateTime(timezone=True), index=True),
    Column("closing_str", String(64)),               # as GPR shows it (Eastern)
    Column("url", Text),
    Column("description", Text),
    Column("nigp", JSON),                            # [{code, description}]
    Column("attachments", JSON),                     # [{id, name, url}]
    Column("buyer", JSON),                           # {name, email, phone} as the public page shows
    Column("conference", JSON),                      # {attendance, mandatory, at, raw, location, address, comments}
    Column("conference_at", DateTime(timezone=True), index=True),
    Column("conference_mandatory", Integer, default=0),
    Column("links", JSON),                           # external links [{url, text, portal}]
    Column("external_url", Text),                    # Bonfire / BidNet / GA@Works ... (never logged into)
    Column("portal", String(32)),
    Column("detail", JSON),                          # the rest of the parsed page (fields, purchase type ...)
    Column("detail_hash", String(64)),
    Column("detail_fetched_at", DateTime(timezone=True)),
    Column("detail_error", Text),
    Column("raw_html_path", Text),                   # saved page, for audit
    Column("last_payload_hash", String(64)),
    Column("first_seen", DateTime(timezone=True), default=utcnow, index=True),
    Column("last_seen", DateTime(timezone=True), default=utcnow, index=True),
    Column("dropped_at", DateTime(timezone=True), nullable=True, index=True),
    Column("surfaced_at", DateTime(timezone=True), nullable=True, index=True),
    Column("fit", Integer, default=0, index=True),   # 1 = in Julio's lanes
    Column("fit_points", Float),
    Column("fit_lanes", JSON),
    Column("fit_reasons", JSON),
    Column("excluded_by", String(128)),
    Column("jev_fit", Float, nullable=True),
    Column("jev_hash", String(64)),                  # detail_hash Jev last judged
    Column("pdf_close", JSON),                       # {time, file, snippet, checked_ids}
    Column("close_discrepancy", Text),               # "GPR 8:00 AM ET vs PDF 1:00 PM"
    Column("changes", JSON),                         # last detected changes (plain English)
    Column("changed_at", DateTime(timezone=True), nullable=True),
    Column("changes_reported_at", DateTime(timezone=True), nullable=True),
    Column("drop_reported_at", DateTime(timezone=True), nullable=True),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)

# What the GPR report already sent, so a rerun the same day never repeats it
# and a mandatory pre-bid is re-flagged once per day while in its window.
gpr_alerts = Table(
    "gpr_alerts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("esource_number", String(80), index=True),
    Column("kind", String(24)),          # new | prebid | prebid_optional | changed | closed | discrepancy
    Column("day", String(10), index=True),   # local (ET) date, YYYY-MM-DD
    Column("channel", String(16)),       # email | webhook
    Column("status", String(16)),        # sent | skipped | failed
    Column("detail", Text),
    Column("sent_at", DateTime(timezone=True), default=utcnow),
    UniqueConstraint("esource_number", "kind", "day", "channel", name="uq_gpr_alert"),
)
# ---- end GPR -----------------------------------------------------------------


def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite hands datetimes back without tzinfo; everything stored is UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


engine = create_engine(settings.database_url, future=True)

if engine.dialect.name == "sqlite":
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _):  # pragma: no cover
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()


def ensure_schema() -> None:
    """Add columns introduced after the first deploy. create_all does not alter.

    Safe to run every startup. Existing rows keep their notice id; sam_notice_id
    starts as that id, and alert_version starts as the current content version
    so alerts already recorded still match.
    """
    from sqlalchemy import inspect, text
    with engine.begin() as conn:
        cols = {c["name"] for c in inspect(conn).get_columns("opportunities")}
        for name, ddl in (
            ("sam_notice_id", "VARCHAR(64)"),
            ("award_amount", "VARCHAR(32)"),
            ("alert_version", "INTEGER"),
        ):
            if name not in cols:
                conn.execute(text(f"ALTER TABLE opportunities ADD COLUMN {name} {ddl}"))
        conn.execute(text(
            "UPDATE opportunities SET sam_notice_id = notice_id "
            "WHERE sam_notice_id IS NULL OR sam_notice_id = ''"))
        conn.execute(text(
            "UPDATE opportunities SET alert_version = COALESCE(version, 1) "
            "WHERE alert_version IS NULL"))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_opportunities_sam_notice_id "
            "ON opportunities (sam_notice_id)"))


def init_db() -> None:
    # The api and worker containers start together; if both try to create the
    # tables at the same moment one of them can lose the race. Just retry.
    import time
    for attempt in range(5):
        try:
            metadata.create_all(engine)
            ensure_schema()
            from .merge import merge_duplicate_solicitations
            merge_duplicate_solicitations()
            return
        except Exception:
            if attempt == 4:
                raise
            time.sleep(2 + attempt * 2)
