[... earlier output omitted: 611 lines, 29702 characters dropped from the start ...]
        pre = next((str(x) for x in cfg.get("solicitation_prefixes") or [] if sol.startswith(str(x).upper())), None)
        why = f"solicitation {sol} starts {pre}" if pre else None
        if not why and cfg.get("office_regex"):
            office = " ".join(str(opp.get(k) or "") for k in ("office", "subtier", "department"))
            m = _rx(str(cfg["office_regex"])).search(office)
            why = f"office '{m.group(0)}'" if m else None
        if why:
            p = float(cfg["points"])
            boost += p
            reasons.append(f"+{p:g} VA Network Contract Office 7, Southeast GA/SC/AL ({why})")
            tag(str(cfg["flag"]))

    cfg = _disc_block(profile, "hubzone_watch")
    if cfg and track_id in (cfg.get("tracks") or []):
        why = _hubzone_signal(opp, code, title, body, cfg)
        if why:
            hz = float(cfg["points"])
            flag(str(cfg["flag"]), _hubzone_note(why))

    cfg = _disc_block(profile, "low_priority_naics")
    if cfg and naics in {str(n) for n in cfg.get("naics") or []}:
        rule = _intake(profile).get("flooring_rule") or {}
        floor_ok = track_id == cfg.get("flooring_track") and flooring_dominant(title, body, rule)[0]
        if is_vet and floor_ok:
            reasons.append(f"NAICS {naics} scored as normal flooring: {code} set-aside and flooring is the main work")
        else:
            p = float(cfg["points"])
            down += p
            flag(str(cfg["flag"]), f"NAICS {naics} is low priority (general construction); -{p:g}, "
                                   "down-ranked only, never hidden")

    cfg = _disc_block(profile, "winnability")
    if cfg and track_id in (cfg.get("tracks") or []):
        b, d = _winnability(opp, body, cfg, flag, reasons)
        boost += b
        down += d

    lc_cfg = _disc_block(profile, "linecard_sourcing")
    brands: tuple[list[str], list[str]] | None = None
    if lc_cfg and track_id in (lc_cfg.get("tracks") or []):
        brands = linecard_brands(opp, profile)
        on_card, off_card = brands
        carried = lc_cfg.get("distributor_brands")
        if off_card and carried is None:
            from .sourcing import carried_brands
            carried = carried_brands()
        if off_card and carried:
            # a brand off the TD SYNNEX card that an active distributor carries
            from .sourcing import covered_by
            via = {g: d for g in off_card if (d := covered_by(g, carried))}
            if via:
                on_card = on_card + [f"{g} via {d}" for g, d in via.items()]
                off_card = [g for g in off_card if g not in via]
                brands = (on_card, off_card)
        if on_card:
            p = float(lc_cfg["points"])
            boost += p
            tag(str(lc_cfg["flag"]))
            reasons.append(f"+{p:g} TD SYNNEX line card: {', '.join(on_card[:3])} (Pardo can source it)")
        elif off_card:
            flag(str(lc_cfg["gap_flag"]), f"{', '.join(off_card[:3])} not on the TD SYNNEX line card: "
                                          "a second distributor or an OEM partner quote is needed")

    cfg = _disc_block(profile, "oem_resale")
    if cfg and (not cfg.get("tracks") or track_id in cfg["tracks"]):
        rx = _rx(str(cfg.get("regex") or DISCOVERY_DEFAULTS["oem_resale"]["regex"]))
        m = rx.search(title) or rx.search(body)
        if m:
            partner = next((str(p) for p in cfg.get("partners_on_file") or []
                            if str(p).strip() and (_kw_rx(str(p)).search(title) or _kw_rx(str(p)).search(body))),
                           None)
            if is_vet:
                reasons.append(f"no OEM-resale penalty: {code} set-aside ('{m.group(0)}')")
            elif partner:
                reasons.append(f"no OEM-resale penalty: {partner} is a partner/distributor on file ('{m.group(0)}')")
            elif (lc_cfg and track_id in (lc_cfg.get("tracks") or [])
                  and (brands if brands is not None else linecard_brands(opp, profile))[0]):
                on_card = (brands if brands is not None else linecard_brands(opp, profile))[0]
                p = float(lc_cfg["oem_points"])
                down += p
                flag(str(cfg["flag"]), f"'{m.group(0)}': OEM/manufacturer authorization may be needed under "
                                       f"{code or 'no set-aside'}; {', '.join(on_card[:3])} is on the TD SYNNEX "
                                       f"line card, so -{p:g} instead of -{float(cfg['points']):g}")
            else:
                p = float(cfg["points"])
                down += p
                flag(str(cfg["flag"]), f"'{m.group(0)}': brand-name resale needing OEM/manufacturer "
                                       f"authorization under {code or 'no set-aside'}; -{p:g}, penalty only")
    return boost, down, hz


# ------------------------------------------- clearance in the text (Dec 22) ---
# intake.clearance_text: a clearance named in the DESCRIPTION rejects a bid the
# same way the title rule does, unless the same sentence says it is not needed
# ("DD 254 not required", "no security clearance is required"). Attachments
# mention SECRET / DD 254 in boilerplate, so there it is only a flag
# (CLEARANCE_DOCS) for the finalist check to settle. No block = rule off.
_SENTENCE = re.compile(r"(?<=[.;!?])\s+|\n+")


def _clearance_cfg(profile: dict) -> dict | None:
    cfg = _intake(profile).get("clearance_text")
    if not isinstance(cfg, dict) or not cfg.get("enabled", True) or not cfg.get("regex"):
        return None
    return cfg


def clearance_mentions(text: str, cfg: dict) -> list[str]:
    """The clearance phrases in text whose sentence does not say they are not needed."""
    if not text:
        return []
    rx = _rx(str(cfg["regex"]))
    if not rx.search(text):
        return []
    neg = _rx(str(cfg["not_required_regex"])) if cfg.get("not_required_regex") else None
    out = []
    for sentence in _SENTENCE.split(text):
        for m in rx.finditer(sentence):
            if neg is None or not neg.search(sentence):
                out.append(m.group(0))
    return out


# ----------------------------------------- restricted vehicles (Dec 22) ---
# intake.restricted_vehicles: a buy placed through a contract vehicle Pardo does
# not hold (NASA SEWP, GSA schedules / eBuy, NITAAC CIO-CS / CIO-SP3, Army ITES,
# 2GIT ...). holders_only_regex ("only SEWP V contract holders may quote",
# "issued under GSA MAS") rejects a bid; a plain mention is the RESTRICTED_VEHICLE
# flag. Vehicles named in `held` (none today) never reject. No block = rule off.

def restricted_vehicle(title: str, body: str, profile: dict) -> tuple[str, str] | None:
    """('reject' | 'flag', matched text) or None."""
    cfg = _intake(profile).get("restricted_vehicles")
    if not isinstance(cfg, dict) or not cfg.get("enabled", True):
        return None
    held = [str(h).lower() for h in cfg.get("held") or [] if str(h).strip()]
    neg = _rx(str(cfg["not_limited_regex"])) if cfg.get("not_limited_regex") else None
    found = None
    for sentence in _SENTENCE.split(f"{title}\n{body}"):
        # "open to holders and non-holders alike", "need not be a GSA schedule
        # holder": the sentence says the vehicle is NOT a limit, so no reject
        limited = not (neg and neg.search(sentence))
        for kind, key in (("reject", "holders_only_regex"), ("flag", "mention_regex")):
            rx = cfg.get(key)
            for m in _rx(str(rx)).finditer(sentence) if rx else ():
                said = m.group(0)
                if any(h in said.lower() for h in held):
                    continue
                if kind == "reject" and limited:
                    return "reject", said.strip()
                found = found or ("flag", said.strip())
    return found


# Your latest label on a notice beats the judgement filters (relevance, flooring,
# geography, capability, short deadline, Jev): it is flagged, never dropped.
# Facts still reject: ineligible set-aside, inactive, awarded, cancelled,
# overseas, deadline passed, duplicate.
# Dec 24: research joined. A lead marked research (the Augusta fiber bid) was
# still rejected by a low relevance score, while the lists kept it pinned. The
# dashboard lists use this same tuple (api.PINNED_LABELS), so the two agree.
KEEP_LABELS = ("interested", "bid", "research")


# ------------------------------------------------- Sprint 10: E-Rate SPIN ---
# A notice that mentions USAC, E-Rate, FCC Form 470/471 or a SPIN, or came from
# the E-Rate source, gets the SPIN_REQUIRED flag: bidding needs a USAC Service
# Provider Identification Number. A flag only: the score, bucket, rejected_by
# and every row stay as they are, and it is added to rejected notices too so it
# shows on the detail view. Profile: intake.spin_required (all keys optional).
SPIN_DEFAULTS = {
    "enabled": True,
    # case-insensitive. Word-bounded, so "USACE" (Army Corps) and "moderate"
    # do not match.
    "regex": (r"\be-?rate\b|\busac\b|\buniversal service administrative co(mpany)?\b"
              r"|\b(fcc\s+)?form\s*#?\s*47[01]\b|\bschools and libraries program\b"
              r"|\bservice provider identification number\b"),
    # case-sensitive: upper-case SPIN only, so "spin up a server" is not one.
    "case_sensitive_regex": r"\bSPIN\b",
    "sources": ["erate"],
}


def _spin_cfg(profile: dict) -> dict | None:
    raw = _intake(profile).get("spin_required")
    cfg = dict(SPIN_DEFAULTS)
    if isinstance(raw, dict):
        cfg.update({k: v for k, v in raw.items() if v is not None})
    elif raw is False:
        return None
    return cfg if cfg.get("enabled", True) else None


def _apply_spin_required(opp: dict, profile: dict, result: dict) -> None:
    cfg = _spin_cfg(profile)
    if cfg is None:
        return
    source = (opp.get("source") or "").strip().lower()
    why = None
    if source and source in {str(s).strip().lower() for s in cfg.get("sources") or []}:
        why = f"source is {source}"
    else:
        raw = f"{html.unescape(opp.get('title') or '')}\n{html.unescape(opp.get('description') or '')}"
        m = None
        if cfg.get("regex"):
            m = _rx(str(cfg["regex"])).search(raw)
        if m is None and cfg.get("case_sensitive_regex"):
            m = _rx_cs(str(cfg["case_sensitive_regex"])).search(raw)
        if m is not None:
            why = f"'{m.group(0)}' in the notice"
    if why is None:
        return
    flags = result["flags"]
    if "SPIN_REQUIRED" not in flags:
        flags.append("SPIN_REQUIRED")
        result["reasons"].append(f"⚑ SPIN_REQUIRED: E-Rate / USAC work ({why}); bidding needs a USAC SPIN "
                                 "(Service Provider Identification Number) and Form 470/471 timing. "
                                 "Flag only: score and bucket unchanged")


@lru_cache(maxsize=64)
def _rx_cs(pattern: str) -> re.Pattern:
    return re.compile(pattern)


# ----------------------------------------- Sprint 10: non-fit trade screen ---
# intake.non_fit_trades screens notices whose TITLE names a trade Pardo does not
# do (roofing, janitorial, staffing ...). A profile without the block (or with
# enabled: false) scores exactly as before. Protection, most important first:
#   1. Earlier hard filters win: an already-rejected notice keeps its reason.
#   2. Only the title counts. Descriptions mention everything somewhere ("the
#      VA medical center", "janitorial staff will clear the room").
#   3. protect_regex in the title (IT hardware, network, cloud, software,
#      E-Rate, flooring words) saves it. The flooring words exclude janitorial
#      phrases ("floor care", "carpet cleaning", "VCT stripping"), and "social
#      network" is not a network.
#   4. An IT NAICS (protect_naics; 4-5 digit entries are prefixes) or an IT PSC
#      (protect_psc_prefixes: 7..., D...) saves it, as does a real hardware
#      delivery (scanner.nmr.reseller_product on title + description, the same
#      test the 541519 supply gate uses).
#   5. Lanes B / C (never_no_bid) are NOT protected by lane alone: every notice
#      that wins the cloud_it / resell_supply track gets that lane, sometimes on
#      a single weak word ("network", "equipment"). Their real IT / supply
#      notices are already saved by rules 3-4, so lane membership adds nothing
#      but false protection for a janitorial or catering title.
#   6. strict_trades (staffing): only strict_protect_regex (IT hardware words)
#      in the title saves it; IT NAICS/PSC do not, because a staffing / body
#      shop notice under 541512 is still labor services.
#   7. A notice you labelled interested/bid/research (KEEP_LABELS), or one already on
#      your board when a rescore runs (keep_visible), is flagged, never hidden.
_NON_FIT_REJECT = "non_fit_trade"


def _non_fit_cfg(profile: dict) -> dict | None:
    cfg = _intake(profile).get("non_fit_trades")
    if not isinstance(cfg, dict) or not cfg.get("enabled", True) or not cfg.get("trades"):
        return None
    return cfg


def _trade_pattern(spec) -> str:
    """A trade is a regex string, or a list of words/phrases (whole word)."""
    if isinstance(spec, (list, tuple)):
        return r"(?<![a-z0-9])(" + "|".join(re.escape(str(w).lower()) for w in spec if str(w).strip()) + r")(?![a-z0-9])"
    return str(spec)


def _naics_protected(naics: str, codes) -> bool:
    return bool(naics) and any(naics == str(c) or (len(str(c)) < 6 and naics.startswith(str(c)))
                               for c in codes or [])


def non_fit_trade(opp: dict, profile: dict) -> tuple[str, str] | None:
    """(trade, matched word) when the title names a non-fit trade and nothing
    protects the notice; else None. Pure and cheap: no database, no I/O."""
    cfg = _non_fit_cfg(profile)
    if cfg is None:
        return None
    title = html.unescape(opp.get("title") or "").lower()
    if not title.strip():
        return None
    hit = None
    for trade, spec in (cfg.get("trades") or {}).items():
        pat = _trade_pattern(spec)
        if pat and (m := _rx(pat).search(title)):
            hit = (str(trade), m.group(0))
            break
    if hit is None:
        return None
    strict = hit[0] in {str(t) for t in cfg.get("strict_trades") or []}
    if strict:
        rx = cfg.get("strict_protect_regex")
        return None if rx and _rx(str(rx)).search(title) else hit
    if cfg.get("protect_regex") and _rx(str(cfg["protect_regex"])).search(title):
        return None
    naics = (opp.get("naics") or "").strip()
    if _naics_protected(naics, cfg.get("protect_naics")):
        return None
    psc = (opp.get("psc") or "").strip().upper()
    if psc and any(psc.startswith(str(p).upper()) for p in cfg.get("protect_psc_prefixes") or []):
        return None
    if cfg.get("protect_hardware_delivery", True) and nmr.reseller_product(title, (opp.get("description") or "").lower()):
        return None
    return hit


def _apply_non_fit(opp: dict, profile: dict, result: dict, label: str | None, keep_visible: bool) -> None:
    if result.get("rejected_by"):
        return      # an earlier hard filter already said no; keep its reason
    hit = non_fit_trade(opp, profile)
    if hit is None:
        return
    trade, word = hit
    flags, reasons = result["flags"], result["reasons"]
    for name in ("NON_FIT_TRADE", "NEGATIVE_KEYWORD"):
        if name not in flags:
            flags.append(name)
    nice = trade.replace("_", " ")
    if label in KEEP_LABELS:
        reasons.append(f"⚑ NON_FIT_TRADE: title names {nice} work ('{word}'); kept because you labelled it {label}")
        return
    if keep_visible and result.get("bucket") != "not_useful":
        reasons.append(f"⚑ NON_FIT_TRADE: title names {nice} work ('{word}'); kept because it was already "
                       "on your board (a rule change never hides a lead you already see)")
        return
    reasons.append(f"REJECTED ({_NON_FIT_REJECT}): title names {nice} work ('{word}'), a trade Pardo Digital "
                   "does not do, and no IT, network, cloud, hardware or flooring signal protects it")
    result["rejected_by"] = _NON_FIT_REJECT
    result["bucket"] = "not_useful"


# ------------------------------------------------- finalist check (Dec 22) ---
# Claude's summary of the top matches answers blocker questions after reading
# the files (scanner.summaries.Blockers). profile `finalist:` says which
# blockers reject a bid, cap it at maybe, or only flag it. Labels interested /
# bid and capture leads are never rejected by it; shadow mode only flags.
FINALIST_TEXT = {
    "clearance_required": "a security clearance is required",
    "restricted_vehicle": "only holders of a contract vehicle Pardo does not hold can bid",
    "locked_channel": "only the manufacturer's authorized partners may sell it",
    "bonding_required": "a bond is required",
    "taa_required": "Trade Agreements Act products only",
    "section_889": "Section 889 applies (no covered telecom equipment)",
}


def _finalist_hits(blockers: dict, keys, profile: dict) -> list[str]:
    held = [str(h).lower() for h in (_intake(profile).get("restricted_vehicles") or {}).get("held") or []]
    partners = [str(p) for p in ((profile.get("discovery") or {}).get("oem_resale") or {}).get("partners_on_file") or []]
    out = []
    for key in keys or []:
        val = blockers.get(key)
        if not val:
            continue
        if key == "restricted_vehicle" and any(h in str(val).lower() for h in held):
            continue
        if key == "locked_channel":
            # a channel locked to a brand Pardo is a partner of is no blocker,
            # but only when every brand the quote names is such a partner
            quote = str(blockers.get("locked_channel_quote") or "")
            named = [p for p in partners if p.strip() and _kw_rx(p.lower()).search(quote.lower())]
            on, off = linecard_brands({"title": "", "description": quote}, profile)
            others = [b for b in on + off if not any(_kw_rx(p.lower()).search(b.lower()) for p in named)]
            if named and not others:
                continue
        quote = blockers.get("clearance_quote") if key == "clearance_required" else (
            blockers.get("locked_channel_quote") if key == "locked_channel" else
            val if key == "restricted_vehicle" else None)
        text = FINALIST_TEXT[key] + (f" ('{str(quote)[:120]}')" if quote else "")
        out.append(text)
    return out


def _apply_finalist(profile: dict, result: dict, label: str | None, finalist: dict | None) -> None:
    cfg = profile.get("finalist")
    if not finalist or not isinstance(cfg, dict) or not cfg.get("enabled", True) or result.get("rejected_by"):
        return
    active = cfg.get("mode", "shadow") == "active"
    flags, reasons = result["flags"], result["reasons"]

    def tag(name: str, why: str) -> None:
        if name not in flags:
            flags.append(name)
        reasons.append(f"⚑ {name}: Claude read the files: {why}")

    for why in _finalist_hits(finalist, cfg.get("flag"), profile):
        tag("FINALIST_NOTE", why)
    demote = _finalist_hits(finalist, cfg.get("demote"), profile)
    for why in demote:
        tag("FINALIST_REVIEW", why)
    reject = _finalist_hits(finalist, cfg.get("reject"), profile)
    for why in reject:
        tag("FINALIST_BLOCKER", why)
    if not active:
        return
    if reject and result.get("pursuit") == "bid" and label not in KEEP_LABELS:
        reasons.append(f"REJECTED (finalist): Claude read the files: {reject[0]}")
        result["rejected_by"] = "finalist"
        result["bucket"] = "not_useful"
        return
    if label in KEEP_LABELS or result.get("pursuit") != "bid":
        return      # a lead you labelled, or a capture lead, is only flagged
    if (reject or demote) and result.get("bucket") == "interested":
        reasons.append("capped at maybe: the finalist check found a blocker to review")
        result["bucket"] = "maybe"


def score_notice(opp: dict, profile: dict, now: datetime | None = None, doc_text: str = "",
                 jev: dict | None = None, label: str | None = None, keep_visible: bool = False,
                 finalist: dict | None = None) -> dict:
    """jev: the notice's latest Jev answers {fit, it_remote, line} (optional).

    keep_visible: the notice is already shown (interested/maybe) and this is a
    rescore; the non-fit trade screen then flags it instead of hiding it.

    finalist: the blocker answers of the notice's current Claude summary
    (scanner.summaries.Blockers), applied per the profile's `finalist:` block.

    Result keys: score, bucket (interested|maybe|not_useful), track, lane,
    pursuit (bid|capture: Sources Sought, Presolicitation, Special Notice, and
    RFI / white-paper / CSO wording are capture leads, "not a bid yet"),
    flags (review flags such as CERTIFICATION, LARGE_VEHICLE),
    reasons, rejected_by, resolved_state, location_basis, location_confidence,
    location_note."""
    result = _score_notice_core(opp, profile, now, doc_text, jev, label)
    # Run after every rule (and every early return) so all ingest paths get
    # them: the trade screen only touches notices nothing else rejected, and
    # SPIN_REQUIRED is a flag on every result, rejected or not.
    _apply_non_fit(opp, profile, result, label, keep_visible)
    _apply_spin_required(opp, profile, result)
    _apply_finalist(profile, result, label, finalist)
    return result


def _score_notice_core(opp: dict, profile: dict, now: datetime | None = None, doc_text: str = "",
                       jev: dict | None = None, label: str | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    jev = jev or {}
    jev_it_remote, jev_fit = jev.get("it_remote"), jev.get("fit")
    keep = label in KEEP_LABELS
    reasons: list[str] = []
    flags: list[str] = []
    intake = _intake(profile)
    lanes_cfg = intake.get("lanes") or {}
    geo_cfg = profile.get("geography") or {}
    targets = {str(k).upper(): v for k, v in (geo_cfg.get("states") or {}).items()}
    loc = geo.resolve(opp, set(targets), geo_cfg.get("zip3"))
    result = {
        "score": 0.0, "bucket": "not_useful", "track": None, "lane": None, "pursuit": None,
        "flags": flags, "reasons": reasons, "rejected_by": None, "resolved_state": loc["state"],
        "location_basis": loc["basis"], "location_confidence": loc.get("confidence"),
        "location_note": loc.get("note"),
    }

    def reject(rule: str, why: str) -> dict:
        reasons.append(f"REJECTED ({rule}): {why}")
        result["rejected_by"] = rule
        return result

    def flag(name: str, why: str) -> None:
        if name not in flags:
            flags.append(name)
        reasons.append(f"⚑ {name}: {why}")

    # ---- hard filters --------------------------------------------------
    set_asides = profile.get("set_asides") or {}
    code = normalize_set_aside(opp.get("set_aside_code"), opp.get("set_aside"))
    sa_status = _set_aside_status(code, profile)
    if sa_status == "untargeted":
        return reject("set_aside", f"set-aside {code or 'none'} not targeted")
    if (opp.get("active") or "Yes").lower() not in ("yes", "true"):
        return reject("inactive", "notice is archived/inactive")
    types = profile.get("notice_types") or {}
    # SAM keeps the ORIGINAL type in BaseType: a presolicitation that was later
    # awarded has BaseType=Presolicitation, Type=Award Notice. Judge by the
    # current type unless it's the generic amendment type.
    current_type = opp.get("type") or ""
    base_type = opp.get("base_type") or current_type
    # An E-Rate Form 470 is not a SAM type; it is judged as its base type (Solicitation).
    from .erate import FORM_TYPE as ERATE_FORM
    effective = base_type if current_type.startswith("Modification") or current_type == ERATE_FORM \
        else current_type
    if effective not in types:
        return reject("notice_type", f"type '{effective}' not targeted")
    if opp.get("award_date"):
        # the bulk CSV keeps the original type on some awarded notices; an
        # award date means the contract went out already
        return reject("awarded", f"already awarded ({str(opp['award_date'])[:10]}); "
                                 f"the type still says {effective}")
    base_type = effective
    capture_types = intake.get("capture_types") or []
    # Type first (Special Notice is always capture). Phrases catch an RFI or
    # white-paper call that SAM typed as a solicitation. A later amendment whose
    # current type is Solicitation, and whose opening does not use those phrases,
    # scores as a bid again.
    pursuit = "capture" if base_type in capture_types or _marked_capture(opp, intake) else "bid"
    result["pursuit"] = pursuit
    if sa_status == "uncertified":
        if pursuit == "bid":
            hz_watch = hubzone_watch_on_reject(opp, profile, code)
            if hz_watch:
                flag(*hz_watch)     # watch only: the reject below stands
            return reject("set_aside", f"set-aside {code} is one you are not certified for")
        flag("CERTIFICATION", f"set-aside {code} is one you are not certified for; "
                              "capture lead only (teaming angle?)")
    title = (opp.get("title") or "").lower()
    body = (opp.get("description") or "").lower()
    if "cancel" in (opp.get("type") or "").lower() and re.search(r"\bcancel", title):
        return reject("cancelled", "notice appears cancelled")
    if loc.get("overseas"):
        return reject("overseas", "place of performance is outside the US "
                                  f"({loc.get('overseas_note') or opp.get('pop_country')})")
    # SAM's year typo is corrected here (raw values in, whatever the caller).
    deadline, year_corrected = effective_deadline.effective(opp.get("response_deadline"), opp.get("posted_at"))
    days_left = None
    if deadline is not None:
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        days_left = (deadline - now).total_seconds() / 86400
        if days_left < 0:
            return reject("deadline_passed", f"response deadline {deadline:%Y-%m-%d} passed")
    if year_corrected:
        reasons.append(f"deadline read as {deadline:%Y-%m-%d}: {effective_deadline.NOTE}")
    excluded_naics = {str(n) for n in intake.get("excluded_naics") or []}
    naics = (opp.get("naics") or "").strip()

    # ---- per-track relevance ------------------------------------------
    min_relevance = profile.get("min_relevance", 15)
    doc_cfg = _doc_settings(profile)
    docs = doc_text.lower() if doc_cfg and doc_text else ""
    remote_pass = _jev_remote_pass(profile)
    promote_at, drop_below = _jev_gates(profile)
    promote = promote_at is not None and jev_fit is not None and jev_fit >= promote_at
    text = f"{title}\n{body}"
    best, cands = None, {}
    # Georgia SLED bids have no FAR set-aside. The flooring track's
    # no_set_aside: false rule is for federal notices; it must not drop a GPR lead.
    from .erate import SOURCE as ERATE_SOURCE
    from .sled import PORTALS
    sled = (opp.get("source") or "") in ("gpr", "portal_email", ERATE_SOURCE, *PORTALS)
    sam = (opp.get("source") or "") in ("", "api", "bulk_csv", "sam")
    reseller = sam and naics == "541519" and intake.get("hardware_only_541519")
    if reseller and not nmr.reseller_product(title, body):
        if not keep:
            return reject("hardware_only", "NAICS 541519 needs a hardware product to deliver")
        flag("KEPT_BY_LABEL", "No clear hardware delivery under NAICS 541519")
        reseller = False

    sweet = None
    if sam and code == "SBA" and intake.get("sba_hardware_points"):
        sweet = nmr.assess(code, naics, title=title, description=body, notice_type=opp.get("type"),
                           est=opp.get("est"), award_amount=opp.get("award_amount"),
                           psc=opp.get("psc"))["nmr_exempt_reason"]

    for track_id, track in (profile.get("tracks") or {}).items():
        rel, why = _score_track(opp, track, title, body, docs, doc_cfg)
        hardware_delivery = (sweet or reseller) and track_id == "resell_supply"
        if hardware_delivery and rel < min_relevance:
            why.append(f"+{min_relevance - rel:g} hardware delivery meets supply lane minimum")
            rel = min_relevance
        lane = lane_for(opp, track_id, profile)
        lane_cfg = lanes_cfg.get(lane) or {}
        block = None
        if code is None and not track.get("no_set_aside") and not sled:
            block = ("set_aside", f"no set-aside, and the '{track_id}' track only takes set-asides "
                                  f"(tracks.{track_id}.no_set_aside)")
        elif code is None and naics in excluded_naics:
            block = ("set_aside", f"no set-aside, and NAICS {naics} is deliberately outside the NAICS plan")
        elif lane_cfg.get("title_regex") and not _rx(lane_cfg["title_regex"]).search(title):
            block = ("not_relevant", f"lane {lane} needs a matching word in the title")
        dominant_why = None
        if block is None and lane_cfg.get("flooring_dominant"):
            ok, dominant_why = flooring_dominant(title, body, intake.get("flooring_rule") or {}, docs)
            if not ok:
                block = ("not_flooring", f"lane {lane}: flooring is not the main work ({dominant_why})")
        # geography is lane/track-specific (IT can be remote, flooring can't)
        mode = lane_cfg.get("geography") or ("remote" if track.get("remote_ok") else "onsite")
        geo_pts, geo_why, geo_reject = _geography(mode, lane_cfg, loc, targets, title, text,
                                                  remote_pass, jev_it_remote, naics,
                                                  (opp.get("psc") or "").strip().upper())
        if hardware_delivery and mode == "delivery" and (geo_reject or geo_pts < 0):
            geo_pts, geo_why = 0, "+0 hardware delivery ships nationwide"
        elif block is None and geo_reject:
            block = ("geography", geo_reject)
        cand = {"track": track_id, "lane": lane, "rel": rel, "why": why, "geo_pts": geo_pts,
                "geo_why": geo_why, "block": block, "dominant_why": dominant_why}
        cand["rank"] = (block is None and rel >= min_relevance, rel + geo_pts)
        cands[track_id] = cand
        if best is None or cand["rank"] > best["rank"]:
            best = cand

    supply = cands.get("resell_supply")
    if (sweet or reseller) and supply and not supply["block"]:
        best = supply
    if best is None:
        return reject("no_tracks", "profile has no tracks")
    promoted_track = False
    if best["rel"] < min_relevance and promote:
        # Keywords missed it but Jev rates it a strong fit: use the track Jev
        # names (if its rules allow), else any track that allows it.
        jev_track = JEV_LINE_TRACKS.get(jev.get("line"), jev.get("line"))
        order = sorted(cands.values(), key=lambda c: (c["track"] != jev_track, -c["rel"]))
        alt = next((c for c in order if c["block"] is None), None)
        if alt is not None:
            best, promoted_track = alt, True
    result["track"] = best["track"]
    result["lane"] = best["lane"]
    lane_cfg = lanes_cfg.get(best["lane"]) or {}
    never_no_bid = bool(lane_cfg.get("never_no_bid"))
    reasons.extend(best["why"])
    if best["rel"] < min_relevance and not promoted_track:
        why = f"relevance {best['rel']:g} < {min_relevance} for best track '{best['track']}'"
        if not keep:
            result["lane"] = None       # no lane for work that is not in any track
            return reject("not_relevant", why)
        flag("KEPT_BY_LABEL", f"{why}; kept because you labelled it {label}")
    if best["block"]:
        if not keep:
            return reject(*best["block"])
        flag("KEPT_BY_LABEL", f"{best['block'][1]}; kept because you labelled it {label}")
    if best["lane"]:
        reasons.append(f"lane {best['lane']}: {lane_cfg.get('label') or best['lane']}")
    if best["dominant_why"]:
        reasons.append(f"flooring is the main work ({best['dominant_why']})")

    # ---- out-of-capability & review flags (title) -------------------
    hits = [(name, m.group(0)) for name, rx in (intake.get("out_of_capability") or {}).items()
            if (m := _rx(str(rx)).search(title))]
    hard = [(n, w) for n, w in hits if n == "clearance" or not never_no_bid]
    if hard and pursuit == "bid" and not keep:
        return reject("out_of_capability", "title looks like work outside your capability: "
                      + ", ".join(f"{n.replace('_', ' ')} ('{w}')" for n, w in hard))
    for name, word in hits:
        flag("CLEARANCE" if name == "clearance" else "OUT_OF_CAPABILITY",
             f"title suggests {name.replace('_', ' ')} ('{word}'); review")
    clr = _clearance_cfg(profile)
    if clr:
        said = clearance_mentions(body, clr)
        if said and pursuit == "bid" and not keep:
            return reject("out_of_capability", f"the description says the work needs a clearance ('{said[0]}'), "
                                               "and Pardo Digital holds none")
        if said:
            kept = f"you labelled it {label}" if keep else "capture lead"
            flag("CLEARANCE", f"description names a clearance ('{said[0]}'); kept: {kept}; review")
        in_docs = clearance_mentions(docs, clr) if docs else []
        if in_docs and clr.get("documents_flag", True):
            flag("CLEARANCE_DOCS", f"attachments mention '{in_docs[0]}' ({len(in_docs)}x). Not rejected: "
                                   "attachments often carry it as boilerplate; the finalist check reads the files")
    veh = restricted_vehicle(title, body, profile)
    if veh and veh[0] == "reject" and pursuit == "bid" and not keep:
        return reject("restricted_vehicle", f"only holders of a contract vehicle Pardo Digital does not hold "
                                            f"can bid ('{veh[1]}')")
    if veh:
        flag("RESTRICTED_VEHICLE", f"names a contract vehicle Pardo Digital does not hold ('{veh[1]}'); "
                                   "check whether only its holders can bid")
    for name, rx in (intake.get("review_flags") or {}).items():
        m = _rx(str(rx)).search(title)
        if m:
            flag(str(name), f"'{m.group(0)}' in title; review")
            if pursuit == "capture" and name == "LARGE_VEHICLE":
                flag("SIZE", "may be large; capture leads are never rejected for size")
    if days_left is not None and days_left < profile.get("min_days_to_respond", 0):
        if not never_no_bid and not keep:
            return reject("deadline_too_close", f"only {days_left:.1f} days to respond")
        kept = f"you labelled it {label}" if keep else f"lane {best['lane']} is never auto-no-bid"
        flag("DEADLINE", f"only {days_left:.1f} days to respond (kept: {kept})")

    # ---- context bonuses ----------------------------------------------
    total = best["rel"]
    if code is None:
        pts = set_asides.get(NONE_SET_ASIDE, 0)
        total += pts
        reasons.append(f"+{pts} No set-aside: competing with large businesses")
        if "NO_SET_ASIDE" not in flags:
            flags.append("NO_SET_ASIDE")
    elif sa_status == "uncertified":
        reasons.append(f"+0 set-aside {code} (not certified)")
    else:
        total += set_asides[code]; reasons.append(f"+{set_asides[code]} set-aside {code}")
    if (opp.get("source") or "") == "gpr":
        reasons.append("Georgia GPR / SLED: state, school, or local bid (no federal set-aside)")
    elif sled:
        reasons.append("SLED: state, school, or local bid (no federal set-aside)")
    total += types[base_type]; reasons.append(f"+{types[base_type]} {base_type}")
    if pursuit == "capture":
        reasons.append("capture lead: not a bid yet")
    total += best["geo_pts"]
    if best["geo_why"]:
        reasons.append(best["geo_why"])
    if loc.get("confidence") in ("MEDIUM", "LOW") and loc["basis"] in ("text", "zip", "office"):
        reasons.append(f"location {loc['confidence']} confidence: {loc.get('note')}")
    # A lane may set its own tight-deadline line (Dec 22: hardware RFQs run 2-7
    # days and a distributor quote takes hours, so lane C only loses points under 2).
    tight_days = lane_cfg.get("tight_deadline_days", profile.get("tight_deadline_days", 0))
    if days_left is not None and days_left < tight_days:
        total -= 10; reasons.append(f"-10 tight deadline ({days_left:.1f} days)")

    # ---- discovery re-aim (profile `discovery:`): boosts, watch flags, down-ranks
    disc_boost, disc_down, disc_hz = _discovery_adjust(opp, profile, best["track"], code, title, body,
                                                       flag, flags, reasons)
    if sweet and best["track"] == "resell_supply":
        points = intake["sba_hardware_points"]
        total += points
        flag("SBA_NMR_SWEET_SPOT", f"+{points:g} SBA hardware. {sweet}")
    total += disc_boost
    before_down = max(0.0, min(100.0, total))
    total -= disc_down

    total = max(0.0, min(100.0, total))
    th = profile.get("thresholds") or {}
    if promote and total < jev_fit:
        reasons.append(f"↑ raised from {total:g} to {jev_fit:.0f}: Jev rates it a strong fit "
                       f"({jev_fit:.0f} ≥ {promote_at:g})")
        total = float(jev_fit)
    bucket = ("interested" if total >= th.get("interested", 60)
              else "maybe" if total >= th.get("maybe", 35) else "not_useful")
    if disc_down and bucket == "not_useful" and before_down >= th.get("maybe", 35):
        # a down-rank lowers the order; it never hides a notice that would be shown
        reasons.append(f"kept as maybe: down-ranked -{disc_down:g}, never hidden (score {total:g})")
        bucket = "maybe"
    if disc_hz:
        # HUBZone watch points re-order only: never across the maybe /
        # interested / instant-alert line (certification is pending)
        lines = sorted(float(v) for v in (th.get("maybe", 35), th.get("interested", 60), th.get("instant_alert"))
                       if _num_or_none(v) is not None and float(v) > total)
        raised = min(100.0, total + disc_hz)
        if lines and raised >= lines[0]:
            raised = max(total, round(lines[0] - 0.1, 1))
        reasons.append(f"+{raised - total:g} {HUBZONE_WATCH_TEXT}: ranking only, never changes the bucket or alerts")
        total = raised
    result["score"] = round(total, 1)
    floor = lane_cfg.get("min_bucket")
    if floor == "maybe" and bucket == "not_useful":
        reasons.append(f"kept as maybe: lane {best['lane']} is never auto-no-bid (score {total:g})")
        bucket = "maybe"
    if keep and bucket == "not_useful":
        reasons.append(f"kept as maybe: you labelled it {label} (score {total:g})")
        bucket = "maybe"
    if "CERTIFICATION" in flags and bucket == "interested":
        reasons.append("capped at maybe: set-aside you are not certified for")
        bucket = "maybe"
    result["bucket"] = bucket
    if (drop_below is not None and jev_fit is not None and jev_fit < drop_below
            and result["bucket"] != "not_useful"):
        protected = {normalize_set_aside(c) for c in (profile.get("jev") or {}).get("never_drop_set_asides") or []}
        cots = jev.get("cots_it")
        cots_min = float((profile.get("jev") or {}).get("cots_it_min", COTS_IT_MIN))
        if keep:
            flag("JEV_LOW_FIT", f"Jev rates it not Pardo's work (fit {jev_fit:.0f} < {drop_below:g}); "
                                f"kept because you labelled it {label}")
        elif best["track"] == "resell_supply" and (cots is None or cots >= cots_min):
            # Supply / resell: the fit question judges Pardo's lines. Unless Jev
            # also says this is not a commercial IT product, the rules decide.
            why = ("Jev has not been asked the hardware question for it yet" if cots is None
                   else f"Jev rates it a commercial IT product a reseller can source ({cots:.0%})")
            flag("JEV_LOW_FIT", f"Jev rates it a weak fit (fit {jev_fit:.0f} < {drop_below:g}); "
                                f"not moved because {why}")
        elif code is not None and code in protected:
            flag("JEV_LOW_FIT", f"Jev rates it not Pardo's work (fit {jev_fit:.0f} < {drop_below:g}); "
                                f"kept for review because Jev may not drop {code} set-asides")
            result["bucket"] = "maybe"
        elif never_no_bid:
            flag("JEV_LOW_FIT", f"Jev rates it not Pardo's work (fit {jev_fit:.0f} < {drop_below:g}); "
                                f"kept for review because lane {best['lane']} is never auto-no-bid")
            result["bucket"] = "maybe"
        else:
            reject("jev", f"Jev rates it not Pardo's work (fit {jev_fit:.0f} < {drop_below:g}); rules gave {total:g}")
            result["bucket"] = "not_useful"
    return result


def store_score(conn, opp: dict, profile: dict, pid: str, result: dict) -> dict:
    """Insert the normal score for one notice.

    If a score row is already there, return it and leave it alone. Manual ingest
    uses this so a repeat call cannot rewrite a score Julio or a later scan wrote.
    """
    existing = conn.execute(select(scores.c.score, scores.c.bucket, scores.c.track, scores.c.lane,
                                   scores.c.pursuit, scores.c.flags, scores.c.rejected_by)
                            .where(scores.c.notice_id == opp["notice_id"],
                                   scores.c.profile_id == pid)).first()
    if existing is not None:
        return {"score": existing.score, "bucket": existing.bucket, "track": existing.track,
                "lane": existing.lane, "pursuit": existing.pursuit,
                "flags": list(existing.flags or []), "rejected_by": existing.rejected_by}
    now = utcnow()
    note = result.get("location_note") or ""
    row = {
        "notice_id": opp["notice_id"], "profile_id": pid, "score": result["score"],
        "bucket": result["bucket"], "track": result["track"],
        "resolved_state": result["resolved_state"], "location_basis": result["location_basis"],
        "reasons": list(result.get("reasons") or []),
        "lane": result.get("lane"), "pursuit": result.get("pursuit"),
        "flags": list(result.get("flags") or []),
        "location_confidence": result.get("location_confidence"),
        "location_note": (note[:128] or None),
        "rejected_by": result.get("rejected_by"), "notice_version": opp.get("version") or 1,
        "profile_hash": profile_hash(profile), "scored_at": now,
    }
    conn.execute(insert(scores).values(**row))
    if row["bucket"] != "not_useful":
        conn.execute(insert(score_history).values(
            notice_id=row["notice_id"], profile_id=pid, notice_version=row["notice_version"],
            score=row["score"], bucket=row["bucket"], prev_score=None, prev_bucket=None,
            rejected_by=row["rejected_by"], scored_at=now))
    return {"score": row["score"], "bucket": row["bucket"], "track": row["track"],
            "lane": row["lane"], "pursuit": row["pursuit"], "flags": row["flags"],
            "rejected_by": row["rejected_by"]}


def with_distributor_brands(profiles: dict[str, dict]) -> dict[str, dict]:
    """The profiles with the active distributors' brand lists filled into
    discovery.linecard_sourcing.distributor_brands. It is part of the profile
    hash, so a changed brand list rescores what it touches."""
    try:
        from .distributors import active_brands
        carried = active_brands()
    except Exception:            # no table yet, DB hiccup: score without it
        carried = {}
    out = {}
    for pid, p in profiles.items():
        d = p.get("discovery")
        lc = d.get("linecard_sourcing") if isinstance(d, dict) else None
        if isinstance(lc, dict):
            p = {**p, "discovery": {**d, "linecard_sourcing": {**lc, "distributor_brands": carried}}}
        out[pid] = p
    return out


def _wrongly_expired(opp: dict, rejected_by: str | None) -> bool:
    """Rejected as past its deadline, but with SAM's year typo corrected it is still
    open: score it again. Stops matching once the new score is stored."""
    if rejected_by != "deadline_passed":
        return False
    due, corrected = effective_deadline.effective(opp.get("response_deadline"), opp.get("posted_at"))
    return corrected and due >= utcnow()


def score_all(profiles: dict[str, dict], rescore: bool = False) -> dict:
    """Score every stored notice for every profile; skip ones already current."""
    profiles = with_distributor_brands(profiles)
    from .documents import document_text  # local: documents imports db only
    from .gate import _latest_labels
    stats = {}
    with engine.begin() as conn:
        opps = [dict(r._mapping) for r in conn.execute(select(opportunities))]
        estimates = {r.notice_id: dict(r._mapping) for r in conn.execute(select(
            value_estimates.c.notice_id, value_estimates.c.rung,
            value_estimates.c.est_value_low, value_estimates.c.est_value_high))}
        for opp in opps:
            opp["est"] = estimates.get(opp["notice_id"])
        with_docs = {r.notice_id for r in conn.execute(
            select(document_checks.c.notice_id).where(document_checks.c.chars > 0))}
        jev_by_id = {r.notice_id: {"fit": r.fit, "it_remote": r.it_remote, "line": r.line, "cots_it": r.cots_it}
                     for r in conn.execute(
                         select(jev_assessments.c.notice_id, jev_assessments.c.fit,
                                jev_assessments.c.it_remote, jev_assessments.c.line, jev_assessments.c.cots_it)
                         .where(jev_assessments.c.error.is_(None)))}

        from .db import lead_attachments, notice_summaries
        # a failed rewrite keeps the last good summary on the row (with an error):
        # its blockers still count, as they do for sourcing and the line card
        finalists = {r.notice_id: (r.notice_version, r.summary.get("blockers"))
                     for r in conn.execute(select(notice_summaries.c.notice_id, notice_summaries.c.notice_version,
                                                  notice_summaries.c.summary))
                     if isinstance(r.summary, dict)}

        def finalist_for(opp: dict) -> dict | None:
            got = finalists.get(opp["notice_id"])
            # only the summary of this version of the notice counts
            return got[1] if got and got[0] == opp.get("version") and isinstance(got[1], dict) else None

        lead_docs = {r.notice_id for r in conn.execute(
            select(lead_attachments.c.notice_id).where(lead_attachments.c.status == "parsed",
                                                       lead_attachments.c.extracted_chars > 0).distinct())}

        def docs_for(notice_id: str) -> str:
            # read per notice (not cached): full rescores would otherwise hold
            # every notice's attachment text in memory at once
            if notice_id in with_docs:
                return document_text(conn, notice_id)
            if notice_id in lead_docs:
                # GPR / hand-added leads: the files scanner.attachments downloaded
                parts, total = [], 0
                for r in conn.execute(select(lead_attachments.c.extracted_text)
                                      .where(lead_attachments.c.notice_id == notice_id,
                                             lead_attachments.c.status == "parsed")
                                      .order_by(lead_attachments.c.id)):
                    t = (r.extracted_text or "")[:400_000 - total]
                    parts.append(t)
                    total += len(t)
                    if total >= 400_000:
                        break
                return "\n\n".join(parts)
            return ""

        # Hand-added and GPR leads are not SAM notices. Their solicitation number
        # must not win a SAM duplicate. Since Dec 22 a rescore refreshes their
        # score too (never dropping one already shown); see the loop below.
        from .leads import LEAD_SOURCES
        sam_opps = [o for o in opps if (o.get("source") or "") not in LEAD_SOURCES]
        # Agencies often post one solicitation as several notices (pre-sol,
        # solicitation, re-posts). Keep the newest per solicitation number.
        newest: dict[str, dict] = {}
        for o in sam_opps:
            sol = (o.get("solicitation_number") or "").strip().upper()
            if not sol:
                continue
            cur = newest.get(sol)
            key = (o.get("posted_at") or datetime.min.replace(tzinfo=timezone.utc), o["notice_id"])
            if cur is None or key > (cur.get("posted_at") or datetime.min.replace(tzinfo=timezone.utc), cur["notice_id"]):
                newest[sol] = o
        superseded = {o["notice_id"]: newest[s]["notice_id"] for o in sam_opps
                      if (s := (o.get("solicitation_number") or "").strip().upper()) and newest[s]["notice_id"] != o["notice_id"]}
        for pid, profile in profiles.items():
            phash = profile_hash(profile)
            labels = _latest_labels(conn, pid)
            current = {
                r.notice_id: (r.id, r.notice_version, r.profile_hash, r.bucket, r.score, r.rejected_by)
                for r in conn.execute(select(scores.c.id, scores.c.notice_id, scores.c.notice_version,
                                             scores.c.profile_hash, scores.c.bucket, scores.c.score,
                                             scores.c.rejected_by)
                                      .where(scores.c.profile_id == pid))
            }
            counts = {"interested": 0, "maybe": 0, "not_useful": 0, "skipped": 0}
            inserts, history = [], []
            for opp in opps:
                lead = (opp.get("source") or "") in LEAD_SOURCES
                prev = current.get(opp["notice_id"])
                if lead and prev is None:
                    # GPR / hand-added leads get their score row when they come
                    # in; a rescore only refreshes it, never creates one
                    counts["skipped"] += 1
                    continue
                # Live matches are always re-checked (deadlines move); rejected,
                # unchanged notices under an unchanged profile are skipped, unless
                # you labelled one since: the label can bring it back.
                label = labels.get(opp["notice_id"])
                if (not rescore and prev and prev[1] == opp["version"] and prev[2] == phash
                        and prev[3] == "not_useful" and label not in KEEP_LABELS
                        and not _wrongly_expired(opp, prev[5])):
                    counts["skipped"] += 1
                    continue
                s = score_notice(opp, profile, doc_text=docs_for(opp["notice_id"])
                                 if _doc_settings(profile) else "",
                                 jev=jev_by_id.get(opp["notice_id"]), label=label,
                                 finalist=finalist_for(opp),
                                 # Sprint 10: like the hardware_only gate below,
                                 # the non-fit trade screen must not take a lead
                                 # off the board Julio already sees; it is flagged.
                                 keep_visible=bool(prev and prev[3] != "not_useful"))
                # The new intake gate must not remove existing matches from the board.
                if prev and prev[3] != "not_useful" and s["rejected_by"] == "hardware_only":
                    counts["skipped"] += 1
                    continue
                # Dec 22: GPR and hand-added leads are rescored after a rule change
                # (they were scored once and never again), but a rescore never takes
                # one off the board: a lead already shown keeps its row when the
                # rules would now reject it (a state bid has no federal set-aside,
                # a bot's lead may lack SAM fields).
                if lead and prev[3] != "not_useful" and s["bucket"] == "not_useful":
                    counts["skipped"] += 1
                    continue
                if opp["notice_id"] in superseded and s["bucket"] != "not_useful":
                    s.update(bucket="not_useful", rejected_by="duplicate")
                    s["reasons"] = s["reasons"] + [f"REJECTED (duplicate): newer notice {superseded[opp['notice_id']]} for same solicitation"]
                row = {
                    "notice_id": opp["notice_id"], "profile_id": pid, "score": s["score"],
                    "bucket": s["bucket"], "track": s["track"], "resolved_state": s["resolved_state"],
                    "location_basis": s["location_basis"], "reasons": s["reasons"],
                    "lane": s.get("lane"), "pursuit": s.get("pursuit"), "flags": s.get("flags") or [],
                    "location_confidence": s.get("location_confidence"),
                    "location_note": (s.get("location_note") or "")[:128] or None,
                    "rejected_by": s["rejected_by"], "notice_version": opp["version"],
                    "profile_hash": phash, "scored_at": utcnow(),
                }
                counts[s["bucket"]] += 1
                # Score history: every change of score or bucket (and every new
                # match), so the dashboard can show trends and drop-outs.
                prev_bucket, prev_score = (prev[3], prev[4]) if prev else (None, None)
                if (prev_bucket != row["bucket"] or prev_score is None
                        or round(prev_score, 1) != round(row["score"], 1)):
                    if prev or row["bucket"] != "not_useful":
                        history.append({
                            "notice_id": row["notice_id"], "profile_id": pid,
                            "notice_version": row["notice_version"], "score": row["score"],
                            "bucket": row["bucket"], "prev_score": prev_score,
                            "prev_bucket": prev_bucket, "rejected_by": row["rejected_by"],
                            "scored_at": row["scored_at"]})
                if prev:
                    conn.execute(update(scores).where(scores.c.id == prev[0]).values(**row))
                else:
                    inserts.append(row)
            if inserts:
                conn.execute(insert(scores), inserts)
            if history:
                conn.execute(insert(score_history), history)
            stats[pid] = counts
    return stats
