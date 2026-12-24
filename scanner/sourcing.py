"""Sourcing verdict and staged distributor quote requests (Dec 22).

For a lead that names products, one answer to "can Pardo buy all of it?":

* ``all_sourceable``           every named brand is on the TD SYNNEX line card
                               or carried by another ACTIVE distributor account;
* ``needs_second_distributor`` a named brand is on neither (Zebra, Bogen ...);
* ``locked_channel``           the summary says only the maker's authorized
                               partners may sell it, and not every named brand
                               is a partner on file (HP, Synology);
* ``unknown``                  no brand named anywhere we read.

Brands come from the line-card tags (title, description, attachment text,
summary line items), the attachment pre-parser's brand matches
(``opportunities.pdf_brands_json``) and the distributors' brand lists
(``distributor_lines.brands``, active accounts only). Read only: nothing here
changes a lead, a score or a label.

``stage_quote_requests`` puts a supplier quote request draft in Approvals for
each current hardware match whose summary lists line items, one per
distributor that carries its brands. Approving sends nothing: BidSculper sends
it and marks it completed. The request asks for government bid pricing or deal
registration, since that price, not list cost, is what usually wins.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import select

from .db import as_utc, distributor_lines, engine, notice_summaries, opportunities, scores

STATUSES = ("all_sourceable", "needs_second_distributor", "locked_channel", "unknown")
LABELS = {"all_sourceable": "All sourceable", "needs_second_distributor": "Needs second distributor",
          "locked_channel": "Locked channel", "unknown": "Sourcing unknown"}
TD_SYNNEX = "TD SYNNEX"
QUOTE_OWNER = "bidsculper"
QUOTE_TRACKS = ("resell_supply",)
MAX_ITEMS_IN_REQUEST = 60


def _word(name: str) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])" + re.escape(name.lower()) + r"(?![a-z0-9])")


def covered_by(brand: str, carried: dict[str, str]) -> Optional[str]:
    """The active distributor that carries this brand ("Bogen" covers
    "Bogen Communications"), or None."""
    b = (brand or "").strip().lower()
    if not b:
        return None
    for name, dist in carried.items():
        n = name.strip().lower()
        if n and (_word(n).search(b) or _word(b).search(n)):
            return dist
    return None


def _is_partner(brand: str, partners: Iterable[str]) -> bool:
    return any(p and (_word(str(p)).search(brand.lower()) or _word(brand).search(str(p).lower()))
               for p in partners)


def verdict(linecard: Optional[dict], pdf_brands: Optional[dict] = None, blockers: Optional[dict] = None,
            carried: Optional[dict[str, str]] = None, partners: Iterable[str] = ()) -> dict:
    """The sourcing verdict from what was read. Pure."""
    carried = carried or {}
    partners = [str(p) for p in partners if str(p).strip()]
    lc = linecard or {}
    on: list[str] = []
    for v in lc.get("vendors") or []:
        if v.get("tier") in ("direct", "shared"):
            on.append(v.get("display") or v.get("name"))
    pb = pdf_brands or {}
    on += [b for b in (pb.get("direct_brands") or []) + (pb.get("shared_brands") or [])]
    gaps = [g.get("name") or g.get("key") for g in lc.get("gaps") or [] if isinstance(g, dict)]
    gaps += [b for b in pb.get("non_linecard_brands") or []]
    on = list(dict.fromkeys(b for b in on if b))
    gaps = [g for g in dict.fromkeys(g for g in gaps if g) if g not in on]
    covered = {g: d for g in gaps if (d := covered_by(g, carried))}
    missing = [g for g in gaps if g not in covered]
    named = on + gaps
    b = blockers or {}
    if b.get("locked_channel") and not (named and all(_is_partner(n, partners) for n in named)):
        status = "locked_channel"
        note = "The notice says only the maker's authorized partners may sell it."
        quote = str(b.get("locked_channel_quote") or "")[:300]
        if quote:
            note += f' ("{quote}")'
    elif missing:
        status = "needs_second_distributor"
        note = f"{', '.join(missing[:4])} {'is' if len(missing) == 1 else 'are'} not on the TD SYNNEX line card " \
               "or any active distributor's brand list."
    elif named:
        status = "all_sourceable"
        parts = [f"{', '.join(on[:4])} via TD SYNNEX"] if on else []
        parts += [f"{g} via {d}" for g, d in list(covered.items())[:4]]
        note = "Every named brand can be bought: " + "; ".join(parts) + "."
    else:
        status, note = "unknown", "No brand named in the notice, its files or its summary."
    return {"status": status, "label": LABELS[status], "note": note, "on_card": on, "covered": covered,
            "missing": missing}


# ------------------------------------------------------------------ reading

def _loads(v: Any) -> Optional[dict]:
    if isinstance(v, dict):
        return v
    if not v:
        return None
    try:
        out = json.loads(v)
        return out if isinstance(out, dict) else None
    except (TypeError, ValueError):
        return None


def partners_on_file(profile: Optional[dict] = None) -> list[str]:
    if profile is None:
        from .config import load_profiles
        profiles = load_profiles()
        profile = profiles.get("pardo-digital") or next(iter(profiles.values()), {})
    d = (profile or {}).get("discovery") or {}
    return [str(p) for p in ((d.get("oem_resale") or {}).get("partners_on_file") or [])]


def carried_brands() -> dict[str, str]:
    """{brand: distributor} for active accounts; never raises (no table, no brands)."""
    try:
        from .distributors import active_brands
        return active_brands()
    except Exception:
        return {}


def for_notices(ids: list[str], linecards: Optional[dict[str, dict]] = None) -> dict[str, dict]:
    """{notice_id: verdict} for these notices (line card blocks reused when given)."""
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    if linecards is None:
        from . import linecard
        linecards = linecard.for_notices(ids)
    with engine.connect() as conn:
        opps = {r.notice_id: r for r in conn.execute(
            select(opportunities.c.notice_id, opportunities.c.version, opportunities.c.pdf_brands_json)
            .where(opportunities.c.notice_id.in_(ids)))}
        sums = {r.notice_id: r for r in conn.execute(
            select(notice_summaries.c.notice_id, notice_summaries.c.notice_version, notice_summaries.c.summary)
            .where(notice_summaries.c.notice_id.in_(ids)))}
    carried, partners = carried_brands(), partners_on_file()
    out = {}
    for nid in ids:
        o = opps.get(nid)
        s = sums.get(nid)
        blockers = None
        if s is not None and o is not None and s.notice_version == o.version and isinstance(s.summary, dict):
            blockers = s.summary.get("blockers")
        out[nid] = verdict(linecards.get(nid), _loads(o.pdf_brands_json) if o is not None else None,
                           blockers if isinstance(blockers, dict) else None, carried, partners)
    return out


def attach(items: list[dict]) -> None:
    """Add `sourcing` to opportunity list items (after their `linecard` block)."""
    lcs = {it["notice_id"]: it.get("linecard") for it in items if it.get("notice_id")}
    found = for_notices(list(lcs), {k: v for k, v in lcs.items() if v is not None} or None)
    for it in items:
        it["sourcing"] = found.get(it.get("notice_id"))


def for_notice(notice_id: str) -> Optional[dict]:
    return for_notices([notice_id]).get(notice_id)


# --------------------------------------------------- staged quote requests

def request_text(opp: dict, summary: dict, brands: list[str], distributor: str, verdict_: dict) -> str:
    """The quote request BidSculper would send, in plain words. Only facts from
    the summary; nothing invented."""
    items = [i for i in (summary.get("line_items") or []) if isinstance(i, dict) and i.get("item")]
    due = as_utc(opp.get("response_deadline"))
    lines = [f"Quote request for {distributor}: {opp.get('title') or opp['notice_id']}",
             f"Solicitation: {opp.get('solicitation_number') or opp['notice_id']}"
             + (f", quotes due {due.strftime('%b %d, %Y %H:%M UTC')}" if due else ""), "",
             "Line items (as written in the notice):"]
    for i in items[:MAX_ITEMS_IN_REQUEST]:
        lines.append(f"- {str(i['item'])[:200]}: qty {str(i.get('quantity') or 'not stated')[:40]}")
    if len(items) > MAX_ITEMS_IN_REQUEST:
        lines.append(f"- ...and {len(items) - MAX_ITEMS_IN_REQUEST} more in the notice")
    lines += ["", f"Brand name or equal: {summary.get('brand_or_equal') or 'not stated'}",
              f"Delivery: {summary.get('delivery') or 'not stated'}",
              f"Warranty: {summary.get('warranty') or 'not stated'}"]
    clauses = [str(c) for c in summary.get("sourcing_clauses") or []]
    if clauses:
        lines.append("Sourcing rules: " + "; ".join(clauses[:6]))
    if brands:
        lines.append("Brands: " + ", ".join(brands[:8]))
    lines += ["", "Please ask: government bid pricing from the manufacturer (or deal registration) for "
                  "this solicitation, lead time, TAA compliance and country of origin for each item.",
              "", f"Sourcing check: {verdict_['label']}. {verdict_['note']}"]
    return "\n".join(lines)[:3900]


def stage_quote_requests(profiles: Optional[dict] = None, now: Optional[datetime] = None,
                         limit: int = 20) -> dict:
    """Stage a supplier quote request draft in Approvals for each current
    hardware match (Interested, supply track) whose summary of the current
    version lists line items, one per distributor that carries its brands.
    Idempotent per notice version and distributor; never sends anything."""
    from . import actions
    from .config import load_profiles
    profiles = profiles or load_profiles()
    now = now or datetime.now(timezone.utc)
    stats = {"candidates": 0, "staged": 0, "unchanged": 0, "skipped": 0, "dead_lead": 0, "decided_kept": 0,
             "already_asked": 0, "no_rep_email": 0}
    no_email: set[str] = set()
    with engine.connect() as conn:
        rows = conn.execute(
            select(opportunities, notice_summaries.c.summary, notice_summaries.c.notice_version.label("sv"))
            .join(scores, scores.c.notice_id == opportunities.c.notice_id)
            .join(notice_summaries, notice_summaries.c.notice_id == opportunities.c.notice_id)
            .where(scores.c.profile_id.in_(list(profiles)), scores.c.bucket == "interested",
                   scores.c.track.in_(QUOTE_TRACKS),
                   opportunities.c.response_deadline.is_not(None), opportunities.c.response_deadline >= now)
            .order_by(opportunities.c.response_deadline)).all()
        reps = {r.name: r.rep_email for r in conn.execute(
            select(distributor_lines.c.name, distributor_lines.c.rep_email)
            .where(distributor_lines.c.status == "active"))}
        from .approvals_bulk import dead_leads
        dead = dead_leads(conn, [r.notice_id for r in rows], now, profiles)
        asked = _already_asked(conn, [r.notice_id for r in rows])
    seen: set[str] = set()
    todo = []
    for r in rows:
        o = dict(r._mapping)
        if o["notice_id"] in seen or o["sv"] != o["version"] or not isinstance(o["summary"], dict):
            continue
        seen.add(o["notice_id"])
        if o["notice_id"] in dead:          # Dec 23: no-bid, rejected or past due: no outside request
            stats["dead_lead"] += 1
            continue
        if not [i for i in o["summary"].get("line_items") or [] if isinstance(i, dict) and i.get("item")]:
            continue
        todo.append(o)
    verdicts = for_notices([o["notice_id"] for o in todo])
    for o in todo:
        if stats["staged"] >= limit:        # only new drafts count against the limit, so the
            stats["deferred"] = True        # soonest items already staged never block later ones
            break
        stats["candidates"] += 1
        v = verdicts.get(o["notice_id"]) or {}
        if v.get("status") in ("locked_channel", None):
            stats["skipped"] += 1        # only the maker's partners can sell it: no distributor quote
            continue
        by_dist: dict[str, list[str]] = {}
        if v.get("on_card") or v.get("status") == "unknown":
            by_dist[TD_SYNNEX] = list(v.get("on_card") or [])
        for brand, dist in (v.get("covered") or {}).items():
            by_dist.setdefault(dist, []).append(brand)
        for dist, brands in by_dist.items():
            slug = re.sub(r"[^a-z0-9]+", "-", dist.lower()).strip("-")
            rep = reps.get(dist)
            if not rep or "@" not in rep:   # Dec 23: nobody to send it to, so nothing for Julio to approve
                stats["no_rep_email"] += 1
                no_email.add(dist)
                continue
            key = f"scanner:quote:{o['notice_id']}:v{o['version']}:{slug}"
            if any(k != key and (dist.lower() in (t or "").lower() or rep.lower() in rc)
                   for k, t, rc in asked.get(o["notice_id"], [])):
                stats["already_asked"] += 1   # a quote request to this distributor was approved or sent already
                continue
            data = {"external_key": key,
                    "notice_id": o["notice_id"], "action_type": "supplier_rfq", "owner_bot": QUOTE_OWNER,
                    "title": f"Quote request to {dist}: {o.get('title') or o['notice_id']}"[:300],
                    "summary": request_text(o, o["summary"], brands, dist, v),
                    "recipients": [rep],
                    "qa_status": "unverified",
                    "qa_note": "Drafted by the scanner from the AI summary; check the items against the notice.",
                    "deadline_at": as_utc(o["response_deadline"]).isoformat()}
            try:
                code, item = actions.stage(data, "scanner", "scanner", resolve=lambda n: n, keep_decided=True)
            except actions.ActionError:
                stats["skipped"] += 1
                continue
            if item.get("kept"):
                stats["decided_kept"] += 1    # Julio already decided it: left as he left it
                continue
            stats["staged" if code == 201 or item.get("changed") else "unchanged"] += 1
    if no_email:
        stats["add_rep_email_for"] = sorted(no_email)   # shown in the scan log: fill these on Distributors
    return stats


def _already_asked(conn, notice_ids: list[str]) -> dict[str, list[tuple]]:
    """{notice_id: [(external_key, title, recipients lowercased)]} for supplier quote
    requests Julio approved or a bot already sent, from anyone, any version."""
    from .db import action_items
    ids = sorted(set(notice_ids))
    if not ids:
        return {}
    out: dict[str, list[tuple]] = {}
    for r in conn.execute(select(action_items.c.notice_id, action_items.c.external_key, action_items.c.title,
                                 action_items.c.recipients)
                          .where(action_items.c.notice_id.in_(ids), action_items.c.action_type == "supplier_rfq",
                                 action_items.c.status.in_(("approved", "completed")))).all():
        rc = " ".join(str(x) for x in (r.recipients or [])).lower()
        out.setdefault(r.notice_id, []).append((r.external_key, r.title, rc))
    return out


# ------------------------------------------------ sources sought reminders

RESEARCH_OWNER = "bid-writer"
RESEARCH_TRACKS = ("resell_supply", "cloud_it")


def stage_sources_sought(profiles: Optional[dict] = None, now: Optional[datetime] = None,
                         limit: int = 20) -> dict:
    """Stage a reply reminder in Approvals for each open sources sought, RFI or
    presolicitation in Pardo's IT lanes (scores.pursuit capture, Interested or
    Maybe) that nobody has passed on. At VA, enough SDVOSB replies are what turn
    a buy into an SDVOSB set-aside, so a short capability reply shapes the bid
    that follows. The reminder carries no drafted claims: Bid Writer drafts the
    reply from Pardo's own capability statement and stages it for approval.
    Idempotent per notice version; never sends anything."""
    from . import actions
    from .config import load_profiles
    from .gate import _latest_labels
    profiles = profiles or load_profiles()
    now = now or datetime.now(timezone.utc)
    stats = {"candidates": 0, "staged": 0, "unchanged": 0, "skipped": 0}
    passed = {"no_bid", "not_interested", "not_useful", "cancelled", "lost"}
    with engine.connect() as conn:
        rows = conn.execute(
            select(opportunities.c.notice_id, opportunities.c.title, opportunities.c.version,
                   opportunities.c.response_deadline, opportunities.c.solicitation_number,
                   opportunities.c.type, scores.c.profile_id)
            .join(scores, scores.c.notice_id == opportunities.c.notice_id)
            .where(scores.c.profile_id.in_(list(profiles)), scores.c.pursuit == "capture",
                   scores.c.bucket.in_(["interested", "maybe"]), scores.c.track.in_(RESEARCH_TRACKS),
                   opportunities.c.response_deadline.is_not(None), opportunities.c.response_deadline >= now)
            .order_by(opportunities.c.response_deadline)).all()
        labels = {pid: _latest_labels(conn, pid) for pid in profiles}
    seen: set[str] = set()
    for r in rows:
        if r.notice_id in seen:
            continue
        seen.add(r.notice_id)
        if (labels.get(r.profile_id) or {}).get(r.notice_id) in passed:
            continue
        if stats["staged"] >= limit:        # only new reminders count against the limit
            stats["deferred"] = True
            break
        stats["candidates"] += 1
        due = as_utc(r.response_deadline)
        data = {"external_key": f"scanner:sources-sought:{r.notice_id}:v{r.version}",
                "notice_id": r.notice_id, "action_type": "rfi_response", "owner_bot": RESEARCH_OWNER,
                "title": f"Reply to {r.type or 'sources sought'}: {r.title or r.notice_id}"[:300],
                "summary": (f"{r.type or 'Market research notice'} in Pardo's IT lane, responses due "
                            f"{due.strftime('%b %d, %Y %H:%M UTC')}. A short capability reply helps the agency "
                            "see enough SDVOSBs to set the buy aside. Bid Writer: draft the reply from Pardo's "
                            "capability statement and the notice's questions, then stage it here for approval. "
                            "Approving this reminder sends nothing.")[:3900],
                "qa_status": "unverified", "deadline_at": due.isoformat()}
        try:
            code, item = actions.stage(data, "scanner", "scanner", resolve=lambda n: n, keep_decided=True)
        except actions.ActionError:
            stats["skipped"] += 1
            continue
        if item.get("kept"):
            stats["decided_kept"] = stats.get("decided_kept", 0) + 1
            continue
        stats["staged" if code == 201 or item.get("changed") else "unchanged"] += 1
    return stats
