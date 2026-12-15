"""Model bake-off: inputs, the Gemini call (faked), scoring and the results files.
Gemini is faked with httpx.MockTransport; nothing leaves the machine."""
import json

import httpx
import pytest
from sqlalchemy import insert

from scanner import bakeoff
from scanner.config import settings
from scanner.db import engine, metadata, notice_documents, utcnow

KEY = "test-gemini-key-do-not-print"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    metadata.drop_all(engine)
    metadata.create_all(engine)
    monkeypatch.setattr(settings, "gemini_api_key", KEY)
    yield


def gemini(answers: dict, seen: list):
    """answers: model id -> list of requirement texts (or an int HTTP error code)."""
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        model = request.url.path.rsplit("/", 1)[1].split(":")[0]
        ans = answers[model]
        if isinstance(ans, int):
            return httpx.Response(ans, json={"error": {"message": "quota exceeded"}})
        body = json.dumps({"requirements": [{"text": t, "source": "SOW p.1"} for t in ans]})
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}, {"text": body}]},
                            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 100_000, "candidatesTokenCount": 4_000,
                              "thoughtsTokenCount": 6_000}})
    return httpx.Client(transport=httpx.MockTransport(handler))


def package(tmp_path):
    d = tmp_path / "pkg"
    d.mkdir()
    (d / "sow.txt").write_text("Install carpet tile in Building 4. Contractor must hold a Georgia license.")
    (d / "solicitation.pdf").write_bytes(b"%PDF-1.4 fake pdf bytes")
    (d / "photo.jpg").write_bytes(b"\xff\xd8\xff")
    return d


def test_folder_run_scores_and_writes_results(tmp_path):
    key = tmp_path / "key.txt"
    key.write_text("# answer key\n1. Hold a Georgia contractor license\n- Register in SAM.gov\n"
                   "Install carpet tile in Building 4\n")
    seen = []
    client = gemini({"gemini-4-neon": ["Hold a Georgia contractor license", "Register in SAM.gov",
                                       "Install carpet tile in Building 4"],
                     "gemini-4-hydrogen": ["Install carpet tile in Building 4", "Provide a 100% payment bond"]},
                    seen)
    out = tmp_path / "out"
    summary = bakeoff.run(folder=package(tmp_path), answer_key=key, out_dir=out, client=client,
                          echo=lambda _s: None)

    neon, hydrogen = summary["runs"]
    assert neon["score"]["found"] == 3 and neon["score"]["missed"] == 0 and neon["score"]["made_up"] == 0
    assert hydrogen["score"]["found"] == 1 and hydrogen["score"]["missed"] == 2
    assert hydrogen["score"]["made_up"] == 1 and hydrogen["score"]["score"] == 1 - 2 - 1
    # output tokens include thinking; Neon $3 in / $15 out per million
    assert neon["output_tokens"] == 10_000
    assert neon["cost_usd"] == pytest.approx(0.3 + 0.15)
    assert hydrogen["cost_usd"] == pytest.approx(0.15 + 0.075)
    assert summary["skipped"] == ["photo.jpg"]

    # same request to both models; the PDF goes as a PDF, the text file as text
    assert len(seen) == 2 and seen[0].content == seen[1].content
    sent = json.loads(seen[0].content)["contents"][0]["parts"]
    assert any(p.get("inlineData", {}).get("mimeType") == "application/pdf" for p in sent)
    assert any("Georgia license" in p.get("text", "") for p in sent)

    # the key goes in a header only, and never into the results
    for r in seen:
        assert r.headers["x-goog-api-key"] == KEY and KEY not in str(r.url)
    files = list(out.iterdir())
    assert {f.suffix for f in files} == {".json", ".md"}
    for f in files:
        assert KEY not in f.read_text()
    md = next(f for f in files if f.suffix == ".md").read_text()
    assert "Provide a 100% payment bond" in md and "Made up" in md


def test_one_model_failing_does_not_stop_the_other(tmp_path):
    client = gemini({"gemini-4-neon": 429, "gemini-4-hydrogen": ["Install carpet tile"]}, [])
    summary = bakeoff.run(folder=package(tmp_path), out_dir=tmp_path / "out", client=client,
                          echo=lambda _s: None)
    neon, hydrogen = summary["runs"]
    assert "HTTP 429" in neon["error"] and KEY not in neon["error"]
    assert hydrogen["requirements"][0]["text"] == "Install carpet tile"
    assert "score" not in hydrogen


def test_needs_key_and_one_input(tmp_path, monkeypatch):
    with pytest.raises(bakeoff.BakeoffError, match="either --notice or --folder"):
        bakeoff.run(out_dir=tmp_path)
    monkeypatch.setattr(settings, "gemini_api_key", "")
    with pytest.raises(bakeoff.BakeoffError, match="GEMINI_API_KEY"):
        bakeoff.run(folder=package(tmp_path), out_dir=tmp_path)


def test_notice_falls_back_to_stored_text_when_sam_is_unreachable(tmp_path):
    # conftest blocks SAM.gov, so listing the files fails like an outage would
    with engine.begin() as conn:
        conn.execute(insert(notice_documents).values(
            notice_id="n1", resource_id="r1", name="sow.pdf", kind="file", file_type="pdf",
            status="ok", text="Remove carpet and install LVT in the clinic.", chars=44,
            posted_at=utcnow()))
    parts, skipped = bakeoff.parts_from_notice("n1")
    assert len(parts) == 1 and parts[0].kind == "text" and "install LVT" in parts[0].text
    assert any("already extracted" in s for s in skipped)


def test_large_package_sends_overflow_pdfs_as_text(monkeypatch):
    monkeypatch.setattr(bakeoff, "MAX_INLINE_BYTES", 10)
    monkeypatch.setattr(bakeoff.documents, "extract_text", lambda data, ftype: "pdf text")
    parts = bakeoff.fit_inline([bakeoff.Part("a.pdf", "pdf", data=b"12345678"),
                                bakeoff.Part("b.pdf", "pdf", data=b"12345678")])
    assert parts[0].kind == "pdf" and parts[1].kind == "text" and parts[1].text == "pdf text"


def test_matching_ignores_numbering_and_small_wording_changes():
    sc = bakeoff.score(["Offeror must attend the site visit on Jan 5"],
                       ["Attend the site visit on Jan 5", "Submit SF 1449"])
    assert sc["found"] == 1 and sc["missed"] == 1 and sc["made_up"] == 0


def test_cli_folder_run_needs_no_database(tmp_path, monkeypatch, capsys):
    from scanner import cli
    calls = {}
    monkeypatch.setattr(bakeoff, "run", lambda **kw: calls.update(kw))
    cli.main(["bakeoff", "--folder", str(tmp_path), "--models", "gemini-4-neon"])
    assert calls["folder"] == tmp_path and calls["models"] == ("gemini-4-neon",)


def test_notice_accepts_a_solicitation_number(tmp_path):
    from datetime import timedelta
    from scanner.db import opportunities
    with engine.begin() as conn:
        for nid, days in (("old-id", 10), ("new-id", 1)):
            conn.execute(insert(opportunities).values(
                notice_id=nid, solicitation_number="1305M3TEST", title="Carpet replacement",
                posted_at=utcnow() - timedelta(days=days)))
        conn.execute(insert(notice_documents).values(
            notice_id="new-id", resource_id="r1", name="rfq.pdf", kind="file", file_type="pdf",
            status="ok", text="Quotes due by email.", chars=20, posted_at=utcnow()))
    parts, _ = bakeoff.parts_from_notice("1305M3TEST")
    assert parts and parts[0].name.startswith("new-id")


def test_notice_lists_files_from_the_newest_posting(monkeypatch):
    # After amendments SAM.gov lists the whole package under the newest posting's id;
    # the scanner's permanent id is the first posting's.
    from scanner.db import opportunities
    with engine.begin() as conn:
        conn.execute(insert(opportunities).values(
            notice_id="first-post", sam_notice_id="amendment-2", solicitation_number="1305M327Q0043",
            title="Carpet replacement", posted_at=utcnow()))
    asked = []

    def list_resources(_c, sam_id):
        asked.append(sam_id)
        return [{"resourceId": "r9", "name": "Amendment 0002.txt", "type": "file"}]
    monkeypatch.setattr(bakeoff.documents, "list_resources", list_resources)
    monkeypatch.setattr(bakeoff.documents, "_download",
                        lambda _c, rid: b"The due date is extended to December 14. " * 10)
    for ref in ("1305M327Q0043", "first-post"):
        parts, _ = bakeoff.parts_from_notice(ref)
        assert parts and parts[0].name == "Amendment 0002.txt"
    assert asked == ["amendment-2", "amendment-2"]
