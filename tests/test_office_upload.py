import io
import subprocess
from email.message import EmailMessage

import openpyxl
import pytest
import xlwt
from docx import Document
from fastapi.testclient import TestClient

from freight_agent.main import create_app
from freight_agent.models import ChargeCandidate, Evidence
from freight_agent.settings import Settings
from freight_agent.word import find_libreoffice


HEADER = ("费用名称", "币种", "金额")
CHARGE = ("Handling Fee", "USD", "52.50")
REFERENCE = "Invoice INV-OFFICE-001"
DIRECTION = "Origin Agent pays Destination Agent"


def _workbook(suffix):
    rows = [(REFERENCE,), (DIRECTION,), HEADER, CHARGE]
    stream = io.BytesIO()
    if suffix == "xls":
        workbook = xlwt.Workbook()
        sheet = workbook.add_sheet("费用明细")
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                sheet.write(row, column, value)
    else:
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "费用明细"
        for values in rows:
            sheet.append(values)
    workbook.save(stream)
    return stream.getvalue()


def _word_document(suffix, directory):
    document = Document()
    document.add_paragraph(REFERENCE)
    document.add_paragraph(DIRECTION)
    table = document.add_table(rows=2, cols=3)
    table.style = "Table Grid"
    for row, values in zip(table.rows, (HEADER, CHARGE), strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    document.add_paragraph("End of statement")
    if suffix == "docx":
        stream = io.BytesIO()
        document.save(stream)
        return stream.getvalue()

    converter = find_libreoffice()
    if converter is None:
        pytest.skip("LibreOffice is required to generate a legacy DOC fixture.")
    docx_path = directory / "invoice.docx"
    document.save(docx_path)
    profile = directory / "profile"
    subprocess.run(
        [converter, f"-env:UserInstallation={profile.as_uri()}", "--headless", "--convert-to",
         "doc:MS Word 97", "--outdir", str(directory), str(docx_path)],
        check=True, capture_output=True, timeout=30,
    )
    content = docx_path.with_suffix(".doc").read_bytes()
    assert content.startswith(bytes.fromhex("D0CF11E0A1B11AE1"))
    return content


@pytest.fixture(scope="module", params=("xls", "xlsx", "doc", "docx"))
def office_file(request, tmp_path_factory):
    suffix = request.param
    if suffix in {"xls", "xlsx"}:
        data = _workbook(suffix)
    else:
        data = _word_document(suffix, tmp_path_factory.mktemp("office-upload"))
    return f"发票.{suffix.upper()}", data


def _invoice_message(subject):
    message = EmailMessage()
    message["Subject"] = subject
    message.set_content("Please see the attached invoice.")
    return message


def _submit_file(filename, payload, expected_source, location_fragment):
    def fake_ocr(_name, _contents):
        pytest.fail("Office attachments must not be passed to OCR.")

    def extract(blocks):
        parsed = [block for block in blocks if block.source == expected_source]
        row = next(block for block in parsed if "Handling Fee" in block.text and "52.5" in block.text)
        reference = next(block for block in parsed if REFERENCE in block.text)
        direction = next(block for block in parsed if DIRECTION in block.text)
        assert location_fragment in row.location
        quotes = {
            "document_type": (reference, REFERENCE),
            "reference_no": (reference, REFERENCE),
            "charge_item": (row, "Handling Fee"),
            "currency": (row, "USD"),
            "amount": (row, "52.5"),
            "payer": (direction, DIRECTION),
            "payee": (direction, DIRECTION),
        }
        return [ChargeCandidate(
            document_type="Invoice", reference_no="INV-OFFICE-001", charge_item="Handling Fee",
            amount="52.50", currency="USD", payer="Origin Agent", payee="Destination Agent",
            evidence=[Evidence(field=field, source=block.source, location=block.location, quote=quote)
                      for field, (block, quote) in quotes.items()],
        )]

    app = create_app(Settings(accounting_entity="Origin Agent"), extractor=extract, ocr=fake_ocr)
    with TestClient(app) as client:
        response = client.post("/api/process", files={"file": (filename, payload)})
    assert response.status_code == 200, response.json()
    bill, = response.json()
    assert bill["operation"] == "CREATE"
    assert bill["document_info"]["reference_no"] == "INV-OFFICE-001"
    assert bill["charge_details"] == {
        "charge_item": "Handling Charge", "amount": 52.50, "currency": "USD", "payment_term": None,
    }
    assert bill["financial_attributes"]["posting_type"] == "AP"
    assert any(expected_source in note and location_fragment in note for note in bill["audit_trail"]["ai_reasoning"])


def test_upload_office_document_directly(office_file):
    filename, payload = office_file
    location_fragment = "费用明细" if filename.endswith((".XLS", ".XLSX")) else "表格"
    _submit_file(filename, payload, filename, location_fragment)


def test_upload_office_document_inside_nested_email(office_file):
    filename, payload = office_file
    inner = _invoice_message("Invoice")
    subtype = "msword" if filename.endswith(".DOC") else "octet-stream"
    inner.add_attachment(payload, maintype="application", subtype=subtype, filename=filename)
    outer = _invoice_message("Forwarded invoice")
    outer.add_attachment(inner, filename="inner.eml")
    location_fragment = "费用明细" if filename.endswith((".XLS", ".XLSX")) else "表格"
    _submit_file("outer.eml", outer.as_bytes(), f"outer.eml/inner.eml/{filename}", location_fragment)


def test_upload_email_with_office_mime_type_and_no_attachment_filename():
    message = _invoice_message("Invoice")
    message.add_attachment(
        _workbook("xlsx"), maintype="application", subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    _submit_file("notice.eml", message.as_bytes(), "notice.eml/附件-1.xlsx", "费用明细")


def test_upload_email_with_corrupt_office_attachment_reports_filename():
    message = _invoice_message("Invoice")
    message.add_attachment(b"Bad Excel file", maintype="application", subtype="octet-stream", filename="broken.xlsx")
    app = create_app(Settings(), extractor=lambda _blocks: pytest.fail("Invalid document reached extraction."))
    with TestClient(app) as client:
        response = client.post("/api/process", files={"file": ("invoice.eml", message.as_bytes())})
    assert response.status_code == 422
    assert "invoice.eml/broken.xlsx" in response.json()["detail"]
