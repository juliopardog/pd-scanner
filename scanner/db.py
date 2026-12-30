[... earlier output omitted: 1057 lines, 56115 characters dropped from the start ...]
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
# from the lead and the deadline tables, never copied here. Every overwrite also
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
    Column("updated_by", String(64), nullable=True),
    Column("created_at", DateTime(timezone=True), default=utcnow),
    Column("updated_at", DateTime(timezone=True), default=utcnow),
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
        # Dec 27: the status box (nullable columns; nothing is rewritten).
        wr_cols = {c["name"] for c in inspect(conn).get_columns("contract_work_records")}
        for name, ddl in (("last_action", "TEXT"), ("waiting_on", "TEXT"), ("next_step_due", "VARCHAR(10)"),
                          ("status_box_by", "VARCHAR(64)"), ("status_box_at", ts),
                          ("question_channel", "VARCHAR(16)")):
            if name not in wr_cols:
                conn.execute(text(f"ALTER TABLE contract_work_records ADD COLUMN {name} {ddl}"))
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
            return
        except Exception:
            if attempt == 4:
                raise
            time.sleep(2 + attempt * 2)
