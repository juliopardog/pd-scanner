"""Command line: python -m scanner <command>

  init                      create tables
  ingest [--force] [--file PATH] [--api]   pull SAM.gov data
  score [--rescore]         score all notices for all profiles
  notify [--digest] [--dry-run]
  run [--digest]            ingest + score + notify (what the scheduler calls)
  top [--profile ID] [-n 20] [--bucket maybe]   print best matches
  explain NOTICE_ID         show every scoring reason for one notice
  documents [--limit 60] [--notice ID]   read attachments of promising notices, then rescore
  watch [--notice ID] [--unknown] [--sync]   check tracked notices on SAM.gov for amendments (keyless)
  gate [--notice ID] [--force]      run the solicitation-document gate (PASS/REVIEW/FAIL)
  site-visits [--dry-run]           alert on mandatory site visits within 3 business days
  value [--notice ID] [--force]     contract value scoping ladder (est. value or 'unknown' + what's needed)
  deadlines [--notice ID] [--dry-run]  sync per-notice deadlines and send 7d/72h/24h/4h alerts (bid notices)
  jev [--notice ID] [--report]   ask Jev about candidates (needs JEV_API_KEY), or show the comparison
  serve [--port 8000] [--docs]   start the API + dashboard (/docs only with --docs)
  dashboard-password [--write-env FILE]   make the dashboard login hash for .env
  check-profile [FILE ...]  validate config/profiles/*.yaml (exit 1 on errors)
  gpr [--dry-run] [--force] [--prebids]   Georgia Procurement Registry check now (or list pre-bids)
  scan-recompetes [--days 180] [--start-date YYYY-MM-DD] [--end-date YYYY-MM-DD]
                    [--min-amount 10000] [--max-amount 150000] [--dry-run]
                    expiring federal contracts from USAspending (Georgia + VISN 7)
  scan-gpr [--dry-run] [--from-db]   put IT, AV, and flooring GPR bids on the main board
  scan-sled [--state nc|fl|pa|va]   scan public state procurement listings
  scan-erate [--funding-year 2027] [--state XX] [--limit N] [--dry-run]
                    open E-Rate Category 2 hardware Form 470s from USAC Open Data
  fetch-attachments [--notice-id ID] [--source all|sam|gpr] [--min-score N] [--status bid,review]
                    [--active-only] [--limit 50] [--force]   download attachments, pre-parse PDF traps
  close-expired [--dry-run] [--grace-hours 24] [--profile ID]
                    archive past-deadline, unsubmitted bids from Readiness (status unchanged, reversible)
  calendar-token            make the deadlines-calendar token line for .env
  bakeoff --notice ID | --folder DIR [--key FILE] [--out DIR]   compare Gemini models on one bid package
  bakeoff --summaries (--notice ID ... | --recent N) [--out DIR]   Gemini 4 Neon next to Claude on summaries
  prescreen [--backtest] [--limit 300]   Gemini pre-screen: screen new leads now, or test it on the
                    leads BidSculper already reviewed and report any kept lead it would have skipped
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sqlalchemy import select

from . import ingest, notify, scoring
from .config import load_profiles
from .db import engine, init_db, opportunities, scores
from .erate.backfill import visible_clause
from .effective_deadline import DUE


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_top(profile: str | None, n: int, bucket: str) -> None:
    profiles = load_profiles()
    pid = profile or next(iter(profiles))
    with engine.connect() as conn:
        rows = conn.execute(
            select(scores.c.score, scores.c.track, scores.c.resolved_state, scores.c.location_basis,
                   opportunities.c.title, opportunities.c.set_aside_code, opportunities.c.naics,
                   DUE, opportunities.c.notice_id, opportunities.c.type)
            .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
            .where(scores.c.profile_id == pid, scores.c.bucket == bucket, visible_clause())
            .order_by(scores.c.score.desc()).limit(n)).all()
    for r in rows:
        due = r.response_deadline.strftime("%Y-%m-%d") if r.response_deadline else "—"
        print(f"{r.score:5.1f}  {r.track:<9} {r.resolved_state or '?':<3}({r.location_basis[:4]}) "
              f"{r.set_aside_code:<8} {r.naics or '':<7} due {due}  {r.title[:80]}\n"
              f"       {r.type} · {r.notice_id}")
    print(f"\n{len(rows)} shown ({bucket}, profile {pid})")


def cmd_explain(notice_id: str) -> None:
    profiles = load_profiles()
    with engine.connect() as conn:
        opp = conn.execute(select(opportunities).where(opportunities.c.notice_id == notice_id)).first()
    if not opp:
        raise SystemExit("notice not found")
    opp = dict(opp._mapping)
    print(f"{opp['title']}\n{opp['link']}\n")
    from .documents import document_text
    from .gate import _latest_labels
    with engine.connect() as conn:
        docs = document_text(conn, notice_id)
        labels = {pid: _latest_labels(conn, pid).get(notice_id) for pid in profiles}
    if docs:
        print(f"(includes {len(docs):,} characters of attachment text)\n")
    for pid, p in profiles.items():
        s = scoring.score_notice(opp, p, doc_text=docs, label=labels[pid])
        print(f"[{pid}] score={s['score']} bucket={s['bucket']} track={s['track']} "
              f"state={s['resolved_state']} ({s['location_basis']})")
        for reason in s["reasons"]:
            print(f"   {reason}")


def _bakeoff(a) -> None:
    from . import bakeoff
    from .config import settings
    models = tuple(m.strip() for m in (a.models or "").split(",") if m.strip())
    out = a.out or settings.data_dir / "bakeoff"
    try:
        if a.summaries:
            from . import summary_bakeoff
            if a.folder or a.key:
                raise bakeoff.BakeoffError("--summaries works on notices in the scanner, not --folder or --key")
            summary_bakeoff.run(refs=a.notice or [], recent=a.recent, out_dir=out,
                                gemini_model=models[0] if models else summary_bakeoff.GEMINI_MODEL,
                                thinking=None if a.thinking == "default" else a.thinking)
            return
        if a.recent:
            raise bakeoff.BakeoffError("--recent goes with --summaries")
        if a.notice and len(a.notice) > 1:
            raise bakeoff.BakeoffError("the requirements bake-off takes one --notice at a time")
        bakeoff.run(notice_id=(a.notice or [None])[0], folder=a.folder, answer_key=a.key,
                    out_dir=out, models=models or bakeoff.DEFAULT_MODELS)
    except bakeoff.BakeoffError as e:
        raise SystemExit(str(e))



def _team_cmd(a) -> None:
    """Laptop side of team profiles. Changes are signed "julio (laptop)" in the audit log."""
    import getpass
    from datetime import datetime, timezone
    from . import audit, profiles
    by = f"{profiles.root_name()} (laptop)"

    def log(event: str, detail: dict) -> None:
        audit.write(dict(at=datetime.now(timezone.utc), actor=by, actor_kind="human", event=event, method="CLI",
                         path=f"cli:team {a.action}", status=200, request=detail))

    try:
        if a.action == "list":
            for p in profiles.listing(include_removed=True):
                state = "removed" if p["removed"] else ("on" if p["active"] else "off")
                pw = "password set" if p["password_set"] else "no password yet"
                print(f"{p['username']:<20} {p['role']:<7} {state:<8} {pw:<16} {p['email'] or ''}  {p['display_name']}")
            return
        if not a.username:
            raise SystemExit("give the profile's username")
        if a.action == "create":
            out = profiles.create({"username": a.username, "display_name": a.name or a.username,
                                   "email": a.email, "role": a.role}, by)
            log("CLI team create", {k: out[k] for k in ("username", "role", "email")})
            print(f"Made {out['username']} ({out['role']}). Next: python -m scanner team set-password {out['username']}")
        elif a.action == "set-password":
            pw = getpass.getpass(f"New password for {a.username} (12+ characters): ")
            if pw != getpass.getpass("Again: "):
                raise SystemExit("the two didn't match; nothing changed")
            profiles.set_password(a.username, pw, by)
            log("CLI team set-password", {"username": a.username})      # never the password itself
            print(f"Password set. {a.username} is signed out everywhere and signs in with the new one.")
        elif a.action == "role":
            if not a.role:
                raise SystemExit("give --role viewer, member or admin")
            out = profiles.change(a.username, {"role": a.role}, by)
            log("CLI team role", {"username": a.username, "role": a.role})
            print(f"{out['username']} is now {out['role']}.")
        elif a.action in ("disable", "enable"):
            out = profiles.change(a.username, {"active": a.action == "enable"}, by)
            log(f"CLI team {a.action}", {"username": a.username})
            print(f"{out['username']} is {'on' if out['active'] else 'off'}.")
        elif a.action == "remove":
            profiles.remove(a.username, by)
            log("CLI team remove", {"username": a.username})
            print(f"Removed {a.username}. Its name stays in the audit log.")
    except profiles.ProfileError as e:
        raise SystemExit(e.message)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="scanner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    p = sub.add_parser("ingest"); p.add_argument("--force", action="store_true")
    p.add_argument("--file", type=Path); p.add_argument("--api", action="store_true")
    p.add_argument("--api-days", type=int, default=0, help="days back for --api (0 = today)")
    p.add_argument("--retry-key", action="store_true",
                   help="try the SAM API key again after SAM rejected it today (401/403)")
    p = sub.add_parser("score"); p.add_argument("--rescore", action="store_true")
    p = sub.add_parser("notify"); p.add_argument("--digest", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("run"); p.add_argument("--digest", action="store_true")
    p.add_argument("--api", action="store_true"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--retry-key", action="store_true", help="retry a SAM API key rejected today")
    p = sub.add_parser("top"); p.add_argument("--profile"); p.add_argument("-n", type=int, default=20)
    p.add_argument("--bucket", default="interested", choices=["interested", "maybe", "not_useful"])
    p = sub.add_parser("explain"); p.add_argument("notice_id")
    p = sub.add_parser("documents"); p.add_argument("--limit", type=int, default=60)
    p.add_argument("--notice", action="append", help="re-read just this notice (repeatable)")
    p = sub.add_parser("watch", help="check tracked notices on SAM.gov for amendments/cancellations now")
    p.add_argument("--notice", action="append", help="check just this notice (repeatable)")
    p.add_argument("--unknown", action="store_true", help="only re-try notices whose state is UNKNOWN")
    p.add_argument("--sync", action="store_true",
                   help="cancellation & amendment sync: labelled open bid/research/interested notices due now")
    p = sub.add_parser("gate", help="run the solicitation-document gate now")
    p.add_argument("--notice", action="append"); p.add_argument("--force", action="store_true")
    p = sub.add_parser("site-visits", help="send site-visit alerts now (deduped per day)")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("value", help="contract value scoping ladder (local data only)")
    p.add_argument("--notice", action="append"); p.add_argument("--force", action="store_true")
    p = sub.add_parser("tag-linecard", help="tag notices against the TD SYNNEX line card and $25K credit fit (local only)")
    p.add_argument("--notice", action="append"); p.add_argument("--force", action="store_true")
    p.add_argument("--limit", type=int, default=0, help="max notices to update (0 = all)")
    p = sub.add_parser("deadlines", help="sync deadlines and send the alerts that are due")
    p.add_argument("--notice", action="append"); p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("jev"); p.add_argument("--notice", action="append")
    p.add_argument("--report", action="store_true")
    p = sub.add_parser("serve"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8000)
    p.add_argument("--docs", action="store_true", help="serve /docs (off by default on the public URL)")
    p = sub.add_parser("dashboard-password", help="make the dashboard password hash line for .env")
    p.add_argument("--write-env", type=Path, metavar="FILE",
                   help="write the line into this .env file instead of printing it")
    p = sub.add_parser("check-profile", help="validate scoring profiles (used by CI)")
    p.add_argument("files", nargs="*", type=Path)
    # ---- GPR source ----
    p = sub.add_parser("gpr", help="run the Georgia Procurement Registry check once")
    p.add_argument("--dry-run", action="store_true", help="read GPR and update the database, send nothing")
    p.add_argument("--force", action="store_true", help="run even if gpr.enabled is false")
    p.add_argument("--prebids", action="store_true", help="only list conferences in the pre-bid window")
    from .sled import PORTALS
    states = {}
    for source in PORTALS:
        state = source[:2]
        command = "scan-" + source.replace("_", "-")
        states[state] = command
        sub.add_parser(command, help=f"scan public {state.upper()} bids").set_defaults(state=state)
    p = sub.add_parser("scan-sled", help="scan public state bids")
    p.add_argument("--state", choices=tuple(states))
    p = sub.add_parser("scan-gpr", help="ingest Georgia IT, AV, and flooring bids onto the board")
    p.add_argument("--dry-run", action="store_true", help="report what would be added; write nothing")
    p.add_argument("--from-db", action="store_true",
                   help="use events already stored by the daily GPR check; do not call the portal")
    p = sub.add_parser("scan-erate", help="add open E-Rate Category 2 hardware Form 470s from USAC")
    p.add_argument("--funding-year", help="E-Rate funding year (default ERATE_FUNDING_YEAR or 2027)")
    p.add_argument("--state", help="only this billed-entity state, e.g. GA (default all states)")
    p.add_argument("--limit", type=int, help="add at most N Form 470s")
    p.add_argument("--dry-run", action="store_true", help="report what would be added; write nothing")
    p = sub.add_parser("scan-recompetes",
                       help="pull expiring Georgia and VISN 7 contracts from USAspending")
    p.add_argument("--days", type=int, default=180, help="expiration window in days from today (default 180)")
    p.add_argument("--start-date", help="window start YYYY-MM-DD (default today)")
    p.add_argument("--end-date", help="window end YYYY-MM-DD (default start + --days)")
    p.add_argument("--min-amount", type=float, default=10000, help="minimum award amount (default 10000)")
    p.add_argument("--max-amount", type=float, default=150000, help="maximum award amount (default 150000)")
    p.add_argument("--dry-run", action="store_true", help="report what would be saved; write nothing")
    # ---- end GPR ----
    # ---- attachment PDF trap pre-parser (scanner/attachments.py) ----
    from .attachments import add_arguments as _attachment_args
    p = sub.add_parser("fetch-attachments",
                       help="download SAM.gov / GPR attachments of strong leads and pre-parse PDF traps")
    _attachment_args(p)
    # ---- shared bid record (docs/bots.md) ----
    p = sub.add_parser("credentials", help="per-bot API tokens: create | list | revoke")
    p.add_argument("action", choices=["create", "list", "revoke"])
    p.add_argument("name", nargs="?")
    p.add_argument("--role", choices=["bot", "owner"], default="bot")
    p.add_argument("--rotate", action="store_true", help="replace the token of an existing credential")
    p = sub.add_parser("import-pardo", help="merge another bot store (pardo.db) in; dry run unless --apply")
    p.add_argument("path", type=Path)
    p.add_argument("--apply", action="store_true", help="write the changes (default: report only)")
    sub.add_parser("deliver-events", help="send queued bot webhook deliveries now")
    sub.add_parser("orphans", help="list rows pointing at a lead that no longer exists (read-only)")
    p = sub.add_parser("team", help="team profiles: list | create | set-password | role | disable | enable | remove")
    p.add_argument("action", choices=["list", "create", "set-password", "role", "disable", "enable", "remove"])
    p.add_argument("username", nargs="?")
    p.add_argument("--name", help="display name (create)")
    p.add_argument("--email", help="their Pardo Digital address (create)")
    p.add_argument("--role", choices=["viewer", "member", "admin"], help="create: default viewer; role: the new one")
    p = sub.add_parser("mailbox-drafts", help="put ready contract drafts into the business mailbox's drafts now "
                                              "(never sends)")
    p.add_argument("--dry-run", action="store_true", help="list what would go in; touch nothing")
    p = sub.add_parser("close-expired", help="archive past-deadline, unsubmitted active bids from Readiness "
                                             "(never changes a status; Restore brings a bid back)")
    p.add_argument("--dry-run", action="store_true", help="list what would be closed; write nothing")
    p.add_argument("--grace-hours", type=float, default=None,
                   help="hours past the due date before closing (default 24, or SCANNER_AUTO_CLOSE_GRACE_HOURS)")
    p.add_argument("--profile", help="profile id (default: the first profile)")
    p = sub.add_parser("prescreen", help="Gemini pre-screen: screen new leads, or --backtest it (needs GEMINI_API_KEY)")
    p.add_argument("--backtest", action="store_true",
                   help="screen leads BidSculper already reviewed plus every kept lead, and report misses")
    p.add_argument("--limit", type=int, default=300, help="with --backtest: at most this many leads (default 300)")
    sub.add_parser("calendar-token", help="make a SCANNER_CALENDAR_TOKEN line for .env (deadlines calendar)")
    p = sub.add_parser("bakeoff", help="send one bid package to Gemini 4 Neon and Hydrogen and compare (needs GEMINI_API_KEY)")
    p.add_argument("--notice", action="append",
                   help="a notice id or solicitation number already in the scanner (repeatable with --summaries)")
    p.add_argument("--folder", type=Path, help="a folder of the package's files instead")
    p.add_argument("--summaries", action="store_true",
                   help="compare plain-English summaries: Gemini 4 Neon next to the scanner's Claude model")
    p.add_argument("--recent", type=int, default=0, help="with --summaries: the N most recent matches")
    p.add_argument("--thinking", default="low", choices=["low", "high", "default"],
                   help="with --summaries: Gemini thinking level (Claude's summary call uses effort low)")
    p.add_argument("--key", type=Path, help="answer key: one requirement per line")
    p.add_argument("--out", type=Path, help="results folder (default: data/bakeoff)")
    p.add_argument("--models", help="comma-separated Gemini model ids (default gemini-4-neon,gemini-4-hydrogen; "
                                    "with --summaries the first one is used, default gemini-4-neon)")
    a = ap.parse_args(argv)

    if a.cmd == "calendar-token":   # no database needed
        import secrets
        print(f"SCANNER_CALENDAR_TOKEN={secrets.token_urlsafe(32)}")
        print("Then subscribe to <SCANNER_PUBLIC_URL>/calendar/<that token>.ics in Google Calendar "
              "(Other calendars > + > From URL). Keep the address private: it is the key.")
        return

    if a.cmd == "bakeoff" and a.folder:   # a folder needs no database
        _bakeoff(a)
        return
    if a.cmd == "check-profile":   # no database needed
        from .profile_check import main as check_main
        raise SystemExit(check_main(a.files or None))
    if a.cmd == "dashboard-password":   # no database needed
        from .auth import password_cli
        password_cli(a.write_env)
        return
    init_db()
    if a.cmd == "init":
        print("database ready")
    elif a.cmd == "ingest":
        _print(ingest.ingest_api(a.api_days, retry_key=a.retry_key) if a.api else ingest.ingest_bulk(a.force, a.file))
    elif a.cmd == "score":
        _print(scoring.score_all(load_profiles(), rescore=a.rescore))
    elif a.cmd == "notify":
        _print(notify.run(load_profiles(), digest=a.digest, dry_run=a.dry_run))
    elif a.cmd == "run":
        from .cycle import run_cycle
        _print(run_cycle(digest=a.digest, use_api=a.api, dry_run=a.dry_run, trigger="cli",
                        retry_key=a.retry_key))
    elif a.cmd == "top":
        cmd_top(a.profile, a.n, a.bucket)
    elif a.cmd == "explain":
        cmd_explain(a.notice_id)
    elif a.cmd == "documents":
        from . import documents
        profiles = load_profiles()
        stats = documents.run(profiles, limit=a.limit, echo=print, notice_ids=a.notice)
        _print({"documents": stats, "rescore": scoring.score_all(profiles)})
    elif a.cmd == "watch":
        from . import watcher
        profiles = load_profiles()
        stats = watcher.run(profiles, notice_ids=a.notice, only_unknown=a.unknown, sync=a.sync, echo=print)
        if stats.get("rescore"):
            stats["rescore_result"] = scoring.score_all(profiles)
        _print(stats)
    elif a.cmd == "gate":
        from . import gate
        _print(gate.run(load_profiles(), notice_ids=a.notice, force=a.force, echo=print))
    elif a.cmd == "site-visits":
        from . import gate
        _print(gate.site_visit_alerts(load_profiles(), dry_run=a.dry_run))
    elif a.cmd == "deadlines":
        from . import deadlines
        profiles = load_profiles()
        if a.notice:
            _print({"sync": deadlines.sync(profiles, notice_ids=a.notice),
                    **{n: deadlines.get(n) for n in a.notice}})
        else:
            _print(deadlines.run(profiles, dry_run=a.dry_run))
    elif a.cmd == "value":
        from . import value
        _print(value.run(load_profiles(), notice_ids=a.notice, force=a.force, echo=print))
    elif a.cmd == "tag-linecard":
        from . import linecard
        _print(linecard.run(load_profiles(), notice_ids=a.notice, force=a.force, limit=a.limit, echo=print))
    elif a.cmd == "bakeoff":
        _bakeoff(a)
    elif a.cmd == "jev":
        from . import jev
        profiles = load_profiles()
        if a.report:
            _print(jev.report(next(iter(profiles))))
        else:
            _print(jev.run(profiles, echo=print, notice_ids=a.notice))
    elif a.cmd == "gpr":   # ---- GPR source ----
        from . import gpr_run
        if a.prebids:
            _print(gpr_run.cli_prebids())
        else:
            _print(gpr_run.run(dry_run=a.dry_run, force=a.force, echo=print, trigger="cli"))
    elif a.cmd == "scan-sled" or a.cmd in states.values():
        from .sled.runner import sync
        result = sync(state=a.state)
        _print(result)
        if result["status"] == "failed":
            raise SystemExit(1)
    elif a.cmd == "scan-gpr":
        from . import gpr_scraper
        result = gpr_scraper.sync(trigger="cli", dry_run=a.dry_run, fetch=not a.from_db)
        _print(result)
        if result.get("status") == "failed":
            raise SystemExit(1)
    elif a.cmd == "scan-erate":
        from .erate.runner import sync as erate_sync
        result = erate_sync(funding_year=a.funding_year, state=a.state, limit=a.limit,
                            dry_run=a.dry_run, trigger="cli")
        _print(result)
        if result["status"] == "failed":
            raise SystemExit(1)
    elif a.cmd == "scan-recompetes":
        from . import recompetes
        try:
            result = recompetes.sync(
                days=a.days, start_date=a.start_date, end_date=a.end_date,
                min_amount=a.min_amount, max_amount=a.max_amount, dry_run=a.dry_run,
            )
        except recompetes.RecompeteError as e:
            print(e.message)
            raise SystemExit(1)
        _print(result)
        if result.get("status") in ("failed", "error"):
            raise SystemExit(1)
    elif a.cmd == "fetch-attachments":
        from . import attachments
        code = attachments.cli(a)
        if code:
            raise SystemExit(code)
    elif a.cmd == "credentials":
        from . import credentials
        if a.action == "list":
            _print(credentials.list_all())
        elif not a.name:
            raise SystemExit("give a name, e.g. credentials create bidsculper")
        elif a.action == "revoke":
            print("revoked" if credentials.revoke(a.name) else "no live credential with that name")
        else:
            try:
                token = credentials.create(a.name, a.role, rotate=a.rotate)
            except ValueError as e:
                raise SystemExit(str(e))
            print(f"{a.name} ({a.role}) token, shown once. Give it to that bot as its Bearer token; "
                  f"it is not stored in a readable form:\n{token}")
    elif a.cmd == "import-pardo":
        from . import pardo_import
        _print(pardo_import.run(a.path, apply=a.apply))
    elif a.cmd == "close-expired":
        from . import autoclose
        out = autoclose.run(profile_id=a.profile, grace=a.grace_hours, dry_run=a.dry_run)
        verb = "Would close" if a.dry_run else "Closed"
        print(f"{verb} {len(out['close']) if a.dry_run else out['closed']} past-deadline bid(s) "
              f"(grace {out['grace_hours']:g} hours). Statuses are unchanged; Restore on the Readiness "
              "page brings a bid back.")
        for i in out["close"]:
            print(f"  close   {i['notice_id']}  {i['status']}  due {i['deadline_et']}  ({i['hours_past_deadline']}h ago)")
        for i in out["restore"]:
            print(f"  restore {i['notice_id']}  {i['status']}  due {i['deadline_et']}  (deadline moved)")
        if a.dry_run:
            print("Dry run: nothing was written.")
    elif a.cmd == "prescreen":
        from . import prescreen
        profiles = load_profiles()
        if not a.backtest:
            _print(prescreen.run(profiles))
            return
        try:
            r = prescreen.backtest(profiles, limit=a.limit)
        except prescreen.PrescreenError as e:
            raise SystemExit(f"prescreen: {e}")
        print(f"Screened {r['screened']} leads with {r['model']} for ${r['cost_usd']:.2f} "
              f"({r['errors']} errors, {r['seconds']} s).")
        print(f"Kept by you or BidSculper: {r['kept']}. Missed by the screen: {len(r['missed'])}.")
        for m in r["missed"]:
            print(f"  MISSED {m['notice_id']}  score {m['score']}  ({m['kept']})  {m['title']}")
            print(f"         Gemini: {m['reason']}")
        for u in r.get("unscreened", []):
            print(f"  NOT SCREENED {u['notice_id']}  ({u['kept']})  {u['title']}  (the call failed; run it again)")
        print(f"Not kept: {r['not_kept']}. The screen would have skipped {r['would_skip']} "
              f"({r['would_skip_pct']}%), the BidSculper reviews it saves.")
        if r["passed"]:
            print("PASSED: every kept lead got through. To turn the gate on, add SCANNER_PRESCREEN_MODE=active "
                  "to .env and restart the worker.")
        else:
            print("NOT PASSED: leave the screen in shadow mode.")
    elif a.cmd == "team":
        _team_cmd(a)
    elif a.cmd == "orphans":
        from .orphans import print_report
        print_report()
    elif a.cmd == "mailbox-drafts":
        from .mailbox_drafts import drop
        _print(drop(dry_run=a.dry_run))
    elif a.cmd == "deliver-events":
        from . import subscriptions
        _print(subscriptions.deliver_pending())
    elif a.cmd == "serve":
        import os
        import uvicorn
        if a.docs:
            os.environ["SCANNER_PUBLIC_DOCS"] = "1"
            from .config import settings
            settings.public_docs = True
        uvicorn.run("scanner.api:app", host=a.host, port=a.port)


if __name__ == "__main__":
    main()
