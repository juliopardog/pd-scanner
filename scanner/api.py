[... earlier output omitted: 1866 lines, 94412 characters dropped from the start ...]
            "labels": list(settings.calendar_labels),
            "how": "Google Calendar > Other calendars > + > From URL. Google refreshes it every few hours."}


@app.get("/opportunities/{notice_id}/documents")
def get_documents(notice_id: str, include_text: bool = True,
                  max_chars: int = Query(default=100_000, ge=0, le=400_000),
                  fenced: bool = Query(default=True, description="wrap each text in AGENCY TEXT markers"),
                  who: str = Depends(caller)) -> dict:
    """The notice's attachments and their extracted text (statement of work etc.).
    `check` is null until the scanner has read this notice's files."""
    from .untrusted import fence, label
    notice_id = _require_notice(notice_id)
    out = {"notice_id": notice_id, **_documents(notice_id, include_text, max_chars)}
    if include_text and fenced:
        for d in out["documents"]:
            d["text"] = fence(d.get("text") or "")
    return label(out, ("documents[].name", "documents[].text", "check"))


class IngestIn(BaseModel):
    """One lead a bot discovered. Send a notice id, a solicitation number, or both.

    `source` is the portal: `sam` (or `sam.gov`), `fedconnect`, `gpr` (Georgia GPR / DOAS),
    `dibbs`, or `other`. `agency` and `department` are the same thing. `lookup` asks
    SAM.gov to fill blanks (default true for `sam`, false otherwise). Fields you send
    are kept; SAM only fills what you left out. A lead already stored comes back with
    `duplicate: true` and is not changed.
    """
    source: str = Field(min_length=1, max_length=64)
    notice_id: Optional[str] = Field(default=None, max_length=64)
    solicitation_number: Optional[str] = Field(default=None, max_length=128)
    title: Optional[str] = Field(default=None, max_length=4000)
    agency: Optional[str] = Field(default=None, max_length=255)
    department: Optional[str] = Field(default=None, max_length=255)
    subtier: Optional[str] = Field(default=None, max_length=255)
    office: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = Field(default=None, max_length=20000)
    deadline: Optional[datetime] = None
    posted_at: Optional[datetime] = None
    url: Optional[str] = Field(default=None, max_length=2000)
    notice_type: Optional[str] = Field(default=None, max_length=64)
    set_aside_code: Optional[str] = Field(default=None, max_length=16)
    set_aside: Optional[str] = Field(default=None, max_length=128)
    naics: Optional[str] = Field(default=None, max_length=8)
    psc: Optional[str] = Field(default=None, max_length=8)
    pop_city: Optional[str] = Field(default=None, max_length=128)
    pop_state: Optional[str] = Field(default=None, max_length=8)
    pop_zip: Optional[str] = Field(default=None, max_length=16)
    pop_country: Optional[str] = Field(default=None, max_length=32)
    portal: Optional[str] = Field(default=None, max_length=64,
                                  description="Label to show, such as DOAS or FedConnect. Defaults from source.")
    lookup: Optional[bool] = Field(
        default=None,
        description="Look the lead up on SAM.gov. Defaults to true for source sam, false for other portals.")


@app.post("/opportunities/ingest")
def ingest_opportunity(body: IngestIn, response: Response, who: str = Depends(caller)) -> dict:
    """Store a lead from SAM.gov or another portal and score it.

    Auth is the same bearer token (or dashboard session) as the rest of the API.
    A missing or unknown token is 401.

    New lead (`201`):

        POST /opportunities/ingest
        {"source": "sam", "solicitation_number": "1333MJ27Q0012", "title": "NOAA Video Wall"}

        POST /opportunities/ingest
        {"source": "fedconnect", "solicitation_number": "PANMCC27P0000060009",
         "title": "Army Aruba wireless", "agency": "Dept of the Army",
         "notice_type": "Solicitation", "naics": "423430", "pop_state": "GA",
         "deadline": "2026-12-30T23:59:00Z", "lookup": false}

    The response includes `notice_id`, `score` (the normal fit score), `line_card`
    (TD SYNNEX brands named in the text), and `sam_lookup` (`enriched`, `skipped`,
    `not_found`, or `unavailable`). Titles and solicitation numbers are agency text
    (`untrusted_fields`).

    Already stored (`200`), whether the match is the notice id or the solicitation
    number with spaces and dashes ignored:

        {"ok": true, "created": false, "duplicate": true, "matched_on": "solicitation_number",
         "notice_id": "<canonical id>", "message": "Already in the scanner. Nothing was changed."}

    The existing notice, its score, and any bid / no-bid are left as they are.
    """
    from .manual_ingest import IngestError, ingest_lead
    try:
        status, payload = ingest_lead(body.model_dump(), who)
    except IngestError as e:
        raise HTTPException(e.status, e.message) from None
    response.status_code = status
    return payload


class Erate470In(BaseModel):
    """Form 470 application numbers: `numbers` (a list), or a single `number`."""
    model_config = ConfigDict(extra="forbid")
    numbers: list[Annotated[str, Field(max_length=64)] | int] = Field(default_factory=list, max_length=50)
    number: Optional[Annotated[str, Field(max_length=64)] | int] = None

    @model_validator(mode="after")
    def _some_numbers(self):
        if self.number is not None:
            self.numbers = [*self.numbers, self.number]
            self.number = None
        if not 1 <= len(self.numbers) <= 50:
            raise ValueError("send 1 to 50 Form 470 numbers, like {\"numbers\": [\"270008789\"]}")
        return self


@app.post("/opportunities/erate-470")
def add_erate_470(body: Erate470In, request: Request, who: Who = Depends(auth)) -> dict:
    """Add E-Rate Form 470s to the board by number (any bot, Julio, or an admin profile).

        POST /opportunities/erate-470
        {"numbers": ["270008789", "270006090"]}

    The scanner reads each form from USAC, stores it as `erate-470-<number>` and scores it
    like any other lead. A lead already stored comes back as `exists`, unchanged. Each
    number gets its own `outcome` (docs/bots.md), so the call is 200 even when some fail.
    """
    from .erate import intake
    from .untrusted import label
    if not (who.kind == "bot" or who.is_owner):
        raise HTTPException(403, "only a bot, Julio or an admin profile can add Form 470s; "
                                 "ask Julio to make your profile an admin")
    results = intake.intake(body.numbers, who.name)
    for r in results:
        if r["outcome"] == "created":
            audit.write_item(request, event="POST /opportunities/erate-470 (lead added)",
                             path=request.url.path, notice_id=r["notice_id"], status=200,
                             sent={"number": r["number"]}, response=r)
    created, exists = (sum(r["outcome"] == o for r in results) for o in ("created", "exists"))
    return label({"results": results, "created": created, "exists": exists,
                  "failed": len(results) - created - exists},
                 ("results[].title", "results[].department", "results[].pop_state", "results[].link"))


class ManualPin(BaseModel):
    """A lead tracked by hand: stored if new, then pinned with a label and a note."""
    model_config = ConfigDict(extra="forbid")
    notice_id: Optional[str] = Field(default=None, max_length=64)
    solicitation_number: Optional[str] = Field(default=None, max_length=128)
    title: Optional[str] = Field(default=None, max_length=4000)
    agency: Optional[str] = Field(default=None, max_length=255)
    source: str = Field(description="sam_rfi | sam | email | sled_manual | vendor_portal | fedconnect | gpr | dibbs | other")
    notice_type: Optional[str] = Field(default=None, description="rfi | sources_sought | rfq | rfb | rfp | other")
    due_date: Optional[datetime] = None
    url: Optional[str] = Field(default=None, max_length=2000)
    label: Optional[str] = Field(default=None, description="bid | research | market_research | tracking")
    naics: Optional[str] = Field(default=None, max_length=8)
    set_aside: Optional[str] = Field(default=None, max_length=16)
    bot_note: Optional[str] = Field(default=None, max_length=4000)
    lookup: bool = Field(default=False, description="ask SAM.gov to fill blanks (uses the small daily allowance)")


@app.post("/opportunities/manual", status_code=201)
def pin_manual_lead(body: ManualPin, response: Response, background: BackgroundTasks,
                    who: Who = Depends(auth)) -> dict:
    """Pin a lead tracked by hand (Sources Sought / RFI, an email or SLED bid, a vendor
    portal posting). New: stored and scored like POST /opportunities/ingest (201).
    Already stored, matched by notice id or solicitation number: left as it is (200).
    Either way `label` becomes its status and `bot_note` a note under your name, unless
    they are already there. Scans never clear either, and a lead labelled bid or
    research stays in the default lists even when rated not useful or past SAM's date.

        POST /opportunities/manual
        {"notice_id": "1301433178", "solicitation_number": "1301433178", "source": "sam_rfi",
         "notice_type": "rfi", "title": "NAVSUP KVM Sources Sought", "agency": "NAVSUP",
         "due_date": "2027-01-09T17:00:00-05:00", "label": "research",
         "bot_note": "Real response date is Jan 9 per the RFI attachment; SAM shows Dec 18."}
    """
    from .manual_pin import PinError, pin
    from .record_api import _deliver
    try:
        code, out = pin(body.model_dump(), who)
    except PinError as e:
        raise HTTPException(e.status, e.message) from None
    response.status_code = code
    background.add_task(_deliver)
    return out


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
    label: Literal["interested", "not_interested", "bid", "no_bid", "won", "lost", "not_useful", "research",
                   "cancelled"]
    note: Optional[str] = Field(default=None, max_length=4000)
    approval: Optional[str] = Field(default=None, max_length=200)   # ignored (old approval codes are gone)
    julio_said: Optional[str] = Field(default=None, max_length=1000)
    notice_version: Optional[int] = Field(default=None, ge=1)   # bots: the version you read (brief notice.version)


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
                                        julio_said=body.julio_said, notice_version=body.notice_version)
        except bidrecord.RecordError as e:
            raise HTTPException(e.status, e.message)
    background.add_task(_deliver)
    return out


@app.get("/rejects/new-rules")
def new_rule_rejects(profile: Optional[str] = None, limit: int = Query(default=20, ge=1, le=200),
                     who: str = Depends(caller)) -> dict:
    """Open leads rejected by the Dec 22 rules (clearance in the description,
    holders-only contract vehicle, the AI finalist check), with counts by rule,
    so a false reject is easy to spot. Read only."""
    from . import rejects
    return rejects.recent(_profile_id(profile), limit=limit)


@app.get("/buyers")
def buyer_offices_list(limit: int = Query(default=50, ge=1, le=200), who: str = Depends(caller)) -> dict:
    """Buying offices that award small IT hardware to SDVOSBs and VOSBs (USAspending,
    last 3 years, $1K-$250K), ranked by number of awards. Read only."""
    from . import buyers
    return buyers.listing(limit)


@app.post("/buyers/refresh")
def buyer_offices_refresh(who: Who = Depends(owner)) -> dict:
    """Julio: refresh the buying offices list now (USAspending only, never SAM.gov)."""
    from . import buyers
    return buyers.refresh()


@app.get("/bot-moves")
def bot_moves(hours: float = Query(default=24, gt=0, le=168), profile: Optional[str] = None,
              who: Who = Depends(owner)) -> dict:
    """Julio's recap: every status a bot set in the last `hours`, newest first, plus
    every bot no-bid still on its one-day hold ("Bot decided"). Each has an `id` for undo."""
    from . import botmoves
    return botmoves.recent(hours, _profile_id(profile) if profile else None)


@app.post("/bot-moves/{feedback_id}/undo")
def bot_move_undo(feedback_id: int, background: BackgroundTasks, who: Who = Depends(owner)) -> dict:
    """Take back one bot status in one tap. The bid goes back to what it was before
    (the row stays as history). Doing it twice is harmless."""
    from . import botmoves
    from .record_api import _deliver
    try:
        out = botmoves.undo(feedback_id, who.name)
    except botmoves.UndoError as e:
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
def add_annotation(notice_id: str, body: AnnotationIn, background: BackgroundTasks,
                   who: str = Depends(caller)) -> dict:
    pid = _profile_id(body.profile_id)
    notice_id = _require_notice(notice_id)
    from .recheck import current_version
    with engine.begin() as conn:
        version = current_version(conn, notice_id)    # a later amendment makes this note stale
        aid = conn.execute(insert(annotations).values(notice_id=notice_id, profile_id=pid, author=who,
                                                      kind=body.kind, fit_score=body.fit_score,
                                                      body=body.body, data=body.data,
                                                      notice_version=version)).inserted_primary_key[0]
    out = {"ok": True, "id": aid, "notice_version": version}
    # Dec 24 rule: a bot's LEAN BID fit assessment waits on Julio as a bid proposal.
    # Runs after the note is committed and never raises, so the note always saves.
    from . import bidrecord
    lean = bidrecord.propose_lean_from_note(notice_id, who, body.kind, body.body, body.data)
    if lean:
        out["lean_bid_proposal_id"] = lean["id"]
        from .record_api import _deliver
        background.add_task(_deliver)
    return out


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
                select(col, func.count()).where(scores.c.profile_id == pid,
                                                scores.c.notice_id.notin_(erate_backfill.hidden_select()))
                .group_by(col)).all()}
        base = {"profile": pid, "by_bucket": group(scores.c.bucket), "by_track": group(scores.c.track),
                "by_lane": group(scores.c.lane), "by_pursuit": group(scores.c.pursuit),
                "by_state": group(scores.c.resolved_state), "rejected_by": group(scores.c.rejected_by),
                "feedback": {str(k): v for k, v in conn.execute(
                    select(feedback.c.label, func.count()).where(feedback.c.profile_id == pid)
                    .group_by(feedback.c.label)).all()}}
    from . import linecard, nmr
    base["nmr_exempt_sweet_spot"] = nmr.count_for_profile(pid)
    base["linecard"] = linecard.stats()
    return base


@app.get("/tuning/{profile_id}")
def tuning(profile_id: str, who: str = Depends(caller)) -> dict:
    """Where the rules and human/bot judgement disagree. The raw material for proposals.

    Dec 22: each labelled lead is compared with a rules-only score (the same
    rules and Jev answers, without the label). The stored bucket is not enough:
    a Bid or Interested label itself keeps a lead at maybe, so after the next
    rescore the leads the rules missed stopped showing as misses. Research is
    its own group: it is neither a yes nor a no."""
    pid = _profile_id(profile_id)
    profile = load_profiles()[pid]
    from .botmoves import counts
    from .db import value_estimates
    from .documents import document_text
    from .leads import LEAD_SOURCES
    from .scoring import score_notice
    latest = (select(feedback.c.notice_id, func.max(feedback.c.id).label("fid"))
              .where(feedback.c.profile_id == profile_id, counts()).group_by(feedback.c.notice_id).subquery())
    q = (select(feedback.c.notice_id, feedback.c.label, feedback.c.note, feedback.c.author,
                feedback.c.created_at.label("labelled_at"),
                scores.c.score, scores.c.bucket, scores.c.track, scores.c.reasons, scores.c.rejected_by,
                scores.c.lane, opportunities.c.title, opportunities.c.naics, opportunities.c.psc)
         .join(latest, latest.c.fid == feedback.c.id)
         .join(scores, and_(scores.c.notice_id == feedback.c.notice_id, scores.c.profile_id == profile_id))
         .join(opportunities, opportunities.c.notice_id == feedback.c.notice_id))
    misses, false_positives, research, hits = [], [], [], []
    with engine.connect() as conn:
        rows = [_row(r) for r in conn.execute(q)]
        opps = {r.notice_id: dict(r._mapping) for r in conn.execute(
            select(opportunities).where(opportunities.c.notice_id.in_([d["notice_id"] for d in rows])))} \
            if rows else {}
        ests = {r.notice_id: dict(r._mapping) for r in conn.execute(
            select(value_estimates.c.notice_id, value_estimates.c.rung, value_estimates.c.est_value_low,
                   value_estimates.c.est_value_high).where(value_estimates.c.notice_id.in_(list(opps))))} \
            if opps else {}
        jevs = {r.notice_id: {"fit": r.fit, "it_remote": r.it_remote, "line": r.line, "cots_it": r.cots_it}
                for r in conn.execute(select(jev_assessments).where(
                    jev_assessments.c.notice_id.in_(list(opps)), jev_assessments.c.error.is_(None)))} \
            if opps else {}
        for d in rows:
            if d["label"] == "cancelled":   # the agency cancelled it: says nothing about the scorer
                continue
            opp = opps.get(d["notice_id"])
            rules = None
            # GPR / hand-added leads keep their stored comparison: score_all never
            # drops one that is shown, so a rules-only rescore would list them all
            if opp is not None and (opp.get("source") or "") not in LEAD_SOURCES:
                opp["est"] = ests.get(d["notice_id"])
                try:
                    rules = score_notice(opp, profile, doc_text=document_text(conn, d["notice_id"]),
                                         jev=jevs.get(d["notice_id"]), label=None)
                except Exception:   # one odd row never breaks the report
                    rules = None
            d["rules_bucket"] = rules["bucket"] if rules else d["bucket"]
            d["rules_score"] = rules["score"] if rules else d["score"]
            d["rules_rejected_by"] = rules["rejected_by"] if rules else d["rejected_by"]
            rules_reasons = rules["reasons"] if rules else d.get("reasons")
            if d["label"] == "research":
                research.append(d)
                continue
            positive = d["label"] in ("interested", "bid", "won", "lost")
            if positive and d["rules_bucket"] == "not_useful":
                misses.append(d)
            elif not positive and d["rules_bucket"] == "interested":
                false_positives.append({**d, "rules_reasons": rules_reasons})
            elif positive:
                hits.append({"track": d.get("track"), "rules_reasons": rules_reasons})
    from . import decisions, proposals
    props = proposals.with_decisions(profile_id, proposals.build(false_positives, hits, misses, profile))
    for d in false_positives:     # used for the proposals above; not part of the reply
        d.pop("rules_reasons", None)
    return {"profile": profile_id, "missed_good_opportunities": misses, "false_positives": false_positives,
            "research": research, "proposals": props, "decisions": decisions.summary(profile_id)}


class ProposalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["accepted", "dismissed"]
    note: Optional[str] = Field(default=None, max_length=1000)


@app.post("/tuning/{profile_id}/proposals/{key}")
def decide_proposal(profile_id: str, key: str, body: ProposalDecision, who: Who = Depends(owner)) -> dict:
    """Julio accepts or dismisses one weight proposal. Accepting records the
    decision only: the profile change itself goes in a reviewed pull request."""
    pid = _profile_id(profile_id)
    current = {p["key"]: p for p in tuning(pid, who.name)["proposals"]}
    if key not in current:
        raise HTTPException(404, "no such proposal now (the labels behind it may have changed)")
    from . import proposals
    return proposals.decide(pid, key, body.decision, who.name, current[key]["cases"], current[key]["text"],
                            body.note)


class SubmittedIn(BaseModel):
    submitted_on: date
    total_price: Optional[float] = Field(default=None, ge=0, le=1e10)
    proposal_file: Optional[str] = Field(default=None, max_length=255)
    contracting_officer: Optional[str] = Field(default=None, max_length=255)
    profile_id: Optional[str] = None


def _submit_reader(who: Who = Depends(auth)) -> Who:
    """Julio, or one of the bots that may mark bids submitted and read them back."""
    from . import submitted
    if not who.is_owner and not (who.kind == "bot" and submitted.can_mark(who.name)):
        raise HTTPException(403, f"{who.name} can't mark or read submitted bids; only Julio and his "
                                 f"bots listed in SCANNER_BOT_SUBMIT_MARKERS can")
    return who


@app.put("/opportunities/{notice_id}/submitted")
def mark_submitted(notice_id: str, body: SubmittedIn, background: BackgroundTasks, request: Request,
                   who: Who = Depends(_submit_reader)) -> dict:
    """Mark submitted (bid tracking part 1). Records the day sent, the total price,
    the proposal file and the contracting officer; sets the status to bid (or to
    research when the notice is market research: `kind` is then "response"). Julio,
    or one of his bots (SCANNER_BOT_SUBMIT_MARKERS) on his behalf: a bot's mark
    shows in his Brief's "Bots changed" card with Undo. The audit log keeps the
    record as it was before."""
    from . import submitted
    from .record_api import _deliver
    nid = _require_notice(notice_id)
    audit.set_before(request, {"submitted": submitted.get(nid)})
    try:
        out = submitted.mark(nid, who.name, body.submitted_on, body.total_price,
                             body.proposal_file, body.contracting_officer,
                             _profile_id(body.profile_id), by_bot=not who.is_owner)
    except submitted.SubmitError as e:
        raise HTTPException(e.status, e.message)
    background.add_task(_deliver)
    return out if who.is_owner else submitted.for_bot(out)


@app.get("/opportunities/{notice_id}/submitted")
def get_submitted(notice_id: str, who: Who = Depends(_submit_reader)) -> dict:
    from . import submitted
    out = submitted.get(_require_notice(notice_id))
    return {"submitted": out if who.is_owner or out is None else submitted.for_bot(out)}


@app.delete("/opportunities/{notice_id}/submitted")
def unmark_submitted(notice_id: str, background: BackgroundTasks, request: Request,
                     who: Who = Depends(owner)) -> dict:
    """Take back a Mark submitted entered by mistake. The status stays as it is."""
    from . import submitted
    from .record_api import _deliver
    nid = _require_notice(notice_id)
    audit.set_before(request, {"submitted": submitted.get(nid)})
    ok = submitted.unmark(nid, who.name)
    if ok:
        background.add_task(_deliver)
    return {"ok": ok}


@app.post("/opportunities/{notice_id}/submitted/undo-bot")
def undo_bot_submitted(notice_id: str, background: BackgroundTasks, request: Request,
                       who: Who = Depends(owner)) -> dict:
    """Undo a bot's Mark submitted (the Brief's "Bots changed" card). A record the bot
    made goes; a record of Julio's that the bot changed goes back to how he left it."""
    from . import submitted
    from .record_api import _deliver
    nid = _require_notice(notice_id)
    audit.set_before(request, {"submitted": submitted.get(nid)})
    done = submitted.undo_bot_mark(nid, who.name)
    if done is None:
        raise HTTPException(409, "there's no bot mark on this bid to undo")
    background.add_task(_deliver)
    return {"ok": True, "result": done, "submitted": submitted.get(nid)}


class StaleIn(BaseModel):
    note: Optional[str] = Field(default=None, max_length=500)


@app.put("/opportunities/{notice_id}/submitted/stale")
def mark_submitted_stale(notice_id: str, background: BackgroundTasks, request: Request,
                         body: Optional[StaleIn] = None, who: Who = Depends(_submit_reader)) -> dict:
    """Stale, no award found: the bid leaves the Submitted count. Its status, its record
    and its award watch stay."""
    from . import submitted
    return _change_stale(notice_id, background, request, who,
                         lambda nid: submitted.mark_stale(nid, who.name, body.note if body else None))


@app.delete("/opportunities/{notice_id}/submitted/stale")
def clear_submitted_stale(notice_id: str, background: BackgroundTasks, request: Request,
                          who: Who = Depends(_submit_reader)) -> dict:
    """Not stale after all: the bid goes back in the Submitted list."""
    from . import submitted
    return _change_stale(notice_id, background, request, who, lambda nid: submitted.clear_stale(nid, who.name))


def _change_stale(notice_id: str, background: BackgroundTasks, request: Request, who: Who, change) -> dict:
    from . import submitted
    from .record_api import _deliver
    nid = _require_notice(notice_id)
    audit.set_before(request, {"submitted": submitted.get(nid)})
    try:
        out = change(nid)
    except submitted.SubmitError as e:
        raise HTTPException(e.status, e.message)
    background.add_task(_deliver)
    return out if who.is_owner else submitted.for_bot(out)


@app.get("/audit-log")
def audit_log_list(since: Optional[datetime] = None, until: Optional[datetime] = None,
                   actor: Optional[str] = Query(default=None, max_length=64),
                   notice_id: Optional[str] = Query(default=None, max_length=64),
                   failed: bool = False, limit: int = Query(default=200, ge=1, le=1000),
                   who: Who = Depends(owner)) -> dict:
    """The audit log (like AWS CloudTrail): every change anyone asked the API for,
    bots and Julio, allowed or refused, newest first. Owner only."""
    return {"items": audit.recent(_utc_param(since), _utc_param(until), actor, notice_id, failed, limit)}


@app.get("/submitted-bids")
def submitted_bids_list(who: Who = Depends(_submit_reader)) -> dict:
    """Everything marked submitted, newest first, prices included (Julio and his bots):
    `items` are Revenue bids, `responses` market research responses, and `stale` bids
    marked stale with no award found."""
    from . import submitted
    lists = {"items": submitted.list_all(), "responses": submitted.list_responses(), "stale": submitted.list_stale()}
    return lists if who.is_owner else {k: [submitted.for_bot(i) for i in v] for k, v in lists.items()}


class DebriefIn(BaseModel):
    received_on: date
    kind: str = Field(default="award", pattern="^(award|exclusion)$")
    stated_deadline: Optional[date] = None


class DebriefSentIn(BaseModel):
    sent_on: Optional[date] = None


def _debrief(fn, *args):
    from . import debrief
    try:
        return fn(*args)
    except debrief.DebriefError as e:
        raise HTTPException(e.status, e.message)


@app.put("/opportunities/{notice_id}/debrief")
def set_debrief(notice_id: str, body: DebriefIn, who: Who = Depends(owner)) -> dict:
    """Julio: the award (or exclusion) notice reached him on this day. Sets the
    "Debrief request due" deadline (the notice's own date, else 3 days later) and
    returns a request drafted for him to send himself."""
    from . import debrief
    return {"debrief": _debrief(debrief.set_notice, _require_notice(notice_id), who.name,
                                body.received_on, body.kind, body.stated_deadline)}


@app.get("/opportunities/{notice_id}/debrief")
def get_debrief(notice_id: str, who: Who = Depends(owner)) -> dict:
    from . import debrief
    return {"debrief": debrief.get(_require_notice(notice_id))}


@app.post("/opportunities/{notice_id}/debrief/sent")
def debrief_sent(notice_id: str, body: Optional[DebriefSentIn] = None, who: Who = Depends(owner)) -> dict:
    """Julio sent the request himself: the deadline comes off and the alerts stop."""
    from . import debrief
    return {"debrief": _debrief(debrief.mark_sent, _require_notice(notice_id), body.sent_on if body else None)}


@app.delete("/opportunities/{notice_id}/debrief")
def delete_debrief(notice_id: str, who: Who = Depends(owner)) -> dict:
    from . import debrief
    return {"ok": debrief.remove(_require_notice(notice_id))}


@app.get("/opportunities/{notice_id}/award-watch")
def get_award_watch(notice_id: str, who: Who = Depends(owner)) -> dict:
    """Award watch (bid tracking part 2): who SAM or USAspending says won this
    submitted bid, and the Won or Lost it suggests. Confirm with the usual status."""
    from . import award_watch
    return {"award_watch": award_watch.get(_require_notice(notice_id))}


@app.post("/opportunities/{notice_id}/award-watch/check")
def check_award_watch(notice_id: str, who: Who = Depends(owner)) -> dict:
    """Look now instead of waiting for the daily pass (a few USAspending requests)."""
    from . import award_intel, award_watch, awards
    notice_id = _require_notice(notice_id)
    profile, cfg = award_intel.profile_config()
    try:
        award_watch.check(notice_id, profile, awards.client_for(cfg), cfg)
    except LookupError:
        raise HTTPException(409, "mark the bid submitted first")
    return {"award_watch": award_watch.get(notice_id)}


@app.post("/opportunities/{notice_id}/award-watch/dismiss")
def dismiss_award_watch(notice_id: str, who: Who = Depends(owner)) -> dict:
    """The award found isn't this bid's: forget it and keep watching."""
    from . import award_watch
    out = award_watch.dismiss(_require_notice(notice_id))
    if out is None:
        raise HTTPException(404, "nothing found for this bid yet")
    return {"award_watch": out}


@app.post("/opportunities/{notice_id}/award-watch/stop")
def stop_award_watch(notice_id: str, who: Who = Depends(owner)) -> dict:
    """Stop watching this bid."""
    from . import award_watch
    return {"award_watch": award_watch.stop(_require_notice(notice_id))}


@app.get("/opportunities/{notice_id}/decisions")
def notice_decisions(notice_id: str, who: Who = Depends(owner)) -> dict:
    """Every Jev call and bot status or proposal on this bid, oldest first:
    what was offered, the pick, whether it stuck and how the bid ended."""
    from . import decisions
    notice_id = _require_notice(notice_id)
    return {"notice_id": notice_id, "items": decisions.for_notice(notice_id)}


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
            "build": buildinfo.get(),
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
from .gpr_api import make_board_router as _gpr_board_router  # noqa: E402
from .gpr_api import make_router as _gpr_router  # noqa: E402
app.include_router(_gpr_router(caller))
app.include_router(_gpr_board_router(caller))
# ---- end GPR ----

# ---- Shared bid record: facts, brief, status proposals, subscriptions (docs/bots.md) ----
from .record_api import make_router as _record_router  # noqa: E402
app.include_router(_record_router(auth, owner, owner_or_answerer, lambda nid: _require_notice(nid)))

# ---- Outreach & Quotes: contacts, email trail, kill gate (scanner/outreach.py) ----
from .outreach_api import make_router as _outreach_router  # noqa: E402
app.include_router(_outreach_router(auth, lambda nid: _require_notice(nid)))

# ---- Distributor credit lines and quote requests (scanner/distributors.py) ----
from .distributors_api import make_router as _distributors_router  # noqa: E402
app.include_router(_distributors_router(auth))

from .portals_api import make_router as _portals_router  # noqa: E402
app.include_router(_portals_router(auth))

# ---- Expiring-contract re-compete radar (scanner/recompetes.py) ----
from .recompetes_api import make_router as _recompetes_router  # noqa: E402
app.include_router(_recompetes_router(auth))
# ---- Bid readiness countdown and hygiene archive (scanner/readiness.py) ----
from .readiness_api import make_router as _readiness_router  # noqa: E402
app.include_router(_readiness_router(auth, lambda nid: _require_notice(nid)))

# ---- Attachment PDF trap pre-parser (scanner/attachments.py) ----
from .attachments_api import make_router as _attachments_router  # noqa: E402
app.include_router(_attachments_router(auth))

from .portal_email_api import make_router as _portal_email_router  # noqa: E402
app.include_router(_portal_email_router(auth))

# ---- Waiting on Julio: staged work that needs his yes (scanner/actions.py) ----
from .actions_api import make_router as _actions_router  # noqa: E402
app.include_router(_actions_router(auth, lambda nid: _require_notice(nid)))

# ---- Contract work record: the 12 fields per contract being worked (scanner/work_record.py) ----
from .work_record import make_router as _work_record_router  # noqa: E402
app.include_router(_work_record_router(auth, auth_readonly, lambda nid: _require_notice(nid)))

# ---- Status box on Pursuing and Interested (scanner/status_box.py, Dec 27) ----
from .portal_guard import make_router as _portal_guard_router  # noqa: E402
app.include_router(_portal_guard_router(auth_readonly))

from .status_box import make_router as _status_box_router  # noqa: E402
app.include_router(_status_box_router(auth, auth_readonly, lambda nid: _require_notice(nid)))

# ---- Team profiles: Julio's own IAM (scanner/profiles.py) ----
def root(who: Who = Depends(auth)) -> Who:
    """Julio only: the root account manages the team. No profile can, admin or not."""
    if not who.is_root:
        raise HTTPException(403, "only Julio (the root account) manages team profiles")
    return who


class ProfileIn(BaseModel):
    model_config = {"extra": "forbid"}
    username: Optional[str] = Field(default=None, max_length=32)
    display_name: Optional[str] = Field(default=None, max_length=120)
    email: Optional[str] = Field(default=None, max_length=254)
    role: Optional[str] = Field(default=None, description="viewer (default) | member | admin")
    active: Optional[bool] = None


def _team(fn, *a):
    from . import profiles
    try:
        return fn(*a)
    except profiles.ProfileError as e:
        raise HTTPException(e.status, e.message) from None


@app.get("/timings")
def timings(who: Who = Depends(owner)) -> dict:
    """Dec 26: how long each route has taken since the server started (or the
    last reset): median, 90th percentile and slowest, in milliseconds."""
    return timing.snapshot()


@app.post("/timings/reset")
def timings_reset(who: Who = Depends(owner)) -> dict:
    """Start the timings over, e.g. right before checking a page after a change."""
    timing.clear()
    return timing.snapshot()


@app.get("/team")
def team_list(include_removed: bool = False, who: Who = Depends(owner)) -> dict:
    """Everyone with a profile. Julio and admins can read it; only Julio changes it."""
    from . import profiles
    items = profiles.listing(include_removed)
    return {"root": settings.dashboard_user, "roles": list(profiles.ROLES), "count": len(items), "items": items}


@app.post("/team", status_code=201)
def team_create(body: ProfileIn, who: Who = Depends(root)) -> dict:
    """Make a profile. It starts as a viewer unless Julio picks a role, and it can't
    sign in until he sets its password on the laptop: python -m scanner team set-password NAME"""
    from . import profiles
    return _team(profiles.create, body.model_dump(exclude_unset=True), who.name)


@app.patch("/team/{username}")
def team_change(username: str, body: ProfileIn, who: Who = Depends(root)) -> dict:
    """Change a profile's name, email, role, or turn it off (active: false) and on again."""
    from . import profiles
    data = body.model_dump(exclude_unset=True)
    data.pop("username", None)
    return _team(profiles.change, username, data, who.name)


@app.post("/team/{username}/remove")
def team_remove(username: str, who: Who = Depends(root)) -> dict:
    """Remove a profile for good. It can't sign in again; its log lines stay."""
    from . import profiles
    return _team(profiles.remove, username, who.name)


# ---- Blockers and drafts per contract (scanner/contract_items.py, scanner/mailbox_drafts.py) ----
from .mailbox_drafts import make_router as _mailbox_router  # noqa: E402
app.include_router(_mailbox_router(auth, auth_readonly))      # /drafts/ready before /drafts/{id}
from .send_approve import make_router as _send_router  # noqa: E402
app.include_router(_send_router(auth, auth_readonly))         # /drafts/send-queue before /drafts/{id}
from .send_digest import make_router as _digest_router  # noqa: E402
app.include_router(_digest_router(auth_readonly))
from .send_lane import make_router as _lane_router  # noqa: E402
app.include_router(_lane_router(auth, auth_readonly, lambda nid: _require_notice(nid)))
from .contract_items import make_router as _items_router  # noqa: E402
app.include_router(_items_router(auth, auth_readonly, lambda nid: _require_notice(nid)))

# The dashboard (installable web app). Mounted last so API routes win.
if STATIC_DIR.is_dir():
    app.mount("/app", StaticFiles(directory=STATIC_DIR, html=True), name="app")
