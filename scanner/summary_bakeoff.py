"""Summary bake-off: Gemini 4 Neon next to Claude on the scanner's plain-English summaries.

For each notice it builds exactly what the scanner sends today (summaries.state_for),
asks Claude with the scanner's own call (summaries.write: same model, prompt and
output shape), asks Gemini with the same system prompt, the same user text and the
same output shape (the Summary schema), and writes a side-by-side page per notice
plus a totals page, with tokens, cost and time for each model.

Notices: give ids or solicitation numbers, or let it pick the N most recently posted
matches (interested or maybe, attachments already read).

Needs ANTHROPIC_API_KEY and GEMINI_API_KEY in .env. Keys go in request headers only
and are never printed or written to the results.

This is a one-off test tool. It only writes to the results folder: it never touches
the stored summaries (notice_summaries) or anything else in the database.
"""
from __future__ import annotations

import copy
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import httpx
from pydantic import ValidationError
from sqlalchemy import select

from . import summaries
from .bakeoff import API_URL, BakeoffError, cost_usd
from .config import settings
from .db import document_checks, engine, notice_aliases, opportunities, scores

GEMINI_MODEL = "gemini-4-neon"
GEMINI_MAX_OUTPUT_TOKENS = 16_384     # room for low thinking plus the summary
GEMINI_THINKING = "low"               # the scanner asks Claude for effort "low" too
TIMEOUT_SECONDS = 300
USER_TEXT = "Explain this federal notice in plain English.\n\n"   # same as summaries.write

FIELDS = [   # (key, heading) in the order the app shows them
    ("one_sentence", "In one sentence"), ("the_job", "The job"), ("where", "Where"),
    ("when", "When"), ("how_big", "How big"), ("who_can_bid", "Who can bid"),
    ("what_to_send", "What to send"), ("watch_out", "Watch out"),
    ("fit_for_pardo", "Fit for Pardo"), ("jargon", "Jargon"),
]


# ------------------------------------------------------------- notices ---

def resolve(ref: str) -> Optional[str]:
    """A notice id, a SAM notice id the scanner merged, or a solicitation number."""
    with engine.connect() as conn:
        if conn.execute(select(opportunities.c.notice_id).where(opportunities.c.notice_id == ref)).first():
            return ref
        alias = conn.execute(select(notice_aliases.c.notice_id)
                             .where(notice_aliases.c.sam_notice_id == ref)).scalar()
        if alias:
            return alias
        return conn.execute(select(opportunities.c.notice_id)
                            .where(opportunities.c.solicitation_number == ref)
                            .order_by(opportunities.c.posted_at.desc())).scalar()


def recent_matches(n: int) -> list[str]:
    """The n most recently posted matches whose current attachments were read."""
    with engine.connect() as conn:
        rows = conn.execute(
            select(opportunities.c.notice_id, opportunities.c.version, opportunities.c.posted_at)
            .join(scores, scores.c.notice_id == opportunities.c.notice_id)
            .where(scores.c.bucket.in_(["interested", "maybe"]))
            .order_by(opportunities.c.posted_at.desc())).all()
        read = {r.notice_id: r.notice_version for r in conn.execute(
            select(document_checks.c.notice_id, document_checks.c.notice_version))}
    out: list[str] = []
    for r in rows:
        if r.notice_id not in out and read.get(r.notice_id) == r.version:
            out.append(r.notice_id)
        if len(out) >= n:
            break
    return out


# ---------------------------------------------------------------- Gemini ---

def _inline_refs(schema: dict) -> dict:
    """Pydantic puts Term under $defs; inline it so the schema has no $ref."""
    schema = copy.deepcopy(schema)
    defs = schema.pop("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                return walk(copy.deepcopy(defs[ref.split("/")[-1]]))
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node
    return walk(schema)


SUMMARY_SCHEMA = _inline_refs(summaries.Summary.model_json_schema())


def gemini_body(state: str, thinking: Optional[str] = GEMINI_THINKING) -> dict:
    config = {"responseMimeType": "application/json", "responseJsonSchema": SUMMARY_SCHEMA,
              "maxOutputTokens": GEMINI_MAX_OUTPUT_TOKENS}
    if thinking:
        config["thinkingConfig"] = {"thinkingLevel": thinking}
    return {"systemInstruction": {"parts": [{"text": summaries.SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": USER_TEXT + state}]}],
            "generationConfig": config}


def _post(client: httpx.Client, model: str, body: dict, api_key: str) -> httpx.Response:
    return client.post(API_URL.format(model=model), json=body, headers={"x-goog-api-key": api_key})


def _error(resp: httpx.Response) -> str:
    try:
        return str((resp.json().get("error") or {}).get("message") or "")[:300]
    except ValueError:
        return ""


def ask_gemini(model: str, state: str, client: httpx.Client, api_key: str,
               thinking: Optional[str] = GEMINI_THINKING) -> dict:
    started = time.monotonic()
    resp = _post(client, model, gemini_body(state, thinking), api_key)
    if resp.status_code == 400 and thinking and "thinking" in _error(resp).lower():
        thinking = None      # the model won't take that thinking level: use its default
        resp = _post(client, model, gemini_body(state, None), api_key)
    seconds = round(time.monotonic() - started, 1)
    if resp.status_code >= 400:
        raise BakeoffError(f"HTTP {resp.status_code} {_error(resp)}".strip())
    data = resp.json()
    usage = data.get("usageMetadata") or {}
    in_tok = int(usage.get("promptTokenCount") or 0)
    think = int(usage.get("thoughtsTokenCount") or 0)
    out_tok = int(usage.get("candidatesTokenCount") or 0) + think
    cands = data.get("candidates") or []
    finish = (cands[0].get("finishReason") if cands else None) or "none"
    text = "".join(p.get("text", "") for p in ((cands[0].get("content") or {}).get("parts") or [])
                   if not p.get("thought")) if cands else ""
    run = {"model": model, "seconds": seconds, "input_tokens": in_tok, "output_tokens": out_tok,
           "thinking_tokens": think, "thinking_level": thinking or "default",
           "cost_usd": cost_usd(model, in_tok, out_tok), "finish_reason": finish}
    try:
        run["summary"] = summaries.Summary.model_validate_json(text.strip()).model_dump()
    except (ValidationError, ValueError):
        run["error"] = f"no usable summary (finish reason {finish})"
    return run


# ---------------------------------------------------------------- Claude ---

def ask_claude(opp: dict, state: str, client) -> dict:
    model = settings.summary_model
    started = time.monotonic()
    summary, usage = summaries.write(opp, state, client)   # the scanner's own call; stores nothing
    seconds = round(time.monotonic() - started, 1)
    return {"model": model, "seconds": seconds, "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"], "thinking_tokens": None,
            "cost_usd": round(summaries._cost(model, usage["input_tokens"], usage["output_tokens"]), 5),
            "finish_reason": "end_turn", "summary": summary}


# ------------------------------------------------------------------- run ---

def run(*, refs: list[str] = (), recent: int = 0, out_dir: Path, gemini_model: str = GEMINI_MODEL,
        thinking: Optional[str] = GEMINI_THINKING, gemini_client: Optional[httpx.Client] = None,
        claude_client=None, echo: Callable[[str], None] = print) -> dict:
    if not settings.gemini_api_key:
        raise BakeoffError("GEMINI_API_KEY is not set in .env")
    if not settings.anthropic_api_key:
        raise BakeoffError("ANTHROPIC_API_KEY is not set in .env")
    if bool(refs) == bool(recent):
        raise BakeoffError("give --notice (one or more) or --recent N")
    ids, missing = [], []
    for ref in refs:
        nid = resolve(ref)
        (ids if nid else missing).append(nid or ref)
    if recent:
        ids = recent_matches(recent)
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise BakeoffError("no notices to compare" + (f" (not found: {', '.join(missing)})" if missing else ""))
    claude_client = claude_client or summaries._client()
    own = gemini_client is None
    gemini_client = gemini_client or httpx.Client(timeout=TIMEOUT_SECONDS)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    folder = out_dir / f"summaries-{stamp}"
    folder.mkdir(parents=True, exist_ok=True)
    notices = []
    try:
        for nid in ids:
            with engine.connect() as conn:
                opp = dict(conn.execute(select(opportunities)
                                        .where(opportunities.c.notice_id == nid)).first()._mapping)
                state, doc_chars = summaries.state_for(conn, opp)
            echo(f"{nid}: {opp.get('title') or ''}"[:120])
            runs = []
            try:
                runs.append(ask_gemini(gemini_model, state, gemini_client, settings.gemini_api_key, thinking))
            except (BakeoffError, httpx.HTTPError) as e:
                runs.append({"model": gemini_model, "error": _short(e)})
            try:
                runs.append(ask_claude(opp, state, claude_client))
            except Exception as e:     # one model failing doesn't stop the other
                runs.append({"model": settings.summary_model, "error": _short(e)})
            for r in runs:
                echo("  " + _one_line(r))
            n = {"notice_id": nid, "solicitation_number": opp.get("solicitation_number"),
                 "title": opp.get("title"), "doc_chars": doc_chars, "state_chars": len(state), "runs": runs}
            n["page"] = _slug(opp.get("solicitation_number") or nid) + ".md"
            (folder / n["page"]).write_text(notice_md(n))
            notices.append(n)
    finally:
        if own:
            gemini_client.close()
    result = {"run_at": stamp, "gemini_model": gemini_model, "claude_model": settings.summary_model,
              "not_found": missing, "notices": notices, "totals": totals(notices)}
    (folder / "results.json").write_text(json.dumps(result, indent=2, default=str))
    (folder / "index.md").write_text(index_md(result))
    echo(f"Results: {folder}/index.md (one page per notice beside it)")
    return result


def _short(e: Exception) -> str:
    return str(e)[:300] if isinstance(e, BakeoffError) else type(e).__name__


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", s).strip("-")[:80] or "notice"


def totals(notices: list[dict]) -> list[dict]:
    out: dict[str, dict] = {}
    for n in notices:
        for r in n["runs"]:
            t = out.setdefault(r["model"], {"model": r["model"], "ok": 0, "failed": 0, "input_tokens": 0,
                                            "output_tokens": 0, "cost_usd": 0.0, "seconds": 0.0})
            if r.get("error") and not r.get("input_tokens"):
                t["failed"] += 1
                continue
            t["failed" if r.get("error") else "ok"] += 1
            t["input_tokens"] += r.get("input_tokens") or 0
            t["output_tokens"] += r.get("output_tokens") or 0
            t["cost_usd"] = round(t["cost_usd"] + (r.get("cost_usd") or 0), 5)
            t["seconds"] = round(t["seconds"] + (r.get("seconds") or 0), 1)
    return list(out.values())


def _one_line(r: dict) -> str:
    if r.get("error") and not r.get("input_tokens"):
        return f"{r['model']}: failed ({r['error']})"
    s = (f"{r['model']}: {r['input_tokens']:,} in / {r['output_tokens']:,} out tokens, "
         f"${r['cost_usd']}, {r['seconds']} s")
    return s + (f", {r['error']}" if r.get("error") else "")


# ----------------------------------------------------------------- pages ---

def _value(v) -> list[str]:
    if v is None:
        return ["- (missing)"]
    if isinstance(v, list):
        if not v:
            return ["- none"]
        return [f"- **{x.get('term', '')}**: {x.get('meaning', '')}" if isinstance(x, dict) else f"- {x}"
                for x in v]
    return [str(v)]


def notice_md(n: dict) -> str:
    title = n.get("title") or n["notice_id"]
    lines = [f"# {title}", "", f"Notice {n['notice_id']}"
             + (f", solicitation {n['solicitation_number']}" if n.get("solicitation_number") else "")
             + f". Both models got the same {n['state_chars']:,} characters "
               f"({n['doc_chars']:,} characters of attachment text read).", "",
             "| Model | Input tokens | Output tokens | Cost | Seconds |", "|---|---|---|---|---|"]
    for r in n["runs"]:
        if r.get("error") and not r.get("input_tokens"):
            lines.append(f"| {r['model']} | failed: {r['error']} | | | |")
        else:
            out = f"{r['output_tokens']:,}" + (f" ({r['thinking_tokens']:,} thinking)" if r.get("thinking_tokens") else "")
            lines.append(f"| {r['model']} | {r['input_tokens']:,} | {out} | ${r['cost_usd']} | {r['seconds']} |")
    for r in n["runs"]:
        if r.get("error") and r.get("input_tokens"):
            lines += ["", f"{r['model']}: {r['error']}."]
    for key, heading in FIELDS:
        lines += ["", f"## {heading}"]
        for r in n["runs"]:
            if r.get("summary"):
                lines += ["", f"**{r['model']}**", ""] + _value(r["summary"].get(key))
    return "\n".join(lines) + "\n"


def index_md(result: dict) -> str:
    lines = [f"# Summary bake-off: {result['gemini_model']} and {result['claude_model']}", "",
             f"Run {result['run_at']} UTC on {len(result['notices'])} notice(s). Same system prompt, "
             "same notice text, same summary shape for both. Nothing was stored in the scanner.", "",
             "## Totals", "", "| Model | Summaries | Failed | Input tokens | Output tokens | Cost | Seconds |",
             "|---|---|---|---|---|---|---|"]
    for t in result["totals"]:
        lines.append(f"| {t['model']} | {t['ok']} | {t['failed']} | {t['input_tokens']:,} | "
                     f"{t['output_tokens']:,} | ${t['cost_usd']:.4f} | {t['seconds']} |")
    if result.get("not_found"):
        lines += ["", "Not found in the scanner: " + ", ".join(result["not_found"])]
    lines += ["", "## Notices", "", "| Notice | " + " | ".join(t["model"] for t in result["totals"]) + " |",
              "|---|" + "---|" * len(result["totals"])]
    for n in result["notices"]:
        cells = []
        for t in result["totals"]:
            r = next((r for r in n["runs"] if r["model"] == t["model"]), {})
            cells.append("failed" if r.get("error") and not r.get("summary")
                         else f"${r.get('cost_usd')}, {r.get('seconds')} s")
        name = (n.get("title") or n["notice_id"]).replace("|", "/")[:80]
        lines.append(f"| [{name}]({n['page']}) | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
