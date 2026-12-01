from decimal import Decimal

from freight_agent.billing import decide_bills
from freight_agent.models import ChargeCandidate, Evidence


def _fee(amount, *, fee="Handling Charge", source="bill.pdf", location="PDF 第 1 页原文", row=None, total="1410.40"):
    return ChargeCandidate(
        document_type="Debit Note",
        reference_no="DN-TEST-01",
        document_date="2026-10-24",
        issuer="Destination Agent",
        recipient="Origin Agent",
        charge_item=fee,
        amount=amount,
        currency="USD",
        total=total,
        payer="Origin Agent",
        payee="Destination Agent",
        evidence=[Evidence(
            field="amount", source=source, location=location, quote=row or f"{fee}   USD {amount}",
        )],
    )


def test_same_document_page_keeps_distinct_repeated_fee_rows():
    charges = [
        _fee("65.00"),
        _fee("1310.40", fee="Detention Free Time Charge"),
        _fee("35.00"),
    ]

    records = decide_bills(charges, [], "Origin Agent")

    assert [record["operation"] for record in records] == ["CREATE"] * 3
    assert {record["charge_details"]["amount"] for record in records} == {
        Decimal("65.00"), Decimal("1310.40"), Decimal("35.00"),
    }


def test_duplicate_ocr_view_of_confirmed_row_does_not_create_extra_fee():
    charges = [
        _fee("65.00", location="OCR 单据 1"),
        _fee("65.00"),
        _fee("35.00"),
        _fee("1310.40", fee="Detention Free Time Charge"),
    ]

    records = decide_bills(charges, [], "Origin Agent")

    assert len(records) == 3
    assert all(record["operation"] == "CREATE" for record in records)
    handling = next(record for record in records if record["charge_details"]["amount"] == Decimal("65.00"))
    reasons = handling["audit_trail"]["ai_reasoning"]
    assert any("OCR 单据 1" in reason for reason in reasons)
    assert any("PDF 第 1 页原文" in reason for reason in reasons)


def test_exact_row_evidence_deduplicates_a_fee_without_a_document_identifier():
    first, second = [
        _fee("50.00", source="bill.xlsx", location=f"工作表「费用」第 {row} 行", total=None)
        .model_copy(update={"reference_no": None})
        for row in (2, 3)
    ]

    records = decide_bills([first, first.model_copy(deep=True), second], [], "Origin Agent")

    assert [record["operation"] for record in records] == ["CREATE", "CREATE"]
    assert "第 2 行" in records[0]["audit_trail"]["ai_reasoning"][-1]
    assert "第 3 行" in records[1]["audit_trail"]["ai_reasoning"][-1]


def test_identical_fees_on_explicit_distinct_rows_and_duplicate_view():
    source = "bill.xlsx"
    charges = [
        _fee("50.00", source=source, location="工作表「费用」第 2 行", total="100.00"),
        _fee("50.00", source=source, location="工作表「费用」第 3 行", total="100.00"),
        _fee("50.00", source=source, location="工作表「费用」", total="100.00"),
    ]

    records = decide_bills(charges, [], "Origin Agent")

    assert [record["operation"] for record in records] == ["CREATE", "CREATE"]
    assert [record["charge_details"]["amount"] for record in records] == [Decimal("50.00")] * 2
    assert "第 2 行" in records[0]["audit_trail"]["ai_reasoning"][-1]
    assert "第 3 行" in records[1]["audit_trail"]["ai_reasoning"][-1]


def test_identical_distinct_rows_cannot_both_claim_a_single_old_bill():
    charges = [_fee("50.00", source="bill.xlsx", location=f"工作表「费用」第 {row} 行", total="100.00")
               for row in (2, 3)]
    old = {
        "reference_no": "DN-TEST-01", "charge_item": "Handling Charge", "amount": 50, "currency": "USD",
        "accounting_entity": "Origin Agent", "posting_type": "AP",
    }

    record, = decide_bills(charges, [old], "Origin Agent")

    assert record["operation"] == "PENDING_REVIEW"
    assert any("多个费用明细行" in reason for reason in record["audit_trail"]["ai_reasoning"])


def test_cross_source_amount_disagreement_remains_a_single_review():
    charges = [_fee("65.00"), _fee("35.00", source="other-copy.pdf", location="OCR 单据 1")]

    record, = decide_bills(charges, [], "Origin Agent")

    assert record["operation"] == "PENDING_REVIEW"
    assert "同一费用的 amount 有冲突值。" in record["audit_trail"]["ai_reasoning"]


def test_price_quoted_from_a_partial_row_is_not_treated_as_a_separate_charge():
    charges = [
        _fee("65.00", row="Handling Charge USD 65.00"),
        _fee("35.00", row="Handling Charge USD 65.00 1.00 USD 35.00"),
    ]

    record, = decide_bills(charges, [], "Origin Agent")

    assert record["operation"] == "PENDING_REVIEW"
    assert "同一费用的 amount 有冲突值。" in record["audit_trail"]["ai_reasoning"]


def test_distinct_table_rows_do_not_resolve_ambiguous_old_records():
    source = "bill.xlsx"
    charges = [
        _fee("65.00", source=source, location="工作表「费用」第 2 行"),
        _fee("35.00", source=source, location="工作表「费用」第 3 行"),
        _fee("1310.40", fee="Detention Free Time Charge", source=source, location="工作表「费用」第 4 行"),
    ]
    records = decide_bills(charges, [], "Origin Agent")
    assert [record["operation"] for record in records] == ["CREATE"] * 3

    existing = [record for record in records if record["charge_details"]["charge_item"] == "Handling Charge"]

    results = decide_bills(charges, existing, "Origin Agent")

    handling, = [record for record in results if record["charge_details"]["charge_item"] == "Handling Charge"]
    assert handling["operation"] == "PENDING_REVIEW"
    assert any("匹配到 2 条原账单" in reason for reason in handling["audit_trail"]["ai_reasoning"])
