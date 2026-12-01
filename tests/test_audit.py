import json
from email.message import EmailMessage
from pathlib import Path

from fastapi.testclient import TestClient

from freight_agent.demo import SAMPLE_DIR
from freight_agent.documents import OcrError
from freight_agent.extraction import ExtractionError
from freight_agent.main import create_app
from freight_agent.models import SourceBlock
from freight_agent.settings import Settings


def _mail() -> bytes:
    mail = EmailMessage()
    mail["From"] = "sender@example.com"
    mail["Subject"] = "Archive test"
    mail.set_content("First line\n\nUnquoted later paragraph 其他文字\n")
    return mail.as_bytes()


def test_audit_keeps_all_parsed_text_and_standard_result(tmp_path: Path):
    settings = Settings(audit_dir=tmp_path / "audit")
    with TestClient(create_app(settings)) as client:
        response = client.post("/api/process", files={
            "file": ("amendment.eml", (SAMPLE_DIR / "amendment.eml").read_bytes()),
            "existing_bills": ("existing_bills.json", (SAMPLE_DIR / "existing_bills.json").read_bytes()),
        })
    assert response.status_code == 200
    assert response.json()[0]["operation"] == "UPDATE"
    audit_id = response.headers["X-Freight-Audit-Id"]
    assert len(audit_id) == 43

    # A fresh app can download the same record from the local archive.
    with TestClient(create_app(settings)) as client:
        downloaded = client.get(f"/api/audits/{audit_id}")
    assert downloaded.status_code == 200
    assert downloaded.headers["cache-control"] == "no-store"
    assert "attachment" in downloaded.headers["content-disposition"]
    audit = downloaded.json()
    assert audit["audit_id"] == audit_id
    assert audit["filename"] == "amendment.eml"
    assert audit["mode"] == "demo"
    assert audit["status"] == "completed"
    assert audit["results"] == response.json()
    assert any(block["location"] == "邮件头" and "From:" in block["text"] for block in audit["source_blocks"])
    assert any(block["source"].endswith(".pdf") and "Document Date:" in block["text"]
               for block in audit["source_blocks"])

    path = settings.audit_dir / f"{audit_id}.json"
    assert downloaded.content == path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600


def test_audit_keeps_unquoted_text_if_model_fails_after_parsing(tmp_path: Path):
    def broken_extractor(_sources):
        raise ExtractionError("Simulated model failure")

    settings = Settings(audit_dir=tmp_path / "audit")
    with TestClient(create_app(settings, extractor=broken_extractor)) as client:
        response = client.post("/api/process", files={"file": ("source.eml", _mail())})
        assert response.status_code == 502
        audit_id = response.headers["X-Freight-Audit-Id"]
        audit = client.get(f"/api/audits/{audit_id}").json()

    assert audit["mode"] == "live"
    assert audit["status"] == "failed"
    assert audit["error"] == "ExtractionError"
    assert audit["failure_stage"] == "extraction"
    assert audit["results"] is None
    source = next(block for block in audit["source_blocks"] if block["location"] == "邮件正文")
    assert source["text"] == "First line\n\nUnquoted later paragraph 其他文字"


def test_archive_keeps_partial_mail_sources_when_attachment_ocr_fails(tmp_path: Path):
    mail = EmailMessage()
    mail["Subject"] = "Partial archive test"
    mail.set_content("Keep this body")
    mail.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="first.pdf")
    mail.add_attachment(b"image", maintype="image", subtype="png", filename="second.png")

    def ocr(name, _data):
        if name.endswith("second.png"):
            raise OcrError("Simulated OCR failure")
        return [SourceBlock(source=name, location="第 1 页", text="First attachment OCR result")]

    def never_extract(_sources):
        raise AssertionError("A partial document must not generate ledger operations")

    settings = Settings(audit_dir=tmp_path / "audit")
    with TestClient(create_app(settings, extractor=never_extract, ocr=ocr)) as client:
        response = client.post("/api/process", files={"file": ("mail.eml", mail.as_bytes())})
        assert response.status_code == 502
        audit_id = response.headers["X-Freight-Audit-Id"]
        audit = client.get(f"/api/audits/{audit_id}").json()

    assert audit["status"] == "failed"
    assert audit["error"] == "OcrError"
    assert audit["failure_stage"] == "parse"
    assert audit["results"] is None
    assert [block["location"] for block in audit["source_blocks"]] == ["邮件头", "邮件正文", "第 1 页"]
    assert audit["source_blocks"][1]["text"] == "Keep this body"
    assert audit["source_blocks"][2]["source"] == "mail.eml/first.pdf"


def test_archive_missing_and_unsafe_ids_are_not_downloadable(tmp_path: Path):
    secret_file = tmp_path / "other.json"
    secret_file.write_text(json.dumps({"outside": True}), encoding="utf-8")
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    symlink_id = "s" * 43
    (audit_dir / f"{symlink_id}.json").symlink_to(secret_file)
    with TestClient(create_app(Settings(audit_dir=audit_dir))) as client:
        for audit_id in ("unknown", "x" * 43, symlink_id, "%2e%2e%2fother.json"):
            response = client.get(f"/api/audits/{audit_id}")
            assert response.status_code == 404
            assert "outside" not in response.text


def test_successful_processing_reports_audit_write_failure(tmp_path: Path):
    unavailable = tmp_path / "regular-file"
    unavailable.touch()
    app = create_app(Settings(audit_dir=unavailable), extractor=lambda _sources: [])
    with TestClient(app) as client:
        result = client.post("/api/process", files={"file": ("source.eml", _mail())})
    assert result.status_code == 500
    assert "原文留存" in result.json()["detail"]
    assert "X-Freight-Audit-Id" not in result.headers
