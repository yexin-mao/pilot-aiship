from collections.abc import Iterable, Iterator
from datetime import date, datetime, time
from decimal import Decimal
from io import BytesIO
from pathlib import PurePosixPath
from struct import error as StructError
from zipfile import BadZipFile

import xlrd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from xlrd.compdoc import CompDocError

from .models import SourceBlock


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        if value.time() == time():
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(Decimal(str(value)), "f")
    return str(value)


def _sheet_blocks(source: str, title: str, rows: Iterable[Iterable[object]]) -> Iterator[SourceBlock]:
    for row_number, row in enumerate(rows, start=1):
        values = []
        for column, value in enumerate(row, start=1):
            text = _cell_text(value)
            if text.strip():
                values.append(f"{get_column_letter(column)}: {text}")
        if values:
            yield SourceBlock(
                source=source,
                location=f"工作表「{title}」第 {row_number} 行",
                text="\t".join(values),
            )


def _xlsx_blocks(source: str, data: bytes) -> list[SourceBlock]:
    # Formula cells contribute only the value cached by the spreadsheet authoring software.
    workbook = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        blocks = []
        for sheet in workbook.worksheets:
            # The worksheet's recorded dimensions can be stale or include unused formatting.
            sheet.reset_dimensions()
            blocks.extend(_sheet_blocks(source, sheet.title, sheet.iter_rows(values_only=True)))
        return blocks
    finally:
        workbook.close()


def _xls_value(cell: xlrd.sheet.Cell, datemode: int) -> object:
    if cell.ctype in {xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK}:
        return None
    if cell.ctype == xlrd.XL_CELL_DATE:
        parsed = xlrd.xldate_as_datetime(cell.value, datemode)
        return parsed.time() if 0 <= cell.value < 1 else parsed
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code.get(cell.value, "#ERROR!")
    return cell.value


def _xls_blocks(source: str, data: bytes) -> list[SourceBlock]:
    workbook = xlrd.open_workbook(file_contents=data, on_demand=True, ragged_rows=True)
    try:
        blocks = []
        for index in range(workbook.nsheets):
            sheet = workbook.sheet_by_index(index)
            rows = ([_xls_value(cell, workbook.datemode) for cell in row] for row in sheet.get_rows())
            blocks.extend(_sheet_blocks(source, sheet.name, rows))
            workbook.unload_sheet(index)
        return blocks
    finally:
        workbook.release_resources()


def parse_excel(source: str, data: bytes) -> list[SourceBlock]:
    """Read bill spreadsheet rows with their original file and worksheet positions."""
    suffix = PurePosixPath(source).suffix.lower()
    if suffix == ".xlsx":
        try:
            blocks = _xlsx_blocks(source, data)
        except (BadZipFile, InvalidFileException, KeyError, OSError, SyntaxError, ValueError) as exc:
            raise ValueError("无法读取 XLSX 文件，请检查文件格式或解除密码保护后重试。") from exc
    elif suffix == ".xls":
        try:
            blocks = _xls_blocks(source, data)
        except (CompDocError, IndexError, OSError, StructError, ValueError, xlrd.XLRDError) as exc:
            raise ValueError("无法读取 XLS 文件，请检查文件格式或解除密码保护后重试。") from exc
    else:
        raise ValueError("Excel 文件扩展名必须是 XLS 或 XLSX。")
    if not blocks:
        raise ValueError("Excel 工作簿没有可提取的单元格内容。")
    return blocks
