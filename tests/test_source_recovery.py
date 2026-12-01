from decimal import Decimal

from freight_agent.billing import decide_bills
from freight_agent.extraction import validate_evidence
from freight_agent.models import ChargeCandidate, Evidence, SourceBlock
from freight_agent.source_recovery import recover_charge_candidates


def test_mail_recovers_fee_and_amount_without_guessing_the_currency():
    quote = "SHA pay TAR：H/C $50"
    block = SourceBlock(source="prealert.eml", location="邮件正文", text=f"PRE-ALERT\n{quote}")

    candidate, = recover_charge_candidates([], [block])
    result, = decide_bills([candidate], [], None)

    assert (candidate.payer, candidate.payee) == ("SHA", "TAR")
    assert candidate.charge_item == "H/C"
    assert result["charge_details"]["amount"] == Decimal("50")
    assert result["charge_details"]["currency"] is None
    assert result["operation"] == "PENDING_REVIEW"
    assert all(item.quote == quote for item in candidate.evidence)


def test_mail_recovery_does_not_create_a_fee_from_a_negated_payment_clause():
    block = SourceBlock(source="prealert.eml", location="邮件正文", text="SHA do not pay TAR: H/C $50")

    assert recover_charge_candidates([], [block]) == []


def _pdf_example():
    source = "notice.pdf"
    location = "PDF 第 1 页原文"
    fee_quote = "USD                        245.0000On Carriage Additional - US Em"
    total_quote = "TOTAL CHARGES TO BE PAID:           245.0000USD"
    raw_quote = '{"chargeItem":"On Carriage Additional - US Em","amount":"245.00","chargeCtr":""}'
    text = SourceBlock(source=source, location=location, text=f"GENERAL NOTICE\n{fee_quote}\n{total_quote}")
    ocr = SourceBlock(source=source, location="OCR 单据 1", text='{"chargeList":[' + raw_quote + ']}')
    return text, ocr, fee_quote, total_quote, raw_quote


def test_recovers_layout_pdf_fee_and_explicit_total_using_both_evidence_sources():
    text, ocr, fee_quote, total_quote, raw_quote = _pdf_example()
    old = ChargeCandidate(
        currency="USD", review_reasons=["以下字段缺少可核对的原文证据：amount、charge_item、issuer、total"],
        evidence=[Evidence(field="currency", source=text.source, location=text.location, quote=fee_quote)],
    )

    candidate, = recover_charge_candidates([old], [text, ocr])
    result, = decide_bills([candidate], [], None)

    assert result["charge_details"]["charge_item"] == "On Carriage Additional - US Em"
    assert result["charge_details"]["amount"] == Decimal("245.00")
    assert result["charge_details"]["currency"] == "USD"
    assert candidate.total == "245.0000"
    assert candidate.document_type == "General Notice"
    assert candidate.reference_no is None
    assert candidate.review_reasons == ["以下字段缺少可核对的原文证据：issuer"]
    assert {item.quote for item in candidate.evidence} >= {fee_quote, total_quote, raw_quote}


def test_repeated_structured_views_of_the_same_pdf_row_do_not_duplicate_the_fee():
    text, ocr, _, _, _ = _pdf_example()
    again = ocr.model_copy(update={"location": "OCR 单据 2"})

    candidate, = recover_charge_candidates([], [text, ocr, again])

    assert candidate.amount == "245.00"


def test_explicit_pdf_title_supplements_existing_fees_without_creating_a_fourth_fee():
    name = "debit.pdf"
    location = "PDF 第 1 页原文"
    header = "Company name                           DEBIT NOTE"
    rows = [("Handling Charge", "65.00"), ("Handling Charge", "35.00"), ("Detention", "1310.40")]
    quotes = [f"{fee} USD {amount}" for fee, amount in rows]
    total = "TOTAL AMOUNT     1,410.40                      CURRENCY    USD"
    block = SourceBlock(source=name, location=location, text="\n".join([header, *quotes, total]))
    model_rows = [
        ChargeCandidate(charge_item=fee, amount=amount, currency="USD", evidence=[
            Evidence(field=field, source=name, location=location, quote=quote)
            for field in ("charge_item", "amount", "currency")
        ])
        for (fee, amount), quote in zip(rows, quotes)
    ]
    model_rows[0].document_type = "DEBIT NOTE"
    model_rows[0].evidence.append(Evidence(field="document_type", source=name, location=location, quote=header))

    candidates = recover_charge_candidates(validate_evidence(model_rows, [block]), [block])

    assert [(row.document_type, row.amount) for row in candidates] == [
        ("Debit Note", "65.00"), ("Debit Note", "35.00"), ("Debit Note", "1310.40"),
    ]
    assert all(any(item.field == "document_type" and item.quote == header for item in row.evidence)
               for row in candidates)
    assert [row.total for row in candidates] == ["1410.40", "1410.40", "1410.40"]


def test_image_fields_come_from_gateway_evidence():
    name = "bill.png"
    row = '{"chargeItem":"WHARFAGE","amount":"21.90","chargeCtr":""}'
    ocr = SourceBlock(source=name, location="OCR 单据 1", text='{"invoiceNumber":"TEST-123","chargeList":[' + row + ']}')
    invoice = Evidence(field="reference_no", source=name, location=ocr.location, quote='"invoiceNumber":"TEST-123"')
    model_row = ChargeCandidate(
        reference_no="TEST-123", charge_item="WHARFAGE", amount="21.90", currency="USD", total="26.90",
        evidence=[invoice, *[Evidence(field=field, source=name, location=ocr.location, quote=row)
                            for field in ("charge_item", "amount", "currency", "total")]],
    )

    candidate, = recover_charge_candidates(validate_evidence([model_row], [ocr]), [ocr])
    result, = decide_bills([candidate], [], None)

    assert (candidate.reference_no, candidate.charge_item, candidate.amount) == ("TEST-123", "WHARFAGE", "21.90")
    assert candidate.currency is None
    assert candidate.total is None
    assert result["operation"] == "PENDING_REVIEW"
