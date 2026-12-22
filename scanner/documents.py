"""Read the attachments of promising notices.

About a third of SAM.gov notices have a one-line (or empty) description and put
the real scope in attached files: statement of work, drawings, Q&A. Scoring
those on the title alone means guessing. This module, once per cycle:

1. picks candidate notices: current matches, plus notices rejected as "not
   relevant" whose NAICS/PSC codes still point at one of the profile's tracks;
2. lists each one's attachments from SAM.gov's public resources endpoint
   (no API key, so it does not use the shared SAM API quota);
3. downloads supported files (PDF, Word, Excel, text) within size limits and
   extracts plain text, stored in `notice_documents`;
4. marks those notices' scores stale so the next scoring pass includes the
   document text (see scoring: profile `documents:` settings).

Everything is bounded (notices per cycle, files per notice, bytes, time) and
failures are recorded per notice; a SAM.gov outage only skips this step.
"""
from __future__ import annotations

import html
import io
import logging
import re
import time
import zipfile
from datetime import datetime, timezone
from typing import Callable, Optional

import httpx
from sqlalchemy import delete, insert, select, update

from .samcalls import KEYLESS, CallCounter
from .db import (
    as_utc, document_checks, engine, notice_documents, opportunities, scores, utcnow,
)

RESOURCES_URL = "https://sam.gov/api/prod/opps/v3/opportunities/{notice_id}/resources"
DOWNLOAD_URL = "https://sam.gov/api/prod/opps/v3/opportunities/resources/files/{resource_id}/download"
USER_AGENT = "pardo-opportunity-scanner/1.0"

MAX_NOTICES_PER_CYCLE = 60
MAX_FILES_PER_NOTICE = 8
MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_PDF_PAGES = 80
MAX_CHARS_PER_FILE = 200_000
MAX_CHARS_PER_NOTICE = 400_000
TIME_BUDGET_SECONDS = 12 * 60
PAUSE_SECONDS = 0.3                 # be polite to sam.gov

SUPPORTED = {"pdf", "docx", "doc", "xlsx", "xls", "pptx", "txt", "rtf", "htm", "html", "csv"}
# Boilerplate that would only add noise to keyword scoring.
# SF-30 is not in this list: it is the amendment form, and its block 14 often holds the
# changes themselves (new due date, answers to questions, removed clauses).
# SF-1449 is not in this list either (Dec 22): for commercial buys it is often the
# solicitation itself, with the line items, quantities and delivery terms.
SKIP_NAME = re.compile(r"wage\s*determination|\bwd\s*\d|davis[- ]bacon|"
                       r"far\s*clauses|provisions?\s*and\s*clauses", re.I)

logging.getLogger("pypdf").setLevel(logging.ERROR)


# ------------------------------------------------------------ extraction ---

def file_type(name: Optional[str], mime: Optional[str]) -> str:
    for src in (name or "", mime or ""):
        m = re.search(r"\.([A-Za-z0-9]{2,5})\s*$", src.strip())
        if m:
            return m.group(1).lower()
    if mime and "/" in mime:
        sub = mime.split("/")[-1].lower()
        return {"msword": "doc", "vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
                "plain": "txt"}.get(sub, sub)
    return ""


def _clean(text: str) -> str:
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()[:MAX_CHARS_PER_FILE]


def _xml_text(xml: bytes) -> str:
    s = xml.decode("utf-8", "ignore")
    s = re.sub(r"</w:p>|</a:p>|<w:br/>|<w:tab/>|</row>|</si>", "\n", s)
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


_XL_CELL = re.compile(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", re.S)
_XL_ROW = re.compile(r"<row\b[^>]*>(.*?)</row>", re.S)


def _xl_text(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", "".join(re.findall(r"<t\b[^>]*>(.*?)</t>", fragment, re.S))))


def _xlsx_text(z: zipfile.ZipFile, budget: int) -> str:
    """Every sheet, one line per row, cells joined by ' | ': shared strings,
    inline strings AND numbers (quantities, part numbers). Dec 22: reading only
    the shared-strings table lost every number and the row structure."""
    names = z.namelist()
    shared: list[str] = []
    if "xl/sharedStrings.xml" in names:
        info = z.getinfo("xl/sharedStrings.xml")
        if info.file_size <= budget:
            budget -= info.file_size
            xml = z.read(info).decode("utf-8", "ignore")
            shared = [_xl_text(si) for si in re.findall(r"<si\b[^>]*>(.*?)</si>", xml, re.S)]
    sheets = sorted((n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
                    key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
    out, chars = [], 0
    for name in sheets:
        info = z.getinfo(name)
        if info.file_size > budget:
            break
        budget -= info.file_size
        xml = z.read(info).decode("utf-8", "ignore")
        for row in _XL_ROW.findall(xml):
            cells = []
            for attrs, inner in _XL_CELL.findall(row):
                inner = inner or ""
                kind = re.search(r'\bt="([^"]+)"', attrs)
                kind = kind.group(1) if kind else "n"
                v = re.search(r"<v>(.*?)</v>", inner, re.S)
                if kind == "s" and v:
                    try:
                        cells.append(shared[int(v.group(1))])
                    except (ValueError, IndexError):
                        continue
                elif kind == "inlineStr":
                    cells.append(_xl_text(inner))
                elif v:
                    cells.append(html.unescape(v.group(1)))
            line = " | ".join(c.strip() for c in cells if c and c.strip())
            if line:
                out.append(line)
                chars += len(line) + 1
            if chars > MAX_CHARS_PER_FILE:
                return "\n".join(out)
    return "\n".join(out) if out else "\n".join(shared)


def _zip_text(data: bytes, ftype: str) -> str:
    if ftype == "xlsx":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return _xlsx_text(z, 40 * 1024 * 1024)        # guard against zip bombs
    want = {"docx": r"word/(document|header\d*|footer\d*)\.xml$",
            "pptx": r"ppt/slides/slide\d+\.xml$"}[ftype]
    out, budget = [], 40 * 1024 * 1024          # guard against zip bombs
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            if re.match(want, info.filename) and info.file_size <= budget:
                budget -= info.file_size
                out.append(_xml_text(z.read(info)))
    return "\n".join(out)


def _binary_text(data: bytes) -> str:
    """Old .doc/.xls: pull readable runs out of the binary (8-bit and UTF-16)."""
    ascii_runs = re.findall(rb"[\x20-\x7e\t\r\n]{12,}", data)
    utf16_runs = re.findall(rb"(?:[\x20-\x7e]\x00){12,}", data)
    a = "\n".join(r.decode("latin-1") for r in ascii_runs)
    u = "\n".join(r.decode("utf-16-le", "ignore") for r in utf16_runs)
    return u if len(u) > len(a) * 0.6 else a


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader  # pure Python; imported lazily
    reader = PdfReader(io.BytesIO(data), strict=False)
    parts = []
    for i, page in enumerate(reader.pages):
        if i >= MAX_PDF_PAGES:
            break
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
        if sum(map(len, parts)) > MAX_CHARS_PER_FILE:
            break
    return "\n".join(parts)


def extract_text(data: bytes, ftype: str) -> str:
    if ftype == "pdf":
        text = _pdf_text(data)
    elif ftype in ("docx", "xlsx", "pptx"):
        text = _zip_text(data, ftype)
    elif ftype in ("doc", "xls"):
        text = _binary_text(data)
    elif ftype == "rtf":
        s = data.decode("latin-1", "ignore")
        text = re.sub(r"\\[a-z]+-?\d* ?|[{}]", " ", s)
    elif ftype in ("htm", "html"):
        text = html.unescape(re.sub(r"<[^>]+>", " ", data.decode("utf-8", "ignore")))
    else:
        text = data.decode("utf-8", "ignore")
    return _clean(text)


# ------------------------------------------------------------- SAM.gov ---

def list_resources(client: httpx.Client, notice_id: str) -> list[dict]:
    resp = client.get(RESOURCES_URL.format(notice_id=notice_id),
                      headers={"Accept": "application/hal+json"})
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    out = []
    for group in (resp.json().get("_embedded") or {}).get("opportunityAttachmentList") or []:
        for a in group.get("attachments") or []:
            if str(a.get("deletedFlag") or "0") == "1" or a.get("accessLevel") not in (None, "public"):
                continue
            out.append(a)
    return out


def _download(client: httpx.Client, resource_id: str) -> bytes:
    with client.stream("GET", DOWNLOAD_URL.format(resource_id=resource_id)) as resp:
        resp.raise_for_status()
        buf = bytearray()
        for chunk in resp.iter_bytes():
            buf += chunk
            if len(buf) > MAX_FILE_BYTES:
                raise ValueError("file larger than limit")
        return bytes(buf)


def _parse_dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _counted(counter: Optional[CallCounter], kind: str, fn, *args):
    if counter is None:
        return fn(*args)
    with counter.call(kind):
        return fn(*args)


def fetch_notice(client: httpx.Client, notice_id: str, existing: dict[str, dict],
                 sam_notice_id: str | None = None,
                 counter: Optional[CallCounter] = None) -> tuple[list[dict], list[str]]:
    """Return (rows to store, resource ids to keep as they are).

    `notice_id` is our permanent id. `sam_notice_id` is the posting SAM.gov
    currently serves (an amendment has a different one). Files are stored under
    the permanent id.
    """
    rows, keep = [], []
    attachments = _counted(counter, "resources", list_resources, client, sam_notice_id or notice_id)
    # newest first; SAM lists amendments' files alongside the originals
    attachments.sort(key=lambda a: a.get("postedDate") or "", reverse=True)
    files = 0
    for a in attachments:
        rid = a.get("resourceId") or a.get("attachmentId")
        if not rid:
            continue
        name = a.get("name") or a.get("description") or ""
        base = {"notice_id": notice_id, "resource_id": rid, "name": name[:500],
                "kind": a.get("type") or "file", "size": int(a.get("size") or 0),
                "posted_at": _parse_dt(a.get("postedDate")), "uri": a.get("uri"),
                "fetched_at": utcnow(), "text": None, "chars": 0, "detail": None}
        if base["kind"] == "link":
            rows.append({**base, "file_type": "link", "status": "link"})
            continue
        ftype = file_type(name, a.get("mimeType"))
        base["file_type"] = ftype[:16]
        prev = existing.get(rid)
        # A file skipped as boilerplate under an older name rule (an SF-30) is read now.
        reread = (prev and prev["status"] == "skipped" and not SKIP_NAME.search(name)
                  and str(prev.get("detail") or "").startswith("boilerplate"))
        if prev and prev["status"] in ("ok", "no_text", "skipped") and not reread:
            keep.append(rid)
            continue
        if ftype not in SUPPORTED:
            rows.append({**base, "status": "skipped", "detail": f"unsupported type .{ftype or '?'}"})
            continue
        if SKIP_NAME.search(name):
            rows.append({**base, "status": "skipped", "detail": "boilerplate (wage determination / forms)"})
            continue
        if base["size"] > MAX_FILE_BYTES:
            rows.append({**base, "status": "skipped", "detail": "file larger than limit"})
            continue
        if files >= MAX_FILES_PER_NOTICE:
            rows.append({**base, "status": "skipped", "detail": "too many files on this notice"})
            continue
        files += 1
        try:
            time.sleep(PAUSE_SECONDS)
            text = extract_text(_counted(counter, "download", _download, client, rid), ftype)
            rows.append({**base, "text": text, "chars": len(text),
                         "status": "ok" if len(text) >= 200 else "no_text",
                         "detail": None if len(text) >= 200 else "no readable text (scanned image?)"})
        except Exception as e:
            rows.append({**base, "status": "error", "detail": f"{type(e).__name__}: {e}"[:300]})
    return rows, keep


# ---------------------------------------------------------- candidates ---

def _has_code_hit(reasons) -> bool:
    return any(isinstance(r, str) and re.match(r"\+[\d.]+ (NAICS|PSC) ", r) for r in reasons or [])


def eligible(profiles: dict[str, dict], now: Optional[datetime] = None) -> list[tuple]:
    """Open notices worth a closer look, best first, as
    (notice_id, version, profile_id, sort key): current matches, plus "not
    relevant" rejects whose NAICS/PSC codes point at a track (unless that track
    is on-site only and the work is clearly in another state)."""
    from .scoring import rescue_worthy   # local: scoring imports this module lazily
    now = now or datetime.now(timezone.utc)
    picked: dict[str, tuple] = {}
    with engine.connect() as conn:
        rows = conn.execute(
            select(scores.c.notice_id, scores.c.profile_id, scores.c.bucket, scores.c.score,
                   scores.c.rejected_by, scores.c.reasons, scores.c.track, scores.c.resolved_state,
                   scores.c.location_basis, opportunities.c.version, opportunities.c.response_deadline,
                   opportunities.c.posted_at, opportunities.c.set_aside_code, opportunities.c.source)
            .join(opportunities, opportunities.c.notice_id == scores.c.notice_id)
            .where(scores.c.profile_id.in_(list(profiles)))
            .where((scores.c.bucket != "not_useful")
                   | scores.c.rejected_by.in_(["not_relevant", "geography"]))
        ).all()
    from .leads import is_lead_source
    for r in rows:
        if is_lead_source(r.source):
            continue
        dl = as_utc(r.response_deadline)
        if dl is not None and dl < now:
            continue
        profile = profiles[r.profile_id]
        if r.bucket == "not_useful" and not rescue_worthy(r.set_aside_code, profile):
            continue                      # unrestricted/uncertified rejects: too many to read
        if r.bucket == "not_useful" and r.rejected_by == "geography":
            # relevant work listed out of state: worth a look only on a track
            # that can be done remotely (Jev then judges whether it really can)
            if not ((profile.get("tracks") or {}).get(r.track) or {}).get("remote_ok"):
                continue
        elif r.bucket == "not_useful":
            if not _has_code_hit(r.reasons):
                continue
            track = (profile.get("tracks") or {}).get(r.track) or {}
            states = {str(s).upper() for s in ((profile.get("geography") or {}).get("states") or {})}
            if (not track.get("remote_ok") and r.location_basis in ("pop", "text")
                    and r.resolved_state and r.resolved_state not in states):
                continue
        posted = as_utc(r.posted_at) or datetime.min.replace(tzinfo=timezone.utc)
        key = (r.bucket != "not_useful", r.score or 0, posted)
        if r.notice_id not in picked or key > picked[r.notice_id][3]:
            picked[r.notice_id] = (r.notice_id, r.version, r.profile_id, key)
    return sorted(picked.values(), key=lambda t: t[3], reverse=True)


def candidates(profiles: dict[str, dict], limit: int = MAX_NOTICES_PER_CYCLE,
               now: Optional[datetime] = None) -> list[str]:
    """Eligible notices whose documents are not yet checked for their current version."""
    with engine.connect() as conn:
        checked = {r.notice_id: r.notice_version for r in conn.execute(select(document_checks))}
    todo = [nid for nid, version, _pid, _key in eligible(profiles, now) if checked.get(nid) != version]
    return todo[:limit]


# ----------------------------------------------------------------- run ---

def run(profiles: dict[str, dict], limit: int = MAX_NOTICES_PER_CYCLE,
        budget_seconds: float = TIME_BUDGET_SECONDS,
        client: Optional[httpx.Client] = None,
        echo: Optional[Callable[[str], None]] = None,
        notice_ids: Optional[list[str]] = None,
        sam_ids: Optional[dict[str, str]] = None) -> dict:
    """Check candidates (or exactly `notice_ids`, re-checking them).

    `sam_ids` maps a notice to the SAM posting to list (the amendment watcher
    knows the current one before the next CSV does)."""
    todo = list(notice_ids) if notice_ids is not None else candidates(profiles, limit=limit)
    stats = {"candidates": len(todo), "checked": 0, "files_read": 0, "chars": 0, "errors": 0,
             "stopped_early": False, "purged": purge_old() if notice_ids is None else 0}
    if not todo:
        return stats
    counter = CallCounter(KEYLESS)
    stats["keyless"] = counter.stats()
    own = client is None
    client = client or httpx.Client(timeout=60, follow_redirects=True,
                                    headers={"User-Agent": USER_AGENT})
    started = time.monotonic()
    try:
        from .leads import is_lead_source
        for notice_id in todo:
            if time.monotonic() - started > budget_seconds:
                stats["stopped_early"] = True
                break
            with engine.connect() as conn:
                found = conn.execute(select(opportunities.c.version, opportunities.c.sam_notice_id,
                                            opportunities.c.source)
                                     .where(opportunities.c.notice_id == notice_id)).first()
                if found is not None and is_lead_source(found.source):
                    continue
                version = found.version if found else None
                sam_id = ((sam_ids or {}).get(notice_id)
                          or (found.sam_notice_id if found and found.sam_notice_id else notice_id))
                existing = {r.resource_id: dict(r._mapping) for r in conn.execute(
                    select(notice_documents.c.resource_id, notice_documents.c.status,
                           notice_documents.c.detail)
                    .where(notice_documents.c.notice_id == notice_id))}
            try:
                time.sleep(PAUSE_SECONDS)
                rows, keep = fetch_notice(client, notice_id, existing, sam_notice_id=sam_id,
                                          counter=counter)
                status, detail = ("ok" if rows or keep else "none"), None
            except Exception as e:
                rows, keep, status = [], list(existing), "error"
                detail = f"{type(e).__name__}: {e}"[:300]
                stats["errors"] += 1
            with engine.begin() as conn:
                if status != "error":
                    listed = {r["resource_id"] for r in rows} | set(keep)
                    gone = [rid for rid in existing if rid not in listed]
                    replace = [r["resource_id"] for r in rows if r["resource_id"] in existing]
                    if gone or replace:
                        conn.execute(delete(notice_documents).where(
                            notice_documents.c.notice_id == notice_id,
                            notice_documents.c.resource_id.in_(gone + replace)))
                    if rows:
                        conn.execute(insert(notice_documents), rows)
                total_chars = conn.execute(
                    select(notice_documents.c.chars).where(notice_documents.c.notice_id == notice_id,
                                                           notice_documents.c.status == "ok")).scalars().all()
                n_files = len(total_chars)
                values = dict(notice_version=version, status=status, files=n_files,
                              chars=sum(c or 0 for c in total_chars), detail=detail, checked_at=utcnow())
                if conn.execute(select(document_checks.c.notice_id)
                                .where(document_checks.c.notice_id == notice_id)).first():
                    conn.execute(update(document_checks).where(document_checks.c.notice_id == notice_id)
                                 .values(**values))
                else:
                    conn.execute(insert(document_checks).values(notice_id=notice_id, **values))
                # new text -> rescore this notice on the next scoring pass
                if any(r["status"] == "ok" for r in rows) or (gone if status != "error" else []):
                    conn.execute(update(scores).where(scores.c.notice_id == notice_id)
                                 .values(profile_hash="stale"))
            stats["checked"] += 1
            new_ok = [r for r in rows if r["status"] == "ok"]
            stats["files_read"] += len(new_ok)
            stats["chars"] += sum(r["chars"] for r in new_ok)
            if echo:
                echo(f"{notice_id}: {status}, {len(new_ok)} new file(s)")
    finally:
        stats["keyless"] = counter.stats()
        if own:
            client.close()
    return stats


KEEP_DAYS_AFTER_DEADLINE = 30


def purge_old(now: Optional[datetime] = None) -> int:
    """Drop stored attachment text 30 days after a notice's deadline (the file
    list stays, so the dashboard can still link to SAM.gov)."""
    from datetime import timedelta
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS_AFTER_DEADLINE)
    with engine.begin() as conn:
        old = select(opportunities.c.notice_id).where(opportunities.c.response_deadline < cutoff)
        res = conn.execute(update(notice_documents)
                           .where(notice_documents.c.notice_id.in_(old), notice_documents.c.text.is_not(None))
                           .values(text=None))
        return res.rowcount or 0


def document_text(conn, notice_id: str, limit: int = MAX_CHARS_PER_NOTICE) -> str:
    """All readable attachment text for a notice, newest files first."""
    parts, total = [], 0
    for r in conn.execute(select(notice_documents.c.text)
                          .where(notice_documents.c.notice_id == notice_id,
                                 notice_documents.c.status == "ok")
                          .order_by(notice_documents.c.posted_at.desc(), notice_documents.c.id)):
        if total >= limit:
            break
        t = (r.text or "")[: limit - total]
        parts.append(t)
        total += len(t)
    return "\n\n".join(parts)
