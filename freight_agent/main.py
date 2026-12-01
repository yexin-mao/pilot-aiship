import logging
import secrets
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Annotated
from urllib.parse import urlsplit

import simplejson
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .audit import AUDIT_ID_HEADER, AuditRun, AuditWriteError, find_audit
from .billing import decide_bills, invalid_existing_field
from .demo import DEMO_COMPANY, SAMPLE_DIR, extract_demo, read_demo_pdf
from .documents import DocumentError, OcrError, OcrReader, RemoteOcr, parse_document
from .extraction import DeepSeekExtractor, ExtractionError, Extractor, validate_evidence
from .models import SourceBlock
from .settings import Settings
from .source_recovery import recover_charge_candidates


LOGGER = logging.getLogger(__name__)
WEB_DIR = Path(__file__).with_name("web")
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
MAX_LEDGER_BYTES = 5 * 1024 * 1024
MAX_SOURCE_CHARACTERS = 150_000


class ConfigurationError(RuntimeError):
    pass


class AccountingJSONResponse(JSONResponse):
    def render(self, content: object) -> bytes:
        return simplejson.dumps(content, ensure_ascii=False, use_decimal=True).encode("utf-8")


class TemporaryOcrFiles:
    def __init__(self, public_base_url: str):
        self.public_base_url = public_base_url
        self._files: dict[str, tuple[float, bytes, str]] = {}
        self._lock = Lock()

    @contextmanager
    def publish(self, data: bytes, media_type: str):
        try:
            address = urlsplit(self.public_base_url)
        except ValueError as exc:
            raise ConfigurationError("OCR_PUBLIC_BASE_URL 不是有效的服务地址。") from exc
        if address.scheme not in {"https", "http"} or not address.hostname or address.query or address.fragment:
            raise ConfigurationError("请配置 OCR_PUBLIC_BASE_URL，填写 OCR 服务可访问的应用地址。")
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._files[token] = (time.monotonic() + 600, data, media_type)
        try:
            yield f"{self.public_base_url}/api/ocr-files/{token}"
        finally:
            with self._lock:
                self._files.pop(token, None)

    def get(self, token: str) -> tuple[bytes, str] | None:
        with self._lock:
            item = self._files.get(token)
            if item is None:
                return None
            expires, data, media_type = item
            if expires <= time.monotonic():
                self._files.pop(token, None)
                return None
            return data, media_type


def _load_existing(data: bytes | None) -> list[dict]:
    if data is None:
        return []
    try:
        records = simplejson.loads(data.decode("utf-8-sig"), use_decimal=True)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "已有账单必须是有效的 UTF-8 JSON。") from exc
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise HTTPException(422, "已有账单 JSON 必须是对象数组。")
    for index, record in enumerate(records, start=1):
        if field := invalid_existing_field(record):
            raise HTTPException(422, f"已有账单第 {index} 条的 {field} 字段类型不正确。")
    return records


def _process_document(
    filename: str, data: bytes, existing: list[dict], ocr: OcrReader,
    extract: Extractor, accounting_entity: str | None, aliases: tuple[str, ...],
    audit: AuditRun | None = None,
) -> list[dict]:
    sources: list[SourceBlock] = []
    stage = "parse"
    try:
        parse_document(filename, data, ocr, collected=sources)
        results = []
        if sources:
            if sum(len(source.text) for source in sources) > MAX_SOURCE_CHARACTERS:
                raise DocumentError("文档文本超过 MVP 的单次处理上限，请拆成多个文件上传。")
            stage = "extraction"
            candidates = validate_evidence(extract(sources), sources)
            candidates = recover_charge_candidates(candidates, sources)
            stage = "billing"
            results = decide_bills(candidates, existing, accounting_entity, aliases)
    except Exception as exc:
        if audit is not None:
            try:
                audit.save(sources, results=None, error=type(exc).__name__, failure_stage=stage)
            except AuditWriteError:
                LOGGER.warning("Could not save parsed sources after failed processing.")
        raise
    if audit is not None:
        audit.save(sources, results)
    return results


def create_app(
    settings: Settings | None = None, *, extractor: Extractor | None = None, ocr: OcrReader | None = None,
) -> FastAPI:
    settings = settings if settings is not None else Settings.from_env()
    app = FastAPI(title="Pilot Aiship 航运账单助手")
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
    temporary_files = TemporaryOcrFiles(settings.ocr_public_base_url)
    remote_ocr = ocr if ocr is not None else RemoteOcr(temporary_files.publish, settings.ocr_endpoint)
    live_extractor = extractor if extractor is not None else (
        DeepSeekExtractor(settings.deepseek_api_key, settings.deepseek_model) if settings.deepseek_api_key else None
    )
    demo_email = (SAMPLE_DIR / "amendment.eml").read_bytes()

    @app.get("/", include_in_schema=False)
    async def home():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/samples/{filename}", include_in_schema=False)
    async def sample(filename: str):
        if filename not in {"amendment.eml", "existing_bills.json"}:
            raise HTTPException(404)
        media_type = "message/rfc822" if filename.endswith(".eml") else "application/json"
        return FileResponse(SAMPLE_DIR / filename, media_type=media_type)

    @app.get("/api/ocr-files/{token}", include_in_schema=False)
    async def ocr_file(token: str):
        item = temporary_files.get(token)
        if item is None:
            raise HTTPException(404)
        data, media_type = item
        return Response(data, media_type=media_type, headers={"Cache-Control": "no-store"})

    @app.get("/api/audits/{audit_id}", include_in_schema=False)
    def download_audit(audit_id: str):
        path = find_audit(settings.audit_dir, audit_id) if settings.audit_dir is not None else None
        if path is None:
            raise HTTPException(404, "未找到原文留存记录。", headers={"Cache-Control": "no-store"})
        return FileResponse(path, media_type="application/json", filename=f"audit-{audit_id}.json",
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/process", response_class=AccountingJSONResponse)
    async def process(
        file: Annotated[UploadFile, File(description="待处理文件")],
        existing_bills: Annotated[UploadFile | None, File(description="可选的已有账单 JSON")] = None,
    ):
        contents = await file.read(MAX_DOCUMENT_BYTES + 1)
        existing_contents = await existing_bills.read(MAX_LEDGER_BYTES + 1) if existing_bills else None
        if len(contents) > MAX_DOCUMENT_BYTES or (
            existing_contents is not None and len(existing_contents) > MAX_LEDGER_BYTES
        ):
            raise HTTPException(413, "待处理文件上限为 20 MB，已有账单上限为 5 MB。")
        if not contents:
            raise HTTPException(422, "上传文件为空。")
        existing = _load_existing(existing_contents)
        filename = file.filename or ""
        is_demo = filename.lower().endswith(".eml") and contents == demo_email
        if not is_demo and live_extractor is None:
            raise HTTPException(503, "请在项目的 .env 中填写 DEEPSEEK_API_KEY，然后重启服务。")
        active_ocr = read_demo_pdf if is_demo else remote_ocr
        active_extractor = extract_demo if is_demo else live_extractor
        entity = DEMO_COMPANY if is_demo else settings.accounting_entity
        aliases = () if is_demo else settings.accounting_aliases
        mode = "demo" if is_demo else "live"
        audit = AuditRun(settings.audit_dir, filename, mode) if settings.audit_dir is not None else None

        def audit_headers() -> dict[str, str]:
            return {AUDIT_ID_HEADER: audit.audit_id} if audit is not None and audit.saved else {}

        try:
            result = await run_in_threadpool(
                _process_document, filename, contents, existing,
                active_ocr, active_extractor, entity, aliases, audit,
            )
        except DocumentError as exc:
            raise HTTPException(422, str(exc), headers=audit_headers()) from exc
        except ConfigurationError as exc:
            raise HTTPException(503, str(exc), headers=audit_headers()) from exc
        except (OcrError, ExtractionError) as exc:
            LOGGER.warning("Upstream processing failed: %s", type(exc).__name__)
            raise HTTPException(502, str(exc), headers=audit_headers()) from exc
        except AuditWriteError as exc:
            LOGGER.warning("Could not save parsed sources for successful processing.")
            raise HTTPException(500, str(exc)) from exc
        return AccountingJSONResponse(result, headers={"X-Freight-Mode": mode, **audit_headers()})

    return app


app = create_app()
