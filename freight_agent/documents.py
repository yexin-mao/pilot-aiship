"""Document dispatch and the OCR service for PDFs and images."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from contextlib import AbstractContextManager
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
from io import BytesIO
from pathlib import PurePosixPath
from typing import Callable, Iterator

import httpx
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .excel import parse_excel
from .models import SourceBlock
from .word import parse_word


LOGGER = logging.getLogger(__name__)
DEFAULT_OCR_ENDPOINT = "https://gateway.pltplt.com/ai/process"
OCR_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
_OFFICE_READERS = {
    ".xls": parse_excel,
    ".xlsx": parse_excel,
    ".doc": parse_word,
    ".docx": parse_word,
}
_SUPPORTED_SUFFIXES = {*OCR_MEDIA_TYPES, *_OFFICE_READERS, ".eml"}
_ATTACHMENT_SUFFIXES = {
    "application/pdf": ".pdf",
    "application/x-pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/tiff": ".tiff",
    "application/vnd.ms-excel": ".xls",
    "application/x-msexcel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "message/rfc822": ".eml",
    "message/global": ".eml",
}
_OCR_TIMEOUT = httpx.Timeout(300, connect=10)
_PDF_TEXT_ERRORS = (PyPdfError, OSError, ValueError, TypeError, KeyError, IndexError, NotImplementedError, RecursionError)


class DocumentError(ValueError):
    """The submitted document cannot be parsed."""


class OcrError(RuntimeError):
    """The OCR service or its temporary-file provider failed."""


OcrReader = Callable[[str, bytes], list[SourceBlock]]
OcrPublisher = Callable[[bytes, str], AbstractContextManager[str]]


class _HTMLText(HTMLParser):
    _BREAKS = {"br", "div", "li", "p", "tr"}
    _HIDDEN = {"head", "script", "style", "template"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._HIDDEN:
            self.hidden += 1
        if not self.hidden and tag in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN and self.hidden:
            self.hidden -= 1
        if not self.hidden and tag in self._BREAKS:
            self.parts.append("\n")
        if not self.hidden and tag in {"td", "th"}:
            self.parts.append("\t")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)

    def text(self) -> str:
        return "\n".join(line.strip() for line in "".join(self.parts).splitlines() if line.strip())


def _filename(value: str) -> str:
    return PurePosixPath(value.replace("\\", "/")).name


def _attachments(message: EmailMessage) -> Iterator[EmailMessage]:
    for part in message.iter_parts():
        if (
            part.get_content_type() in _ATTACHMENT_SUFFIXES
            or part.get_content_disposition() == "attachment"
            or part.get_filename()
        ):
            yield part
        elif part.is_multipart():
            yield from _attachments(part)


def _body(message: EmailMessage) -> str:
    for mime in ("plain", "html"):
        part = message.get_body(preferencelist=(mime,))
        if part is None:
            continue
        try:
            content = part.get_content(errors="replace")
        except (LookupError, TypeError):
            content = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
        if not isinstance(content, str) or not content.strip():
            continue
        if mime == "html":
            parser = _HTMLText()
            parser.feed(content)
            parser.close()
            content = parser.text()
        if content.strip():
            return content.strip()
    return ""


def _mail_from_bytes(data: bytes) -> EmailMessage:
    try:
        message = BytesParser(policy=policy.default).parsebytes(data)
    except (ValueError, RecursionError) as exc:
        raise DocumentError("无法解析 EML 文件。") from exc
    if not message.keys():
        raise DocumentError("EML 文件缺少邮件头。")
    return message


def _parse_mail(message: EmailMessage, source: str, ocr: OcrReader, blocks: list[SourceBlock]) -> None:
    headers = [
        f"{header}: {value}"
        for header in ("From", "To", "Cc", "Subject", "Date", "Message-ID")
        for value in message.get_all(header, [])
    ]
    if headers:
        blocks.append(SourceBlock(source=source, location="邮件头", text="\n".join(headers)))
    body = _body(message)
    if body:
        blocks.append(SourceBlock(source=source, location="邮件正文", text=body))

    names: set[str] = set()
    for index, part in enumerate(_attachments(message), start=1):
        mime_suffix = _ATTACHMENT_SUFFIXES.get(part.get_content_type(), "")
        name = _filename(part.get_filename() or f"附件-{index}{mime_suffix}")
        suffix = PurePosixPath(name).suffix.lower()
        if suffix not in _SUPPORTED_SUFFIXES and mime_suffix:
            name = f"{name}{mime_suffix}"
            suffix = mime_suffix
        if name in names:
            name = f"{index}-{name}"
            while name in names:
                name = f"{index}-{name}"
        names.add(name)
        attachment_source = f"{source}/{name}"
        if part.get_content_maintype() == "message" and mime_suffix == ".eml":
            nested = part.get_payload()
            if isinstance(nested, list):
                for child in nested:
                    _parse_mail(child, attachment_source, ocr, blocks)
            continue
        if suffix not in _SUPPORTED_SUFFIXES:
            continue
        data = part.get_payload(decode=True)
        if not data:
            raise DocumentError(f"附件没有可解析的内容：{attachment_source}")
        _parse_source(attachment_source, data, ocr, blocks)


def _pdf_text_blocks(source: str, data: bytes) -> list[SourceBlock]:
    if b"%PDF-" not in data[:1024]:
        return []

    blocks = []
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            return []
        for number, page in enumerate(reader.pages, start=1):
            try:
                text = page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False).strip()
            except _PDF_TEXT_ERRORS:
                continue
            if text:
                blocks.append(SourceBlock(source=source, location=f"PDF 第 {number} 页原文", text=text))
    except _PDF_TEXT_ERRORS:
        # The OCR result remains available if the embedded text cannot be read.
        pass
    return blocks


def _parse_source(source: str, data: bytes, ocr: OcrReader, blocks: list[SourceBlock]) -> None:
    suffix = PurePosixPath(source).suffix.lower()
    if suffix == ".eml":
        start = len(blocks)
        _parse_mail(_mail_from_bytes(data), source, ocr, blocks)
        if len(blocks) == start:
            raise DocumentError("EML 文件没有可解析的正文、邮件头或附件。")
    elif suffix == ".pdf":
        try:
            blocks.extend(ocr(source, data))
        finally:
            blocks.extend(_pdf_text_blocks(source, data))
    elif suffix in OCR_MEDIA_TYPES:
        blocks.extend(ocr(source, data))
    elif reader := _OFFICE_READERS.get(suffix):
        try:
            blocks.extend(reader(source, data))
        except ValueError as exc:
            raise DocumentError(f"无法解析「{source}」：{exc}") from exc
    else:
        raise DocumentError("文件格式不受支持，请上传 EML、PDF、图片、XLS/XLSX 或 DOC/DOCX。")


def parse_document(
    filename: str, data: bytes, ocr: OcrReader, *, collected: list[SourceBlock] | None = None,
) -> list[SourceBlock]:
    """Read an uploaded document into source-labeled text blocks."""
    if not data:
        raise DocumentError("上传文件为空。")
    blocks = collected if collected is not None else []
    _parse_source(_filename(filename), data, ocr, blocks)
    return blocks


def _key(value: str) -> str:
    return "".join(char for char in value.casefold() if char.isalnum())


def _page_location(value: dict[str, object], fallback: str | None) -> str | None:
    for name in ("page", "pagenumber", "pageno", "pageindex"):
        number = value.get(name)
        if isinstance(number, str) and number.isdecimal():
            number = int(number)
        if type(number) is int and number >= 0:
            return f"第 {number + 1 if name == 'pageindex' or number == 0 else number} 页"
    return fallback


def _text_parts(value: object) -> Iterator[str]:
    if isinstance(value, str) and value.strip():
        yield value.strip()
    elif isinstance(value, list):
        for item in value:
            yield from _text_parts(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if _key(key) in {"text", "content", "value", "word", "label", "linetext"}:
                yield from _text_parts(item)


def _structured_text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list)) and value:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return ""


_GATEWAY_METADATA = {
    "filetype", "pageindex", "suspicious", "isdetention", "isdemurrage", "ordertype",
}


def _has_content(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_has_content(child) for child in value.values())
    if isinstance(value, list):
        return any(_has_content(child) for child in value)
    return value is not None


def _gateway_content(payload: object, source: str) -> list[SourceBlock] | None:
    if not isinstance(payload, dict) or not isinstance(data := payload.get("data"), dict):
        return None
    records = data.get("list")
    if not isinstance(records, list):
        return None
    recognized = "pages_split" in data or any(
        isinstance(record, dict) and {"fileType", "chargeList", "page_index"}.intersection(record)
        for record in records
    )
    if not recognized:
        return None

    blocks: list[SourceBlock] = []
    for index, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            raise OcrError("OCR 返回的单据列表格式无效。")
        content = {key: value for key, value in record.items() if _has_content(value)}
        if all(_key(key) in _GATEWAY_METADATA for key in content):
            continue

        location = f"OCR 单据 {index}"
        raw_pages = record.get("page_index")
        if isinstance(raw_pages, list):
            pages = [str(page) for page in raw_pages if type(page) is int and page >= 0]
            if pages:
                location += "，服务页索引 " + "、".join(pages)
        blocks.append(SourceBlock(source=source, location=location, text=_structured_text(content)))
    return blocks


def _ocr_content(payload: object, source: str) -> list[SourceBlock]:
    by_location: dict[str | None, list[str]] = defaultdict(list)

    def visit(value: object, location: str | None = None) -> None:
        if isinstance(value, list):
            for item in value:
                visit(item, location)
            return
        if isinstance(value, str):
            if value.strip():
                by_location[location].append(value.strip())
            return
        if not isinstance(value, dict):
            return
        fields = {_key(key): item for key, item in value.items()}
        location = _page_location(fields, location)
        pages = fields.get("pages")
        if isinstance(pages, list):
            for index, page in enumerate(pages, start=1):
                visit(page, f"第 {index} 页")
        for name in ("markdown", "pagemarkdown", "text", "fulltext", "ocrtext", "rectexts", "content"):
            text = "\n".join(_text_parts(fields.get(name)))
            if text:
                by_location[location].append(text)
                break
        for name in ("table", "tables", "rows", "lineitems", "extractedfields", "structureddata"):
            text = _structured_text(fields.get(name))
            if text:
                by_location[location].append(text)
        for name in (
            "data", "result", "results", "ocrresult", "ocrresults", "prunedresult",
            "document", "blocks", "paragraphs", "lines", "images", "words",
        ):
            if name in fields:
                visit(fields[name], location)

    visit(payload)
    return [
        SourceBlock(source=source, location=location, text="\n".join(dict.fromkeys(parts)))
        for location, parts in by_location.items()
    ]


def _reported_failure(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    fields = {_key(key): value for key, value in payload.items()}
    status = str(fields.get("status", "")).casefold()
    code = str(fields.get("code", ""))
    return (
        fields.get("success") in (False, "false")
        or status in {"error", "failed", "failure", "rejected"}
        or (code.isdecimal() and int(code) >= 400)
    )


class RemoteOcr:
    """POST the assignment's OCR request and preserve the document source."""

    def __init__(
        self,
        publish: OcrPublisher,
        endpoint: str = DEFAULT_OCR_ENDPOINT,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.publish = publish
        self.endpoint = endpoint
        self.http_client = http_client

    def __call__(self, filename: str, data: bytes) -> list[SourceBlock]:
        media_type = OCR_MEDIA_TYPES[PurePosixPath(filename).suffix.lower()]
        post = self.http_client.post if self.http_client is not None else httpx.post
        try:
            with self.publish(data, media_type) as url:
                response = post(
                    self.endpoint,
                    json={"file": url, "task": "orderChange", "callBack": "", "taskType": ""},
                    timeout=_OCR_TIMEOUT,
                )
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            LOGGER.warning("OCR gateway returned HTTP %d.", status_code)
            if status_code == 429:
                raise OcrError("OCR 服务请求过多（HTTP 429），请稍后重试。") from exc
            if status_code >= 500:
                raise OcrError(f"OCR 服务端处理失败（HTTP {status_code}），请稍后重试。") from exc
            raise OcrError(f"OCR 服务返回 HTTP {status_code}，未接受本次请求。") from exc
        except httpx.RequestError as exc:
            LOGGER.warning("OCR gateway request failed: %s.", type(exc).__name__)
            if isinstance(exc, httpx.ConnectTimeout):
                raise OcrError("连接 OCR 服务超时。") from exc
            if isinstance(exc, httpx.TimeoutException):
                raise OcrError("等待 OCR 服务响应超时。") from exc
            if isinstance(exc, httpx.ConnectError):
                raise OcrError("无法连接 OCR 服务，请检查网络或稍后重试。") from exc
            raise OcrError("与 OCR 服务通信时连接中断或响应异常。") from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise OcrError("OCR 服务返回的数据不是有效 JSON。") from exc

        if _reported_failure(payload):
            raise OcrError("OCR 服务未能识别该文件。")
        documents = _gateway_content(payload, filename)
        blocks = _ocr_content(payload, filename)
        if documents is not None:
            return documents + blocks
        if not blocks:
            raise OcrError("OCR 返回结果中没有可识别的文字或表格。")
        return blocks
