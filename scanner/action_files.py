"""Files behind a staged Approvals item (Dec 22).

A bot uploads the files that make up an item (the RFQ PDF, the price sheet,
the bid package) so Julio can open them in Approvals instead of asking the bot
for them. Before this, `artifact_paths` were only names of files on the bot's
own machine.

Rules:
- Bots and Julio may upload to an item that is not completed, skipped or
  archived. Adding or removing a file changes what Julio reviews: an approved
  or held item goes back to pending, like any content change.
- Files are stored under SCANNER_DATA_DIR/action_files/<item id>/ with a safe
  name, never served from a path a caller chose. At most MAX_BYTES per file and
  MAX_FILES live files per item.
- Opening in the browser ("inline") is only for PDF, plain text, CSV and
  PNG/JPEG/GIF/WebP; everything else downloads. Inline responses are sandboxed
  (Content-Security-Policy: sandbox) and never sniffed. HTML and SVG always
  download.
- DELETE archives a file (Julio, or the bot that uploaded it); nothing is
  erased from disk or the database. Every change is an action_events row.
"""
from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path
from typing import Optional

from sqlalchemy import func, insert, select, update

from .actions import ActionError, _emit, _event, _get_row
from .config import settings
from .db import action_files, action_items, as_utc, engine, utcnow

MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 20
INLINE_TYPES = {"application/pdf": "pdf", "text/plain": "text", "text/csv": "text",
                "image/png": "image", "image/jpeg": "image", "image/gif": "image", "image/webp": "image"}
_MAGIC = ((b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
          (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"))


def base_dir() -> Path:
    return Path(settings.data_dir) / "action_files"


def _sniff(data: bytes, filename: str, declared: Optional[str]) -> str:
    """The type we store and serve, from the bytes first; declared types are
    only trusted for plain text without NUL bytes. Anything else is
    application/octet-stream (download only)."""
    for magic, ct in _MAGIC:
        if data.startswith(magic):
            return ct
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    guess = (declared or "").split(";")[0].strip().lower() or (mimetypes.guess_type(filename)[0] or "")
    if guess in ("text/plain", "text/csv") and b"\x00" not in data[:8192]:
        try:
            data[:8192].decode("utf-8")
            return guess
        except UnicodeDecodeError:
            pass
    return "application/octet-stream"


def _file_dict(r) -> dict:
    d = dict(r._mapping)
    d.pop("local_path", None)
    for k in ("created_at", "archived_at"):
        d[k] = as_utc(d[k]).isoformat() if d.get(k) else None
    d["preview"] = INLINE_TYPES.get(d.get("content_type") or "")
    d["archived"] = d["archived_at"] is not None
    return d


def _reset_after_change(conn, row, actor: str, actor_kind: str, event: str, note: str) -> None:
    """A file added or removed is a change to what Julio reviews."""
    values = {"content_version": (row.content_version or 1) + 1, "updated_by": actor, "updated_at": utcnow()}
    reset = row.status in ("approved", "held")
    if reset:
        values.update(status="pending", approved_version=None, notice_version=None)
    conn.execute(update(action_items).where(action_items.c.id == row.id).values(**values))
    _event(conn, row.id, actor, actor_kind, event, from_status=row.status,
           to_status="pending" if reset else row.status,
           note=note + (f" Changed after Julio {row.status} it, so it waits for him again." if reset else ""))
    if reset:
        _emit(conn, "action.staged", _get_row(conn, row.id), actor, {"reason": "files changed after review"})


def upload(action_id: int, filename: str, data: bytes, declared_type: Optional[str], actor: str,
           actor_kind: str) -> dict:
    from .attachments import display_filename, safe_filename, safe_join
    name = display_filename(filename) or "file"
    if not data:
        raise ActionError(422, "The file is empty.")
    if len(data) > MAX_BYTES:
        raise ActionError(413, f"Files are limited to {MAX_BYTES // (1024 * 1024)} MB.")
    ct = _sniff(data, name, declared_type)
    sha = hashlib.sha256(data).hexdigest()
    with engine.begin() as conn:
        row = _get_row(conn, action_id, lock=True)
        if row.archived_at is not None or row.status in ("completed", "skipped"):
            raise ActionError(409, f"This item is {'archived' if row.archived_at else row.status}; "
                                   "files can't be added. Stage a new item.")
        live = conn.execute(select(func.count()).select_from(action_files).where(
            action_files.c.action_id == action_id, action_files.c.archived_at.is_(None))).scalar() or 0
        if live >= MAX_FILES:
            raise ActionError(409, f"An item holds at most {MAX_FILES} files. Remove one first.")
        path = safe_join(base_dir(), str(action_id), f"{sha[:16]}_{safe_filename(name)}")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            tmp = path.with_name(path.name + ".part")
            tmp.write_bytes(data)
            tmp.replace(path)
        fid = conn.execute(insert(action_files).values(
            action_id=action_id, filename=name[:255], content_type=ct, size_bytes=len(data), sha256=sha,
            local_path=str(path), uploaded_by=actor[:64], created_at=utcnow())).inserted_primary_key[0]
        _reset_after_change(conn, row, actor, actor_kind, "file_added", f"Added {name}.")
        return _file_dict(conn.execute(select(action_files).where(action_files.c.id == fid)).first())


def listing(action_id: int, include_archived: bool = False) -> list[dict]:
    with engine.connect() as conn:
        _get_row(conn, action_id)
        q = select(action_files).where(action_files.c.action_id == action_id).order_by(action_files.c.id)
        if not include_archived:
            q = q.where(action_files.c.archived_at.is_(None))
        return [_file_dict(r) for r in conn.execute(q)]


def for_actions(ids: list[int]) -> dict[int, list[dict]]:
    if not ids:
        return {}
    out: dict[int, list[dict]] = {}
    with engine.connect() as conn:
        for r in conn.execute(select(action_files).where(action_files.c.action_id.in_(ids),
                                                         action_files.c.archived_at.is_(None))
                              .order_by(action_files.c.id)):
            out.setdefault(r.action_id, []).append(_file_dict(r))
    return out


def open_file(action_id: int, file_id: int) -> tuple[dict, Path]:
    """(file row, path on disk). Archived files still open (history)."""
    with engine.connect() as conn:
        r = conn.execute(select(action_files).where(action_files.c.id == file_id,
                                                    action_files.c.action_id == action_id)).first()
    if r is None:
        raise ActionError(404, "file not found")
    path = Path(r.local_path)
    root = base_dir().resolve()
    if not path.resolve().is_relative_to(root) or not path.is_file():
        raise ActionError(404, "file missing on disk")
    return _file_dict(r), path


def archive(action_id: int, file_id: int, actor: str, actor_kind: str, is_owner: bool) -> dict:
    with engine.begin() as conn:
        row = _get_row(conn, action_id, lock=True)
        f = conn.execute(select(action_files).where(action_files.c.id == file_id,
                                                    action_files.c.action_id == action_id)).first()
        if f is None:
            raise ActionError(404, "file not found")
        if not is_owner and f.uploaded_by != actor:
            raise ActionError(403, "only Julio or the bot that uploaded it can remove a file")
        if f.archived_at is not None:
            return _file_dict(f)
        if row.status in ("completed", "skipped") or row.archived_at is not None:
            raise ActionError(409, "This item is closed; its files stay as they were.")
        conn.execute(update(action_files).where(action_files.c.id == file_id)
                     .values(archived_at=utcnow(), archived_by=actor[:64]))
        _reset_after_change(conn, row, actor, actor_kind, "file_removed", f"Removed {f.filename}.")
        return _file_dict(conn.execute(select(action_files).where(action_files.c.id == file_id)).first())
