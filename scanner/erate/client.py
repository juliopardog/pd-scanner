"""Read USAC Open Data (Socrata) datasets. GET only, no login.

Two datasets, both refreshed daily by USAC:

- Services Requested (39tn-hjzv): one row per Form 470 line item.
- Basic Information (jp7a-89nd): one row per Form 470 version (an amended form has two).

We ask for the Category 2 line items of one funding year first, then read the
Basic Information rows for just those application numbers. Intake (intake.py) asks
for both datasets by application number only. USAC_APP_TOKEN is
optional; without it Socrata applies a lower shared rate limit.
"""
from __future__ import annotations

import os
import re
from typing import Iterable, Iterator, Optional

import httpx

BASE = "https://opendata.usac.org/resource/"
SERVICES_URL = BASE + "39tn-hjzv.json"
BASIC_URL = BASE + "jp7a-89nd.json"
AGENT = "PardoDigital/1.0 (public E-Rate Form 470 reader)"
PAGE = 5000
MAX_PAGES = 40          # 200,000 rows: far above one year of Category 2 line items
BATCH = 200             # application numbers per request

_YEAR = re.compile(r"^\d{4}$")
_STATE = re.compile(r"^[A-Z]{2}$")
_APP = re.compile(r"^[A-Za-z0-9-]{1,32}$")


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class UsacClient:
    """Paged Socrata reader. Pass `http=` (an httpx.Client) to stub it in tests."""

    def __init__(self, http: Optional[httpx.Client] = None, app_token: Optional[str] = None,
                 timeout: float = 45.0):
        token = app_token if app_token is not None else os.getenv("USAC_APP_TOKEN", "").strip()
        headers = {"User-Agent": AGENT, "Accept": "application/json"}
        if token:
            headers["X-App-Token"] = token
        self.http = http or httpx.Client(timeout=timeout, follow_redirects=True)
        self.headers = headers

    def _pages(self, url: str, where: str) -> Iterator[dict]:
        for page in range(MAX_PAGES):
            response = self.http.get(url, headers=self.headers, params={
                "$where": where, "$order": ":id", "$limit": PAGE, "$offset": page * PAGE})
            response.raise_for_status()
            rows = response.json()
            if not isinstance(rows, list):
                raise ValueError("USAC returned something other than a list of rows")
            yield from (r for r in rows if isinstance(r, dict))
            if len(rows) < PAGE:
                return
        raise ValueError(f"More than {MAX_PAGES * PAGE} rows; narrow the query")

    def services(self, funding_year: str) -> list[dict]:
        """Category 2 line items for one funding year (filtered again in filters.py)."""
        if not _YEAR.match(funding_year):
            raise ValueError("funding year must be four digits, e.g. 2027")
        where = f"funding_year={_quote(funding_year)} AND service_category={_quote('Category 2')}"
        return list(self._pages(SERVICES_URL, where))

    def _by_application(self, url: str, application_numbers: Iterable[str],
                        funding_year: Optional[str], extra: str = "") -> list[dict]:
        if funding_year and not _YEAR.match(funding_year):
            raise ValueError("funding year must be four digits, e.g. 2027")
        year = f"funding_year={_quote(funding_year)} AND " if funding_year else ""
        numbers = sorted({n for n in application_numbers if _APP.match(n or "")})
        rows: list[dict] = []
        for start in range(0, len(numbers), BATCH):
            chunk = ", ".join(_quote(n) for n in numbers[start:start + BATCH])
            rows.extend(self._pages(url, f"{year}application_number in ({chunk}){extra}"))
        return rows

    def basic_info(self, application_numbers: Iterable[str], funding_year: Optional[str] = None,
                   state: Optional[str] = None) -> list[dict]:
        """Basic Information rows for these Form 470s (optionally one year, one billed-entity state)."""
        if state and not _STATE.match(state):
            raise ValueError("state must be a two-letter code, e.g. GA")
        extra = f" AND billed_entity_state={_quote(state)}" if state else ""
        return self._by_application(BASIC_URL, application_numbers, funding_year, extra)

    def services_for(self, application_numbers: Iterable[str],
                     funding_year: Optional[str] = None) -> list[dict]:
        """Every Services Requested row, any category, for these Form 470s."""
        return self._by_application(SERVICES_URL, application_numbers, funding_year)
