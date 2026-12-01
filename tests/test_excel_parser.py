from datetime import datetime
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
import xlwt
from openpyxl import Workbook

from freight_agent.excel import parse_excel


def _workbook(extension: str, *, empty: bool = False) -> bytes:
    target = BytesIO()
    day = datetime(2026, 9, 20)
    if extension == "xlsx":
        workbook = Workbook()
        details = workbook.active
        details.title = "费用明细"
        if not empty:
            details.append(["Invoice INV-100", None, day])
            details.append(["费用名称", "币种", "金额", "付款方式"])
            details.append([])
            details.append(["Handling Fee", "USD", 40.125, "PP"])
            totals = workbook.create_sheet("合计")
            totals.append(["Total", 40.125])
            totals.append(["未缓存的公式", "=SUM(B1:B1)"])
        workbook.save(target)
    else:
        workbook = xlwt.Workbook()
        details = workbook.add_sheet("费用明细")
        if not empty:
            details.write(0, 0, "Invoice INV-100")
            details.write(0, 2, day, xlwt.easyxf(num_format_str="YYYY-MM-DD"))
            for column, value in enumerate(("费用名称", "币种", "金额", "付款方式")):
                details.write(1, column, value)
            for column, value in enumerate(("Handling Fee", "USD", 40.125, "PP")):
                details.write(3, column, value)
            totals = workbook.add_sheet("合计")
            totals.write(0, 0, "Total")
            totals.write(0, 1, 40.125)
            totals.write(1, 0, "未缓存的公式")
            totals.write(1, 1, xlwt.Formula("SUM(B1:B1)"))
        workbook.save(target)
    return target.getvalue()


@pytest.mark.parametrize("extension", ["xlsx", "xls"])
def test_excel_retains_worksheet_rows_columns_and_fee_values(extension):
    source = f"shipping.eml/charges.{extension}"

    blocks = parse_excel(source, _workbook(extension))

    assert [block.location for block in blocks] == [
        "工作表「费用明细」第 1 行",
        "工作表「费用明细」第 2 行",
        "工作表「费用明细」第 4 行",
        "工作表「合计」第 1 行",
        "工作表「合计」第 2 行",
    ]
    assert all(block.source == source for block in blocks)
    assert blocks[0].text == "A: Invoice INV-100\tC: 2026-09-20"
    assert blocks[1].text == "A: 费用名称\tB: 币种\tC: 金额\tD: 付款方式"
    assert blocks[2].text == "A: Handling Fee\tB: USD\tC: 40.125\tD: PP"
    assert blocks[3].text == "A: Total\tB: 40.125"
    assert blocks[4].text == "A: 未缓存的公式"


def test_xlsx_uses_a_stored_formula_result():
    original = BytesIO(_workbook("xlsx"))
    cached = BytesIO()
    sheet_path = "xl/worksheets/sheet2.xml"
    namespace = {"sheet": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with ZipFile(original) as source, ZipFile(cached, "w") as target:
        for member in source.namelist():
            contents = source.read(member)
            if member == sheet_path:
                sheet = ElementTree.fromstring(contents)
                stored_value = sheet.find(".//sheet:c[@r='B2']/sheet:v", namespace)
                assert stored_value is not None
                stored_value.text = "40.125"
                contents = ElementTree.tostring(sheet)
            target.writestr(member, contents)

    blocks = parse_excel("rates.xlsx", cached.getvalue())

    assert blocks[-1].text == "A: 未缓存的公式\tB: 40.125"


@pytest.mark.parametrize("extension", ["xlsx", "xls"])
def test_excel_reports_invalid_and_empty_workbooks(extension):
    with pytest.raises(ValueError, match="无法读取"):
        parse_excel(f"file.{extension}", b"not a workbook")
    with pytest.raises(ValueError, match="没有可提取"):
        parse_excel(f"empty.{extension}", _workbook(extension, empty=True))


def test_xlsx_reports_malformed_workbook_xml_as_invalid_input():
    damaged = BytesIO()
    with ZipFile(BytesIO(_workbook("xlsx"))) as source, ZipFile(damaged, "w") as target:
        for member in source.namelist():
            contents = b"<workbook>" if member == "xl/workbook.xml" else source.read(member)
            target.writestr(member, contents)

    with pytest.raises(ValueError, match="无法读取 XLSX"):
        parse_excel("damaged.xlsx", damaged.getvalue())
