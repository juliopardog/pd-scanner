"""Stray-rows report (Dec 26): rows that point at a lead that no longer exists.

Read-only. Julio sees this list before any cleanup or new foreign key is added,
so nothing is deleted on a guess. Run: python -m scanner orphans
"""
from __future__ import annotations

from sqlalchemy import func, select

from .db import action_items, engine, metadata, opportunities


def report(sample: int = 5) -> dict:
    """{table: {"rows": n, "stray": n, "sample": [ids]}} for every table with a
    notice_id column, plus Approvals items that name no lead. Writes nothing."""
    out: dict = {}
    lead_ids = select(opportunities.c.notice_id)
    with engine.connect() as conn:
        for name in sorted(metadata.tables):
            t = metadata.tables[name]
            if name == "opportunities" or "notice_id" not in t.c:
                continue
            col = t.c.notice_id
            has_fk = bool(col.foreign_keys)
            total = conn.execute(select(func.count()).select_from(t)).scalar() or 0
            stray_q = select(col).where(col.is_not(None), col.not_in(lead_ids))
            stray = conn.execute(select(func.count()).select_from(stray_q.subquery())).scalar() or 0
            ids = sorted({r[0] for r in conn.execute(stray_q.distinct().limit(sample))}) if stray else []
            out[name] = {"rows": total, "stray": stray, "checked_by_database": has_fk, "sample": ids}
        out["action_items"]["no_lead"] = conn.execute(
            select(func.count()).select_from(action_items).where(action_items.c.notice_id.is_(None))).scalar() or 0
    return out


def print_report() -> int:
    rep = report()
    stray_tables = {k: v for k, v in rep.items() if v["stray"]}
    total = sum(v["stray"] for v in rep.values())
    print(f"Stray rows: {total} in {len(stray_tables)} of {len(rep)} lead-linked tables. Nothing was changed.")
    for name, v in sorted(stray_tables.items(), key=lambda kv: -kv[1]["stray"]):
        print(f"  {name}: {v['stray']} of {v['rows']} rows point at a missing lead, e.g. {', '.join(v['sample'])}")
    print(f"  action_items with no lead (allowed, e.g. a W-9 request): {rep['action_items']['no_lead']}")
    unchecked = [k for k, v in rep.items() if not v["checked_by_database"]]
    print(f"Tables where the database doesn't check the lead exists: {len(unchecked)}")
    return 0
