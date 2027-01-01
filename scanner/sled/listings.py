"""Read the public results page only. Never follow agency-provided detail links."""
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ..portal_email import _deadline, _url

AGENT = "PardoDigital/1.0 (public procurement listing reader)"


class ListingUnavailable(ValueError):
    """Only fixed, operator-facing messages. Never include external text or URLs."""


def _blocked(body, nc=False):
    # NC includes this Power Pages library even on public pages without a challenge.
    # Ignore just the empty script import, keeping every other signal intact.
    if nc and "/xrm-adx/js/radcaptcha.js" in body:
        soup = BeautifulSoup(body, "html.parser")
        for script in soup.find_all("script", src="/xrm-adx/js/radcaptcha.js"):
            if not script.get_text(strip=True) and set(script.attrs) <= {"src", "type"}:
                script.decompose()
        body = str(soup)
    return bool(re.search("captcha|not a robot|access denied", body, re.I))


def _browser(source):
    """Path of the browser that renders a scripted page, or None."""
    names = ["chromium", "google-chrome"]
    if source == "nc_evp":
        # Current full Chromium and Chrome hang on --dump-dom; the headless shell still
        # supports it. It is in the worker image for NC only, so the other states
        # behave there as they did before it was installed.
        names.insert(0, "chromium-headless-shell")
    return next(filter(None, map(shutil.which, names)), None)


def key(value):
    return re.sub("[^a-z0-9]", "", value.lower().replace("#", "number"))


def table_rows(body):
    soup = BeautifulSoup(body, "html.parser")
    for table in soup.select("table, [role=grid]"):
        headers = []
        for tr in table.select("tr, [role=row]"):
            if tr.find_parent(lambda tag: tag.name == "table" or tag.get("role") == "grid") is not table:
                continue
            cells = tr.select("th, td, [role=columnheader], [role=gridcell]")
            values = [c.get_text(" ", strip=True) for c in cells]
            if not cells or tr.find("table"):
                continue
            if not headers or tr.select_one("th[scope=col], [role=columnheader]"):
                headers = [re.sub(r"(?i)\s+(?:sort|sorted) .*$", "", v) for v in values]
                continue
            # PA also uses one-column tables for help text and search controls.
            # A listing always needs two distinct fields (number and title).
            if len(headers) >= 2 and len(values) == len(headers) and values != headers:
                row = dict(zip(headers, values))
                anchor = tr.select_one("a[href]")
                if anchor:
                    row["url"] = anchor["href"]
                yield row


def json_rows(data):
    while isinstance(data, dict):
        data = next((data[k] for k in ("results", "items", "data", "value", "bids",
                                       "advertisements", "solicitations", "opportunities", "content")
                     if k in data), None)
    return data if isinstance(data, list) else []


@dataclass(frozen=True)
class BaseSledScraper:
    source: str
    url: str
    number: str
    title: str
    closing: str

    @property
    def state(self):
        return self.source[:2].upper()

    def normalize_record(self, record):
        fields = {key(k): v for k, v in record.items()}

        def get(*names):
            for name in names:
                value = fields.get(key(name))
                if isinstance(value, (str, int)) and str(value).strip():
                    return str(value).replace("\x00", "").strip()

        sol = get(self.number, "solicitationNumber", "solicitationId", "bidNumber", "referenceNumber",
                  "advertisementNumber", "opportunityId", "number", "bidId", "solicitationNo",
                  "solicitationCode", "opportunityNumber", "advertisementNo", "bidNo")
        title = get(self.title, "title", "solicitationTitle", "bidTitle", "opportunityTitle", "subject",
                    "solicitationTitleDescription", "advertisementName")
        closing = get(self.closing, "dueDate", "closingDate", "deadline", "responseDeadline", "bidOpeningDate")
        if self.source == "nc_evp":
            title = title or get("Project Title")
            closing = closing or get("Opening Date")
        if not sol or not title or len(sol) > 128:
            return None
        href = get("url", "link", "detailUrl")
        try:
            link = _url(urljoin(self.url, href)) if href and not href.startswith("#") else None
        except ValueError:
            link = None
        codes = fields.get("nigp") or fields.get("nigpcodes") or fields.get("nigpcode") or []
        return dict(solicitation_number=sol, title=title, link=link,
                    department=(get("agency", "agencyName", "department", "departmentName",
                                    "issuingAgency", "buyer", "organization", "entity") or "")[:255] or None,
                    description=get("description", "summary", "bidDescription"),
                    nigp=codes if isinstance(codes, list) else re.split("[,;]", str(codes)),
                    status=get("status", "solicitationStatus"),
                    posted_at=_deadline(get("postedDate", "postedAt", "solicitationStartDate"), self.state),
                    response_deadline=_deadline(closing, self.state))

    def parse_listing(self, body):
        rows = json_rows(json.loads(body)) if body.lstrip().startswith(("[", "{")) else table_rows(body)
        records = [self.normalize_record(r) for r in rows if isinstance(r, dict)]
        if not any(records):
            raise ValueError("No recognizable public listings")
        return records

    def fetch_listings(self):
        response = httpx.get(self.url, timeout=25, follow_redirects=True, headers={
            "User-Agent": AGENT, "Accept": "text/html, application/json"})
        response.raise_for_status()
        if (self.source == "fl_vip" and response.url.host == "www.dms.myflorida.com"
                and response.url.path.rstrip("/").endswith("/mfmp_service_updates_agency_customers")):
            raise ListingUnavailable("Florida redirected bid search to its service updates page")
        nc = self.source == "nc_evp" and response.url.host == "evp.nc.gov"
        scripted = "<script" in response.text.lower()
        if scripted and _blocked(response.text, nc):
            raise ListingUnavailable("Public listing blocked")
        try:
            return self.parse_listing(response.text)
        except ValueError:
            # Power Pages and other client-rendered searches may serve only a shell.
            if not scripted:
                raise
            browser = _browser(self.source)
            if not browser:
                raise ListingUnavailable("No listings found and no browser available to load the page") from None
            with tempfile.TemporaryDirectory() as profile:
                # Docker gives /dev/shm only 64 MB, so shared memory goes to /tmp instead.
                dom = subprocess.run([browser, "--headless", "--disable-background-networking",
                                      "--disable-dev-shm-usage",
                                      f"--user-data-dir={profile}", f"--user-agent={AGENT}",
                                      "--virtual-time-budget=15000", "--dump-dom", self.url],
                                     capture_output=True, text=True, timeout=40, check=True)
            if _blocked(dom.stdout, nc):
                raise ListingUnavailable("Public listing blocked")
            return self.parse_listing(dom.stdout)


SCRAPERS = {s.state: s for s in (
    BaseSledScraper("nc_evp", "https://evp.nc.gov/solicitations/",
                    "Solicitation #", "Solicitation Name", "Bid Opening Date"),
    BaseSledScraper("fl_vip", "https://vendor.myfloridamarketplace.com/search/bids",
                    "Advertisement ID", "Advertisement Title", "End Date"),
    BaseSledScraper("pa_emarketplace", "https://www.emarketplace.state.pa.us/Search.aspx",
                    "Solicitation #", "Solicitation Title", "Solicitation Due Date"),
    BaseSledScraper("va_eva", "https://mvendor.cgieva.com/Vendor/public/AllOpportunities.jsp",
                    "Solicitation", "Title", "Closing Date & Time"),
)}
