"""Merge another bot store, pardo.db (SQLite; schema copy in tests/fixtures/pardo_schema.sql),
into the shared bid record. Dry run by default; `--apply` writes.

- opportunities: matched to ours on solicitation number (case, spaces and
  dashes ignored); one we do not have becomes a lead (source "pardo"). Its
  fields become short attributed facts (scope, price, risk, requirement,
  status_note). A changed field on a later run adds a new fact that
  supersedes the old one.
- opportunity_history and rejections: one fact per row (kind history /
  status_note), attributed to whoever made the change.
- awards: copied into market_awards; each bid with linked awards gets an
  award_history fact (this is what lets a no-bid on resell/IT through).
- pardo.db's own status is never written as Julio's status. Where Julio has
  not decided, it becomes a status proposal he accepts or rejects.

Idempotent (import_log remembers every row) and never deletes anything.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import insert, select, update

from . import bidrecord as rec
from .db import engine, import_log, market_awards, opportunities, scores
from .leads import upsert_lead

SOURCE = "pardo.db"
# pardo.db status → a proposal for Julio (None = only a status_note fact).
STATUS_MAP = {
    "BID_APPROVED": "bid", "PREPARING": "bid", "READY_TO_SUBMIT": "bid", "SUBMITTED": "bid",
    "NO_BID": "no_bid", "GATED_OUT": "no_bid",
    "QUALIFIED": "research", "ANALYZING": "research", "REVIEW_WITH_JULIO": "research", "VERIFYING": "research",
}
NOT_IMPORTED = ("documents", "suppliers", "subcontractors", "contacts", "bids_outcomes", "deadlines", "competitors")


def norm(s: Optional[str]) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def parse_ts(v) -> Optional[datetime]:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def money(v) -> Optional[str]:
    if v is None or v == "":
        return None
    try:
        return f"${float(v):,.0f}"
    except (TypeError, ValueError):
        return str(v)


def _h(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def _join(*parts) -> str:
    return "; ".join(p for p in parts if p)


def opp_facts(o: dict) -> list[tuple[str, str, str]]:
    """(field_key, kind, summary) for one pardo.db opportunity row."""
    out = []
    scope = _join(o.get("contract_structure") and f"structure {o['contract_structure']}",
                  money(o.get("est_value")) and f"est. value {money(o.get('est_value'))}",
                  o.get("place_of_performance") and f"place {o['place_of_performance']}")
    if scope:
        out.append(("scope", "scope", scope))
    margin = o.get("est_margin")
    price = _join(money(o.get("est_revenue")) and f"revenue {money(o.get('est_revenue'))}",
                  money(o.get("est_cost")) and f"cost {money(o.get('est_cost'))}",
                  money(o.get("est_gross_profit")) and f"gross profit {money(o.get('est_gross_profit'))}",
                  margin not in (None, "") and f"margin {float(margin) * 100:.0f}%",
                  money(o.get("max_cash_exposure")) and f"max cash exposure {money(o.get('max_cash_exposure'))}")
    if price:
        out.append(("price", "price", price))
    if o.get("major_risks"):
        out.append(("risk", "risk", o["major_risks"]))
    req = _join(o.get("required_docs") and f"documents: {o['required_docs']}",
                o.get("site_visit_date") and ("MANDATORY site visit " if o.get("site_visit_mandatory") else "site visit ")
                + str(o["site_visit_date"]),
                o.get("questions_deadline") and f"questions due {o['questions_deadline']}")
    if req:
        out.append(("requirement", "requirement", req))
    status = _join(o.get("status") and f"pardo.db status {o['status']}",
                   o.get("gate_result") and f"gate {o['gate_result']}" + (f": {o['gate_notes']}" if o.get("gate_notes") else ""),
                   o.get("missing_info") and f"missing: {o['missing_info']}",
                   o.get("next_action") and f"next: {o['next_action']}" + (f" by {o['next_deadline']}" if o.get("next_deadline") else ""),
                   o.get("confidence") and f"confidence {o['confidence']}")
    if status:
        out.append(("status", "status_note", status))
    return out


class Importer:
    def __init__(self, conn, src: sqlite3.Connection, apply: bool):
        self.conn, self.src, self.apply = conn, src, apply
        self.r = {"mode": "apply" if apply else "dry-run", "opportunities": 0, "matched": 0, "new_leads": 0,
                  "facts_added": 0, "facts_superseded": 0, "unchanged": 0, "history_facts": 0,
                  "rejection_facts": 0, "awards_added": 0, "awards_already": 0, "award_history_facts": 0,
                  "proposals_added": 0, "proposals_refused": [], "skipped": [], "not_imported": {}}
        self.opp_map: dict[int, str] = {}
        self.index: dict[str, str] = {}

    # ---------------------------------------------------------- helpers ---
    def logged(self, table: str, key: str) -> bool:
        return self.conn.execute(select(import_log.c.id).where(
            import_log.c.source == SOURCE, import_log.c.source_table == table,
            import_log.c.source_key == key)).first() is not None

    def log(self, table: str, key: str, target: str) -> None:
        self.conn.execute(insert(import_log).values(source=SOURCE, source_table=table, source_key=key,
                                                    target=str(target)))

    def latest_logged(self, table: str, prefix: str):
        return self.conn.execute(select(import_log.c.source_key, import_log.c.target).where(
            import_log.c.source == SOURCE, import_log.c.source_table == table,
            import_log.c.source_key.like(prefix + "%")).order_by(import_log.c.id.desc()).limit(1)).first()

    def versioned_fact(self, table: str, prefix: str, notice_id: str, author: str, kind: str, summary: str,
                       source_url: Optional[str], at: Optional[datetime]) -> None:
        """Add a fact unless the same text is already in; a changed text supersedes."""
        key = f"{prefix}{_h(summary)}"
        if self.logged(table, key):
            self.r["unchanged"] += 1
            return
        prev = self.latest_logged(table, prefix)
        supersedes = None
        if prev:
            from .db import bid_facts
            live = self.conn.execute(select(bid_facts.c.superseded_by_id).where(
                bid_facts.c.id == int(prev.target))).first()
            if live is not None and live.superseded_by_id is None:
                supersedes = int(prev.target)
        f = rec.add_fact(notice_id, author, kind, summary, source_url=source_url, supersedes=supersedes,
                         created_at=at, conn=self.conn, emit_events=False, clip=True)
        self.log(table, key, f["id"])
        self.r["facts_added"] += 1
        self.r["facts_superseded"] += int(supersedes is not None)

    def rows(self, table: str) -> list[dict]:
        cur = self.src.execute(f'SELECT * FROM "{table}" ORDER BY id')
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]

    def tables(self) -> set[str]:
        return {r[0] for r in self.src.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    # ------------------------------------------------------------- steps ---
    def build_index(self) -> None:
        for nid, sol in self.conn.execute(select(opportunities.c.notice_id, opportunities.c.solicitation_number)):
            for k in (norm(sol), norm(nid)):
                if k:
                    self.index.setdefault(k, nid)

    def import_opportunities(self) -> None:
        for o in self.rows("opportunities"):
            self.r["opportunities"] += 1
            sol = (o.get("solicitation_number") or "").strip()
            if not sol:
                self.r["skipped"].append(f"opportunity {o['id']}: no solicitation number")
                continue
            nid = self.index.get(norm(sol))
            if nid:
                self.r["matched"] += 1
            else:
                nid = f"pardo-{norm(sol)[:58].lower()}"
                try:
                    res = upsert_lead(nid, title=o.get("title") or sol, source="pardo", department=o.get("agency"),
                                      deadline=parse_ts(o.get("due_datetime")), url=o.get("official_url"),
                                      notice_type=o.get("opp_type"), solicitation_number=sol,
                                      posted_at=parse_ts(o.get("posted_date")),
                                      score_value=float(o["score"]) if o.get("score") is not None else 50.0,
                                      conn=self.conn)
                except ValueError as e:
                    self.r["skipped"].append(f"opportunity {o['id']} ({sol}): {e}")
                    continue
                if res["created"]:
                    self.r["new_leads"] += 1
                    self.conn.execute(update(opportunities).where(opportunities.c.notice_id == nid).values(
                        naics=o.get("naics"), psc=o.get("psc"), set_aside_code=o.get("set_aside"),
                        office=o.get("office"), contact_name=o.get("co_name"), contact_email=o.get("co_email")))
                    if o.get("lane"):
                        self.conn.execute(update(scores).where(scores.c.notice_id == nid).values(lane=o["lane"]))
                self.index[norm(sol)] = nid
            self.opp_map[o["id"]] = nid
            if not self.logged("opportunities", str(o["id"])):
                self.log("opportunities", str(o["id"]), nid)
            author = f"{SOURCE}/{o.get('owner') or 'unknown'}"[:64]
            src_url = o["source"] if str(o.get("source") or "").startswith("http") else o.get("official_url")
            at = parse_ts(o.get("updated_at"))
            for field, kind, summary in opp_facts(o):
                self.versioned_fact("opportunities.facts", f"{o['id']}:{field}:", nid, author, kind, summary,
                                    src_url, at)

    def import_history(self) -> None:
        for h in self.rows("opportunity_history"):
            nid = self.opp_map.get(h["opp_id"])
            if not nid or self.logged("opportunity_history", str(h["id"])):
                continue
            summary = f"{h['field']}: {h.get('old_value') if h.get('old_value') not in (None, '') else '—'} → " \
                      f"{h.get('new_value') if h.get('new_value') not in (None, '') else '—'}" \
                      + (f" ({h['reason']})" if h.get("reason") else "")
            f = rec.add_fact(nid, f"{SOURCE}/{h.get('changed_by') or 'unknown'}"[:64], "history", summary,
                             created_at=parse_ts(h.get("ts")), conn=self.conn, emit_events=False, clip=True)
            self.log("opportunity_history", str(h["id"]), f["id"])
            self.r["history_facts"] += 1

    def import_rejections(self) -> None:
        for j in self.rows("rejections"):
            nid = self.opp_map.get(j["opp_id"])
            if not nid or self.logged("rejections", str(j["id"])):
                continue
            summary = f"pardo.db rejected it: {j['reason_code']}" + (f" — {j['note']}" if j.get("note") else "")
            f = rec.add_fact(nid, f"{SOURCE}/{j.get('rejected_by') or 'unknown'}"[:64], "status_note", summary,
                             created_at=parse_ts(j.get("date")), conn=self.conn, emit_events=False, clip=True)
            self.log("rejections", str(j["id"]), f["id"])
            self.r["rejection_facts"] += 1

    def import_awards(self) -> None:
        touched: set[str] = set()
        cols = {c.name for c in market_awards.columns}
        for a in self.rows("awards"):
            key = (a.get("award_key") or "").strip()
            if not key:
                self.r["skipped"].append(f"award {a['id']}: no award_key")
                continue
            nid = self.opp_map.get(a.get("opp_id")) or self.index.get(norm(a.get("notice_id")))
            have = self.conn.execute(select(market_awards.c.award_key, market_awards.c.notice_id)
                                     .where(market_awards.c.award_key == key)).first()
            if have:
                self.r["awards_already"] += 1
                if nid and not have.notice_id:     # a link we did not know before; nothing else changes
                    self.conn.execute(update(market_awards).where(market_awards.c.award_key == key)
                                      .values(notice_id=nid))
                    touched.add(nid)
            else:
                row = {k: a.get(k) for k in cols if k in a and k not in ("notice_id",)}
                row.update(award_key=key, notice_id=nid, imported_from=SOURCE)
                self.conn.execute(insert(market_awards).values(**row))
                self.r["awards_added"] += 1
                if nid:
                    touched.add(nid)
            if not self.logged("awards", key):
                self.log("awards", key, nid or "")
        for nid in sorted(touched):
            rows = self.conn.execute(select(market_awards).where(market_awards.c.notice_id == nid)
                                     .order_by(market_awards.c.award_date.desc())).all()
            parts = [_join(r.winner_name or "unknown winner", money(r.amount), (r.award_date or "")[:10] or None,
                           r.set_aside and f"set-aside {r.set_aside}",
                           r.number_of_offers and f"{r.number_of_offers} offers") for r in rows[:4]]
            summary = f"{len(rows)} past award(s) on record: " + " | ".join(parts)
            before = self.r["facts_added"]
            self.versioned_fact("awards.summary", f"{nid}:", nid, f"{SOURCE}/capture", "award_history", summary,
                                rows[0].source_url, None)
            self.r["award_history_facts"] += self.r["facts_added"] - before

    def import_status(self) -> None:
        for o in self.rows("opportunities"):
            nid = self.opp_map.get(o["id"])
            status = STATUS_MAP.get(o.get("status") or "")
            if not nid or not status:
                continue
            key = f"{o['id']}:{o['status']}"
            if self.logged("opportunities.status", key) or rec.julio_status(self.conn, nid):
                continue
            reason = _join(f"pardo.db says {o['status']}",
                           o.get("gate_result") and f"gate {o['gate_result']}" + (f": {o['gate_notes']}" if o.get("gate_notes") else ""),
                           o.get("next_action") and f"next: {o['next_action']}")
            try:
                p = rec.propose_status(nid, f"{SOURCE}/{o.get('owner') or 'unknown'}"[:64], status, reason,
                                       conn=self.conn, emit_events=False)
            except rec.RecordError as e:
                self.r["proposals_refused"].append({"opportunity": o["solicitation_number"], "notice_id": nid,
                                                    "status": status, "why": e.message[:300]})
                continue
            self.log("opportunities.status", key, p["id"])
            self.r["proposals_added"] += 1

    def run(self) -> dict:
        have = self.tables()
        missing = [t for t in ("opportunities", "opportunity_history", "awards") if t not in have]
        if missing:
            raise SystemExit(f"not a pardo.db: missing table(s) {', '.join(missing)}")
        self.build_index()
        self.import_opportunities()
        self.import_history()
        if "rejections" in have:
            self.import_rejections()
        self.import_awards()          # before proposals: award history unlocks a no-bid
        self.import_status()
        for t in NOT_IMPORTED:
            if t in have:
                n = self.src.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                if n:
                    self.r["not_imported"][t] = n
        return self.r


def run(path: Path, apply: bool = False) -> dict:
    path = Path(path)
    if not path.is_file():
        raise SystemExit(f"no such file: {path}")
    src = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)   # read-only: never touch pardo.db
    try:
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                report = Importer(conn, src, apply).run()
            except BaseException:
                trans.rollback()
                raise
            if apply:
                trans.commit()
            else:
                trans.rollback()       # dry run: same work, nothing kept
                report["note"] = "dry run: nothing was written. Run again with --apply to import."
    finally:
        src.close()
    return report
