"""The rundown at the top of Needs Julio: what is waiting on him, grouped so he can
see it at a glance and act on a whole group at once.

It groups the pending status proposals by proposed status, by the bot that proposed
them and by their reason (the same reason worded a little differently still lands in
one group), gives each group its count, its bids and its soonest deadline, and lists
the proposal ids so the dashboard can show or decide exactly that group.

It also orders the bids so the ones that need a real decision come first: open
questions, then proposals to bid, research, cancelled, and plain no-bids last.
Nothing here changes data; deciding goes through bidrecord.decide_proposal.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

# Reasons the bots give for many bids at once, worded a little differently each time.
# First match wins. Each label is neutral (it says what the reason is about, not
# which way it points), because a bid proposal can mention the same subject.
THEMES: tuple[tuple[str, re.Pattern, str], ...] = (
    ("spin", re.compile(r"\bSPIN\b|form\s*498", re.I), "USAC SPIN (E-Rate Form 498)"),
    ("clearance", re.compile(r"\bclearance\b", re.I), "Security clearance"),
    ("bonding", re.compile(r"\b(bid|performance|payment)\s+bond", re.I), "Bonding"),
)

# Most urgent decision first. A bid's place is its most urgent item.
STATUS_ORDER = {"bid": 1, "research": 2, "interested": 2, "cancelled": 3, "no_bid": 4}
QUESTION_RANK = 0
LABEL_MAX = 110


def _first_sentence(text: str) -> str:
    text = " ".join((text or "").split())
    m = re.search(r"(?<=[.!?])\s+(?=[A-Z(])", text)
    return text[:m.start()] if m else text


def reason_group(reason: str) -> tuple[str, str]:
    """(key, label) for a proposal's reason. Known themes get a fixed key; anything
    else is grouped by its first sentence with numbers and dates taken out."""
    for key, rx, label in THEMES:
        if rx.search(reason or ""):
            return key, label
    first = _first_sentence(reason)
    key = re.sub(r"\d+", "#", first.lower())
    key = re.sub(r"[^a-z#]+", " ", key).strip()[:80] or "no reason"
    label = first if len(first) <= LABEL_MAX else first[:LABEL_MAX - 1].rstrip() + "…"
    return "r:" + key, label or "No reason given"


def _soonest(dues: Iterable[Optional[str]]) -> Optional[str]:
    """The earliest deadline (ISO strings compare correctly, all in UTC)."""
    vals = [d for d in dues if d]
    return min(vals) if vals else None


def _group(rows: list[dict], due_of: dict[str, Optional[str]]) -> dict:
    bids = sorted({p["notice_id"] for p in rows})
    statuses = sorted({p["status"] for p in rows})
    return {"count": len(rows), "bids": len(bids), "next_due": _soonest(due_of.get(n) for n in bids),
            "statuses": statuses, "ids": [p["id"] for p in rows]}


def _grouped(props: list[dict], key) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for p in props:
        out.setdefault(key(p), []).append(p)
    return out


def item_rank(item: dict) -> int:
    ranks = [STATUS_ORDER.get(p["status"], 5) for p in item.get("proposals") or []]
    if item.get("questions"):
        ranks.append(QUESTION_RANK)
    return min(ranks) if ranks else 9


def decision_order(items: list[dict]) -> list[dict]:
    """Questions and bid proposals first, plain no-bids last; soonest deadline first
    within each, and same-reason no-bids kept together."""
    def key(i):
        reasons = sorted(p.get("reason_key") or "" for p in i.get("proposals") or [])
        rank = item_rank(i)
        return (rank, reasons[0] if rank == STATUS_ORDER["no_bid"] and reasons else "",
                i["due"] is None, i["due"] or "")
    return sorted(items, key=key)


def build(props: list[dict], questions: list[dict], items: list[dict],
          staged: Optional[dict] = None) -> dict:
    """The rundown. `props` are pending proposals (each already has reason_key and
    reason_label), `items` the bids from needs_julio, `staged` the Approvals summary."""
    due_of = {i["notice_id"]: i["due"] for i in items}

    by_status = [{"status": s, **_group(rows, due_of)}
                 for s, rows in _grouped(props, lambda p: p["status"]).items()]
    by_status.sort(key=lambda g: (STATUS_ORDER.get(g["status"], 5), g["status"]))

    by_bot = [{"bot": b, **_group(rows, due_of)}
              for b, rows in _grouped(props, lambda p: p["author"]).items()]
    by_bot.sort(key=lambda g: (-g["count"], g["bot"]))

    by_reason = []
    for k, rows in _grouped(props, lambda p: p["reason_key"]).items():
        by_reason.append({"key": k, "label": rows[0]["reason_label"], **_group(rows, due_of)})
    by_reason.sort(key=lambda g: (-g["count"], g["next_due"] is None, g["next_due"] or "", g["label"]))

    q_bids = sorted({q["notice_id"] for q in questions})
    return {
        "kinds": {
            "proposals": len(props), "proposal_bids": len({p["notice_id"] for p in props}),
            "questions": len(questions),
            "questions_next_due": _soonest(due_of.get(n) for n in q_bids),
            "staged": (staged or {}).get("count", 0),
            "staged_next_due": (staged or {}).get("next_due"),
        },
        "by_status": by_status,
        "by_bot": by_bot,
        "by_reason": by_reason,
    }


__all__ = ["THEMES", "build", "decision_order", "item_rank", "reason_group"]
