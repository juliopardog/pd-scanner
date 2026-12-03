"""Business days: Monday-Friday minus the holidays in config/holidays.yaml.

Used by the GPR mandatory pre-bid alert ("today or within the next 3 business
days") and meant to be reused for SAM site-visit dates once the document gate
extracts them. Pure functions; the holiday table is read from YAML once and
cached (call `reload()` after editing it in a long-running process).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

from .config import ROOT

HOLIDAYS_FILE = ROOT / "config" / "holidays.yaml"
LISTS = ("georgia_state", "federal")


def _as_date(v: Any) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v).strip())


def parse_table(data: Any) -> dict[date, str]:
    """{date: name} from the YAML structure. Raises ValueError on bad entries."""
    out: dict[date, str] = {}
    if not isinstance(data, dict):
        raise ValueError("the holiday file must be a mapping with georgia_state / federal lists")
    for key in LISTS:
        for item in data.get(key) or []:
            if isinstance(item, dict):
                d, name = _as_date(item.get("date")), str(item.get("name") or key)
            else:
                d, name = _as_date(item), key
            out[d] = f"{out[d]} / {name}" if d in out and name not in out[d] else name
    return out


def check_file(path: Path = HOLIDAYS_FILE) -> tuple[list[str], list[str]]:
    """(errors, warnings) for `check-profile`."""
    errors: list[str] = []
    warnings: list[str] = []
    if not path.exists():
        return [f"{path.name} not found: business-day windows would only skip weekends"], []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, ValueError) as e:   # ValueError: an impossible date like 2026-13-01
        return [f"{path.name} is not valid YAML or has a bad date: {e}"], []
    if not isinstance(data, dict):
        return [f"{path.name} must be a mapping with georgia_state / federal lists"], []
    for key in data:
        if key not in LISTS:
            warnings.append(f"{path.name}: unknown list '{key}' is ignored (known: {', '.join(LISTS)})")
    for key in LISTS:
        items = data.get(key)
        if items is None:
            warnings.append(f"{path.name}: no '{key}' list")
            continue
        if not isinstance(items, list):
            errors.append(f"{path.name}: '{key}' must be a list of {{date: YYYY-MM-DD, name: ...}}")
            continue
        for i, item in enumerate(items):
            raw = item.get("date") if isinstance(item, dict) else item
            try:
                d = _as_date(raw)
            except (TypeError, ValueError):
                errors.append(f"{path.name}: {key}[{i}] has a bad date {raw!r} (use YYYY-MM-DD)")
                continue
            if d.weekday() >= 5:
                warnings.append(f"{path.name}: {key} {d} is a weekend day; list the OBSERVED weekday instead")
    if not errors:
        table = parse_table(data)
        if table:
            last = max(table)
            if (last - date.today()).days < 60:
                warnings.append(f"{path.name}: holidays run out on {last}; add next year's dates")
    return errors, warnings


@lru_cache(maxsize=4)
def _load(path_str: str) -> dict[date, str]:
    path = Path(path_str)
    if not path.exists():
        return {}
    return parse_table(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def holidays(path: Optional[Path] = None) -> dict[date, str]:
    return _load(str(path or HOLIDAYS_FILE))


def reload() -> None:
    _load.cache_clear()


def is_business_day(d: date, hol: Optional[Iterable[date]] = None) -> bool:
    hol = holidays() if hol is None else hol
    return d.weekday() < 5 and d not in hol


def add_business_days(d: date, n: int, hol: Optional[Iterable[date]] = None) -> date:
    """The n-th business day after `d` (n >= 0; n = 0 returns d unchanged)."""
    hol = set(holidays() if hol is None else hol)
    cur, left = d, n
    while left > 0:
        cur += timedelta(days=1)
        if is_business_day(cur, hol):
            left -= 1
    return cur


def window_end(today: date, n: int = 3, hol: Optional[Iterable[date]] = None) -> date:
    """Last calendar day of "today or within the next n business days"."""
    return add_business_days(today, n, hol)


def in_window(when: date, today: date, n: int = 3, hol: Optional[Iterable[date]] = None) -> bool:
    return today <= when <= window_end(today, n, hol)


def business_days_until(when: date, today: date, hol: Optional[Iterable[date]] = None) -> int:
    """Business days from today to `when` (0 = today or before the next business day)."""
    hol = set(holidays() if hol is None else hol)
    if when <= today:
        return 0
    n, cur = 0, today
    while cur < when:
        cur += timedelta(days=1)
        if is_business_day(cur, hol):
            n += 1
    return n
