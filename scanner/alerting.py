"""Shared rules for recurring alerts (deadlines, site visits, re-validation, matches).

* Each channel (email, webhook) has its own status. A failed webhook retries
  only the webhook; a failed email retries only the email. The channel that
  worked is never sent again.
* A failed channel is retried at most `SCANNER_ALERT_MAX_ATTEMPTS` times in total,
  waiting `SCANNER_ALERT_RETRY_MINUTES`, then 2x, 4x, ... between tries.
* Alert emails can be "instant", "digest" (held for the daily digest) or "off",
  per kind, from SCANNER_ALERT_EMAILS or the profile's `notify.email.alerts`.
  Deadline emails also have "split" (their default): milestones with more than
  the instant window left (SCANNER_DEADLINE_EMAIL_INSTANT_WITHIN or
  notify.email.deadline_instant_within, default 24h: the 7d / 72h reminders)
  are held for the daily digest; the 24h / 4h ones are emailed at once. Other
  kinds default to "instant". Webhooks keep firing immediately in every mode.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from .config import settings
from .db import as_utc

KINDS = ("match", "deadline", "site_visit", "revalidation")
MODES = ("instant", "digest", "off")
DEADLINE_MODES = (*MODES, "split")         # split: long-range -> digest, inside the instant window -> instant
DEFAULT_MODE = {"deadline": "split"}
DEFAULT_INSTANT_WITHIN = "24h"


def _modes(kind: str) -> tuple[str, ...]:
    return DEADLINE_MODES if kind in ("deadline", "*", "default") else MODES


def _parse_env(raw: str) -> dict[str, str]:
    """"digest" -> {"*": "digest"}; "deadline:off,site_visit:digest" -> per kind."""
    out: dict[str, str] = {}
    for part in filter(None, (p.strip().lower() for p in (raw or "").split(","))):
        kind, sep, mode = part.partition(":")
        if not sep:
            kind, mode = "*", kind
        kind, mode = kind.strip(), mode.strip()
        if (kind == "*" or kind in KINDS) and mode in _modes(kind):
            out[kind] = mode
    return out


def _for(kind: str, mode: str) -> Optional[str]:
    """`mode` if valid for `kind`; "split" set for all kinds means instant for non-deadline kinds."""
    mode = (mode or "").strip().lower()
    if mode == "split" and kind != "deadline":
        return "instant"
    return mode if mode in _modes(kind) else None


def email_mode(notify_cfg: Optional[dict], kind: str) -> str:
    """instant | digest | off (| split for deadlines) for alert emails of `kind`.

    Order: SCANNER_ALERT_EMAILS per kind, SCANNER_ALERT_EMAILS for all, the
    profile's notify.email.alerts.<kind>, notify.email.alerts.default or
    notify.email.alerts (a string), then the default: split for deadlines,
    instant for the rest."""
    env = _parse_env(settings.alert_emails)
    for key in (kind, "*"):
        if key in env and _for(kind, env[key]):
            return _for(kind, env[key])
    alerts = ((notify_cfg or {}).get("email") or {}).get("alerts")
    if isinstance(alerts, str) and _for(kind, alerts):
        return _for(kind, alerts)
    if isinstance(alerts, dict):
        for key in (kind, "default"):
            if alerts.get(key) and _for(kind, str(alerts[key])):
                return _for(kind, str(alerts[key]))
    return DEFAULT_MODE.get(kind, "instant")


def instant_window(notify_cfg: Optional[dict]) -> timedelta:
    """How close a deadline milestone must be to be emailed at once in "split" mode.

    SCANNER_DEADLINE_EMAIL_INSTANT_WITHIN, else notify.email.deadline_instant_within,
    else 24h. A bad value falls back to 24h (check-profile reports it)."""
    from .deadlines import parse_threshold
    for raw in (settings.deadline_email_instant_within,
                ((notify_cfg or {}).get("email") or {}).get("deadline_instant_within")):
        if raw:
            try:
                return parse_threshold(raw)
            except ValueError:
                continue
    return parse_threshold(DEFAULT_INSTANT_WITHIN)


def check_alerts_block(alerts) -> list[str]:
    """Profile validation for notify.email.alerts (used by profile_check)."""
    if alerts is None:
        return []
    if isinstance(alerts, str):
        return [] if alerts.strip().lower() in DEADLINE_MODES else [
            f"notify.email.alerts: '{alerts}' (use {' | '.join(MODES)})"]
    if not isinstance(alerts, dict):
        return ["notify.email.alerts: must be a mode or a mapping kind -> mode"]
    errs = []
    for k, v in alerts.items():
        if k not in (*KINDS, "default"):
            errs.append(f"notify.email.alerts: unknown kind '{k}' (known: {', '.join(KINDS)}, default)")
        elif str(v).strip().lower() not in _modes(k):
            errs.append(f"notify.email.alerts.{k}: '{v}' (use {' | '.join(_modes(k))})")
    return errs


def check_instant_within(raw) -> list[str]:
    """Profile validation for notify.email.deadline_instant_within."""
    if raw is None:
        return []
    from .deadlines import parse_threshold
    try:
        parse_threshold(raw)
        return []
    except ValueError:
        return [f"notify.email.deadline_instant_within: {raw!r} (use e.g. 24h, 2d, 30m)"]


def backoff(attempts: int) -> timedelta:
    """Wait before try number attempts + 1."""
    return timedelta(minutes=settings.alert_retry_minutes) * (2 ** max(int(attempts or 1) - 1, 0))


def retry_due(status: Optional[str], attempts: Optional[int], last_try: Optional[datetime],
              now: datetime, use_backoff: bool = True) -> bool:
    """True when a channel's last send failed and it may be tried again now."""
    if status != "failed":
        return False
    n = int(attempts or 1)            # rows from before attempts were counted: one try
    if n >= max(int(settings.alert_max_attempts), 1):
        return False
    if not use_backoff or last_try is None:
        return True
    return as_utc(now) - as_utc(last_try) >= backoff(n)
