"""Read Word body text and tables with original document locations."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from docx import Document
from docx.document import Document as WordDocument
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from docx.text.paragraph import Paragraph
from lxml.etree import XMLSyntaxError

from .models import SourceBlock


_LEGACY_WORD_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_MAC_LIBREOFFICE = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
_CONVERTER_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
  <item oor:path="/org.openoffice.Office.Common/Security/Scripting">
    <prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
    <prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop>
    <prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>
  </item>
</oor:items>
"""
_CONVERTER_ENV_KEYS = (
    "PATH", "HOME", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL",
    "FONTCONFIG_FILE", "FONTCONFIG_PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
)


def find_libreoffice() -> str | None:
    """Resolve a trusted installation or the deployment's explicit override."""
    configured = os.getenv("LIBREOFFICE_BIN", "").strip()
    if configured:
        return shutil.which(os.path.expanduser(configured))
    command = shutil.which("soffice") or shutil.which("libreoffice")
    if command:
        return command
    if _MAC_LIBREOFFICE.is_file() and os.access(_MAC_LIBREOFFICE, os.X_OK):
        return str(_MAC_LIBREOFFICE)
    for name in ("ProgramFiles", "ProgramFiles(x86)"):
        installation = os.getenv(name)
        if installation and (office := Path(installation) / "LibreOffice" / "program" / "soffice.exe").is_file():
            return str(office)
    return None


def _convert_legacy_word(data: bytes) -> bytes:
    if not data.startswith(_LEGACY_WORD_SIGNATURE):
        raise ValueError("无效的 DOC 文件，或文件格式与扩展名不符。")
    office = find_libreoffice()
    if office is None:
        raise ValueError("解析 DOC 需要 LibreOffice。请安装 LibreOffice，或将 LIBREOFFICE_BIN 配置为 soffice 路径。")

    try:
        with TemporaryDirectory(prefix="freight-word-") as temporary:
            workspace = Path(temporary)
            source_file = workspace / "document.doc"
            output_file = workspace / "document.docx"
            source_file.write_bytes(data)
            profile = workspace / "profile"
            (profile / "user").mkdir(parents=True)
            (profile / "user" / "registrymodifications.xcu").write_text(_CONVERTER_PROFILE, encoding="utf-8")
            environment = {key: os.environ[key] for key in _CONVERTER_ENV_KEYS if key in os.environ}
            environment["XDG_CACHE_HOME"] = str(workspace / "cache")
            result = subprocess.run(
                [office, f"-env:UserInstallation={profile.as_uri()}", "--headless", "--norestore",
                 "--convert-to", "docx:Office Open XML Text", "--outdir", str(workspace), str(source_file)],
                cwd=workspace,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
            if result.returncode != 0 or not output_file.is_file():
                raise ValueError("无法转换 DOC 文件，请检查文件是否损坏或受密码保护。")
            return output_file.read_bytes()
    except subprocess.TimeoutExpired as exc:
        raise ValueError("DOC 文件转换超时。") from exc
    except OSError as exc:
        raise ValueError("无法运行 LibreOffice 转换 DOC 文件。") from exc


def _table_blocks(table: Table, source: str, position: str) -> Iterator[SourceBlock]:
    seen_cells = set()
    for row_number, row in enumerate(table.rows, start=1):
        location = f"{position} · 第 {row_number} 行"
        columns = [""] * row.grid_cols_before
        nested = []
        for column_number, cell in enumerate(row.cells, start=row.grid_cols_before + 1):
            # Word exposes merged cells repeatedly. Keep their grid slots but emit text only once.
            if cell._tc in seen_cells:
                columns.append("")
                continue
            seen_cells.add(cell._tc)
            columns.append("\n".join(text for paragraph in cell.paragraphs if (text := paragraph.text.strip())))
            for table_number, inner in enumerate(cell.tables, start=1):
                nested_position = f"{location} · 第 {column_number} 列 · 表格 {table_number}"
                nested.extend(_table_blocks(inner, source, nested_position))
        columns.extend([""] * row.grid_cols_after)
        if any(columns):
            yield SourceBlock(source=source, location=location, text="\t".join(columns))
        yield from nested


def _body_blocks(document: WordDocument, source: str) -> Iterator[SourceBlock]:
    paragraph_number = table_number = 0
    for item in document.iter_inner_content():
        if isinstance(item, Paragraph):
            paragraph_number += 1
            if text := item.text.strip():
                yield SourceBlock(source=source, location=f"正文第 {paragraph_number} 段", text=text)
        elif isinstance(item, Table):
            table_number += 1
            yield from _table_blocks(item, source, f"表格 {table_number}")


def parse_word(source: str, data: bytes) -> list[SourceBlock]:
    suffix = PurePosixPath(source).suffix.lower()
    if suffix == ".doc":
        data = _convert_legacy_word(data)
    elif suffix != ".docx":
        raise ValueError("无法识别 Word 文件格式，请使用 DOC 或 DOCX。")

    try:
        blocks = list(_body_blocks(Document(BytesIO(data)), source))
    except (BadZipFile, KeyError, NotImplementedError, PackageNotFoundError, ValueError, XMLSyntaxError) as exc:
        raise ValueError("无法读取 Word 正文或表格，请检查文件格式及密码保护设置。") from exc
    if not blocks:
        raise ValueError("Word 文件没有可解析的正文或表格。")
    return blocks
