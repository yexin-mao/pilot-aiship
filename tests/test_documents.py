import json
from collections import Counter
from contextlib import contextmanager
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from pypdf import PdfWriter

from freight_agent.documents import OcrError, RemoteOcr, parse_document
from freight_agent.models import SourceBlock


_SYNTHETIC_DEBIT_NOTE = Path(__file__).resolve().parents[1] / "samples" / "synthetic-debit-note.pdf"


def test_assignment_email_routes_supported_attachments():
    samples = Path(__file__).resolve().parents[1] / "笔试题AIAGENT"
    sample = next(samples.glob("*PRE-ALERT*.eml"), None)
    if sample is None:
        pytest.skip("The local assignment email is unavailable.")

    extensions: Counter[str] = Counter()

    def recognize(source: str, data: bytes) -> list[SourceBlock]:
        assert len(data) > 0
        extensions[Path(source).suffix.lower()] += 1
        return [SourceBlock(source=source, location="模拟 OCR", text="测试识别结果")]

    blocks = parse_document(sample.name, sample.read_bytes(), recognize)

    assert extensions == {".pdf": 2, ".jpg": 1}
    assert Counter(
        block.location for block in blocks if not (block.location or "").startswith("PDF 第 ")
    ) == {
        "邮件头": 1,
        "邮件正文": 1,
        "模拟 OCR": 3,
    }


def test_nested_email_preserves_body_and_attachment_sources():
    inner = EmailMessage()
    inner["Subject"] = "Nested instructions"
    inner.set_content(
        "<html><head><title>Ignore</title></head><p>Handling Fee USD 40</p></html>",
        subtype="html",
    )
    inner.add_attachment(
        b"fixture", maintype="application", subtype="pdf", filename="charge.pdf"
    )

    outer = EmailMessage()
    outer["Subject"] = "Freight billing"
    outer.set_content("Please see the attached instructions.")
    outer.add_attachment(inner, filename="nested.eml")
    outer.add_attachment(
        b"unsupported", maintype="application", subtype="octet-stream", filename="notes.bin"
    )

    def recognize(source: str, data: bytes) -> list[SourceBlock]:
        assert data == b"fixture"
        return [SourceBlock(source=source, location="第 1 页", text="Handling Fee USD 35")]

    blocks = parse_document("outer.eml", outer.as_bytes(), recognize)

    assert (blocks[0].source, blocks[0].location) == ("outer.eml", "邮件头")
    body = next(
        block
        for block in blocks
        if block.source == "outer.eml/nested.eml" and block.location == "邮件正文"
    )
    assert body.text == "Handling Fee USD 40"
    assert blocks[-1].source == "outer.eml/nested.eml/charge.pdf"
    assert blocks[-1].location == "第 1 页"


@pytest.mark.parametrize("nested", [False, True])
def test_pdf_keeps_assignment_ocr_and_adds_original_text_evidence(nested):
    pdf = _SYNTHETIC_DEBIT_NOTE.read_bytes()
    filename = "charge.pdf"
    data = pdf
    source = filename
    if nested:
        email = EmailMessage()
        email["Subject"] = "Freight billing"
        email.set_content("Please see the debit note attached.")
        email.add_attachment(pdf, maintype="application", subtype="pdf", filename=filename)
        filename = "billing.eml"
        data = email.as_bytes()
        source = "billing.eml/charge.pdf"

    calls = []

    def recognize(path: str, contents: bytes) -> list[SourceBlock]:
        assert contents == pdf
        calls.append(path)
        return [SourceBlock(source=path, location="OCR 第 1 页", text="Handling Fee")]

    blocks = [block for block in parse_document(filename, data, recognize) if block.source == source]

    assert calls == [source]
    assert [block.location for block in blocks] == ["OCR 第 1 页", "PDF 第 1 页原文"]
    assert blocks[0].text == "Handling Fee"
    assert "Debit Note DN-202609-001" in blocks[1].text
    assert "Document Date: 2026-09-20" in blocks[1].text
    assert "Issuer: Destination Agent" in blocks[1].text
    assert "Recipient: Origin Agent" in blocks[1].text


def test_pdf_without_embedded_text_uses_assignment_ocr():
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    sample = BytesIO()
    writer.write(sample)
    expected = SourceBlock(source="scan.pdf", location="第 1 页", text="图像识别结果")

    assert parse_document("scan.pdf", sample.getvalue(), lambda *_: [expected]) == [expected]


def test_pdf_embedded_text_does_not_hide_assignment_ocr_failure():
    def fail(*_) -> list[SourceBlock]:
        raise OcrError("OCR 服务请求失败。")

    with pytest.raises(OcrError, match="OCR 服务请求失败"):
        parse_document("charge.pdf", _SYNTHETIC_DEBIT_NOTE.read_bytes(), fail)


def test_ocr_posts_assignment_contract_and_preserves_pages():
    lifetime = []

    @contextmanager
    def publish(data: bytes, media_type: str):
        assert data == b"fixture"
        assert media_type == "application/pdf"
        lifetime.append("available")
        try:
            yield "https://example.test/temporary.pdf"
        finally:
            lifetime.append("expired")

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://gateway.pltplt.com/ai/process"
        assert request.method == "POST"
        assert lifetime == ["available"]
        assert json.loads(request.content) == {
            "file": "https://example.test/temporary.pdf",
            "task": "orderChange",
            "callBack": "",
            "taskType": "",
        }
        return httpx.Response(
            200,
            json={"data": {"pages": [
                {"text": "Debit Note", "tables": [[["Handling Fee", "USD 35"]]]},
                {"text": "Second page"},
            ]}},
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        blocks = RemoteOcr(publish, http_client=client)("charge.pdf", b"fixture")

    assert lifetime == ["available", "expired"]
    assert [block.location for block in blocks] == ["第 1 页", "第 2 页"]
    assert [block.source for block in blocks] == ["charge.pdf", "charge.pdf"]
    assert "Debit Note" in blocks[0].text and "Handling Fee" in blocks[0].text
    assert blocks[1].text == "Second page"


@pytest.mark.parametrize("status", [415, 429, 503])
def test_ocr_error_exposes_only_upstream_http_status(status, caplog):
    @contextmanager
    def publish(*_):
        yield "https://example.test/private-file-token"

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="Private OCR gateway response")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(OcrError, match=f"HTTP {status}") as error:
            RemoteOcr(publish, http_client=client)("sample.pdf", b"fixture")

    assert f"OCR gateway returned HTTP {status}" in caplog.text
    assert "private-file-token" not in caplog.text
    assert "Private OCR gateway response" not in f"{error.value}\n{caplog.text}"


@pytest.mark.parametrize(("exception", "message"), [
    (httpx.ConnectTimeout, "连接 OCR 服务超时"),
    (httpx.ReadTimeout, "等待 OCR 服务响应超时"),
    (httpx.ConnectError, "无法连接 OCR 服务"),
    (httpx.RemoteProtocolError, "连接中断或响应异常"),
])
def test_ocr_distinguishes_network_failure(exception, message, caplog):
    @contextmanager
    def publish(*_):
        yield "https://example.test/private-file-token"

    def fail(request: httpx.Request) -> httpx.Response:
        raise exception("Private upstream detail", request=request)

    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(OcrError, match=message) as error:
            RemoteOcr(publish, http_client=client)("sample.pdf", b"fixture")

    assert exception.__name__ in caplog.text
    assert "Private upstream detail" not in f"{error.value}\n{caplog.text}"


@pytest.mark.parametrize("has_charges", [True, False])
def test_ocr_decodes_gateway_document_list(has_charges):
    @contextmanager
    def publish(data: bytes, media_type: str):
        yield "https://example.test/temporary.pdf"

    charge = {"chargeName": "Handling Fee", "amount": 40, "currency": "USD"}
    record = {
        "fileType": "PAI-COLOADER-NOTICE",
        "invoiceNumber": "INV-1" if has_charges else "",
        "mblNumber": "MBL-2" if has_charges else "",
        "ctrList": [],
        "chargeList": [charge] if has_charges else [],
        "hold": {"holdType": "", "holdDate": ""},
        "other": [],
        "suspicious": "N",
        "isDetention": "N",
        "isDemurrage": "N",
        "page_index": [0, 1],
    }
    payload = {
        "data": {"list": [record], "pages_split": [[0, 1]], "orderType": "None"},
        "success": True,
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as client:
        blocks = RemoteOcr(publish, http_client=client)("charge.pdf", b"fixture")

    if not has_charges:
        assert blocks == []
        return

    assert len(blocks) == 1
    assert blocks[0].source == "charge.pdf"
    assert blocks[0].location == "OCR 单据 1，服务页索引 0、1"
    evidence = json.loads(blocks[0].text)
    assert evidence["invoiceNumber"] == "INV-1"
    assert evidence["mblNumber"] == "MBL-2"
    assert evidence["chargeList"] == [charge]
    assert "hold" not in evidence


def test_ocr_keeps_page_text_and_tables_alongside_gateway_list():
    @contextmanager
    def publish(data: bytes, media_type: str):
        yield "https://example.test/temporary.png"

    payload = {
        "success": True,
        "message": "Gateway request completed",
        "data": {
            "message": "Gateway routing metadata",
            "list": [{
                "fileType": "PAI-COLOADER-NOTICE",
                "chargeList": [{"chargeItem": "Handling Fee", "amount": "40.00"}],
                "page_index": [0, 1],
            }],
            "pages_split": [[0, 1]],
            "pages": [{
                "text": "Invoice INV-1\nCurrency: USD",
                "tables": [[["Handling Fee", "USD", "40.00"]]],
                "message": "Gateway page metadata",
            }],
        },
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as client:
        blocks = RemoteOcr(publish, http_client=client)("charge.png", b"fixture")

    assert [block.location for block in blocks] == ["OCR 单据 1，服务页索引 0、1", "第 1 页"]
    assert all(block.source == "charge.png" for block in blocks)
    assert json.loads(blocks[0].text)["chargeList"][0]["amount"] == "40.00"
    assert "Invoice INV-1\nCurrency: USD" in blocks[1].text
    assert '[[["Handling Fee","USD","40.00"]]]' in blocks[1].text
    assert all("Gateway" not in block.text for block in blocks)


def test_sparse_image_ocr_preserves_only_gateway_rows():
    @contextmanager
    def publish(*_):
        yield "https://example.test/temporary.png"

    row = {"chargeItem": "Handling Fee", "amount": "40.00", "chargeCtr": ""}
    payload = {"data": {"list": [{"chargeList": [row]}]}, "success": True}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as client:
        block, = RemoteOcr(publish, http_client=client)("invoice.png", b"fixture")

    assert block.location == "OCR 单据 1"
    assert json.loads(block.text)["chargeList"] == [row]


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"unknown": "unrecognized provider payload"}},
        {"success": False, "data": "provider error"},
    ],
)
def test_ocr_rejects_unsupported_and_failed_responses(payload):
    @contextmanager
    def publish(data: bytes, media_type: str):
        yield "https://example.test/temporary.png"

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(OcrError):
            RemoteOcr(publish, http_client=client)("charge.png", b"fixture")
