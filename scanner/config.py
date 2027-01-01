"""Settings (from environment / .env) and opportunity profiles (from YAML)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = ROOT / "config" / "profiles"

BULK_CSV_URL = (
    "https://s3.amazonaws.com/falextracts/Contract%20Opportunities/datagov/"
    "ContractOpportunitiesFullCSV.csv"
)
SAM_API_URL = "https://api.sam.gov/opportunities/v2/search"


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines). Real env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")


def default_daily_calls(key_cap: int) -> int:
    """The scanner's own SAM.gov API allowance when SAM_API_DAILY_CALLS is unset."""
    if key_cap >= 100:          # a key with an entity role (1,000 a day)
        return key_cap // 5
    return 4


def calendar_label_list(raw: str) -> tuple:
    """SCANNER_CALENDAR_LABELS: blank means the default (bid, interested)."""
    return tuple(n.strip().lower() for n in ((raw or "").strip() or "bid,interested").split(",") if n.strip())


@dataclass
class Settings:
    database_url: str = os.getenv("SCANNER_DATABASE_URL", f"sqlite:///{ROOT / 'data' / 'scanner.db'}")
    data_dir: Path = Path(os.getenv("SCANNER_DATA_DIR", str(ROOT / "data")))
    sam_api_key: str = os.getenv("SAM_API_KEY", "")
    # Max SAM.gov API calls the scanner may use per UTC day. The key may be shared
    # with the bots (a key with no entity role gets only 10/day), so keep headroom.
    # SAM.gov's own cap for the key (10/day for a personal key without an entity
    # role, 1,000/day with a role on the entity; resets 00:00 UTC). Shown as
    # "calls used today of cap"; the scanner never goes past
    # min(SAM_API_DAILY_CALLS, this).
    sam_api_key_daily_cap: int = int(os.getenv("SAM_API_KEY_DAILY_CAP", "10") or 0)
    # When SAM_API_DAILY_CALLS is not set: 4 a day on a 10-call key (headroom for
    # the bots), a fifth of the cap on a key with an entity role (200 of 1,000),
    # so raising SAM_API_KEY_DAILY_CAP alone turns on same-day search every scan.
    sam_api_daily_calls: int = int(os.getenv("SAM_API_DAILY_CALLS", "") or default_daily_calls(
        int(os.getenv("SAM_API_KEY_DAILY_CAP", "10") or 0)))
    # Broad keyed searches per run (no NAICS filter, ptype below, 1000 rows each).
    sam_api_max_per_run: int = int(os.getenv("SAM_API_MAX_PER_RUN", "2") or 0)
    sam_api_ptype: str = os.getenv("SAM_API_PTYPE", "o,k,p,r").strip()
    # "name:token,name2:token2" — each bot gets its own token so actions are attributable.
    api_tokens: dict[str, str] = field(default_factory=dict)
    # Tokens listed as "name:token:owner" act as Julio (may set a bid's status).
    owner_tokens: set[str] = field(default_factory=set)
    smtp_host: str = os.getenv("SMTP_HOST", "")
    smtp_port: int = int(os.getenv("SMTP_PORT", "587"))
    smtp_user: str = os.getenv("SMTP_USER", "")
    # Gmail shows app passwords as "abcd efgh ijkl mnop"; spaces aren't part of it.
    smtp_password: str = os.getenv("SMTP_PASSWORD", "").replace(" ", "")
    smtp_from: str = os.getenv("SMTP_FROM", "")
    webhook_url: str = os.getenv("SCANNER_WEBHOOK_URL", "")
    webhook_secret: str = os.getenv("SCANNER_WEBHOOK_SECRET", "")
    # Receivers that want "Authorization: Bearer <key>" (e.g. a bot routine).
    webhook_token: str = os.getenv("SCANNER_WEBHOOK_TOKEN", "").strip()
    public_base_url: str = os.getenv("SCANNER_PUBLIC_URL", "http://localhost:8000")
    # Deadlines calendar feed: GET /calendar/<token>.ics. Off (404) while blank.
    # Make one with: python -m scanner calendar-token
    calendar_token: str = os.getenv("SCANNER_CALENDAR_TOKEN", "").strip()
    # Blank (as in .env.example) means the default, not "no labels".
    calendar_labels: tuple = calendar_label_list(os.getenv("SCANNER_CALENDAR_LABELS", ""))
    # Schedule (read by the worker; the API reads it to say when the next scan is).
    interval_hours: float = float(os.getenv("SCANNER_INTERVAL_HOURS", "3") or 3)
    digest_hour: int = int(os.getenv("SCANNER_DIGEST_HOUR", "7") or 7)
    tz: str = os.getenv("SCANNER_TZ", "America/New_York") or "America/New_York"
    # Public NC / FL / PA / VA listings (scanner/sled): once each weekday at this
    # hour (SCANNER_TZ). SCANNER_SLED_ENABLED=0 turns the worker's run off.
    sled_enabled: bool = os.getenv("SCANNER_SLED_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
    sled_hour: int = int(os.getenv("SCANNER_SLED_HOUR", "8") or 8)
    # E-Rate catch-up leads let through soon after the cutover (scanner/erate/backfill.py).
    # Quiet (the default; blank counts as on): they send no webhook and share one email.
    # The min score applies inside that window only; after it the normal 55 does.
    erate_backfill_quiet_promote: bool = (os.getenv("SCANNER_ERATE_BACKFILL_QUIET_PROMOTE", "1").strip().lower()
                                          not in ("0", "false", "no", "off"))
    erate_backfill_first_wave_hours: float = float(os.getenv("SCANNER_ERATE_BACKFILL_FIRST_WAVE_HOURS", "24") or 24)
    erate_backfill_first_wave_min_score: float = float(
        os.getenv("SCANNER_ERATE_BACKFILL_FIRST_WAVE_MIN_SCORE", "55") or 55)
    # Dashboard login (one human user). Hash from `python -m scanner dashboard-password`.
    dashboard_user: str = os.getenv("SCANNER_DASHBOARD_USER", "julio") or "julio"
    dashboard_password_hash: str = os.getenv("SCANNER_DASHBOARD_PASSWORD_HASH", "").strip()
    session_secret: str = os.getenv("SCANNER_SESSION_SECRET", "").strip()
    public_docs: bool = os.getenv("SCANNER_PUBLIC_DOCS", "") == "1"
    # 1 = with no dashboard password and no tokens in .env, the API runs open
    # (everyone is Julio). For a laptop dev copy only; never on the live server.
    # Blank (the default) = such a request is refused, so a blank or broken
    # password line in .env can't open the dashboard to the internet.
    dev_open: bool = os.getenv("SCANNER_DEV_OPEN", "") == "1"
    # Bots whose fit_assessment takes a lead off newtab.backlog. grok-analyst is
    # the old name of bidsculper; its notes already in the database still count.
    analyst_bots: tuple = tuple(n.strip().lower() for n in os.getenv(
        "SCANNER_ANALYST_BOTS", "bidsculper,grok-analyst").split(",") if n.strip())
    # Bots allowed to set a bid's real status (bid, no_bid, won...). Every other bot
    # proposes with status-proposals and Julio decides. Keep it to the lanes that
    # need it: partner-finder and bid-writer are left out on purpose.
    bot_status_setters: tuple = tuple(n.strip().lower() for n in os.getenv(
        "SCANNER_BOT_STATUS_SETTERS", "bidsculper,grok-analyst,board-keeper").split(",") if n.strip())
    # Bots that may mark a bid submitted and read a submitted bid back, price
    # included. Julio's call (Dec 15): all four of his bots.
    bot_submit_markers: tuple = tuple(n.strip().lower() for n in (os.getenv("SCANNER_BOT_SUBMIT_MARKERS") or
        "bidsculper,grok-analyst,board-keeper,bid-writer,partner-finder").split(",") if n.strip())
    # Bots that may answer a "Needs the team" question for Julio, after he reads it and
    # says what to send. Julio's call (Dec 30): Geoffrey only. Set but blank = no bot.
    bot_answerers: tuple = tuple(n.strip().lower() for n in os.getenv(
        "SCANNER_BOT_ANSWERERS", "geoffrey").split(",") if n.strip())
    # Bots that may correct a lead's link (PATCH work-record `link`, scanner/lead_link.py).
    # Geoffrey is left out on purpose. Set but blank = no bot.
    link_editors: tuple = tuple(n.strip().lower() for n in os.getenv(
        "SCANNER_LINK_EDITORS", "bidsculper,partner-finder,bid-writer").split(",") if n.strip())
    # The names Julio calls his bots, shown in the dashboard and the audit log
    # (scanner name=display name, comma separated).
    bot_display_names: tuple = tuple(
        (k.strip().lower(), v.strip()) for k, _, v in (pair.partition("=") for pair in (os.getenv("SCANNER_BOT_DISPLAY_NAMES") or
            "bidsculper=BidSculper,grok-analyst=BidSculper,board-keeper=Penny,partner-finder=Geoffrey,"
            "bid-writer=Bid Writer,geoffrey=Geoffrey").split(",")) if k.strip() and v.strip())

    def display_name(self, name: str) -> str:
        """What Julio calls this account (his bots by name), else the name itself."""
        return dict(self.bot_display_names).get((name or "").strip().lower(), name)
    # Jev (TypeSafe AI decision model): typed, calibrated answers about each
    # candidate notice. Optional; without a key the step is skipped.
    jev_api_key: str = os.getenv("JEV_API_KEY", "").strip()
    # A bot's no-bid / not-interested / lost waits this long in the Brief's "Bot decided"
    # list before it counts as Julio's answer. 0 turns the hold off.
    bot_hold_hours: float = float(os.getenv("SCANNER_BOT_HOLD_HOURS", "24") or 24)
    # Research library: facts about the outside world (award history, partners,
    # competitors) count as stale after this many days.
    research_max_age_days: float = float(os.getenv("SCANNER_RESEARCH_MAX_AGE_DAYS", "30") or 30)
    jev_model: str = os.getenv("JEV_MODEL", "jev-latest").strip() or "jev-latest"
    jev_url: str = os.getenv("JEV_URL", "https://api.typesafe.ai/v1/systemone").strip()
    # Plain-English summaries (Claude). No key = summaries are skipped.
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "").strip()
    summary_model: str = os.getenv("SUMMARY_MODEL", "claude-haiku-5-5").strip() or "claude-haiku-5-5"
    # Gemini (Google). Used only by the one-off model bake-off (`python -m scanner bakeoff`).
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "").strip()
    # Dead-man's switch: pinged after every scan (healthchecks.io or any "ping a
    # URL" monitor). When pings stop, that service emails you, even if this
    # laptop is off. Blank = off.
    heartbeat_url: str = os.getenv("SCANNER_HEARTBEAT_URL", "").strip()
    # Ready contract drafts go into this business mailbox's drafts folder once a day
    # (scanner/mailbox_drafts.py). Never a personal Gmail. Nothing is ever sent.
    drafts_mailbox: str = os.getenv("SCANNER_DRAFTS_MAILBOX", "").strip()
    drafts_hour: int = int(os.getenv("SCANNER_DRAFTS_HOUR", "4") or 4)
    gmail_client_id: str = os.getenv("SCANNER_GMAIL_CLIENT_ID", "").strip()
    gmail_client_secret: str = os.getenv("SCANNER_GMAIL_CLIENT_SECRET", "").strip()
    gmail_refresh_token: str = os.getenv("SCANNER_GMAIL_REFRESH_TOKEN", "").strip()
    mailbox_bot: str = os.getenv("SCANNER_MAILBOX_BOT", "").strip()     # the head bot, if it does the drop
    # Who each draft can be for, and their Pardo mailbox: "julio=julio@pardodigital.com,paola=...".
    # Empty means one person, SCANNER_DRAFTS_DEFAULT_PERSON, with SCANNER_DRAFTS_MAILBOX.
    draft_mailboxes: str = os.getenv("SCANNER_DRAFT_MAILBOXES", "").strip()
    drafts_default_person: str = (os.getenv("SCANNER_DRAFTS_DEFAULT_PERSON", "julio").strip().lower() or "julio")
    # One-approval sending (Dec 30, scanner/send_approve.py, scanner/send_worker.py).
    # off: nothing is approved or sent (the default). dry_run: approvals and the whole
    # send pipeline run and log what would have gone out; Gmail is never asked to
    # send, and drafts still go to the 4 AM drop. live: an approved draft is sent from
    # SCANNER_DRAFTS_MAILBOX, but only while Julio's switch (Settings) is on too.
    send_mode: str = (os.getenv("SCANNER_SEND_MODE", "off").strip().lower() or "off")
    # Who approves is not a setting: Julio's own dashboard login, or the bot account
    # "geoffrey" with what Julio told it (julio_instruction). See scanner/send_approve.py.
    send_hold_minutes: int = int(os.getenv("SCANNER_SEND_HOLD_MINUTES", "10") or 10)   # the Undo window
    send_hours: str = os.getenv("SCANNER_SEND_HOURS", "8-17").strip() or "8-17"      # Eastern, business days
    send_daily_cap: int = int(os.getenv("SCANNER_SEND_DAILY_CAP", "25") or 25)
    send_expire_hours: float = float(os.getenv("SCANNER_SEND_EXPIRE_HOURS", "72") or 72)   # after it was marked ready
    # Julio's branded footer, added to every sent email (HTML). No file = nothing is sent live.
    send_footer_file: str = (os.getenv("SCANNER_SEND_FOOTER_FILE", "").strip() or str(ROOT / "config" / "email_footer.html"))
    # When the daily digest of small replies goes to julio@pardodigital.com (Eastern, HH:MM).
    # Who gets it is not a setting (scanner/send_digest.py).
    send_digest_time: str = os.getenv("SCANNER_SEND_DIGEST_TIME", "").strip() or "18:00"
    # Optional second opinion on a small reply ("sensitive / unsure"), as "module:function".
    # It can only add a reason to ask Julio, never clear one. Blank = off (the default).
    # An error, a strange answer or a timeout sends the draft to Julio.
    send_classifier: str = os.getenv("SCANNER_SEND_CLASSIFIER", "").strip()
    send_classifier_timeout: float = float(os.getenv("SCANNER_SEND_CLASSIFIER_TIMEOUT", "10") or 10)
    # The style rules a draft must pass to be marked ready (banned phrases, length).
    email_style_file: str = (os.getenv("SCANNER_EMAIL_STYLE_FILE", "").strip() or str(ROOT / "config" / "email_style.yaml"))
    # full: the style and contract checks apply when a draft is marked ready, for the 4 AM
    # drop too. basic: only the old gaps (To, subject, body, [blanks]); sending still needs full.
    ready_check: str = (os.getenv("SCANNER_READY_CHECK", "full").strip().lower() or "full")
    # Team profiles (scanner/profiles.py) must use an address on this domain.
    team_email_domain: str = os.getenv("SCANNER_TEAM_EMAIL_DOMAIN", "pardodigital.com").strip().lower()
    # Dec 26: bot reads across contracts are logged; "block" refuses ones not on the list.
    bot_cross_reads: str = (os.getenv("SCANNER_BOT_CROSS_READS", "log").strip().lower() or "log")
    bot_cross_read_paths: tuple = tuple(p.strip() for p in (os.getenv("SCANNER_BOT_CROSS_READ_PATHS") or
        "/command-center,/needs-julio,/actions,/work-records,/drafts/ready,/proposals,/submitted-bids,"
        "/api/distributor-quotes,/api/distributors,/whoami,/system,/drafts/send-queue,/drafts/sends,/send/small-replies,"
        "/api/portal-guard").split(",") if p.strip())
    # Portal login guard (scanner/portal_guard.py): a pursued bid that needs a portal upload must
    # have its saved login confirmed. Alerts at EARLY_HOURS and again at HOURS before it's due; a
    # confirmation counts for VALID_HOURS. ENABLED=0 turns the alerts off.
    portal_guard_enabled: bool = (os.getenv("SCANNER_PORTAL_GUARD_ENABLED", "1").strip().lower()
                                  not in ("0", "false", "no", "off"))
    portal_guard_hours: float = float(os.getenv("SCANNER_PORTAL_GUARD_HOURS", "24") or 24)
    portal_guard_early_hours: float = float(os.getenv("SCANNER_PORTAL_GUARD_EARLY_HOURS", "72") or 72)
    portal_login_valid_hours: float = float(os.getenv("SCANNER_PORTAL_LOGIN_VALID_HOURS", "48") or 48)
    # Alert emails per kind (scanner/alerting.py): "instant", "digest" (held for
    # the daily digest email) or "off"; deadlines also "split" (their default,
    # see below). Others default to instant. Webhooks are not affected.
    # "digest" = every kind; "deadline:digest,site_visit:off" = per kind. Blank =
    # the profile's notify.email.alerts (default instant). Kinds: match, deadline,
    # site_visit, revalidation.
    alert_emails: str = os.getenv("SCANNER_ALERT_EMAILS", "").strip()
    # Deadline emails in the default "split" mode: milestones with more than this
    # left (the 7d / 72h reminders) wait for the daily digest; the rest are sent
    # at once. Blank = the profile's notify.email.deadline_instant_within, else 24h.
    deadline_email_instant_within: str = os.getenv("SCANNER_DEADLINE_EMAIL_INSTANT_WITHIN", "").strip()
    # Failed alert sends (email or webhook, tracked separately) are retried at
    # most this many times in total, waiting SCANNER_ALERT_RETRY_MINUTES, then
    # double that, ... between tries. A channel that gives up stays "failed"
    # (visible on the dashboard); it never re-sends the channel that worked.
    alert_max_attempts: int = int(os.getenv("SCANNER_ALERT_MAX_ATTEMPTS", "5") or 5)
    alert_retry_minutes: float = float(os.getenv("SCANNER_ALERT_RETRY_MINUTES", "15") or 15)
    # Attachment PDF trap pre-parser (`python -m scanner fetch-attachments`).
    # Blank dir = <data_dir>/attachments (set in __post_init__).
    attachments_dir: Optional[Path] = (Path(os.environ["SCANNER_ATTACHMENTS_DIR"])
                                       if os.getenv("SCANNER_ATTACHMENTS_DIR", "").strip() else None)
    attachments_max_size_mb: float = float(os.getenv("SCANNER_ATTACHMENTS_MAX_SIZE_MB", "25") or 25)
    attachments_max_pages: int = int(os.getenv("SCANNER_ATTACHMENTS_MAX_PAGES", "60") or 60)

    def __post_init__(self) -> None:
        raw = os.getenv("SCANNER_API_TOKENS", "")
        for pair in filter(None, (p.strip() for p in raw.split(","))):
            name, _, rest = pair.partition(":")
            token, _, role = rest.partition(":")
            if token:
                self.api_tokens[token] = name
                if role.strip().lower() == "owner":
                    self.owner_tokens.add(token)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.attachments_dir is None:
            self.attachments_dir = self.data_dir / "attachments"   # created on first download


settings = Settings()


# Dec 26: pages were slow partly because every request re-parsed the scoring
# profiles (pardo-digital.yaml is about 54 KB, ~50 ms a parse in pure Python)
# several times. They are parsed once and reused until a file changes; each
# caller still gets its own copy, so nothing a caller changes leaks to the next.
_PROFILE_CACHE: dict = {"key": None, "profiles": None}
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _profile_files_key(paths: list[Path]) -> tuple:
    key = [str(PROFILE_DIR)]
    for path in paths:
        st = path.stat()
        key.append((str(path), st.st_mtime_ns, st.st_size))
    return tuple(key)


def clear_profile_cache() -> None:
    _PROFILE_CACHE.update(key=None, profiles=None)


def load_profiles() -> dict[str, dict]:
    import copy
    paths = sorted(PROFILE_DIR.glob("*.yaml"))
    key = _profile_files_key(paths)
    if _PROFILE_CACHE["key"] != key or _PROFILE_CACHE["profiles"] is None:
        profiles = {}
        for path in paths:
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
            data["_path"] = str(path)
            profiles[data["id"]] = data
        if not profiles:
            raise SystemExit(f"No profiles found in {PROFILE_DIR}")
        _PROFILE_CACHE.update(key=key, profiles=profiles)
    return copy.deepcopy(_PROFILE_CACHE["profiles"])


def ingest_notice_types(profiles: dict[str, dict]) -> set[str]:
    """Notice types kept at ANY set-aside (intake widening, Gap 1): the targeted
    types of every profile that has an `intake:` block. Empty = old behaviour
    (only notices whose set-aside a profile lists are stored)."""
    types: set[str] = set()
    for p in profiles.values():
        if isinstance(p.get("intake"), dict):
            types.update(str(t) for t in (p.get("notice_types") or {}))
    return types


def ingest_set_asides(profiles: dict[str, dict]) -> set[str]:
    """Union of set-asides any profile cares about = what we store."""
    codes: set[str] = set()
    for p in profiles.values():
        codes.update(p.get("set_asides", {}).keys())
    return codes
