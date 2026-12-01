from freight_agent.billing import decide_bills
from freight_agent.models import ChargeCandidate, Evidence


def test_supplementary_invoice_values_are_available_within_standard_output():
    charge = ChargeCandidate(
        charge_item="Handling Fee", amount="35.00", currency="USD", payer="Origin Agent",
        quantity="2", unit_price="17.50", subtotal="35.00", tax="3.50", total="38.50",
    )

    record, = decide_bills([charge], [], "Origin Agent")

    assert record["operation"] == "CREATE"
    assert set(record["charge_details"]) == {"charge_item", "amount", "currency", "payment_term"}
    assert set(record["audit_trail"]) == {"ai_reasoning"}
    supplemental = [note for note in record["audit_trail"]["ai_reasoning"] if note.startswith("识别字段 ")]
    assert supplemental == [
        "识别字段 数量\n2", "识别字段 单价\n17.50", "识别字段 小计\n35.00",
        "识别字段 税额\n3.50", "识别字段 总计\n38.50",
    ]


def test_supplementary_values_show_an_approved_amendment_without_guessing_absent_fields():
    charge = ChargeCandidate(
        reference_no="DN-001", charge_item="Handling Fee", amount="35.00", currency="USD", payer="Origin Agent",
        subtotal="35.00", is_amendment=True, changes={"amount": "40.00", "subtotal": "40.00"},
        evidence=[
            Evidence(field="changes.amount", source="mail.eml", quote="金额调整为 USD 40.00"),
            Evidence(field="changes.subtotal", source="mail.eml", quote="小计调整为 USD 40.00"),
        ],
    )
    originals = [
        {"document_info": {"reference_no": "DN-001"},
         "charge_details": {"charge_item": "Handling Charge", "amount": 35, "subtotal": 35, "currency": "USD"}},
    ]

    record, = decide_bills([charge], originals, "Origin Agent")

    assert record["operation"] == "UPDATE"
    supplemental = [note for note in record["audit_trail"]["ai_reasoning"] if note.startswith("识别字段 ")]
    assert supplemental == ["识别字段 小计\n40.00"]
