"""Dec 22 (PR 3): files behind an Approvals item. Bots upload, Julio opens or
downloads; inline only for safe types; changes send an approved item back to
pending; nothing is erased."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import BOT_TOKEN, OWNER_TOKEN
from scanner import action_files
from scanner import api as api_mod
from scanner.db import action_files as files_table, engine, metadata

BOT = {"Authorization": f"Bearer {BOT_TOKEN}"}
OWNER = {"Authorization": f"Bearer {OWNER_TOKEN}"}
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


@pytest.fixture(autouse=True)
def fresh_db():
    metadata.drop_all(engine)
    metadata.create_all(engine)
    yield


@pytest.fixture
def api():
    return TestClient(api_mod.app)


def _stage(api):
    r = api.post("/actions", headers=BOT, json={"title": "Send 2 RFQs", "summary": "Two RFQs. Send?",
                                                "action_type": "supplier_rfq"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_upload_list_open_and_download(api):
    aid = _stage(api)
    r = api.put(f"/actions/{aid}/files", params={"filename": "rfq.pdf"}, headers={**BOT, "Content-Type": "application/pdf"},
                content=PDF)
    assert r.status_code == 201, r.text
    f = r.json()
    assert f["filename"] == "rfq.pdf" and f["content_type"] == "application/pdf" and f["preview"] == "pdf"
    assert "local_path" not in f
    items = api.get("/actions", headers=OWNER).json()["items"]
    assert items[0]["files"][0]["id"] == f["id"]
    assert api.get(f"/actions/{aid}", headers=OWNER).json()["files"][0]["filename"] == "rfq.pdf"
    inline = api.get(f"/actions/{aid}/files/{f['id']}", params={"inline": "true"}, headers=OWNER)
    assert inline.status_code == 200 and inline.content == PDF
    assert inline.headers["content-type"].startswith("application/pdf")
    assert inline.headers["content-disposition"].startswith("inline")
    csp = inline.headers["content-security-policy"]
    assert "sandbox" not in csp and "object-src 'self'" in csp     # the browser's PDF viewer needs this
    assert inline.headers["x-content-type-options"] == "nosniff"
    dl = api.get(f"/actions/{aid}/files/{f['id']}", headers=OWNER)
    assert dl.headers["content-disposition"].startswith("attachment")
    assert dl.headers["content-type"].startswith("application/octet-stream")


def test_html_and_svg_never_open_inline(api):
    aid = _stage(api)
    for name, body, ct in (("x.html", b"<html><script>alert(1)</script></html>", "text/html"),
                           ("x.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml"),
                           ("fake.pdf", b"<html>not a pdf</html>", "application/pdf")):
        f = api.put(f"/actions/{aid}/files", params={"filename": name}, headers={**BOT, "Content-Type": ct},
                    content=body).json()
        assert f["content_type"] == "application/octet-stream" and f["preview"] is None
        r = api.get(f"/actions/{aid}/files/{f['id']}", params={"inline": "true"}, headers=OWNER)
        assert r.headers["content-disposition"].startswith("attachment")
        assert "sandbox" in r.headers["content-security-policy"]
        assert r.headers["content-type"].startswith("application/octet-stream")


def test_text_and_csv_open_as_text(api):
    aid = _stage(api)
    f = api.put(f"/actions/{aid}/files", params={"filename": "prices.csv"}, headers={**BOT, "Content-Type": "text/csv"},
                content=b"item,qty\nspeaker,12\n").json()
    assert f["preview"] == "text"


def test_file_names_cannot_escape_the_folder(api):
    aid = _stage(api)
    f = api.put(f"/actions/{aid}/files", params={"filename": "../../etc/passwd"}, headers=BOT, content=b"x").json()
    with engine.connect() as c:
        path = c.execute(select(files_table.c.local_path).where(files_table.c.id == f["id"])).scalar()
    assert str(action_files.base_dir().resolve()) in path and ".." not in path


def test_size_and_count_limits(api, monkeypatch):
    aid = _stage(api)
    monkeypatch.setattr(action_files, "MAX_BYTES", 10)
    assert api.put(f"/actions/{aid}/files", params={"filename": "big.txt"}, headers=BOT,
                   content=b"x" * 11).status_code == 413
    monkeypatch.setattr(action_files, "MAX_BYTES", 10_000)
    monkeypatch.setattr(action_files, "MAX_FILES", 1)
    assert api.put(f"/actions/{aid}/files", params={"filename": "a.txt"}, headers=BOT, content=b"a").status_code == 201
    assert api.put(f"/actions/{aid}/files", params={"filename": "b.txt"}, headers=BOT, content=b"b").status_code == 409
    assert api.put(f"/actions/{aid}/files", params={"filename": "e.txt"}, headers=BOT, content=b"").status_code in (409, 422)


def test_a_new_file_sends_an_approved_item_back_to_pending(api):
    aid = _stage(api)
    v = api.get(f"/actions/{aid}", headers=OWNER).json()["content_version"]
    assert api.patch(f"/actions/{aid}", headers=OWNER, json={"status": "approved", "content_version": v}).status_code == 200
    api.put(f"/actions/{aid}/files", params={"filename": "rfq.pdf"}, headers=BOT, content=PDF)
    item = api.get(f"/actions/{aid}", headers=OWNER).json()
    assert item["status"] == "pending" and any(h["event"] == "file_added" for h in item["history"])


def test_only_julio_or_the_uploader_removes_and_nothing_is_erased(api):
    aid = _stage(api)
    f = api.put(f"/actions/{aid}/files", params={"filename": "rfq.pdf"}, headers=OWNER, content=PDF).json()
    assert api.delete(f"/actions/{aid}/files/{f['id']}", headers=BOT).status_code == 403
    r = api.delete(f"/actions/{aid}/files/{f['id']}", headers=OWNER)
    assert r.status_code == 200 and r.json()["archived"] is True
    assert api.get(f"/actions/{aid}/files", headers=OWNER).json()["items"] == []
    assert len(api.get(f"/actions/{aid}/files", params={"include_archived": "true"}, headers=OWNER).json()["items"]) == 1
    assert api.get(f"/actions/{aid}/files/{f['id']}", headers=OWNER).status_code == 200   # still opens


def test_no_uploads_to_a_closed_item(api):
    aid = _stage(api)
    v = api.get(f"/actions/{aid}", headers=OWNER).json()["content_version"]
    api.patch(f"/actions/{aid}", headers=OWNER, json={"status": "skipped", "content_version": v})
    assert api.put(f"/actions/{aid}/files", params={"filename": "a.txt"}, headers=BOT, content=b"a").status_code == 409


def test_files_need_a_login(api):
    aid = _stage(api)
    assert api.get(f"/actions/{aid}/files").status_code == 401
