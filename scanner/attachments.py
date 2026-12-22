"""Download SAM.gov and GPR attachments of promising leads and pre-parse their PDFs for traps.

`python -m scanner fetch-attachments` (and POST /api/attachments/fetch):

1. picks leads: one --notice-id, or SAM.gov / GPR leads filtered by best score,
   current status and "still open" (--active-only), up to --limit: leads no
   run has looked at yet first (best score first), then those looked at
   longest ago (`opportunities.pdf_checked_at`), so successive runs move
   through every matching lead;
2. finds each lead's attachment URLs from what is already stored:
   SAM.gov: `notice_documents` (resource list read by scanner.documents) and a
   raw SAM payload when one is stored; if none, SAM.gov's public resources
   endpoint (keyless: it does not use the shared API key quota).
   GPR: `gpr_events.attachments` of the event behind a `gpr-...` board lead;
3. downloads each file under SCANNER_ATTACHMENTS_DIR with strict guards
   (http/https only, every host and redirect resolved and refused when private,
   loopback, link-local, metadata ...; each socket is pinned to an address
   validated at connect time, so DNS rebinding cannot reach a private address;
   size cap on Content-Length and while
   streaming; timeouts; bounded retries; file names that cannot leave the dir);
4. extracts the text (scanner.pdf_traps: pypdf, pdftotext fallback, page and
   character caps) and records trap badges and TD SYNNEX brand tiers per file
   (`lead_attachments`) and aggregated on the lead (`opportunities.pdf_*`).

Idempotent: a (notice, URL) already parsed is not downloaded again unless
--force; a file whose sha256 matches an already-parsed file reuses that parse.
A parse cut short by --max-pages or the character cap is redone (never reused)
when a later run allows more than it read.
One bad file is recorded (`failed`, `skipped_*`) and never stops the batch.
Nothing here deletes, hides or rewrites a lead: only the nullable pdf_* columns
are written. Attachment text is agency text: untrusted data, not instructions.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import logging
import re
import socket
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpcore
import httpx
from sqlalchemy import and_, case, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import pdf_traps
from .config import settings
from .db import (
    as_utc, attachment_sync_runs, engine, feedback, gpr_events, lead_attachments, notice_aliases,
    notice_documents, opportunities, scores, utcnow,
)

log = logging.getLogger(__name__)

RESOURCES_URL = "https://sam.gov/api/prod/opps/v3/opportunities/{notice_id}/resources"
DOWNLOAD_URL = "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{resource_id}/download"
USER_AGENT = "pardo-opportunity-scanner/1.0 (attachment pre-parser)"

STATUSES = ("downloaded", "parsed", "skipped_too_large", "skipped_unsupported", "failed")
SOURCES = ("all", "sam", "gpr")
SAM_SOURCES = ("bulk_csv", "api", "sam")
DEFAULT_LIMIT = 50
MAX_LIMIT = 1000
MAX_ATTACHMENTS_PER_NOTICE = 25
MAX_REDIRECTS = 5
MAX_URL_LENGTH = 2048           # also keeps the (notice_id, source_url) unique index happy on Postgres
RETRIES = 2                      # extra attempts after the first, for timeouts / 429 / 5xx
RETRY_BACKOFF_SECONDS = 1.5
PAUSE_SECONDS = 0.3              # between downloads; be polite
TIME_BUDGET_SECONDS = 15 * 60
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
STORED_TEXT_CHARS = pdf_traps.DEFAULT_MAX_CHARS
RETRY_STATUS = {429, 500, 502, 503, 504}
REDIRECT_STATUS = {301, 302, 303, 307, 308}

# Content types refused before the body is read (unless the name says a supported
# type). Excel and CSV are read since Dec 22: bills of materials and price sheets
# on Georgia and hand-added leads are often spreadsheets.
_UNSUPPORTED_TYPES = ("image/", "video/", "audio/", "application/zip", "application/x-zip",
                      "application/x-rar", "application/x-7z",
                      "application/vnd.openxmlformats-officedocument.presentationml",
                      "application/vnd.ms-powerpoint", "application/msword", "text/html",
                      "application/xhtml", "application/x-msdownload", "application/javascript")
_SUPPORTED_EXT = (".pdf", ".txt", ".docx", ".xlsx", ".xls", ".csv")
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"     # old Office binary (.xls / .doc)


# =============================================================== URL safety ===

class UnsafeURL(ValueError):
    """The URL may not be fetched (scheme, credentials, or a non-public address)."""


BLOCKED_HOSTNAMES = frozenset({
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback", "metadata",
    "metadata.google.internal", "metadata.goog", "instance-data", "instance-data.ec2.internal",
})
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain", ".home.arpa")
# Explicit extras on top of ipaddress' own flags (cloud metadata, CGNAT, benchmarks, docs).
BLOCKED_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15",
    "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
    "::/128", "::1/128", "::ffff:0:0/96", "64:ff9b::/96", "100::/64", "2001:db8::/32", "fc00::/7",
    "fe80::/10", "fec0::/10", "ff00::/8", "fd00:ec2::254/128",
))


def resolve_host(host: str) -> list[str]:
    """Every address the host resolves to (tests replace this)."""
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


def is_public_ip(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return is_public_ip(str(mapped))
    if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved
            or ip.is_unspecified or not ip.is_global):
        return False
    return not any(ip in net for net in BLOCKED_NETWORKS if net.version == ip.version)


def public_addresses(host: str, resolver: Optional[Callable[[str], list[str]]] = None) -> list[str]:
    """The host's addresses, all of them public; raises UnsafeURL otherwise.

    No blocked host names, and every address the host resolves to must be
    public (no private, loopback, link-local, multicast, reserved, unspecified
    or cloud-metadata address). Used by validate_url and again at connect time
    by the pinned network backend, which connects to exactly these addresses.
    """
    host = (host or "").strip().strip("[]").rstrip(".").lower()
    if not host:
        raise UnsafeURL("URL has no host")
    if host in BLOCKED_HOSTNAMES or host.endswith(BLOCKED_SUFFIXES):
        raise UnsafeURL(f"host '{host}' is not allowed")
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal = None
    if literal is not None:
        addrs = [str(literal)]
    else:
        try:
            addrs = list((resolver or resolve_host)(host))
        except (OSError, UnicodeError) as e:
            raise UnsafeURL(f"cannot resolve host '{host}': {type(e).__name__}") from None
        if not addrs:
            raise UnsafeURL(f"host '{host}' did not resolve")
    bad = [a for a in addrs if not is_public_ip(a)]
    if bad:
        raise UnsafeURL(f"host '{host}' resolves to a non-public address ({bad[0]})")
    return addrs


def validate_url(url: str, resolver: Optional[Callable[[str], list[str]]] = None) -> str:
    """Return the URL if it may be fetched, else raise UnsafeURL.

    http/https only, no user:password@, and the host must pass
    public_addresses(). Called again for every redirect hop. This is an early
    check only: the real connection is pinned to addresses validated at
    connect time (PinnedBackend), so a DNS answer that changes between this
    lookup and the connection cannot reach a private address.
    """
    if not isinstance(url, str) or not url.strip():
        raise UnsafeURL("empty URL")
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        raise UnsafeURL(f"URL longer than {MAX_URL_LENGTH} characters")
    if any(c in url for c in "\x00\r\n\t "):
        raise UnsafeURL("URL contains whitespace or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise UnsafeURL(f"malformed URL: {e}") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise UnsafeURL(f"scheme '{parts.scheme or '?'}' not allowed (http/https only)")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UnsafeURL("credentials in URL not allowed")
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise UnsafeURL("URL has no host")
    if port is not None and not (0 < port < 65536):
        raise UnsafeURL("bad port")
    public_addresses(host, resolver)
    return url


class PinnedBackend(httpcore.SyncBackend):
    """httpcore network backend that only ever opens sockets to validated public IPs.

    httpcore calls connect_tcp(host, port) with the URL's host name. We resolve
    it here, once, refuse it unless every address is public, and connect to
    one of those exact addresses. TLS is started afterwards with
    server_hostname=<original host> (httpcore passes it to start_tls
    separately), so SNI and certificate checks still use the real name, and
    the HTTP Host header is unchanged. A DNS-rebinding host therefore cannot
    swap in a private address between validation and connection.
    """

    def connect_tcp(self, host: str, port: int, timeout: Optional[float] = None,
                    local_address: Optional[str] = None, socket_options: Any = None):
        addrs = public_addresses(host)             # raises UnsafeURL: never falls back to the name
        last: Optional[Exception] = None
        for ip in addrs:
            try:
                return super().connect_tcp(ip, port, timeout=timeout, local_address=local_address,
                                           socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last = e
        assert last is not None
        raise last


class PinnedTransport(httpx.HTTPTransport):
    """httpx transport whose connections all go through PinnedBackend. No proxy, no unix socket."""

    def __init__(self, limits: httpx.Limits = httpx.Limits(max_connections=20, max_keepalive_connections=5)) -> None:
        super().__init__(limits=limits, trust_env=False)
        if not isinstance(getattr(self, "_pool", None), httpcore.ConnectionPool):
            # httpx changed its layout: refuse to run unpinned (fail closed).
            raise RuntimeError("cannot pin attachment downloads: unexpected httpx transport layout")
        self._pool.close()
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False), max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections, keepalive_expiry=limits.keepalive_expiry,
            http1=True, http2=False, network_backend=PinnedBackend())


def strip_secrets(url: str) -> str:
    """The URL without api_key / token query parameters (what we store and show)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.query:
        return url
    keep = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in ("api_key", "apikey", "key", "token", "access_token")]
    return urlunsplit(parts._replace(query=urlencode(keep)))


# ======================================================= file names & paths ===

_SAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def safe_filename(name: Optional[str], default: str = "attachment", max_len: int = 120) -> str:
    """One path component: no separators, no '..', no control or odd characters."""
    s = unicodedata.normalize("NFKC", str(name or ""))
    s = "".join(ch for ch in s if ch.isprintable() and ch not in "\x00")
    s = re.split(r"[\\/]", s)[-1]                      # last component only
    s = _SAFE_CHARS.sub("_", s).strip("._-")
    s = re.sub(r"_+", "_", s)
    s = re.sub(r"\.{2,}", ".", s)
    if not s or s in (".", ".."):
        s = default
    if len(s) > max_len:
        stem, dot, ext = s.rpartition(".")
        if dot and 0 < len(ext) <= 8:
            s = stem[: max_len - len(ext) - 1].rstrip("._-") + "." + ext
        else:
            s = s[:max_len]
    return s


def safe_join(base: Path, *parts: str) -> Path:
    """base/part/... with every part sanitized; raises if the result leaves base."""
    root = Path(base).resolve()
    target = root.joinpath(*(safe_filename(p) for p in parts)).resolve()
    if target == root or not target.is_relative_to(root):
        raise UnsafeURL(f"path escapes the attachments directory: {target}")
    return target


def display_filename(name: Optional[str]) -> str:
    """The name as shown (control characters removed, 255 chars max)."""
    s = "".join(ch for ch in str(name or "") if ch.isprintable())
    return s.strip()[:255]


# ================================================================ discovery ===

@dataclass
class Candidate:
    source: str                    # sam | gpr
    url: str
    filename: Optional[str] = None
    size_hint: Optional[int] = None


def _file_like(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return path.endswith(_SUPPORTED_EXT) or "/download" in path or "downloadattachment" in path


def _as_int(v: Any) -> Optional[int]:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def sam_links_from_raw(raw: Any) -> list[Candidate]:
    """Attachment links in a stored SAM.gov payload (search API, detail or resources JSON)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, dict):
        return []
    out: list[Candidate] = []

    def add(url: Any, name: Any = None, size: Any = None) -> None:
        if isinstance(url, str) and url.strip().lower().startswith(("http://", "https://")):
            out.append(Candidate("sam", strip_secrets(url.strip()), display_filename(name) or None, _as_int(size)))

    def from_attachment(a: Any) -> None:
        if isinstance(a, str):
            add(a)
            return
        if not isinstance(a, dict):
            return
        if str(a.get("deletedFlag") or "0") == "1" or a.get("accessLevel") not in (None, "public"):
            return
        name = a.get("name") or a.get("fileName") or a.get("filename") or a.get("description")
        url = a.get("url") or a.get("uri") or a.get("downloadUrl") or a.get("link") or a.get("href")
        if a.get("type") == "link" and not (isinstance(url, str) and _file_like(url)):
            return
        rid = a.get("resourceId") or a.get("attachmentId")
        if (not url or a.get("type") == "file") and rid:
            url = DOWNLOAD_URL.format(resource_id=rid)
        add(url, name, a.get("size"))

    for u in raw.get("resourceLinks") or []:
        add(u)
    for a in raw.get("attachments") or []:
        from_attachment(a)
    for group in ((raw.get("_embedded") or {}).get("opportunityAttachmentList") or []):
        for a in (group or {}).get("attachments") or []:
            from_attachment(a)
    for link in raw.get("links") or []:
        if isinstance(link, dict):
            href, rel = link.get("href") or link.get("url"), str(link.get("rel") or "").lower()
            if isinstance(href, str) and (_file_like(href) or "attachment" in rel or "resource" in rel):
                if "/opportunities/" in href and not _file_like(href):
                    continue      # self / API navigation links
                add(href, link.get("title") or link.get("name"))
    return _dedupe(out)


def _dedupe(cands: Iterable[Candidate]) -> list[Candidate]:
    seen, out = set(), []
    for c in cands:
        if c.url not in seen:
            seen.add(c.url)
            out.append(c)
    return out


def _stored_sam(conn, notice_id: str) -> list[Candidate]:
    out: list[Candidate] = []
    rows = conn.execute(select(notice_documents.c.resource_id, notice_documents.c.name, notice_documents.c.kind,
                               notice_documents.c.size, notice_documents.c.uri)
                        .where(notice_documents.c.notice_id == notice_id)
                        .order_by(notice_documents.c.posted_at.desc(), notice_documents.c.id)).all()
    for r in rows:
        if (r.kind or "file") == "link":
            if r.uri and _file_like(r.uri):
                out.append(Candidate("sam", strip_secrets(r.uri), display_filename(r.name) or None, None))
            continue
        if r.resource_id:
            out.append(Candidate("sam", DOWNLOAD_URL.format(resource_id=r.resource_id),
                                 display_filename(r.name) or None, _as_int(r.size)))
    raw_col = getattr(opportunities.c, "raw_json", None)       # not on main today; used if a later PR adds it
    if raw_col is not None:
        raw = conn.execute(select(raw_col).where(opportunities.c.notice_id == notice_id)).scalar()
        out.extend(sam_links_from_raw(raw))
    return _dedupe(out)


def _remote_sam(client: httpx.Client, sam_id: str) -> list[Candidate]:
    """SAM.gov's public resources list (keyless; counted as a keyless call)."""
    url = validate_url(RESOURCES_URL.format(notice_id=sam_id))
    from .samcalls import KEYLESS, CallCounter
    counter = CallCounter(KEYLESS)
    with counter.call("resources"):
        resp = client.get(url, headers={"Accept": "application/hal+json"}, timeout=TIMEOUT)
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    return sam_links_from_raw(resp.json())


def _gpr_event_for(conn, opp: dict) -> Optional[dict]:
    from .gpr_scraper import normalize_solicitation, notice_id_for
    sol = (opp.get("solicitation_number") or "").strip()
    if sol:
        for r in conn.execute(select(gpr_events).where(func.upper(gpr_events.c.esource_number) == sol.upper())):
            return dict(r._mapping)
    for r in conn.execute(select(gpr_events.c.esource_number)):
        if notice_id_for(r.esource_number) == opp["notice_id"] or normalize_solicitation(r.esource_number) == sol:
            row = conn.execute(select(gpr_events).where(gpr_events.c.esource_number == r.esource_number)).first()
            return dict(row._mapping) if row else None
    return None


def gpr_links_from_event(event: Optional[dict]) -> list[Candidate]:
    """Attachment URLs of a stored GPR event ({attachments: [{id, name, url}], links: [...]})."""
    if not event:
        return []
    from .gpr import BASE_URL
    out: list[Candidate] = []
    atts = event.get("attachments") or []
    if isinstance(atts, str):
        try:
            atts = json.loads(atts)
        except ValueError:
            atts = []
    for a in atts:
        if isinstance(a, dict) and a.get("url"):
            out.append(Candidate("gpr", urljoin(BASE_URL, str(a["url"]).strip()),
                                 display_filename(a.get("name")) or None, None))
    links = event.get("links") or []
    if isinstance(links, list):
        for link in links:
            if isinstance(link, dict) and isinstance(link.get("url"), str) \
                    and urlsplit(link["url"]).path.lower().endswith(_SUPPORTED_EXT):
                out.append(Candidate("gpr", link["url"].strip(), display_filename(link.get("text")) or None, None))
    return _dedupe(out)


def is_gpr(opp: dict) -> bool:
    return (opp.get("source") or "") == "gpr" or str(opp.get("notice_id") or "").startswith("gpr-")


def discover(conn, opp: dict, client: Optional[httpx.Client] = None, remote: bool = True) -> list[Candidate]:
    """Attachment candidates for one lead (stored data first; SAM resources endpoint if none)."""
    if is_gpr(opp):
        return gpr_links_from_event(_gpr_event_for(conn, opp))
    found = _stored_sam(conn, opp["notice_id"])
    if not found and remote and client is not None:
        found = _remote_sam(client, opp.get("sam_notice_id") or opp["notice_id"])
    return found


# ================================================================ download ===

@dataclass
class Fetched:
    status: str                       # ok | skipped_too_large | skipped_unsupported | failed
    data: Optional[bytes] = None
    content_type: Optional[str] = None
    filename: Optional[str] = None
    final_url: Optional[str] = None
    size: Optional[int] = None
    error: Optional[str] = None


class _Retry(Exception):
    pass


def _cd_filename(cd: str) -> Optional[str]:
    m = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)?''([^;]+)", cd or "")
    if m:
        from urllib.parse import unquote
        return unquote(m.group(1).strip().strip('"'))
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd or "", re.I)
    return m.group(1).strip() if m else None


def _ext(name: Optional[str]) -> str:
    m = re.search(r"(\.[A-Za-z0-9]{1,5})\s*$", name or "")
    return m.group(1).lower() if m else ""


def _redact(msg: str) -> str:
    key = settings.sam_api_key
    msg = re.sub(r"(api_key|apikey|token)=[^&\s'\"]+", r"\1=***", msg, flags=re.I)
    return msg.replace(key, "***") if key else msg


def _params_for(url: str) -> Optional[dict]:
    """api.sam.gov download endpoints take the key as a query parameter; nothing else gets it."""
    if settings.sam_api_key and (urlsplit(url).hostname or "").lower() == "api.sam.gov":
        return {"api_key": settings.sam_api_key}
    return None


def _fetch_once(client: httpx.Client, url: str, max_bytes: int, name_hint: Optional[str],
                headers: Optional[dict]) -> Fetched:
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            validate_url(current)
        except UnsafeURL as e:
            return Fetched("failed", final_url=current, error=f"blocked: {e}")
        with client.stream("GET", current, params=_params_for(current), headers=headers,
                           follow_redirects=False, timeout=TIMEOUT) as resp:
            code = resp.status_code
            if code in REDIRECT_STATUS:
                loc = resp.headers.get("location")
                if not loc:
                    return Fetched("failed", final_url=current, error=f"HTTP {code} without Location")
                current = urljoin(current, loc.strip())
                continue
            if code in RETRY_STATUS:
                raise _Retry(f"HTTP {code}")
            if code >= 400:
                return Fetched("failed", final_url=current, error=f"HTTP {code}")
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            cd_name = _cd_filename(resp.headers.get("content-disposition", ""))
            length = _as_int(resp.headers.get("content-length"))
            if length is not None and length > max_bytes:
                return Fetched("skipped_too_large", content_type=ctype, filename=cd_name, final_url=current,
                               size=length, error=f"Content-Length {length} bytes is over the {max_bytes} byte limit")
            names = [n for n in (cd_name, name_hint, urlsplit(current).path) if n]
            if ctype.startswith(_UNSUPPORTED_TYPES) and not any(_ext(n) in _SUPPORTED_EXT for n in names):
                return Fetched("skipped_unsupported", content_type=ctype, filename=cd_name, final_url=current,
                               size=length, error=f"unsupported content type {ctype}")
            buf = bytearray()
            for chunk in resp.iter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return Fetched("skipped_too_large", content_type=ctype, filename=cd_name, final_url=current,
                                   size=len(buf), error=f"download passed the {max_bytes} byte limit; aborted")
            return Fetched("ok", bytes(buf), ctype, cd_name, current, len(buf))
    return Fetched("failed", final_url=current, error=f"more than {MAX_REDIRECTS} redirects")


def fetch(client: httpx.Client, url: str, max_bytes: int, name_hint: Optional[str] = None,
          headers: Optional[dict] = None, retries: Optional[int] = None) -> Fetched:
    """GET one attachment with every guard; never raises."""
    retries = RETRIES if retries is None else retries
    last = "unknown error"
    for attempt in range(retries + 1):
        try:
            return _fetch_once(client, url, max_bytes, name_hint, headers)
        except UnsafeURL as e:          # refused at connect time (PinnedBackend): never retried
            return Fetched("failed", final_url=url, error=_redact(f"blocked: {e}")[:500])
        except _Retry as e:
            last = str(e)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            last = f"{type(e).__name__}: {e}"
        except Exception as e:          # bad URL, decode error ... never crash the batch
            return Fetched("failed", final_url=url, error=_redact(f"{type(e).__name__}: {e}")[:500])
        if attempt < retries and RETRY_BACKOFF_SECONDS:
            time.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
    return Fetched("failed", final_url=url, error=_redact(f"{last} (after {retries + 1} tries)")[:500])


def classify(data: bytes, content_type: Optional[str], filename: Optional[str]) -> Optional[str]:
    """pdf | text | docx | xlsx | xls | csv, from the bytes first (magic), then type and
    name; None = unsupported."""
    head = data[:1024]
    if b"%PDF-" in head:
        return "pdf"
    ext, ct = _ext(filename), (content_type or "").lower()
    if head[:2] == b"PK" and (ext == ".docx" or "wordprocessingml" in ct):
        return "docx"
    if head[:2] == b"PK" and (ext == ".xlsx" or "spreadsheetml" in ct):
        return "xlsx"
    if head[:8] == _OLE_MAGIC and (ext == ".xls" or "ms-excel" in ct):
        return "xls"
    sniff = head.lstrip()[:15].lower()
    if sniff.startswith((b"<!doctype", b"<html", b"<?xml", b"<head", b"<body")):
        return None
    if b"\x00" in data[:4096]:
        return None
    if ct.startswith("text/csv") or ext == ".csv":
        return "csv"
    if ct.startswith("text/plain") or ext == ".txt":
        return "text"
    return None


# ========================================================= DB persistence ===

def _get_row(conn, notice_id: str, url: str) -> Optional[dict]:
    r = conn.execute(select(lead_attachments).where(lead_attachments.c.notice_id == notice_id,
                                                    lead_attachments.c.source_url == url)).first()
    return dict(r._mapping) if r else None


def _save_row(notice_id: str, url: str, values: dict) -> int:
    """Insert or update the (notice_id, source_url) row; returns its id."""
    values = {**values, "updated_at": utcnow()}
    for _ in range(2):
        with engine.begin() as conn:
            row = _get_row(conn, notice_id, url)
            if row:
                conn.execute(update(lead_attachments).where(lead_attachments.c.id == row["id"]).values(**values))
                return row["id"]
            try:
                res = conn.execute(insert(lead_attachments).values(notice_id=notice_id, source_url=url, **values))
                return res.inserted_primary_key[0]
            except IntegrityError:
                continue   # another run inserted it a moment ago; update instead
    raise RuntimeError("could not save attachment row")


def _loads(s: Any, default: Any) -> Any:
    if s in (None, ""):
        return default
    if isinstance(s, (list, dict)):
        return s
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


def aggregate_lead(notice_id: str, now: Optional[datetime] = None) -> Optional[dict]:
    """Roll the lead's parsed attachments up onto opportunities.pdf_* (only those columns)."""
    now = now or utcnow()
    with engine.begin() as conn:
        rows = conn.execute(select(lead_attachments.c.trap_badges_json, lead_attachments.c.brand_matches_json)
                            .where(lead_attachments.c.notice_id == notice_id,
                                   lead_attachments.c.status == "parsed")
                            .order_by(lead_attachments.c.id)).all()
        if not rows:
            return None
        traps: list[dict] = []
        seen: set[tuple] = set()
        for r in rows:
            for f in _loads(r.trap_badges_json, []):
                if not isinstance(f, dict):
                    continue
                key = (f.get("code"), (f.get("evidence_snippet") or "").lower(), f.get("source_filename"))
                if key not in seen:
                    seen.add(key)
                    traps.append(f)
        traps = pdf_traps.refresh_prebid(traps, now)
        brands = pdf_traps.merge_brands(_loads(r.brand_matches_json, {}) for r in rows)
        values = {"pdf_traps_json": json.dumps(traps), "pdf_brands_json": json.dumps(brands),
                  "pdf_td_synnex_tier": brands["td_synnex_tier"], "pdf_attachments_parsed": len(rows),
                  "pdf_parsed_at": now}
        conn.execute(update(opportunities).where(opportunities.c.notice_id == notice_id).values(**values))
    return {"traps": traps, "brands": brands, "td_synnex_tier": brands["td_synnex_tier"],
            "attachments_parsed": len(rows)}


# ================================================================ processing ===

@dataclass
class Options:
    attachments_dir: Path
    max_bytes: int
    max_pages: int
    max_chars: int
    force: bool
    now: datetime


def covers(row: dict, opts: Options) -> bool:
    """True when a stored extraction already read everything this run's limits allow.

    A complete (not truncated) extraction always does. A truncated one does
    only if it ran with page and character limits at least as large as now;
    rows from before those limits were recorded count as not covering.
    """
    if not row.get("truncated"):
        return True
    pages, chars = row.get("max_pages_used"), row.get("max_chars_used")
    return pages is not None and chars is not None and pages >= opts.max_pages and chars >= opts.max_chars


def _extract(kind: str, data: bytes, opts: Options) -> dict:
    if kind == "pdf":
        return pdf_traps.extract_pdf_text(data, max_pages=opts.max_pages, max_chars=opts.max_chars)
    if kind in ("docx", "xlsx", "xls"):
        # documents.extract_text reads every sheet cell by cell (numbers included)
        from .documents import extract_text
        res = pdf_traps.text_pages(extract_text(data, kind), max_chars=opts.max_chars)
        res["extractor_used"] = kind
        return res
    res = pdf_traps.text_pages(data.decode("utf-8", "replace"), max_chars=opts.max_chars)
    if kind == "csv":
        res["extractor_used"] = "csv"
    return res


SPREADSHEETS_SINCE = datetime(2026, 12, 22, tzinfo=timezone.utc)


def _newly_supported(row: dict) -> bool:
    """A spreadsheet or CSV skipped before Excel and CSV were read (Dec 22): try it
    once more. A file skipped since then (a login page named .xlsx, a UTF-16 CSV)
    stays skipped, so it isn't downloaded again on every run."""
    at = row.get("fetched_at")
    if at is None or as_utc(at) >= SPREADSHEETS_SINCE:
        return False
    ct = (row.get("content_type") or "").lower()
    return _ext(row.get("filename")) in (".xlsx", ".xls", ".csv") or any(
        t in ct for t in ("spreadsheetml", "ms-excel", "text/csv"))


def process_candidate(client: httpx.Client, notice_id: str, cand: Candidate, opts: Options) -> dict:
    """Fetch, store and parse one attachment. Returns {outcome, status, traps, ...}; never raises."""
    url = cand.url
    with engine.connect() as conn:
        existing = _get_row(conn, notice_id, url)
    if existing and not opts.force:
        if existing["status"] == "parsed" and covers(existing, opts):
            return {"outcome": "unchanged", "status": "parsed"}
        if existing["status"] == "downloaded" or (                         # downloaded = no text layer
                existing["status"] == "skipped_unsupported" and not _newly_supported(existing)):
            return {"outcome": "unchanged", "status": existing["status"]}
        if existing["status"] == "skipped_too_large" and (existing.get("size_bytes") or 0) > opts.max_bytes:
            return {"outcome": "unchanged", "status": existing["status"]}
    base = {"source": cand.source, "filename": display_filename(cand.filename) or None, "fetched_at": opts.now}

    def record(status: str, error: Optional[str] = None, **extra) -> dict:
        _save_row(notice_id, url, {**base, "status": status, "error_message": (error or None) and error[:1000],
                                   **extra})
        return {"outcome": status, "status": status, "error": error}

    try:
        safe_join(opts.attachments_dir, notice_id, "probe")     # notice dir must stay inside the base dir
        if cand.size_hint and cand.size_hint > opts.max_bytes:
            return record("skipped_too_large", f"listed size {cand.size_hint} bytes is over the "
                                               f"{opts.max_bytes} byte limit", size_bytes=cand.size_hint)
        headers = {"User-Agent": USER_AGENT}
        if cand.source == "gpr":
            from .gpr import BASE_URL
            headers["Referer"] = BASE_URL
        got = fetch(client, url, opts.max_bytes, cand.filename, headers)
        name = display_filename(got.filename or cand.filename or Path(urlsplit(url).path).name) or "attachment"
        base["filename"] = name
        if got.status != "ok":
            return record(got.status, got.error, content_type=(got.content_type or None), size_bytes=got.size)
        data = got.data or b""
        sha = hashlib.sha256(data).hexdigest()
        kind = classify(data, got.content_type, name)
        meta = {"content_type": (got.content_type or None) and got.content_type[:128], "size_bytes": len(data),
                "sha256": sha}
        if kind is None:
            return record("skipped_unsupported",
                          f"not a PDF, Word, Excel, CSV or text file ({got.content_type or 'no type'})", **meta)
        disk_name = safe_filename(name)
        if kind == "pdf" and not disk_name.lower().endswith(".pdf"):
            disk_name += ".pdf"
        path = safe_join(opts.attachments_dir, notice_id, f"{sha[:16]}_{disk_name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            tmp = path.with_name(path.name + ".part")
            tmp.write_bytes(data)
            tmp.replace(path)
        meta["local_path"] = str(path)

        if not opts.force:
            with engine.connect() as conn:
                la = lead_attachments.c
                # Reuse only a parse that read everything this run may read: a complete one, or
                # a truncated one made with limits at least as large as this run's.
                twin = conn.execute(select(lead_attachments).where(
                    la.sha256 == sha, la.status == "parsed",
                    or_(la.truncated.is_(None), la.truncated.is_(False),
                        and_(la.max_pages_used >= opts.max_pages, la.max_chars_used >= opts.max_chars)))
                    .order_by((la.notice_id == notice_id).desc(), la.id)).first()
            if twin is not None:
                t = dict(twin._mapping)
                traps = [{**f, "source_filename": name} for f in _loads(t["trap_badges_json"], [])
                         if isinstance(f, dict)]
                record("parsed", None, **meta, extractor_used=t["extractor_used"], page_count=t["page_count"],
                       extracted_chars=t["extracted_chars"], truncated=bool(t["truncated"]),
                       max_pages_used=t["max_pages_used"], max_chars_used=t["max_chars_used"],
                       extracted_text=t["extracted_text"], trap_badges_json=json.dumps(traps),
                       brand_matches_json=t["brand_matches_json"], parsed_at=opts.now)
                return {"outcome": "reused", "status": "parsed", "traps": len(traps), "downloaded": True}

        ext = _extract(kind, data, opts)
        common = {**meta, "extractor_used": ext.get("extractor_used"), "page_count": ext.get("page_count"),
                  "extracted_chars": ext.get("extracted_chars"), "truncated": bool(ext.get("truncated")),
                  "max_pages_used": opts.max_pages, "max_chars_used": opts.max_chars}
        if not (ext.get("text") or "").strip():
            r = record("downloaded", ext.get("error") or "no readable text (scanned image?)", **common)
            return {**r, "downloaded": True}
        found = pdf_traps.analyze(ext, name, now=opts.now)
        record("parsed", None, **common, extracted_text=ext["text"][:STORED_TEXT_CHARS],
               trap_badges_json=json.dumps(found["traps"]), brand_matches_json=json.dumps(found["brands"]),
               parsed_at=opts.now)
        return {"outcome": "parsed", "status": "parsed", "traps": len(found["traps"]), "downloaded": True}
    except Exception as e:     # disk full, DB hiccup, a parser bug: record it and move on
        log.exception("attachment %s for %s failed", strip_secrets(url), notice_id)
        try:
            return record("failed", _redact(f"{type(e).__name__}: {e}")[:1000])
        except Exception:
            return {"outcome": "failed", "status": "failed", "error": str(e)}


# ============================================================ lead selection ===

def _parse_statuses(statuses: Any) -> list[str]:
    if not statuses:
        return []
    if isinstance(statuses, str):
        statuses = [statuses]
    out: list[str] = []
    for s in statuses:
        out.extend(p.strip().lower() for p in str(s).split(",") if p.strip())
    return out


STATUS_ALIASES = {"review": {"review", "research", "maybe"}, "bid": {"bid"}, "new": {"new"}}


def resolve_notice_id(conn, notice_id: str) -> Optional[str]:
    """Our id for a notice id, an amendment's SAM id, or a GPR 'gpr:<eSource>' id."""
    nid = (notice_id or "").strip()
    if not nid:
        return None
    if nid.lower().startswith("gpr:"):
        from .gpr_scraper import notice_id_for
        nid = notice_id_for(nid[4:])
    hit = conn.execute(select(opportunities.c.notice_id).where(opportunities.c.notice_id == nid)).scalar()
    if hit:
        return hit
    hit = conn.execute(select(opportunities.c.notice_id).where(opportunities.c.sam_notice_id == nid)).scalar()
    if hit:
        return hit
    return conn.execute(select(notice_aliases.c.notice_id).where(notice_aliases.c.sam_notice_id == nid)).scalar()


def select_notices(conn, *, notice_id: Optional[str] = None, source: str = "all",
                   min_score: Optional[float] = None, statuses: Any = None, active_only: bool = False,
                   limit: int = DEFAULT_LIMIT, now: Optional[datetime] = None,
                   pending_first: bool = False) -> list[dict]:
    """Leads to fetch, best score first. Read-only: nothing is hidden or changed.

    pending_first (what a normal batch uses): leads no batch has looked at yet
    come first (best score first among them), then the ones looked at longest
    ago. So when more than `limit` leads match, each run moves on to the next
    ones instead of picking the same top leads again.
    """
    now = now or utcnow()
    cols = (opportunities.c.notice_id, opportunities.c.source, opportunities.c.solicitation_number,
            opportunities.c.sam_notice_id, opportunities.c.title)
    if notice_id:
        canon = resolve_notice_id(conn, notice_id)
        if not canon:
            return []
        r = conn.execute(select(*cols).where(opportunities.c.notice_id == canon)).first()
        return [dict(r._mapping)] if r else []
    best = (select(scores.c.notice_id, func.max(scores.c.score).label("best"))
            .group_by(scores.c.notice_id).subquery())
    q = select(*cols, best.c.best).select_from(opportunities.outerjoin(best, best.c.notice_id == opportunities.c.notice_id))
    sam_cond = or_(opportunities.c.source.is_(None), opportunities.c.source.in_(SAM_SOURCES),
                   and_(opportunities.c.ingest_origin == "sam", opportunities.c.source != "gpr"))
    gpr_cond = opportunities.c.source == "gpr"
    q = q.where({"sam": sam_cond, "gpr": gpr_cond}.get(source, or_(sam_cond, gpr_cond)))
    if min_score is not None:
        q = q.where(best.c.best >= float(min_score))
    if active_only:
        q = q.where(or_(opportunities.c.response_deadline.is_(None), opportunities.c.response_deadline >= now),
                    opportunities.c.sam_cancelled_at.is_(None), opportunities.c.sam_archived_at.is_(None),
                    or_(opportunities.c.active.is_(None), func.lower(opportunities.c.active) != "no"))
    order = [func.coalesce(best.c.best, -1e9).desc(), opportunities.c.posted_at.desc(), opportunities.c.notice_id]
    if pending_first:
        # Older databases only have pdf_parsed_at; either one means "already looked at".
        checked = func.coalesce(opportunities.c.pdf_checked_at, opportunities.c.pdf_parsed_at)
        order = [case((checked.is_(None), 0), else_=1), checked.asc()] + order
    q = q.order_by(*order)
    wanted = set()
    for s in _parse_statuses(statuses):
        wanted |= STATUS_ALIASES.get(s, {s})
    if not wanted:
        return [dict(r._mapping) for r in conn.execute(q.limit(limit))]
    labels: dict[str, str] = {}
    for r in conn.execute(select(feedback.c.notice_id, feedback.c.label)
                          .where(feedback.c.undone_at.is_(None)).order_by(feedback.c.id)):
        labels[r.notice_id] = (r.label or "").lower()
    buckets: dict[str, set] = {}
    for r in conn.execute(select(scores.c.notice_id, scores.c.bucket)):
        buckets.setdefault(r.notice_id, set()).add((r.bucket or "").lower())
    out = []
    for r in conn.execute(q):
        lab = labels.get(r.notice_id)
        if (lab in wanted) or ("new" in wanted and not lab) or (buckets.get(r.notice_id, set()) & wanted):
            out.append(dict(r._mapping))
            if len(out) >= limit:
                break
    return out


# ===================================================================== run ===

def _mark_checked(notice_id: str) -> None:
    """Stamp pdf_checked_at (batch rotation) with the wall clock; only that column."""
    with engine.begin() as conn:
        conn.execute(update(opportunities).where(opportunities.c.notice_id == notice_id)
                     .values(pdf_checked_at=utcnow()))


def _client() -> httpx.Client:
    # follow_redirects=False: every hop is validated by hand (validate_url).
    # PinnedTransport: every socket goes to an address validated at connect time (DNS rebinding).
    # trust_env=False: no environment proxy may route around that.
    return httpx.Client(transport=PinnedTransport(), timeout=TIMEOUT, follow_redirects=False, trust_env=False,
                        headers={"User-Agent": USER_AGENT})


def _seed_gpr(client: httpx.Client) -> None:
    """GPR wants the JSESSIONID cookie its home page sets. Best effort."""
    from .gpr import BASE_URL
    try:
        validate_url(BASE_URL)
        client.get(BASE_URL, follow_redirects=False, timeout=TIMEOUT)
    except Exception:
        pass


def run(*, notice_id: Optional[str] = None, source: str = "all", min_score: Optional[float] = None,
        statuses: Any = None, active_only: bool = False, limit: int = DEFAULT_LIMIT,
        attachments_dir: Optional[str | Path] = None, max_size_mb: Optional[float] = None,
        max_pages: Optional[int] = None, max_chars: int = pdf_traps.DEFAULT_MAX_CHARS, force: bool = False,
        client: Optional[httpx.Client] = None, now: Optional[datetime] = None, discover_remote: bool = True,
        budget_seconds: float = TIME_BUDGET_SECONDS, echo: Optional[Callable[[str], None]] = None) -> dict:
    """One fetch/parse run; returns the sync-run summary. Records an attachment_sync_runs row."""
    if source not in SOURCES:
        raise ValueError(f"source must be one of {', '.join(SOURCES)}")
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    size_mb = float(max_size_mb if max_size_mb is not None else settings.attachments_max_size_mb)
    pages = int(max_pages if max_pages is not None else settings.attachments_max_pages)
    if size_mb <= 0 or pages < 1:
        raise ValueError("max size must be > 0 MB and max pages >= 1")
    now = now or utcnow()
    opts = Options(attachments_dir=Path(attachments_dir or settings.attachments_dir).expanduser(),
                   max_bytes=int(size_mb * 1024 * 1024), max_pages=pages, max_chars=max(1, int(max_chars)),
                   force=bool(force), now=now)
    started = utcnow()
    with engine.begin() as conn:
        run_id = conn.execute(insert(attachment_sync_runs).values(
            started_at=started, source_filter=source, status="running", notices_scanned=0, attachments_found=0,
            attachments_downloaded=0, attachments_parsed=0, attachments_skipped=0, attachments_failed=0,
            traps_detected=0)).inserted_primary_key[0]
    counts = {"notices_scanned": 0, "attachments_found": 0, "attachments_downloaded": 0, "attachments_parsed": 0,
              "attachments_skipped": 0, "attachments_failed": 0, "traps_detected": 0}
    extra = {"unchanged": 0, "reused": 0, "no_text": 0}
    notices_out: list[dict] = []
    errors: list[str] = []
    status, error = "completed", None
    own = client is None
    client = client or _client()
    clock = time.monotonic()
    seeded = False
    try:
        with engine.connect() as conn:
            picked = select_notices(conn, notice_id=notice_id, source=source, min_score=min_score,
                                    statuses=statuses, active_only=active_only, limit=limit, now=now,
                                    pending_first=not force)
        if notice_id and not picked:
            errors.append(f"notice {notice_id} not found")
        for opp in picked:
            if time.monotonic() - clock > budget_seconds:
                errors.append("time budget used up; the rest waits for the next run")
                break
            nid = opp["notice_id"]
            counts["notices_scanned"] += 1
            item = {"notice_id": nid, "source": "gpr" if is_gpr(opp) else "sam", "attachments": 0, "parsed": 0,
                    "traps": 0, "td_synnex_tier": None}
            try:
                with engine.connect() as conn:
                    cands = discover(conn, opp, client, remote=discover_remote)
            except Exception as e:
                cands = []
                errors.append(_redact(f"{nid}: attachment list failed: {type(e).__name__}: {e}")[:300])
            cands = cands[:MAX_ATTACHMENTS_PER_NOTICE]
            item["attachments"] = len(cands)
            counts["attachments_found"] += len(cands)
            if cands and item["source"] == "gpr" and not seeded:
                _seed_gpr(client)
                seeded = True
            for i, cand in enumerate(cands):
                if i and PAUSE_SECONDS:
                    time.sleep(PAUSE_SECONDS)
                res = process_candidate(client, nid, cand, opts)
                outcome = res.get("outcome")
                if res.get("downloaded"):
                    counts["attachments_downloaded"] += 1
                if outcome in ("parsed", "reused"):
                    counts["attachments_parsed"] += 1
                    counts["traps_detected"] += res.get("traps") or 0
                    item["parsed"] += 1
                    item["traps"] += res.get("traps") or 0
                    if outcome == "reused":
                        extra["reused"] += 1
                elif outcome == "unchanged":
                    counts["attachments_skipped"] += 1
                    extra["unchanged"] += 1
                elif outcome in ("skipped_too_large", "skipped_unsupported"):
                    counts["attachments_skipped"] += 1
                elif outcome == "downloaded":
                    extra["no_text"] += 1
                else:
                    counts["attachments_failed"] += 1
            agg = aggregate_lead(nid, now)
            _mark_checked(nid)
            if agg:
                item["td_synnex_tier"] = agg["td_synnex_tier"]
                item["trap_codes"] = sorted({t["code"] for t in agg["traps"]})
            notices_out.append(item)
            if echo:
                echo(f"{nid}: {item['attachments']} attachment(s), {item['parsed']} parsed, "
                     f"{item['traps']} trap badge(s), TD SYNNEX tier {item['td_synnex_tier'] or '-'}")
    except Exception as e:
        status, error = "failed", _redact(f"{type(e).__name__}: {e}")[:1000]
        log.exception("attachment run failed")
    finally:
        if own:
            client.close()
        finished = utcnow()
        with engine.begin() as conn:
            conn.execute(update(attachment_sync_runs).where(attachment_sync_runs.c.id == run_id).values(
                finished_at=finished, status=status, error_message=error or ("; ".join(errors)[:1000] or None),
                **counts))
    return {"ok": status == "completed", "run_id": run_id, "status": status, "error": error,
            "started_at": started.isoformat(), "finished_at": finished.isoformat(), "source_filter": source,
            **counts, **extra, "errors": errors, "notices": notices_out, "attachments_dir": str(opts.attachments_dir),
            "limits": {"max_size_mb": size_mb, "max_pages": pages, "max_chars": opts.max_chars}}


# ============================================================ read helpers ===

def _iso(v: Optional[datetime]) -> Optional[str]:
    return as_utc(v).isoformat() if v else None


ATTACHMENT_FIELDS = ("id", "source", "source_url", "filename", "content_type", "size_bytes", "sha256", "status",
                     "error_message", "extractor_used", "page_count", "extracted_chars", "truncated",
                     "fetched_at", "parsed_at", "updated_at")


def attachment_out(row: dict, include_text: bool = False, now: Optional[datetime] = None) -> dict:
    out = {k: row.get(k) for k in ATTACHMENT_FIELDS}
    for k in ("fetched_at", "parsed_at", "updated_at"):
        out[k] = _iso(out[k])
    out["truncated"] = bool(out["truncated"])
    out["source_url"] = strip_secrets(out["source_url"] or "")
    out["trap_badges"] = pdf_traps.refresh_prebid(_loads(row.get("trap_badges_json"), []), now)
    out["brand_matches"] = _loads(row.get("brand_matches_json"), None)
    out["downloaded"] = bool(row.get("local_path"))
    if include_text:
        from .untrusted import fence
        out["extracted_text"] = fence(row.get("extracted_text") or "")
    return out


def notice_attachments(notice_id: str, include_text: bool = False, now: Optional[datetime] = None) -> Optional[dict]:
    """Aggregated PDF findings plus per-attachment rows for one lead; None if no such lead."""
    now = now or utcnow()
    with engine.connect() as conn:
        canon = resolve_notice_id(conn, notice_id)
        if not canon:
            return None
        o = conn.execute(select(opportunities.c.notice_id, opportunities.c.title, opportunities.c.department,
                                opportunities.c.source, opportunities.c.pdf_traps_json,
                                opportunities.c.pdf_brands_json, opportunities.c.pdf_td_synnex_tier,
                                opportunities.c.pdf_attachments_parsed, opportunities.c.pdf_parsed_at)
                         .where(opportunities.c.notice_id == canon)).first()
        rows = [dict(r._mapping) for r in conn.execute(
            select(lead_attachments).where(lead_attachments.c.notice_id == canon).order_by(lead_attachments.c.id))]
    traps = pdf_traps.refresh_prebid(_loads(o.pdf_traps_json, []), now)
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    payload = {
        "notice_id": o.notice_id, "title": o.title, "department": o.department, "source": o.source or "sam",
        "pdf_td_synnex_tier": o.pdf_td_synnex_tier, "pdf_attachments_parsed": o.pdf_attachments_parsed,
        "pdf_parsed_at": _iso(o.pdf_parsed_at), "pdf_traps": traps,
        "pdf_trap_codes": sorted({t.get("code") for t in traps if t.get("code")}),
        "pdf_brands": _loads(o.pdf_brands_json, None),
        "attachments_by_status": by_status,
        "attachments": [attachment_out(r, include_text, now) for r in rows],
    }
    fields = ["title", "department", "pdf_traps[].evidence_snippet", "pdf_traps[].source_filename",
              "attachments[].filename", "attachments[].source_url", "attachments[].trap_badges[].evidence_snippet",
              "attachments[].trap_badges[].source_filename", "attachments[].error_message"]
    if include_text:
        fields.append("attachments[].extracted_text")
    from .untrusted import label
    return label(payload, fields)


def status(recent: int = 10) -> dict:
    """Totals by status, leads with parsed PDFs, trap counts by code, recent runs."""
    with engine.connect() as conn:
        by_status = {r.status: r.n for r in conn.execute(
            select(lead_attachments.c.status, func.count().label("n")).group_by(lead_attachments.c.status))}
        total = sum(by_status.values())
        leads = conn.execute(select(func.count()).select_from(opportunities)
                             .where(opportunities.c.pdf_attachments_parsed > 0)).scalar() or 0
        tiers = {(r.pdf_td_synnex_tier or "none"): r.n for r in conn.execute(
            select(opportunities.c.pdf_td_synnex_tier, func.count().label("n"))
            .where(opportunities.c.pdf_attachments_parsed > 0).group_by(opportunities.c.pdf_td_synnex_tier))}
        trap_counts: dict[str, int] = {}
        for r in conn.execute(select(opportunities.c.pdf_traps_json)
                              .where(opportunities.c.pdf_attachments_parsed > 0)):
            codes = {f.get("code") for f in pdf_traps.refresh_prebid(_loads(r.pdf_traps_json, []))
                     if isinstance(f, dict)}
            for c in codes:
                if c:
                    trap_counts[c] = trap_counts.get(c, 0) + 1
        runs = []
        for r in conn.execute(select(attachment_sync_runs).order_by(attachment_sync_runs.c.id.desc()).limit(recent)):
            d = dict(r._mapping)
            d["started_at"], d["finished_at"] = _iso(d["started_at"]), _iso(d["finished_at"])
            runs.append(d)
    return {
        "attachments_total": total,
        "attachments_by_status": {s: by_status.get(s, 0) for s in STATUSES} | {
            k: v for k, v in by_status.items() if k not in STATUSES},
        "leads_with_parsed_pdfs": leads,
        "leads_by_td_synnex_tier": tiers,
        "trap_counts": dict(sorted(trap_counts.items())),
        "trap_counts_note": "number of leads whose parsed attachments carry each trap badge",
        "recent_runs": runs,
        "attachments_dir": str(settings.attachments_dir),
        "limits": {"max_size_mb": settings.attachments_max_size_mb, "max_pages": settings.attachments_max_pages,
                   "max_chars": pdf_traps.DEFAULT_MAX_CHARS},
    }


# ===================================================================== CLI ===

def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--min-score", type=float, default=None, help="only leads whose best score is at least this")
    p.add_argument("--status", action="append", default=None,
                   help="lead status(es), comma separated or repeated: bid,review,interested,new ...")
    p.add_argument("--active-only", action="store_true",
                   help="only open leads (deadline not passed, not cancelled/archived); nothing is hidden in the DB")
    p.add_argument("--notice-id", default=None, help="fetch attachments for this one notice id (or gpr:<eSource>)")
    p.add_argument("--source", choices=SOURCES, default="all")
    p.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"max leads (default {DEFAULT_LIMIT})")
    p.add_argument("--attachments-dir", default=None,
                   help="where files are stored (default SCANNER_ATTACHMENTS_DIR or <data_dir>/attachments)")
    p.add_argument("--max-size-mb", type=float, default=None,
                   help="skip files larger than this (default SCANNER_ATTACHMENTS_MAX_SIZE_MB or 25)")
    p.add_argument("--max-pages", type=int, default=None,
                   help="read at most this many PDF pages (default SCANNER_ATTACHMENTS_MAX_PAGES or 60)")
    p.add_argument("--force", action="store_true", help="download and parse again even if already parsed")
    p.add_argument("--no-remote", action="store_true",
                   help="use stored attachment lists only (no SAM.gov resources lookup)")
    p.add_argument("--json", action="store_true", help="print the run summary as JSON")


def cli(a: argparse.Namespace) -> int:
    res = run(notice_id=a.notice_id, source=a.source, min_score=a.min_score, statuses=a.status,
              active_only=a.active_only, limit=a.limit, attachments_dir=a.attachments_dir,
              max_size_mb=a.max_size_mb, max_pages=a.max_pages, force=a.force,
              discover_remote=not getattr(a, "no_remote", False), echo=None if a.json else print)
    if a.json:
        print(json.dumps(res, indent=2, default=str))
    else:
        print(f"run {res['run_id']} {res['status']}: {res['notices_scanned']} lead(s), "
              f"{res['attachments_found']} attachment(s) found, {res['attachments_downloaded']} downloaded, "
              f"{res['attachments_parsed']} parsed ({res['reused']} reused), {res['attachments_skipped']} skipped "
              f"({res['unchanged']} already parsed), {res['attachments_failed']} failed, "
              f"{res['traps_detected']} trap badge(s)")
        for e in res["errors"]:
            print(f"  note: {e}")
    return 0 if res["ok"] else 1
