"""Georgia Procurement Registry (GPR): open bid events of the State of Georgia,
its agencies (Team Georgia Marketplace, "jag") and local governments - cities,
counties, school districts ("gpr20"). Public site, no login and no API key.

This module only talks to the site and parses what it returns:

  GprClient.list_open()      the DataTables JSON behind the event search, paged
  GprClient.detail(...)      the server-rendered event page (HTML)
  parse_listing_row(row)     one listing row -> plain dict
  parse_detail(html)         event page -> description, NIGP codes, conference,
                             attachments, buyer, external portal links

Gotchas (from running this by hand for months):
  * Both calls need the JSESSIONID cookie the home page sets. Without it the
    search returns nothing and detail pages come back empty, so the client
    seeds the session first and re-seeds once when a page looks empty.
  * GPR times are Eastern ("Dec 01, 2026 @ 08:00 AM"); they are stored in UTC.
  * Many packages live on Bonfire/Euna, BidNet, OpenGov or GA@Works with no GPR
    attachments. We only record those links. We never register or log in.

The daily job (scanner.gpr_run) stores events, decides fit, and alerts.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import httpx

BASE_URL = "https://ssl.doas.state.ga.us/gpr/"
SEARCH_URL = BASE_URL + "eventSearch"
DETAIL_URL = BASE_URL + "eventDetails"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
PAGE_SIZE = 100
PAUSE_SECONDS = 0.25          # between requests; be polite to DOAS
RETRIES = 3
MAX_PAGES = 30                # ~550 open events = 6 pages; a runaway guard
ET = ZoneInfo("America/New_York")

# DataTables column definitions the site's own page sends.
COLUMNS = ["", "esourceNumber", "title", "agencyName", "postingDate", "closingDate", "", "status"]
NOT_ORDERABLE = {0, 6, 7}

# External bid portals seen on GPR events. Only recorded, never logged into.
PORTALS = (
    ("bonfire", re.compile(r"bonfirehub\.com|gobonfire\.com", re.I)),
    ("euna", re.compile(r"eunasolutions\.com|euna\.com|procurenow", re.I)),
    ("bidnet", re.compile(r"bidnetdirect\.com|bidnet\.com", re.I)),
    ("ga@works", re.compile(r"bids\.sciquest\.com|jaggaer|gaworks", re.I)),
    ("opengov", re.compile(r"procurement\.opengov\.com", re.I)),
    ("demandstar", re.compile(r"demandstar\.com", re.I)),
    ("vendorregistry", re.compile(r"vendorregistry\.com|vrapp", re.I)),
    ("periscope", re.compile(r"periscopeholdings|bidsync", re.I)),
)
IGNORE_LINK = re.compile(r"doas\.ga\.gov|service\.doas|ssl\.doas\.state\.ga\.us|zoom\.us|teams\.microsoft|"
                         r"webex\.com|meet\.google", re.I)


def display_url(esource_number: str, source_id: str) -> str:
    return (f"{DETAIL_URL}?eSourceNumber={esource_number}"
            f"&sourceSystemType={source_id or 'gpr20'}")


def listing_form(start: int, first: bool, length: Optional[int] = None) -> dict[str, str]:
    length = length or PAGE_SIZE
    form = {
        "draw": "1", "start": str(start), "length": str(length),
        "responseType": "ALL", "eventStatus": "OPEN", "eventIdTitle": "", "govType": "ALL",
        "govEntity": "", "catType": "ALL", "eventProcessType": "ALL", "dateRangeType": "",
        "rangeStartDate": "", "rangeEndDate": "", "isReset": "false", "persisted": "false",
        "refreshSearchData": "true" if first else "false",
        "order[0][column]": "5", "order[0][dir]": "asc",
        "search[value]": "", "search[regex]": "false",
    }
    for i, name in enumerate(COLUMNS):
        form[f"columns[{i}][data]"] = name
        form[f"columns[{i}][name]"] = name
        form[f"columns[{i}][searchable]"] = "true"
        form[f"columns[{i}][orderable]"] = "false" if i in NOT_ORDERABLE else "true"
        form[f"columns[{i}][search][value]"] = ""
        form[f"columns[{i}][search][regex]"] = "false"
    return form


class GprError(RuntimeError):
    pass


def _default_client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True,
                        timeout=httpx.Timeout(45, connect=20))


class GprClient:
    """Cookie-seeded session against the public GPR site."""

    def __init__(self, client: Optional[httpx.Client] = None, pause: float = PAUSE_SECONDS,
                 sleep: Callable[[float], None] = time.sleep):
        self.client = client or _default_client()
        self.pause = pause
        self.sleep = sleep
        self.seeded = False
        self.calls: dict[str, int] = {"seed": 0, "listing": 0, "detail": 0, "attachment": 0}
        self.failures: dict[str, int] = {"seed": 0, "listing": 0, "detail": 0, "attachment": 0}
        self._last = 0.0

    # -- plumbing ---------------------------------------------------------
    def _wait(self) -> None:
        if self.pause:
            gap = time.monotonic() - self._last
            if gap < self.pause:
                self.sleep(self.pause - gap)
        self._last = time.monotonic()

    def _request(self, kind: str, method: str, url: str, **kw) -> httpx.Response:
        err: Exception | None = None
        for attempt in range(RETRIES):
            self._wait()
            self.calls[kind] = self.calls.get(kind, 0) + 1
            try:
                resp = self.client.request(method, url, **kw)
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise GprError(f"HTTP {resp.status_code}")
                if resp.status_code >= 400:
                    self.failures[kind] = self.failures.get(kind, 0) + 1
                    raise GprError(f"{kind}: HTTP {resp.status_code}")
                return resp
            except (httpx.HTTPError, GprError) as e:
                err = e
                if isinstance(e, GprError) and "HTTP 4" in str(e) and "429" not in str(e):
                    break
                if attempt < RETRIES - 1:
                    self.sleep(1.5 * (attempt + 1))
        self.failures[kind] = self.failures.get(kind, 0) + 1
        raise GprError(f"{kind} failed after retries: {err}")

    def seed(self) -> None:
        self._request("seed", "GET", BASE_URL)
        self.seeded = True

    # -- listing ------------------------------------------------------------
    def listing_page(self, start: int, first: bool) -> dict:
        if not self.seeded:
            self.seed()
        resp = self._request("listing", "POST", SEARCH_URL, data=listing_form(start, first), headers={
            "X-Requested-With": "XMLHttpRequest", "Referer": BASE_URL,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "application/json, text/javascript, */*; q=0.01"})
        try:
            return resp.json()
        except ValueError as e:
            raise GprError(f"listing: not JSON ({resp.headers.get('content-type')})") from e

    def list_open(self) -> tuple[list[dict], dict]:
        """Every open event. Returns (raw rows, info with recordsTotal/pages)."""
        rows: list[dict] = []
        total: Optional[int] = None
        start, pages, reseeded = 0, 0, False
        while pages < MAX_PAGES:
            page = self.listing_page(start, first=start == 0)
            pages += 1
            data = page.get("data") or []
            total = int(page.get("recordsTotal") or 0)
            if not data and start == 0 and not reseeded:
                # an expired / missing session returns an empty table
                reseeded = True
                self.seed()
                pages -= 1
                continue
            rows.extend(data)
            start += len(data) if len(data) < PAGE_SIZE else PAGE_SIZE
            if not data or start >= total:
                break
        # The same event can appear on two pages when the list shifts mid-paging.
        seen: dict[str, dict] = {}
        for r in rows:
            key = str(r.get("esourceNumber") or "").strip()
            if key:
                seen[key] = r
        info = {"records_total": total, "rows": len(rows), "unique": len(seen), "pages": pages,
                "complete": total is not None and len(seen) >= total}
        return list(seen.values()), info

    # -- detail ---------------------------------------------------------------
    def detail(self, esource_number: str, source_id: str) -> str:
        if not self.seeded:
            self.seed()
        params = {"eSourceNumber": esource_number, "sourceSystemType": source_id or "gpr20"}
        for attempt in range(2):
            resp = self._request("detail", "GET", DETAIL_URL, params=params, headers={"Referer": BASE_URL})
            text = resp.text
            if looks_like_detail(text):
                return text
            if attempt == 0:      # empty page: session lost; seed again and retry once
                self.seed()
        self.failures["detail"] = self.failures.get("detail", 0) + 1
        raise GprError(f"detail {esource_number}: empty page (no event fields)")

    def attachment(self, url: str, max_bytes: int) -> tuple[bytes, str]:
        """(bytes, filename) of a GPR attachment; stops reading after max_bytes."""
        if not self.seeded:
            self.seed()
        self._wait()
        self.calls["attachment"] += 1
        try:
            with self.client.stream("GET", urljoin(BASE_URL, url), headers={"Referer": BASE_URL}) as resp:
                if resp.status_code >= 400:
                    raise GprError(f"attachment HTTP {resp.status_code}")
                cd = resp.headers.get("content-disposition", "")
                m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd, re.I)
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise GprError(f"attachment larger than {max_bytes // 1_000_000} MB, skipped")
                return bytes(buf), (m.group(1) if m else "")
        except (httpx.HTTPError, GprError) as e:
            self.failures["attachment"] += 1
            raise GprError(str(e)) from e


# ---------------------------------------------------------------- parsing ---

_ET_FORMATS = ("%b %d, %Y @ %I:%M %p", "%b %d, %Y %I:%M %p", "%m/%d/%Y %I:%M %p", "%b %d, %Y")


def parse_et(s: Optional[str]) -> Optional[datetime]:
    """'Dec 01, 2026 @ 08:00 AM' (Eastern) -> aware UTC datetime. None if unparseable."""
    if not s:
        return None
    s = re.sub(r"\s+", " ", str(s)).strip().replace("a.m.", "AM").replace("p.m.", "PM")
    s = re.sub(r"\b(E[SD]?T|ET)\b", "", s).strip()
    for fmt in _ET_FORMATS:
        try:
            local = datetime.strptime(s, fmt)
        except ValueError:
            continue
        return local.replace(tzinfo=ET).astimezone(timezone.utc)
    return None


def _date_only(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        d = datetime.strptime(str(s)[:10], "%Y-%m-%d")
    except ValueError:
        return None
    return d.replace(hour=12, tzinfo=ET).astimezone(timezone.utc)


def payload_hash(row: dict) -> str:
    """Hash of the listing fields that matter; `endingIn` changes every minute."""
    keep = {k: row.get(k) for k in ("esourceNumber", "title", "agencyName", "closingDateStr", "postingDateStr",
                                    "status", "governmentType", "bidProcessType", "soleSource",
                                    "electronicBid")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True, default=str).encode()).hexdigest()


def parse_listing_row(row: dict) -> dict:
    esource = str(row.get("esourceNumber") or "").strip()
    source = str(row.get("sourceId") or row.get("eSourceId") or "gpr20").strip() or "gpr20"
    closing = parse_et(row.get("closingDateStr")) or _date_only(row.get("closingDate"))
    posting = parse_et(row.get("postingDateStr")) or _date_only(row.get("postingDate"))
    return {
        "esource_number": esource,
        "source_id": source,
        "title": (row.get("title") or "").strip(),
        "agency_code": str(row.get("agencyCode") or "").strip() or None,
        "agency_name": (row.get("agencyName") or "").strip() or None,
        "government_type": (row.get("governmentType") or "").strip() or None,
        "bid_process_type": (row.get("bidProcessType") or "").strip() or None,
        "status": (row.get("status") or "").strip() or None,
        "posting_at": posting,
        "closing_at": closing,
        "closing_str": (row.get("closingDateStr") or "").strip() or None,
        "sole_source": bool(row.get("soleSource")),
        "electronic_bid": bool(row.get("electronicBid")),
        "url": display_url(esource, source),
        "payload_hash": payload_hash(row),
    }


def looks_like_detail(text: str) -> bool:
    return bool(text) and "data-header" in text and ("Event ID" in text or "pane-eventDetails" in text)


def _clean(s: str) -> str:
    s = s.replace("\xa0", " ").replace("�", "")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def _portal(url: str) -> Optional[str]:
    for name, rx in PORTALS:
        if rx.search(url):
            return name
    return None


def parse_detail(html_text: str) -> dict:
    """Everything the listing lacks, from the server-rendered event page."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    details = soup.find(id="pane-eventDetails") or soup
    offerors = soup.find(id="pane-Offerors")

    def fields(scope) -> dict[str, str]:
        out: dict[str, str] = {}
        if scope is None:
            return out
        for el in scope.select("[data-header]"):
            key = el.get("data-header", "").strip().rstrip(":").strip()
            if key and key not in out:
                out[key] = _clean(el.get_text(" ", strip=True))
        return out

    ev = fields(details)
    conf = fields(offerors)
    agency_site = None
    site_el = details.select_one("[data-header^='Agency Site'] a[href]") if details is not soup else None
    if site_el is None:
        site_el = soup.select_one("[data-header^='Agency Site'] a[href]")
    if site_el is not None:
        agency_site = site_el["href"].strip() or None

    # Description: the paragraph under "Description"; fall back to the text
    # between the "Description" and "NIGP Codes"/"Buyer" headings.
    desc_el = details.select_one("p.description") if details is not soup else soup.select_one("p.description")
    if desc_el is not None:
        description = _clean(desc_el.get_text("\n", strip=True))
    else:
        text = _clean(details.get_text("\n", strip=True))
        m = re.search(r"\nDescription\n(.*?)(?:\nNIGP Codes\n|\nBuyer Contact:|\Z)", text, re.S)
        description = m.group(1).strip() if m else ""

    nigp: list[dict] = []
    table = soup.find(id="nigp")
    if table is not None:
        for tr in table.select("tbody tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if tds and re.fullmatch(r"\d{3,7}", tds[0] or ""):
                nigp.append({"code": tds[0], "description": _clean(tds[1]) if len(tds) > 1 else ""})

    attachments: list[dict] = []
    seen_att: set[str] = set()
    for a in soup.select("a[href*='downloadAttachment']"):
        href = a["href"].strip()
        m = re.search(r"attachmentId=(\d+)", href)
        aid = m.group(1) if m else href
        if aid in seen_att:
            continue
        seen_att.add(aid)
        attachments.append({"id": aid, "name": _clean(a.get_text(" ", strip=True)) or aid,
                            "url": urljoin(BASE_URL, href)})

    buyer: dict[str, Optional[str]] = {"name": None, "email": None, "phone": None}
    for h in soup.find_all(["h3", "h4", "b", "strong"]):
        if "buyer contact" in h.get_text(" ", strip=True).lower():
            p = h.find_next_sibling(["p", "div"])
            if p is not None:
                mail = p.select_one("a[href^='mailto:']")
                if mail is not None:
                    buyer["email"] = mail["href"][7:].strip() or None
                text = _clean(p.get_text(" ", strip=True))
                if buyer["email"]:
                    before, _, after = text.partition(buyer["email"])
                else:
                    before, after = text, ""
                buyer["name"] = re.sub(r"\s+", " ", before).strip() or None
                ph = re.search(r"\+?\d[\d\s().-]{8,}\d", after or text)
                buyer["phone"] = ph.group(0).strip() if ph else None
            break

    agency_heading = details.find("h4") if details is not soup else None
    agency = _clean(agency_heading.get_text(" ", strip=True)) if agency_heading else None
    if agency:
        agency = re.sub(r"^\d+\s*", "", agency).strip() or None

    comments = None
    if offerors is not None:
        c = offerors.select_one(".description_comment")
        if c is None:
            for h in offerors.find_all(["h3", "h4"]):
                if h.get_text(strip=True).lower().startswith("comment"):
                    c = h.find_next_sibling(["p", "div"])
                    break
        if c is not None:
            comments = _clean(c.get_text("\n", strip=True)) or None

    links: list[dict] = []
    seen_links: set[str] = set()
    for a in soup.select("a[href]"):
        href = a["href"].strip()
        if not href.lower().startswith("http") or IGNORE_LINK.search(href):
            continue
        key = href.rstrip("/ ")
        if key in seen_links:
            continue
        seen_links.add(key)
        links.append({"url": href, "text": _clean(a.get_text(" ", strip=True))[:120],
                      "portal": _portal(href)})
    # Portal links named in the description text (no <a>), e.g. "submit on Bonfire".
    for m in re.finditer(r"https?://[^\s<>\"')]+", description or ""):
        href = m.group(0).rstrip(".,;")
        if href.rstrip("/") not in seen_links and not IGNORE_LINK.search(href):
            seen_links.add(href.rstrip("/"))
            links.append({"url": href, "text": "in description", "portal": _portal(href)})

    portal_link = next((lk for lk in links if lk["portal"]), None)
    attendance = conf.get("Conference Attendance") or None
    conf_raw = conf.get("Conference Date/Time") or None
    conference = None
    if attendance or conf_raw:
        address = ", ".join(x for x in (conf.get("Street"), conf.get("City"),
                                        " ".join(y for y in (conf.get("State"), conf.get("Zip Code")) if y))
                            if x)
        at = parse_et(conf_raw)
        conference = {
            "attendance": attendance,
            "mandatory": bool(attendance and attendance.strip().lower().startswith("mandatory")),
            "at": at.isoformat() if at else None,
            "raw": conf_raw,
            "location": conf.get("Location") or None,
            "address": address or None,
            "comments": comments,
        }

    return {
        "fields": ev,
        "event_id": ev.get("Event ID"),
        "event_type": ev.get("Event Type"),
        "event_status": ev.get("Event Status"),
        "purchase_type": ev.get("Purchase Type"),
        "category_type": ev.get("Category Type"),
        "government_type": ev.get("Government Type"),
        "fiscal_year": ev.get("Fiscal Year"),
        "agency_site": agency_site,
        "agency": agency,
        "description": description,
        "nigp": nigp,
        "attachments": attachments,
        "buyer": buyer,
        "conference": conference,
        "links": links,
        "external_url": (portal_link or {}).get("url") or (agency_site if agency_site and
                                                            not IGNORE_LINK.search(agency_site) else None),
        "portal": (portal_link or {}).get("portal"),
    }


def detail_hash(d: dict) -> str:
    """What counts as a change to a tracked event (not the buyer's phone format)."""
    keep = {
        "status": d.get("event_status"),
        "description": d.get("description"),
        "conference": d.get("conference"),
        "attachments": sorted((a.get("id"), a.get("name")) for a in d.get("attachments") or []),
        "external_url": d.get("external_url"),
        "category": d.get("category_type"),
    }
    return hashlib.sha256(json.dumps(keep, sort_keys=True, default=str).encode()).hexdigest()


def diff_details(old: dict | None, new: dict, old_closing: Optional[datetime] = None,
                 new_closing: Optional[datetime] = None) -> list[str]:
    """Plain-English changes between two parsed detail pages (+ closing time)."""
    changes: list[str] = []
    if old_closing and new_closing and old_closing != new_closing:
        changes.append(f"Due date changed: {fmt_et(old_closing)} -> {fmt_et(new_closing)}")
    if not old:
        return changes
    oc, nc = old.get("conference") or {}, new.get("conference") or {}
    if (oc.get("attendance") or None) != (nc.get("attendance") or None):
        changes.append(f"Conference attendance: {oc.get('attendance') or 'none'} -> {nc.get('attendance') or 'none'}")
    if (oc.get("at") or None) != (nc.get("at") or None):
        changes.append(f"Conference date/time: {oc.get('raw') or 'none'} -> {nc.get('raw') or 'none'}")
    if (oc.get("location"), oc.get("address")) != (nc.get("location"), nc.get("address")) and (oc or nc):
        changes.append("Conference location changed: "
                       f"{', '.join(x for x in (nc.get('location'), nc.get('address')) if x) or 'none'}")
    if (oc.get("comments") or "") != (nc.get("comments") or "") and nc.get("comments"):
        changes.append("Conference comments changed")
    old_att = {a.get("id"): a.get("name") for a in old.get("attachments") or []}
    new_att = {a.get("id"): a.get("name") for a in new.get("attachments") or []}
    for aid in new_att.keys() - old_att.keys():
        changes.append(f"New attachment: {new_att[aid]}")
    for aid in old_att.keys() - new_att.keys():
        changes.append(f"Attachment removed: {old_att[aid]}")
    if (old.get("description") or "") != (new.get("description") or ""):
        changes.append("Description changed")
    if (old.get("event_status") or "") != (new.get("event_status") or ""):
        changes.append(f"Status: {old.get('event_status')} -> {new.get('event_status')}")
    if (old.get("external_url") or "") != (new.get("external_url") or "") and new.get("external_url"):
        changes.append(f"Portal link: {new.get('external_url')}")
    return changes


def fmt_et(dt: Optional[datetime], with_time: bool = True) -> str:
    if dt is None:
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(ET)
    day = f"{local:%a %b} {local.day}, {local:%Y}"
    if not with_time:
        return day
    return f"{day} {local.hour % 12 or 12}:{local:%M} {local:%p} ET"


def as_jsonable(d: Any) -> Any:
    return json.loads(json.dumps(d, default=str))
