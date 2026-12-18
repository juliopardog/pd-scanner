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
            if len(values) == len(headers) and values != headers:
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
                    response_deadline=_deadline(get(self.closing, "dueDate", "closingDate", "deadline",
                                                    "responseDeadline", "bidOpeningDate"), self.state))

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
        try:
            return self.parse_listing(response.text)
        except ValueError:
            # Power Pages and other client-rendered searches may serve only a shell.
            browser = shutil.which("chromium") or shutil.which("google-chrome")
            if (not browser or "<script" not in response.text.lower()
                    or re.search("captcha|not a robot|access denied", response.text, re.I)):
                raise
            with tempfile.TemporaryDirectory() as profile:
                dom = subprocess.run([browser, "--headless", "--disable-background-networking",
                                      f"--user-data-dir={profile}", f"--user-agent={AGENT}",
                                      "--virtual-time-budget=15000", "--dump-dom", self.url],
                                     capture_output=True, text=True, timeout=40, check=True)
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
