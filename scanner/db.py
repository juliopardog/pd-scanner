"""Database schema (SQLAlchemy Core). SQLite locally, Postgres in production —
only SCANNER_DATABASE_URL changes."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import time

from sqlalchemy import (
    JSON, BigInteger, Boolean, Column, DateTime, Float, ForeignKey, Integer, MetaData, Numeric, String,
    Table, Text, UniqueConstraint, create_engine, event, select,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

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
    Column("pop_country", String(32)),       # PopCountry (USA, JPN ...); blank = not stated
    Column("office_state", String(8)),
    Column("active", String(8)),
    Column("contact_name", String(255)),
    Column("contact_email", String(255)),
    Column("contact_phone", String(64)),
    Column("link", Text),
    Column("description", Text),
    Column("source", String(16)),           # bulk_csv | api | sam | fedconnect | gpr | dibbs | portal | manual | pardo
    Column("content_hash", String(64)),
    Column("award_amount", String(32)),    # SAM Award$; empty until an award is posted
    # SAM AwardDate. Awarded notices keep their original Type in the CSV, so a
    # date here means "awarded" whatever the type says (scan health, Gap 6).
    Column("award_date", DateTime(timezone=True)),
    # Who SAM's award notice names (bid tracking part 2, Award watch). From the
    # bulk CSV's Awardee / AwardNumber (or the API's award block). Not hashed.
    Column("awardee", String(255)),
    Column("awardee_uei", String(32)),
    Column("award_number", String(64)),
    # Manual ingest (POST /opportunities/ingest). All nullable: rows from the
    # daily SAM file stay null. manual_ingest is true only when a bot or Julio
    # pushed the lead. ingest_origin is sam | fedconnect | gpr | dibbs | other.
    # Line-card badges live in notice_linecard_tags, not on this row.
    Column("manual_ingest", Boolean, nullable=True),
    Column("ingested_by", String(64), nullable=True),
    Column("ingested_at", DateTime(timezone=True), nullable=True),
    Column("ingest_origin", String(32), nullable=True),
    Column("ingest_portal", String(64), nullable=True),
    # Keyless amendment watcher (Gap 2): OK | CHANGED | CANCELLED | UNKNOWN (SAM
    # history could not be read: never report "no change"). Null = not watched yet.
    Column("amendment_status", String(16), index=True),
    # SAM.gov cancellation sync (watcher.py). Added later; ensure_schema adds them.
    # The lead is never deleted or hidden: these only flag it. `sam_cancel_reason`
    # is our own plain-English note on which SAM signal said so, never agency text.
    Column("sam_cancelled_at", DateTime(timezone=True), nullable=True),
    Column("sam_archived_at", DateTime(timezone=True), nullable=True),   # archived alone is not cancelled
    Column("sam_cancel_reason", String(255), nullable=True),
    # Last time SAM posted an amendment or a new version (ingest version bump or a
    # material watcher change). Fit notes written before it are stale.
    Column("amended_at", DateTime(timezone=True), nullable=True),
    Column("version", Integer, default=1),
    Column("alert_version", Integer, default=1),
    Column("estimated_value", Float, nullable=True),
    Column("raw_json", Text, nullable=True),  # labeled SLED listing snapshot
    # Attachment PDF trap pre-parser (scanner/attachments.py, additive only)
    Column("pdf_traps_json", Text),
    Column("pdf_brands_json", Text),
    Column("pdf_td_synnex_tier", String(16)),
    Column("pdf_attachments_parsed", Integer),
    Column("pdf_parsed_at", DateTime(timezone=True)),
    # Last time a fetch-attachments batch looked at this lead (even if it had no
    # files): batches take never-checked leads first, then the longest unchecked.
    Column("pdf_checked_at", DateTime(timezone=True)),
    Column("first_seen_at", DateTime(timezone=True), default=utcnow),
    Column("updated_at", DateTime(timezone=True), default=utcnow, index=True),
    # E-Rate catch-up leads (scanner/erate/backfill.py): hidden while backfill is true and
    # backfill_promoted_at is null. Null on every other lead.
    Column("backfill", Boolean, nullable=True),
    Column("backfill_reason", Text, nullable=True),
    Column("backfill_promoted_at", DateTime(timezone=True), nullable=True),
    Column("backfill_promoted_reason", Text, nullable=True),   # score | first_wave_quiet | labeled <label> by <who>
)

# One-time facts the scanner records about itself (e.g. erate_backfill_cutover). Never secrets.
app_settings = Table(
    "app_settings", metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), default=utcnow),
)

# Email identities and commodity codes, including alerts matched to older leads.
portal_email_receipts = Table(
    "portal_email_receipts", metadata,
    Column("fingerprint", String(64), primary_key=True),
    Column("notice_id", String(64), index=True),
    Column("details", JSON),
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
    # Intake widening (Gap 1). lane: A | A* | A+ | B | C | D (profile intake.lanes).
    # pursuit: bid | capture (market research = "not a bid yet": Sources Sought,
    # Presolicitation, Special Notice, or RFI / white-paper / CSO wording).
    # flags: review flags, e.g. ["NO_SET_ASIDE", "CERTIFICATION", "LARGE_VEHICLE"].
    # location_confidence: HIGH | MEDIUM | LOW; location_note: how the state was found.
    Column("lane", String(8), index=True),
    Column("pursuit", String(16), index=True),
    Column("flags", JSON),
    Column("location_confidence", String(8)),
    Column("location_note", String(128)),
    UniqueConstraint("notice_id", "profile_id", name="uq_score"),
)

# Julio's own rejection, separate from the scorer's automatic not_useful bucket.
# Append-only. A rescore updates `scores` and does not touch these rows.
# reason: not_interested | no_bid | lost | not_useful (his choice, not the scorer's).
rejections = Table(
    "rejections", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), index=True),
    Column("profile_id", String(64), index=True),
    Column("reason", String(32), index=True),
    Column("note", Text),
    Column("author", String(64)),
    Column("notice_type", String(64)),
    Column("score", Float),
    Column("pursuit", String(16)),
    Column("profile_hash", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Last successful send of a repeating webhook (newtab.backlog). The only write
# that event makes. Cleared when the condition goes false.
webhook_cursors = Table(
    "webhook_cursors", metadata,
    Column("profile_id", String(64), primary_key=True),
    Column("event", String(64), primary_key=True),
    Column("last_sent_at", DateTime(timezone=True), nullable=False),
)

# Human or bot judgement. This is the training signal for tuning the profile.
feedback = Table(
    "feedback", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), index=True),
    Column("profile_id", String(64), index=True),
    Column("label", String(32)),        # interested|not_interested|research|bid|no_bid|won|lost|not_useful|cancelled
    Column("note", Text),
    Column("author", String(64)),       # token name, e.g. "bidsculper" or "julio"
    # A bot that set this on Julio's say-so: author is the bot, this is "julio",
    # and note starts with what he said. Counts as Julio's answer.
    Column("on_behalf_of", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    # Julio pressed Undo on a bot's status (Brief recap). The row stays as history
    # but no longer counts anywhere. Added later; ensure_schema adds them.
    Column("undone_at", DateTime(timezone=True), nullable=True),
    Column("undone_by", String(64), nullable=True),
    # The notice version the status was set on (recheck.py). Added later; ensure_schema adds it.
    Column("notice_version", Integer, nullable=True),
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
    # The notice version the note was written on (stale after an amendment).
    # Added later; ensure_schema adds it. Older notes have NULL and use created_at.
    Column("notice_version", Integer, nullable=True),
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
    Column("notice_version", Integer),               # content version (scores.notice_version)
    Column("detail", Text),
    Column("failed_at", DateTime(timezone=True), default=utcnow, index=True),
    # Alert version (opportunities.alert_version) the retry cap counts by. Added
    # later (nullable, ensure_schema); NULL on older rows.
    Column("alert_version", Integer),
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
    # Menu with abstain (shadow): the lane Jev picked, its confidence and the gap
    # between the top two lanes. Added later; ensure_schema adds them.
    Column("lane", String(16), nullable=True),    # bid | watch | research | no_bid
    Column("lane_confidence", Float, nullable=True),
    Column("lane_margin", Float, nullable=True),
    # Hardware lane (Dec 22): "commercial off-the-shelf IT product?" 0-1, and a
    # hash of the questions asked, so a brief change re-asks old answers.
    Column("cots_it", Float, nullable=True),
    Column("brief_hash", String(16), nullable=True),
    Column("answers", JSON),                      # Jev's full answers (probabilities, confidence)
    Column("input_tokens", Integer),
    Column("latency_ms", Integer),
    Column("error", Text),
    Column("assessed_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Plain-English "What this job is" summaries written by Claude.
# Gemini pre-screen (scanner/prescreen.py, Dec 22): one verdict per notice version,
# "review" (send to BidSculper) or "skip". Additive table; nothing else reads it to
# change a lead.
prescreen_results = Table(
    "prescreen_results", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("notice_version", Integer),
    Column("model", String(48)),
    Column("doc_chars", Integer),        # attachment text read when screened; more read later means rescreen
    Column("prompt_version", Integer, nullable=True),   # verdicts from an older prompt are asked again
    Column("verdict", String(8)),        # review | skip ; null when the call failed
    Column("reason", Text),
    Column("blockers", JSON, nullable=True),
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("cost_usd", Float),
    Column("error", Text),
    Column("created_at", DateTime(timezone=True), default=utcnow, index=True),
)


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
    Column("prompt_hash", String(16), nullable=True),   # which instructions wrote it (summaries.prompt_hash)
    Column("fail_count", Integer, nullable=True),       # failures in a row (retry backoff)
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

# Award intelligence (scanner.award_intel), cached from USAspending.gov. Read-only
# toward leads: these rows describe federal awards, never an opportunity.
# One row per award (GET /api/v2/awards/<generated id>/), fetched for a notice's
# likely-incumbent candidates and for the recompete-watch sweep, plus that award's
# subawards (POST /api/v2/subawards/). Dates are ISO "YYYY-MM-DD" strings so range
# checks compare the same way on SQLite and Postgres.
award_details = Table(
    "award_details", metadata,
    Column("generated_id", String(200), primary_key=True),   # e.g. CONT_AWD_36C24723C0011_3600_-NONE-_-NONE-
    Column("award_id", String(64)),                          # the PIID
    Column("naics", String(8), index=True),
    Column("psc", String(8)),
    Column("recipient_name", String(255)),
    Column("recipient_uei", String(32)),
    Column("potential_end_date", String(10), index=True),
    Column("detail", JSON),                                  # award_intel.parse_detail(...)
    Column("origin", String(16)),                            # incumbent | sweep
    Column("error", Text),
    Column("fetched_at", DateTime(timezone=True), default=utcnow, index=True),
    Column("subawards", JSON, nullable=True),                # {status, count, items[]}
    Column("subawards_error", Text, nullable=True),
    Column("subawards_fetched_at", DateTime(timezone=True), nullable=True),
)

# Scope-level USAspending answers shared by many notices (same NAICS + agency +
# fiscal years): top recipients with SDVOSB/VOSB/small flags, primes that
# subcontract and their subs, and the per-NAICS recompete sweep. Keyed by scope.
usaspending_cache = Table(
    "usaspending_cache", metadata,
    Column("key", String(255), primary_key=True),
    Column("kind", String(32), index=True),                  # recipients | subawards | sweep
    Column("result", JSON),
    Column("error", Text),
    Column("requests", Integer, default=0),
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

# One row per board ingest (scanner.gpr_scraper). Additive: a missing table is
# created in ensure_schema. Nothing here points at a lead, so dropping a run
# log would not be required to keep a bid.
gpr_sync_runs = Table(
    "gpr_sync_runs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("started_at", DateTime(timezone=True), nullable=False, index=True),
    Column("finished_at", DateTime(timezone=True)),
    Column("status", String(16), nullable=False, index=True),  # ok | partial | failed
    Column("trigger", String(16)),                             # cli | api | worker
    Column("seen", Integer),
    Column("in_scope", Integer),
    Column("created", Integer),
    Column("updated", Integer),
    Column("unchanged", Integer),
    Column("skipped_existing", Integer),
    Column("scored", Integer),
    Column("tagged", Integer),
    Column("error", Text),
    Column("detail", JSON),
)
# ---- end GPR -----------------------------------------------------------------

sled_sync_runs = Table(
    "sled_sync_runs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("state", String(2), nullable=False, index=True),
    Column("source", String(16), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False, index=True),
    Column("finished_at", DateTime(timezone=True), nullable=False),
    Column("status", String(16), nullable=False),
    Column("trigger", String(16), nullable=False),
    Column("fetched", Integer),
    Column("matched", Integer),
    Column("inserted", Integer),
    Column("updated", Integer),
    Column("skipped", Integer),
    Column("unchanged", Integer),
    Column("error", Text),
)

# SAM.gov calls per UTC day, counted locally (scanner.samcalls). source:
# sam_keyed (uses the API key: search, description) | sam_keyless (public
# endpoints: detail, history, resources, download). failures = non-2xx/errors.
api_call_counts = Table(
    "api_call_counts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("day", String(10), index=True),          # YYYY-MM-DD (UTC)
    Column("source", String(16)),
    Column("kind", String(16)),
    Column("calls", Integer, default=0),
    Column("failures", Integer, default=0),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
    UniqueConstraint("day", "source", "kind", name="uq_api_call_counts"),
)

# The SAM API key's last known state (one row, name "sam_api"). Persisted so a
# 429 or a revoked key stops keyed calls across restarts (scanner.samcalls).
api_key_state = Table(
    "api_key_state", metadata,
    Column("name", String(32), primary_key=True),
    Column("status", String(16)),                   # ok | invalid | throttled
    Column("blocked_until", DateTime(timezone=True), nullable=True),
    Column("http_status", Integer, nullable=True),
    Column("detail", Text, nullable=True),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)

# SAM amendment / cancellation watcher (Gap 2, scanner.watcher): one row per
# watched notice with the last good SAM snapshot and the check's outcome.
# manual_* are Julio's hand-entered values: the watcher reports SAM changes
# next to them and never overwrites them.
notice_watch = Table(
    "notice_watch", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("sam_latest_id", String(64)),            # current SAM posting (latest="1", highest index)
    Column("status", String(16), index=True),       # OK | CHANGED | CANCELLED | UNKNOWN | GONE
    Column("status_detail", Text),                  # warning text for UNKNOWN, diff summary otherwise
    Column("snapshot", JSON),                       # last GOOD snapshot (never replaced by a failed check)
    Column("amendment_number", Integer),            # from attachment names / title, else modify count
    Column("amendment_basis", String(16)),          # attachment | title | versions
    Column("amendment_verify", Boolean, default=False),   # true when only versions were counted
    Column("deadline_confidence", String(8)),       # HIGH | LOW (date with no time: 11:59 PM ET assumed)
    Column("deadline_note", Text),
    Column("manual_deadline", DateTime(timezone=True)),
    Column("manual_amendment_number", Integer),
    Column("manual_by", String(64)),
    Column("manual_at", DateTime(timezone=True)),
    Column("failures", Integer, default=0),         # consecutive failed checks
    Column("first_checked_at", DateTime(timezone=True)),
    Column("last_checked_at", DateTime(timezone=True), index=True),
    Column("last_ok_at", DateTime(timezone=True)),
    # When the watcher first saw SAM.gov report the notice cancelled / archived.
    # Added later; ensure_schema adds them.
    Column("cancelled_at", DateTime(timezone=True), nullable=True),
    Column("archived_at", DateTime(timezone=True), nullable=True),
    # Consecutive checks where SAM.gov answered "not found" (HTTP 404/410), and when the
    # watcher gave up on the notice (status GONE). Added later; ensure_schema adds them.
    Column("not_found_count", Integer, nullable=True),
    Column("gone_at", DateTime(timezone=True), nullable=True),
)

# Every check that found changes (and what was sent about it).
watch_events = Table(
    "watch_events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("profile_id", String(64)),
    Column("sam_latest_id", String(64)),
    Column("diffs", JSON),                          # [{"kind", "text", "old", "new"}]
    Column("stage", String(16)),                    # the notice's label (or "score") at the time
    Column("revalidate", Boolean, default=False),   # RE-VALIDATION REQUIRED was raised
    Column("email_status", String(16)),             # sent | failed | skipped | off
    Column("webhook_status", String(16)),
    Column("detail", Text),
    Column("created_at", DateTime(timezone=True), default=utcnow, index=True),
    # Per-channel retry tracking (scanner/alerting.py). Nullable, added later by
    # ensure_schema; NULL on older rows means "one try".
    Column("email_attempts", Integer),
    Column("webhook_attempts", Integer),
    Column("email_at", DateTime(timezone=True)),    # last email try
    Column("webhook_at", DateTime(timezone=True)),  # last webhook try
)

# Solicitation-document gate (Gap 4, scanner.gate): structured risk fields from
# the SAM description + attachment text. Re-evaluated when that text changes.
document_gates = Table(
    "document_gates", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("profile_id", String(64)),
    Column("input_hash", String(64)),               # text + deadline + rules; unchanged -> skip
    Column("result", String(8), index=True),        # PASS | REVIEW | FAIL
    Column("reasons", JSON),                        # reason codes, e.g. ["SITE_VISIT_CONFLICT", "SIZE"]
    Column("notes", JSON),                          # plain-English notes, one per finding
    Column("confidence", String(8)),                # HIGH | MEDIUM | LOW
    Column("text_read", Boolean, default=False),    # description or attachment text was available
    Column("doc_chars", Integer, default=0),
    Column("site_visit", JSON),                     # {status, kind, dates[], date, time, snippet, ...}
    Column("site_visit_status", String(24), index=True),
    Column("site_visit_date", DateTime(timezone=True), index=True),   # the single date, if any
    Column("questions_deadline", DateTime(timezone=True)),
    Column("questions_text", Text),
    Column("magnitude", JSON),                      # {low, high, text, flag}
    Column("davis_bacon", String(16)),              # APPLIES | REFERENCED | NOT_APPLICABLE | AMBIGUOUS | NONE
    Column("sca", String(16)),
    Column("flags", JSON),                          # BONDING, PAST_PERFORMANCE, ... with snippets
    Column("trades", JSON),                         # {counted: [...], count, sf, new_building, hit}
    Column("jev", JSON),                            # second opinion where the regex was ambiguous
    Column("evaluated_at", DateTime(timezone=True), default=utcnow, index=True),
)

# One row per notice per day a site-visit alert went out (re-flagged daily
# while the visit is inside the business-day window).
site_visit_alerts = Table(
    "site_visit_alerts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("profile_id", String(64)),
    Column("alert_day", String(10), index=True),    # YYYY-MM-DD (ET)
    Column("visit_date", String(10)),
    Column("tier", String(16)),                     # mandatory | optional
    Column("email_status", String(16)),             # sent | failed | off | skipped
    Column("webhook_status", String(16)),
    Column("detail", Text),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    # Per-channel retry tracking (scanner/alerting.py). Nullable, added later by
    # ensure_schema; NULL on older rows means "one try".
    Column("email_attempts", Integer),
    Column("webhook_attempts", Integer),
    Column("email_at", DateTime(timezone=True)),    # last email try
    Column("webhook_at", DateTime(timezone=True)),  # last webhook try
    UniqueConstraint("notice_id", "profile_id", "alert_day", name="uq_site_visit_alert"),
)

# Contract value scoping ladder (Gap 5): one row per notice. Never a made-up
# number: when no rung matches (or history spans too widely) the value is
# "unknown" with what is needed to price it.
value_estimates = Table(
    "value_estimates", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("profile_id", String(64)),
    Column("input_hash", String(64)),
    Column("est_value_low", Float),                 # rounded (see value.round_value); null when unknown
    Column("est_value_high", Float),
    Column("est_value_basis", Text),                # plain-English basis, or "unknown"
    Column("est_value_confidence", String(8), index=True),   # HIGH | MEDIUM | LOW | UNKNOWN
    Column("rung", String(16), index=True),         # stated | predecessor | office_psc | agency_psc | unknown
    Column("needed", Text),                         # what would price it, when unknown
    Column("display", String(64)),                  # "$40K–$120K" / "unknown"
    Column("history", JSON),                        # awards shown as "history, not an estimate"
    Column("note", Text),                           # resell cash-to-front note
    Column("evidence", JSON),                       # snippet / award ids / pool sizes behind the rung
    Column("evaluated_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Deadline ladder (Gap 7): one row per version of each dated obligation.
# (notice, kind, slot) has at most one active row; a change supersedes it and
# the old row stays as history. Manual rows are never replaced by scans.
notice_deadlines = Table(
    "notice_deadlines", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("kind", String(16), index=True),         # DUE | QUESTIONS | SITE_VISIT | AMENDMENT_ACK | ORAL | OTHER
    Column("slot", String(64), default=""),         # "" or a name for several of one kind (manual OTHER)
    Column("version", Integer, default=1),          # +1 on every change of this (notice, kind, slot)
    Column("at", DateTime(timezone=True), index=True),
    Column("confidence", String(8)),                # HIGH | MEDIUM | LOW (date only: time assumed)
    Column("source", String(16)),                   # sam | watch | gate | text | manual
    Column("label", Text),
    Column("note", Text),
    Column("text", Text),                           # the sentence it came from
    Column("active", Boolean, default=True, index=True),
    Column("status", String(16)),                   # active | superseded | removed | reported | cleared
    Column("author", String(64)),                   # manual rows: who entered it
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("superseded_at", DateTime(timezone=True)),
)

# Deadline alerts sent: each threshold once per deadline version (row id).
deadline_alerts = Table(
    "deadline_alerts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("deadline_id", Integer, index=True),
    Column("notice_id", String(64), index=True),
    Column("profile_id", String(64)),
    Column("kind", String(16)),
    Column("threshold", String(8)),                 # 7d | 72h | 24h | 4h (profile deadlines.thresholds)
    Column("deadline_at", DateTime(timezone=True)),
    Column("email_status", String(16)),             # sent | failed | off
    Column("webhook_status", String(16)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    # The milestone is (notice, kind, slot, deadline_at, threshold): a re-created
    # deadline row with the same time is the same milestone (no second alert).
    Column("slot", String(64)),
    # Per-channel retry tracking (scanner/alerting.py). Nullable, added later by
    # ensure_schema; NULL on older rows means "one try".
    Column("email_attempts", Integer),
    Column("webhook_attempts", Integer),
    Column("email_at", DateTime(timezone=True)),    # last email try
    Column("webhook_at", DateTime(timezone=True)),  # last webhook try
    UniqueConstraint("deadline_id", "profile_id", "threshold", name="uq_deadline_alert"),
)


# TD SYNNEX line card tags and the $25K credit fit (scanner/linecard.py): one row
# per notice, recomputed when the notice text, its attachments' names, its value
# estimate or its award amount change (input_hash). A derived label only: it
# never changes a lead's status, score, bucket or labels.
notice_linecard_tags = Table(
    "notice_linecard_tags", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("linecard_match", Boolean, nullable=False, default=False, index=True),
    Column("has_gap", Boolean, nullable=False, default=False, index=True),
    Column("matched_vendors", JSON),                # [{name, display, channel, matched_as, sources}, ...]
    Column("non_linecard_gaps", JSON),              # [{key, name, note, matched_as, sources}, ...]
    Column("credit_fit_status", String(16), index=True),   # fits | borderline | over | unknown
    Column("credit_fit", JSON),                     # threshold, label, value_low/high, basis, confidence, display
    Column("input_hash", String(64)),
    Column("computed_at", DateTime(timezone=True)),
    # direct | shared | none. Nullable: rows tagged before Sprint 6 stay null
    # until the next recompute. Nothing on the lead is rewritten.
    Column("line_card_tier", String(16), nullable=True, index=True),
)

def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite hands datetimes back without tzinfo; everything stored is UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def sam_cancelled_ids(conn) -> set[str]:
    """Notices SAM.gov cancelled (watcher.py). Still listed; reminders stop."""
    return {nid for (nid,) in conn.execute(
        select(opportunities.c.notice_id).where(opportunities.c.sam_cancelled_at.isnot(None)))}


# ------------------------------------------------ shared bid record (bots) ---
# One record per bid that every bot adds to (docs/bots.md). New tables only:
# metadata.create_all adds them on the next start; nothing existing changes.

# Per-bot API credentials. Only a SHA-256 of the token is stored; the token is
# shown once when created (`python -m scanner credentials create NAME`).
api_credentials = Table(
    "api_credentials", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", String(64), unique=True),
    Column("role", String(16)),                       # bot | owner
    Column("token_hash", String(64), unique=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("last_used_at", DateTime(timezone=True), nullable=True),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
)

# Short distilled facts about one bid. A newer fact supersedes an older one
# (both kept); nothing is edited in place. question_for_julio facts are
# resolved by Julio with an answer, or by Geoffrey with resolved_on_behalf_of = Julio.
bid_facts = Table(
    "bid_facts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), index=True),
    Column("author", String(64), index=True),
    Column("kind", String(32), index=True),
    Column("summary", Text),
    Column("source_url", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), default=utcnow, index=True),
    Column("supersedes_id", Integer, nullable=True),
    Column("superseded_by_id", Integer, nullable=True, index=True),
    Column("superseded_at", DateTime(timezone=True), nullable=True),
    Column("resolved_at", DateTime(timezone=True), nullable=True),
    Column("resolved_by", String(64), nullable=True),
    Column("resolved_on_behalf_of", String(64), nullable=True),   # set when a bot logged Julio's answer
    Column("resolution", Text, nullable=True),
    # Research library (scanner/research.py): which notice version a fact was
    # based on, what it is about beyond this notice (a company, office or
    # contract, so other notices can reuse it), and any text copied from the
    # agency, kept apart from the bot's own words and always fenced on read.
    Column("notice_version", Integer, nullable=True),
    Column("subject", String(160), nullable=True, index=True),
    Column("agency_excerpt", Text, nullable=True),
    # On a login or download question: what Partner Finder tried first (scanner/needs_login_gate.py).
    Column("partner_finder_tried", Text, nullable=True),
)

# A bot's suggested status for a bid. Only Julio turns one into the real status.
status_proposals = Table(
    "status_proposals", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), index=True),
    Column("author", String(64), index=True),
    Column("status", String(16)),                     # bid | no_bid | research
    Column("reason", Text),
    Column("state", String(16), default="pending", index=True),  # pending|accepted|rejected|superseded
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("decided_at", DateTime(timezone=True), nullable=True),
    Column("decided_by", String(64), nullable=True),
    Column("decision_note", Text, nullable=True),
    # The notice version the proposal was made on (recheck.py). Added later; ensure_schema adds it.
    Column("notice_version", Integer, nullable=True),
)

# Decision log (review doc section 6, idea 1): one row per Jev call and per bot
# status or proposal. What was offered, what was picked, whether it stuck (and what
# settled it: the 24-hour hold, Julio's Undo, Julio's answer, a newer status) and,
# once the bid ends, the outcome. History only: nothing reads it to score or act.
decisions = Table(
    "decisions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("profile_id", String(64), nullable=True),
    Column("kind", String(16), index=True),            # jev | bot_status | proposal
    Column("actor", String(64), index=True),           # bot name, or the Jev model
    Column("options", JSON),                           # what it was choosing between
    Column("pick", String(32)),
    Column("detail", JSON, nullable=True),             # scores, reason, mode
    Column("fallback", String(64), nullable=True),     # e.g. "rules only" when Jev failed
    Column("notice_version", Integer, nullable=True),
    # pending|held|accepted|rejected|superseded|shadow|applied|error
    Column("state", String(16), index=True),
    Column("settled_by", String(64), nullable=True),   # hold | undo:julio | julio | newer_status | ...
    Column("settled_at", DateTime(timezone=True), nullable=True),
    Column("hold_until", DateTime(timezone=True), nullable=True),
    Column("feedback_id", Integer, nullable=True, index=True),
    Column("proposal_id", Integer, nullable=True, index=True),
    Column("outcome", String(16), nullable=True),      # won | lost | no_award
    Column("outcome_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), default=utcnow, index=True),
)

# Bid tracking part 1: a bid Julio sent. One row per bid. The price is his
# alone: only owner endpoints return it, and it never goes in a bot brief or fact.
submitted_bids = Table(
    "submitted_bids", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("profile_id", String(64), nullable=True),
    Column("submitted_on", String(10)),                # YYYY-MM-DD, the day it was sent
    Column("total_price", Float, nullable=True),       # owner only
    Column("proposal_file", String(255), nullable=True),
    Column("contracting_officer", String(255), nullable=True),
    Column("fact_id", Integer, nullable=True),         # the status_note fact bots see (no price)
    Column("created_by", String(64)),
    Column("marked_by", String(64), nullable=True),    # who made the latest mark (Julio or a bot)
    Column("before_bot", JSON, nullable=True),         # Julio's record as it was before a bot changed it (owner only)
    Column("kind", String(16), nullable=True),         # bid (Revenue) or response (market research); NULL = bid
    Column("stale_at", DateTime(timezone=True), nullable=True),   # stale, no award found: out of the Submitted count
    Column("stale_by", String(64), nullable=True),
    Column("stale_note", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)

# The audit log, like AWS CloudTrail: one row for every change anyone asks the
# API for (every request that isn't a read), bots and Julio alike, allowed or
# refused. Written by the middleware in audit.py; never edited or deleted by the app.
audit_log = Table(
    "audit_log", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", DateTime(timezone=True), default=utcnow, index=True),   # event time
    Column("actor", String(64), index=True),            # account name, or "anonymous"
    Column("actor_kind", String(16)),                   # bot, human, owner, local, anonymous
    Column("event", String(255)),                       # "PUT /opportunities/{notice_id}/submitted"
    Column("method", String(10)),
    Column("path", String(1024)),
    Column("notice_id", String(64), nullable=True, index=True),
    Column("status", Integer),                          # HTTP status; 4xx/5xx = refused or failed
    Column("error", Text, nullable=True),
    Column("source_ip", String(64), nullable=True),
    Column("user_agent", String(255), nullable=True),
    Column("request", JSON, nullable=True),             # what was sent, secrets redacted
    Column("response", JSON, nullable=True),            # what came back, secrets redacted
    Column("before", JSON, nullable=True),              # the record before the change, where the route gives it
)


# Bid tracking part 5: the debrief reminder. Julio enters the day the award (or
# exclusion) notice reached him; the deadline goes on notice_deadlines as an
# OTHER row with slot "debrief", which the calendar feed and alerts pick up.
debrief_requests = Table(
    "debrief_requests", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("profile_id", String(64)),                  # whose deadline alerts carry it
    Column("kind", String(16)),                        # award | exclusion
    Column("received_on", String(10)),                 # YYYY-MM-DD the notice reached him
    Column("stated_deadline", String(10), nullable=True),   # the notice's own deadline, if it gave one
    Column("due_on", String(10)),                      # stated, else received + 3 days
    Column("deadline_id", Integer, nullable=True),
    Column("requested_on", String(10), nullable=True),  # the day he sent it (ends the alerts)
    Column("created_by", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)

# Bid tracking part 2: Award watch. One row per submitted bid. Checked daily:
# SAM's award notice (already in opportunities from the bulk CSV, no extra call),
# then USAspending. It only suggests Won or Lost; Julio's own label decides.
award_watch = Table(
    "award_watch", metadata,
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), primary_key=True),
    Column("profile_id", String(64)),
    Column("state", String(16)),                        # watching | found | confirmed | dismissed
    Column("source", String(32), nullable=True),        # sam | usaspending | sam+usaspending
    Column("winner", String(255), nullable=True),
    Column("winner_uei", String(32), nullable=True),
    Column("award_number", String(64), nullable=True),
    Column("award_date", String(10), nullable=True),
    Column("amount", Float, nullable=True),
    Column("offers", Integer, nullable=True),            # offers received (USAspending)
    Column("award_url", Text, nullable=True),
    Column("suggestion", String(8), nullable=True),     # won | lost (Julio confirms)
    Column("why", Text, nullable=True),
    Column("dismissed_award", String(64), nullable=True),   # the award Julio said isn't this bid's
    Column("error", Text, nullable=True),
    Column("checked_at", DateTime(timezone=True), nullable=True),
    Column("found_at", DateTime(timezone=True), nullable=True),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)

# The one-page brief bots read, rebuilt when its fingerprint changes.
bid_briefs = Table(
    "bid_briefs", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("fingerprint", String(64)),
    Column("body", JSON),
    Column("built_at", DateTime(timezone=True), default=utcnow),
)

# Targeted webhooks: a bot names the events (and fact kinds) it cares about.
bot_subscriptions = Table(
    "bot_subscriptions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("bot", String(64), index=True),
    Column("url", Text),
    Column("secret", String(64)),                     # generated secrets made before signing_secret
    Column("events", JSON),
    Column("kinds", JSON, nullable=True),
    Column("active", Boolean, default=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    # Added later (ensure_schema adds them to an existing table). signing_secret
    # holds every new secret, generated or the bot's own (up to 256 chars);
    # deliveries use it, else the older `secret`. send_bearer: also send
    # "Authorization: Bearer <secret>" (opt-in; off by default).
    Column("signing_secret", Text, nullable=True),
    Column("send_bearer", Boolean, nullable=True),
)

bot_events = Table(
    "bot_events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("event", String(32), index=True),
    Column("notice_id", String(64), index=True),
    Column("kind", String(32), nullable=True),
    Column("actor", String(64)),
    Column("payload", JSON),
    Column("created_at", DateTime(timezone=True), default=utcnow, index=True),
)

bot_deliveries = Table(
    "bot_deliveries", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("event_id", Integer, index=True),
    Column("subscription_id", Integer, index=True),
    Column("status", String(16), default="pending", index=True),   # pending | sent | failed
    Column("attempts", Integer, default=0),
    Column("detail", Text, nullable=True),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
    UniqueConstraint("event_id", "subscription_id", name="uq_delivery"),
)

# Retired: Julio's one-time approval codes (removed in PR #25; bots now set
# statuses freely). Kept so old rows stay as history; nothing writes here now.
status_approvals = Table(
    "status_approvals", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("nonce", String(32), unique=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), index=True),
    Column("label", String(32)),
    Column("minted_by", String(64)),
    Column("minted_at", DateTime(timezone=True), default=utcnow),
    Column("expires_at", DateTime(timezone=True)),
    Column("used_at", DateTime(timezone=True), nullable=True),
    Column("used_by", String(64), nullable=True),
    Column("feedback_id", Integer, nullable=True),
)

# Server-made secrets that must survive a restart when no env var is set
# (it held the retired approval-code key).
server_secrets = Table(
    "server_secrets", metadata,
    Column("name", String(64), primary_key=True),
    Column("value", String(128)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
)

# Past awards brought in from other bots' stores (pardo.db). Keyed like USAspending.
market_awards = Table(
    "market_awards", metadata,
    Column("award_key", String(160), primary_key=True),
    Column("notice_id", String(64), nullable=True, index=True),
    Column("piid", String(64)), Column("parent_idv_piid", String(64)),
    Column("agency", String(255)), Column("sub_agency", String(255)),
    Column("office_code", String(32)), Column("office_name", String(255)),
    Column("naics", String(16), index=True), Column("psc", String(16)),
    Column("pop_state", String(8)),
    Column("winner_name", String(255)), Column("winner_uei", String(32), index=True),
    Column("amount", Float), Column("potential_value", Float),
    Column("number_of_offers", Integer),
    Column("award_date", String(32)), Column("end_date", String(32)),
    Column("set_aside", String(64)), Column("award_type", String(64)),
    Column("description", Text), Column("source_url", Text),
    Column("logged_by", String(64)),
    Column("imported_from", String(64)),
    Column("imported_at", DateTime(timezone=True), default=utcnow),
)

# What an importer already brought in, so a second run adds nothing twice.
import_log = Table(
    "import_log", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("source", String(64)),
    Column("source_table", String(64)),
    Column("source_key", String(200)),
    Column("target", String(200)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    UniqueConstraint("source", "source_table", "source_key", name="uq_import_key"),
)


# ------------------------------------------------- outreach & quotes (bots) ---
# Who we asked for what on one bid (installers, suppliers, teaming partners,
# the buyer), the email trail with each, and an optional kill gate. New tables
# only (scanner/outreach.py). Nothing here touches the lead or its status, and
# no row is ever deleted: a contact changes by update, a message is append-only.

# One row per contact on a bid. status is the contact's, never the lead's.
outreach_contacts = Table(
    "outreach_contacts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), index=True),
    Column("company", String(255)),
    Column("contact_name", String(255), nullable=True),
    Column("email", String(320), nullable=True),
    Column("role", String(16)),                       # Installer | Supplier | Teaming | Buyer
    Column("ask", Text, nullable=True),               # what we asked for, one line
    Column("status", String(16), index=True),         # Sent | Waiting | Replied | Quoted | Blocked | No-bid | Selected
    Column("quote_cents", BigInteger, nullable=True), # price in whole cents (exact on SQLite and Postgres)
    Column("net_terms", String(64), nullable=True),   # e.g. "Net 30"
    Column("flags", JSON, nullable=True),             # ["Competitor risk", "Not onboarded"]
    Column("waiting_on", Text, nullable=True),        # who has the ball
    Column("next_step", Text, nullable=True),
    Column("follow_up_at", DateTime(timezone=True), nullable=True, index=True),
    Column("follow_up_all_day", Boolean, nullable=True),   # a date with no time (end of that day, Eastern)
    Column("created_by", String(64)),
    Column("updated_by", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)

# Every email sent to / received from a contact, one line each. Append-only.
outreach_messages = Table(
    "outreach_messages", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", Integer, ForeignKey("outreach_contacts.id"), index=True),
    Column("notice_id", String(64), index=True),
    Column("sent_at", DateTime(timezone=True), index=True),
    Column("direction", String(8)),                   # outbound | inbound
    Column("summary", Text),
    Column("outlook_thread_id", Text, nullable=True),
    Column("created_by", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
)

# Optional explicit kill gate per bid (go / no-go cut-off). Not lead data.
outreach_gates = Table(
    "outreach_gates", metadata,
    Column("notice_id", String(64), primary_key=True),
    Column("kill_gate_at", DateTime(timezone=True), nullable=True),
    Column("kill_gate_all_day", Boolean, nullable=True),
    Column("note", Text, nullable=True),
    Column("updated_by", String(64)),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)


# Portal registrations are independent of credit lines and opportunities.
portals = Table(
    "portals", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", Text, nullable=False),
    Column("category", Text, nullable=False, index=True),
    Column("state_region", Text),
    Column("status", Text, nullable=False, index=True),
    Column("supplier_account_id", Text),
    Column("naics_nigp_loaded", Text),
    Column("email_alert_status", Text),
    Column("portal_url", Text),
    Column("notes", Text),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    sqlite_autoincrement=True,
)

# --------------------------------------- distributor credit lines (Net-30) ---
# Pardo's distributor accounts and the quote requests logged against them.
# New tables only (scanner/distributors.py). A quote never changes a lead's
# status, score or bucket, and nothing here is deleted: a line is edited, a
# quote moves to canceled or declined.

distributor_lines = Table(
    "distributor_lines", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("slug", String(64), nullable=False, unique=True),
    Column("name", String(255), nullable=False),
    Column("credit_limit", Numeric(14, 2), nullable=False),
    Column("terms", String(32), nullable=False),
    Column("status", String(16), nullable=False, index=True),   # active | pending | inactive
    Column("account_ref", String(128), nullable=True),
    Column("rep_name", String(255), nullable=True),
    Column("rep_email", String(320), nullable=True),
    Column("notes", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("brands", Text, nullable=True),          # one per line; counts for sourcing once active (Dec 22)
)

distributor_quotes = Table(
    "distributor_quotes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), nullable=False, index=True),
    Column("distributor_id", Integer, ForeignKey("distributor_lines.id"), nullable=False, index=True),
    Column("status", String(16), nullable=False, index=True),
    # requested | quoted | committed | ordered | paid | expired | declined | canceled
    Column("quote_amount", Numeric(14, 2), nullable=True),
    Column("terms", String(32), nullable=True),
    Column("quote_ref", String(128), nullable=True),
    Column("requested_at", DateTime(timezone=True), nullable=True),
    Column("quoted_at", DateTime(timezone=True), nullable=True),
    Column("expires_at", DateTime(timezone=True), nullable=True),
    Column("notes", Text, nullable=True),
    Column("created_by", String(64), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

# ------------------------------------------- bid readiness (scanner/readiness.py) ---
# One row per notice someone touched on the Readiness page: the four checklist
# flags and the hygiene-archive state. Archiving only takes a bid out of the
# Readiness queue; the lead, its status and the Opportunities list are untouched.
# New tables only; nothing here is ever deleted.
opportunity_readiness = Table(
    "opportunity_readiness", metadata,
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), primary_key=True),
    Column("has_folder", Boolean, nullable=True),
    Column("has_compliance_matrix", Boolean, nullable=True),
    Column("has_pricing_workbook", Boolean, nullable=True),
    Column("has_bid_pricing", Boolean, nullable=True),    # hardware: bid pricing / deal registration asked (Dec 22)
    Column("has_gsa_check", Boolean, nullable=True),      # hardware: GSA Advantage price checked (Dec 22)
    # null = follow the distributor quotes; true/false = set by hand
    Column("distributor_quote_override", Boolean, nullable=True),
    Column("notes", Text, nullable=True),
    Column("hygiene_archived", Boolean, nullable=True, default=False, index=True),
    Column("archived_at", DateTime(timezone=True), nullable=True),
    Column("archived_by", String(64), nullable=True),
    Column("archive_reason", Text, nullable=True),
    Column("archived_prev_status", String(32), nullable=True),
    Column("restored_at", DateTime(timezone=True), nullable=True),
    Column("restored_by", String(64), nullable=True),
    Column("updated_by", String(64), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=True, default=utcnow),
    Column("updated_at", DateTime(timezone=True), nullable=True, default=utcnow),
)

# Append-only history of Readiness actions: archive, restore, checklist.
opportunity_hygiene_audit = Table(
    "opportunity_hygiene_audit", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), nullable=False, index=True),
    Column("action", String(16), nullable=False, index=True),     # archive | restore | checklist
    Column("actor", String(64), nullable=False),
    Column("actor_kind", String(16), nullable=True),               # human | owner | bot | local
    Column("previous_status", String(32), nullable=True),          # the lead's status at the time
    Column("reason", Text, nullable=True),
    Column("detail", JSON, nullable=True),                         # checklist: {field: [before, after]}
    Column("created_at", DateTime(timezone=True), nullable=False, default=utcnow, index=True),
)


# ------------------------------------ expiring-contract re-compete radar ---
# USAspending contracts whose period of performance ends inside the forecast
# window (scanner/recompetes.py). New tables only. They do not reference
# notices, and a sync only inserts or updates these rows. Leads are never
# deleted, archived, hidden or rewritten from here.

recompetes = Table(
    "recompetes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("award_id", String(64), nullable=False, index=True),          # PIID
    Column("generated_internal_id", String(128), nullable=False, unique=True),
    Column("usaspending_url", Text, nullable=True),
    Column("office_code", String(16), nullable=True, index=True),
    Column("office_group", String(32), nullable=True, index=True),
    Column("awarding_agency", Text, nullable=True),
    Column("awarding_sub_agency", Text, nullable=True),
    Column("awarding_office", Text, nullable=True),
    Column("pop_city", String(128), nullable=True),
    Column("pop_state", String(8), nullable=True),
    Column("naics_code", String(8), nullable=True, index=True),
    Column("psc_code", String(8), nullable=True),
    Column("set_aside", String(32), nullable=True),
    Column("lane", String(32), nullable=True, index=True),                # it_hw_av | flooring_facilities | other
    Column("award_amount", Float, nullable=True),                         # REAL / DOUBLE PRECISION
    Column("dollar_band", String(16), nullable=True, index=True),
    Column("start_date", String(10), nullable=True),                      # ISO YYYY-MM-DD
    Column("end_date", String(10), nullable=True, index=True),
    Column("incumbent_name", Text, nullable=True),
    Column("incumbent_uei", String(32), nullable=True),
    Column("description", Text, nullable=True),
    Column("td_synnex_match", Boolean, nullable=True),
    Column("td_synnex_brands", Text, nullable=True),                      # JSON text
    Column("td_synnex_tier", String(16), nullable=True),                  # direct | shared | none
    Column("raw_json", Text, nullable=True),
    Column("first_seen_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

recompete_sync_runs = Table(
    "recompete_sync_runs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("status", String(16), nullable=False, index=True),             # ok | failed | dry_run
    Column("window_start", String(10), nullable=True),
    Column("window_end", String(10), nullable=True),
    Column("fetched_count", Integer, nullable=True),
    Column("filtered_dla_count", Integer, nullable=True),
    Column("upserted_count", Integer, nullable=True),
    Column("error", Text, nullable=True),
    Column("detail_json", Text, nullable=True),
)


# ------------------------------------------ attachment PDF trap pre-parser ---
# scanner/attachments.py downloads SAM.gov / GPR attachments of promising leads,
# extracts their text (scanner/pdf_traps.py) and records trap badges and TD
# SYNNEX brand matches. New tables only; a lead is never deleted or rewritten
# (only the nullable pdf_* columns on opportunities are filled in).
lead_attachments = Table(
    "lead_attachments", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), nullable=False, index=True),
    Column("source", String(16)),                    # sam | gpr
    Column("source_url", Text, nullable=False),
    Column("filename", String(255)),
    Column("local_path", Text),
    Column("content_type", String(128)),
    Column("size_bytes", Integer),
    Column("sha256", String(64), index=True),
    # downloaded | parsed | skipped_too_large | skipped_unsupported | failed
    Column("status", String(32), nullable=False, index=True),
    Column("error_message", Text),
    Column("extractor_used", String(32)),            # pypdf | pdftotext | text | docx | xlsx | xls | csv
    Column("page_count", Integer),
    Column("extracted_chars", Integer),
    Column("truncated", Boolean, default=False),
    # The page / character limits this extraction ran with (added later; null on
    # older rows). A truncated result is only reused when a run asks for no more.
    Column("max_pages_used", Integer),
    Column("max_chars_used", Integer),
    Column("extracted_text", Text),                  # bounded; agency text (untrusted)
    Column("trap_badges_json", Text),                # JSON list of trap findings
    Column("brand_matches_json", Text),              # JSON object incl. td_synnex_tier
    Column("fetched_at", DateTime(timezone=True)),
    Column("parsed_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
    UniqueConstraint("notice_id", "source_url", name="uq_lead_attachment"),
)

attachment_sync_runs = Table(
    "attachment_sync_runs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("started_at", DateTime(timezone=True), nullable=False, index=True),
    Column("finished_at", DateTime(timezone=True)),
    Column("source_filter", String(16)),
    Column("notices_scanned", Integer, default=0),
    Column("attachments_found", Integer, default=0),
    Column("attachments_downloaded", Integer, default=0),
    Column("attachments_parsed", Integer, default=0),
    Column("attachments_skipped", Integer, default=0),
    Column("attachments_failed", Integer, default=0),
    Column("traps_detected", Integer, default=0),
    Column("status", String(16), index=True),        # running | completed | failed
    Column("error_message", Text),
)


# Waiting on Julio: staged work a bot has ready that needs Julio's yes before it
# goes out (supplier RFQs, buyer questions, RFI answers, a bid package ...).
# Bots create and update items; only Julio approves, holds or skips them. An
# approval sends nothing: the owning bot sees it, does the send itself and marks
# the item completed. Rows are never deleted; DELETE archives (archived_at).
action_items = Table(
    "action_items", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("external_key", String(200), nullable=True, unique=True),   # bot's idempotency key
    Column("notice_id", String(64), nullable=True, index=True),       # null for standalone items (a W-9 reply)
    Column("title", String(300)),
    Column("action_type", String(32), index=True),
    Column("owner_bot", String(64), index=True),
    Column("summary", Text),
    Column("recipients", JSON, nullable=True),
    Column("artifact_paths", JSON, nullable=True),
    Column("qa_status", String(16)),                                  # pass | warn | fail | unverified
    Column("qa_note", String(500), nullable=True),
    Column("deadline_at", DateTime(timezone=True), nullable=True, index=True),
    Column("status", String(16), index=True),                         # pending | approved | held | skipped | completed
    Column("decision_note", Text, nullable=True),
    Column("decided_by", String(64), nullable=True),
    Column("decided_at", DateTime(timezone=True), nullable=True),
    Column("content_version", Integer, default=1),                    # +1 on every change to what Julio reviews
    Column("approved_version", Integer, nullable=True),               # content_version Julio approved
    Column("notice_version", Integer, nullable=True),                 # the notice's version when approved
    Column("completed_by", String(64), nullable=True),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    Column("completion_note", Text, nullable=True),
    Column("created_by", String(64)),
    Column("updated_by", String(64)),
    Column("archived_at", DateTime(timezone=True), nullable=True, index=True),
    Column("archived_by", String(64), nullable=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)

# Buying offices that award small IT hardware to veteran-owned firms (scanner/buyers.py, Dec 22).
buyer_offices = Table(
    "buyer_offices", metadata,
    Column("office_code", String(16), primary_key=True),
    Column("agency", String(255)),
    Column("awards", Integer),
    Column("total_amount", Float),
    Column("vendors", Integer),
    Column("last_award_date", String(32)),
    Column("recent", JSON),                          # agency text (untrusted)
    Column("rank", Integer),
    Column("window_start", String(32)),              # oldest award read when the list was cut short
    Column("refreshed_at", DateTime(timezone=True), index=True),
)

# Julio's decisions on weight proposals from the tuning page (scanner/proposals.py, Dec 22).
tuning_proposals = Table(
    "tuning_proposals", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("profile_id", String(64), nullable=False, index=True),
    Column("key", String(32), nullable=False),
    Column("decision", String(16)),                  # accepted | dismissed
    Column("cases", Integer),                        # leads behind it when decided
    Column("text", Text),
    Column("note", Text),
    Column("decided_by", String(64)),
    Column("decided_at", DateTime(timezone=True)),
    UniqueConstraint("profile_id", "key", name="uq_tuning_proposal"),
)

# Files behind a staged Approvals item (scanner/action_files.py, Dec 22).
action_files = Table(
    "action_files", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("action_id", Integer, ForeignKey("action_items.id"), nullable=False, index=True),
    Column("filename", String(255)),
    Column("content_type", String(128)),
    Column("size_bytes", Integer),
    Column("sha256", String(64)),
    Column("local_path", Text),
    Column("uploaded_by", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("archived_at", DateTime(timezone=True), nullable=True),
    Column("archived_by", String(64), nullable=True),
)

# One row per change to an action item, like CloudTrail: who, when, the status
# before and after, and which fields changed. Append-only.
action_events = Table(
    "action_events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("action_id", Integer, index=True),
    Column("at", DateTime(timezone=True), default=utcnow, index=True),
    Column("actor", String(64)),
    Column("actor_kind", String(16)),                                 # bot | human | owner | local | scanner
    Column("event", String(32)),                                      # created | updated | status | archived | reset
    Column("from_status", String(16), nullable=True),
    Column("to_status", String(16), nullable=True),
    Column("changes", JSON, nullable=True),
    Column("note", Text, nullable=True),
)

# Contract work record (scanner/work_record.py): one row per contract being
# worked, for the parts no other table holds (how to submit, who owns it, what's
# drafted / done / blocking, the next step, BidSculper's full requirements list).
# Solicitation number, agency, set-aside, due date and Q&A deadline are read
# from the lead and the deadline tables, never copied here; a due date or Q&A
# deadline someone set by PATCH is kept apart as an override. Every overwrite also
# writes a contract_work_record_history row, so earlier text is never lost.
contract_work_records = Table(
    "contract_work_records", metadata,
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), primary_key=True),
    Column("submission_method", String(16), nullable=True),     # portal | email | hard_copy
    Column("submission_detail", Text, nullable=True),           # portal name / URL, email address, mail-to
    Column("question_channel", String(16), nullable=True),      # email | portal: where the notice says questions go
    Column("team_owner", String(120), nullable=True),
    Column("drafted", Text, nullable=True),
    Column("done", Text, nullable=True),
    Column("blocking", Text, nullable=True),
    Column("next_step", Text, nullable=True),
    Column("requirements", Text, nullable=True),                # BidSculper's full requirements list
    # The status box on Pursuing and Interested (Dec 27): last action, what we're
    # waiting on, and the next step's due day (next_step above is its text).
    # status_box_by / _at are stamped on every status-box write, changed or not.
    Column("last_action", Text, nullable=True),
    Column("waiting_on", Text, nullable=True),
    Column("next_step_due", String(10), nullable=True),         # YYYY-MM-DD, Eastern calendar day
    Column("status_box_by", String(64), nullable=True),
    Column("status_box_at", DateTime(timezone=True), nullable=True),
    # Dec 31: date overrides, with who set each and when. The notice's own dates stay as they are.
    Column("due_override", DateTime(timezone=True), nullable=True),
    Column("due_override_by", String(64), nullable=True),
    Column("due_override_at", DateTime(timezone=True), nullable=True),
    Column("qa_deadline_override", DateTime(timezone=True), nullable=True),
    Column("qa_deadline_override_by", String(64), nullable=True),
    Column("qa_deadline_override_at", DateTime(timezone=True), nullable=True),
    # Dec 31: a corrected link (scanner/lead_link.py). opportunities.link keeps the source's own.
    Column("link_override", Text, nullable=True),               # a bot's edit
    Column("link_override_by", String(64), nullable=True),
    Column("link_override_at", DateTime(timezone=True), nullable=True),
    Column("link_override_note", Text, nullable=True),
    Column("link_manual", Text, nullable=True),                 # Julio's own edit; wins over the bot's
    Column("link_manual_by", String(64), nullable=True),
    Column("link_manual_at", DateTime(timezone=True), nullable=True),
    Column("link_manual_note", Text, nullable=True),
    # Portal login guard (scanner/portal_guard.py): when the saved login was last seen working and
    # who said so (both set by the server), plus a correction of which portal it is.
    Column("portal_login_confirmed_at", DateTime(timezone=True), nullable=True),
    Column("portal_login_confirmed_by", String(64), nullable=True),
    Column("portal_login_note", Text, nullable=True),
    Column("portal_name", String(200), nullable=True),
    Column("portal_url", Text, nullable=True),
    Column("updated_by", String(64), nullable=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
)

# Portal login alerts (scanner/portal_guard.py): one row per notice and threshold, ever.
# A repeat reopens the row; fact_id is its current question on Needs the team.
portal_login_alerts = Table(
    "portal_login_alerts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), nullable=False, index=True),
    Column("threshold", String(16), nullable=False),            # 72h | 24h (from the settings)
    Column("due_at", DateTime(timezone=True), nullable=True),   # the due time when it was raised
    Column("portal_name", Text, nullable=True),
    Column("portal_url", Text, nullable=True),
    Column("missing", Text, nullable=True),
    Column("fact_id", Integer, nullable=True),
    Column("times_opened", Integer, nullable=False, default=1),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("opened_at", DateTime(timezone=True), nullable=True),
    Column("resolved_at", DateTime(timezone=True), nullable=True, index=True),
    Column("resolved_reason", String(255), nullable=True),
    UniqueConstraint("notice_id", "threshold", name="uq_portal_login_alert"),
)

contract_work_record_history = Table(
    "contract_work_record_history", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), index=True),
    Column("field", String(32)),
    Column("old_value", Text, nullable=True),
    Column("new_value", Text, nullable=True),
    Column("changed_by", String(64)),
    Column("changed_at", DateTime(timezone=True), default=utcnow, index=True),
)

# One row per blocker on a contract (Dec 26): who clears it and when it cleared.
# Replaces matching "what's blocking it" text by hand; the free-text field stays.
contract_blockers = Table(
    "contract_blockers", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), nullable=False, index=True),
    Column("text", String(300), nullable=False),
    Column("owner", String(120), nullable=True),               # who clears it: Julio, Geoffrey, a distributor
    Column("raised_by", String(64)),
    Column("raised_at", DateTime(timezone=True), default=utcnow),
    Column("cleared_at", DateTime(timezone=True), nullable=True, index=True),
    Column("cleared_by", String(64), nullable=True),
    Column("cleared_note", String(300), nullable=True),
)
# One row per email or question a bot drafted for a contract (Dec 26). The scanner
# puts drafts marked ready into the drafts folder of Pardo's business mailbox once
# a day (scanner/mailbox_drafts.py). It never sends anything.
contract_drafts = Table(
    "contract_drafts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), nullable=False, index=True),
    Column("external_key", String(200), nullable=True, unique=True),   # bot's idempotency key
    Column("kind", String(16), nullable=False),                         # email | question | follow_up
    Column("for_person", String(64), nullable=True),                    # whose mailbox it goes to; empty = Julio
    Column("to_addrs", JSON),                                           # ["co@agency.gov"]
    Column("cc_addrs", JSON),
    Column("subject", String(300), nullable=True),
    Column("body", Text, nullable=True),
    Column("state", String(16), nullable=False, index=True),            # draft | ready | in_mailbox | skipped
    Column("not_before", DateTime(timezone=True), nullable=True),       # don't put it in the mailbox before this
    Column("mailbox", String(320), nullable=True),
    Column("mailbox_draft_id", String(128), nullable=True),
    Column("put_in_mailbox_at", DateTime(timezone=True), nullable=True),
    Column("mailbox_error", String(500), nullable=True),
    Column("created_by", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("updated_by", String(64)),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
    # Dec 30, one-approval sending (scanner/send_rules.py, scanner/send_approve.py).
    # All nullable; ensure_schema adds them. state also takes approved | sending |
    # sent | send_failed for a draft Julio (or Geoffrey for him) approved to send.
    Column("content_by", String(64), nullable=True),        # who last changed what the email says
    Column("ready_by", String(64), nullable=True),          # who marked it ready
    Column("ready_at", DateTime(timezone=True), nullable=True),
    Column("needs_work", String(500), nullable=True),       # why the ready check refused it, plain English
    Column("reply_to_message_id", String(998), nullable=True),   # RFC 822 Message-ID it answers
    Column("gmail_thread_id", String(64), nullable=True),        # the Gmail thread it goes in
    Column("attachment_ids", JSON, nullable=True),               # action_files ids on this contract
    # Why the small-reply lane (scanner/send_lane.py) left it for Julio:
    # [{"code": ..., "reason": ..., "urgent": bool}]. A content change clears it.
    Column("lane_reasons", JSON, nullable=True),
    Column("lane_checked_at", DateTime(timezone=True), nullable=True),
)
# Emails people sent us, logged by the bot that read them (Dec 30). The small-reply
# lane needs one on file: who wrote first, in which Gmail thread, and what they asked
# (so a question about whether we're AI always goes to Julio). Append-only.
inbound_emails = Table(
    "inbound_emails", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("notice_id", String(64), ForeignKey("opportunities.notice_id"), nullable=False, index=True),
    Column("message_id", String(998), nullable=False, unique=True),     # RFC 822 Message-ID header
    Column("gmail_thread_id", String(64), nullable=False, index=True),
    Column("from_addr", String(320), nullable=False, index=True),       # lower case
    Column("subject", String(500), nullable=True),
    Column("body", Text, nullable=False),                               # outside text: untrusted
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("logged_by", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
)
# One row per approval to send a contract draft (Dec 30). The approval is locked to
# content_hash: any edit clears it, and the sender refuses a draft whose text,
# recipients or files no longer match. Rows are never deleted.
draft_sends = Table(
    "draft_sends", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("draft_id", Integer, ForeignKey("contract_drafts.id"), nullable=False, index=True),
    Column("notice_id", String(64), index=True),
    Column("send_key", String(128), nullable=False, unique=True),   # one Gmail send per key, ever
    # queued | sending | sent | failed | undone | cleared | returned | dry_run
    Column("state", String(16), nullable=False, index=True),
    Column("dry_run", Boolean, nullable=False, default=False),
    Column("content_hash", String(64), nullable=False),
    Column("recipients", JSON),                                     # {"to": [...], "cc": [...]}
    Column("subject", String(300), nullable=True),
    Column("notice_version", Integer, nullable=True),
    Column("rule_version", String(64), nullable=True),
    Column("approved_by", String(64), nullable=False),
    Column("approved_kind", String(16), nullable=False),            # human | bot
    Column("approved_at", DateTime(timezone=True), nullable=False),
    Column("send_after", DateTime(timezone=True), nullable=False, index=True),   # end of Undo hold, business hours
    Column("attempts", Integer, nullable=False, default=0),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("gmail_message_id", String(128), nullable=True),
    Column("gmail_thread_id", String(64), nullable=True),
    Column("result", String(500), nullable=True),                   # why it failed or came back, plain English
    Column("ended_by", String(64), nullable=True),                  # who pressed Undo, or "edit", "scanner"
    # Geoffrey approves only on Julio's word: what Julio said, when, and for whom.
    Column("on_behalf_of", String(64), nullable=True),
    Column("instruction_quote", Text, nullable=True),
    Column("instruction_at", DateTime(timezone=True), nullable=True),
    Column("send_now", Boolean, nullable=True),                     # skips the Undo hold and the sending hours
    # True = a small reply no one approved (scanner/send_lane.py): approved_by is the
    # bot that sent it and approved_kind is "lane". Null or false = an approval.
    Column("lane", Boolean, nullable=True),
    # Exactly what went out (or, in a dry run, would have), for the daily digest.
    Column("sent_subject", Text, nullable=True),
    Column("sent_body", Text, nullable=True),                       # plain text, footer included
    Column("digest_day", String(10), nullable=True, index=True),    # the digest that listed it
)
# The daily email to Julio with every small reply nobody approved (scanner/send_digest.py).
# One row per Eastern day, so a day's digest never goes twice.
send_digests = Table(
    "send_digests", metadata,
    Column("day", String(10), primary_key=True),                    # YYYY-MM-DD, Eastern
    # sending | sent | dry_run | skipped (nothing to list) | failed | unclear
    Column("state", String(16), nullable=False),
    Column("count", Integer, nullable=False, default=0),
    Column("attempts", Integer, nullable=False, default=1),
    Column("subject", String(300), nullable=True),
    Column("body", Text, nullable=True),
    Column("gmail_message_id", String(128), nullable=True),
    Column("result", String(500), nullable=True),
    Column("started_at", DateTime(timezone=True), default=utcnow),
    Column("finished_at", DateTime(timezone=True), nullable=True),
)
# Everything that happens on the way to a send, like CloudTrail: who wrote, marked
# ready, approved, undid, what the scanner sent or sent back, and under which rules.
# Append-only.
draft_send_events = Table(
    "draft_send_events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", DateTime(timezone=True), default=utcnow, index=True),
    Column("draft_id", Integer, index=True),
    Column("send_id", Integer, nullable=True, index=True),
    Column("notice_id", String(64), index=True),
    Column("event", String(32), index=True),
    Column("actor", String(64)),
    Column("actor_kind", String(16)),
    Column("notice_version", Integer, nullable=True),
    Column("rule_version", String(64), nullable=True),
    Column("content_hash", String(64), nullable=True),
    Column("recipients", JSON, nullable=True),
    Column("detail", JSON, nullable=True),
)
# Addresses and domains the scanner never sends to (Dec 30). Removing one stays with Julio.
send_stop_list = Table(
    "send_stop_list", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("entry", String(320), nullable=False, unique=True),     # an address, or @domain.com
    Column("reason", String(300), nullable=True),
    Column("added_by", String(64)),
    Column("added_at", DateTime(timezone=True), default=utcnow),
    Column("removed_by", String(64), nullable=True),
    Column("removed_at", DateTime(timezone=True), nullable=True),
)
# Julio's sending switch, one row per change; the newest row counts. Off until he turns it on.
send_switch = Table(
    "send_switch", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("is_on", Boolean, nullable=False),
    Column("note", String(300), nullable=True),
    Column("set_by", String(64)),
    Column("set_at", DateTime(timezone=True), default=utcnow),
)
# People on the team who sign in to the dashboard (Dec 26), like IAM users. Julio is the
# root account (SCANNER_DASHBOARD_USER) and is not a row here, so no profile can change him.
# A removed profile keeps its row so its name in the audit log still means someone.
team_profiles = Table(
    "team_profiles", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("username", String(32), nullable=False, unique=True),
    Column("display_name", String(120), nullable=False),
    Column("email", String(254), nullable=True),
    Column("role", String(16), nullable=False),              # viewer | member | admin
    Column("password_hash", String(255), nullable=True),     # set on the laptop; never through the API
    Column("active", Boolean, nullable=False, default=True),
    Column("created_by", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("updated_by", String(64)),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
    Column("last_login_at", DateTime(timezone=True), nullable=True),
    Column("removed_at", DateTime(timezone=True), nullable=True),
)
# Every change to a blocker or a draft, so an overwrite never loses earlier text.
contract_item_history = Table(
    "contract_item_history", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("item", String(16)),                 # blocker | draft
    Column("item_id", Integer, index=True),
    Column("notice_id", String(64), index=True),
    Column("field", String(32)),
    Column("old_value", Text, nullable=True),
    Column("new_value", Text, nullable=True),
    Column("changed_by", String(64)),
    Column("changed_at", DateTime(timezone=True), default=utcnow, index=True),
)

_url = make_url(settings.database_url)
_postgres = _url.get_backend_name() == "postgresql"
if _postgres and _url.get_driver_name() in ("psycopg", "psycopg2") and "connect_timeout" not in _url.query:
    _url = _url.update_query_dict({"connect_timeout": "5"})
engine = create_engine(_url, future=True, pool_pre_ping=_postgres)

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
        if "pop_country" not in cols:   # intake widening (Gap 1): overseas filter
            conn.execute(text("ALTER TABLE opportunities ADD COLUMN pop_country VARCHAR(32)"))
        ts = "TIMESTAMP WITH TIME ZONE" if conn.dialect.name == "postgresql" else "DATETIME"
        for name, ddl in (
            ("estimated_value", "FLOAT"),
            ("raw_json", "TEXT"),
            ("pdf_traps_json", "TEXT"),
            ("pdf_brands_json", "TEXT"),
            ("pdf_td_synnex_tier", "VARCHAR(16)"),
            ("pdf_attachments_parsed", "INTEGER"),
            ("pdf_parsed_at", ts),
            ("pdf_checked_at", ts),
            ("backfill", "BOOLEAN"),              # E-Rate catch-up leads (scanner/erate/backfill.py)
            ("backfill_reason", "TEXT"),
            ("backfill_promoted_at", ts),
            ("backfill_promoted_reason", "TEXT"),
        ):
            if name not in cols:
                conn.execute(text(f"ALTER TABLE opportunities ADD COLUMN {name} {ddl}"))
        for name, ddl in (("award_date", ts), ("amendment_status", "VARCHAR(16)"),   # Gap 6 / Gap 2
                          ("awardee", "VARCHAR(255)"), ("awardee_uei", "VARCHAR(32)"),   # Award watch
                          ("award_number", "VARCHAR(64)")):
            if name not in cols:
                conn.execute(text(f"ALTER TABLE opportunities ADD COLUMN {name} {ddl}"))
        # Manual ingest provenance and TD SYNNEX line-card tags (nullable; nothing rewritten).
        for name, ddl in (
            ("manual_ingest", "BOOLEAN"),
            ("ingested_by", "VARCHAR(64)"),
            ("ingested_at", ts),
            ("ingest_origin", "VARCHAR(32)"),
            ("ingest_portal", "VARCHAR(64)"),
        ):
            if name not in cols:
                conn.execute(text(f"ALTER TABLE opportunities ADD COLUMN {name} {ddl}"))
        app_settings.create(conn, checkfirst=True)
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_opportunities_amendment_status "
                          "ON opportunities (amendment_status)"))
        score_cols = {c["name"] for c in inspect(conn).get_columns("scores")}
        for name, ddl in (
            ("lane", "VARCHAR(8)"),
            ("pursuit", "VARCHAR(16)"),
            ("flags", "JSON"),
            ("location_confidence", "VARCHAR(8)"),
            ("location_note", "VARCHAR(128)"),
        ):
            if name not in score_cols:
                conn.execute(text(f"ALTER TABLE scores ADD COLUMN {name} {ddl}"))
        for name in ("lane", "pursuit"):
            conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_scores_{name} ON scores ({name})"))
        conn.execute(text(
            "UPDATE opportunities SET sam_notice_id = notice_id "
            "WHERE sam_notice_id IS NULL OR sam_notice_id = ''"))
        conn.execute(text(
            "UPDATE opportunities SET alert_version = COALESCE(version, 1) "
            "WHERE alert_version IS NULL"))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_opportunities_sam_notice_id "
            "ON opportunities (sam_notice_id)"))
        if "rejections" not in inspect(conn).get_table_names():
            rejections.create(conn)
        fb_cols = {c["name"] for c in inspect(conn).get_columns("feedback")}
        if "on_behalf_of" not in fb_cols:
            conn.execute(text("ALTER TABLE feedback ADD COLUMN on_behalf_of VARCHAR(64)"))
        # Undo on a bot's status (additive, nullable; nothing is rewritten).
        fb_ts = "TIMESTAMP WITH TIME ZONE" if conn.dialect.name == "postgresql" else "DATETIME"
        if "undone_at" not in fb_cols:
            conn.execute(text(f"ALTER TABLE feedback ADD COLUMN undone_at {fb_ts}"))
        if "undone_by" not in fb_cols:
            conn.execute(text("ALTER TABLE feedback ADD COLUMN undone_by VARCHAR(64)"))
        if "webhook_cursors" not in inspect(conn).get_table_names():
            webhook_cursors.create(conn)
        # Research library columns on bid_facts (additive, nullable).
        if "bid_facts" in inspect(conn).get_table_names():
            bf_cols = {c["name"] for c in inspect(conn).get_columns("bid_facts")}
            if "notice_version" not in bf_cols:
                conn.execute(text("ALTER TABLE bid_facts ADD COLUMN notice_version INTEGER"))
            if "subject" not in bf_cols:
                conn.execute(text("ALTER TABLE bid_facts ADD COLUMN subject VARCHAR(160)"))
            if "agency_excerpt" not in bf_cols:
                conn.execute(text("ALTER TABLE bid_facts ADD COLUMN agency_excerpt TEXT"))
            if "resolved_on_behalf_of" not in bf_cols:
                conn.execute(text("ALTER TABLE bid_facts ADD COLUMN resolved_on_behalf_of VARCHAR(64)"))
            if "partner_finder_tried" not in bf_cols:
                conn.execute(text("ALTER TABLE bid_facts ADD COLUMN partner_finder_tried TEXT"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_bid_facts_subject ON bid_facts (subject)"))
        # Subscriptions: a bot's own signing secret and opt-in Bearer header (additive).
        if "bot_subscriptions" in inspect(conn).get_table_names():
            sub_cols = {c["name"] for c in inspect(conn).get_columns("bot_subscriptions")}
            if "signing_secret" not in sub_cols:
                conn.execute(text("ALTER TABLE bot_subscriptions ADD COLUMN signing_secret TEXT"))
            if "send_bearer" not in sub_cols:
                conn.execute(text("ALTER TABLE bot_subscriptions ADD COLUMN send_bearer BOOLEAN"))
        # Outreach & Quotes: new tables only (create_all makes them too; this
        # keeps ensure_schema alone enough on an older database).
        have = set(inspect(conn).get_table_names())
        for t in (outreach_contacts, outreach_messages, outreach_gates):
            if t.name not in have:
                t.create(conn)
        # Distributor credit lines and quote requests: new tables only.
        # Lines first; quotes reference them.
        for t in (distributor_lines, distributor_quotes):
            if t.name not in have:
                t.create(conn)
        # Expiring-contract radar (USAspending). New tables only; notices are not altered.
        for t in (recompetes, recompete_sync_runs):
            if t.name not in have:
                t.create(conn)
        # Award intelligence caches (USAspending) and line card tags: new tables only.
        for t in (award_details, usaspending_cache, notice_linecard_tags):
            if t.name not in have:
                t.create(conn)
        # Line-card tier (direct / shared / none). Nullable column on the tag
        # table only; opportunity rows are not altered.
        if "notice_linecard_tags" in inspect(conn).get_table_names():
            lc_cols = {c["name"] for c in inspect(conn).get_columns("notice_linecard_tags")}
            if "line_card_tier" not in lc_cols:
                conn.execute(text(
                    "ALTER TABLE notice_linecard_tags ADD COLUMN line_card_tier VARCHAR(16)"))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_notice_linecard_tags_line_card_tier "
                "ON notice_linecard_tags (line_card_tier)"))
        # Alert dedupe / per-channel retries (additive, nullable; nothing is rewritten).
        retry = (("email_attempts", "INTEGER"), ("webhook_attempts", "INTEGER"), ("email_at", ts), ("webhook_at", ts))
        for table, extra in (("deadline_alerts", (("slot", "VARCHAR(64)"),) + retry),
                             ("site_visit_alerts", retry), ("watch_events", retry)):
            if table not in inspect(conn).get_table_names():
                continue
            have = {c["name"] for c in inspect(conn).get_columns(table)}
            for name, ddl in extra:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
        # Readiness: two hardware steps (Dec 22).
        if "opportunity_readiness" in inspect(conn).get_table_names():
            have = {c["name"] for c in inspect(conn).get_columns("opportunity_readiness")}
            for name in ("has_bid_pricing", "has_gsa_check"):
                if name not in have:
                    conn.execute(text(f"ALTER TABLE opportunity_readiness ADD COLUMN {name} BOOLEAN"))
        # Distributors: the brands each one carries (Dec 22, sourcing verdict).
        if "distributor_lines" in inspect(conn).get_table_names() and "brands" not in {
                c["name"] for c in inspect(conn).get_columns("distributor_lines")}:
            conn.execute(text("ALTER TABLE distributor_lines ADD COLUMN brands TEXT"))
        # Summaries: which instructions wrote each one, and failures in a row (Dec 22).
        if "notice_summaries" in inspect(conn).get_table_names():
            have = {c["name"] for c in inspect(conn).get_columns("notice_summaries")}
            for name, ddl in (("prompt_hash", "VARCHAR(16)"), ("fail_count", "INTEGER")):
                if name not in have:
                    conn.execute(text(f"ALTER TABLE notice_summaries ADD COLUMN {name} {ddl}"))
        # Menu with abstain (shadow): Jev's lane pick.
        if "jev_assessments" in inspect(conn).get_table_names():
            have = {c["name"] for c in inspect(conn).get_columns("jev_assessments")}
            for name, ddl in (("lane", "VARCHAR(16)"), ("lane_confidence", "FLOAT"), ("lane_margin", "FLOAT"),
                              ("cots_it", "FLOAT"), ("brief_hash", "VARCHAR(16)")):
                if name not in have:
                    conn.execute(text(f"ALTER TABLE jev_assessments ADD COLUMN {name} {ddl}"))
        # Recheck before acting: which notice version a status or proposal was made on.
        for table in ("feedback", "status_proposals"):
            if table in inspect(conn).get_table_names() and "notice_version" not in {
                    c["name"] for c in inspect(conn).get_columns(table)}:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN notice_version INTEGER"))
        # Bots may mark a bid submitted: who made the latest mark (additive, nullable).
        if "submitted_bids" in inspect(conn).get_table_names() and "marked_by" not in {
                c["name"] for c in inspect(conn).get_columns("submitted_bids")}:
            conn.execute(text("ALTER TABLE submitted_bids ADD COLUMN marked_by VARCHAR(64)"))
        if "submitted_bids" in inspect(conn).get_table_names() and "before_bot" not in {
                c["name"] for c in inspect(conn).get_columns("submitted_bids")}:
            conn.execute(text("ALTER TABLE submitted_bids ADD COLUMN before_bot " +
                              ("JSONB" if conn.dialect.name == "postgresql" else "JSON")))
        if "submitted_bids" in inspect(conn).get_table_names():
            have = {c["name"] for c in inspect(conn).get_columns("submitted_bids")}
            for name, ddl in (("kind", "VARCHAR(16)"), ("stale_at", ts), ("stale_by", "VARCHAR(64)"),
                              ("stale_note", "TEXT")):
                if name not in have:
                    conn.execute(text(f"ALTER TABLE submitted_bids ADD COLUMN {name} {ddl}"))
        # SAM.gov cancellation & amendment sync, fit-note staleness (additive, nullable).
        sync_cols = {
            "opportunities": (("sam_cancelled_at", ts), ("sam_archived_at", ts),
                              ("sam_cancel_reason", "VARCHAR(255)"), ("amended_at", ts)),
            "notice_watch": (("cancelled_at", ts), ("archived_at", ts), ("not_found_count", "INTEGER"),
                             ("gone_at", ts)),
            "annotations": (("notice_version", "INTEGER"),),
        }
        tables = set(inspect(conn).get_table_names())
        for table, extra in sync_cols.items():
            if table not in tables:
                continue
            have = {c["name"] for c in inspect(conn).get_columns(table)}
            for name, ddl in extra:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
        if "notification_failures" in inspect(conn).get_table_names() and "alert_version" not in {
                c["name"] for c in inspect(conn).get_columns("notification_failures")}:
            conn.execute(text("ALTER TABLE notification_failures ADD COLUMN alert_version INTEGER"))
        # Alert rows from before the slot column: copy the slot from the deadline row they
        # point at (alert bookkeeping only; deadlines and leads are not touched).
        if "deadline_alerts" in inspect(conn).get_table_names() and "notice_deadlines" in inspect(conn).get_table_names():
            conn.execute(text(
                "UPDATE deadline_alerts SET slot = COALESCE((SELECT nd.slot FROM notice_deadlines nd "
                "WHERE nd.id = deadline_alerts.deadline_id), '') WHERE slot IS NULL"))
        # GPR board-sync log (scanner.gpr_scraper). New table only; no lead is rewritten.
        if "gpr_sync_runs" not in inspect(conn).get_table_names():
            gpr_sync_runs.create(conn)
        sled_sync_runs.create(conn, checkfirst=True)
        # Bid readiness checklist and hygiene archive (scanner.readiness). New tables only.
        have = set(inspect(conn).get_table_names())
        if "portals" not in have:
            portals.create(conn)
        if portal_email_receipts.name not in have:
            portal_email_receipts.create(conn)
        for t in (opportunity_readiness, opportunity_hygiene_audit):
            if t.name not in have:
                t.create(conn)
        # Attachment PDF trap pre-parser: new tables only; leads are not altered.
        for t in (lead_attachments, attachment_sync_runs):
            if t.name not in have:
                t.create(conn)
        if "lead_attachments" in have:
            la_cols = {c["name"] for c in inspect(conn).get_columns("lead_attachments")}
            for name in ("max_pages_used", "max_chars_used"):
                if name not in la_cols:
                    conn.execute(text(f"ALTER TABLE lead_attachments ADD COLUMN {name} INTEGER"))
        # Waiting on Julio: new tables only; leads and statuses are not altered.
        action_items.create(conn, checkfirst=True)
        action_events.create(conn, checkfirst=True)
        # Contract work record: new tables only; leads, facts and statuses are not altered.
        contract_work_records.create(conn, checkfirst=True)
        contract_work_record_history.create(conn, checkfirst=True)
        # Dec 27: the status box; Dec 31: date and link overrides (nullable columns; nothing is rewritten).
        wr_cols = {c["name"] for c in inspect(conn).get_columns("contract_work_records")}
        for name, ddl in (("last_action", "TEXT"), ("waiting_on", "TEXT"), ("next_step_due", "VARCHAR(10)"),
                          ("status_box_by", "VARCHAR(64)"), ("status_box_at", ts),
                          ("question_channel", "VARCHAR(16)"),
                          ("due_override", ts), ("due_override_by", "VARCHAR(64)"), ("due_override_at", ts),
                          ("qa_deadline_override", ts), ("qa_deadline_override_by", "VARCHAR(64)"),
                          ("qa_deadline_override_at", ts),
                          ("link_override", "TEXT"), ("link_override_by", "VARCHAR(64)"),
                          ("link_override_at", ts), ("link_override_note", "TEXT"),
                          ("link_manual", "TEXT"), ("link_manual_by", "VARCHAR(64)"),
                          ("link_manual_at", ts), ("link_manual_note", "TEXT"),
                          ("portal_login_confirmed_at", ts), ("portal_login_confirmed_by", "VARCHAR(64)"),
                          ("portal_login_note", "TEXT"), ("portal_name", "VARCHAR(200)"), ("portal_url", "TEXT")):
            if name not in wr_cols:
                conn.execute(text(f"ALTER TABLE contract_work_records ADD COLUMN {name} {ddl}"))
        portal_login_alerts.create(conn, checkfirst=True)      # portal login guard: new table only
        # Blockers and drafts per contract (Dec 26): new tables only.
        contract_blockers.create(conn, checkfirst=True)
        contract_drafts.create(conn, checkfirst=True)
        # Dec 26: who each draft is for (its mailbox comes from SCANNER_DRAFT_MAILBOXES).
        if "for_person" not in {c["name"] for c in inspect(conn).get_columns("contract_drafts")}:
            conn.execute(text("ALTER TABLE contract_drafts ADD COLUMN for_person VARCHAR(64)"))
        # Dec 30: one-approval sending (nullable columns, new tables; nothing is rewritten).
        cd_cols = {c["name"] for c in inspect(conn).get_columns("contract_drafts")}
        for name, ddl in (("content_by", "VARCHAR(64)"), ("ready_by", "VARCHAR(64)"), ("ready_at", ts),
                          ("needs_work", "VARCHAR(500)"), ("reply_to_message_id", "VARCHAR(998)"),
                          ("gmail_thread_id", "VARCHAR(64)"), ("attachment_ids", "JSON"),
                          ("lane_reasons", "JSON"), ("lane_checked_at", ts)):
            if name not in cd_cols:
                conn.execute(text(f"ALTER TABLE contract_drafts ADD COLUMN {name} {ddl}"))
        for t in (draft_sends, draft_send_events, send_stop_list, send_switch, inbound_emails, send_digests):
            t.create(conn, checkfirst=True)
        ds_cols = {c["name"] for c in inspect(conn).get_columns("draft_sends")}
        for name, ddl in (("on_behalf_of", "VARCHAR(64)"), ("instruction_quote", "TEXT"), ("instruction_at", ts),
                          ("send_now", "BOOLEAN"), ("lane", "BOOLEAN"), ("sent_subject", "TEXT"),
                          ("sent_body", "TEXT"), ("digest_day", "VARCHAR(10)")):
            if name not in ds_cols:
                conn.execute(text(f"ALTER TABLE draft_sends ADD COLUMN {name} {ddl}"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_draft_sends_digest_day ON draft_sends (digest_day)"))
        contract_item_history.create(conn, checkfirst=True)
        team_profiles.create(conn, checkfirst=True)
        # Dec 26: prescreen verdicts remember which prompt made them, so a better prompt re-asks.
        if "prompt_version" not in {c["name"] for c in inspect(conn).get_columns("prescreen_results")}:
            conn.execute(text("ALTER TABLE prescreen_results ADD COLUMN prompt_version INTEGER"))


def _wait_for_postgres(db, timeout: float = 180) -> None:
    """Docker may start us before Postgres finishes crash recovery on a host reboot."""
    if db.dialect.name != "postgresql":
        return
    deadline = time.monotonic() + timeout
    first = True
    while True:
        try:
            with db.connect() as conn:
                conn.exec_driver_sql("SELECT 1")
            return
        except OperationalError as exc:
            # libpq can omit the SQLSTATE for a failure during the handshake.
            state = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            retry = state in ("57P03", "08001", "08006") if state else any(
                s in str(exc.orig).lower() for s in (
                    "database system is starting up", "not yet accepting connections",
                    "database system is in recovery mode", "connection refused",
                    "temporary failure in name resolution", "timeout expired",
                )
            )
            remaining = deadline - time.monotonic()
            if not retry or remaining <= 0:
                raise
            if first:
                print("Waiting for PostgreSQL to accept connections.", flush=True)
                first = False
            time.sleep(min(5, remaining))


def _backfill_submitted_kinds() -> None:
    """Sort submitted rows into bids and market research responses. One small query
    when there is nothing to do, and a failure never stops a start."""
    try:
        from .submitted import backfill_kinds
        backfill_kinds()
    except Exception:
        logging.getLogger(__name__).exception("sorting submitted bids into bids and responses failed")


def init_db() -> None:
    _wait_for_postgres(engine)
    # The api and worker containers start together; if both try to create the
    # tables at the same moment one of them can lose the race. Just retry.
    for attempt in range(5):
        try:
            metadata.create_all(engine)
            ensure_schema()
            from .distributors import seed_lines
            seed_lines()
            from .merge import merge_duplicate_solicitations
            merge_duplicate_solicitations()
            _backfill_submitted_kinds()
            return
        except Exception:
            if attempt == 4:
                raise
            time.sleep(2 + attempt * 2)
