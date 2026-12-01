from decimal import Decimal

import pytest

from freight_agent.billing import amount_in_quote, decide_bills
from freight_agent.models import ChargeCandidate, Evidence


def _candidate(**overrides) -> ChargeCandidate:
    return ChargeCandidate(**{
        "reference_no": "DN-202609-001",
        "charge_item": "Handling Fee",
        "amount": "35.00",
        "currency": "USD",
        "payment_term": "PP",
        "payer": "Origin Agent",
        "payee": "Destination Agent",
        **overrides,
    })


def _existing(**overrides) -> dict:
    return {
        "reference_no": "DN-202609-001",
        "charge_item": "Handling Charge",
        "amount": 35,
        "currency": "USD",
        "payment_term": "PP",
        "accounting_entity": "Origin Agent",
        "posting_type": "AP",
        **overrides,
    }


def _decide(candidate: ChargeCandidate, originals: list[dict]) -> dict:
    record, = decide_bills([candidate], originals, "Origin Agent")
    return record


@pytest.mark.parametrize("reference", ["DN-202609-OO1", "DN-202609-00I"])
def test_suspect_ocr_reference_is_reviewed_when_no_exact_match(reference):
    result = _decide(_candidate(reference_no=reference), [_existing()])

    assert result["operation"] == "PENDING_REVIEW"
    assert result["document_info"]["reference_no"] == reference
    assert any("OCR 字符差异" in reason for reason in result["audit_trail"]["ai_reasoning"])


def test_exact_lower_priority_match_takes_precedence_over_ocr_lookalike():
    candidate = _candidate(reference_no="DN-202609-OO1", bill_of_lading_no="BL-7")
    result = _decide(candidate, [_existing(), _existing(reference_no="DN-2", bill_of_lading_no="BL-7")])

    assert result["operation"] == "NO_CHANGE"
    assert result["document_info"]["reference_no"] == "DN-2"


def test_suspect_numeric_ocr_characters_do_not_become_amounts():
    result = _decide(_candidate(amount="1O.00"), [])

    assert result["operation"] == "PENDING_REVIEW"
    assert result["charge_details"]["amount"] is None
    assert any("OCR 混淆字符" in reason for reason in result["audit_trail"]["ai_reasoning"])


@pytest.mark.parametrize("quote", ["Handling Charge USD 40", "Do not change the amount to USD 40."])
def test_amendment_must_have_an_explicit_positive_directive(quote):
    candidate = _candidate(
        is_amendment=True,
        changes={"amount": "40"},
        evidence=[Evidence(field="changes.amount", source="mail.eml", quote=quote)],
    )
    result = _decide(candidate, [_existing()])

    assert result["operation"] == "PENDING_REVIEW"
    assert result["charge_details"]["amount"] == Decimal("35")


@pytest.mark.parametrize("quote", ["Please update the amount from USD 35 to USD 40.", "由 USD 35 调整为 USD 40"])
def test_explicit_amendment_still_updates_and_inherits_fields(quote):
    candidate = _candidate(
        is_amendment=True,
        changes={"amount": "40"},
        evidence=[Evidence(field="changes.amount", source="mail.eml", quote=quote)],
    )
    result = _decide(candidate, [_existing()])

    assert result["operation"] == "UPDATE"
    assert result["charge_details"] == {
        "charge_item": "Handling Charge", "amount": Decimal("40"), "currency": "USD", "payment_term": "PP",
    }


@pytest.mark.parametrize("quote", [
    "Please change the quantity to 40.",
    "请将单价调整为 USD 40",
    "Change the quantity to 40 and change the amount to USD 50.",
])
def test_a_different_field_cannot_authorize_an_amount_patch(quote):
    candidate = _candidate(
        is_amendment=True, changes={"amount": "40"},
        evidence=[Evidence(field="changes.amount", source="mail.eml", quote=quote)],
    )

    result = _decide(candidate, [_existing()])

    assert result["operation"] == "PENDING_REVIEW"
    assert result["charge_details"]["amount"] == Decimal("35")


def test_each_explicit_clause_applies_its_own_target():
    quote = "Change the amount from USD 35 to USD 40 and change the payment term to CC."
    candidate = _candidate(
        is_amendment=True, changes={"amount": "40", "payment_term": "CC"},
        evidence=[Evidence(field=f"changes.{field}", source="mail.eml", quote=quote)
                  for field in ("amount", "payment_term")],
    )

    result = _decide(candidate, [_existing()])

    assert result["operation"] == "UPDATE"
    assert result["charge_details"]["amount"] == Decimal("40")
    assert result["charge_details"]["payment_term"] == "CC"


def test_explicit_old_value_in_a_change_agrees_with_the_ledger_or_is_reviewed():
    candidate = _candidate(
        amount=None, is_amendment=True, changes={"amount": "40"},
        evidence=[Evidence(field="changes.amount", source="mail.eml",
                           quote="Please update the amount from USD 25 to USD 40.")],
    )

    result = _decide(candidate, [_existing()])

    assert result["operation"] == "PENDING_REVIEW"
    assert result["charge_details"]["amount"] == Decimal("35")
    assert _decide(candidate, [_existing(amount=40)])["operation"] == "NO_CHANGE"


def test_document_match_keeps_issuer_conflict_in_review():
    candidate = _candidate(
        issuer="Another Company", is_amendment=True, changes={"amount": "40"},
        evidence=[Evidence(field="changes.amount", source="mail.eml", quote="金额调整为 USD 40")],
    )

    result = _decide(candidate, [_existing(issuer="Original Company")])

    assert result["operation"] == "PENDING_REVIEW"
    assert result["charge_details"]["amount"] == Decimal("35")
    assert any("issuer" in reason for reason in result["audit_trail"]["ai_reasoning"])


def test_container_match_requires_a_consistent_fee_name():
    identity = {
        "reference_no": None, "container_no": "TEST1234567", "document_date": "2026-09-20",
        "issuer": "Destination Agent", "recipient": "Origin Agent",
    }
    candidate = _candidate(charge_item="Doc Fee", **identity)

    result = _decide(candidate, [_existing(**identity)])

    assert result["operation"] == "PENDING_REVIEW"
    assert any("charge_item" in reason for reason in result["audit_trail"]["ai_reasoning"])
    assert _decide(_candidate(**identity), [_existing(**identity)])["operation"] == "NO_CHANGE"


def test_patch_is_rechecked_against_existing_quantity_and_unit_price():
    candidate = _candidate(
        is_amendment=True, changes={"amount": "40"},
        evidence=[Evidence(field="changes.amount", source="mail.eml", quote="金额调整为 USD 40")],
    )

    result = _decide(candidate, [_existing(quantity=5, unit_price=7)])

    assert result["operation"] == "PENDING_REVIEW"
    assert result["charge_details"]["amount"] == Decimal("35")
    assert any("变更后的数量" in reason for reason in result["audit_trail"]["ai_reasoning"])


@pytest.mark.parametrize("changes, expected", [
    ({"amount": "40"}, "PENDING_REVIEW"),
    ({"tax": "5"}, "PENDING_REVIEW"),
    ({"amount": "40", "subtotal": "40", "total": "44"}, "UPDATE"),
])
def test_patch_is_rechecked_against_existing_document_totals(changes, expected):
    labels = {"amount": "金额", "subtotal": "小计", "tax": "税额", "total": "总计"}
    candidate = _candidate(
        is_amendment=True, changes=changes,
        evidence=[Evidence(field=f"changes.{field}", source="mail.eml", quote=f"{labels[field]}调整为 USD {value}")
                  for field, value in changes.items()],
    )

    result = _decide(candidate, [_existing(subtotal=35, tax=4, total=39)])

    assert result["operation"] == expected
    assert result["charge_details"]["amount"] == Decimal("40" if expected == "UPDATE" else "35")
    if expected == "PENDING_REVIEW":
        assert any("合计" in reason or "总计" in reason for reason in result["audit_trail"]["ai_reasoning"])


def test_balanced_updates_to_two_fees_share_document_totals():
    originals = [_existing(subtotal=50, tax=5, total=55), _existing(charge_item="Doc Fee", amount=15)]
    candidates = [
        _candidate(
            charge_item=fee, amount=str(old_amount), is_amendment=True, changes={"amount": str(new_amount)},
            evidence=[Evidence(field="changes.amount", source="mail.eml", quote=f"金额调整为 USD {new_amount}")],
        )
        for fee, old_amount, new_amount in (("Handling Charge", 35, 40), ("Doc Fee", 15, 10))
    ]

    results = decide_bills(candidates, originals, "Origin Agent")

    assert [record["operation"] for record in results] == ["UPDATE", "UPDATE"]
    assert [record["charge_details"]["amount"] for record in results] == [Decimal("40"), Decimal("10")]


def test_compact_iso_suffix_is_recognized_without_accepting_unknown_suffixes():
    assert amount_in_quote("245.00", "TOTAL CHARGES TO BE PAID: 245.0000USD")
    assert amount_in_quote("245.00", "USD245.0000")
    assert not amount_in_quote("245.00", "245.0000ABC")


def test_inherited_values_use_canonical_output_without_treating_them_as_changes():
    candidate = _candidate(charge_item="Documentation Fee", currency="CNY")
    result = _decide(candidate, [_existing(charge_item="Doc Fee", currency="rmb", payment_term="prepaid")])

    assert result["operation"] == "NO_CHANGE"
    assert result["charge_details"] == {
        "charge_item": "Documentation Fee", "amount": Decimal("35"), "currency": "CNY", "payment_term": "PP",
    }


def test_unrecognized_inherited_currency_is_null_and_stays_in_review():
    result = _decide(_candidate(currency=None), [_existing(currency="not a currency")])

    assert result["operation"] == "PENDING_REVIEW"
    assert result["charge_details"]["currency"] is None


def test_document_summary_values_are_kept_without_booking_summary_rows():
    def evidence(field, quote):
        return Evidence(field=field, source="bill.pdf", location="PDF 第 1 页原文", quote=quote)

    summary = {
        "subtotal": ("Subtotal", "40.00"),
        "tax": ("Tax", "4.00"),
        "total": ("Grand Total", "44.00"),
    }
    handling = _candidate(
        amount="40.00", quantity="2", unit_price="20.00", subtotal="40.00", tax="4.00", total="44.00",
        evidence=[evidence(field, f"{label}   USD {value}") for field, (label, value) in summary.items()],
    )
    summary_rows = [
        _candidate(charge_item=label, amount=value, evidence=[evidence("amount", f"{label} USD {value}")])
        for label, value in summary.values()
    ]

    record, = decide_bills([handling, *summary_rows], [], "Origin Agent")

    assert record["operation"] == "CREATE"
    assert record["charge_details"]["amount"] == Decimal("40.00")
    assert {"识别字段 小计\n40.00", "识别字段 税额\n4.00", "识别字段 总计\n44.00"} <= set(
        record["audit_trail"]["ai_reasoning"]
    )


def test_document_without_reference_groups_fees_by_shared_subtotal_evidence():
    subtotal = Evidence(field="subtotal", source="bill.pdf", location="PDF 第 1 页原文", quote="Subtotal USD 100.00")
    fees = [
        _candidate(reference_no=None, charge_item=name, amount=amount, subtotal="100", evidence=[subtotal])
        for name, amount in (("Handling Fee", "65"), ("Doc Fee", "35"))
    ]
    assert [row["operation"] for row in decide_bills(fees, [], "Origin Agent")] == ["CREATE", "CREATE"]
    fees[1].amount = "30"
    assert [row["operation"] for row in decide_bills(fees, [], "Origin Agent")] == ["PENDING_REVIEW", "PENDING_REVIEW"]


def test_third_party_payment_on_a_bill_requires_review():
    candidate = _candidate(issuer="Destination Agent", recipient="Origin Agent", payee="Other Company")
    result = _decide(candidate, [])
    assert result["operation"] == "PENDING_REVIEW"
    assert result["financial_attributes"]["posting_type"] is None
    assert any("代付或代收" in reason for reason in result["audit_trail"]["ai_reasoning"])


@pytest.mark.parametrize("name", ["Tax", "Customs Tax"])
def test_explicit_itemized_tax_fee_remains_a_charge(name):
    candidate = _candidate(
        charge_item=name, quantity="2", unit_price="5.00", amount="10.00",
        evidence=[Evidence(field="amount", source="bill.pdf", quote=f"{name} 2 5.00 10.00")],
    )

    result = _decide(candidate, [])

    assert result["operation"] == "CREATE"
    assert result["charge_details"]["charge_item"] == name


def test_tax_line_from_another_source_is_not_treated_as_the_same_summary_tax():
    handling = _candidate(
        tax="4.00", evidence=[Evidence(field="tax", source="other-bill.pdf", quote="Tax USD 4.00")],
    )
    tax = _candidate(
        charge_item="Tax", amount="4.00",
        evidence=[Evidence(field="amount", source="bill.pdf", quote="Tax USD 4.00")],
    )

    records = decide_bills([handling, tax], [], "Origin Agent")

    assert [record["charge_details"]["charge_item"] for record in records] == ["Handling Charge", "Tax"]
