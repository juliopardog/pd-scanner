"""Fold duplicate solicitation rows into the one we already track.

Older data stored every SAM notice id as its own opportunity, so an amendment
showed up twice. This puts them back together without throwing away feedback,
scores, or the fact that an alert already went out.
"""
from __future__ import annotations

from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError

from .db import (
    annotations, as_utc, award_watch, bid_facts, debrief_requests, decisions, document_checks, engine, feedback, jev_assessments, notice_aliases, rejections,
    notice_documents, notification_failures, notifications, opportunities,
    distributor_quotes, opportunity_versions, outreach_contacts, outreach_gates, outreach_messages,
    portal_email_receipts, score_history, scores,
    status_approvals, status_proposals, submitted_bids, utcnow,
)
from .identity import key_for_row, material_changed, origin_key, recency_key

# Columns an amendment may overwrite. The permanent notice id and first_seen_at
# stay, so links and history keep working.
UPDATABLE = (
    "solicitation_number", "title", "department", "subtier", "office", "posted_at",
    "type", "base_type", "set_aside_code", "set_aside", "response_deadline",
    "naics", "psc", "pop_city", "pop_state", "pop_zip", "office_state", "active",
    "contact_name", "contact_email", "contact_phone", "link", "description",
    "source", "content_hash", "award_amount", "sam_notice_id", "pop_country",
    "award_date", "awardee", "awardee_uei", "award_number",
)


def remember_alias(conn, sam_notice_id: str | None, canonical_id: str) -> None:
    """Point a SAM notice id at the opportunity we keep."""
    if not sam_notice_id or sam_notice_id == canonical_id:
        return
    current = conn.execute(select(notice_aliases.c.notice_id)
                           .where(notice_aliases.c.sam_notice_id == sam_notice_id)).scalar()
    if current is None:
        conn.execute(insert(notice_aliases).values(sam_notice_id=sam_notice_id, notice_id=canonical_id))
    elif current != canonical_id:
        conn.execute(update(notice_aliases).where(notice_aliases.c.sam_notice_id == sam_notice_id)
                     .values(notice_id=canonical_id))


def _better_score(challenger, incumbent) -> bool:
    """Prefer a live score over one we only kept to hide a duplicate notice."""
    def rank(row) -> tuple:
        return (row.rejected_by != "duplicate", row.score or 0)
    return rank(challenger) > rank(incumbent)


def _move_scores(conn, dup_id: str, canonical_id: str) -> None:
    rows = list(conn.execute(select(scores).where(scores.c.notice_id == dup_id)))
    for row in rows:
        kept = conn.execute(select(scores).where(
            scores.c.notice_id == canonical_id, scores.c.profile_id == row.profile_id)).first()
        if kept is None:
            conn.execute(update(scores).where(scores.c.id == row.id)
                         .values(notice_id=canonical_id, profile_hash="stale"))
        elif _better_score(row, kept):
            conn.execute(delete(scores).where(scores.c.id == kept.id))
            conn.execute(update(scores).where(scores.c.id == row.id)
                         .values(notice_id=canonical_id, profile_hash="stale"))
        else:
            conn.execute(delete(scores).where(scores.c.id == row.id))
    conn.execute(update(scores).where(scores.c.notice_id == canonical_id).values(profile_hash="stale"))


def _move_unique(conn, table, dup_id: str, canonical_id: str, extra) -> None:
    """Re-point rows, dropping ones that would collide on `extra` columns."""
    rows = list(conn.execute(select(table).where(table.c.notice_id == dup_id)))
    for row in rows:
        clash = select(table.c.id).where(table.c.notice_id == canonical_id)
        for column in extra:
            clash = clash.where(column == row._mapping[column.name])
        if conn.execute(clash).first():
            conn.execute(delete(table).where(table.c.id == row.id))
        else:
            conn.execute(update(table).where(table.c.id == row.id).values(notice_id=canonical_id))


def _move_pk(conn, table, dup_id: str, canonical_id: str) -> None:
    """document_checks and jev_assessments use notice_id as their primary key."""
    dup = conn.execute(select(table).where(table.c.notice_id == dup_id)).first()
    if dup is None:
        return
    kept = conn.execute(select(table.c.notice_id).where(table.c.notice_id == canonical_id)).first()
    if kept is not None:
        conn.execute(delete(table).where(table.c.notice_id == dup_id))
        return
    conn.execute(update(table).where(table.c.notice_id == dup_id).values(notice_id=canonical_id))


def _move_debrief(conn, dup_id: str, canonical_id: str) -> None:
    """A debrief reminder moves with its deadline row and that row's alert history,
    so the calendar and alerts keep it. If the canonical notice has its own
    reminder, that one stays and the duplicate's deadline is retired."""
    from .db import deadline_alerts, notice_deadlines, utcnow
    dup = conn.execute(select(debrief_requests).where(debrief_requests.c.notice_id == dup_id)).first()
    if dup is None:
        return
    rows = notice_deadlines.c.notice_id == dup_id
    slot = notice_deadlines.c.slot == "debrief"
    if conn.execute(select(debrief_requests.c.notice_id).where(debrief_requests.c.notice_id == canonical_id)).first():
        conn.execute(update(notice_deadlines).where(rows, slot).values(active=False, status="removed", superseded_at=utcnow()))
        conn.execute(delete(debrief_requests).where(debrief_requests.c.notice_id == dup_id))
        return
    ids = [r.id for r in conn.execute(select(notice_deadlines.c.id).where(rows, slot))]
    if ids:
        # the canonical notice can't hold another active debrief row (no reminder there)
        conn.execute(update(notice_deadlines).where(notice_deadlines.c.notice_id == canonical_id, slot)
                     .values(active=False, status="removed"))
        conn.execute(update(notice_deadlines).where(notice_deadlines.c.id.in_(ids)).values(notice_id=canonical_id))
        conn.execute(update(deadline_alerts).where(deadline_alerts.c.deadline_id.in_(ids))
                     .values(notice_id=canonical_id))
    conn.execute(update(debrief_requests).where(debrief_requests.c.notice_id == dup_id)
                 .values(notice_id=canonical_id))


def _move_outreach_gate(conn, dup_id: str, canonical_id: str) -> None:
    """outreach_gates is keyed by notice_id. Only the duplicate has one: move
    it. Both have one: keep the canonical row, take the EARLIER kill gate (the
    safer cut-off: a later one could let a real deadline slip by unnoticed) and
    fill a missing note from the duplicate; then drop the duplicate's row."""
    dup = conn.execute(select(outreach_gates).where(outreach_gates.c.notice_id == dup_id)).first()
    if dup is None:
        return
    kept = conn.execute(select(outreach_gates).where(outreach_gates.c.notice_id == canonical_id)).first()
    if kept is None:
        conn.execute(update(outreach_gates).where(outreach_gates.c.notice_id == dup_id)
                     .values(notice_id=canonical_id))
        return
    values: dict = {}
    if dup.kill_gate_at is not None and (kept.kill_gate_at is None
                                         or as_utc(dup.kill_gate_at) < as_utc(kept.kill_gate_at)):
        values.update(kill_gate_at=dup.kill_gate_at, kill_gate_all_day=dup.kill_gate_all_day)
    if not kept.note and dup.note:
        values["note"] = dup.note
    if values:
        values.update(updated_by="merge", updated_at=utcnow())
        conn.execute(update(outreach_gates).where(outreach_gates.c.notice_id == canonical_id).values(**values))
    conn.execute(delete(outreach_gates).where(outreach_gates.c.notice_id == dup_id))


def _repoint(conn, dup_id: str, canonical_id: str) -> None:
    # Every table with a foreign key to opportunities must move here, or the
    # duplicate's delete fails (and with it init_db). Outreach contacts and
    # their messages are never dropped, only re-pointed.
    for table in (feedback, rejections, annotations, notification_failures, opportunity_versions, score_history,
                  bid_facts, status_proposals, status_approvals, outreach_contacts, outreach_messages, decisions,
                  distributor_quotes, portal_email_receipts):
        conn.execute(update(table).where(table.c.notice_id == dup_id).values(notice_id=canonical_id))
    _move_outreach_gate(conn, dup_id, canonical_id)
    _move_scores(conn, dup_id, canonical_id)
    _move_unique(conn, notifications, dup_id, canonical_id,
                 (notifications.c.profile_id, notifications.c.channel, notifications.c.notice_version))
    _move_unique(conn, notice_documents, dup_id, canonical_id, (notice_documents.c.resource_id,))
    _move_pk(conn, document_checks, dup_id, canonical_id)
    _move_pk(conn, jev_assessments, dup_id, canonical_id)
    _move_pk(conn, submitted_bids, dup_id, canonical_id)
    _move_debrief(conn, dup_id, canonical_id)
    _move_pk(conn, award_watch, dup_id, canonical_id)
    from .work_record import move_on_merge
    move_on_merge(conn, dup_id, canonical_id)
    from .contract_items import move_on_merge as move_items
    move_items(conn, dup_id, canonical_id)
    _move_rest(conn, dup_id, canonical_id)


def _move_rest(conn, dup_id: str, canonical_id: str) -> None:
    """Tables the merge used to leave behind on the deleted lead (Dec 26): Approvals
    items, attachments, watch and bot history, and the per-lead caches. History
    rows just move. One-row-per-lead tables keep the canonical lead's row and take
    the duplicate's only when the canonical lead has none."""
    from .db import (
        action_items, bid_briefs, bot_events, document_gates, lead_attachments, notice_linecard_tags,
        notice_summaries, notice_watch, opportunity_hygiene_audit, opportunity_readiness, portal_login_alerts,
        prescreen_results, value_estimates, watch_events,
    )
    for table in (action_items, watch_events, bot_events, prescreen_results, opportunity_hygiene_audit):
        conn.execute(update(table).where(table.c.notice_id == dup_id).values(notice_id=canonical_id))
    _move_unique(conn, lead_attachments, dup_id, canonical_id, (lead_attachments.c.source_url,))
    _move_unique(conn, portal_login_alerts, dup_id, canonical_id, (portal_login_alerts.c.threshold,))
    for table in (opportunity_readiness, notice_watch, notice_summaries, value_estimates, notice_linecard_tags,
                  document_gates, bid_briefs):
        _move_pk(conn, table, dup_id, canonical_id)
    _move_deadlines(conn, dup_id, canonical_id)


def _move_deadlines(conn, dup_id: str, canonical_id: str) -> None:
    """Deadlines other than the debrief (that one moves with its reminder). A date
    Julio entered by hand on the duplicate moves when the canonical lead has no
    active hand-entered date of that kind; everything else on the duplicate is
    retired, since the next scan syncs the canonical lead's dates from its source."""
    from .db import notice_deadlines as nd
    rows = conn.execute(select(nd).where(nd.c.notice_id == dup_id, nd.c.slot != "debrief",
                                         nd.c.active.is_(True))).all()
    for r in rows:
        if r.source == "manual" and conn.execute(select(nd.c.id).where(
                nd.c.notice_id == canonical_id, nd.c.kind == r.kind, nd.c.slot == r.slot,
                nd.c.source == "manual", nd.c.active.is_(True))).first() is None:
            conn.execute(update(nd).where(nd.c.id == r.id).values(notice_id=canonical_id))
        else:
            conn.execute(update(nd).where(nd.c.id == r.id).values(
                active=False, status="removed", superseded_at=utcnow()))


def _adopt(conn, canonical_id: str, latest: dict, now) -> None:
    """Make the canonical row carry the newest posting's content."""
    if latest["notice_id"] == canonical_id:
        return
    current = dict(conn.execute(select(opportunities)
                                .where(opportunities.c.notice_id == canonical_id)).one()._mapping)
    from .ingest import _snapshot
    _snapshot(conn, canonical_id, now)
    material = material_changed(current, latest)
    version = max(current.get("version") or 1, latest.get("version") or 1) + 1
    alert = (current.get("alert_version") or current.get("version") or 1) + (1 if material else 0)
    values = {k: latest.get(k) for k in UPDATABLE}
    if values.get("description") is None:
        values["description"] = current.get("description")
    for k in ("award_amount", "award_date", "awardee", "awardee_uei", "award_number"):
        if values.get(k) is None:
            values[k] = current.get(k)
    values.update(
        version=version, alert_version=alert, updated_at=now,
        sam_notice_id=latest.get("sam_notice_id") or latest["notice_id"],
    )
    conn.execute(update(opportunities).where(opportunities.c.notice_id == canonical_id).values(**values))
    # The files for the amendment live on the new SAM id. Re-read them.
    conn.execute(update(document_checks).where(document_checks.c.notice_id == canonical_id)
                 .values(notice_version=0))


def _silence_already_alerted(conn, canonical_id: str) -> None:
    """Don't announce a merged amendment that one of its notice ids already sent.

    A bookkeeping row (status skipped, original send time) blocks the next
    cycle from treating it as unseen. A solicitation nobody was told about is
    left alone, so the first real alert can still go out.
    """
    rows = list(conn.execute(select(notifications).where(notifications.c.notice_id == canonical_id)))
    if not rows:
        return
    alert_version = conn.execute(select(opportunities.c.alert_version)
                                 .where(opportunities.c.notice_id == canonical_id)).scalar() or 1
    seen: set[tuple] = set()
    for row in rows:
        key = (row.profile_id, row.channel)
        if key in seen:
            continue
        seen.add(key)
        versions = [r.notice_version for r in rows if (r.profile_id, r.channel) == key]
        if alert_version in versions:
            continue
        sent_at = max((r.sent_at for r in rows if (r.profile_id, r.channel) == key and r.sent_at), default=None)
        try:
            with conn.begin_nested():
                conn.execute(insert(notifications).values(
                    notice_id=canonical_id, profile_id=row.profile_id, channel=row.channel,
                    kind="updated" if alert_version > 1 else "new",
                    notice_version=alert_version, status="skipped",
                    detail="already alerted; merged with another posting of the same solicitation",
                    sent_at=sent_at or utcnow()))
        except IntegrityError:
            pass


def _merge(conn) -> dict:
    cols = (
        opportunities.c.notice_id, opportunities.c.solicitation_number,
        opportunities.c.department, opportunities.c.subtier, opportunities.c.first_seen_at,
        opportunities.c.posted_at, opportunities.c.updated_at, opportunities.c.source,
    )
    from .leads import is_lead_source
    groups: dict[tuple, list] = {}
    for row in conn.execute(select(*cols)):
        if is_lead_source(row.source):
            continue
        key = key_for_row(dict(row._mapping))
        if key is not None:
            groups.setdefault(key, []).append(row.notice_id)
    removed = groups_merged = 0
    now = utcnow()
    for ids in groups.values():
        if len(ids) < 2:
            continue
        full = {r.notice_id: dict(r._mapping) for r in conn.execute(
            select(opportunities).where(opportunities.c.notice_id.in_(ids)))}
        if len(full) < 2:
            continue
        canonical = min(full.values(), key=origin_key)
        latest = max(full.values(), key=recency_key)
        canon_id = canonical["notice_id"]
        groups_merged += 1
        for dup_id, dup in full.items():
            if dup_id == canon_id:
                continue
            _repoint(conn, dup_id, canon_id)
            conn.execute(update(notice_aliases).where(notice_aliases.c.notice_id == dup_id)
                         .values(notice_id=canon_id))
            remember_alias(conn, dup_id, canon_id)
            remember_alias(conn, dup.get("sam_notice_id"), canon_id)
            conn.execute(delete(opportunities).where(opportunities.c.notice_id == dup_id))
            removed += 1
        _adopt(conn, canon_id, latest, now)
        _silence_already_alerted(conn, canon_id)
    return {"groups": groups_merged, "removed": removed}


def merge_duplicate_solicitations() -> dict:
    """One opportunity per solicitation number + agency. Idempotent."""
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            # Api and worker both run this at startup. Take the lock before reading
            # so the two of them don't each try to delete the same row.
            conn.execute(text("SELECT pg_advisory_xact_lock(5823901)"))
        out = _merge(conn)
        # Recheck before acting: an amendment makes a bot's held no-bid or pending
        # proposal stale (scanner/recheck.py). Same transaction, after the merge.
        from .recheck import sweep
        stale = sweep(conn)
        if stale["statuses"] or stale["proposals"]:
            out["stale"] = stale
        return out
