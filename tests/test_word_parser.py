from io import BytesIO
import subprocess

import pytest
from docx import Document

from freight_agent.word import find_libreoffice, parse_word


def _statement_document() -> bytes:
    document = Document()
    document.add_paragraph("Invoice INV-WORD-01", style="Title")
    table = document.add_table(rows=2, cols=3)
    table.style = "Table Grid"
    for row, values in zip(table.rows, (("Charge", "Currency", "Amount"), ("Handling Fee", "USD", "35.00"))):
        for cell, value in zip(row.cells, values):
            cell.text = value
    document.add_paragraph("Origin Agent pays Destination Agent.")
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def test_docx_preserves_body_order_and_table_columns():
    blocks = parse_word("statement.docx", _statement_document())

    assert [block.location for block in blocks] == [
        "正文第 1 段", "表格 1 · 第 1 行", "表格 1 · 第 2 行", "正文第 2 段",
    ]
    assert [block.text for block in blocks] == [
        "Invoice INV-WORD-01", "Charge\tCurrency\tAmount", "Handling Fee\tUSD\t35.00",
        "Origin Agent pays Destination Agent.",
    ]
    assert {block.source for block in blocks} == {"statement.docx"}


def test_word_table_emits_merged_cell_once():
    document = Document()
    table = document.add_table(rows=2, cols=3)
    table.cell(0, 0).merge(table.cell(1, 1)).text = "Handling Fee"
    table.cell(0, 2).text = "35.00"
    table.cell(1, 2).text = "40.00"
    output = BytesIO()
    document.save(output)

    assert [block.text for block in parse_word("merged.docx", output.getvalue())] == [
        "Handling Fee\t\t35.00", "\t\t40.00",
    ]


def test_doc_conversion_preserves_real_legacy_table(tmp_path):
    office = find_libreoffice()
    if office is None:
        pytest.skip("LibreOffice is required to generate a binary DOC fixture.")
    original = tmp_path / "statement.docx"
    original.write_bytes(_statement_document())
    profile = (tmp_path / "fixture-profile").as_uri()
    subprocess.run(
        [office, f"-env:UserInstallation={profile}", "--headless", "--convert-to", "doc:MS Word 97",
         "--outdir", str(tmp_path), str(original)],
        capture_output=True, timeout=30, check=True,
    )
    data = (tmp_path / "statement.doc").read_bytes()
    assert data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")

    blocks = parse_word("mail.eml/statement.doc", data)

    assert {block.source for block in blocks} == {"mail.eml/statement.doc"}
    assert any(block.text == "Invoice INV-WORD-01" for block in blocks)
    assert any(block.text == "Origin Agent pays Destination Agent." for block in blocks)
    assert any(block.location == "表格 1 · 第 1 行" and block.text == "Charge\tCurrency\tAmount" for block in blocks)
    assert any(block.location == "表格 1 · 第 2 行" and block.text == "Handling Fee\tUSD\t35.00" for block in blocks)


@pytest.mark.parametrize("name", ["broken.doc", "broken.docx"])
def test_invalid_word_data_is_a_user_error(name):
    with pytest.raises(ValueError, match="DOC|Word"):
        parse_word(name, b"not a document")
