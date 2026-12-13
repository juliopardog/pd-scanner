[... earlier output omitted: 609 lines, 27055 characters dropped from the start ...]
            summary = _amend_summary(conn, d)
            d.pop("description", None)
            d.pop("active", None)
            item = {k: (_iso(v) if isinstance(v, datetime) else v) for k, v in d.items()}
            item["change_summary"] = summary
            amended.append(item)
        dropped_rows = conn.execute(
            select(score_history, opportunities.c.title, opportunities.c.response_deadline,
                   scores.c.pursuit)
            .join(opportunities, opportunities.c.notice_id == score_history.c.notice_id)
            .join(scores, and_(scores.c.notice_id == score_history.c.notice_id,
                               scores.c.profile_id == score_history.c.profile_id))
            .where(score_history.c.profile_id == pid, score_history.c.scored_at >= since,
                   score_history.c.prev_bucket.in_(USEFUL), score_history.c.bucket == "not_useful")
            .order_by(score_history.c.id.desc()).limit(200)).all()
        seen, dropped = set(), []
        for r in dropped_rows:
            if r.notice_id not in seen:
                seen.add(r.notice_id)
                dropped.append(_row(r))
        title_of = opportunities.c.title.label("title")
        sent = conn.execute(select(notifications, title_of)
                            .join(opportunities, opportunities.c.notice_id == notifications.c.notice_id, isouter=True)
                            .where(notifications.c.sent_at >= since)
                            .order_by(notifications.c.id.desc()).limit(300)).all()
        failed = conn.execute(select(notification_failures, title_of)
                              .join(opportunities, opportunities.c.notice_id == notification_failures.c.notice_id,
                                    isouter=True)
                              .where(notification_failures.c.failed_at >= since)
                              .order_by(notification_failures.c.id.desc()).limit(300)).all()
        fb = conn.execute(select(feedback, title_of)
                          .join(opportunities, opportunities.c.notice_id == feedback.c.notice_id)
                          .where(feedback.c.created_at >= since).order_by(feedback.c.id.desc()).limit(300)).all()
        an = conn.execute(select(annotations, title_of)
                          .join(opportunities, opportunities.c.notice_id == annotations.c.notice_id)
                          .where(annotations.c.created_at >= since)
                          .order_by(annotations.c.id.desc()).limit(300)).all()
        props = conn.execute(select(proposals).where(proposals.c.created_at >= since)
                             .order_by(proposals.c.id.desc()).limit(100)).all()
        reviews = conn.execute(select(proposal_reviews).where(proposal_reviews.c.decided_at >= since)
                               .order_by(proposal_reviews.c.id.desc()).limit(100)).all()
        # Morning KPI counts are bids only. The match lists returned below stay
        # complete, including capture leads, so the activity log still shows them.
        bids_only = or_(scores.c.pursuit.is_(None), scores.c.pursuit != "capture")
        due_soon = conn.execute(select(func.count()).select_from(join).where(
            scores.c.profile_id == pid, scores.c.bucket.in_(USEFUL), bids_only,
            opportunities.c.response_deadline >= now,
            opportunities.c.response_deadline <= now + timedelta(days=7))).scalar() or 0

    cycles = [_row(r) for r in cyc]
    new_items = [_row(r) for r in new]

    def _bid(row: dict) -> bool:
        return row.get("pursuit") != "capture"

    return {
        "since": since.isoformat(), "since_source": source, "now": now.isoformat(), "profile": pid,
        "summary": {
            "cycles": sum(1 for c in cycles if c["job"] == "cycle"),
            "cycles_failed": sum(1 for c in cycles if c["job"] == "cycle" and c["status"] == "failed"),
            "new_interested": sum(1 for r in new_items if r["bucket"] == "interested" and _bid(r)),
            "new_maybe": sum(1 for r in new_items if r["bucket"] == "maybe" and _bid(r)),
            "amended": sum(1 for a in amended if _bid(a)),
            "dropped": sum(1 for d in dropped if _bid(d)),
            "due_7_days": due_soon,
            "emails_sent": sum(1 for r in sent if r.channel in ("email", "digest")),
            "webhooks_sent": sum(1 for r in sent if r.channel == "webhook" and r.status == "sent"),
            "alerts_failed": len(failed), "feedback": len(fb), "annotations": len(an),
            "proposals": len(props),
        },
        "runs": cycles,
        "new_matches": new_items,
        "amended_matches": amended,
        "dropped_matches": dropped,
        "notifications": {"sent": [_row(r) for r in sent], "failed": [_row(r) for r in failed]},
        "feedback": [_row(r) for r in fb],
        "annotations": [apply_annotation(_row(r)) for r in an],
        "proposals": [_row(r) for r in props],
        "proposal_reviews": [_row(r) for r in reviews],
    }


@app.get("/runs")
def list_runs(job: Optional[str] = None, status: Optional[str] = None,
              since: Optional[datetime] = None, until: Optional[datetime] = None,
              limit: int = Query(default=50, le=500), who: str = Depends(caller)) -> list[dict]:
    q = select(runs)
    if job:
        q = q.where(runs.c.job == job)
    if status:
        q = q.where(runs.c.status == status)
    if since:
        q = q.where(runs.c.started_at >= _utc_param(since))
    if until:
        q = q.where(runs.c.started_at <= _utc_param(until))
    with engine.connect() as conn:
        return [_row(r) for r in conn.execute(q.order_by(runs.c.started_at.desc(), runs.c.id.desc()).limit(limit))]


@app.get("/notifications")
def list_notifications(since: Optional[datetime] = None, until: Optional[datetime] = None,
                       notice_id: Optional[str] = None,
                       channel: Optional[Literal["email", "webhook", "digest"]] = None,
                       status: Optional[Literal["sent", "failed"]] = None,
                       limit: int = Query(default=200, le=1000), who: str = Depends(caller)) -> list[dict]:
    """Every alert: sent ones (notifications) and failed attempts (retried later)."""
    title_of = opportunities.c.title.label("title")
    out: list[dict] = []
    with engine.connect() as conn:
        if status in (None, "sent"):
            q = (select(notifications, title_of)
                 .join(opportunities, opportunities.c.notice_id == notifications.c.notice_id, isouter=True))
            for col, val in ((notifications.c.notice_id, notice_id), (notifications.c.channel, channel)):
                if val:
                    q = q.where(col == val)
            if since:
                q = q.where(notifications.c.sent_at >= _utc_param(since))
            if until:
                q = q.where(notifications.c.sent_at <= _utc_param(until))
            out += [{**_row(r), "at": _iso(r.sent_at)} for r in
                    conn.execute(q.order_by(notifications.c.id.desc()).limit(limit))]
        if status in (None, "failed"):
            f = notification_failures
            q = select(f, title_of).join(opportunities, opportunities.c.notice_id == f.c.notice_id, isouter=True)
            for col, val in ((f.c.notice_id, notice_id), (f.c.channel, channel)):
                if val:
                    q = q.where(col == val)
            if since:
                q = q.where(f.c.failed_at >= _utc_param(since))
            if until:
                q = q.where(f.c.failed_at <= _utc_param(until))
            out += [{**_row(r), "status": "failed", "at": _iso(r.failed_at)} for r in
                    conn.execute(q.order_by(f.c.id.desc()).limit(limit))]
    out.sort(key=lambda d: d["at"] or "", reverse=True)
    return out[:limit]


# -------------------------------------------------------- opportunities ---

@app.get("/opportunities")
def list_opportunities(
    who: str = Depends(caller),
    profile: Optional[str] = None,
    bucket: Optional[list[Literal["interested", "maybe", "not_useful"]]] = Query(default=None),
    track: Optional[str] = None,
    lane: Optional[list[str]] = Query(default=None, description="lanes, e.g. B or A* (profile intake.lanes)"),
    pursuit: Optional[Literal["bid", "capture"]] = Query(
        default=None, description="capture = Sources Sought/Presolicitation leads (not a bid yet)"),
    state: Optional[str] = None,
    min_score: float = 0,
    q: Optional[str] = Query(default=None, description="text search in title/description"),
    updated_since: Optional[datetime] = None,
    open_only: bool = True,
    include_description: bool = False,
    set_aside: Optional[list[str]] = Query(default=None, description="set-aside codes, e.g. SDVOSBC"),
    due_within_days: Optional[int] = Query(default=None, ge=0, le=3650),
    sort: Literal["score", "deadline", "posted", "updated", "jev"] = "score",
    labels: Optional[list[str]] = Query(default=None, description="latest feedback label, e.g. bid"),
    exclude_labels: Optional[list[str]] = Query(default=None, description="hide notices whose latest label is one of these, e.g. no_bid"),
    also_labels: Optional[list[str]] = Query(
        default=None, description="also list notices whose latest label is one of these, whatever their bucket, e.g. bid"),
    rejected: bool = Query(default=False, description="Julio's manual rejections only (every one, including closed)"),
    mine: bool = Query(default=False, description="labels mean the signed-in person's own answers; bot labels are ignored"),
    unanswered: bool = Query(default=False, description="only notices with no label yet (with mine: none of his own)"),
    limit: int = Query(default=50, le=500),
    offset: int = 0,
) -> dict:
    pid = _profile_id(profile)
    # A manual rejection stays listed after the score drops and after the deadline.
    if rejected:
        bucket = ["interested", "maybe", "not_useful"]
        open_only = False
        pursuit = None
    buckets = bucket or ["interested", "maybe"]
    from .credentials import owner_names
    latest, fbl = _latest_label(pid, owner_names() if mine else None)
    latest_rej = (select(rejections.c.notice_id, func.max(rejections.c.id).label("rid"))
                  .where(rejections.c.profile_id == pid).group_by(rejections.c.notice_id).subquery("latest_rej"))
    rej = rejections.alias("rej")
    cols = (SUMMARY_COLS + EXTRA_COLS
            + [fbl.c.label.label("label"), fbl.c.created_at.label("label_at"),
               fbl.c.author.label("label_author")]
            + [rej.c.reason.label("rejection_reason"), rej.c.note.label("rejection_note"),
               rej.c.author.label("rejection_author"), rej.c.created_at.label("rejection_at"),
               rej.c.notice_type.label("rejection_notice_type"), rej.c.score.label("rejection_score"),
               rej.c.profile_hash.label("rejection_profile_hash")]
            + _annotation_cols()
            + [jev_assessments.c.fit.label("jev_fit"), jev_assessments.c.flooring_main.label("jev_flooring_main"),
               jev_assessments.c.it_remote.label("jev_it_remote"), jev_assessments.c.line.label("jev_line")]
            + ([opportunities.c.description] if include_description else []))
    # A notice Julio marked (e.g. Bid) stays listed even when the scorer rated it lower.
    in_bucket = scores.c.bucket.in_(buckets)
    if also_labels and not rejected:
        in_bucket = or_(in_bucket, fbl.c.label.in_(also_labels))
    conds = [scores.c.profile_id == pid, in_bucket, scores.c.score >= min_score]
    if track:
        conds.append(scores.c.track == track)
    if lane:
        conds.append(scores.c.lane.in_(lane))
    if rejected:
        conds.append(fbl.c.label.in_(MANUAL_REJECTIONS))
    elif pursuit == "bid":
        # Early hard filters (untargeted set-aside, inactive, unsupported type,
        # awarded) return before a pursuit is chosen. Those rows stay on the
        # Bids list so Include not useful and a solicitation search still show
        # the rejection. Capture stays an exact match.
        conds.append(or_(scores.c.pursuit == "bid", scores.c.pursuit.is_(None)))
    elif pursuit:
        conds.append(scores.c.pursuit == pursuit)
    if state:
        conds.append(scores.c.resolved_state == state.upper())
    if q:
        like = f"%{q}%"
        alias_of = select(notice_aliases.c.notice_id).where(notice_aliases.c.sam_notice_id == q.strip())
        conds.append(or_(opportunities.c.title.ilike(like), opportunities.c.description.ilike(like),
                         opportunities.c.solicitation_number.ilike(like),
                         opportunities.c.notice_id == q.strip(),
                         opportunities.c.notice_id.in_(alias_of)))
    if updated_since:
        conds.append(opportunities.c.updated_at >= _utc_param(updated_since))
    if open_only:
        conds.append(or_(opportunities.c.response_deadline.is_(None),
                         opportunities.c.response_deadline >= func.now()))
    if set_aside:
        conds.append(opportunities.c.set_aside_code.in_([s.upper() for s in set_aside]))
    if due_within_days is not None:
        conds.append(opportunities.c.response_deadline <= datetime.now(timezone.utc) + timedelta(days=due_within_days))
        conds.append(opportunities.c.response_deadline >= datetime.now(timezone.utc))
    if labels:
        conds.append(fbl.c.label.in_(labels))
    if exclude_labels:
        conds.append(or_(fbl.c.label.is_(None), fbl.c.label.notin_(exclude_labels)))
    if unanswered:
        conds.append(fbl.c.label.is_(None))
    joined = (scores.join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
              .outerjoin(latest, latest.c.notice_id == scores.c.notice_id)
              .outerjoin(fbl, fbl.c.id == latest.c.fid)
              .outerjoin(latest_rej, latest_rej.c.notice_id == scores.c.notice_id)
              .outerjoin(rej, rej.c.id == latest_rej.c.rid)
              .outerjoin(jev_assessments, jev_assessments.c.notice_id == scores.c.notice_id))
    dl = opportunities.c.response_deadline
    order = {
        "score": [scores.c.score.desc(), dl.is_(None), dl],
        "deadline": [dl.is_(None), dl, scores.c.score.desc()],
        "posted": [opportunities.c.posted_at.desc(), scores.c.score.desc()],
        "updated": [opportunities.c.updated_at.desc(), scores.c.score.desc()],
        "jev": [jev_assessments.c.fit.is_(None), jev_assessments.c.fit.desc(), scores.c.score.desc()],
    }[sort]
    with engine.connect() as conn:
        total = conn.execute(select(func.count()).select_from(joined).where(and_(*conds))).scalar()
        rows = conn.execute(select(*cols).select_from(joined).where(and_(*conds))
                            .order_by(*order).limit(limit).offset(offset)).all()
    return {"profile": pid, "total": total, "limit": limit, "offset": offset,
            "items": [apply_opportunity(_row(r)) for r in rows]}


ALL_BUCKETS = ["interested", "maybe", "not_useful"]
BID_FIELDS = ("notice_id", "title", "solicitation_number", "source", "type", "set_aside_code", "naics",
              "response_deadline", "link", "score", "bucket", "track", "lane", "resolved_state",
              "label", "label_at", "label_author", "fit_score", "fit_author", "fit_bid_call")


@app.get("/command-center")
def command_center(profile: Optional[str] = None,
                   needs_limit: int = Query(default=25, ge=1, le=100),
                   bids_limit: int = Query(default=25, ge=1, le=100),
                   research_limit: int = Query(default=10, ge=1, le=50),
                   who: Who = Depends(auth_readonly)) -> dict:
    """One strictly read-only call for a command-center page (bots or Julio):

    - `needs_julio`: pending status proposals and open questions (GET /needs-julio);
    - `active_bids`: open leads Julio marked bid (his own answer or any bot's,
      which counts as his), soonest deadline first (the dashboard's Pursuing list, open only);
    - `research`: newest award_history / awards_check / competitor / partner facts and
      the newest USAspending award lookups.

    Writes nothing, not even the credential's last-used time or a "last seen" mark."""
    from . import bidrecord
    pid = _profile_id(profile)
    bids = list_opportunities(
        who=who.name, profile=pid, bucket=ALL_BUCKETS, track=None, lane=None, pursuit=None, state=None,
        min_score=0, q=None, updated_since=None, open_only=True, include_description=False, set_aside=None,
        due_within_days=None, sort="deadline", labels=["bid"], exclude_labels=None, also_labels=None,
        rejected=False, mine=True, unanswered=False, limit=bids_limit, offset=0)
    return {
        "profile": pid,
        "generated_at": utcnow().isoformat(),
        "needs_julio": bidrecord.needs_julio(limit=needs_limit),
        "active_bids": {"total": bids["total"], "limit": bids_limit,
                        "items": [{k: i.get(k) for k in BID_FIELDS} for i in bids["items"]]},
        "research": {"limit": research_limit, **bidrecord.recent_research(research_limit)},
    }


def canonical_notice_id(conn, notice_id: str) -> Optional[str]:
    """Our permanent id for a SAM notice id, including an amendment's new id."""
    hit = conn.execute(select(opportunities.c.notice_id)
                       .where(opportunities.c.notice_id == notice_id)).scalar()
    if hit:
        return hit
    return conn.execute(select(notice_aliases.c.notice_id)
                        .where(notice_aliases.c.sam_notice_id == notice_id)).scalar()


@app.get("/opportunities/{notice_id}")
def get_opportunity(notice_id: str, profile: Optional[str] = None, who: str = Depends(caller)) -> dict:
    pid = _profile_id(profile)
    with engine.connect() as conn:
        notice_id = canonical_notice_id(conn, notice_id) or notice_id
        opp = conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
        if not opp:
            raise HTTPException(404, "notice not found")
        sc = conn.execute(select(scores).where(scores.c.notice_id == notice_id, scores.c.profile_id == pid)).first()
        fb = conn.execute(select(feedback).where(feedback.c.notice_id == notice_id)
                          .order_by(feedback.c.id)).all()
        an = conn.execute(select(annotations).where(annotations.c.notice_id == notice_id)
                          .order_by(annotations.c.id)).all()
        versions = _versions(conn, dict(opp._mapping))
        hist = conn.execute(select(score_history).where(score_history.c.notice_id == notice_id,
                                                        score_history.c.profile_id == pid)
                            .order_by(score_history.c.id)).all()
    alerts = list_notifications(notice_id=notice_id, since=None, until=None, channel=None, status=None,
                                limit=200, who=who)
    docs = _documents(notice_id, include_text=False)
    with engine.connect() as conn:
        jv = conn.execute(select(jev_assessments).where(jev_assessments.c.notice_id == notice_id)).first()
    return {"opportunity": _row(opp), "score": _row(sc) if sc else None,
            "feedback": [_row(r) for r in fb],
            "annotations": [apply_annotation(_row(r)) for r in an],
            # added for the dashboard (bots can ignore these)
            "versions": versions, "score_history": [_row(r) for r in hist], "alerts": alerts,
            "documents": docs["documents"], "document_check": docs["check"],
            "jev": ({**_row(jv), "mode": ((load_profiles().get(pid) or {}).get("jev") or {}).get("mode", "shadow")}
                    if jv else None),
            "summary": _summary(notice_id),
            "awards": _awards_item(notice_id),
            "award_intel": _award_intel_item(notice_id),
            "watch": _watch_item(notice_id),
            "gate": _gate_item(notice_id),
            "value": _value_item(notice_id),
            "deadlines": _deadlines_item(notice_id),
            **_outreach_items(notice_id)}


def _outreach_items(notice_id: str) -> dict:
    """Outreach & Quotes for the lead page: `outreach` = {contacts (oldest first,
    each with `messages` oldest first), gate}; `outreach_summary` = the summary."""
    from . import outreach
    o = outreach.for_notice(notice_id)
    return {"outreach": {"contacts": o["contacts"], "gate": o["gate"]}, "outreach_summary": o["summary"]}


def _deadlines_item(notice_id: str, sync: bool = True) -> Optional[dict]:
    """Deadline ladder (Gap 7): active deadlines + history, synced on view (local, cheap)."""
    try:
        from . import deadlines
        if sync:
            cfg = next((c for c in (deadlines.config(p) for p in load_profiles().values()) if c), None)
            if cfg:
                deadlines.sync_notice(notice_id, cfg)
        return deadlines.get(notice_id)
    except Exception:
        return None


def _value_item(notice_id: str) -> Optional[dict]:
    """Contract value scoping ladder (Gap 5), computed on first view if missing."""
    try:
        from . import value
        return value.current(notice_id)
    except Exception:
        return None


def _gate_item(notice_id: str) -> Optional[dict]:
    """Solicitation-document gate (Gap 4) for one notice, or None if not evaluated."""
    try:
        from . import gate
        return gate.get(notice_id)
    except Exception:
        return None


def _site_visits() -> list[dict]:
    """Site visits / pre-bids today or within the alert window (mandatory first)."""
    try:
        from . import gate
        items = gate.upcoming_site_visits(load_profiles())
    except Exception:
        return []
    if not items:
        return []
    with engine.connect() as conn:
        titles = dict(conn.execute(select(opportunities.c.notice_id, opportunities.c.title)
                                   .where(opportunities.c.notice_id.in_([a["notice_id"] for a in items]))).all())
    return [{**a, "title": titles.get(a["notice_id"])} for a in items]


def _watch_item(notice_id: str) -> Optional[dict]:
    """The SAM amendment watcher's state for one notice (Gap 2), or None if never checked."""
    with engine.connect() as conn:
        w = conn.execute(select(notice_watch).where(notice_watch.c.notice_id == notice_id)).first()
        events = conn.execute(select(watch_events).where(watch_events.c.notice_id == notice_id)
                              .order_by(watch_events.c.id.desc()).limit(20)).all()
    if w is None and not events:
        return None
    d = _row(w) if w else {"notice_id": notice_id}
    snap = d.pop("snapshot", None) or {}
    manual_n = d.get("manual_amendment_number")
    d["amendment"] = {"number": manual_n if manual_n is not None else d.get("amendment_number"),
                      "source": "manual" if manual_n is not None else d.get("amendment_basis"),
                      "verify": bool(d.get("amendment_verify")) and manual_n is None,
                      "sam_number": d.get("amendment_number")}
    d["sam_deadline"] = snap.get("response_deadline")
    d["sam_deadline_tz"] = snap.get("response_tz")
    d["cancelled"] = bool(snap.get("cancelled"))
    d["attachments"] = len(snap.get("attachments") or {})
    d["versions"] = len(snap.get("version_ids") or [])
    d["events"] = [_row(e) for e in events]
    return d


@app.get("/opportunities/{notice_id}/gate")
def get_gate(notice_id: str, who: str = Depends(caller)) -> dict:
    """Solicitation-document gate: result PASS/REVIEW/FAIL, reason codes, plain-English notes,
    confidence, site visit (status/date/time), questions deadline, stated magnitude,
    Davis-Bacon / SCA, other flags, multi-trade count, and Jev's second opinion if asked."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _gate_item(notice_id)}


@app.get("/opportunities/{notice_id}/watch")
def get_watch(notice_id: str, who: str = Depends(caller)) -> dict:
    """SAM amendment/cancellation watch: status (OK | CHANGED | CANCELLED | UNKNOWN),
    amendment number (manual value wins; `verify` when only versions were counted),
    SAM's deadline, and the change log."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _watch_item(notice_id)}


class ManualIn(BaseModel):
    response_deadline: Optional[datetime] = None
    amendment_number: Optional[int] = Field(default=None, ge=0, le=999)
    clear: list[Literal["response_deadline", "amendment_number"]] = []


@app.put("/opportunities/{notice_id}/manual")
def set_manual(notice_id: str, body: ManualIn, who: Who = Depends(human)) -> dict:
    """Your own due date / amendment number. The watcher reports SAM's changes next
    to these and never overwrites them. Only a signed-in person can set them."""
    notice_id = _require_notice(notice_id)
    values: dict = {"manual_by": who.name, "manual_at": datetime.now(timezone.utc)}
    if body.response_deadline is not None:
        dt = body.response_deadline
        values["manual_deadline"] = (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None
                                     else dt.astimezone(timezone.utc))
    if body.amendment_number is not None:
        values["manual_amendment_number"] = body.amendment_number
    if "response_deadline" in body.clear:
        values["manual_deadline"] = None
    if "amendment_number" in body.clear:
        values["manual_amendment_number"] = None
    with engine.begin() as conn:
        if conn.execute(select(notice_watch.c.notice_id).where(notice_watch.c.notice_id == notice_id)).first():
            conn.execute(update(notice_watch).where(notice_watch.c.notice_id == notice_id).values(**values))
        else:
            conn.execute(insert(notice_watch).values(notice_id=notice_id, **values))
    _deadlines_item(notice_id)          # your due date becomes the manual DUE deadline now
    return {"ok": True, "item": _watch_item(notice_id)}


DeadlineKind = Literal["DUE", "QUESTIONS", "SITE_VISIT", "AMENDMENT_ACK", "ORAL", "OTHER"]


class DeadlineIn(BaseModel):
    kind: DeadlineKind
    at: datetime
    label: Optional[str] = Field(default=None, max_length=200)
    slot: str = Field(default="", max_length=64)


@app.get("/opportunities/{notice_id}/deadlines")
def get_deadlines(notice_id: str, who: str = Depends(caller)) -> dict:
    """Deadline ladder: `active` deadlines (kind DUE | QUESTIONS | SITE_VISIT |
    AMENDMENT_ACK | ORAL | OTHER, instant `at`, confidence, source sam | watch |
    gate | text | manual, version, alerts sent) and `history` (superseded /
    removed / reported / cleared versions). Notices you label Bid get alerts at
    7 days, 72 h, 24 h and 4 h before each one."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _deadlines_item(notice_id)}


@app.post("/opportunities/{notice_id}/deadlines")
def add_deadline(notice_id: str, body: DeadlineIn, who: Who = Depends(human)) -> dict:
    """Add or change a deadline by hand. Scans never replace it (a different
    scanned date is only logged as "reported"). Only a signed-in person."""
    from . import deadlines
    notice_id = _require_notice(notice_id)
    at = body.at if body.at.tzinfo else body.at.replace(tzinfo=timezone.utc)
    deadlines.set_manual(notice_id, body.kind, at, body.label, body.slot, author=who.name)
    return {"ok": True, "item": _deadlines_item(notice_id)}


@app.delete("/opportunities/{notice_id}/deadlines/{kind}")
def clear_deadline(notice_id: str, kind: DeadlineKind, slot: str = "", who: Who = Depends(human)) -> dict:
    """Drop your hand-entered deadline; the scanned one (if any) comes back."""
    from . import deadlines
    notice_id = _require_notice(notice_id)
    if not deadlines.clear_manual(notice_id, kind, slot):
        raise HTTPException(404, "no hand-entered deadline of that kind")
    return {"ok": True, "item": _deadlines_item(notice_id)}


def _awards_item(notice_id: str) -> Optional[dict]:
    from . import awards
    return awards.get(notice_id)


def _award_intel_item(notice_id: str) -> dict:
    from . import award_intel
    try:
        return award_intel.notice_view(notice_id)
    except Exception as e:      # never break the lead page
        return {"status": "error", "error": f"{type(e).__name__}: {e}"[:300]}


@app.get("/opportunities/{notice_id}/awards")
def get_awards(notice_id: str, who: str = Depends(caller)) -> dict:
    """Who won this kind of work before (USAspending.gov): past awards at this
    buying office with the same NAICS, the likely current contract (incumbent),
    and price range / SDVOSB share / top winners for the same NAICS in the same
    state (or at the same agency when the work is remote). `item` is null until
    looked up; each scan looks up open matches.

    `intel` (award intelligence, scanner/award_intel.py): `status` ok | partial |
    error | not looked up | not applicable (state/local leads: USAspending is
    federal only). `incumbent` = {status found|none, message "no incumbent found",
    candidates[]: recipient, UEI, obligated, base + all options, start / end /
    potential end, extent competed, set-aside, offers, usaspending.gov link,
    `confidence` HIGH|MEDIUM|LOW and the `reason`, `recompete` flag};
    `top_recipients` (NAICS + agency, last 3 fiscal years; sdvosb / vosb / small
    true|false|null = unknown); `subcontracting` (subawards of the incumbent
    candidates + primes that subcontract and their subs; self-reported, may be
    incomplete)."""
    from . import award_intel
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _awards_item(notice_id), "intel": award_intel.notice_view(notice_id)}


@app.post("/opportunities/{notice_id}/awards")
def refresh_awards(notice_id: str, who: str = Depends(caller)) -> dict:
    """Look up the award history + award intel now (USAspending, free, no key;
    about 8-25 polite requests). State / local leads: `not applicable`, no request."""
    from . import award_intel, awards
    notice_id = _require_notice(notice_id)
    try:
        row = awards.refresh(notice_id)
    except awards.BudgetExhausted as e:
        raise HTTPException(503, f"award lookup postponed: {e}")
    if row.get("status") == award_intel.NOT_APPLICABLE:
        return {"notice_id": notice_id, "item": None, "intel": award_intel.notice_view(notice_id)}
    if row["error"]:
        raise HTTPException(502, f"award lookup failed: {row['error']}")
    try:
        from . import value
        value.refresh(notice_id)          # new history can move the value ladder
    except Exception:
        pass
    return {"notice_id": notice_id, "item": _awards_item(notice_id), "intel": award_intel.notice_view(notice_id)}


@app.get("/recompete-watch")
def recompete_watch(naics: Optional[str] = Query(default=None, pattern=r"^\d{6}$"),
                    limit: int = Query(default=200, ge=1, le=1000),
                    who: str = Depends(caller)) -> dict:
    """Federal awards under Pardo's NAICS (profile) whose potential end date
    (base + all options) is inside the recompete window (award_intel.recompete_watch,
    default 6-18 months out), soonest first, each with the notices whose likely
    incumbent it is. From cached USAspending data (no request made here).
    Awards without a potential end date are counted, never flagged."""
    from . import award_intel
    profile, cfg = award_intel.profile_config()
    return award_intel.watch_list(profile, cfg, naics=naics, limit=limit)


@app.get("/opportunities/{notice_id}/value")
def get_value(notice_id: str, who: str = Depends(caller)) -> dict:
    """Contract value scoping ladder (Gap 5): `est_value_low` / `est_value_high`
    (rounded), `est_value_basis`, `est_value_confidence` (HIGH stated magnitude /
    MEDIUM predecessor or office history / LOW thin office or agency-wide proxy /
    UNKNOWN), `rung`, and when unknown `needed` (what would price it) plus any
    `history` shown as "history, not an estimate". Never a made-up number."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "item": _value_item(notice_id)}


def _summary(notice_id: str) -> dict:
    from . import summaries
    return {"enabled": summaries.enabled(), "item": summaries.get(notice_id)}


@app.get("/opportunities/{notice_id}/summary")
def get_summary(notice_id: str, who: str = Depends(caller)) -> dict:
    """Plain-English "What this job is" summary (Claude), if one has been written."""
    with engine.connect() as conn:
        if not conn.execute(select(opportunities.c.notice_id).where(opportunities.c.notice_id == notice_id)).first():
            raise HTTPException(404, "notice not found")
    return _summary(notice_id)


@app.post("/opportunities/{notice_id}/summary")
def make_summary(notice_id: str, who: str = Depends(caller)) -> dict:
    """Write (or rewrite) the plain-English summary now. Costs one Claude call."""
    from . import summaries
    if not summaries.enabled():
        raise HTTPException(503, "summaries are off: no ANTHROPIC_API_KEY on the server")
    try:
        row = summaries.summarize(notice_id)
    except KeyError:
        raise HTTPException(404, "notice not found")
    if row["error"]:
        raise HTTPException(502, f"summary failed: {row['error']}")
    return _summary(notice_id)


@app.get("/jev")
def jev_report(profile: Optional[str] = None, who: str = Depends(caller)) -> dict:
    """Jev second opinion (shadow mode): `rescues` = rejected by the rules but Jev
    rates a fit of 60+; `doubts` = current matches Jev rates under 40; how Jev's
    fit lines up with Julio's labels; tokens and estimated cost."""
    from . import jev
    pid = _profile_id(profile)
    out = jev.report(pid)
    prof = load_profiles().get(pid) or {}
    out.update(enabled=bool(settings.jev_api_key) and bool((prof.get("jev") or {}).get("enabled", False)),
               mode=(prof.get("jev") or {}).get("mode", "shadow"), model=settings.jev_model)
    return out


DOC_DOWNLOAD = "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{}/download"


def _documents(notice_id: str, include_text: bool, max_chars: int = 100_000) -> dict:
    cols = [notice_documents.c[c] for c in ("resource_id", "name", "kind", "file_type", "size",
                                             "posted_at", "uri", "status", "detail", "chars")]
    if include_text:
        cols.append(notice_documents.c.text)
    with engine.connect() as conn:
        check = conn.execute(select(document_checks).where(document_checks.c.notice_id == notice_id)).first()
        rows = conn.execute(select(*cols).where(notice_documents.c.notice_id == notice_id)
                            .order_by(notice_documents.c.posted_at.desc(), notice_documents.c.id)).all()
    out, budget = [], max_chars
    for r in rows:
        d = _row(r)
        d["url"] = r.uri if r.kind == "link" else DOC_DOWNLOAD.format(r.resource_id)
        if include_text:
            text = (r.text or "")[:max(budget, 0)]
            budget -= len(text)
            d["text"] = text
            d["text_truncated"] = len(text) < (r.chars or 0)
        out.append(d)
    return {"check": _row(check) if check else None, "documents": out}


@app.get("/opportunities/{notice_id}/documents")
def get_documents(notice_id: str, include_text: bool = True,
                  max_chars: int = Query(default=100_000, ge=0, le=400_000),
                  who: str = Depends(caller)) -> dict:
    """The notice's attachments and their extracted text (statement of work etc.).
    `check` is null until the scanner has read this notice's files."""
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, **_documents(notice_id, include_text, max_chars)}


class ManualLead(BaseModel):
    title: str = Field(min_length=1, max_length=4000)
    notice_id: Optional[str] = Field(default=None, max_length=64)
    agency: Optional[str] = Field(default=None, max_length=255)
    deadline: Optional[datetime] = None
    url: Optional[str] = None
    notice_type: Optional[str] = Field(default=None, max_length=64)
    solicitation_number: Optional[str] = Field(default=None, max_length=128)


@app.post("/opportunities", status_code=201)
def create_lead(body: ManualLead, who: str = Depends(caller)) -> dict:
    """Add a lead that did not come from SAM.gov. Safe to repeat for the same id."""
    from .leads import upsert_lead
    notice_id = (body.notice_id or "").strip() or f"lead-{uuid.uuid4().hex[:12]}"
    try:
        return upsert_lead(
            notice_id, title=body.title, source="manual", department=body.agency,
            deadline=body.deadline, url=body.url, notice_type=body.notice_type,
            solicitation_number=body.solicitation_number,
        )
    except ValueError as e:
        raise HTTPException(409, str(e)) from None


class FeedbackIn(BaseModel):
    profile_id: Optional[str] = None
    label: Literal["interested", "not_interested", "bid", "no_bid", "won", "lost", "not_useful", "research"]
    note: Optional[str] = Field(default=None, max_length=4000)
    approval: Optional[str] = Field(default=None, max_length=200)   # ignored (old approval codes are gone)
    julio_said: Optional[str] = Field(default=None, max_length=1000)


@app.post("/opportunities/{notice_id}/feedback", status_code=201)
def add_feedback(notice_id: str, body: FeedbackIn, background: BackgroundTasks,
                 who: Who = Depends(auth)) -> dict:
    """Set a bid's real status. Julio or any bot: a bot's label counts as Julio's
    answer (stored with on_behalf_of = julio). `julio_said` is optional."""
    from . import bidrecord
    from .record_api import _deliver
    pid = _profile_id(body.profile_id)
    notice_id = _require_notice(notice_id)
    out: dict = {"ok": True}
    if who.is_owner:
        bidrecord.set_status(notice_id, body.label, who.name, body.note, profile_id=pid)
    else:
        try:
            bidrecord.set_status_by_bot(notice_id, body.label, who.name, body.note, profile_id=pid,
                                        julio_said=body.julio_said)
        except bidrecord.RecordError as e:
            raise HTTPException(e.status, e.message)
    background.add_task(_deliver)
    return out


class AnnotationIn(BaseModel):
    profile_id: Optional[str] = None
    kind: Literal["summary", "fit_assessment", "risk", "action_items", "other"] = "other"
    fit_score: Optional[float] = Field(default=None, ge=0, le=100)
    body: str = Field(max_length=20000)
    data: Optional[dict[str, Any]] = None


@app.post("/opportunities/{notice_id}/annotations", status_code=201)
def add_annotation(notice_id: str, body: AnnotationIn, who: str = Depends(caller)) -> dict:
    pid = _profile_id(body.profile_id)
    notice_id = _require_notice(notice_id)
    with engine.begin() as conn:
        conn.execute(insert(annotations).values(notice_id=notice_id, profile_id=pid, author=who,
                                                kind=body.kind, fit_score=body.fit_score,
                                                body=body.body, data=body.data))
    return {"ok": True}


# ------------------------------------------------------------- profiles ---

@app.get("/profiles")
def list_profiles(who: str = Depends(caller)) -> list[dict]:
    return [{k: v for k, v in p.items() if not k.startswith("_")} for p in load_profiles().values()]


@app.get("/profiles/{profile_id}")
def get_profile(profile_id: str, who: str = Depends(caller)) -> dict:
    p = load_profiles().get(profile_id)
    if not p:
        raise HTTPException(404, "unknown profile")
    return {k: v for k, v in p.items() if not k.startswith("_")}


class ProposalIn(BaseModel):
    summary: str = Field(max_length=2000)
    change: dict[str, Any] = Field(description='dotted path -> new value, e.g. {"tracks.cloud_it.keywords.sharepoint": 8}')
    evidence: Optional[list[str]] = Field(default=None, description="notice ids that motivated the change")


@app.post("/profiles/{profile_id}/proposals", status_code=201)
def propose(profile_id: str, body: ProposalIn, who: str = Depends(caller)) -> dict:
    _profile_id(profile_id)
    with engine.begin() as conn:
        res = conn.execute(insert(proposals).values(profile_id=profile_id, author=who, summary=body.summary,
                                                    change=body.change, evidence=body.evidence))
    return {"ok": True, "id": res.inserted_primary_key[0]}


@app.get("/profiles/{profile_id}/proposals")
def list_proposals(profile_id: str, status: str = "pending", who: str = Depends(caller)) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(select(proposals).where(proposals.c.profile_id == profile_id,
                                                    proposals.c.status == status)
                            .order_by(proposals.c.id.desc())).all()
    return [_row(r) for r in rows]


def _lookup(profile: dict, path: str):
    d: Any = profile
    for part in path.split("."):
        if not isinstance(d, dict):
            return None
        if part in d:
            d = d[part]
        elif part.isdigit() and int(part) in d:
            d = d[int(part)]
        else:
            return None
    return d


def yaml_for_change(change: dict) -> str:
    """The YAML edit a proposal asks for, nested the way the profile file is."""
    root: dict = {}
    for path, value in (change or {}).items():
        parts = str(path).split(".")
        d = root
        for p in parts[:-1]:
            if not isinstance(d.get(p), dict):
                d[p] = {}
            d = d[p]
        d[parts[-1]] = value
    return yaml.safe_dump(root, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _proposal_out(r, reviews: dict) -> dict:
    d = _row(r)
    profile = load_profiles().get(d["profile_id"]) or {}
    d["yaml"] = yaml_for_change(d.get("change") or {})
    d["current_values"] = {k: _lookup(profile, k) for k in (d.get("change") or {})}
    d["profile_file"] = f"config/profiles/{Path(profile.get('_path', d['profile_id'] + '.yaml')).name}"
    d["review"] = reviews.get(d["id"])
    return d


@app.get("/proposals")
def all_proposals(status: Literal["pending", "accepted", "rejected", "all"] = "all",
                  profile: Optional[str] = None, limit: int = Query(default=100, le=500),
                  who: str = Depends(caller)) -> list[dict]:
    q = select(proposals)
    if status != "all":
        q = q.where(proposals.c.status == status)
    if profile:
        q = q.where(proposals.c.profile_id == profile)
    with engine.connect() as conn:
        rows = conn.execute(q.order_by(proposals.c.id.desc()).limit(limit)).all()
        reviews = {}
        for r in conn.execute(select(proposal_reviews).order_by(proposal_reviews.c.id)):
            reviews[r.proposal_id] = _row(r)
    return [_proposal_out(r, reviews) for r in rows]


class ProposalDecision(BaseModel):
    status: Literal["accepted", "rejected"]
    note: Optional[str] = Field(default=None, max_length=4000)


@app.patch("/proposals/{proposal_id}")
def decide_proposal(proposal_id: int, body: ProposalDecision, who: Who = Depends(human)) -> dict:
    """Accept or reject a bot proposal. Accepting does NOT edit the YAML: the
    response includes the exact edit to make in the profile file."""
    with engine.begin() as conn:
        r = conn.execute(select(proposals).where(proposals.c.id == proposal_id)).first()
        if not r:
            raise HTTPException(404, "proposal not found")
        conn.execute(update(proposals).where(proposals.c.id == proposal_id).values(status=body.status))
        conn.execute(insert(proposal_reviews).values(proposal_id=proposal_id, status=body.status,
                                                     note=body.note, reviewer=who.name, decided_at=utcnow()))
        r = conn.execute(select(proposals).where(proposals.c.id == proposal_id)).first()
        rev = conn.execute(select(proposal_reviews).where(proposal_reviews.c.proposal_id == proposal_id)
                           .order_by(proposal_reviews.c.id.desc()).limit(1)).first()
    out = _proposal_out(r, {proposal_id: _row(rev)})
    if body.status == "accepted":
        out["next_step"] = f"Accepted. Apply it by editing {out['profile_file']} (the scanner does not edit it for you)."
    return out


# ---------------------------------------------------------------- stats ---

@app.get("/stats")
def stats(profile: Optional[str] = None, who: str = Depends(caller)) -> dict:
    pid = _profile_id(profile)
    with engine.connect() as conn:
        def group(col):
            return {str(k): v for k, v in conn.execute(
                select(col, func.count()).where(scores.c.profile_id == pid).group_by(col)).all()}
        return {"profile": pid, "by_bucket": group(scores.c.bucket), "by_track": group(scores.c.track),
                "by_lane": group(scores.c.lane), "by_pursuit": group(scores.c.pursuit),
                "by_state": group(scores.c.resolved_state), "rejected_by": group(scores.c.rejected_by),
                "feedback": {str(k): v for k, v in conn.execute(
                    select(feedback.c.label, func.count()).where(feedback.c.profile_id == pid)
                    .group_by(feedback.c.label)).all()}}


@app.get("/tuning/{profile_id}")
def tuning(profile_id: str, who: str = Depends(caller)) -> dict:
    """Where the rules and human/bot judgement disagree. The raw material for proposals."""
    _profile_id(profile_id)
    latest = (select(feedback.c.notice_id, func.max(feedback.c.id).label("fid"))
              .where(feedback.c.profile_id == profile_id).group_by(feedback.c.notice_id).subquery())
    q = (select(feedback.c.notice_id, feedback.c.label, feedback.c.note, feedback.c.author,
                scores.c.score, scores.c.bucket, scores.c.track, scores.c.reasons, scores.c.rejected_by,
                opportunities.c.title, opportunities.c.naics, opportunities.c.psc)
         .join(latest, latest.c.fid == feedback.c.id)
         .join(scores, and_(scores.c.notice_id == feedback.c.notice_id, scores.c.profile_id == profile_id))
         .join(opportunities, opportunities.c.notice_id == feedback.c.notice_id))
    misses, false_positives = [], []
    with engine.connect() as conn:
        for r in conn.execute(q):
            d = _row(r)
            positive = d["label"] in ("interested", "bid", "won", "lost")
            if positive and d["bucket"] == "not_useful":
                misses.append(d)
            elif not positive and d["bucket"] == "interested":
                false_positives.append(d)
    return {"profile": profile_id, "missed_good_opportunities": misses, "false_positives": false_positives}


@app.get("/bots")
def bots(who: str = Depends(caller)) -> dict:
    """What each author (bot or person) has written, for the Bots screen."""
    out: dict[str, dict] = {}
    with engine.connect() as conn:
        for table, key, ts in ((feedback, "feedback", feedback.c.created_at),
                               (annotations, "annotations", annotations.c.created_at),
                               (proposals, "proposals", proposals.c.created_at)):
            for author, n, last in conn.execute(select(table.c.author, func.count(), func.max(ts))
                                                .group_by(table.c.author)):
                d = out.setdefault(author or "unknown", {"feedback": 0, "annotations": 0,
                                                         "proposals": 0, "last_active": None})
                d[key] = n
                last = _iso(last)
                if last and (d["last_active"] is None or last > d["last_active"]):
                    d["last_active"] = last
        pending = conn.execute(select(func.count()).select_from(proposals)
                               .where(proposals.c.status == "pending")).scalar() or 0
    from .credentials import bot_names
    known = sorted(bot_names())
    for name in known:
        out.setdefault(name, {"feedback": 0, "annotations": 0, "proposals": 0, "last_active": None})
    return {"authors": [{"name": k, "is_bot": k in known, **v} for k, v in sorted(out.items())],
            "pending_proposals": pending}


def _mask_email(addr: str) -> str:
    user, _, domain = addr.partition("@")
    return (user[:1] + "•••@" + domain) if domain else "•••"


@app.get("/settings")
def settings_view(who: str = Depends(caller)) -> dict:
    """Read-only view of how the scanner is set up. Never includes secrets."""
    from .ingest import api_budget
    profiles = load_profiles()
    pid = next(iter(profiles))
    p = profiles[pid]
    notify_cfg = p.get("notify") or {}
    email = notify_cfg.get("email") or {}
    webhook = notify_cfg.get("webhook") or {}
    budget = api_budget()
    budget["last_call"] = _iso(budget["last_call"])
    return {
        "profile": {k: v for k, v in p.items() if not k.startswith("_")},
        "profile_file": f"config/profiles/{Path(p['_path']).name}",
        "system": {
            "interval_hours": settings.interval_hours, "digest_hour": settings.digest_hour,
            "timezone": settings.tz, "public_url": settings.public_base_url,
            "email": {"enabled": bool(email.get("enabled")), "daily_digest": bool(email.get("daily_digest")),
                      "recipients": [_mask_email(a) for a in email.get("to") or []],
                      "smtp_configured": bool(settings.smtp_host and settings.smtp_user)},
            "webhook": {"enabled": bool(webhook.get("enabled")), "configured": bool(settings.webhook_url),
                        "signed": bool(settings.webhook_secret), "min_score": webhook.get("min_score")},
            "sam_api": {"key_configured": bool(settings.sam_api_key),
                        "daily_calls": settings.sam_api_daily_calls, "budget": budget,
                        "key_daily_cap": settings.sam_api_key_daily_cap,
                        "max_per_run": settings.sam_api_max_per_run,
                        "status": samcalls.key_status()["status"]},
            "bots": sorted(set(settings.api_tokens.values())),
            "docs_public": settings.public_docs,
            "session_secret_set": bool(settings.session_secret),
        },
    }


def _require_notice(notice_id: str) -> str:
    """Return the permanent notice id, accepting an amendment's SAM notice id."""
    with engine.connect() as conn:
        canon = canonical_notice_id(conn, notice_id)
    if not canon:
        raise HTTPException(404, "notice not found")
    return canon


# ---- GPR source: /gpr/* (scanner/gpr_api.py) ----
from .gpr_api import make_router as _gpr_router  # noqa: E402
app.include_router(_gpr_router(caller))
# ---- end GPR ----

# ---- Shared bid record: facts, brief, status proposals, subscriptions (docs/bots.md) ----
from .record_api import make_router as _record_router  # noqa: E402
app.include_router(_record_router(auth, owner, lambda nid: _require_notice(nid)))

# ---- Outreach & Quotes: contacts, email trail, kill gate (scanner/outreach.py) ----
from .outreach_api import make_router as _outreach_router  # noqa: E402
app.include_router(_outreach_router(auth, lambda nid: _require_notice(nid)))

# The dashboard (installable web app). Mounted last so API routes win.
if STATIC_DIR.is_dir():
    app.mount("/app", StaticFiles(directory=STATIC_DIR, html=True), name="app")
